"""Collision-safe file placement.

The organizer must never lose a photo. Two distinct files that want the same
destination name must both survive; the same photo arriving twice must not be
duplicated. These are the guarantees that make repeated "top up" runs safe.
"""
from concurrent.futures import ThreadPoolExecutor

import pytest

from media_organizer.app.organizer import Placement, place_file
from media_organizer.app.utils import files_identical


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class TestFilesIdentical:
    def test_identical_content(self, tmp_path):
        a = write(tmp_path / 'a.jpg', b'same bytes')
        b = write(tmp_path / 'b.jpg', b'same bytes')
        assert files_identical(a, b) is True

    def test_same_size_different_content(self, tmp_path):
        a = write(tmp_path / 'a.jpg', b'aaaa')
        b = write(tmp_path / 'b.jpg', b'bbbb')
        assert files_identical(a, b) is False

    def test_different_size(self, tmp_path):
        a = write(tmp_path / 'a.jpg', b'short')
        b = write(tmp_path / 'b.jpg', b'considerably longer content')
        assert files_identical(a, b) is False


class TestPlaceFile:
    @pytest.mark.parametrize('operation', ['move', 'copy'])
    def test_file_already_at_its_destination_is_kept(self, tmp_path, operation):
        # Sorting a library in place: comparing a file to itself must not count
        # as "identical duplicate, delete the source".
        src = write(tmp_path / '2026' / '07' / 'IMG.jpg', b'only copy')
        outcome, final = place_file(src, src, operation)
        assert outcome is Placement.SKIPPED_IDENTICAL
        assert src.read_bytes() == b'only copy'

    def test_previously_renamed_file_is_kept_when_resorted_in_place(self, tmp_path):
        other = write(tmp_path / '07' / 'IMG.jpg', b'a different photo')
        src = write(tmp_path / '07' / 'IMG_1.jpg', b'only copy')
        outcome, final = place_file(src, other, 'move')
        assert outcome is Placement.SKIPPED_IDENTICAL and final == src
        assert src.read_bytes() == b'only copy'
        assert other.read_bytes() == b'a different photo'

    def test_writes_to_a_free_path(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'photo')
        dest = tmp_path / 'lib' / '2022' / '01' / 'IMG.jpg'

        outcome, final = place_file(src, dest, operation='copy')

        assert outcome is Placement.WROTE
        assert final == dest
        assert dest.read_bytes() == b'photo'

    def test_skips_when_an_identical_file_is_already_there(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'photo')
        dest = write(tmp_path / 'lib' / 'IMG.jpg', b'photo')

        outcome, final = place_file(src, dest, operation='copy')

        assert outcome is Placement.SKIPPED_IDENTICAL
        assert final == dest
        assert [p.name for p in dest.parent.iterdir()] == ['IMG.jpg']

    def test_renames_when_a_different_file_holds_the_name(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'new photo')
        dest = write(tmp_path / 'lib' / 'IMG.jpg', b'old photo')

        outcome, final = place_file(src, dest, operation='copy')

        assert outcome is Placement.RENAMED
        assert final == tmp_path / 'lib' / 'IMG_1.jpg'
        assert final.read_bytes() == b'new photo'
        assert dest.read_bytes() == b'old photo'

    def test_rename_keeps_counting_past_an_occupied_suffix(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'third distinct')
        dest = write(tmp_path / 'lib' / 'IMG.jpg', b'first')
        write(tmp_path / 'lib' / 'IMG_1.jpg', b'second')

        outcome, final = place_file(src, dest, operation='copy')

        assert outcome is Placement.RENAMED
        assert final.name == 'IMG_2.jpg'

    def test_move_removes_the_source(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'photo')
        dest = tmp_path / 'lib' / 'IMG.jpg'

        outcome, final = place_file(src, dest, operation='move')

        assert outcome is Placement.WROTE
        assert not src.exists()
        assert final.read_bytes() == b'photo'

    def test_move_removes_a_source_already_filed_identically(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'photo')
        dest = write(tmp_path / 'lib' / 'IMG.jpg', b'photo')

        outcome, _ = place_file(src, dest, operation='move')

        assert outcome is Placement.SKIPPED_IDENTICAL
        assert not src.exists()
        assert dest.read_bytes() == b'photo'

    def test_copy_keeps_a_source_already_filed_identically(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'photo')
        dest = write(tmp_path / 'lib' / 'IMG.jpg', b'photo')

        place_file(src, dest, operation='copy')

        assert src.exists()

    def test_dry_run_mutates_nothing(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'photo')
        dest = tmp_path / 'lib' / 'IMG.jpg'

        outcome, final = place_file(src, dest, operation='move', dry_run=True)

        assert outcome is Placement.WROTE
        assert final == dest
        assert src.exists()
        assert not dest.parent.exists()

    def test_dry_run_still_reports_an_identical_file_as_skipped(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'photo')
        dest = write(tmp_path / 'lib' / 'IMG.jpg', b'photo')

        outcome, _ = place_file(src, dest, operation='move', dry_run=True)

        assert outcome is Placement.SKIPPED_IDENTICAL
        assert src.exists()

    def test_placing_the_same_source_twice_is_idempotent(self, tmp_path):
        src = write(tmp_path / 'src' / 'IMG.jpg', b'photo')
        dest = tmp_path / 'lib' / 'IMG.jpg'

        first, _ = place_file(src, dest, operation='copy')
        second, _ = place_file(src, dest, operation='copy')

        assert first is Placement.WROTE
        assert second is Placement.SKIPPED_IDENTICAL
        assert [p.name for p in dest.parent.iterdir()] == ['IMG.jpg']


class TestConcurrentPlacement:
    def test_distinct_files_sharing_a_name_all_survive(self, tmp_path):
        """The race the old exists()-then-write logic lost files to."""
        lib = tmp_path / 'lib'
        count = 24
        sources = [
            write(tmp_path / 'src' / str(i) / 'IMG.jpg', f'photo-{i:02d}'.encode())
            for i in range(count)
        ]

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda s: place_file(s, lib / 'IMG.jpg', operation='copy'), sources))

        written = sorted(p.read_bytes() for p in lib.iterdir() if p.is_file())
        assert written == sorted(f'photo-{i:02d}'.encode() for i in range(count))

    def test_identical_files_racing_for_a_name_are_deduped_to_one(self, tmp_path):
        """Idempotency must survive concurrency, not just sequential re-runs."""
        lib = tmp_path / 'lib'
        count = 16
        sources = [
            write(tmp_path / 'src' / str(i) / 'IMG.jpg', b'the very same photo')
            for i in range(count)
        ]

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = [
                outcome for outcome, _ in
                pool.map(lambda s: place_file(s, lib / 'IMG.jpg', operation='copy'), sources)
            ]

        assert [p.name for p in lib.iterdir()] == ['IMG.jpg']
        assert outcomes.count(Placement.WROTE) == 1
        assert outcomes.count(Placement.SKIPPED_IDENTICAL) == count - 1

    def test_leaves_no_temp_files_behind(self, tmp_path):
        lib = tmp_path / 'lib'
        sources = [
            write(tmp_path / 'src' / str(i) / 'IMG.jpg', f'photo-{i}'.encode())
            for i in range(8)
        ]

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda s: place_file(s, lib / 'IMG.jpg', operation='copy'), sources))

        assert [p.name for p in lib.iterdir() if p.name.startswith('.mo_tmp')] == []

    def test_twins_swapping_folders_never_delete_each_other(self, tmp_path):
        """In-place re-sort: each file's destination holds the other, identical file."""
        for i in range(40):
            a = write(tmp_path / str(i) / '01' / 'a.jpg', b'x' * 1_000_000)
            b = write(tmp_path / str(i) / '02' / 'a.jpg', b'x' * 1_000_000)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(place_file, a, b, 'move'), pool.submit(place_file, b, a, 'move')]
            [f.result() for f in futures]
            assert a.exists() or b.exists()


class TestMoveToAnotherDrive:
    @pytest.fixture(autouse=True)
    def other_drive(self, monkeypatch):
        """os.replace refuses to cross drives; only the final temp-file rename works."""
        import os
        real = os.replace

        def replace(src, dst):
            if '.mo_tmp_' not in str(src):
                raise OSError(18, 'different drive')
            real(src, dst)
        monkeypatch.setattr('media_organizer.app.organizer.os.replace', replace)

    def test_copy_is_on_disk_before_the_original_goes(self, tmp_path, monkeypatch):
        src = write(tmp_path / 'src' / 'a.jpg', b'photo')
        flushed = []
        import os
        real = os.fsync
        monkeypatch.setattr('media_organizer.app.organizer.os.fsync',
                            lambda fd: (flushed.append(src.exists()), real(fd)))

        place_file(src, tmp_path / 'lib' / 'a.jpg', 'move')

        assert flushed == [True] and not src.exists()

    def test_original_survives_when_the_drive_fails_to_flush(self, tmp_path, monkeypatch):
        def unplugged(fd):
            raise OSError(5, 'device not ready')
        monkeypatch.setattr('media_organizer.app.organizer.os.fsync', unplugged)
        src = write(tmp_path / 'src' / 'a.jpg', b'photo')

        with pytest.raises(OSError):
            place_file(src, tmp_path / 'lib' / 'a.jpg', 'move')

        assert src.read_bytes() == b'photo'
        assert list((tmp_path / 'lib').iterdir()) == []

    def test_read_only_file_moves_and_stays_read_only(self, tmp_path):
        import os
        src = write(tmp_path / 'src' / 'a.jpg', b'photo')
        src.chmod(0o444)

        _, final = place_file(src, tmp_path / 'lib' / 'a.jpg', 'move')

        assert not src.exists() and final.read_bytes() == b'photo'
        assert not os.access(final, os.W_OK)
        final.chmod(0o666)
