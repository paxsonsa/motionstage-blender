# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""MotionStage for Blender. See session.py for how it runs."""
from . import session, ui


def register():
    ui.register()
    session.register()


def unregister():
    session.unregister()
    ui.unregister()
