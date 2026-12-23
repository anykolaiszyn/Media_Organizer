import ctypes
import filecmp
import os
import re
import shutil
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import csv
from .logger import log

def write_csv_safe(file_path, header, rows):
    """Write rows to file_path as CSV.

    Uses the csv module so embedded quotes, commas, and newlines are escaped
    correctly -- ad-hoc f-string quoting breaks on any of those. Also guards
    against CSV/spreadsheet formula injection: a cell beginning with =, +,
    -, or @ is prefixed with a single quote, which Excel and LibreOffice
    both treat as "this is literal text," not a formula to evaluate.
    """
    def sanitize(value):
        text = '' if value is None else str(value)
        if text and text[0] in ('=', '+', '-', '@'):
            return "'" + text
        return text

    with open(file_path, 'w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(header)
        for row in rows:
            writer.writerow([sanitize(v) for v in row])

def ensure_dir(path):
    """Ensure a directory exists (like mkdir -p)."""
    Path(path).mkdir(parents=True, exist_ok=True)

def files_identical(a, b):
    """True when two files hold byte-identical content.

    Compares sizes before content and stops at the first differing byte, so it
    is cheaper than hashing when the answer is 'no'.
    """
    return filecmp.cmp(str(a), str(b), shallow=False)


def process_io_bytes():
    """Bytes this process has read and written so far, or None where Windows can't say."""
    if not sys.platform.startswith('win'):
        return None
    counters = (ctypes.c_ulonglong * 6)()  # IO_COUNTERS: 3 operation counts, then read/write/other bytes
    current_process = ctypes.c_void_p(-1)
    if not ctypes.windll.kernel32.GetProcessIoCounters(current_process, ctypes.byref(counters)):
        return None
    return counters[3] + counters[4]


@contextmanager
def keep_awake():
    """Stop Windows from going to sleep on its idle timer during a long run."""
    if not sys.platform.startswith('win'):
        yield
        return
    continuous, system_required = 0x80000000, 0x00000001
    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    set_state(ctypes.c_uint(continuous | system_required))
    try:
        yield
    finally:
        set_state(ctypes.c_uint(continuous))


def space_shortage(files, source, dest, operation):
    """(bytes needed, bytes free) when `files` may not fit in dest, else None."""
    existing = Path(dest).resolve()
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    if operation == 'move' and os.stat(source).st_dev == os.stat(existing).st_dev:
        return None  # a rename on the same drive needs no space
    needed = 0
    for path in files:
        try:
            needed += os.path.getsize(path)
        except OSError:
            pass  # reported when the file itself is processed
    try:
        free = shutil.disk_usage(existing).free
    except OSError:
        return None  # some network drives can't say
    return (needed, free) if needed > free else None


def printable(path):
    """Path as text that can always be stored and shown, even with a broken character in it."""
    return str(path).encode('utf-8', 'replace').decode('utf-8')


def use_real_pixels():
    """Draw sharp text on scaled screens instead of letting Windows stretch the window."""
    if sys.platform.startswith('win'):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass  # Windows 7


def check_source_dest_overlap(source, dest):
    """Raise ValueError if the source is missing or the destination sits strictly inside it.

    The source is scanned recursively, so a destination nested inside it would
    be re-scanned on every later run, re-processing already-filed photos. The
    same folder is allowed: that's an in-place re-sort, which is the point
    (place_file keeps files already at their destination). The reverse
    nesting (a staging folder inside the library) is harmless too.
    """
    src = Path(source).resolve()
    dst = Path(dest).resolve()
    if not src.is_dir():
        raise ValueError(f"Source folder not found: {src}")
    if dst != src and dst.is_relative_to(src):
        raise ValueError(
            f"Destination {dst} is inside source {src}. Every later run would "
            f"re-scan its own output. Choose a destination outside the source."
        )


def is_supported_file(path, supported_formats):
    """Check if file has a supported extension (ignoring macOS '._' AppleDouble sidecars)."""
    path = Path(path)
    return path.suffix.lower() in supported_formats and not path.name.startswith('._')

def parse_exif_date(date_str):
    """Parse ExifTool date string (YYYY:MM:DD or YYYY:MM:DD HH:MM:SS)."""
    if not date_str or not isinstance(date_str, str):
        return None
    try:
        # Some cameras pad with spaces: '2010: 1: 3 15:12:59'
        return datetime.strptime(re.sub(r':\s+', ':', date_str).split()[0], '%Y:%m:%d')
    except (ValueError, IndexError) as e:  # IndexError: whitespace-only string
        log(f"Invalid date format '{date_str}': {e}")
        return None
