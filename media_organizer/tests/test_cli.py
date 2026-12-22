"""The CLI runs the same chunked pipeline as the GUI (MediaOrganizerController.organize_batch)."""
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_cli_organizes_by_date(tmp_path):
    source = tmp_path / 'src'
    dest = tmp_path / 'lib'
    source.mkdir()
    (source / 'a.jpg').write_bytes(b'not a real jpg, exiftool will find no date tags')

    result = subprocess.run(
        [sys.executable, '-m', 'media_organizer.cli',
         '--source', str(source), '--dest', str(dest)],
        capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=60,
    )

    assert result.returncode == 0, result.stderr
    # No real date metadata in a fake file -> it lands in no_metadata, proving
    # the run went all the way through extraction and placement.
    assert (dest / 'no_metadata' / 'a.jpg').exists()


def test_cli_survives_names_the_console_encoding_cannot_print(tmp_path):
    source = tmp_path / 'src'
    source.mkdir()
    (source / 'tokyo_\u6771\u4eac.jpg').write_bytes(b'no date')

    result = subprocess.run(
        [sys.executable, '-m', 'media_organizer.cli',
         '--source', str(source), '--dest', str(tmp_path / 'lib')],
        capture_output=True, cwd=str(REPO_ROOT), timeout=60,
        env={**os.environ, 'PYTHONIOENCODING': 'cp1252'},
    )

    assert result.returncode == 0, result.stderr
    assert b"'wrote': 1" in result.stdout


def test_cli_fails_when_the_source_folder_is_missing(tmp_path):
    result = subprocess.run(
        [sys.executable, '-m', 'media_organizer.cli',
         '--source', str(tmp_path / 'unplugged'), '--dest', str(tmp_path / 'lib')],
        capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=60,
    )

    assert result.returncode == 2
    assert 'Source folder not found' in result.stdout
