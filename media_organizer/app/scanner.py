import os
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from .config import SUPPORTED_FORMATS
from .utils import is_supported_file

# System clutter nobody would miss; reporting it would bury the files that matter.
_CLUTTER = {'.ds_store', 'thumbs.db', 'desktop.ini'}
# Windows' own folders: sorting a whole drive must not bring deleted photos back.
_SYSTEM_FOLDERS = {'$recycle.bin', 'system volume information'}
# Edits stored next to a photo: Lightroom, RawTherapee, iPhone.
SIDECAR_FORMATS = ['.xmp', '.pp3', '.aae']


@dataclass
class ScanReport:
    """What a scan did not return, so nobody erases a source that still holds files."""
    left_behind: Counter = field(default_factory=Counter)  # extension -> count
    unread_folders: list = field(default_factory=list)     # OSError per folder
    dvd_folders: list = field(default_factory=list)        # left whole: a disc only plays in one piece
    linked_folders: list = field(default_factory=list)     # not followed: their files live elsewhere
    sidecars: list = field(default_factory=list)


def related_key(path):
    """Files with the same key belong together: IMG_1.cr2, IMG_1.jpg, IMG_1.xmp, IMG_1.jpg.xmp."""
    path = Path(path)
    name = Path(path.stem) if path.suffix.lower() in SIDECAR_FORMATS else Path(path.name)
    stem = name.stem if name.suffix.lower() in SUPPORTED_FORMATS else name.name
    return str(path.parent), stem.lower()


def group_related(files, report):
    """Return ([[path, ...], ...], {sidecar: the photo it follows}).

    Sidecars without a photo in the same folder are counted as left behind.
    """
    groups = {}
    for path in files:
        groups.setdefault(related_key(path), []).append(path)
    follows = {}
    for sidecar in report.sidecars:
        group = groups.get(related_key(sidecar))
        if group is None:
            report.left_behind[Path(sidecar).suffix.lower()] += 1
            continue
        named = [p for p in group if Path(p).name.lower() == Path(sidecar).stem.lower()]
        follows[sidecar] = (named or group)[0]
    for sidecar in follows:
        groups[related_key(sidecar)].append(sidecar)
    return list(groups.values()), follows


def _walk_files(source, report):
    is_junction = getattr(os.path, 'isjunction', lambda path: False)  # Python 3.12+
    for folder, subfolders, names in os.walk(source, onerror=report.unread_folders.append):
        linked = [d for d in subfolders
                  if os.path.islink(os.path.join(folder, d)) or is_junction(os.path.join(folder, d))]
        report.linked_folders += [os.path.join(folder, d) for d in linked]
        subfolders[:] = [d for d in subfolders if d not in linked and d.lower() not in _SYSTEM_FOLDERS]
        if any(name.lower() == 'video_ts.ifo' for name in names):
            report.dvd_folders.append(folder)
            continue
        for name in names:
            yield Path(folder, name)


def scan_media_files(source_folder, formats=None, cancel_flag=None, report=None):
    """Synchronous: returns all matching files as a list (those found so far if cancelled)."""
    if formats is None:
        formats = SUPPORTED_FORMATS
    report = report or ScanReport()
    found = []
    for p in _walk_files(source_folder, report):
        if cancel_flag and cancel_flag():
            break
        if is_supported_file(p, formats):
            found.append(str(p))
        elif is_supported_file(p, SIDECAR_FORMATS):
            report.sidecars.append(str(p))
        elif not p.name.startswith('._') and p.name.lower() not in _CLUTTER:
            report.left_behind[p.suffix.lower() or 'no extension'] += 1
    return found

def scan_media_files_iter(source_folder, formats=None, progress_callback=None, cancel_flag=None):
    """Async/generator: yields files as they are found, supports progress and cancellation."""
    if formats is None:
        formats = SUPPORTED_FORMATS
    all_files = list(_walk_files(source_folder, ScanReport()))
    total = len(all_files)
    for idx, p in enumerate(all_files):
        if cancel_flag and cancel_flag():
            break
        if is_supported_file(p, formats):
            yield str(p)
        if progress_callback:
            progress_callback(100 * (idx + 1) / total if total else 100)
