# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import sys
import resource


def main():
    if os.geteuid() == 0:
        print("Launch DriveDrop from your regular desktop account.", file=sys.stderr)
        return 1
    # The GUI can also launch outside the systemd unit. Keep account state
    # private and apply the service’s core dump limit to this process too.
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.argv[1:2] == ["--rehearsal"]:
        from drivedrop import profile
        profile.rehearsal = True
        del sys.argv[1]
        from drivedrop import runtime as rt
        if any(p.is_symlink() for p in (rt.STATE, rt.CONFIG, rt.FOLDER, rt.PRIVATE_CLIENT.parent)):
            print("Use separate, unlinked folders for the demo profile.", file=sys.stderr)
            return 1
    if sys.argv[1:] == ["--setup-google"]:
        from drivedrop.provision import run
        return run()
    if len(sys.argv) == 3 and sys.argv[1] == "--native-mount" and sys.argv[2].isdigit():
        from drivedrop.filesystem import mount
        return mount(int(sys.argv[2]))
    if sys.argv[1:] == ["--background"]:
        from drivedrop.runtime import background
        return background()
    if sys.argv[1:] in (["-h"], ["--help"]):
        print("Run drivedrop to connect Google Drive and share files in ~/DriveDrop. Use --browse for the on-demand folder.")
        print("For a separate demo profile, use --rehearsal.")
        return 0
    if sys.argv[1:] == ["--version"]:
        print("DriveDrop 1.8.4")
        return 0
    from drivedrop.ui import Application
    return Application().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
