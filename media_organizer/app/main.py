import os
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext
import tkinter.font as tkfont
import tkinter.ttk as ttk
import threading
import time
import queue
import traceback
from collections import Counter
from media_organizer.app.ui_controller import MediaOrganizerController, describe_left_behind
from media_organizer.app.exiftool_check import check_exiftool
from media_organizer.app.config import IMAGE_FORMATS, VIDEO_FORMATS, DEFAULT_DATE_TAGS
from media_organizer.app.logger import logger
from media_organizer.app.organizer import SPECIAL_FOLDERS
from media_organizer.app import batch_events as ev
from media_organizer.app.utils import (
    check_source_dest_overlap, printable, process_io_bytes, use_real_pixels, write_csv_safe)
import json
from typing import Optional

APP_VERSION = "1.2.0"

# Dark enough to read on the grey window background (contrast 4.5:1 or better).
GREY, RED = '#595959', '#b00000'

# Lines starting with "# " are shown as headings.
HOW_TO = """\
# Sort a folder
1. Source Folder: pick the folder with your photos and videos. Folders inside it are included.
2. Destination Folder: pick where the sorted folders should go. Files are sorted by the date they were taken, for example 2025\\06 for June 2025.
3. Choose Copy (originals stay) or Move (originals leave the source folder). If unsure, use Copy.
4. Tick Dry Run and click Organize. This shows where each file would go and changes nothing.
5. Happy with it? Untick Dry Run and click Organize again.
6. Read the summary at the end. It lists where every file went, and you can export the list.

# Sort a folder again, in place
Use this when files are in the wrong month, for example after you change which date to use.
1. Pick the same folder as Source and Destination.
2. Choose Move. Copy would leave the same file in two months.
3. Do a Dry Run first. There is no undo.
Files already in the right place stay there. Files with no date move to no_metadata, even if you filed them by hand.

# Files that are not in a month folder
no_metadata: the file has no date inside it. This is common for screenshots and for pictures saved from chat apps.
unsorted: the file has a date, but it can't be understood.
unreadable: the file is damaged.
All three are inside the destination folder.

# Files with the same name
Nothing is ever overwritten. If the same file is already there, it is skipped; with Move, the extra copy is deleted from the source folder. If the files are different, both are kept and the new one gets _1, _2 and so on.

# Before you erase the source folder
Check the summary first. Some files can stay behind: types the app doesn't sort (such as PDFs), files that had an error, folders Windows won't open, and DVD folders.

# Stopping, and long runs
Click Cancel at any time. Files already sorted stay sorted, and you can run it again to do the rest. A large video can take minutes; the line at the bottom of the Organizer tab shows that the app is still working.

# Which date to use
The defaults suit most people. The app uses the first date in the list that the file has. To see the dates in one file, open it in the Metadata Viewer tab. Reset Dates to Defaults undoes your changes to the list.

# Good to know
A RAW photo and its JPG get the same name, and edit files (.xmp, .pp3, .aae) follow their photo.
List Files shows what is in the source folder without sorting it.
Keep the ExifTool folder next to the app. It reads the dates.
"""

# --- UI Setup ---
class MediaOrganizerApp:
    def cleanup_on_exit(self):
        if self.is_processing and not self.closing:
            # The process outlives the window until files in progress are done, so
            # stay visible; _on_batch_finished closes it. A second close hides it anyway.
            self.closing = True
            self.cancel_organize()
            return
        # Attempt to cancel any running batch and ExifTool process
        try:
            self.controller.cancel()
        except Exception:
            pass
        # Optionally, wait a short time for threads/processes to exit
        self.root.after(200, self.root.destroy)
    def scan_files_dialog(self):
        from tkinter import Toplevel, Label, Button
        win = Toplevel(self.root)
        win.title("Scanning Files")
        progress_var = tk.DoubleVar(value=0)
        ttk.Progressbar(win, variable=progress_var, maximum=100).pack(
            fill='x', padx=10, pady=10)
        found_label = Label(win, text="Files found: 0")
        found_label.pack(padx=10, anchor='w')
        st = scrolledtext.ScrolledText(win, width=60, height=10)
        st.pack(padx=10, pady=5, fill='both', expand=True)
        st.config(state='disabled')  # a list to read; Tab must move on from it
        cancel_btn = Button(win, text="Cancel")
        cancel_btn.pack(pady=5)
        cancel_btn.focus_set()

        events = queue.Queue()
        state = {'open': True}

        def close():
            state['open'] = False
            self.controller.cancel()
            win.destroy()

        cancel_btn.config(command=close)
        win.bind('<Escape>', lambda event: close())
        win.protocol("WM_DELETE_WINDOW", close)

        def pump():
            if not state['open']:
                return
            try:
                while True:
                    event = events.get_nowait()
                    if isinstance(event, ev.ScanProgress):
                        progress_var.set(event.percent)
                    elif isinstance(event, ev.ScanFound):
                        found_label.config(text=f"Files found: {event.count}")
                        st.config(state='normal')
                        if event.count <= 100:
                            st.insert('end', printable(event.path) + '\n')
                        elif event.count == 101:
                            st.insert('end', '... (showing first 100)\n')
                        st.config(state='disabled')
                    elif isinstance(event, ev.ScanFinished):
                        progress_var.set(100)
                        found_label.config(text=f"Files found: {event.total}")
                        cancel_btn.config(text="Close")
                        return
            except queue.Empty:
                pass
            win.after(100, pump)

        self.controller.scan_media_files_async(
            self.source_var.get(), formats=self._selected_formats(), emit=events.put)
        win.after(100, pump)
        win.transient(self.root)
        win.grab_set()
        win.wait_window()
    def __init__(self, root):
        self.root = root
        self.controller = MediaOrganizerController()
        self.event_queue = queue.Queue()
        root.title("Photo & Video Media Organizer")
        # Ensure cleanup on window close
        root.protocol("WM_DELETE_WINDOW", self.cleanup_on_exit)

        # Add menu bar with Help/About
        menubar = tk.Menu(root)
        helpmenu = tk.Menu(menubar, tearoff=0)
        helpmenu.add_command(label="How to Use", command=lambda: self.notebook.select(self.how_to_frame))
        helpmenu.add_command(label="About...", command=self.show_about_dialog)
        menubar.add_cascade(label="Help", menu=helpmenu)
        root.config(menu=menubar)
        # Tk buttons only react to Space by default.
        root.bind_class('Button', '<Return>', lambda event: event.widget.invoke())

        # Checkbox: Use earliest date from available tags
        self.use_earliest_date = tk.BooleanVar(value=False)

        self.config_path = os.path.join(os.path.expanduser('~'), '.media_organizer_config.json')
        self.source_var = tk.StringVar()
        self.dest_var = tk.StringVar()
        self.op_var = tk.StringVar(value='copy')
        self.dry_run_var = tk.BooleanVar(value=False)
        # Metadata date tags (expanded list)
        self.date_tag_options = [
            "DateTimeOriginal",
            "CreateDate",
            "MediaCreateDate",
            "SubSecDateTimeOriginal",
            "TrackCreateDate",
            "QuickTime:CreationDate",
            "ModifyDate",
            "MetadataDate",
            "FileCreateDate",
            "FileModifyDate",
            "DigitalCreationDate",
            "DateCreated",
            "OriginalReleaseTime",
            "ContentCreateDate",
            "CreationDate"
        ]
        # No FileCreateDate: on Windows it's when the file was copied to this drive,
        # so undated files would be filed under the copy date, not the capture date.
        self.tag_vars = [tk.StringVar(value=tag) for tag in DEFAULT_DATE_TAGS]
        self.is_processing = False
        self.batch_cancelled = False
        self.batch_dry_run = False
        self.batch_operation = 'copy'
        self.left_behind = {}
        self.unread_folders = self.dvd_folders = 0
        self.summary_win = None
        self.closing = False
        self._start_status()

        self.load_last_folders()

        # --- Tabbed UI ---
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(expand=True, fill="both")
        self.notebook.enable_traversal()  # Ctrl+Tab

        # --- Organizer Tab ---

        org_frame = tk.Frame(self.notebook, padx=10, pady=10)
        self.org_frame = org_frame
        self.notebook.add(self.org_frame, text="Organizer")


        for i in range(3):
            self.org_frame.grid_columnconfigure(i, weight=1)
        for i in range(10):
            self.org_frame.grid_rowconfigure(i, weight=0)
        self.org_frame.grid_rowconfigure(8, weight=1)


        tk.Label(self.org_frame, text="Source Folder:").grid(row=0, column=0, sticky='e')
        tk.Entry(self.org_frame, textvariable=self.source_var, width=40).grid(row=0, column=1, sticky='ew')
        tk.Button(self.org_frame, text="Browse", command=self.browse_source).grid(row=0, column=2, sticky='ew')

        tk.Label(self.org_frame, text="Destination Folder:").grid(row=1, column=0, sticky='e')
        tk.Entry(self.org_frame, textvariable=self.dest_var, width=40).grid(row=1, column=1, sticky='ew')
        tk.Button(self.org_frame, text="Browse", command=self.browse_dest).grid(row=1, column=2, sticky='ew')

        op_frame = tk.Frame(self.org_frame)
        op_frame.grid(row=2, column=1, pady=5, sticky='w')
        tk.Radiobutton(op_frame, text="Copy (originals stay)", variable=self.op_var, value='copy').grid(row=0, column=0, sticky='w')
        tk.Radiobutton(op_frame, text="Move (originals leave the source folder)", variable=self.op_var, value='move').grid(row=0, column=1, sticky='w')


        # --- Preview/Scan and Dry Run Buttons ---

        self.preview_btn = tk.Button(self.org_frame, text="List Files", width=18, command=self.list_files)
        self.preview_btn.grid(row=3, column=0, sticky='ew', pady=2)
        self.dry_run_cb = tk.Checkbutton(self.org_frame, text="Dry Run (preview only, nothing is changed)", variable=self.dry_run_var)
        self.dry_run_cb.grid(row=3, column=1, sticky='w')

        tag_frame = tk.Frame(self.org_frame)
        tag_frame.grid(row=4, column=0, columnspan=2, sticky='ew', pady=2)
        tag_frame.grid_columnconfigure(0, weight=0)
        tag_frame.grid_columnconfigure(1, weight=1)
        label_tag_order = tk.Label(tag_frame, text="Which date to use, first match wins (the defaults suit most people):")
        label_tag_order.grid(row=0, column=0, columnspan=2, sticky='w', pady=(0,2))
        # Add dropdowns for tag order selection (use grid for visibility and alignment)
        for i, var in enumerate(self.tag_vars):
            tk.Label(tag_frame, text=f"{i+1}.").grid(row=i+1, column=0, sticky='e', padx=(10,2), pady=1)
            om = tk.OptionMenu(tag_frame, var, *self.date_tag_options)
            om.config(takefocus=1, highlightthickness=1)
            om.grid(row=i+1, column=1, sticky='ew', padx=(0,10), pady=1)
        # Checkbox for using earliest date from available tags
        tk.Checkbutton(tag_frame, text="Use the earliest of these dates instead", variable=self.use_earliest_date).grid(row=len(self.tag_vars)+2, column=0, columnspan=2, sticky='w', pady=(6,0))
        tk.Button(tag_frame, text="Reset Dates to Defaults", command=self.reset_dates).grid(
            row=len(self.tag_vars)+3, column=1, sticky='w', pady=(2, 0))

        # Duplicate handling is automatic: a destination holding identical content
        # is left alone, and one holding different content pushes this file to the
        # next free _1, _2, ... name. Nothing is ever overwritten.
        dup_frame = tk.Frame(self.org_frame)
        dup_frame.grid(row=4, column=2, rowspan=1, sticky='ne', padx=5, pady=2)
        tk.Label(dup_frame, text="If file exists:").grid(row=0, column=0, sticky='w')
        tk.Label(
            dup_frame,
            text="Identical files are skipped. Different files with the same name "
                 "are kept alongside as _1, _2, ...",
            fg=GREY, wraplength='135p', justify='left',
        ).grid(row=1, column=0, sticky='w', pady=(2, 0))


        self.organize_btn = tk.Button(self.org_frame, text="Organize", command=self.start_organize, width=20)
        self.organize_btn.grid(row=5, column=1, pady=10, sticky='ew')
        # Preview button removed; dry run provides similar functionality
        self.cancel_btn = tk.Button(self.org_frame, text="Cancel", command=self.cancel_organize, width=10, state='disabled')
        self.cancel_btn.grid(row=5, column=2, pady=10, sticky='ew')

        self.progress_var = tk.DoubleVar(value=0)
        self.progress = ttk.Progressbar(self.org_frame, variable=self.progress_var, maximum=100)
        self.progress.grid(row=6, column=1, sticky='ew', pady=5)
        self.eta_var = tk.StringVar(value="")
        self.eta_label = tk.Label(self.org_frame, textvariable=self.eta_var, anchor='w', fg='green')
        self.eta_label.grid(row=6, column=2, sticky='w')
        self.current_file_var = tk.StringVar(value="")
        self.current_file_label = tk.Label(self.org_frame, textvariable=self.current_file_var, anchor='w', fg='blue', width=1)
        self.current_file_label.grid(row=7, column=0, columnspan=3, sticky='ew')
        self.log_window = scrolledtext.ScrolledText(self.org_frame, width=60, height=6, state='disabled')
        self.log_window.grid(row=8, column=0, columnspan=3, pady=5, sticky='nsew')
        self.include_images = tk.BooleanVar(value=self._loaded_settings.get('include_images', True))
        self.include_videos = tk.BooleanVar(value=self._loaded_settings.get('include_videos', True))
        filter_frame = tk.Frame(self.org_frame)
        filter_frame.grid(row=9, column=0, columnspan=3, sticky='w')
        self.status_var = tk.StringVar(value="")
        tk.Label(self.org_frame, textvariable=self.status_var, anchor='w', fg='green', width=1).grid(
            row=10, column=0, columnspan=3, sticky='ew')
        tk.Label(filter_frame, text="File types:").pack(side='left')
        tk.Checkbutton(filter_frame, text="Images", variable=self.include_images).pack(side='left')
        tk.Checkbutton(filter_frame, text="Videos", variable=self.include_videos).pack(side='left')

        # --- Metadata Viewer Tab ---
        meta_frame = tk.Frame(self.notebook, padx=10, pady=10)
        self.notebook.add(meta_frame, text="Metadata Viewer")

        meta_file_frame = tk.Frame(meta_frame)
        meta_file_frame.pack(fill='x', pady=5)
        self.meta_file_var = tk.StringVar()
        tk.Label(meta_file_frame, text="Select File:").pack(side='left')
        tk.Entry(meta_file_frame, textvariable=self.meta_file_var, width=50).pack(side='left', padx=2)
        tk.Button(meta_file_frame, text="Browse", command=self.browse_meta_file).pack(side='left', padx=2)
        tk.Button(meta_file_frame, text="View Metadata", command=self.view_metadata).pack(side='left', padx=2)

        # --- Metadata Search and Table ---
        search_frame = tk.Frame(meta_frame)
        search_frame.pack(fill='x', pady=(0, 5))
        tk.Label(search_frame, text="Search:").pack(side='left')
        self.meta_search_var = tk.StringVar()
        self.meta_search_var.trace_add('write', lambda *args: self.filter_metadata_table())
        search_entry = tk.Entry(search_frame, textvariable=self.meta_search_var, width=30)
        search_entry.pack(side='left', padx=(2, 10))
        # Table for metadata
        # Rows are 20 pixels by default, which cuts the text on scaled screens.
        ttk.Style(root).configure('Treeview', rowheight=tkfont.nametofont('TkDefaultFont').metrics('linespace') + 5)
        self.meta_table = ttk.Treeview(meta_frame, columns=("Key", "Value"), show="headings", height=10)
        self.meta_table.heading("Key", text="Key")
        self.meta_table.heading("Value", text="Value")
        self.meta_table.column("Key", width=200, anchor='w')
        self.meta_table.column("Value", width=500, anchor='w')
        self.meta_table.pack(fill='both', expand=True, pady=5)
        # Add tag for highlighting important keys
        self.meta_table.tag_configure('highlight', foreground='blue', font=('TkDefaultFont', 10, 'bold'))
        # Info label
        self.meta_info_label = tk.Label(meta_frame, text='Select a file and click "View Metadata" to see all available metadata.', anchor='w', fg=GREY, width=1)
        self.meta_info_label.pack(fill='x', pady=(0, 5))

        # --- How to Use Tab ---
        self.how_to_frame = tk.Frame(self.notebook, padx=10, pady=10)
        self.notebook.add(self.how_to_frame, text="How to Use")
        # Asks for almost no room, so the Organizer tab still decides the window size.
        how_to = scrolledtext.ScrolledText(
            self.how_to_frame, width=1, height=1, wrap='word', font='TkDefaultFont', padx=10, pady=5)
        how_to.pack(fill='both', expand=True)
        heading_font = tkfont.nametofont('TkDefaultFont').copy()
        heading_font.configure(weight='bold')
        how_to.heading_font = heading_font  # Tk drops a font nobody holds on to
        how_to.tag_configure('heading', font=heading_font)
        how_to.tag_configure('body', spacing3=3)
        for line in HOW_TO.splitlines():
            how_to.insert('end', line.removeprefix('# ') + '\n', 'heading' if line.startswith('# ') else 'body')
        how_to.config(state='disabled')

        # Only the log may shrink: the buttons and the status line must stay visible.
        root.update_idletasks()
        spare = self.log_window.winfo_reqheight() - 40
        root.minsize(root.winfo_reqwidth(), root.winfo_reqheight() - spare)

    def list_files(self):
        if not os.path.isdir(self.source_var.get()):
            messagebox.showerror("Error", "Please choose a source folder that exists.")
            return
        if self._selected_formats():
            self.scan_files_dialog()

    def _selected_formats(self):
        """Extensions for the ticked file types; says so when none is ticked."""
        formats = []
        if self.include_images.get():
            formats += IMAGE_FORMATS
        if self.include_videos.get():
            formats += VIDEO_FORMATS
        if not formats:
            messagebox.showerror("Error", "Please select at least one file type (images or videos).")
        return formats

    def reset_dates(self):
        for var, tag in zip(self.tag_vars, DEFAULT_DATE_TAGS):
            var.set(tag)
        self.use_earliest_date.set(False)

    def browse_meta_file(self):
        path = filedialog.askopenfilename(title="Select media file")
        if path:
            self.meta_file_var.set(path)

    def view_metadata(self):
        try:
            if not hasattr(self, 'meta_table'):
                logger.debug('VIEW_METADATA CLICKED (no meta_table widget)')
                return
            self.meta_table.delete(*self.meta_table.get_children())
            self.meta_info_label.config(text='')
            from media_organizer.app.metadata_extractor import extract_metadata
            import sys, os, traceback
            file_path = self.meta_file_var.get()
            if not file_path:
                self.meta_info_label.config(text='No file selected.', fg=RED)
                return
            # --- Extract metadata ---
            try:
                meta = extract_metadata(file_path)
            except Exception as e:
                tb = traceback.format_exc()
                from tkinter import messagebox
                messagebox.showerror("Metadata Viewer Error", f"Error in metadata viewer:\n{e}\n\n{tb}")
                self.meta_info_label.config(text=f'Error: {e}', fg=RED)
                return
            if meta is None:
                self.meta_info_label.config(text='No metadata found or file not supported.', fg=RED)
                return
            if isinstance(meta, dict) and 'error' in meta:
                from tkinter import messagebox
                error_type = meta.get('type')
                user_msg = meta['error']
                if error_type == 'timeout':
                    messagebox.showerror("Metadata Extraction Timeout", user_msg)
                elif error_type == 'missing_exiftool':
                    messagebox.showerror("ExifTool Not Found", user_msg)
                elif error_type == 'corrupt_or_unsupported':
                    messagebox.showerror("Metadata Extraction Error", user_msg)
                else:
                    messagebox.showerror("Metadata Extraction Error", user_msg)
                self.meta_info_label.config(text=f"Error extracting metadata: {meta['error']}", fg=RED)
                return
            if isinstance(meta, dict):
                # Highlight important tags
                self._meta_table_data = []
                for k in sorted(meta.keys()):
                    v = meta[k]
                    tag = 'highlight' if k.rsplit(':', 1)[-1] in self.date_tag_options else ''
                    self.meta_table.insert('', 'end', values=(k, v), tags=(tag,))
                    self._meta_table_data.append((k, v, tag))
                self.meta_info_label.config(text=f"{len(meta)} metadata tags found.", fg=GREY)
            else:
                self.meta_info_label.config(text=f"Unexpected metadata type: {type(meta)}", fg=RED)
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            self.meta_info_label.config(text=f'Error: {e}', fg=RED)
            logger.error(f'view_metadata exception: {e}\n{tb}')

    def filter_metadata_table(self):
        # Filter the metadata table based on the search box
        if not hasattr(self, '_meta_table_data'):
            return
        query = self.meta_search_var.get().strip().lower()
        self.meta_table.delete(*self.meta_table.get_children())
        for k, v, tag in self._meta_table_data:
            if query in k.lower() or query in str(v).lower():
                self.meta_table.insert('', 'end', values=(k, v), tags=(tag,))

    def browse_source(self):
        path = filedialog.askdirectory(initialdir=self.source_var.get() or None)
        if path:
            self.source_var.set(path)
            self.save_last_folders()

    def browse_dest(self):
        path = filedialog.askdirectory(initialdir=self.dest_var.get() or None)
        if path:
            self.dest_var.set(path)
            self.save_last_folders()

    def save_last_folders(self):
        data = {
            'source': self.source_var.get(),
            'dest': self.dest_var.get(),
            'operation': self.op_var.get(),
            'tag_order': [v.get() for v in self.tag_vars],
            'use_earliest': self.use_earliest_date.get(),
            'include_images': self.include_images.get(),
            'include_videos': self.include_videos.get(),
        }
        try:
            with open(self.config_path, 'w') as f:
                json.dump(data, f)
        except Exception:
            pass

    def load_last_folders(self):
        self._loaded_settings = {}
        try:
            with open(self.config_path) as f:
                data = json.load(f)
            self._loaded_settings = data
            self.source_var.set(data.get('source', ''))
            self.dest_var.set(data.get('dest', ''))
            if data.get('operation') in ('copy', 'move'):
                self.op_var.set(data['operation'])
            saved_tags = data.get('tag_order')
            if saved_tags and len(saved_tags) == len(self.tag_vars):
                for var, tag in zip(self.tag_vars, saved_tags):
                    var.set(tag)
            if 'use_earliest' in data:
                self.use_earliest_date.set(data['use_earliest'])
        except Exception:
            pass

    def start_organize(self):
        if self.is_processing:
            return
        source = self.source_var.get()
        dest = self.dest_var.get()
        operation = self.op_var.get()
        dry_run = self.dry_run_var.get()
        tag_order = [v.get().strip() for v in self.tag_vars if v.get().strip()]
        use_earliest = self.use_earliest_date.get()
        formats = self._selected_formats()
        if not formats:
            return
        if not source or not dest:
            messagebox.showerror("Error", "Please select both source and destination folders.")
            return

        self.save_last_folders()

        try:
            check_source_dest_overlap(source, dest)
        except ValueError as e:
            messagebox.showerror("Invalid Folders", str(e))
            return

        self.progress_var.set(0)
        self.eta_var.set("")
        self.current_file_var.set("")
        self.is_processing = True
        self.batch_cancelled = False
        # The controls stay clickable, so the summary must not read them later.
        self.batch_dry_run, self.batch_operation = dry_run, operation
        self.left_behind, self.unread_folders, self.dvd_folders = {}, 0, 0
        if self.summary_win is not None:
            self.summary_win.destroy()  # it pages through the results DB this run clears
            self.summary_win = None
        self.organize_btn.config(state='disabled')
        # List Files shares the controller's cancel flag; closing it would cancel this batch.
        self.preview_btn.config(state='disabled')
        self.dry_run_cb.config(state='disabled')
        self.cancel_btn.config(state='normal')
        self.event_queue = queue.Queue()
        self._start_status()

        max_workers = None
        threading.Thread(
            target=self._run_batch,
            args=(source, dest, operation, dry_run, tag_order, formats,
                  max_workers, use_earliest),
            daemon=True,
        ).start()
        self.root.after(100, self._pump_batch_events)

    def _run_batch(self, source, dest, operation, dry_run, tag_order, formats,
                   max_workers, use_earliest):
        """Runs on a worker thread. Touches no widgets - only the queue."""
        try:
            self.controller.organize_batch(
                source, dest, operation, dry_run, tag_order, use_earliest,
                formats=formats, max_workers=max_workers,
                emit=self.event_queue.put, confirm=self._ask_from_batch,
            )
        except Exception as e:
            self.event_queue.put(ev.LogLine(f"[FATAL] {e}\n{traceback.format_exc()}"))
            counts = self.controller.counts + Counter(error=1)
            self.event_queue.put(ev.Finished(dict(counts), False, 0.0, dict(self.controller.special)))

    def _ask_from_batch(self, text):
        """Runs on the worker thread: the pump shows the question and sends the answer back."""
        reply = queue.Queue()
        self.event_queue.put(ev.Question(text, reply))
        return reply.get()

    def _pump_batch_events(self):
        """Runs on the Tk main thread. The only place widgets are touched."""
        finished = None
        try:
            while True:
                event = self.event_queue.get_nowait()
                if isinstance(event, ev.Scanned):
                    self.progress_var.set(0)
                    self.files_total = event.total
                    self.left_behind = event.left_behind
                    self.unread_folders = event.unread_folders
                    self.dvd_folders = event.dvd_folders
                    self._append_log(f"Found {event.total} media files.")
                elif isinstance(event, ev.ExtractionProgress):
                    self.files_extracted = event.files_done
                    self.last_done_at = time.monotonic()
                elif isinstance(event, ev.FileStarted):
                    # Keep the end: the file name matters more than the drive.
                    self.current_file_var.set(event.path if len(event.path) <= 90 else '...' + event.path[-87:])
                elif isinstance(event, ev.FileDone):
                    self.files_completed = event.completed
                    self.last_done_at = time.monotonic()
                    pct = 100 * event.completed / event.total if event.total else 100
                    self.progress_var.set(pct)
                    self.eta_var.set(
                        f"ETA: {event.eta_seconds // 60}m {event.eta_seconds % 60}s"
                        if event.eta_seconds else ""
                    )
                elif isinstance(event, ev.Question):
                    event.reply.put(messagebox.askyesno("Not Enough Space?", event.text))
                elif isinstance(event, ev.LogLine):
                    self._append_log(event.text)
                elif isinstance(event, ev.Finished):
                    finished = event
        except queue.Empty:
            pass

        if finished is None:
            self._update_status()
            self.root.after(100, self._pump_batch_events)
        else:
            self._on_batch_finished(finished)

    def _start_status(self):
        now = time.monotonic()
        self.files_total = None
        self.files_extracted = self.files_completed = 0
        self.last_done_at = self.last_io_at = self.status_at = now
        self.status_io = process_io_bytes()

    def _update_status(self):
        """Show live disk activity: a multi-GB video holds the progress bar still for minutes."""
        now = time.monotonic()
        if now - self.status_at < 1:
            return
        io = process_io_bytes()
        rate = None if io is None else (io - self.status_io) / (now - self.status_at) / 1e6
        self.status_at, self.status_io = now, io
        if rate is None or rate >= 0.1:
            self.last_io_at = now

        def ago(since):
            minutes, seconds = divmod(int(now - since), 60)
            return f"{minutes}m {seconds}s" if minutes else f"{seconds}s"

        if self.batch_cancelled:
            text = "Finishing the files in progress"
            if self.closing:
                text += ", then this window will close by itself"
        elif self.files_total is None:
            text = "Looking for files..."
        elif self.files_completed >= self.files_extracted:
            # ExifTool is doing the work here, so our own disk activity says nothing.
            text = f"Reading dates ({self.files_completed} of {self.files_total} files done)"
            self.last_io_at = now
        else:
            text = f"Working: {self.files_completed} of {self.files_total} files done"
        idle = now - max(self.last_io_at, self.last_done_at)
        if idle >= 30:
            text += f". No disk activity for {ago(max(self.last_io_at, self.last_done_at))}"
        elif rate is not None and rate >= 0.1:
            text += f". Disk: {rate:.0f} MB/s"
        if now - self.last_done_at >= 10:
            text += f". Last progress {ago(self.last_done_at)} ago, large videos can take minutes"
        self.status_var.set(text)

    def _on_batch_finished(self, finished):
        if self.closing:
            self.root.destroy()
            return
        counts = finished.counts
        placed = counts.get('wrote', 0) + counts.get('renamed', 0)
        skipped, errors = counts.get('skipped_identical', 0), counts.get('error', 0)
        self.summary = {
            'dated': placed - sum(finished.special.values()),
            **{folder: finished.special.get(folder, 0) for folder in SPECIAL_FOLDERS},
            'skipped': skipped,
            'errors': errors,
            'not_processed': max(0, (self.files_total or 0) - placed - skipped - errors),
        }
        self.batch_cancelled = finished.cancelled
        self.is_processing = False
        self.organize_btn.config(state='normal')
        self.preview_btn.config(state='normal')
        self.dry_run_cb.config(state='normal')
        self.cancel_btn.config(state='disabled')
        self.current_file_var.set("")
        self.eta_var.set("")
        self.status_var.set("")
        if not finished.cancelled:
            self.progress_var.set(100)
        self.show_summary_dialog()

    def _append_log(self, text):
        self.log_window.config(state='normal')
        self.log_window.insert('end', text + '\n')
        self.log_window.config(state='disabled')
        self.log_window.see('end')

    def cancel_organize(self):
        self.controller.cancel()
        self.cancel_btn.config(state='disabled')
        self._append_log("Cancelling... files already being moved or copied will finish first.")
        self.batch_cancelled = True

    def _summary_text(self):
        s = self.summary
        lines = []
        if self.batch_cancelled:
            lines.append("Cancelled before it finished.")
        if self.batch_dry_run:
            lines.append("Dry run: no files were changed. A real run would give:")
        lines.append(f"Sorted by date: {s['dated']}")
        for folder, meaning in (('no_metadata', 'No date found'), ('unsorted', 'Date not understood'),
                                ('unreadable', 'Damaged')):
            if s[folder]:
                lines.append(f"{meaning} (in the {folder} folder): {s[folder]}")
        lines.append(f"Already in the destination, skipped: {s['skipped']}")
        lines.append(f"Errors: {s['errors']}")
        if self.dvd_folders:
            lines.append(f"DVD folders left as they are: {self.dvd_folders} (see the log)")
        if self.batch_cancelled or s['not_processed']:
            # Cancelled while still looking for files: the total is only what was found so far.
            nothing_done = not any(n for key, n in s.items() if key != 'not_processed')
            lines.append(f"Not processed: {'everything' if nothing_done else s['not_processed']}. "
                         "Run it again to continue; finished files are not duplicated.")
        if self.left_behind:
            lines.append("Not sorted (type not supported or not selected): "
                         + describe_left_behind(self.left_behind))
        if self.unread_folders:
            lines.append(f"Folders that could not be opened: {self.unread_folders} (see the log)")
        if self.batch_operation == 'move' and not self.batch_dry_run and (
                self.left_behind or self.unread_folders or self.dvd_folders or s['errors']):
            lines.append("Check what is still in the source folder before you erase it.")
        return '\n'.join(lines)

    def _result_line(self, filename, action, status, destination, error):
        verb = {'move': 'moved', 'copy': 'copied'}[action]
        if self.batch_dry_run:
            verb = f"would be {verb}"
        text = {'wrote': verb, 'renamed': f"{verb} under a new name", 'cancelled': 'not processed',
                'skipped_identical': 'already there, skipped', 'error': f"ERROR: {error}"}[status]
        if error and status in ('wrote', 'renamed', 'skipped_identical'):
            text += f" | DAMAGED: {error}"
        return f"{filename} -> {destination} | {text}" if destination else f"{filename} | {text}"

    def show_summary_dialog(self):
        """Paginated results of the last batch, real or dry run, with CSV export."""
        from tkinter import Toplevel, Label, Button
        dry_run = self.batch_dry_run
        msg = self._summary_text()
        win = self.summary_win = Toplevel(self.root)
        win.title("Dry Run Preview (Simulated Actions)" if dry_run else "Summary")
        Label(win, text=msg, anchor='w', justify='left', fg=RED if self.batch_cancelled else 'black').pack(padx=10, pady=5, anchor='w')

        # Pagination controls
        page_size = 100
        page_var = tk.IntVar(value=0)
        db = self.controller.batch_db
        total_results = db.count_results() if db is not None else 0
        total_pages = max(1, (total_results + page_size - 1) // page_size)

        def load_page():
            st.config(state='normal')
            st.delete('1.0', 'end')
            if db is not None:
                for row in db.fetch_results(limit=page_size, offset=page_var.get() * page_size):
                    st.insert('end', self._result_line(*row) + '\n')
            st.config(state='disabled')
            page_label.config(text=f"Page {page_var.get()+1} of {total_pages}")
            prev_btn.config(state='normal' if page_var.get() > 0 else 'disabled')
            next_btn.config(state='normal' if page_var.get() < total_pages - 1 else 'disabled')

        st = scrolledtext.ScrolledText(win, width=110, height=18)
        st.pack(padx=10, pady=5, fill='both', expand=True)

        nav_frame = tk.Frame(win)
        nav_frame.pack(pady=2)
        prev_btn = Button(nav_frame, text="Previous",
                          command=lambda: (page_var.set(max(0, page_var.get()-1)), load_page()))
        next_btn = Button(nav_frame, text="Next",
                          command=lambda: (page_var.set(min(total_pages - 1, page_var.get()+1)), load_page()))
        page_label = Label(nav_frame, text="Page 1")
        prev_btn.pack(side='left', padx=2)
        page_label.pack(side='left', padx=2)
        next_btn.pack(side='left', padx=2)

        export_label = "Export Results"

        def export():
            file_path = filedialog.asksaveasfilename(
                title=export_label,
                defaultextension=".csv",
                filetypes=[("CSV Files", "*.csv"), ("Text Files", "*.txt"), ("All Files", "*.*")]
            )
            if not file_path:
                return
            try:
                write_csv_safe(
                    file_path,
                    ['filename', 'action', 'status', 'destination', 'error'],
                    db.export_rows() if db is not None else [],
                )
                messagebox.showinfo("Export Complete", f"Results exported to:\n{file_path}")
            except Exception as e:
                messagebox.showerror("Export Failed", f"Could not export results:\n{e}")

        btn_frame = tk.Frame(win)
        btn_frame.pack(pady=5)
        ok_btn = Button(btn_frame, text="OK", command=win.destroy)
        ok_btn.pack(side='left', padx=5)
        ok_btn.focus_set()
        win.bind('<Escape>', lambda event: win.destroy())
        Button(btn_frame, text=export_label, command=export).pack(side='left', padx=5)

        load_page()

    def show_about_dialog(self):
        from tkinter import Toplevel, Label, Button, scrolledtext
        win = Toplevel(self.root)
        win.title("About")
        info = f"""
Photo & Video Media Organizer v{APP_VERSION}

A modular Python app to organize your photos and videos by date using ExifTool.

For instructions, see the How to Use tab.

Supported formats:
- Images: {', '.join(IMAGE_FORMATS)}
- Videos: {', '.join(VIDEO_FORMATS)}

Keep the ExifTool folder next to the app; it reads the dates.

For more info, see the README or project repository.
"""
        st = scrolledtext.ScrolledText(win, width=70, height=20)
        st.pack(padx=10, pady=10, fill='both', expand=True)
        st.insert('end', info)
        st.configure(state='disabled')
        ok_btn = Button(win, text="OK", command=win.destroy)
        ok_btn.pack(pady=5)
        ok_btn.focus_set()
        win.bind('<Escape>', lambda event: win.destroy())

# Main entry point
if __name__ == "__main__":
    use_real_pixels()  # before the first window
    if not check_exiftool():
        messagebox.showerror(
            "ExifTool Missing",
            "The ExifTool folder is missing next to this app.\n\n"
            "If you opened the app from inside the zip file, extract the whole zip first "
            "(right-click it, Extract All), then open media_organizer.exe from the extracted folder.")
        raise SystemExit(1)
    root: Optional[tk.Tk] = None
    try:
        root = tk.Tk()
        import tkinter.ttk  # Needed for Progressbar
        app = MediaOrganizerApp(root)
        root.mainloop()
    except Exception as e:
        import traceback
        import tkinter as tk
        from tkinter import messagebox
        err = f"Startup error: {e}\n\n{traceback.format_exc()}"
        try:
            # Only create a new Tk root if one does not already exist
            if root is not None:
                root.withdraw()
                messagebox.showerror("Startup Error", err)
                root.destroy()
            else:
                temp_root = tk.Tk()
                temp_root.withdraw()
                messagebox.showerror("Startup Error", err)
                temp_root.destroy()
        except Exception:
            logger.error(err)

