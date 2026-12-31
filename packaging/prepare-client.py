#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Install only the reviewed Google Desktop app identity into a binary package.

Run this on a private build host. Never include the registration in a source
archive or pass its contents as command arguments. A desktop client is public:
any recipient can extract both client fields. No user grant belongs here.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

# Pin the public client ID used for the production verification recording.
RELEASE_CLIENT_SHA256 = "242e2f680d1369c07c68b8321a2bbc875ad708e9dbc671ce0a40a3a5285a87b3"
PROJECT = "drivedrop-519314"
REQUIRED = {"project_id", "client_id", "client_secret"}
OPTIONAL = {"auth_uri", "token_uri", "auth_provider_x509_cert_url", "redirect_uris"}


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def extract(raw):
    if len(raw) > 65536:
        raise ValueError
    obj = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(obj, dict) or set(obj) != {"installed"}:
        raise ValueError
    cfg = obj["installed"]
    if not isinstance(cfg, dict) or not REQUIRED <= cfg.keys() <= REQUIRED | OPTIONAL:
        raise ValueError
    if (cfg["project_id"] != PROJECT or
            not re.fullmatch(r"218985830250-[A-Za-z0-9_-]+\.apps\.googleusercontent\.com", cfg["client_id"]) or
            hashlib.sha256(cfg["client_id"].encode("ascii")).hexdigest() != RELEASE_CLIENT_SHA256 or
            not re.fullmatch(r"GOCSPX-[a-zA-Z0-9_-]{20,65}", cfg["client_secret"])):
        raise ValueError
    # Only serialize these three application fields. Never copy input bytes.
    return json.dumps({"installed": {key: cfg[key] for key in sorted(REQUIRED)}},
                      separators=(",", ":")).encode("ascii")


def prepare(dest):
    source = Path(os.environ.get("DRIVEDROP_DESKTOP_FILE", ""))
    if not source.is_absolute():
        raise ValueError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY
    with os.fdopen(os.open(source, flags), "rb") as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 65536 or
                info.st_mode & 0o022 or info.st_nlink != 1 or info.st_uid not in (0, os.getuid())):
            raise ValueError
        registration = extract(f.read(65537))
    for name, payload in (("desktop-client", registration), ("REQUIRE_PUBLISHER", b"desktop-client\n")):
        with (dest / name).open("xb") as target:
            target.write(payload)
            os.fchmod(target.fileno(), 0o644)


if __name__ == "__main__":
    try:
        prepare(Path(sys.argv[1]))
    except (ValueError, TypeError, IndexError, RecursionError, OSError):
        sys.exit("Cannot stage DriveDrop sign-in. Set DRIVEDROP_DESKTOP_FILE to the absolute path "
                 "of the approved Google Desktop client and use a clean build directory.")
