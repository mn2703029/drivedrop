# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native GTK 4 interface. Network, file copies and keyring work run off the GTK thread."""
from datetime import datetime
from pathlib import Path
import threading
import time
from urllib.parse import quote

import gi
gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from . import auth, cloud, folder, helper, native, runtime as rt
from .sync import import_files

ICON_ID = "org.drivedrop.DriveDrop"
APP_ID = "org.drivedrop.Rehearsal" if rt.REHEARSAL else ICON_ID
CSS = """
.drop-zone { background: alpha(@accent_bg_color, 0.065); border: 2px dashed alpha(@accent_bg_color, 0.42);
             border-radius: 22px; padding: 18px; }
.drop-zone:hover, .drop-zone:drop(active) { background: alpha(@accent_bg_color, 0.14); border-color: @accent_bg_color; }
.primary { padding: 12px 24px; }
.compact { padding: 10px; }
.good { color: @success_color; }
"""


def box(spacing=0, horizontal=False):
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL if horizontal else Gtk.Orientation.VERTICAL,
                   spacing=spacing)


def label(text, *styles, left=False):
    item = Gtk.Label(label=text, wrap=True, xalign=0 if left else 0.5,
                     justify=Gtk.Justification.LEFT if left else Gtk.Justification.CENTER,
                     wrap_mode=Pango.WrapMode.WORD_CHAR)
    item.set_css_classes(styles)
    return item


def button(text, action, primary=False):
    widget = Gtk.Button(label=text)
    if primary:
        widget.set_css_classes(["suggested-action", "pill", "primary"])
    widget.connect("clicked", lambda *_: action())
    return widget


def icon(size):
    file = Path(__file__).resolve().parent.parent / (ICON_ID + ".svg")
    image = Gtk.Image.new_from_file(str(file)) if file.exists() else Gtk.Image.new_from_icon_name(ICON_ID)
    image.set_pixel_size(size)
    return image


def clock(stamp):
    date = datetime.fromtimestamp(stamp)
    return date.strftime("%H:%M" if date.date() == datetime.now().date() else "%b %d")


class Window(Adw.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title="DriveDrop", default_width=486, default_height=600)
        self.set_icon_name(ICON_ID)
        self.cancel = threading.Event()
        self.busy = self.closed = False
        self.page = None
        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        self.view = Adw.ToolbarView()
        self.toasts.set_child(self.view)
        self.header = Adw.HeaderBar()
        self.header.set_title_widget(Adw.WindowTitle(
            title="DriveDrop", subtitle="Demo profile" if rt.REHEARSAL else ""))
        self.view.add_top_bar(self.header)
        self.back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Back")
        self.back.connect("clicked", lambda *_: self.folder.back() if self.page == "browse" else self.home())
        self.header.pack_start(self.back)
        self.menu = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text="Options")
        self.header.pack_end(self.menu)
        self.connect("close-request", self.on_close)
        self.home()
        self.timer = GLib.timeout_add_seconds(2, self.tick)

    def on_close(self, *_):
        if self.busy and self.page != "login":
            self.toast("Wait for the current operation to finish.")
            return True
        if self.page == "browse":
            self.folder.close()
        self.cancel.set()
        self.closed = True
        GLib.source_remove(self.timer)
        return False

    def toast(self, message):
        self.toasts.add_toast(Adw.Toast.new(message))

    def alert(self, title, body):
        dialog = Adw.AlertDialog(heading=title, body=body)
        dialog.add_response("close", "Close")
        dialog.present(self)

    def confirm(self, title, body, ok, action, destructive=False):
        dialog = Adw.AlertDialog(heading=title, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("ok", ok)
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive
                                       else Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _, response: action() if response == "ok" else None)
        dialog.present(self)

    def run_task(self, title, job, done, login=False):
        if self.busy:
            return
        self.busy = True
        self.cancel = threading.Event()
        area = self.layout("login" if login else "busy")
        area.append(Gtk.Spinner(spinning=True, height_request=40))
        area.append(label(title, "title-2"))
        if login:
            self.progress_line = label(login, "dim-label")
            area.append(self.progress_line)
            cancel = button("Cancel", self.cancel.set)
            cancel.set_halign(Gtk.Align.CENTER)
            area.append(cancel)

        def finish(result, error):
            if self.closed:
                return False
            self.busy = False
            self.home()
            if self.cancel.is_set():
                return False
            if error:
                self.alert("Couldn’t finish", error)
            else:
                done(result)
            return False

        def run():
            try:
                result = job()
            except Exception as exc:
                GLib.idle_add(finish, None, rt.message(exc))
            else:
                GLib.idle_add(finish, result, None)

        threading.Thread(target=run, daemon=False).start()

    def layout(self, page):
        if self.page == "browse":
            self.folder = None
        self.page = page
        self.back.set_visible(page == "limited")
        self.back.set_tooltip_text("Back")
        self.menu.set_visible(not self.busy)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      min_content_width=320, min_content_height=320)
        self.view.set_content(scroller)
        clamp = Adw.Clamp(maximum_size=490, tightening_threshold=400)
        scroller.set_child(clamp)
        content = box(16)
        content.set_valign(Gtk.Align.CENTER if page in ("welcome", "login", "busy") else Gtk.Align.START)
        content.set_margin_start(26)
        content.set_margin_end(26)
        content.set_margin_top(12)
        content.set_margin_bottom(30)
        clamp.set_child(content)
        return content

    def options(self):
        popover = Gtk.Popover()
        entries = box(3)
        popover.set_child(entries)

        def option(title, fn):
            def clicked():
                popover.popdown()
                fn()
            item = button(title, clicked)
            item.add_css_class("flat")
            entries.append(item)

        if self.cfg:
            if rt.can_browse(self.cfg):
                option("Use built-in viewer", self.browse)
            option("Open in Google Drive", self.drive_page)
            option("Manage Google access…", lambda: self.open_uri("https://myaccount.google.com/connections"))
            option("Resume sharing" if self.cfg["paused"] else "Pause sharing", self.toggle)
            option("Sign in again…", self.login)
            option("Disconnect…", self.disconnect)
            entries.append(Gtk.Separator())
        option("Privacy and local data", self.privacy)
        option("About DriveDrop", self.about)
        self.menu.set_popover(popover)

    def about(self):
        dialog = Adw.AboutDialog(application_name="DriveDrop", application_icon=ICON_ID,
                                 version="1.8.4", license_type=Gtk.License.GPL_3_0,
                                 copyright="© 2026 DriveDrop contributors",
                                 comments="Open Google Drive files in Files and sync edits across computers. "
                                          "With full access, deleting a synced file or folder sends it to Google Drive Trash.")
        dialog.present(self)

    def home(self):
        try:
            self.cfg = rt.read(rt.CONFIG)
        except (OSError, rt.SetupError) as err:
            self.cfg = {}
            self.alert("Cannot read the account", rt.message(err))
        self.options()
        if self.cfg:
            self.dashboard()
            return
        main = self.layout("welcome")
        main.append(icon(112))
        main.append(label("One folder for all\nyour computers", "title-1"))
        main.append(label("Open files from Google Drive in Files. Save your changes "
                          "to sync them across your computers.", "dim-label"))
        publisher = rt.publisher_for(self.cfg)
        login = button("Connect Google Drive" if publisher else "Sign in with Google", self.login, True)
        login.set_halign(Gtk.Align.CENTER)
        login.set_margin_top(10)
        main.append(login)
        if not publisher:
            main.append(label("Uses Google Cloud CLI. Review permissions before connecting.",
                              "caption", "dim-label"))
            other = button("Use limited file access instead", self.limited)
            other.set_halign(Gtk.Align.CENTER)
            other.add_css_class("flat")
            main.append(other)
        else:
            main.append(label("Full access syncs edits, moves, renames and deletions with Google Drive.",
                              "caption", "dim-label"))

    def limited(self):
        main = self.layout("limited")
        main.append(label("Limited file access", "title-1", left=True))
        main.append(label("Sync only files added through DriveDrop. These connections copy files "
                          "automatically and can’t browse your existing Drive.", "dim-label", left=True))
        main.append(label("Personal setup", "title-3", left=True))
        main.append(label("Create a Desktop app in Google’s Personal mode and download its setup file. "
                          "Enable Drive for that project. Use the same file on all your computers.",
                          "dim-label", left=True))
        links = box(8, horizontal=True)
        links.set_homogeneous(True)
        links.append(button("1. Create app ↗", lambda: self.open_uri(
            "https://console.cloud.google.com/auth/overview/personal?clientType=desktop")))
        links.append(button("2. Enable Drive ↗", lambda: self.open_uri(
            "https://console.cloud.google.com/flows/enableapi?apiid=drive.googleapis.com")))
        main.append(links)
        main.append(button("Choose Google setup file…", self.pick_setup, True))
        main.append(Gtk.Separator())
        main.append(label("Shared sign-in", "title-3", left=True))
        main.append(label("Google may temporarily block new rclone users with a 403 error. "
                          "If that happens, cancel and use a different method.", "dim-label", left=True))
        main.append(button("Sign in with rclone", lambda: self.begin_login("rclone")))

    def pick_setup(self):
        dialog = Gtk.FileDialog(title="Choose Google’s Desktop app setup file", accept_label="Sign In")
        files = Gtk.FileFilter()
        files.set_name("Google Desktop client")
        files.add_pattern("*.json")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(files)
        dialog.set_filters(filters)
        dialog.open(self, None, self.setup_selected)

    def setup_selected(self, dialog, result):
        try:
            path = dialog.open_finish(result).get_path()
        except GLib.Error:
            return
        if path:
            self.begin_login("desktop", Path(path), limited=True)
        else:
            self.toast("Choose a file on this computer.")

    def open_uri(self, uri):
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error:
            self.alert("Couldn’t open this location", uri)

    def drive_page(self):
        if rt.can_edit(self.cfg):
            self.open_uri("https://drive.google.com/drive/my-drive")
        else:
            self.open_uri("https://drive.google.com/drive/folders/" + quote(self.cfg["root_id"], safe=""))

    def privacy(self):
        path = Path(__file__).resolve().parents[1] / "PRIVACY.md"
        if not path.is_file():
            path = Path("/usr/share/doc/drivedrop/PRIVACY.md")
        self.open_uri(path.as_uri())

    def publisher_consent(self, path):
        existing = ("Files already in DriveDrop Demo will sync to the account you choose. "
                    if rt.REHEARSAL and not self.cfg else "")
        dialog = Adw.AlertDialog(heading="Give DriveDrop access to your Drive?", body=(
            "DriveDrop uses your email and account ID to identify your Drive. It reads names, "
            "permissions and file contents to show your folders and open files on demand.\n\n"
            f"{existing}Full access lets DriveDrop upload files and sync edits, moves and renames in the background. "
            "Deleting an item here sends the original to Google Drive Trash. Shared items can affect other people.\n\n"
            "Transfers go directly between this computer and Google. Downloads and sync history stay on this "
            "device. Your desktop keyring holds sign-in credentials. Other apps running as you can access mounted files. No data goes to the developer."))
        privacy = button("Privacy and local data", self.privacy)
        privacy.add_css_class("flat")
        dialog.set_extra_child(privacy)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("allow", "Continue to Google")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("allow", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", lambda _, choice:
                       self.begin_login("desktop", path) if choice == "allow" else None)
        dialog.present(self)

    def login(self):
        saved = self.cfg.get("client_id")
        if saved == auth.CLIENT_ID:
            self.begin_login("rclone")
            return
        if saved != cloud.CLIENT:
            publisher = rt.publisher_for(self.cfg)
            if publisher:
                if publisher == rt.BUNDLED_CLIENT and not publisher.is_file():
                    self.alert("Google sign-in is unavailable", rt.personal.INSTALL_ERROR)
                    return
                if not publisher.is_file():
                    detail = (("Run drivedrop --rehearsal --setup-google before connecting." if rt.REHEARSAL
                               else "Run drivedrop --setup-google before connecting.")
                              if publisher == rt.PRIVATE_CLIENT else
                              "Restore the original Google Desktop setup file for this connection.")
                    self.alert("Finish DriveDrop setup", detail)
                    return
                self.publisher_consent(publisher)
                return
            if saved:
                self.pick_setup()
                return
        try:
            helper.executable()
            intro = "Google Cloud CLI will open your browser."
        except helper.HelperError:
            intro = "DriveDrop will download Google Cloud CLI from Google (about 88 MB) for your account."
        body = (intro + "\n\nGoogle asks for full Google Drive and Google Cloud access. "
                "DriveDrop syncs edits, moves and renames. Deleting a synced file or folder sends it to Google Drive Trash."
                "\n\nFor narrower permissions, cancel and choose limited file access.")
        self.confirm("Use Google Cloud CLI?", body, "Continue", lambda: self.begin_login("cloud"))

    def begin_login(self, method, path=None, *, limited=False):
        def start():
            line = self.progress_line

            def progress(text):
                GLib.idle_add(line.set_label, text)

            return rt.sign_in(self.cancel, method, path, progress,
                              browse=method == "desktop" and not limited)
        detail = {
            "rclone": "Allow rclone in your browser. If Google shows a 403 rate limit, "
                      "cancel here and choose a different sign-in method.",
            "desktop": "Choose your account in the browser, then return to DriveDrop.",
            "cloud": "Preparing Google sign-in…",
        }
        self.run_task("Sign in with Google", start, self.signed_in, login=detail[method])

    def signed_in(self, result):
        def connect():
            self.run_task("Opening DriveDrop…", lambda: rt.connect(*result),
                          lambda _: self.toast("Connected to Google Drive."))
        if not rt.REHEARSAL and rt.needs_consent():
            email = result[2]
            self.confirm("Sync the files already here?",
                         f"Your DriveDrop folder already contains files. They’ll be uploaded to {email}.",
                         "Start Syncing", connect)
        else:
            connect()

    def toggle(self):
        paused = self.cfg["paused"]
        self.run_task("Resuming…" if paused else "Pausing…", rt.start if paused else rt.pause, lambda _: None)

    def disconnect(self):
        self.confirm("Disconnect this computer?", "Close any open Drive files first. DriveDrop will stop sharing and remove the sign-in from "
                     "your keyring. Files on this computer and in Google Drive will stay where they are.",
                     "Disconnect", lambda: self.run_task("Disconnecting…", rt.disconnect, lambda _: None), True)

    def browse(self):
        if self.page == "browse" or self.busy:
            return
        if not self.cfg:
            self.toast("Sign in to browse Google Drive.")
            return
        if not rt.can_browse(self.cfg):
            self.alert("Limited file access", "This connection can use only files shared through DriveDrop. "
                       "Browsing existing files requires a connection with Drive read access.")
            return
        self.page = "browse"
        self.menu.set_visible(False)
        self.back.set_visible(True)
        self.set_default_size(794, 620)
        self.folder = folder.Folder(self)
        self.view.set_content(self.folder)

    def dashboard(self):
        main = self.layout("home")
        account = box(4)
        self.state_label = label("", "title-2", left=True)
        account.append(self.state_label)
        self.state_sub = label("", "dim-label", left=True)
        account.append(self.state_sub)
        method = {cloud.CLIENT: "Google Cloud CLI", auth.CLIENT_ID: "rclone"}.get(
            self.cfg.get("client_id"), "Desktop app")
        account.append(label(self.cfg["email"] + " · " + method, "dim-label", "caption", left=True))
        main.append(account)
        zone = button("", self.pick)
        zone.set_css_classes(["drop-zone"])
        caption = box(5)
        caption.append(icon(80))
        caption.append(label("Drop files here", "title-3"))
        caption.append(label("or click to choose files", "dim-label"))
        zone.set_child(caption)
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.connect("drop", self.drop)
        zone.add_controller(target)
        main.append(zone)
        if rt.can_browse(self.cfg):
            tip = (f"Home → {rt.FOLDER.name} shows My Drive. New uploads go directly there. "
                   "Moving a file or folder to Trash affects all connected computers."
                   if rt.can_edit(self.cfg) else
                   "Your connection is read-only for existing files. Choose Sign in again "
                   "from the menu to allow edits.")
            main.append(label(tip, "dim-label", "caption"))
        actions = box(10, horizontal=True)
        actions.set_homogeneous(True)
        actions.append(button("Open in Files", lambda: self.open_uri(rt.FOLDER.as_uri()), True))
        secondary = button("Resume Sharing" if self.cfg["paused"] else "Sync Now",
                           self.toggle if self.cfg["paused"] else self.sync_now)
        secondary.add_css_class("pill")
        actions.append(secondary)
        main.append(actions)
        self.history = box(10)
        main.append(self.history)
        self.last_items = None
        self.tick()

    def sync_now(self):
        def request():
            if rt.systemctl("is-active", check=False):
                cfg = rt.read(rt.CONFIG)
                if (rt.can_browse(cfg) and not self.mount_visible()
                        or rt.can_edit(cfg) and not rt.my_drive(cfg)):
                    rt.systemctl("restart")
                else:
                    rt.wake()
            else:
                rt.start()
        self.run_task("Starting sync…", request, lambda _: self.toast("Checking for new files…"))

    def mount_visible(self):
        try:
            return native._mounted(rt.FOLDER.parent.resolve() / rt.FOLDER.name) is not None
        except (native.MountError, OSError):
            return False

    def tick(self):
        if self.page != "home":
            return True
        try:
            status = rt.read(rt.STATUS)
            current = rt.read(rt.CONFIG)
            if current.get("key") == self.cfg.get("key") and current:
                self.cfg = current
        except (OSError, rt.SetupError):
            status = {"phase": "Retrying", "detail": "Could not read the transfer status."}
        phase, detail = status.get("phase", "Checking"), status.get("detail", "")
        if self.cfg["paused"]:
            phase, detail = "Paused", "Resume to browse Drive and upload local files."
        elif phase == "Ready":
            elapsed = time.time() - status["timestamp"]
            if rt.can_edit(self.cfg) and not rt.my_drive(self.cfg):
                phase, detail = "Update available", "Choose Sync Now to connect this folder to My Drive."
            elif rt.can_browse(self.cfg) and not self.mount_visible():
                phase, detail = "Online view unavailable", "Choose Sync Now to reconnect the folder."
            elif elapsed > 100:
                phase, detail = "No recent check", "Choose Sync Now to restart sharing."
            else:
                detail = f"Last checked at {clock(status['timestamp'])} · Checks every 30 seconds"
        elif phase == "Checking":
            detail = "Checking for changes on this computer and Drive"
        elif phase == "Retrying":
            detail = detail + " Retrying automatically."
        self.state_label.set_label({"Ready": "Up to date", "Checking": "Checking…",
                                    "Retrying": "Needs attention"}.get(phase, phase))
        self.state_label.set_css_classes(["title-2"] + (["good"] if phase == "Ready" else []))
        self.state_sub.set_label(detail)
        items = status.get("recent", [])[:3]
        if items != self.last_items:
            self.last_items = items
            while child := self.history.get_first_child():
                self.history.remove(child)
            self.history.append(label("Recent transfers", "heading", left=True))
            if not items:
                self.history.append(label("New uploads and downloads will appear here.", "dim-label", left=True))
            else:
                group = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
                group.add_css_class("boxed-list")
                self.history.append(group)
                for action, name, timestamp in items:
                    row = box(10, horizontal=True)
                    row.add_css_class("compact")
                    arrow = {"Uploaded": "go-up-symbolic", "Trashed": "user-trash-symbolic",
                             "Moved": "go-next-symbolic", "Created": "folder-new-symbolic",
                             "Renamed": "document-edit-symbolic"}.get(action, "go-down-symbolic")
                    row.append(Gtk.Image.new_from_icon_name(arrow))
                    text = f"{action} · {name}" if action in ("Created", "Renamed", "Trashed", "Moved", "Recovered locally") else name
                    row.append(Gtk.Label(label=text, tooltip_text=action + " · " + name, hexpand=True,
                                         xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE))
                    row.append(label(clock(timestamp), "dim-label", "caption"))
                    group.append(row)
        return True

    def pick(self):
        dialog = Gtk.FileDialog(title="Copy files into DriveDrop", accept_label="Add Files")
        dialog.open_multiple(self, None, self.files_selected)

    def files_selected(self, dialog, result):
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return
        self.add_files(list(files))

    def drop(self, target, file_list, x, y):
        return self.add_files(file_list.get_files())

    def add_files(self, files):
        paths = [file.get_path() for file in files]
        if not paths or not all(paths):
            self.toast("Choose files stored on this computer.")
            return False

        def add():
            count = import_files(rt.FOLDER, paths)
            if not self.cfg["paused"]:
                rt.wake()
            return count

        def added(count):
            self.toast("Already in DriveDrop." if not count else
                       ("Added 1 file." if count == 1 else f"Added {count} files."))

        self.run_task("Copying files…", add, added)
        return True


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)

    def do_command_line(self, command):
        args = command.get_arguments()[1:]
        if args and args != ["--browse"]:
            return 2
        self.activate()
        if args:
            self.get_active_window().browse()
        return 0

    def do_activate(self):
        window = self.get_active_window()
        if window is None:
            style = Gtk.CssProvider()
            style.load_from_string(CSS + folder.CSS)
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), style,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            window = Window(self)
        window.present()
