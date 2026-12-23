from contextlib import nullcontext
from enum import Enum
import os
from pathlib import Path
import shutil
import stat
import threading
from uuid import uuid4
from .logger import logger
from .metadata_extractor import select_datetime, select_earliest_datetime
from .utils import ensure_dir, files_identical, parse_exif_date

_MAX_RENAME_ATTEMPTS = 10000

# A destination being claimed or filled is briefly unreadable on Windows and
# briefly empty everywhere. Serialising per directory keeps workers from
# comparing against another worker's half-written file.
_placement_locks = {}
_placement_locks_guard = threading.Lock()


def _placement_lock(directory):
    key = str(directory)
    with _placement_locks_guard:
        lock = _placement_locks.get(key)
        if lock is None:
            lock = _placement_locks[key] = threading.Lock()
        return lock


# Held while a Move compares a file with its twin and deletes it. Without it, two
# workers swapping identical files between folders each delete the other's twin.
_delete_lock = threading.Lock()


# Where files without a usable date go, next to the YYYY folders.
SPECIAL_FOLDERS = ('no_metadata', 'unsorted', 'unreadable')


class Placement(Enum):
    WROTE = 'wrote'
    SKIPPED_IDENTICAL = 'skipped_identical'
    RENAMED = 'renamed'


def _candidate_paths(dest_path):
    yield dest_path, Placement.WROTE
    for i in range(1, _MAX_RENAME_ATTEMPTS):
        yield dest_path.parent / f"{dest_path.stem}_{i}{dest_path.suffix}", Placement.RENAMED


def place_file(src, dest_path, operation='copy', dry_run=False, planned=None):
    """Put src at dest_path, never overwriting content that differs from it.

    Returns (Placement, final_path). An occupied name whose content matches src
    is left alone; one whose content differs pushes src to the next free
    `_1`, `_2`, ... name. Names are claimed with O_CREAT|O_EXCL so concurrent
    workers cannot both win the same one. `planned` ({path: source}) lets a dry
    run remember the names it has already given out.
    """
    src = Path(src)
    dest_path = Path(dest_path)

    with _placement_lock(dest_path.parent):
        for candidate, outcome in _candidate_paths(dest_path):
            if dry_run:
                twin = candidate if candidate.exists() else (planned or {}).get(candidate)
                if twin is None:
                    if planned is not None:
                        planned[candidate] = src
                    return outcome, candidate
                if files_identical(src, twin):
                    return Placement.SKIPPED_IDENTICAL, candidate
                continue

            ensure_dir(candidate.parent)
            while not _claim(candidate):
                try:
                    if _already_filed(src, candidate, operation):
                        return Placement.SKIPPED_IDENTICAL, candidate
                except FileNotFoundError:
                    if not candidate.exists():
                        continue  # another worker just moved it away: the name is free now
                    raise
                break  # a different file holds this name; try the next one
            else:
                _fill_claimed_path(src, candidate, operation)
                return outcome, candidate

    raise RuntimeError(
        f"No free name for {dest_path} after {_MAX_RENAME_ATTEMPTS} attempts"
    )


def _claim(candidate):
    """Create `candidate` as an empty placeholder, or return False if the name is taken."""
    try:
        os.close(os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False


def _already_filed(src, candidate, operation):
    """True when `candidate` already holds src's content; a Move then drops the spare src."""
    with _delete_lock if operation == 'move' else nullcontext():
        # Already filed here (in-place re-sort): "identical" would delete the only copy.
        if os.path.samefile(src, candidate):
            return True
        if not files_identical(src, candidate):
            return False
        if operation == 'move':
            _remove(src)
        return True


def _remove(path):
    """os.remove that also works on read-only files, as cameras mark protected photos."""
    try:
        os.remove(path)
    except PermissionError:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | stat.S_IWRITE)
        try:
            os.remove(path)
        except OSError:
            os.chmod(path, mode)
            raise


def _flush_to_disk(path):
    """Wait until the data is really on the drive, not just in Windows' write cache."""
    mode = os.stat(path).st_mode
    os.chmod(path, mode | stat.S_IWRITE)
    with open(path, 'r+b') as f:
        os.fsync(f.fileno())
    os.chmod(path, mode)


def _fill_claimed_path(src, candidate, operation):
    """Populate a name we already own, never leaving a partial file under it."""
    if operation == 'move':
        try:
            os.replace(src, candidate)
            return
        except OSError:
            pass  # different volume; fall back to copy then delete

    tmp = candidate.parent / f".mo_tmp_{uuid4().hex}"
    try:
        shutil.copy2(src, tmp)
        if operation == 'move':
            _flush_to_disk(tmp)  # the original is deleted below
        os.replace(tmp, candidate)
    except BaseException:
        for leftover in (tmp, candidate):
            try:
                _remove(leftover)
            except OSError:
                pass
        raise
    if operation == 'move':
        _remove(src)


def organize_files(files, dest_folder, metadata_by_path, operation='copy', dry_run=False,
                   tag_order=None, use_earliest=False, planned=None):
    """File each path under dest_folder/YYYY/MM using its already-extracted metadata.

    Returns a list of (source_path, Placement, final_path) so callers can report
    what happened instead of inferring it from log text.
    """
    dest_folder = Path(dest_folder)
    results = []
    for file_path in files:
        metadata = metadata_by_path.get(str(file_path), {})
        if metadata.get('type') == 'unreadable':
            dest_path = dest_folder / "unreadable" / Path(file_path).name
        elif 'error' in metadata:
            # A timeout or crash says nothing about the file; moving it would
            # unsort an already-filed file on an in-place re-sort.
            logger.warning(f"Leaving {file_path} in place, no usable metadata: {metadata['error']}")
            continue
        else:
            dest_path = _destination_for(file_path, dest_folder, metadata, tag_order, use_earliest)
        outcome, final_path = place_file(file_path, dest_path, operation, dry_run, planned)
        results.append((str(file_path), outcome, str(final_path)))
        _log_placement(file_path, final_path, operation, outcome, dry_run)
    return results


def _destination_for(file_path, dest_folder, metadata, tag_order, use_earliest):
    """Where this file belongs: a dated folder, or a fallback bucket."""
    if use_earliest:
        date_str = select_earliest_datetime(metadata, tags=tag_order)
    else:
        date_str = select_datetime(metadata, tags=tag_order)

    name = Path(file_path).name
    if not date_str:
        return dest_folder / "no_metadata" / name
    dt = parse_exif_date(date_str)
    if not dt:
        return dest_folder / "unsorted" / name
    return dest_folder / str(dt.year) / f"{dt.month:02d}" / name


def _log_placement(src, final_path, operation, outcome, dry_run):
    prefix = "[DRY RUN] Would " if dry_run else ""
    if outcome is Placement.SKIPPED_IDENTICAL:
        logger.info(f"{prefix}skip {src}: identical file already at {final_path}")
    else:
        logger.info(f"{prefix}{operation} {src} -> {final_path}")
