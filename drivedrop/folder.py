# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The on-demand folder. No thumbnailers or local placeholders for cloud items."""
from functools import lru_cache
from pathlib import Path
import threading
import time
from urllib.parse import quote

import gi
gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Rsvg", "2.0")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango, Rsvg

from . import browser, runtime as rt

CSS = """
.drive-grid { background-color: transparent; padding: 6px; }
.drive-grid child { border-radius: 14px; padding: 4px; }
.drive-grid child:hover { background: alpha(#2785ec, .10); }
.drive-grid child:selected { background: alpha(#2785ec, .19); color: @window_fg_color; }
.drive-bar { padding: 9px 16px; }
.drive-foot { padding: 12px 18px; }
.drive-hint { color: alpha(@window_fg_color,.69); }
.drive-file { font-weight: 500; }
.drive-location { font-weight: 700; }
.drive-details { padding: 12px 16px; background-color: alpha(#2785ec, .07); }
"""


def _kind(entry):
    if entry.folder:
        return "folder"
    mime, ext = entry.item["mimeType"], Path(entry.name).suffix.lower()
    if "spreadsheet" in mime or ext in (".xls", ".xlsx", ".csv", ".ods"):
        return "sheet"
    if "presentation" in mime or ext in (".pptx", ".odp", ".ppt"):
        return "slides"
    if mime.startswith("image/") or ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        return "photo"
    if mime.startswith(("audio/", "video/")) or ext in (".mp4", ".mkv", ".ogg", ".mp3"):
        return "media"
    if ext == ".pdf" or mime == "application/pdf":
        return "pdf"
    return "page"


# Draw only trusted shapes. Filenames and remote metadata never become SVG.
@lru_cache(maxsize=96)
def _texture(kind, downloaded=False, synced=False, shortcut=False):
    parts = ['''<svg xmlns="http://www.w3.org/2000/svg" width="192" height="168" viewBox="0 0 96 84">
    <defs>
      <linearGradient id="folder" x2=".2" y2="1">
        <stop stop-color="#69d9ff"/><stop offset=".42" stop-color="#299cf7"/><stop offset="1" stop-color="#195ed7"/>
      </linearGradient>
      <linearGradient id="paper" x2=".25" y2="1">
        <stop stop-color="#fff"/><stop offset="1" stop-color="#daebff"/>
      </linearGradient>
    </defs>''']
    if kind == "folder":
        parts.append('''<path d="M9 22Q9 15 16 15H34L44 23H79Q87 23 87 31V63Q87 71 79 71H17Q9 71 9 63Z" fill="#1551b8"/>
          <rect x="16" y="26" width="64" height="34" rx="5" fill="url(#paper)"/>
          <rect x="9" y="31" width="78" height="38" rx="7" fill="url(#folder)"/>
          <path d="M12 34Q13 32 18 32H80" stroke="#abecff" stroke-width="1.4" fill="none"/>''')
    else:
        color = {"sheet": "#078865", "slides": "#c37116", "pdf": "#d64953",
                 "media": "#7856cd", "photo": "#0d90ad"}.get(kind, "#246fda")
        parts.append('''<path d="M28 7H57L76 26V69Q76 77 68 77H28Q20 77 20 69V15Q20 7 28 7Z"
            fill="url(#paper)" stroke="#87a8ce" stroke-width="1.5"/>
            <path d="M57 7L76 26H64Q57 26 57 19Z" fill="#a2ccff"/>''')
        parts.append(f'<rect x="15" y="29" width="48" height="35" rx="7" fill="{color}"/>')
        glyph = {
            "sheet": '<path d="M27 37H51V55H27ZM27 43H51M27 49H51M36 37V55"/>',
            "photo": '<path d="M25 55L34 44L41 51L45 47L53 55Z" fill="white"/><circle cx="46" cy="39" r="3" fill="white"/>',
            "media": '<path d="M33 37L48 46L33 55Z" fill="white"/>',
            "slides": '<path d="M26 37H52V52H26ZM39 52V56M33 56H45"/>',
            "pdf": '<path d="M26 52V41H30Q36 41 33 46Q32 47 26 47M38 41H40Q47 41 45 49Q44 52 38 52ZM50 52V41H56M50 46H55"/>',
        }.get(kind, '<path d="M27 39H51M27 46H51M27 53H43" stroke-width="3"/>')
        parts.append('<g fill="none" stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + glyph + '</g>')
    if shortcut:
        parts.append('<circle cx="20" cy="66" r="10" fill="#465979" stroke="white" stroke-width="2"/><path d="M16 69L24 62M17 62H24V69" fill="none" stroke="white" stroke-width="2"/>')
    if downloaded:
        parts.append('''<circle cx="74" cy="16" r="12.4" stroke="white" stroke-width="2.6" fill="#196fe6"/>
          <path d="M74 10V19M69 15L74 20L79 15M69 23H79" fill="none" stroke="white" stroke-linecap="round" stroke-linejoin="round" stroke-width="2.3"/>''')
    if synced:
        parts.append('''<circle cx="74" cy="67" r="12.4" stroke="white" stroke-width="2.6" fill="#0a9c67"/>
          <path d="M68 67L72 71L80 62" fill="none" stroke="white" stroke-linecap="round" stroke-linejoin="round" stroke-width="3"/>''')
    parts.append('</svg>')
    handle = Rsvg.Handle.new_from_data("".join(parts).encode())
    return Gdk.Texture.new_for_pixbuf(handle.get_pixbuf())


def _subtitle(entry):
    if entry.folder:
        return "Folder"
    item = entry.item
    if entry.downloaded:
        return "Downloaded" if entry.synced else "Local copy"
    if entry.synced:
        return "Synced"
    if item["mimeType"] == browser.SHORTCUT:
        return "Shortcut"
    if item["mimeType"] in browser.EXPORTS:
        return "Opens as " + browser.EXPORTS[item["mimeType"]][0][1:].upper()
    if item["mimeType"].startswith(browser.GOOGLE) or item.get("capabilities", {}).get("canDownload") is False:
        return "Web only"
    size = str(item.get("size", ""))
    return GLib.format_size(int(size)) if size.isdigit() and len(size) < 20 else "Online"


def _button(icon, title, callback):
    b = Gtk.Button(icon_name=icon, tooltip_text=title, css_classes=["flat"])
    b.connect("clicked", lambda *_: callback())
    return b


class Folder(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.client = browser.Browser(dict(window.cfg))
        self.crumbs = []
        self.entries, self.visible_entries = [], []
        self.running = self.disposed = False
        self.cancel = threading.Event()
        self.places = [
            ("My Drive", "root"),
            ("Shared with me", "shared"), ("Shared drives", "drives")
        ]
        if not rt.can_edit(window.cfg):
            self.places.insert(1, ("DriveDrop", window.cfg["root_id"]))
        self.bar = Gtk.Box(spacing=8, css_classes=["drive-bar"])
        self.append(self.bar)
        self.locations = Gtk.DropDown.new_from_strings([name for name, _ in self.places])
        self.locations.set_tooltip_text("Choose a Drive location")
        self.locations.connect("notify::selected", self.location)
        self.bar.append(self.locations)
        self.path = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.START,
                              css_classes=["drive-location"])
        self.bar.append(self.path)
        self.search = Gtk.SearchEntry(placeholder_text="Filter this folder", width_chars=12,
                                      max_width_chars=20)
        self.search.connect("search-changed", self.filter)
        self.bar.append(self.search)
        self.bar.append(_button("view-refresh-symbolic", "Refresh this folder", self.reload))
        self.append(Gtk.Separator())
        self.stack = Gtk.Stack(vexpand=True)
        self.append(self.stack)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.setup_tile)
        factory.connect("bind", self.bind_tile)
        self.grid = Gtk.GridView(factory=factory, min_columns=1, max_columns=12,
                                 single_click_activate=False, css_classes=["drive-grid"])
        self.grid.connect("activate", self.activate)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         min_content_height=250, child=self.grid)
        self.stack.add_named(self.scroller, "files")
        self.page = Adw.StatusPage()
        self.stack.add_named(self.page, "message")
        self.activity = Gtk.Box(spacing=10, css_classes=["drive-details"])
        self.activity.append(Gtk.Spinner(spinning=True))
        self.action_text = Gtk.Label(ellipsize=Pango.EllipsizeMode.MIDDLE, hexpand=True, xalign=0)
        self.activity.append(self.action_text)
        self.cancel_button = Gtk.Button(label="Cancel")
        self.cancel_button.connect("clicked", lambda *_: self.cancel.set())
        self.activity.append(self.cancel_button)
        self.activity.set_visible(False)
        self.append(self.activity)
        self.append(Gtk.Separator())
        foot = Gtk.Box(spacing=8, css_classes=["drive-foot"])
        self.count = Gtk.Label(xalign=0, hexpand=True, css_classes=["dim-label"])
        foot.append(self.count)
        for text, color, tip in (
            ("✓  Synced", "#0a9c67", "Local file matches the last checked Drive copy"),
            ("↓  Downloaded", "#2685ef", "A downloaded copy is on this computer"),
        ):
            badge = Gtk.Label(tooltip_text=tip)
            badge.set_markup(f'<b><span foreground="{color}">{text[0]}</span></b> {text[3:]}')
            foot.append(badge)
        foot.append(_button("folder-download-symbolic", "Open downloaded files", self.show_downloads))
        self.append(foot)
        self.location()

    def show_downloads(self):
        try:
            self.window.open_uri(browser.ensure_downloads(self.client.cfg).as_uri())
        except Exception as err:
            self.window.alert("Couldn’t open Downloads", rt.message(err))

    def setup_tile(self, factory, tile):
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, width_request=122,
                       margin_top=8, margin_bottom=9, margin_start=4, margin_end=4)
        image = Gtk.Image(pixel_size=82)
        body.append(image)
        name = Gtk.Label(max_width_chars=15, ellipsize=Pango.EllipsizeMode.MIDDLE,
                         css_classes=["drive-file"])
        body.append(name)
        body.append(Gtk.Label(css_classes=["caption", "drive-hint"]))
        tile.set_child(body)

    def bind_tile(self, factory, tile):
        entry = self.visible_entries[int(tile.get_item().get_string())]
        body = tile.get_child()
        body.get_first_child().set_from_paintable(_texture(
            _kind(entry), entry.downloaded, entry.synced, entry.item["mimeType"] == browser.SHORTCUT))
        body.get_first_child().get_next_sibling().set_label(entry.name)
        body.get_last_child().set_label(_subtitle(entry))
        status = "Double-click to open"
        if entry.synced:
            status = "Matches the last checked Drive copy"
        elif entry.downloaded:
            status = "Local copy differs or needs verification. Your copy will be kept."
        elif not entry.folder:
            status = "Double-click to download and open, where permitted"
        body.set_tooltip_text(entry.name + "\n" + status)

    def filter(self, *_):
        if self.running:
            return
        query = self.search.get_text().casefold()
        self.grid.set_model(None)
        self.visible_entries = [e for e in self.entries if query in e.name.casefold()]
        n = len(self.visible_entries)
        model = Gtk.StringList.new([str(i) for i in range(n)])
        self.grid.set_model(Gtk.SingleSelection(model=model, autoselect=False, can_unselect=True))
        self.count.set_label(f"{n:,} item" + ("" if n == 1 else "s"))
        if n:
            self.stack.set_visible_child_name("files")
        else:
            self.message("No matching files" if query else "This folder is empty",
                         "Try a different name." if query else "Refresh to check for new files.",
                         "folder-symbolic")

    def message(self, title, detail="", icon="folder-remote-symbolic"):
        self.page.set_title(title)
        self.page.set_description(GLib.markup_escape_text(detail))
        self.page.set_icon_name(icon)
        self.stack.set_visible_child_name("message")

    def location(self, *_):
        name, ident = self.places[self.locations.get_selected()]
        self.crumbs = [(name, ident, None)]
        self.reload()

    def reload(self):
        if self.running:
            return
        self.search.set_text("")
        path = "  /  ".join(crumb[0] for crumb in self.crumbs[1:])
        self.path.set_label(path)
        self.path.set_tooltip_text(path)
        self.window.back.set_tooltip_text("Parent folder" if path else "Back to DriveDrop")
        self.entries = []
        self.grid.set_model(None)
        self.visible_entries = []
        _, ident, drive_id = self.crumbs[-1]
        self.message("Checking Drive…")
        self.count.set_label("")
        self.run("Loading file names…", lambda report: self.client.listing(ident, drive_id), self.loaded)

    def loaded(self, entries):
        self.entries = entries
        self.filter()
        self.scroller.get_vadjustment().set_value(0)

    def back(self):
        if self.running:
            self.cancel.set()
        elif len(self.crumbs) > 1:
            self.crumbs.pop()
            self.reload()
        else:
            self.close()
            self.window.home()

    def close(self):
        self.disposed = True
        self.cancel.set()
        if not self.running:
            self.client.close()

    def run(self, label, job, done, opening=None):
        if self.running or self.disposed:
            return
        self.running = True
        self.cancel = threading.Event()
        self.activity.set_visible(True)
        self.action_text.set_label(label)
        self.bar.set_sensitive(False)
        self.grid.set_sensitive(False)
        last = 0

        def progress(count, total):
            nonlocal last
            if time.monotonic() - last >= .25:
                last = time.monotonic()
                size = GLib.format_size(count)
                if total:
                    size += " of " + GLib.format_size(total)
                GLib.idle_add(self.action_text.set_label, f"{label}   ·   {size}")

        def finish(value, error):
            self.running = False
            if self.disposed:
                self.client.close()
                return False
            self.activity.set_visible(False)
            self.bar.set_sensitive(True)
            self.grid.set_sensitive(True)
            if self.cancel.is_set():
                if not opening:
                    self.message("Canceled", "Choose Refresh to try again.")
            elif error:
                self.client.close()
                if opening:
                    self.offer_web(opening, error)
                else:
                    self.message("Couldn’t open this folder", error + " Choose Refresh to try again.",
                                 "dialog-warning-symbolic")
            else:
                done(value)
            return False

        def work():
            try:
                value = job(progress)
            except Exception as err:
                GLib.idle_add(finish, None, rt.message(err))
            else:
                GLib.idle_add(finish, value, None)
        threading.Thread(target=work, daemon=False).start()

    def offer_web(self, entry, explanation):
        url = "https://drive.google.com/open?id=" + quote(entry.item["id"], safe="")
        self.window.confirm("Open in Google Drive?", explanation, "Open in Browser",
                            lambda: self.window.open_uri(url))

    def activate(self, grid, index):
        if self.running or self.disposed:
            return
        original = self.visible_entries[index]

        def opened(entry):
            if entry.folder:
                self.crumbs.append((original.name, entry.item["id"], entry.item.get("driveId")))
                self.reload()
            elif entry.local:
                if original.item["mimeType"] == browser.SHORTCUT:
                    entry = browser.Entry(original.item, entry.local, entry.downloaded, False)
                self.entries[self.entries.index(original)] = entry
                self.visible_entries[index] = entry
                model = self.grid.get_model().get_model()
                model.splice(index, 1, [str(index)])
                self.launch(entry.local)
            else:
                self.offer_web(original, "This item is available in Google’s web viewer.")
        self.run("Opening " + original.name, lambda report: self.client.open(original, report, self.cancel),
                 opened, original)

    def launch(self, path):
        # Never execute a downloaded program or follow a downloaded launcher.
        if path.suffix.casefold() in {".desktop", ".appimage", ".sh", ".run", ".exe", ".msi",
                                      ".bat", ".cmd", ".url", ".lnk", ".py", ".jar", ".pl",
                                      ".command", ".appref-ms", ".vbs"}:
            self.window.toast("Saved in Downloads. Programs and launchers stay closed.")
            self.window.open_uri(path.parent.as_uri())
            return
        self.window.open_uri(path.as_uri())
