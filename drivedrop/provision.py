# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Local, one-time maintainer setup. No network, sign-in, or token import."""
import json
import os
from pathlib import Path
import secrets
import stat

from . import personal, runtime as rt
from .auth import AuthError


class SetupError(Exception):
    pass


_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_NOFOLLOW | os.O_CLOEXEC
_UNSAFE = "Choose a local Google Desktop registration outside synced folders. Keep it private."
_CONFLICT = "A different or unsafe registration already exists. Nothing was replaced."


def _local(path):
    home = Path.home()
    # Reject indirect paths, including a private settings folder moved into Drive.
    if (not path.is_absolute() or path != path.resolve()
            or any(path.is_relative_to(root) for root in
                   (rt.FOLDER, home / "DriveDrop", home / "DriveDrop Demo",
                    home / "DriveDrop-Portable", home / "sync"))):
        raise SetupError(_UNSAFE)


def _settings(source):
    _local(source)
    with os.fdopen(os.open(source, _FLAGS), "rb") as stream:
        _local(Path(os.readlink(f"/proc/self/fd/{stream.fileno()}")))
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > 65536):
            raise SetupError(_UNSAFE)
        return personal.publisher_fields(stream.read(65537))


def install(source):
    """Return False for the same existing registration. Never overwrite another file."""
    dest = rt.PRIVATE_CLIENT
    try:
        fields = _settings(Path(source))
        _local(dest.parent)
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = os.open(dest.parent, _FLAGS | os.O_DIRECTORY)
        try:
            if Path(os.readlink(f"/proc/self/fd/{parent}")) != dest.parent:
                raise SetupError(_UNSAFE)
            info = os.fstat(parent)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise SetupError("Your DriveDrop settings directory must be private (mode 0700).")
            tmp = ".setup-" + secrets.token_hex(16)
            fd = os.open(tmp, os.O_WRONLY | os.O_NOFOLLOW | os.O_EXCL | os.O_CREAT, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(json.dumps({"installed": fields}).encode())
                    stream.flush()
                    os.fchmod(fd, 0o600)
                    os.fsync(fd)
                try:
                    os.link(tmp, dest.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                except FileExistsError:
                    try:
                        if personal._private_client(dest) == {k: fields[k] for k in ("client_id", "client_secret")}:
                            return False
                    except AuthError:
                        pass
                    raise SetupError(_CONFLICT) from None
            finally:
                os.unlink(tmp, dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)
    except AuthError:
        raise SetupError("Choose the original Desktop app JSON from Google Cloud project drivedrop-519314.") from None
    except (OSError, RuntimeError, ValueError):
        raise SetupError(_UNSAFE) from None
    return True


def run():
    from .ui import Adw, Gtk, Gio, GLib, box, label, icon, button
    app = Adw.Application(application_id="org.drivedrop.PrivateSetup",
                          flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(app):
        window = Adw.ApplicationWindow(application=app, title="DriveDrop", default_width=460,
                                        default_height=434)
        view = Adw.ToolbarView()
        bar = Adw.HeaderBar()
        bar.set_title_widget(Adw.WindowTitle(title="DriveDrop", subtitle="Private setup"))
        view.add_top_bar(bar)
        body = box(16)
        body.set_margin_top(18)
        body.set_margin_bottom(30)
        body.set_margin_start(30)
        body.set_margin_end(30)
        body.set_valign(Gtk.Align.CENTER)
        body.append(icon(88))
        title = label("Prepare the demo" if rt.REHEARSAL else "Set up Google sign-in", "title-1")
        body.append(title)
        note = label("Before recording, choose the Desktop app JSON for the DriveDrop project. "
                     "DriveDrop saves the registration in your private settings on this computer.")
        body.append(note)
        detail = label("No connection to Google or file sync during setup.", "dim-label", "caption")
        body.append(detail)

        def selected(dialog, result):
            try:
                path = dialog.open_finish(result).get_path()
                if not path:
                    raise SetupError(_UNSAFE)
                install(path)
            except GLib.Error:
                return
            except SetupError as exc:
                title.set_label("Check the setup file")
                note.set_label(str(exc))
                return
            title.set_label("Google sign-in is ready")
            note.set_label("Open DriveDrop and choose Connect Google Drive. Use a separate Google account "
                           "with sample files for the recording.")
            detail.set_label("The demo uses Home → DriveDrop Demo." if rt.REHEARSAL else
                             "This step didn’t sign in or sync any files.")
            choose.set_visible(False)
            done.set_visible(True)
            done.grab_focus()

        def browse():
            dialog = Gtk.FileDialog(title="Choose the Google Desktop registration", accept_label="Set up")
            filters = Gio.ListStore.new(Gtk.FileFilter)
            kind = Gtk.FileFilter()
            kind.set_name("Desktop registration (*.json)")
            kind.add_pattern("*.json")
            filters.append(kind)
            dialog.set_filters(filters)
            dialog.open(window, None, selected)

        choose = button("Choose registration…", browse, True)
        done = button("Done", window.close, True)
        for action in (choose, done):
            action.set_halign(Gtk.Align.CENTER)
            body.append(action)
        done.set_visible(False)
        view.set_content(body)
        window.set_content(view)
        window.present()

    app.connect("activate", activate)
    return app.run([])
