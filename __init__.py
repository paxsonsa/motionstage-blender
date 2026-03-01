from __future__ import annotations

try:
    from .motionstage_blender import bl_info, register, unregister
except Exception:
    from motionstage_blender import bl_info, register, unregister

__all__ = ["bl_info", "register", "unregister"]
