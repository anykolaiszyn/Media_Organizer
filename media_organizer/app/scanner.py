import os
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from .config import SUPPORTED_FORMATS
from .utils import is_supported_file

# System clutter nobody would miss; reporting it would bury the files that matter.
_CLUTTER = {'.ds_store', 'thumbs.db', 'desktop.ini'}


@dataclass
class ScanReport:
    """What a scan did not return, so nobody erases a source that still holds files."""
    left_behind: Counter = field(default_factory=Counter)  # extension -> count
    unread_folders: list = field(default_factory=list)     # OSError per folder


def _walk_files(source, report):
    for folder, _, names in os.walk(source, onerror=report.unread_folders.append):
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
