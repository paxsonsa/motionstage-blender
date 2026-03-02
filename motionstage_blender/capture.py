"""Viewport capture via GPU offscreen rendering.

Uses ``gpu.types.GPUOffScreen`` to render the 3D scene at a fixed resolution,
independent of Blender's viewport pane size.  The capture produces raw RGBA
bytes suitable for H.264 encoding.

**Threading constraint**: all GPU work (``draw_view3d``, ``read_color``) must
run from Blender's main thread inside a draw handler — *not* from a timer
callback.  The companion code in ``service.py`` / ``addon.py`` coordinates
this by using a ``bpy.app.timers`` tick to call ``area.tag_redraw()``, which
triggers a ``SpaceView3D.draw_handler`` where the actual capture happens.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import bpy

LOGGER = logging.getLogger("motionstage_blender.capture")


class ViewportCapture:
    """Manages GPU offscreen rendering for viewport streaming."""

    def __init__(self, width: int, height: int) -> None:
        import gpu

        if width % 2 != 0 or height % 2 != 0:
            raise ValueError("width and height must be even for H.264 encoding")

        self._width = width
        self._height = height
        self._offscreen = gpu.types.GPUOffScreen(width, height)
        LOGGER.info("Created GPUOffScreen %dx%d", width, height)

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    def capture_frame(self, context: bpy.types.Context) -> bytes | None:
        """Render the active camera view and return raw RGBA bytes.

        **Must be called from a draw handler** (GPU context required).

        Returns ``None`` if the scene has no active camera or the context is
        unsuitable for offscreen rendering.
        """
        import gpu

        scene = context.scene
        camera = scene.camera
        if camera is None:
            LOGGER.debug("No active camera — skipping capture")
            return None

        space = context.space_data
        region = context.region
        if space is None or region is None:
            return None

        depsgraph = context.evaluated_depsgraph_get()
        view_matrix = camera.matrix_world.inverted()
        projection_matrix = camera.calc_matrix_camera(
            depsgraph,
            x=self._width,
            y=self._height,
        )

        self._offscreen.draw_view3d(
            scene=scene,
            view_layer=context.view_layer,
            view3d=space,
            region=region,
            view_matrix=view_matrix,
            projection_matrix=projection_matrix,
            do_color_management=True,
            draw_background=True,
        )

        with self._offscreen.bind():
            fb = gpu.state.active_framebuffer_get()
            buffer = fb.read_color(0, 0, self._width, self._height, 4, 0, 'UBYTE')

        # ``buffer`` supports the Python buffer protocol —
        # ``bytes(buffer)`` copies into a contiguous ``bytes`` object.
        return bytes(buffer)

    def free(self) -> None:
        """Release the GPU offscreen framebuffer."""
        if self._offscreen is not None:
            self._offscreen.free()
            self._offscreen = None  # type: ignore[assignment]
            LOGGER.info("Freed GPUOffScreen")
