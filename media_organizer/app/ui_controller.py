import threading
import time
import atexit
import os
from collections import Counter
from pathlib import Path
from .scanner import ScanReport, group_related, scan_media_files
from .organizer import SPECIAL_FOLDERS, Placement, organize_files, remove_stale_temp_files
from .metadata_extractor import extract_metadata_batch
from .logger import logger
from .batch_results_db import BatchResultsDB
from .utils import check_source_dest_overlap, keep_awake, printable, space_shortage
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


def _chunk_groups(groups, chunk_size):
    """Split into chunks of about chunk_size files, never splitting a group."""
    chunks = []
    room = 0
    for group in groups:
        if len(group) > room:
            chunks.append([])
            room = chunk_size
        chunks[-1].append(group)
        room -= len(group)
    return chunks


class MediaOrganizerController:
    def __init__(self):
        self.cancel_flag = False
        self._lock = threading.Lock()
        self.batch_db = None
        self.counts = Counter()   # of the current or last batch, by status
        self.special = Counter()  # files placed per folder in SPECIAL_FOLDERS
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
                       formats=None, max_workers=None, emit=None, confirm=None):
        """Organize files concurrently, publishing progress as events.

        `emit` is called with batch_events objects from both this thread and
        the worker threads, so it must be thread-safe. queue.Queue.put is.
        `confirm(text)` decides whether to go on when the files may not fit.
        """
        with keep_awake():
            self._organize_batch(source, dest, operation, dry_run, tag_order, use_earliest,
                                 formats, max_workers, emit or (lambda event: None), confirm)

    def _organize_batch(self, source, dest, operation, dry_run, tag_order, use_earliest,
                        formats, max_workers, emit, confirm):
        self.cancel_flag = False
        self.counts, self.special = Counter(), Counter()
        check_source_dest_overlap(source, dest)
        if self.batch_db:
            self.batch_db.clear()
        else:
            self.batch_db = BatchResultsDB()

        report = ScanReport()
        files = scan_media_files(source, formats=formats, cancel_flag=lambda: self.cancel_flag, report=report)
        groups, follows = group_related(files, report)
        total = sum(len(group) for group in groups)
        emit(Scanned(total, dict(report.left_behind), len(report.unread_folders), len(report.dvd_folders)))
        for error in report.unread_folders:
            emit(LogLine(f"ERROR: folder could not be opened, its files were not sorted: {error}"))
        for folder in report.dvd_folders:
            emit(LogLine(f"DVD folder left as it is, so the disc still plays: {folder}"))
        for folder in report.linked_folders:
            emit(LogLine(f"Link to another folder not followed: {folder}"))
        if report.left_behind:
            emit(LogLine(f"Not sorted (type not supported or not selected): {describe_left_behind(report.left_behind)}"))

        max_workers = self._resolve_max_workers(max_workers)
        emit(LogLine(f"Using up to {max_workers} concurrent workers for batch processing."))

        try:
            chunk_size = max(1, int(os.environ.get('MEDIA_ORGANIZER_CHUNK_SIZE', 200)))
        except (ValueError, TypeError):
            chunk_size = 200
        chunks = _chunk_groups(groups, chunk_size)

        shortage = None if self.cancel_flag else space_shortage(
            [f for group in groups for f in group], source, dest, operation)
        if shortage:
            needed, free = (f"{n / 1e9:.1f} GB" for n in shortage)
            warning = (f"These files need about {needed}, but the destination drive has only {free} free. "
                       "Files that are already there need no extra space.")
            emit(LogLine(f"WARNING: {warning}"))
            if confirm and not dry_run and not confirm(warning + "\n\nContinue anyway?"):
                self.cancel_flag = True
        if not dry_run:
            remove_stale_temp_files(dest)

        counts, special = self.counts, self.special
        planned = {}  # names a dry run has given out
        completed = 0
        start_time = time.time()

        def record(path, status, destination, error):
            # BatchResultsDB shares one sqlite3 connection across worker
            # threads; concurrent access without this lock raises
            # sqlite3.InterfaceError ("bad parameter or other API misuse").
            with self._lock:
                self.batch_db.insert_result(
                    printable(path), operation, status, destination and printable(destination),
                    error=error and printable(error))
            return status, printable(path), error

        def organize_group(group, metadata_by_path):
            """Place files that belong together; returns (status, path, error) for each."""
            if self.cancel_flag:
                return [record(f, 'cancelled', None, 'Batch cancelled') for f in group]

            done = []
            to_place = []
            for f in group:
                emit(FileStarted(printable(f)))
                metadata = metadata_by_path.get(f, {})
                if 'error' not in metadata:
                    to_place.append(f)
                elif metadata.get('type') == 'unreadable':
                    # Filed under unreadable/; keep the reason for the summary/export.
                    emit(LogLine(f"UNREADABLE: {printable(f)}: {metadata['error']}"))
                    to_place.append(f)
                else:
                    emit(LogLine(f"ERROR: {printable(f)}: {metadata['error']}"))
                    done.append(record(f, 'error', None, metadata['error']))
            if not to_place:
                return done

            try:
                results = organize_files(
                    to_place, dest, metadata_by_path, operation, dry_run=dry_run,
                    tag_order=tag_order, use_earliest=use_earliest, planned=planned)
            except Exception as e:
                results = [(f, e, None) for f in to_place]
            for f, outcome, destination in results:
                if isinstance(outcome, Exception):
                    if os.environ.get('MEDIA_ORGANIZER_DEBUG'):
                        raise outcome
                    error = f"{type(outcome).__name__}: {outcome}"
                    emit(LogLine(f"ERROR: {printable(f)}: {error}"))
                    done.append(record(f, 'error', None, error))
                    continue
                folder = Path(destination).parent.name
                if folder in SPECIAL_FOLDERS and outcome is not Placement.SKIPPED_IDENTICAL:
                    with self._lock:
                        special[folder] += 1
                done.append(record(f, outcome.value, destination, metadata_by_path.get(f, {}).get('error')))
            return done

        files_extracted = 0
        for chunk_index, chunk in enumerate(chunks):
            if self.cancel_flag:
                break
            # Not forwarding `emit` into extract_metadata_batch here: called
            # once per outer chunk, its own internal view is always "chunk 1
            # of 1" -- meaningless for a UI showing progress across the whole
            # batch. Compute that from this loop's own position instead.
            metadata_by_path = extract_metadata_batch(
                [f for group in chunk for f in group if f not in follows],
                chunk_size=chunk_size, cancel_flag=lambda: self.cancel_flag)
            if self.cancel_flag:
                break
            for group in chunk:
                for f in group:
                    if f in follows:  # a sidecar goes wherever its photo goes
                        metadata_by_path[f] = metadata_by_path.get(follows[f], {})
            files_extracted += sum(len(group) for group in chunk)
            emit(ExtractionProgress(
                chunks_done=chunk_index + 1, chunks_total=len(chunks),
                files_done=files_extracted, files_total=total,
            ))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(organize_group, group, metadata_by_path) for group in chunk]
                for future in as_completed(futures):
                    for status, path, error in future.result():
                        completed += 1
                        with self._lock:
                            counts[status] += 1
                        elapsed = time.time() - start_time
                        eta = int((elapsed / completed) * (total - completed))
                        outcome = status if status not in ('error', 'cancelled') else None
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
