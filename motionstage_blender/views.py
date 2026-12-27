# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""Renders what a camera sees into a buffer the hub can encode."""
import time

import bpy
import gpu


def find_view3d(scene):
    """The largest 3D viewport of a scene. Its shading settings decide how the stream looks."""
    best = None
    for window in bpy.context.window_manager.windows:
        if window.scene != scene:
            continue  # Blender crashes when it draws one scene with the view layer of another
        for area in window.screen.areas:
            if area.type == "VIEW_3D" and (best is None or area.width * area.height > best[0]):
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                if region:
                    best = (area.width * area.height, area.spaces.active, region, window)
    return best[1:] if best else None


def active_window():
    """The frame buffer of the window that Blender draws in now, or None right after a window closed.

    Every window has its own graphics context, and this tells them apart. When any window closes, Blender has none
    until it draws again. Timers run before that, and a picture drawn then crashes Blender.
    """
    try:
        gpu.types.GPUFrameBuffer()  # this raises an error, what comes next would crash too
    except RuntimeError:
        return None
    return gpu.state.active_framebuffer_get()


def is_open(window):
    try:
        window.is_bound
    except ReferenceError:  # the frame buffer goes with its window
        return False
    return True


FEW = 4


def lower_samples(depsgraph):
    """Keeps EEVEE quick while somebody watches.

    Blender works through every viewport sample again for each picture of a moving camera, 16 unless the
    user changed it. Four look the same on a device and take a fifth of the time. Changing the setting
    makes EEVEE start over, so it stays down for as long as somebody watches instead of for each picture.

    This is the copy of the scene that Blender draws from. The scene itself keeps the user's number,
    or ours would end up in undo steps and saved files.
    """
    ee = getattr(depsgraph.scene_eval, "eevee", None)
    # Blender makes a new copy now and then, so look every time.
    if hasattr(ee, "taa_samples") and not 0 < ee.taa_samples <= FEW:  # 0 never stops sampling
        ee.taa_samples = FEW


def restore_samples():
    for s in bpy.data.scenes:
        s.update_tag()  # makes the copies anew


class View:
    """One streamed camera."""

    STEPS = (1.0, 0.75, 0.5, 0.35)

    def __init__(self):
        self.offscreens = {}  # one for each window, because what has drawn in one gives empty pictures in all others
        self.buffer = None
        self.size = (0, 0)
        self.last = 0.0
        self.due = 0.0
        self.cost = 0.0
        self.step = 0
        self.since = 0.0
        self.dirty = True
        self.sent_t = 0

    def resize(self, height, aspect, window):
        k = self.STEPS[self.step]
        h = max(64, int(height * k) // 2 * 2)
        w = max(64, int(h * aspect) // 2 * 2)
        if (w, h) != self.size:
            self.free()
            self.buffer = gpu.types.Buffer("UBYTE", w * h * 4)
            self.size = (w, h)
        for gone in [k for k in self.offscreens if not is_open(k)]:
            self.offscreens.pop(gone).free()
        if window not in self.offscreens:
            self.offscreens[window] = gpu.types.GPUOffScreen(w, h)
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

    def render(self, scene, camera, active, height, budget, aspect, clean=True):
        """Returns (width, height, buffer), bottom row first, or None without a viewport.

        `active` is what active_window says, `budget` is seconds per picture.
        """
        where = find_view3d(scene)
        if where is None:
            return None
        space, region, window = where
        t0 = time.perf_counter()
        w, h = self.resize(height, aspect, active)
        offscreen = self.offscreens[active]
        layer = window.view_layer
        depsgraph = layer.depsgraph
        lower_samples(depsgraph)
        overlays = space.overlay.show_overlays
        if clean and overlays:
            space.overlay.show_overlays = False
        try:
            offscreen.draw_view3d(scene, layer, space, region, camera.matrix_world.normalized().inverted(),
                                  camera.calc_matrix_camera(depsgraph, x=w, y=h),
                                  do_color_management=True, draw_background=True)
        finally:
            if clean and overlays:
                space.overlay.show_overlays = True
        with offscreen.bind():
            gpu.state.active_framebuffer_get().read_color(0, 0, w, h, 4, 0, "UBYTE", data=self.buffer)
        now = time.perf_counter()
        self.adapt(now - t0, budget, now)
        return w, h, self.buffer

    def free(self):
        for offscreen in self.offscreens.values():
            offscreen.free()
        self.offscreens = {}
        self.buffer = None
        self.size = (0, 0)
