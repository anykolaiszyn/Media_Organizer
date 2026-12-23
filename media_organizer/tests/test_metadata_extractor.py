"""Batch extraction: one ExifTool call per chunk, exact tag matching, real cancel."""
import json
import subprocess

import pytest

from media_organizer.app import batch_events as ev
from media_organizer.app.metadata_extractor import (
    cancel_exiftool,
    extract_metadata,
    extract_metadata_batch,
    select_datetime,
    select_earliest_datetime,
)


class FakeCompletedProcess:
    def __init__(self, stdout, returncode=0, stderr=""):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class FakePopen:
    """Stands in for subprocess.Popen: records the command, answers communicate()."""
    instances = []

    def __init__(self, cmd, stdout=None, stderr=None, text=None, startupinfo=None, **kwargs):
        # Paths arrive via a UTF-8 '-@' argfile; inline them like ExifTool does.
        argfile = cmd[cmd.index('-@') + 1]
        with open(argfile, encoding='utf-8') as f:
            self.cmd = cmd + f.read().split('\n')
        self.returncode = 0
        self.terminated = False
        self.killed = False
        FakePopen.instances.append(self)

    def communicate(self, timeout=None):
        raise NotImplementedError("set via monkeypatch per test")

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def _json_for(paths, extra=None):
    """Build the JSON array ExifTool -j would emit for these paths.

    Real ExifTool always reports SourceFile with forward slashes, even when
    given backslash-separated Windows paths as input -- so this fake
    deliberately does the same normalization, rather than echoing the input
    path unchanged. A fake that used the raw path (matching trivially on
    every platform) is exactly how a real slash-mismatch bug in the
    production matching code went undetected: see
    test_sourcefile_matching_survives_windows_backslash_normalization below.
    """
    extra = extra or {}
    return json.dumps([
        {"SourceFile": p.replace('\\', '/'), "DateTimeOriginal": "2024:01:02 03:04:05",
         **extra.get(p, {})}
        for p in paths
    ])


@pytest.fixture(autouse=True)
def reset_fake_popen():
    FakePopen.instances.clear()
    yield
    FakePopen.instances.clear()


def test_a_healthy_chunk_takes_exactly_one_popen_call(monkeypatch, tmp_path):
    paths = [str(tmp_path / f"{i}.jpg") for i in range(5)]

    def fake_communicate(self, timeout=None):
        return _json_for(paths), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata_batch(paths, chunk_size=10)

    assert len(FakePopen.instances) == 1
    # Canon stores local time in these tags; QuickTimeUTC would shift it to the day before.
    assert 'QuickTimeUTC' not in FakePopen.instances[0].cmd
    assert set(result.keys()) == set(paths)
    assert all("error" not in v for v in result.values())


def test_non_ascii_metadata_is_decoded_as_utf8(monkeypatch, tmp_path):
    # Real pipes, fake ExifTool: FakePopen skips decoding, which is how a
    # cp1252 default decode (crashing on e.g. 'č' = UTF-8 C4 8D) went unnoticed
    # and aborted entire batches on Windows.
    import sys
    path = str(tmp_path / "scan.tif")
    payload = json.dumps([{"SourceFile": path.replace('\\', '/'), "Description": "Kočka"}],
                         ensure_ascii=False).encode("utf-8")
    real_popen = subprocess.Popen

    def popen_writing_utf8(cmd, **kwargs):
        script = f"import sys; sys.stdout.buffer.write({payload!r})"
        return real_popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", popen_writing_utf8)

    result = extract_metadata_batch([path], chunk_size=10)

    assert result[path]["Description"] == "Kočka"


def test_non_ascii_paths_reach_exiftool_intact(monkeypatch, tmp_path):
    # On the command line Windows would turn '’' into '?' and ExifTool couldn't open the file.
    path = str(tmp_path / "Alexander’s iPhone" / "IMG_1.heic")

    def fake_communicate(self, timeout=None):
        assert "-charset" in self.cmd and "filename=utf8" in self.cmd
        assert path not in self.cmd[:self.cmd.index('-@')]
        return _json_for([c for c in self.cmd if c == path]), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata_batch([path], chunk_size=10)

    assert "error" not in result[path]


def test_per_file_exiftool_error_keeps_the_chunk_and_the_reason(monkeypatch, tmp_path):
    # ExifTool exits 1 when any file fails but still reports every file; one
    # all-zero JPG must not cost a bisection or hide ExifTool's reason.
    good, bad = str(tmp_path / "good.jpg"), str(tmp_path / "bad.jpg")

    def fake_communicate(self, timeout=None):
        self.returncode = 1
        extra = {bad: {"ExifTool:Error": "Entire file is binary zeros"}}
        return _json_for([good, bad], extra=extra), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata_batch([good, bad], chunk_size=10)

    assert len(FakePopen.instances) == 1
    assert "error" not in result[good]
    assert "Entire file is binary zeros" in result[bad]["error"]
    assert result[bad]["type"] == "unreadable"


def test_nonzero_exit_without_json_still_bisects(monkeypatch, tmp_path):
    paths = [str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")]

    def fake_communicate(self, timeout=None):
        self.returncode = 1
        return "", "boom"

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata_batch(paths, chunk_size=10)

    assert len(FakePopen.instances) == 3
    assert all("boom" in result[p]["error"] for p in paths)


def test_results_are_matched_by_sourcefile_not_position(monkeypatch, tmp_path):
    paths = [str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")]

    def fake_communicate(self, timeout=None):
        # Deliberately return them in reverse order, with a distinguishing
        # tag per file so a wrong match is actually detectable -- comparing
        # SourceFile back to the raw input path isn't reliable, since real
        # ExifTool normalizes separators (see the backslash test below).
        extra = {paths[0]: {"Marker": "a"}, paths[1]: {"Marker": "b"}}
        return _json_for(list(reversed(paths)), extra=extra), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata_batch(paths, chunk_size=10)

    assert "error" not in result[paths[0]] and "error" not in result[paths[1]]
    assert result[paths[0]]["Marker"] == "a"
    assert result[paths[1]]["Marker"] == "b"


def test_sourcefile_matching_survives_windows_backslash_normalization(monkeypatch):
    """Regression test: real ExifTool always reports SourceFile with forward
    slashes, even when given backslash-separated Windows paths as input.
    Matching results back to input paths by raw string equality silently
    failed for every file on Windows -- see the fix in _extract_chunk's
    normcase/normpath normalization. This test uses a hardcoded Windows-style
    path so it's unambiguous regardless of what platform runs the suite."""
    windows_path = r"C:\Users\alexn\Photos\PXL_20260321_201513869.mp4"

    def fake_communicate(self, timeout=None):
        # Exactly what real ExifTool does: forward slashes in SourceFile,
        # even though the input argument used backslashes.
        return json.dumps([{
            "SourceFile": "C:/Users/alexn/Photos/PXL_20260321_201513869.mp4",
            "QuickTime:CreateDate": "2026:03:21 20:15:23",
        }]), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata_batch([windows_path], chunk_size=10)

    assert "error" not in result[windows_path], (
        f"backslash path failed to match forward-slash SourceFile: {result[windows_path]}"
    )
    assert result[windows_path]["QuickTime:CreateDate"] == "2026:03:21 20:15:23"


def test_one_bad_file_is_isolated_by_bisection(monkeypatch, tmp_path):
    """A chunk that fails as a whole must not fail every file in it."""
    paths = [str(tmp_path / f"{i}.jpg") for i in range(4)]
    bad = paths[2]

    def fake_communicate(self, timeout=None):
        called_paths = [c for c in self.cmd if c in paths]
        if bad in called_paths and len(called_paths) > 1:
            raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=1)
        if called_paths == [bad]:
            raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=1)
        return _json_for(called_paths), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata_batch(paths, chunk_size=10)

    assert len(result) == 4
    assert "error" in result[bad]
    assert result[bad]["type"] == "timeout"
    for p in paths:
        if p != bad:
            assert "error" not in result[p]


def test_bisection_never_runs_two_popens_concurrently(monkeypatch, tmp_path):
    """Cancellation depends on at most one process being in flight at a time.

    Forces full bisection down to single files (any chunk with more than one
    real file path fails) so recursion is actually exercised, then checks no
    two communicate() calls were ever open at once.
    """
    paths = [str(tmp_path / f"{i}.jpg") for i in range(4)]
    concurrent = {"count": 0, "max": 0}

    def fake_communicate(self, timeout=None):
        concurrent["count"] += 1
        concurrent["max"] = max(concurrent["max"], concurrent["count"])
        try:
            real_paths = [c for c in self.cmd if c in paths]
            if len(real_paths) > 1:
                raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=1)
            return _json_for(real_paths), ""
        finally:
            concurrent["count"] -= 1

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    extract_metadata_batch(paths, chunk_size=10)

    assert concurrent["max"] == 1


def test_extraction_progress_is_emitted_per_chunk(monkeypatch, tmp_path):
    paths = [str(tmp_path / f"{i}.jpg") for i in range(6)]

    def fake_communicate(self, timeout=None):
        called_paths = [c for c in self.cmd if c in paths]
        return _json_for(called_paths), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    events = []
    extract_metadata_batch(paths, chunk_size=2, emit=events.append)

    progress = [e for e in events if isinstance(e, ev.ExtractionProgress)]
    assert len(progress) == 3
    assert progress[-1].chunks_done == 3
    assert progress[-1].chunks_total == 3
    assert progress[-1].files_done == 6


def test_cancel_exiftool_terminates_the_registered_process(monkeypatch, tmp_path):
    paths = [str(tmp_path / "a.jpg")]
    registered = {}

    def fake_communicate(self, timeout=None):
        registered['proc'] = self
        cancel_exiftool()
        return _json_for(paths), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    extract_metadata_batch(paths, chunk_size=10)

    assert registered['proc'].terminated is True


def test_cancel_mid_chunk_does_not_retry_the_killed_run(monkeypatch, tmp_path):
    # A run killed by Cancel looks like a crash; bisecting it restarted the
    # very work the user had just cancelled.
    paths = [str(tmp_path / f"{i}.jpg") for i in range(8)]
    cancelled = []

    def fake_communicate(self, timeout=None):
        cancelled.append(True)
        cancel_exiftool()
        self.returncode = 1
        return "", ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata_batch(paths, chunk_size=4, cancel_flag=lambda: bool(cancelled))

    assert len(FakePopen.instances) == 1
    assert result == {}


def test_cancel_between_start_and_registration_still_kills_exiftool(monkeypatch, tmp_path):
    # Cancel lands while Popen is starting: cancel_exiftool() has nothing to kill yet.
    cancelled = []

    class PopenCancelledWhileStarting(FakePopen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            cancelled.append(True)
            cancel_exiftool()

    monkeypatch.setattr(FakePopen, "communicate", lambda self, timeout=None: ("", ""))
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen",
                        PopenCancelledWhileStarting)

    extract_metadata_batch([str(tmp_path / "a.jpg")], cancel_flag=lambda: bool(cancelled))

    assert FakePopen.instances[0].terminated is True


def test_extract_metadata_single_file_uses_chunk_size_one(monkeypatch, tmp_path):
    path = str(tmp_path / "a.jpg")

    def fake_communicate(self, timeout=None):
        assert len([c for c in self.cmd if c == path]) == 1
        return _json_for([path]), ""

    monkeypatch.setattr(FakePopen, "communicate", fake_communicate)
    monkeypatch.setattr("media_organizer.app.metadata_extractor.subprocess.Popen", FakePopen)

    result = extract_metadata(path)

    assert "error" not in result, f"single-file extraction failed to match: {result}"
    assert result["DateTimeOriginal"] == "2024:01:02 03:04:05"


def test_select_datetime_matches_the_exact_tag_only():
    """Regression for the endswith bug: CreateDate must not resolve to MediaCreateDate."""
    metadata = {
        "QuickTime:MediaCreateDate": "2020:01:01 00:00:00",
        "EXIF:CreateDate": "2022:06:15 12:00:00",
    }

    assert select_datetime(metadata, tags=["CreateDate"]) == "2022:06:15 12:00:00"


def test_select_datetime_returns_none_when_nothing_matches():
    assert select_datetime({"EXIF:ModifyDate": "2022:01:01"}, tags=["CreateDate"]) is None


def test_select_datetime_tag_matching_is_case_insensitive():
    """CLI --tags accepts arbitrary user-typed casing; a lowercase request
    must still match a mixed-case ExifTool key."""
    metadata = {"EXIF:CreateDate": "2022:06:15 12:00:00"}

    assert select_datetime(metadata, tags=["createdate"]) == "2022:06:15 12:00:00"


def test_select_datetime_case_insensitive_match_still_rejects_endswith():
    """Case-insensitivity must not reopen the endswith bug: a lowercase
    request for 'createdate' must still not resolve to MediaCreateDate."""
    metadata = {
        "QuickTime:MediaCreateDate": "2020:01:01 00:00:00",
        "EXIF:CreateDate": "2022:06:15 12:00:00",
    }

    assert select_datetime(metadata, tags=["createdate"]) == "2022:06:15 12:00:00"


def test_select_earliest_datetime_does_not_double_count_an_exact_match():
    metadata = {"EXIF:CreateDate": "2022:06:15 12:00:00"}

    # A single matching tag must not appear twice and break sorting/selection.
    result = select_earliest_datetime(metadata, tags=["CreateDate"])

    assert result == "2022:06:15 12:00:00"


def test_select_earliest_datetime_picks_the_earliest_across_tags():
    metadata = {
        "EXIF:CreateDate": "2022:06:15 12:00:00",
        "QuickTime:TrackCreateDate": "2020:01:01 00:00:00",
    }

    result = select_earliest_datetime(metadata, tags=["CreateDate", "TrackCreateDate"])

    assert result == "2020:01:01 00:00:00"


def test_select_datetime_skips_the_all_zero_placeholder():
    """ExifTool's all-zero date means 'no date', not a value to select."""
    metadata = {
        "EXIF:DateTimeOriginal": "0000:00:00 00:00:00",
        "EXIF:CreateDate": "2022:06:15 12:00:00",
    }
    assert select_datetime(
        metadata, tags=["DateTimeOriginal", "CreateDate"]) == "2022:06:15 12:00:00"


def test_select_datetime_returns_none_when_only_the_placeholder_is_present():
    metadata = {"EXIF:DateTimeOriginal": "0000:00:00 00:00:00"}
    assert select_datetime(metadata, tags=["DateTimeOriginal"]) is None


def test_select_earliest_datetime_ignores_the_placeholder_among_candidates():
    metadata = {
        "EXIF:CreateDate": "0000:00:00 00:00:00",
        "QuickTime:TrackCreateDate": "2020:01:01 00:00:00",
    }
    result = select_earliest_datetime(metadata, tags=["CreateDate", "TrackCreateDate"])
    assert result == "2020:01:01 00:00:00"


def test_iphone_local_creation_date_beats_its_utc_create_date():
    # 8pm on Jan 31 in New York; the UTC tags already say February.
    iphone = {"QuickTime:CreateDate": "2024:02:01 01:00:00",
              "QuickTime:CreationDate": "2024:01:31 20:00:00-05:00"}

    assert select_datetime(iphone).startswith("2024:01:31")


def test_a_hanging_file_waits_less_as_its_group_shrinks(monkeypatch):
    # Reusing the full chunk's timeout at every level cost ~15 minutes per hung file.
    waits = []

    def hang_on_bad(paths, timeout, cancel_flag=None):
        if "bad" not in paths:
            return "[]", None
        waits.append(timeout)
        return None, {"error": "timed out", "type": "timeout"}

    monkeypatch.setattr("media_organizer.app.metadata_extractor._run_chunk", hang_on_bad)

    extract_metadata_batch(["bad"] + [f"f{i}" for i in range(199)], chunk_size=200)

    assert waits[0] == 110 and waits[-1] == 10.5
    assert sum(waits) < 300


@pytest.mark.parametrize('broken', ['    :  :     :  :  ', '2020:00:00 00:00:00'])
def test_a_broken_first_date_does_not_hide_a_good_second_one(broken):
    from media_organizer.app.metadata_extractor import select_datetime
    tags = ['DateTimeOriginal', 'CreateDate']
    metadata = {'EXIF:DateTimeOriginal': broken, 'EXIF:CreateDate': '2020:05:01 10:00:00'}
    assert select_datetime(metadata, tags) == '2020:05:01 10:00:00'
    # Nothing better: still returned, so the file goes to unsorted/ and not no_metadata/.
    assert select_datetime({'EXIF:DateTimeOriginal': broken}, tags) == broken
