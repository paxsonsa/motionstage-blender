"""Viewport capture via GPU offscreen rendering.

Uses ``gpu.types.GPUOffScreen`` to render the 3D scene at a fixed resolution
and read back the pixels as raw RGBA bytes.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import bpy

LOGGER = logging.getLogger("motionstage_blender.capture")


class ViewportCapture:
    """Manages GPU offscreen rendering for viewport streaming."""

    def __init__(self, width: int, height: int, camera_object_name: str | None = None) -> None:
        import gpu

        if width % 2 != 0 or height % 2 != 0:
            raise ValueError("width and height must be even for H.264 encoding")

        self._width = width
        self._height = height
        self._camera_object_name = (camera_object_name or "").strip() or None
        self._warned_missing_source_camera = False
        self._warned_non_camera_source_object = False
        self._warned_missing_view3d_context = False
        self._offscreen = gpu.types.GPUOffScreen(width, height)
        self._frame_count = 0
        LOGGER.info("Created GPUOffScreen %dx%d", width, height)

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    def capture_frame(self, context: bpy.types.Context) -> bytes | None:
        """Render the scene and read back pixels in one shot.

        Call from a POST_PIXEL draw handler.  Returns raw RGBA bytes,
        or ``None`` if the context or camera is unavailable.
        """
        import gpu

        resolved = self._resolve_draw_context(context)
        if resolved is None:
            if not self._warned_missing_view3d_context:
                LOGGER.warning("No VIEW_3D draw context is available; video capture is paused")
                self._warned_missing_view3d_context = True
            return None

        scene, view_layer, space, region, depsgraph = resolved
        self._warned_missing_view3d_context = False
        camera = self._resolve_camera(scene)
        if camera is None:
            LOGGER.debug("No active camera — skipping capture")
            return None

        w, h = self._width, self._height
        view_matrix = camera.matrix_world.inverted()
        projection_matrix = camera.calc_matrix_camera(depsgraph, x=w, y=h)

        # --- DEBUG: generate test gradient to isolate encoder vs GPU read ---
        if os.environ.get("MOTIONSTAGE_TEST_PATTERN"):
            self._offscreen.draw_view3d(
                scene=scene, view_layer=view_layer, view3d=space, region=region,
                view_matrix=view_matrix, projection_matrix=projection_matrix,
                do_color_management=True, draw_background=True,
            )
            pixels = bytearray(w * h * 4)
            for y in range(h):
                for x in range(w):
                    idx = (y * w + x) * 4
                    pixels[idx] = int(255 * x / w)
                    pixels[idx + 1] = int(255 * y / h)
                    pixels[idx + 2] = 128
                    pixels[idx + 3] = 255
            return bytes(pixels)
        # --- end DEBUG ---

        self._offscreen.draw_view3d(
            scene=scene,
            view_layer=view_layer,
            view3d=space,
            region=region,
            view_matrix=view_matrix,
            projection_matrix=projection_matrix,
            do_color_management=True,
            draw_background=True,
        )

        with self._offscreen.bind():
            fb = gpu.state.active_framebuffer_get()
            buffer = fb.read_color(0, 0, w, h, 4, 0, 'UBYTE')

        buffer.dimensions = w * h * 4
        raw = bytes(buffer)

        # Flip rows: OpenGL reads bottom-to-top, H.264 expects top-to-bottom
        row_size = w * 4
        data = b''.join(raw[(h - 1 - y) * row_size:(h - y) * row_size] for y in range(h))

        self._frame_count += 1
        if self._frame_count <= 3:
            r, g, b, a = data[0], data[1], data[2], data[3]
            LOGGER.info(
                "capture_frame #%d: %d bytes, first pixel (%d,%d,%d,%d)",
                self._frame_count, len(data), r, g, b, a,
            )

        # --- DEBUG: save PNG periodically to /tmp ---
        debug_png_interval = os.environ.get("MOTIONSTAGE_DEBUG_PNG")
        if debug_png_interval:
            interval = int(debug_png_interval) if debug_png_interval != "1" else 24
            if self._frame_count == 1 or self._frame_count % interval == 0:
                self._save_debug_png(data, w, h, self._frame_count)
        # --- end DEBUG ---

        return data

    def _resolve_draw_context(self, context: bpy.types.Context):
        space = getattr(context, "space_data", None)
        region = getattr(context, "region", None)
        if (
            space is not None
            and region is not None
            and getattr(space, "type", None) == "VIEW_3D"
            and getattr(region, "type", None) == "WINDOW"
        ):
            return (
                context.scene,
                context.view_layer,
                space,
                region,
                context.evaluated_depsgraph_get(),
            )

        window_manager = getattr(context, "window_manager", None)
        if window_manager is None:
            return None

        for window in window_manager.windows:
            screen = window.screen
            if screen is None:
                continue
            for area in screen.areas:
                if area.type != "VIEW_3D":
                    continue
                region = next((candidate for candidate in area.regions if candidate.type == "WINDOW"), None)
                if region is None:
                    continue
                space = next((candidate for candidate in area.spaces if candidate.type == "VIEW_3D"), None)
                if space is None:
                    continue
                with context.temp_override(window=window, area=area, region=region):
                    return (
                        context.scene,
                        context.view_layer,
                        space,
                        region,
                        context.evaluated_depsgraph_get(),
                    )

        return None

    def _resolve_camera(self, scene: bpy.types.Scene):
        if self._camera_object_name:
            source = scene.objects.get(self._camera_object_name)
            if source is None:
                if not self._warned_missing_source_camera:
                    LOGGER.warning(
                        "Configured video source '%s' was not found; falling back to scene camera",
                        self._camera_object_name,
                    )
                    self._warned_missing_source_camera = True
            elif source.type == "CAMERA":
                return source
            elif not self._warned_non_camera_source_object:
                LOGGER.warning(
                    "Configured video source '%s' is not a camera (type=%s); falling back to scene camera",
                    self._camera_object_name,
                    source.type,
                )
                self._warned_non_camera_source_object = True
        return scene.camera

    def _save_debug_png(self, data: bytes, w: int, h: int, frame_num: int) -> None:
        """Save raw RGBA frame data as a PNG to /tmp for debugging."""
        try:
            import struct
            import zlib

            path = "/tmp/motionstage_debug.png"

            # PNG expects top-to-bottom; OpenGL reads bottom-to-top — flip rows
            row_size = w * 4
            rows = []
            for y in range(h - 1, -1, -1):
                rows.append(b'\x00' + data[y * row_size:(y + 1) * row_size])
            raw = b''.join(rows)

            def _png_chunk(chunk_type: bytes, chunk_data: bytes) -> bytes:
                c = chunk_type + chunk_data
                crc = struct.pack('>I', zlib.crc32(c) & 0xFFFFFFFF)
                return struct.pack('>I', len(chunk_data)) + c + crc

            ihdr = struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0)  # 8-bit RGBA
            compressed = zlib.compress(raw)

            png = b'\x89PNG\r\n\x1a\n'
            png += _png_chunk(b'IHDR', ihdr)
            png += _png_chunk(b'IDAT', compressed)
            png += _png_chunk(b'IEND', b'')

            with open(path, 'wb') as f:
                f.write(png)
            LOGGER.info("Saved debug PNG: %s (%d bytes)", path, len(png))
        except Exception:
            LOGGER.debug("Failed to save debug PNG", exc_info=True)

    def free(self) -> None:
        """Release the GPU offscreen framebuffer."""
        if self._offscreen is not None:
            self._offscreen.free()
            self._offscreen = None  # type: ignore[assignment]
            LOGGER.info("Freed GPUOffScreen")
