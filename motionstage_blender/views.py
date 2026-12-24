# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""Renders what a camera sees into a buffer the hub can encode."""
import time

import bpy
import gpu


def find_view3d():
    """The largest 3D viewport. Its shading settings decide how the stream looks."""
    best = None
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D" and (best is None or area.width * area.height > best[0]):
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                if region:
                    best = (area.width * area.height, area.spaces.active, region, window)
    return best[1:] if best else None


class Samples:
    """Keeps EEVEE quick while somebody watches.

    Blender works through every viewport sample again for each picture of a moving camera, 16 unless the
    user changed it. Four look the same on a device and take a fifth of the time. Changing the setting
    makes EEVEE start over, so it stays down for as long as somebody watches instead of for each picture.
    """

    FEW = 4

    def __init__(self):
        self.own = {}

    def lower(self, scene):
        ee = getattr(scene, "eevee", None)
        if not hasattr(ee, "taa_samples"):
            return
        n = self.own.setdefault(scene.name, ee.taa_samples)
        # An undo can bring the old number back, so look every time. Any other number is the user's choice.
        if ee.taa_samples == n and not 0 < n <= self.FEW:  # 0 never stops sampling
            ee.taa_samples = self.FEW

    def restore(self):
        for name, n in self.own.items():
            s = bpy.data.scenes.get(name)
            # Leave it when the user picked another number meanwhile.
            if s and s.eevee.taa_samples == self.FEW:
                s.eevee.taa_samples = n
        self.own.clear()


class View:
    """One streamed camera."""

    STEPS = (1.0, 0.75, 0.5, 0.35)

    def __init__(self):
        self.offscreen = None
        self.buffer = None
        self.size = (0, 0)
        self.last = 0.0
        self.due = 0.0
        self.cost = 0.0
        self.step = 0
        self.since = 0.0
        self.dirty = True
        self.sent_t = 0

    def resize(self, height, aspect):
        k = self.STEPS[self.step]
        h = max(64, int(height * k) // 2 * 2)
        w = max(64, int(h * aspect) // 2 * 2)
        if (w, h) != self.size:
            self.free()
            self.offscreen = gpu.types.GPUOffScreen(w, h)
            self.buffer = gpu.types.Buffer("UBYTE", w * h * 4)
            self.size = (w, h)
        return self.size

    def adapt(self, cost, budget, now):
        """Shrink the picture before it makes Blender feel slow, grow it back when there is room.

        Only sustained cost counts. A single shader compile can take seconds.
        """
        self.cost += 0.15 * (min(cost, 2.0 * budget) - self.cost)
        up = self.STEPS[self.step - 1] / self.STEPS[self.step] if self.step else 1.0
        if self.cost > 0.85 * budget and self.step < len(self.STEPS) - 1:
            change, patience = 1, 1.0
        elif self.step and self.cost * up * up < 0.8 * budget:
            change, patience = -1, 2.0
        else:
            self.since = now
            return
        if now - self.since > patience:
            self.step += change
            self.since = now
            self.cost = 0.5 * budget

    def render(self, scene, camera, height, budget, aspect, clean=True):
        """Returns (width, height, buffer), bottom row first, or None without a viewport. `budget` is seconds per picture."""
        where = find_view3d()
        if where is None:
            return None
        space, region, window = where
        t0 = time.perf_counter()
        w, h = self.resize(height, aspect)
        layer = window.view_layer
        depsgraph = layer.depsgraph
        overlays = space.overlay.show_overlays
        if clean and overlays:
            space.overlay.show_overlays = False
        try:
            self.offscreen.draw_view3d(scene, layer, space, region, camera.matrix_world.normalized().inverted(),
                                       camera.calc_matrix_camera(depsgraph, x=w, y=h),
                                       do_color_management=True, draw_background=True)
        finally:
            if clean and overlays:
                space.overlay.show_overlays = True
        with self.offscreen.bind():
            gpu.state.active_framebuffer_get().read_color(0, 0, w, h, 4, 0, "UBYTE", data=self.buffer)
        now = time.perf_counter()
        self.adapt(now - t0, budget, now)
        return w, h, self.buffer

    def free(self):
        if self.offscreen:
            self.offscreen.free()
        self.offscreen = self.buffer = None
        self.size = (0, 0)
