from pathlib import Path
from media_organizer.app.organizer import Placement, organize_files
import pytest


def meta_for(path, date_str=None):
    return {path: ({"EXIF:CreateDate": date_str} if date_str else {})}


def test_organize_files_dry_run(tmp_path):
    f1 = tmp_path / 'a.jpg'
    f1.write_bytes(b'x')
    organize_files([str(f1)], tmp_path, meta_for(str(f1), '2022:01:02 12:00:00'),
                   operation='copy', dry_run=True)
    dest = tmp_path / '2022' / '01' / 'a.jpg'
    assert not dest.exists()


def test_organize_files_copy(tmp_path):
    f1 = tmp_path / 'a.jpg'
    f1.write_bytes(b'x')
    organize_files([str(f1)], tmp_path, meta_for(str(f1), '2022:01:02 12:00:00'),
                   operation='copy', dry_run=False)
    dest = tmp_path / '2022' / '01' / 'a.jpg'
    assert dest.exists()
    assert f1.exists()


def test_organize_files_move(tmp_path):
    f1 = tmp_path / 'a.jpg'
    f1.write_bytes(b'x')
    organize_files([str(f1)], tmp_path, meta_for(str(f1), '2022:01:02 12:00:00'),
                   operation='move', dry_run=False)
    dest = tmp_path / '2022' / '01' / 'a.jpg'
    assert dest.exists()
    assert not f1.exists()


def test_organize_files_no_date_goes_to_no_metadata(tmp_path):
    f1 = tmp_path / 'a.bad'
    f1.write_bytes(b'x')
    organize_files([str(f1)], tmp_path, meta_for(str(f1)), operation='copy', dry_run=False)
    dest = tmp_path / 'no_metadata' / 'a.bad'
    assert dest.exists()


def test_organize_files_is_idempotent_across_runs(tmp_path):
    src = tmp_path / 'src' / 'a.jpg'
    src.parent.mkdir()
    src.write_bytes(b'photo')
    dest = tmp_path / 'lib'
    metadata = meta_for(str(src), '2022:01:02 12:00:00')

    first = organize_files([str(src)], dest, metadata, operation='copy')
    second = organize_files([str(src)], dest, metadata, operation='copy')

    month = dest / '2022' / '01'
    assert [p.name for p in month.iterdir()] == ['a.jpg']
    assert [outcome for _, outcome, _ in first] == [Placement.WROTE]
    assert [outcome for _, outcome, _ in second] == [Placement.SKIPPED_IDENTICAL]


def test_organize_files_keeps_distinct_files_sharing_a_name(tmp_path):
    a = tmp_path / 'one' / 'a.jpg'
    a.parent.mkdir()
    a.write_bytes(b'first photo')
    b = tmp_path / 'two' / 'a.jpg'
    b.parent.mkdir()
    b.write_bytes(b'second photo')
    dest = tmp_path / 'lib'
    metadata = {**meta_for(str(a), '2022:01:02'), **meta_for(str(b), '2022:01:02')}

    organize_files([str(a), str(b)], dest, metadata, operation='copy')

    month = dest / '2022' / '01'
    assert sorted(p.name for p in month.iterdir()) == ['a.jpg', 'a_1.jpg']


def test_organize_files_uses_earliest_when_requested(tmp_path):
    f1 = tmp_path / 'a.jpg'
    f1.write_bytes(b'x')
    metadata = {str(f1): {
        "EXIF:CreateDate": "2022:06:15",
        "QuickTime:TrackCreateDate": "2020:01:01",
    }}

    organize_files([str(f1)], tmp_path, metadata, operation='copy',
                   tag_order=["CreateDate", "TrackCreateDate"], use_earliest=True)

    assert (tmp_path / '2020' / '01' / 'a.jpg').exists()


@pytest.mark.parametrize('operation', ['move', 'copy'])
def test_organize_files_leaves_an_unreadable_file_where_it_is(tmp_path, operation):
    """An error-shaped metadata dict (ExifTool failed on this file) says nothing
    about its date. Filing it under no_metadata/ would pull a correctly sorted
    file out of its year folder during an in-place re-sort, so it is left alone."""
    f1 = tmp_path / '2020' / '09' / 'a.jpg'
    f1.parent.mkdir(parents=True)
    f1.write_bytes(b'x')
    metadata = {str(f1): {
        "error": "ExifTool timed out extracting 1 file(s)",
        "type": "timeout",
    }}

    results = organize_files([str(f1)], tmp_path, metadata, operation=operation)

    assert results == []
    assert f1.exists()
    assert not (tmp_path / 'no_metadata').exists()


def test_organize_files_files_a_damaged_file_under_unreadable(tmp_path):
    """ExifTool itself said the file is bad (type 'unreadable'), unlike a
    timeout: that's a fact about the file, so it gets its own folder."""
    f1 = tmp_path / 'src' / 'a.jpg'
    f1.parent.mkdir()
    f1.write_bytes(b'x')
    metadata = {str(f1): {"error": "ExifTool: Entire file is binary zeros", "type": "unreadable"}}

    results = organize_files([str(f1)], tmp_path / 'lib', metadata, operation='move')

    assert results == [(str(f1), Placement.WROTE, str(tmp_path / 'lib' / 'unreadable' / 'a.jpg'))]
    assert (tmp_path / 'lib' / 'unreadable' / 'a.jpg').exists()
    assert not f1.exists()


def test_batch_files_an_all_zero_file_under_unreadable_and_records_why(tmp_path):
    from media_organizer.app.ui_controller import MediaOrganizerController
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'IMG_9942.JPG').write_bytes(b'\x00' * 4096)

    controller = MediaOrganizerController()
    controller.organize_batch(str(src), str(tmp_path / 'lib'), 'move', False, None, False)

    assert (tmp_path / 'lib' / 'unreadable' / 'IMG_9942.JPG').exists()
    [row] = controller.batch_db.fetch_results()
    assert 'binary zeros' in row[4]


def test_organize_files_extraction_failure_logs_warning(tmp_path, monkeypatch):
    """The fallback to no_metadata/ for a genuine extraction failure should not
    be silent: it must log a warning naming the file and the underlying error."""
    from media_organizer.app import organizer as organizer_module

    warnings = []
    monkeypatch.setattr(organizer_module.logger, 'warning', lambda msg: warnings.append(msg))

    f1 = tmp_path / 'a.jpg'
    f1.write_bytes(b'x')
    metadata = {str(f1): {
        "error": "ExifTool timed out extracting 1 file(s)",
        "type": "timeout",
    }}

    organize_files([str(f1)], tmp_path, metadata, operation='copy')

    assert len(warnings) == 1
    assert str(f1) in warnings[0]
    assert "ExifTool timed out extracting 1 file(s)" in warnings[0]


def test_a_file_with_only_the_placeholder_date_goes_to_no_metadata_not_unsorted(tmp_path):
    f1 = tmp_path / 'a.jpg'
    f1.write_bytes(b'x')
    metadata = {str(f1): {"EXIF:DateTimeOriginal": "0000:00:00 00:00:00"}}

    organize_files([str(f1)], tmp_path, metadata, operation='copy')

    assert (tmp_path / 'no_metadata' / 'a.jpg').exists()
    assert not (tmp_path / 'unsorted' / 'a.jpg').exists()


def test_a_failed_placement_reports_the_real_reason(tmp_path, monkeypatch):
    from media_organizer.app.batch_events import LogLine
    from media_organizer.app.ui_controller import MediaOrganizerController

    def disk_full(*args, **kwargs):
        raise OSError(28, 'No space left on device')

    monkeypatch.setattr('media_organizer.app.organizer._put', disk_full)
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'a.jpg').write_bytes(b'x')

    events = []
    controller = MediaOrganizerController()
    controller.organize_batch(str(src), str(tmp_path / 'lib'), 'copy', False, None, False,
                              emit=events.append)

    [row] = controller.batch_db.fetch_results()
    controller.batch_db.close()
    assert row[2] == 'error' and 'No space left' in row[4]
    assert any('No space left' in e.text for e in events if isinstance(e, LogLine))


def test_batch_reports_destinations_and_special_folders(tmp_path):
    from media_organizer.app.batch_events import Finished
    from media_organizer.app.ui_controller import MediaOrganizerController
    src, lib = tmp_path / 'src', tmp_path / 'lib'
    src.mkdir()
    (src / 'zeros.jpg').write_bytes(b'\x00' * 4096)
    (src / 'undated.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')

    events = []
    controller = MediaOrganizerController()
    controller.organize_batch(str(src), str(lib), 'copy', True, None, False, emit=events.append)
    rows = controller.batch_db.export_rows()
    controller.batch_db.close()

    assert {r[3] for r in rows} == {str(lib / 'unreadable' / 'zeros.jpg'), str(lib / 'no_metadata' / 'undated.svg')}
    [finished] = [e for e in events if isinstance(e, Finished)]
    assert finished.special == {'unreadable': 1, 'no_metadata': 1}


def test_dry_run_predicts_duplicates_and_renames_within_the_source(tmp_path):
    from media_organizer.app.organizer import Placement as P
    paths = []
    for folder, data in (('1', b'same'), ('2', b'same'), ('3', b'other')):
        p = tmp_path / folder / 'a.jpg'
        p.parent.mkdir()
        p.write_bytes(data)
        paths.append(str(p))
    metadata = {p: {'EXIF:CreateDate': '2022:01:02'} for p in paths}

    dry = organize_files(paths, tmp_path / 'lib', metadata, 'copy', dry_run=True, planned={})
    real = organize_files(paths, tmp_path / 'lib', metadata, 'copy')

    assert dry == real
    assert [r[1] for r in dry] == [P.WROTE, P.SKIPPED_IDENTICAL, P.RENAMED]


def _run(src, lib, operation='move', **kwargs):
    from media_organizer.app.ui_controller import MediaOrganizerController
    events = []
    controller = MediaOrganizerController()
    controller.organize_batch(str(src), str(lib), operation, False, None, False, emit=events.append, **kwargs)
    rows = controller.batch_db.export_rows()
    controller.batch_db.close()
    return events, rows


def test_batch_keeps_sidecars_with_their_photo_and_dvds_whole(tmp_path):
    src, lib = tmp_path / 'src', tmp_path / 'lib'
    disc = src / 'disc' / 'VIDEO_TS'
    disc.mkdir(parents=True)
    for name in ('VIDEO_TS.IFO', 'VTS_01_0.IFO', 'VTS_01_1.VOB'):
        (disc / name).write_bytes(b'x')
    (src / 'a.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    for name in ('a.svg.pp3', 'a.xmp', 'orphan.xmp'):
        (src / name).write_text(name)

    events, _ = _run(src, lib)

    assert sorted(p.name for p in (lib / 'no_metadata').iterdir()) == ['a.svg', 'a.svg.pp3', 'a.xmp']
    assert len(list(disc.iterdir())) == 3
    assert events[0].dvd_folders == 1 and events[0].left_behind == {'.xmp': 1}
    assert events[0].total == 3 and events[-1].counts == {'wrote': 3}


def test_a_broken_file_name_does_not_stop_the_run(tmp_path):
    src, lib = tmp_path / 'src', tmp_path / 'lib'
    src.mkdir()
    (src / 'bad\ud83d.jpg').write_bytes(b'x')
    (src / 'good.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')

    events, rows = _run(src, lib)

    assert (lib / 'no_metadata' / 'good.svg').exists() and (src / 'bad\ud83d.jpg').exists()
    assert events[-1].counts == {'wrote': 1, 'error': 1}
    assert 'broken character' in rows[0][4]


@pytest.mark.parametrize('answer', [True, False])
def test_batch_asks_before_filling_the_drive(tmp_path, monkeypatch, answer):
    monkeypatch.setattr('media_organizer.app.ui_controller.space_shortage', lambda *a: (50e9, 30e9))
    src, lib = tmp_path / 'src', tmp_path / 'lib'
    src.mkdir()
    (src / 'a.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    asked = []

    events, _ = _run(src, lib, 'copy', confirm=lambda text: asked.append(text) or answer)

    assert '50.0 GB' in asked[0] and '30.0 GB' in asked[0]
    assert (lib / 'no_metadata' / 'a.svg').exists() is answer
    assert events[-1].cancelled is not answer
