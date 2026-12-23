import threading
import time
import atexit
import os
from collections import Counter
from pathlib import Path
from .scanner import ScanReport, scan_media_files
from .organizer import SPECIAL_FOLDERS, Placement, organize_files
from .metadata_extractor import extract_metadata_batch
from .logger import logger
from .batch_results_db import BatchResultsDB
from .utils import check_source_dest_overlap
from .batch_events import (
    Scanned, FileStarted, FileDone, LogLine, Finished,
    ScanProgress, ScanFound, ScanFinished, ExtractionProgress,
)
from concurrent.futures import ThreadPoolExecutor, as_completed

def describe_left_behind(left_behind):
    """{'.pdf': 3, '.cr3': 1} -> '4 files (.pdf 3, .cr3 1)', most common first."""
    kinds = Counter(left_behind).most_common()
    listed = ', '.join(f"{ext} {n}" for ext, n in kinds[:8])
    more = f", {len(kinds) - 8} more types" if len(kinds) > 8 else ''
    total = sum(left_behind.values())
    return f"{total} file{'s' if total != 1 else ''} ({listed}{more})"


class MediaOrganizerController:
    def __init__(self):
        self.cancel_flag = False
        self._lock = threading.Lock()
        self.batch_db = None
        atexit.register(BatchResultsDB.cleanup_old_temp_dbs)

    def scan_media_files_async(self, source, formats=None, emit=None):
        """Scan in a background thread, publishing events. Returns immediately."""
        emit = emit or (lambda event: None)
        from .scanner import scan_media_files_iter
        self.cancel_flag = False

        def worker():
            found = 0
            for path in scan_media_files_iter(
                source,
                formats=formats,
                progress_callback=lambda pct: emit(ScanProgress(pct)),
                cancel_flag=lambda: self.cancel_flag,
            ):
                found += 1
                emit(ScanFound(path, found))
            emit(ScanFinished(found))

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _resolve_max_workers(requested):
        if requested is None:
            try:
                requested = int(os.environ.get('MEDIA_ORGANIZER_MAX_WORKERS', 3))
            except (ValueError, TypeError):
                requested = 3
        return max(1, requested)

    def organize_batch(self, source, dest, operation, dry_run, tag_order, use_earliest,
                       formats=None, max_workers=None, emit=None):
        """Organize files concurrently, publishing progress as events.

        `emit` is called with batch_events objects from both this thread and
        the worker threads, so it must be thread-safe. queue.Queue.put is.
        """
        emit = emit or (lambda event: None)
        check_source_dest_overlap(source, dest)
        self.cancel_flag = False
        if self.batch_db:
            self.batch_db.clear()
        else:
            self.batch_db = BatchResultsDB()

        report = ScanReport()
        files = scan_media_files(source, formats=formats, cancel_flag=lambda: self.cancel_flag, report=report)
        total = len(files)
        emit(Scanned(total, dict(report.left_behind), len(report.unread_folders)))
        for error in report.unread_folders:
            emit(LogLine(f"ERROR: folder could not be opened, its files were not sorted: {error}"))
        if report.left_behind:
            emit(LogLine(f"Not sorted (type not supported or not selected): {describe_left_behind(report.left_behind)}"))

        max_workers = self._resolve_max_workers(max_workers)
        emit(LogLine(f"Using up to {max_workers} concurrent workers for batch processing."))

        try:
            chunk_size = max(1, int(os.environ.get('MEDIA_ORGANIZER_CHUNK_SIZE', 200)))
        except (ValueError, TypeError):
            chunk_size = 200
        chunks = [files[i:i + chunk_size] for i in range(0, len(files), chunk_size)]

        counts = Counter()
        special = Counter()
        planned = {}  # names a dry run has given out
        completed = 0
        start_time = time.time()

        def organize_one(file_path, metadata_by_path):
            if self.cancel_flag:
                if self.batch_db is not None:
                    with self._lock:
                        self.batch_db.insert_result(
                            file_path, operation, 'cancelled', None, error='Batch cancelled')
                return 'cancelled', file_path, None, None

            emit(FileStarted(file_path))
            metadata = metadata_by_path.get(file_path, {})
            error = None
            outcome = None
            destination = None
            if 'error' in metadata and metadata.get('type') != 'unreadable':
                status = 'error'
                error = metadata['error']
                emit(LogLine(f"ERROR: {file_path}: {error}"))
            else:
                if 'error' in metadata:
                    # Filed under unreadable/; keep the reason for the summary/export.
                    error = metadata['error']
                    emit(LogLine(f"UNREADABLE: {file_path}: {error}"))
                try:
                    results = organize_files(
                        [file_path], dest, metadata_by_path, operation, dry_run=dry_run,
                        tag_order=tag_order, use_earliest=use_earliest, planned=planned)
                    if results:
                        _, placement, destination = results[0]
                        outcome = placement.value
                        status = outcome
                        folder = Path(destination).parent.name
                        if folder in SPECIAL_FOLDERS and placement is not Placement.SKIPPED_IDENTICAL:
                            with self._lock:
                                special[folder] += 1
                    else:
                        status = 'error'
                        error = 'File was not placed'
                except Exception as e:
                    error = f"{type(e).__name__}: {e}"
                    status = 'error'
                    emit(LogLine(f"ERROR: {file_path}: {error}"))
                    if os.environ.get('MEDIA_ORGANIZER_DEBUG'):
                        raise

            if self.batch_db is not None:
                # BatchResultsDB shares one sqlite3 connection across worker
                # threads; concurrent access without this lock raises
                # sqlite3.InterfaceError ("bad parameter or other API misuse").
                with self._lock:
                    self.batch_db.insert_result(file_path, operation, status, destination, error=error)
            return status, file_path, outcome, error

        files_extracted = 0
        for chunk_index, chunk in enumerate(chunks):
            if self.cancel_flag:
                break
            # Not forwarding `emit` into extract_metadata_batch here: called
            # once per outer chunk, its own internal view is always "chunk 1
            # of 1" -- meaningless for a UI showing progress across the whole
            # batch. Compute that from this loop's own position instead.
            metadata_by_path = extract_metadata_batch(
                chunk, chunk_size=chunk_size, cancel_flag=lambda: self.cancel_flag)
            if self.cancel_flag:
                break
            files_extracted += len(chunk)
            emit(ExtractionProgress(
                chunks_done=chunk_index + 1, chunks_total=len(chunks),
                files_done=files_extracted, files_total=total,
            ))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(organize_one, f, metadata_by_path) for f in chunk]
                for future in as_completed(futures):
                    status, path, outcome, error = future.result()
                    with self._lock:
                        completed += 1
                        counts[status] += 1
                        elapsed = time.time() - start_time
                        eta = int((elapsed / completed) * (total - completed)) if completed else 0
                    emit(FileDone(path, outcome, error, completed, total, eta))
                    # Do NOT break here: ThreadPoolExecutor.__exit__ already
                    # blocks (shutdown(wait=True)) until every submitted
                    # future in THIS chunk finishes running, cancelled or
                    # not, so breaking early saves no wall-clock time -- it
                    # only stops us from counting results we're going to
                    # wait for anyway. Draining keeps counts[] accurate.

        if self.cancel_flag:
            emit(LogLine("Operation cancelled by user."))
        emit(Finished(dict(counts), self.cancel_flag, time.time() - start_time, dict(special)))

    def cancel(self):
        self.cancel_flag = True
        # Attempt to cancel ExifTool if running
        try:
            from .metadata_extractor import cancel_exiftool
            cancel_exiftool()
        except Exception as e:
            logger.info(f"[CANCEL] Error attempting to cancel ExifTool: {e}")
