"""The pump turns events into widget state, on the main thread."""
import json
import os
import queue
import tkinter as tk

import pytest

from media_organizer.app import batch_events as ev
from media_organizer.app.main import MediaOrganizerApp


@pytest.fixture(scope='module')
def root():
    """One Tk interpreter for the whole file.

    Creating and destroying a tk.Tk() per test causes real Tcl-interpreter
    churn; occasionally (rare, but reproducible over dozens of runs) a new
    interpreter created shortly after the previous one was torn down hits
    `_tkinter.TclError: invalid command name "tcl_findLibrary"` during
    construction. Sharing one root across the module's tests avoids that
    churn. Each test still gets its own fresh `MediaOrganizerApp` (see the
    `app` fixture below), which rebuilds the whole widget tree on this root
    and tears it down again, so no state leaks between tests.
    """
    r = tk.Tk()
    r.withdraw()
    yield r
    r.destroy()


@pytest.fixture
def app(root):
    instance = MediaOrganizerApp(root)
    yield instance
    # Tear down every widget this test's instance built on the shared root
    # (menu included), so the next test starts from a bare root again.
    for child in list(root.children.values()):
        child.destroy()


def test_pump_advances_progress_and_current_file(app):
    app.event_queue = queue.Queue()
    app.event_queue.put(ev.Scanned(total=4))
    app.event_queue.put(ev.FileStarted(path='C:/photos/a.jpg'))
    app.event_queue.put(ev.FileDone('C:/photos/a.jpg', 'wrote', None, 1, 4, 30))

    app._pump_batch_events()

    assert app.progress_var.get() == pytest.approx(25.0)
    assert app.current_file_var.get() == 'C:/photos/a.jpg'
    assert 'ETA' in app.eta_var.get()


def test_finished_counts_become_the_summary(app):
    app.event_queue = queue.Queue()
    app.event_queue.put(ev.Finished(
        counts={'wrote': 7, 'renamed': 2, 'skipped_identical': 5, 'error': 1},
        cancelled=False,
        elapsed=12.5,
        special={'no_metadata': 2},
    ))
    shown = {}
    app.show_summary_dialog = lambda: shown.update(app.summary)

    app._pump_batch_events()

    assert shown == {'dated': 7, 'no_metadata': 2, 'unsorted': 0, 'unreadable': 0,
                     'skipped': 5, 'errors': 1, 'not_processed': 0}


def test_log_lines_reach_the_log_widget(app):
    app.event_queue = queue.Queue()
    app.event_queue.put(ev.LogLine(text='hello from the worker'))

    app._pump_batch_events()

    assert 'hello from the worker' in app.log_window.get('1.0', 'end')


def test_scan_dialog_uses_a_queue_not_direct_callbacks(app, monkeypatch):
    """scan_media_files_async must be handed an emit, never widget callbacks."""
    captured = {}

    def fake_async(source, formats=None, emit=None):
        captured['emit'] = emit
        captured['source'] = source

    monkeypatch.setattr(app.controller, 'scan_media_files_async', fake_async)
    # scan_files_dialog imports Toplevel locally, so there is no module-level
    # name to patch. Patch the real tkinter class instead: wait_window() runs
    # its own nested Tcl event loop and blocks until the window is destroyed
    # regardless of whether mainloop() was ever called, so leaving it
    # unpatched would hang this test forever.
    monkeypatch.setattr(tk.Toplevel, 'wait_window', lambda self: None)
    app.source_var.set('C:/photos')

    app.scan_files_dialog()

    assert callable(captured['emit'])
    assert captured['source'] == 'C:/photos'


def _destroy_children(root):
    for child in list(root.children.values()):
        child.destroy()


def test_save_then_reload_restores_tag_order_and_filters(root, tmp_path, monkeypatch):
    """Tag order, "use earliest," and the file-type filters round-trip through
    a real config file across a simulated restart.

    include_images/include_videos are the interesting case: they don't exist
    yet when load_last_folders() runs (it runs right after self.tag_vars is
    built, long before the widget-construction block creates those two
    vars), so load_last_folders() can't call .set() on them directly -- it
    stashes the parsed config on self._loaded_settings instead, and their
    *initial value* is seeded from that dict at construction time.
    Constructing a second, independent MediaOrganizerApp against the same
    config file (simulating a real restart) is what actually exercises that
    seeding path -- a regression back to a direct .set() call inside
    load_last_folders would be silently swallowed by its broad
    `except Exception: pass` and would show up here as include_images/
    include_videos staying at their True default instead of the saved
    value.
    """
    config_home = tmp_path / "home1"
    config_home.mkdir()
    monkeypatch.setattr(os.path, 'expanduser', lambda p: str(config_home))

    app = MediaOrganizerApp(root)
    try:
        app.source_var.set('C:/from')
        app.dest_var.set('C:/to')
        reordered = list(reversed([v.get() for v in app.tag_vars]))
        for var, tag in zip(app.tag_vars, reordered):
            var.set(tag)
        app.use_earliest_date.set(True)
        app.include_images.set(False)
        app.include_videos.set(False)

        app.save_last_folders()

        config_path = app.config_path
        assert os.path.exists(config_path)
        with open(config_path) as f:
            saved = json.load(f)
        assert saved['tag_order'] == reordered
        assert saved['use_earliest'] is True
        assert saved['include_images'] is False
        assert saved['include_videos'] is False
        assert saved['source'] == 'C:/from'
        assert saved['dest'] == 'C:/to'
    finally:
        _destroy_children(root)

    # Construct a fresh app against the same config file, simulating a real
    # restart.
    app2 = MediaOrganizerApp(root)
    try:
        assert app2.source_var.get() == 'C:/from'
        assert app2.dest_var.get() == 'C:/to'
        assert [v.get() for v in app2.tag_vars] == reordered
        assert app2.use_earliest_date.get() is True
        assert app2.include_images.get() is False
        assert app2.include_videos.get() is False
    finally:
        _destroy_children(root)


def test_missing_config_file_leaves_defaults_and_loaded_settings_a_dict(root, tmp_path, monkeypatch):
    config_home = tmp_path / "home2"
    config_home.mkdir()
    monkeypatch.setattr(os.path, 'expanduser', lambda p: str(config_home))

    app = MediaOrganizerApp(root)
    try:
        # No config file exists yet in this fresh temp home directory.
        assert app._loaded_settings == {}
        assert app.include_images.get() is True
        assert app.include_videos.get() is True
        assert app.use_earliest_date.get() is False
    finally:
        _destroy_children(root)


def test_quick_scan_is_disabled_while_a_batch_runs(app, tmp_path, monkeypatch):
    """The scan window shares the batch's cancel flag; closing it stopped the batch."""
    monkeypatch.setattr(app, 'config_path', str(tmp_path / 'config.json'))
    monkeypatch.setattr(app.controller, 'organize_batch', lambda *args, **kwargs: None)
    monkeypatch.setattr(app, 'show_summary_dialog', lambda: None)
    app.source_var.set(str(tmp_path))
    app.dest_var.set(str(tmp_path))

    app.start_organize()
    assert str(app.preview_btn['state']) == 'disabled'

    app._on_batch_finished(ev.Finished({}, False, 0.0))
    assert str(app.preview_btn['state']) == 'normal'


def test_metadata_viewer_highlights_group_prefixed_date_tags(app, monkeypatch):
    monkeypatch.setattr('media_organizer.app.metadata_extractor.extract_metadata',
                        lambda path: {'EXIF:DateTimeOriginal': '2024:01:01', 'EXIF:Make': 'Canon'})
    app.meta_file_var.set('a.jpg')

    app.view_metadata()

    assert app._meta_table_data == [
        ('EXIF:DateTimeOriginal', '2024:01:01', 'highlight'), ('EXIF:Make', 'Canon', '')]


@pytest.mark.parametrize('dry_run, title', [(True, 'Dry Run Preview (Simulated Actions)'), (False, 'Summary')])
def test_results_window_lists_what_happened(app, root, tmp_path, dry_run, title):
    from media_organizer.app.batch_results_db import BatchResultsDB
    app.controller.batch_db = BatchResultsDB(str(tmp_path / 'r.sqlite3'))
    app.controller.batch_db.insert_result('a.jpg', 'move', 'error', None, error='Disk full')
    app.batch_dry_run = dry_run
    app.dry_run_var.set(not dry_run)  # ticked or cleared while the batch ran

    app._on_batch_finished(ev.Finished({'error': 1}, False, 0.0))

    [win] = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
    text = ''.join(w.get('1.0', 'end') for f in win.winfo_children() for w in [f, *f.winfo_children()]
                   if isinstance(w, tk.Text))
    app.controller.batch_db.close()
    assert win.title() == title
    assert 'a.jpg | ERROR: Disk full' in text


def test_status_line_tells_working_from_stuck(app, monkeypatch):
    """One 4 GB video leaves the progress bar still for minutes; the status line must not."""
    clock, io = [100.0], [0]
    monkeypatch.setattr('media_organizer.app.main.time.monotonic', lambda: clock[0])
    monkeypatch.setattr('media_organizer.app.main.process_io_bytes', lambda: io[0])
    app._start_status()

    def after(seconds, mb, *events):
        app.event_queue = queue.Queue()
        for event in events:
            app.event_queue.put(event)
        clock[0] += seconds
        io[0] += mb * 1_000_000
        app._pump_batch_events()
        return app.status_var.get()

    assert 'Reading dates' in after(2, 0, ev.Scanned(1393))
    # ExifTool is a separate process, so no disk activity of ours is normal here.
    assert 'No disk activity' not in after(60, 0)
    assert '25 MB/s' in after(
        2, 50, ev.ExtractionProgress(1, 7, 200, 1393), ev.FileStarted('big.mov'))
    text = after(60, 1500)
    assert '25 MB/s' in text and '1m' in text
    assert 'No disk activity for 45s' in after(45, 0)


def test_closing_during_a_batch_waits_for_the_file_in_progress(app, monkeypatch):
    destroyed = []
    monkeypatch.setattr(app.root, 'destroy', lambda: destroyed.append(True))
    monkeypatch.setattr(app, 'show_summary_dialog', lambda: pytest.fail('window is closing'))
    app.event_queue = queue.Queue()
    app.is_processing = True
    app._start_status()

    app.cleanup_on_exit()
    app.status_at -= 1  # the line refreshes once a second
    app._pump_batch_events()

    assert app.controller.cancel_flag and not destroyed
    assert 'close by itself' in app.status_var.get()

    app.event_queue.put(ev.Finished({'cancelled': 3}, True, 1.0))
    app._pump_batch_events()

    assert destroyed == [True]


def test_summary_names_everything_that_is_not_filed(app):
    app.show_summary_dialog = lambda: None
    app.batch_operation = 'move'
    app.event_queue = queue.Queue()
    app.event_queue.put(ev.Scanned(900, {'.pdf': 3, '.cr3': 1}, unread_folders=2))
    app.event_queue.put(ev.Finished({'wrote': 200, 'cancelled': 5}, True, 1.0, {'unreadable': 1}))

    app._pump_batch_events()

    text = app._summary_text()
    assert 'Sorted by date: 199' in text
    assert 'Damaged (in the unreadable folder): 1' in text
    assert 'Not processed: 700' in text
    assert '4 files (.pdf 3, .cr3 1)' in text
    assert 'could not be opened: 2' in text
    assert 'before you erase it' in text


def test_a_new_run_closes_the_old_summary(app, root, tmp_path, monkeypatch):
    monkeypatch.setattr(app, 'config_path', str(tmp_path / 'config.json'))
    monkeypatch.setattr(app.controller, 'organize_batch', lambda *args, **kwargs: None)
    app.source_var.set(str(tmp_path))
    app.dest_var.set(str(tmp_path))
    app._on_batch_finished(ev.Finished({}, False, 0.0))
    old = app.summary_win

    app.dry_run_var.set(True)
    app.start_organize()

    assert not old.winfo_exists()
    assert app.batch_dry_run and str(app.dry_run_cb['state']) == 'disabled'


def test_a_crash_still_reports_what_was_done(app, monkeypatch):
    def crash(*args, **kwargs):
        app.controller.counts.update(wrote=6)
        raise RuntimeError('boom')
    monkeypatch.setattr(app.controller, 'organize_batch', crash)
    app.event_queue = queue.Queue()

    app._run_batch('s', 'd', 'move', False, [], [], None, False)

    events = list(app.event_queue.queue)
    assert events[-1].counts == {'wrote': 6, 'error': 1}


@pytest.mark.parametrize('answer', [True, False])
def test_batch_questions_are_asked_on_the_main_thread(app, monkeypatch, answer):
    import threading
    monkeypatch.setattr('media_organizer.app.main.messagebox.askyesno', lambda title, text: answer)
    app.event_queue = queue.Queue()
    got = []
    worker = threading.Thread(target=lambda: got.append(app._ask_from_batch('Continue anyway?')))
    worker.start()
    while app.event_queue.empty():
        pass

    app._pump_batch_events()
    worker.join(5)

    assert got == [answer]


def test_keyboard_reaches_date_menus_and_enter_presses_buttons(app, root):
    def every(widget):
        yield widget
        for child in widget.winfo_children():
            yield from every(child)
    menus = [w for w in every(root) if isinstance(w, tk.OptionMenu)]
    assert len(menus) == 5 and all(str(m['takefocus']) == '1' for m in menus)
    assert root.bind_class('Button', '<Return>')


def test_reset_dates_and_long_paths(app):
    from media_organizer.app.config import DEFAULT_DATE_TAGS
    app.tag_vars[0].set('FileModifyDate')
    app.reset_dates()
    assert [v.get() for v in app.tag_vars] == DEFAULT_DATE_TAGS

    app.event_queue = queue.Queue()
    app.event_queue.put(ev.FileStarted('C:/' + 'folder/' * 40 + 'IMG_1.jpg'))
    app._pump_batch_events()
    shown = app.current_file_var.get()
    assert len(shown) == 90 and shown.endswith('IMG_1.jpg')


def test_help_menu_opens_the_how_to_tab(app, root):
    menubar = root.nametowidget(root.cget('menu'))
    menubar.nametowidget(menubar.entrycget('Help', 'menu')).invoke('How to Use')

    assert app.notebook.tab('current', 'text') == 'How to Use'
