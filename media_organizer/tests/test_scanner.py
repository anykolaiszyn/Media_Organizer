import pytest
from media_organizer.app.scanner import scan_media_files
from media_organizer.app.config import SUPPORTED_FORMATS
from pathlib import Path
import tempfile


def test_scan_media_files_finds_supported(tmp_path):
    # Create test files
    img = tmp_path / 'photo.jpg'
    vid = tmp_path / 'video.mp4'
    txt = tmp_path / 'note.txt'
    img.write_bytes(b'fake')
    vid.write_bytes(b'fake')
    txt.write_bytes(b'fake')
    # Create subfolder
    sub = tmp_path / 'sub'
    sub.mkdir()
    sub_img = sub / 'subphoto.jpeg'
    sub_img.write_bytes(b'fake')
    # Scan
    found = scan_media_files(str(tmp_path))
    assert str(img) in found
    assert str(vid) in found
    assert str(sub_img) in found
    assert str(txt) not in found


def test_scan_stops_when_cancelled(tmp_path):
    for i in range(5):
        (tmp_path / f'{i}.jpg').write_bytes(b'x')
    checks = iter([False, False, True])

    found = scan_media_files(str(tmp_path), cancel_flag=lambda: next(checks))

    assert len(found) == 2


def test_scan_reports_what_it_leaves_behind(tmp_path, monkeypatch):
    import os
    from media_organizer.app.scanner import ScanReport
    for name in ('a.jpg', 'b.mov', 'c.pdf', 'd.pdf', 'README', '._a.jpg', '.DS_Store'):
        (tmp_path / name).write_bytes(b'x')
    locked = tmp_path / 'locked'
    locked.mkdir()
    real = os.scandir

    def scandir(path):
        if str(path) == str(locked):
            raise PermissionError(13, 'Access is denied', str(path))
        return real(path)
    monkeypatch.setattr(os, 'scandir', scandir)

    report = ScanReport()
    scan_media_files(str(tmp_path), formats=['.jpg'], report=report)

    assert report.left_behind == {'.mov': 1, '.pdf': 2, 'no extension': 1}
    assert [e.filename for e in report.unread_folders] == [str(locked)]


def test_scan_skips_the_recycle_bin_and_does_not_follow_links(tmp_path):
    import subprocess
    import sys
    from media_organizer.app.scanner import ScanReport, scan_media_files_iter
    source, elsewhere = tmp_path / 'src', tmp_path / 'elsewhere'
    for folder in (source / '$RECYCLE.BIN' / 'S-1', source / 'System Volume Information', elsewhere):
        folder.mkdir(parents=True)
        (folder / 'deleted.jpg').write_bytes(b'x')
    (source / 'a.jpg').write_bytes(b'x')
    if sys.platform.startswith('win'):
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(source / 'link'), str(elsewhere)],
                       check=True, capture_output=True)

    report = ScanReport()
    assert scan_media_files(str(source), report=report) == [str(source / 'a.jpg')]
    assert list(scan_media_files_iter(str(source))) == [str(source / 'a.jpg')]
    if sys.platform.startswith('win'):
        assert report.linked_folders == [str(source / 'link')]
