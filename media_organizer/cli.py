import argparse
import sys

from media_organizer.app.ui_controller import MediaOrganizerController
from media_organizer.app.batch_events import LogLine, Finished
from media_organizer.app.config import DEFAULT_DATE_TAGS
from media_organizer.app.logger import logger
from media_organizer.app.exiftool_check import check_exiftool
from media_organizer.app.utils import check_source_dest_overlap

def main():
    # Redirected output uses the ANSI codepage; an unprintable file name must not stop the run.
    sys.stdout.reconfigure(errors='replace')
    parser = argparse.ArgumentParser(description="Photo & Video Media Organizer CLI")
    parser.add_argument('--source', required=True, help='Source folder')
    parser.add_argument('--dest', required=True, help='Destination folder')
    parser.add_argument('--move', action='store_true', help='Move files instead of copying')
    parser.add_argument('--dry-run', action='store_true', help='Preview actions without making changes')
    parser.add_argument('--tags', nargs='+', default=DEFAULT_DATE_TAGS, help='Metadata tag order')
    args = parser.parse_args()

    if not check_exiftool():
        exit(1)

    def emit(event):
        if isinstance(event, LogLine):
            logger.info(event.text)
        elif isinstance(event, Finished):
            logger.info(f"Done: {dict(event.counts)}")

    try:
        check_source_dest_overlap(args.source, args.dest)
    except ValueError as e:
        logger.error(str(e))
        exit(2)

    # Same pipeline as the GUI: chunked extraction, unreadable files left in place.
    MediaOrganizerController().organize_batch(
        args.source, args.dest, 'move' if args.move else 'copy', args.dry_run,
        args.tags, False, emit=emit,
    )

if __name__ == "__main__":
    main()
