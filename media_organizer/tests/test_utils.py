from datetime import datetime
from media_organizer.app.utils import ensure_dir, is_supported_file, parse_exif_date
from pathlib import Path
import tempfile

def test_ensure_dir_creates(tmp_path):
    d = tmp_path / 'foo' / 'bar'
    ensure_dir(d)
    assert d.exists() and d.is_dir()

def test_is_supported_file():
    assert is_supported_file('photo.jpg', ['.jpg'])
    assert not is_supported_file('doc.txt', ['.jpg'])
    assert not is_supported_file('._photo.jpg', ['.jpg'])

def test_parse_exif_date():
    assert parse_exif_date('2022:01:02 12:00:00').year == 2022
    assert parse_exif_date('2022:01:02').month == 1
    assert parse_exif_date('bad string') is None
    assert parse_exif_date('   ') is None
    # Fuji AVIs pad single digits with a space
    assert parse_exif_date('2010: 1: 3 15:12:59') == datetime(2010, 1, 3)


import csv
from media_organizer.app.utils import write_csv_safe


def test_write_csv_safe_round_trips_embedded_quotes_and_commas(tmp_path):
    out = tmp_path / 'out.csv'
    write_csv_safe(out, ['filename', 'note'], [
        ('IMG "final", v2.jpg', 'has a comma, and quotes "here"'),
    ])

    with open(out, newline='', encoding='utf-8') as f:
        rows = list(csv.reader(f))

    assert rows[0] == ['filename', 'note']
    assert rows[1] == ['IMG "final", v2.jpg', 'has a comma, and quotes "here"']


def test_write_csv_safe_neutralizes_leading_formula_characters(tmp_path):
    out = tmp_path / 'out.csv'
    write_csv_safe(out, ['filename'], [
        ('=cmd|/c calc.exe',),
        ('+1+1',),
        ('-1',),
        ('@SUM(A1:A2)',),
        ('normal_name.jpg',),
    ])

    with open(out, newline='', encoding='utf-8') as f:
        rows = list(csv.reader(f))[1:]

    assert [r[0] for r in rows] == [
        "'=cmd|/c calc.exe", "'+1+1", "'-1", "'@SUM(A1:A2)", "normal_name.jpg",
    ]


def test_write_csv_safe_handles_none_as_an_empty_cell(tmp_path):
    out = tmp_path / 'out.csv'
    write_csv_safe(out, ['filename', 'error'], [('a.jpg', None)])

    with open(out, newline='', encoding='utf-8') as f:
        rows = list(csv.reader(f))

    assert rows[1] == ['a.jpg', '']


def test_exiftool_check_ignores_copies_the_app_never_runs(tmp_path, monkeypatch):
    from media_organizer.app import exiftool_check
    monkeypatch.setattr(exiftool_check, 'get_exiftool_path', lambda: str(tmp_path / 'exiftool.exe'))
    monkeypatch.setattr('shutil.which', lambda name: 'C:/elsewhere/exiftool.exe')

    assert exiftool_check.check_exiftool() is False


def test_process_io_bytes_counts_file_comparisons(tmp_path):
    from media_organizer.app.utils import files_identical, process_io_bytes
    for name in ('a', 'b'):
        (tmp_path / name).write_bytes(b'x' * 1_000_000)
    before = process_io_bytes()

    assert files_identical(tmp_path / 'a', tmp_path / 'b')

    assert process_io_bytes() - before >= 2_000_000


def test_space_shortage_only_when_files_do_not_fit(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from media_organizer.app import utils
    f = tmp_path / 'a.jpg'
    f.write_bytes(b'x' * 100)
    free = [50]
    monkeypatch.setattr(utils.shutil, 'disk_usage', lambda path: SimpleNamespace(free=free[0]))
    dest = tmp_path / 'not' / 'there yet'

    assert utils.space_shortage([str(f)], tmp_path, dest, 'copy') == (100, 50)
    assert utils.space_shortage([str(f)], tmp_path, dest, 'move') is None  # same drive
    free[0] = 100
    assert utils.space_shortage([str(f)], tmp_path, dest, 'copy') is None


def test_keep_awake_asks_windows_and_lets_go(monkeypatch):
    import sys
    from media_organizer.app import utils
    if not sys.platform.startswith('win'):
        return
    calls = []
    monkeypatch.setattr(utils.ctypes.windll.kernel32, 'SetThreadExecutionState', lambda flags: calls.append(flags.value))
    with utils.keep_awake():
        assert calls == [0x80000001]
    assert calls == [0x80000001, 0x80000000]
