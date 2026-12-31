# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The launcher selects the profile before importing the UI or service."""
rehearsal = False


def arguments():
    return ["--rehearsal"] if rehearsal else []
