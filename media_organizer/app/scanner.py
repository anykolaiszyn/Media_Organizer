from pathlib import Path
from .config import SUPPORTED_FORMATS
from .utils import is_supported_file


def scan_media_files(source_folder, formats=None, cancel_flag=None):
    """Synchronous: returns all matching files as a list (those found so far if cancelled)."""
    if formats is None:
        formats = SUPPORTED_FORMATS
    source = Path(source_folder)
    found = []
    for p in source.rglob('*'):
        if cancel_flag and cancel_flag():
            break
        if is_supported_file(p, formats):
            found.append(str(p))
    return found

def scan_media_files_iter(source_folder, formats=None, progress_callback=None, cancel_flag=None):
    """Async/generator: yields files as they are found, supports progress and cancellation."""
    if formats is None:
        formats = SUPPORTED_FORMATS
    source = Path(source_folder)
    all_files = list(source.rglob('*'))
    total = len(all_files)
    for idx, p in enumerate(all_files):
        if cancel_flag and cancel_flag():
            break
        if is_supported_file(p, formats):
            yield str(p)
        if progress_callback:
            progress_callback(100 * (idx + 1) / total if total else 100)
