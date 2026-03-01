from __future__ import annotations

bl_info = {
    "name": "MotionStage Blender Integration",
    "author": "MotionStage",
    "version": (0, 1, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar > MotionStage",
    "description": "Run MotionStage live/record workflows and manage mappings/runs",
    "warning": "",
    "doc_url": "",
    "tracker_url": "",
    "category": "Animation",
}

try:
    import bpy  # type: ignore
except Exception:  # pragma: no cover
    bpy = None

if bpy is not None:
    from .addon import register, unregister
else:
    def register() -> None:  # pragma: no cover
        raise RuntimeError("Blender bpy module is required to register this add-on")

    def unregister() -> None:  # pragma: no cover
        return None


__all__ = ["bl_info", "register", "unregister"]
