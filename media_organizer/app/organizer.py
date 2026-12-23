from contextlib import nullcontext
from enum import Enum
import os
from pathlib import Path
import shutil
import stat
import threading
from uuid import uuid4
from .logger import logger
from .scanner import related_key
from .metadata_extractor import select_datetime, select_earliest_datetime
from .utils import ensure_dir, files_identical, parse_exif_date

_MAX_RENAME_ATTEMPTS = 10000
_TEMP_PREFIX = '.mo_tmp_'

# Serialising per directory keeps two workers from choosing the same free name.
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


def place_file(src, dest_path, operation='copy', dry_run=False, planned=None):
    """place_group for one file; returns (Placement, final_path) or raises."""
    [(outcome, final_path)] = place_group([(src, dest_path)], operation, dry_run, planned)
    if isinstance(outcome, Exception):
        raise outcome
    return outcome, final_path


def place_group(pairs, operation='copy', dry_run=False, planned=None):
    """Put files that belong together (RAW+JPG, photo+sidecar) in one folder under one name.

    `pairs` is [(src, dest_path)] sharing a destination folder and base name.
    Returns (Placement, final_path) per pair, or (exception, None) for one that failed.

    Nothing is overwritten. A file whose content is already filed is skipped; the
    rest take the first `_1`, `_2`, ... that is free for the whole group, so a RAW
    never ends up next to someone else's JPG. `planned` ({path: source}) lets a
    dry run remember the names it has already given out.
    """
    pairs = [(Path(src), Path(dest_path)) for src, dest_path in pairs]
    planned = {} if planned is None else planned
    # Shortest name is the photo; "IMG_1.jpg.xmp" must become "IMG_1_1.jpg.xmp".
    stem_length = min(len(dest_path.stem) for _, dest_path in pairs)

    def name(index, number):
        dest_path = pairs[index][1]
        if number == 0:
            return dest_path
        return dest_path.with_name(f"{dest_path.name[:stem_length]}_{number}{dest_path.name[stem_length:]}")

    def taken(path):
        return path.exists() or (dry_run and path in planned)

    results = {}
    filed_as = {}
    with _placement_lock(pairs[0][1].parent):
        for index, (src, _) in enumerate(pairs):
            try:
                number = _find_filed(src, lambda n: name(index, n), taken, operation, dry_run, planned)
            except Exception as e:
                results[index] = (e, None)
                continue
            if number is not None:
                filed_as[index] = number
                results[index] = (Placement.SKIPPED_IDENTICAL, name(index, number))

        while len(results) < len(pairs):
            number = next((n for n in range(_MAX_RENAME_ATTEMPTS)
                           if all(filed_as.get(i) == n or not taken(name(i, n)) for i in range(len(pairs)))), None)
            for index, (src, _) in enumerate(pairs):
                if index in results:
                    continue
                if number is None:
                    results[index] = (RuntimeError(f"No free name for {name(index, 0)}"), None)
                    continue
                target = name(index, number)
                try:
                    if dry_run:
                        planned[target] = src
                    else:
                        ensure_dir(target.parent)
                        _put(src, target, operation)
                except FileExistsError:
                    break  # another program took the name just now; choose again
                except Exception as e:
                    results[index] = (e, None)
                    continue
                filed_as[index] = number
                results[index] = (Placement.RENAMED if number else Placement.WROTE, target)
    return [results[index] for index in range(len(pairs))]


def _find_filed(src, name, taken, operation, dry_run, planned):
    """Number of the name under which src's content is already filed, or None."""
    for number in range(_MAX_RENAME_ATTEMPTS):
        candidate = name(number)
        if not taken(candidate):
            return None
        try:
            if dry_run:
                twin = candidate if candidate.exists() else planned[candidate]
                if files_identical(src, twin):
                    return number
            elif _already_filed(src, candidate, operation):
                return number
        except FileNotFoundError:
            if candidate.exists() or not src.exists():
                raise
            return None  # another worker just moved it away: the name is free now
    return None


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


def _rename_new(src, target):
    """Rename without ever replacing an existing target."""
    if os.name != 'nt' and os.path.exists(target):
        # shortcut: check-then-rename can race with other programs; os.rename refuses by itself on Windows
        raise FileExistsError(target)
    os.rename(src, target)


def _put(src, target, operation):
    """Move or copy src to the free name `target`, never leaving a partial file under it."""
    if operation == 'move':
        try:
            _rename_new(src, target)
            return
        except FileExistsError:
            raise
        except OSError:
            pass  # different drive; fall back to copy then delete

    tmp = target.parent / f"{_TEMP_PREFIX}{uuid4().hex}"
    try:
        shutil.copy2(src, tmp)
        if operation == 'move':
            _flush_to_disk(tmp)  # the original is deleted below
        _rename_new(tmp, target)
    except BaseException:
        try:
            _remove(tmp)
        except OSError:
            pass
        raise
    if operation == 'move':
        _remove(src)


def remove_stale_temp_files(dest_folder):
    """Delete partial copies left by a run that was killed. One in use is locked by Windows."""
    for pattern in ('*', '*/*'):
        for tmp in Path(dest_folder).glob(f"{pattern}/{_TEMP_PREFIX}*"):
            try:
                _remove(tmp)
            except OSError:
                pass


def organize_files(files, dest_folder, metadata_by_path, operation='copy', dry_run=False,
                   tag_order=None, use_earliest=False, planned=None):
    """File each path under dest_folder/YYYY/MM using its already-extracted metadata.

    Returns (source_path, Placement, final_path) per file, or (source_path,
    exception, None) for one that could not be placed. Files with the same
    source folder and base name keep sharing a name (see place_group).
    """
    dest_folder = Path(dest_folder)
    groups = {}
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
        groups.setdefault((related_key(file_path), dest_path.parent), []).append((file_path, dest_path))

    results = []
    for pairs in groups.values():
        placed = place_group(pairs, operation, dry_run, planned)
        for (file_path, _), (outcome, final_path) in zip(pairs, placed):
            if isinstance(outcome, Exception):
                results.append((str(file_path), outcome, None))
                continue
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
