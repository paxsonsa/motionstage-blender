# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""A car on a coast road at dusk, with three cameras. Something to film, and something for a motion base to follow.

    blender --python examples/coast_road.py

It makes a new scene and leaves the ones in your file alone. The car is 4.4 m long and drives at 11 m/s for 15 seconds.
"""
import math

import bpy
from mathutils import Matrix, Vector, noise

FIRST, LAST = -40, 420  # metres of road
START, SPEED = 60, 11
FRAMES, FPS = 360, 24

scene = bpy.data.scenes.new("Coast road")
for window in bpy.context.window_manager.windows:
    window.scene = scene


# ---------- the shape of the road ----------
def at(d):
    """The middle of the road after d metres. It runs along -Y, with bends and hills."""
    return Vector((26 * math.sin(d / 95) + 9 * math.sin(d / 41 + 1), -d, 3.2 * math.sin(d / 70) + 1.1 * math.sin(d / 23 + 0.6)))


def ahead(d, reach=0.5):
    return (at(d + reach) - at(d - reach)).normalized()


def right(d):
    t = ahead(d)
    return Vector((t.y, -t.x, 0)).normalized()


# ---------- building blocks ----------
def material(name, color, rough=0.6, metal=0.0, glow=0.0, coat=0.0):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    s = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED").inputs
    s["Base Color"].default_value = *color, 1
    s["Roughness"].default_value = rough
    s["Metallic"].default_value = metal
    s["Coat Weight"].default_value = coat
    if glow:
        s["Emission Color"].default_value = *color, 1
        s["Emission Strength"].default_value = glow
    m.diffuse_color = *color, 1
    return m


def add(name, data, parent=None):
    o = bpy.data.objects.new(name, data)
    scene.collection.objects.link(o)
    o.parent = parent
    return o


def mesh(name, points, faces, look, parent=None, bevel=0.0, smooth=False):
    data = bpy.data.meshes.new(name)
    data.from_pydata(points, [], faces)
    data.materials.append(look)
    data.polygons.foreach_set("use_smooth", [smooth or bevel > 0] * len(data.polygons))
    data.update()
    o = add(name, data, parent)
    if bevel:
        b = o.modifiers.new("Bevel", "BEVEL")
        b.width, b.segments, b.limit_method = bevel, 3, "ANGLE"
    return o


def box(name, size, place, look, parent=None, bevel=0.0, turn=0.0):
    points = [(x * size[0] / 2, y * size[1] / 2, z * size[2] / 2) for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)]
    o = mesh(name, points, [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)], look, parent, bevel)
    o.location, o.rotation_euler = place, (0, 0, turn)
    return o


def ribbon(name, left, right_edge, look, lift=0.0, step=2, dashes=None):
    """A strip along the road. `dashes` is how often one starts and how long it is."""
    points, faces = [], []
    for i in range((LAST - FIRST) // step):
        d = FIRST + i * step
        if dashes and d % dashes[0] >= dashes[1]:
            continue
        n = len(points)
        points += [at(e) + right(e) * side + Vector((0, 0, lift)) for e in (d, d + step) for side in (left, right_edge)]
        faces.append((n, n + 1, n + 3, n + 2))
    return mesh(name, points, faces, look, smooth=True)


# ---------- the place ----------
def build_road():
    white, yellow = material("White paint", (0.75, 0.72, 0.62)), material("Yellow paint", (0.8, 0.42, 0.05))
    ribbon("Road", -4.6, 4.6, material("Asphalt", (0.018, 0.019, 0.022), 0.38))
    ribbon("Left line", -4.15, -4.0, white, 0.012)
    ribbon("Right line", 4.0, 4.15, white, 0.012)
    ribbon("Middle line", -0.07, 0.07, yellow, 0.012, 1, (9, 4))
    steel = material("Steel", (0.42, 0.43, 0.45), 0.38, 0.9)
    points = [at(d) + right(d) * 5.4 + Vector((0, 0, z)) for d in range(FIRST, LAST, 2) for z in (0.52, 0.80)]
    rail = mesh("Guard rail", points, [(i, i + 2, i + 3, i + 1) for i in range(0, len(points) - 2, 2)], steel)
    rail.modifiers.new("Thickness", "SOLIDIFY").thickness = 0.06
    for d in range(FIRST, LAST, 4):
        box("Rail post", (0.1, 0.1, 0.9), at(d) + right(d) * 5.46 + Vector((0, 0, 0.35)), steel)


def build_poles():
    wood = material("Wood", (0.045, 0.032, 0.024), 0.9)
    tops = []
    for d in range(-20, LAST, 34):
        foot, r = at(d) - right(d) * 8.2, right(d)
        box("Pole", (0.22, 0.22, 8.6), foot + Vector((0, 0, 4)), wood)
        box("Pole arm", (2.2, 0.14, 0.14), foot + Vector((0, 0, 7.7)), wood, turn=math.atan2(r.y, r.x))
        tops.append((foot + Vector((0, 0, 7.85)), r))
    wires = bpy.data.curves.new("Wires", "CURVE")
    wires.dimensions, wires.bevel_depth = "3D", 0.018
    wires.materials.append(wood)
    for side in (-1, 0, 1):
        for (a, r), (b, q) in zip(tops, tops[1:]):
            line = wires.splines.new("POLY")
            line.points.add(12)
            for i, p in enumerate(line.points):
                k = i / 12
                p.co = *(a + r * side).lerp(b + q * side, k) - Vector((0, 0, 4 * k * (1 - k))), 1
    add("Wires", wires)


def build_land():
    """Hills on the left, the sea on the right, and two ridges far away."""
    points, faces = [], []
    wide, long = 70, 118
    for j in range(long):
        d = FIRST + (LAST - FIRST) * j / (long - 1)
        for i in range(wide):
            side = -190 + 300 * i / (wide - 1)
            p = at(d) + right(d) * side
            rough = noise.noise((p.x * 0.018, p.y * 0.018, 2)) + noise.noise((p.x * 0.06, p.y * 0.06, 7)) * 0.28
            if side < 0:
                height = max(0, -side - 6) * 0.32 + rough * (22 * min(1, -side / 60) + 2)
            else:
                height = -max(0, side - 7) * 0.42 + rough * 1.8
            points.append((p.x, p.y, p.z - 0.12 + height * min(1, max(0, (abs(side) - 5.2) / 16))))
    for j in range(long - 1):
        faces += [(j * wide + i, j * wide + i + 1, (j + 1) * wide + i + 1, (j + 1) * wide + i) for i in range(wide - 1)]
    mesh("Land", points, faces, material("Land", (0.060, 0.052, 0.036), 0.95), smooth=True)
    mesh("Sea", [(-900, -1400, -16), (1400, -1400, -16), (1400, 500, -16), (-900, 500, -16)], [(0, 1, 2, 3)],
         material("Sea", (0.02, 0.045, 0.065), 0.12))
    for k, (far, tall, color) in enumerate(((520, 62, (0.035, 0.034, 0.045)), (760, 96, (0.07, 0.066, 0.085)))):
        points, n = [], 120
        for i in range(n + 1):
            a = math.radians(-50 + 95 * i / n)
            ends = max(0, min(1, (i - 22 + k * 6) / 34)) * min(1, (n - i) / 34)
            top = tall * (0.35 + 0.9 * abs(noise.noise((i * 0.09, k * 9, 0))) + 0.22 * noise.noise((i * 0.33, k, 3))) * ends
            x, y = at(200).x - math.sin(a) * far, -200 - math.cos(a) * far
            points += [(x, y, -30), (x, y, top - 10)]
        mesh("Ridge", points, [(2 * i, 2 * i + 2, 2 * i + 3, 2 * i + 1) for i in range(n)], material("Ridge", color, 1))


def build_sky():
    world = scene.world = bpy.data.worlds.new("Dusk")
    world.use_nodes = True
    tree = world.node_tree
    tree.nodes.clear()
    where, split, ramp, back, out = (tree.nodes.new("ShaderNode" + n) for n in ("TexCoord", "SeparateXYZ", "ValToRGB", "Background", "OutputWorld"))
    tree.links.new(where.outputs["Generated"], split.inputs[0])
    tree.links.new(split.outputs["Z"], ramp.inputs[0])
    tree.links.new(ramp.outputs[0], back.inputs[0])
    tree.links.new(back.outputs[0], out.inputs[0])
    stops = ramp.color_ramp.elements
    stops[0].color, stops[1].color = (1.0, 0.40, 0.13, 1), (0.012, 0.028, 0.075, 1)
    for height, color in ((0.045, (0.92, 0.36, 0.16, 1)), (0.13, (0.42, 0.23, 0.22, 1)), (0.30, (0.10, 0.12, 0.21, 1))):
        stops.new(height).color = color
    back.inputs[1].default_value = 0.75
    sun = bpy.data.lights.new("Sun", "SUN")
    sun.energy, sun.angle, sun.color = 2.2, 0.03, (1, 0.55, 0.28)
    add("Sun", sun).rotation_euler = math.radians(81), 0, math.radians(-152)


# ---------- the car ----------
def build_car():
    """Its nose points along -Y, like most cars in Blender."""
    car = add("Car", None)
    car.empty_display_size = 0.5
    red, glass = material("Car paint", (0.42, 0.028, 0.018), 0.28, 0.25, coat=1), material("Glass", (0.012, 0.016, 0.022), 0.06, 0.4)
    rubber, chrome = material("Rubber", (0.012, 0.012, 0.013), 0.7), material("Chrome", (0.7, 0.7, 0.72), 0.18, 1)
    # Slices from back to front: y, half the width at the bottom and the belt line, height of the bottom, the top and the belt line.
    slices = ((2.18, .74, .80, .34, .86, .62), (2.02, .80, .88, .26, .93, .62), (1.2, .82, .92, .22, .97, .62),
              (-.6, .82, .92, .22, .93, .60), (-1.7, .80, .89, .24, .82, .56), (-2.12, .74, .80, .32, .70, .52))
    points = [p for y, w, b, low, top, belt in slices for p in
              ((-w, y, low), (w, y, low), (b, y, belt), (b * .93, y, top), (-b * .93, y, top), (-b, y, belt))]
    sides = [(6 * i + j, 6 * i + (j + 1) % 6, 6 * i + 6 + (j + 1) % 6, 6 * i + 6 + j) for i in range(5) for j in range(6)]
    mesh("Body", points, sides + [(5, 4, 3, 2, 1, 0), tuple(range(30, 36))], red, car, 0.05)
    mesh("Windows", [(-.82, 1.62, .93), (.82, 1.62, .93), (.62, .88, 1.36), (-.62, .88, 1.36),
                     (.60, -.12, 1.37), (-.60, -.12, 1.37), (.80, -.88, .91), (-.80, -.88, .91)],
         [(0, 1, 2, 3), (3, 2, 4, 5), (5, 4, 6, 7), (1, 6, 4, 2), (0, 3, 5, 7), (0, 7, 6, 1)], glass, car, 0.05)
    box("Roof", (1.12, 0.9, 0.05), (0, 0.38, 1.37), red, car, 0.02)
    for x in (-0.80, 0.80):
        for y in (1.30, -1.34):
            for name, radius, width, look in (("Tyre", 0.34, 0.24, rubber), ("Rim", 0.21, 0.255, chrome)):
                n = 36
                ring = [(s * width / 2, radius * math.cos(2 * math.pi * i / n), radius * math.sin(2 * math.pi * i / n)) for i in range(n) for s in (-1, 1)]
                tread = [(2 * i, 2 * ((i + 1) % n), 2 * ((i + 1) % n) + 1, 2 * i + 1) for i in range(n)]
                caps = [tuple(reversed(range(0, 2 * n, 2))), tuple(range(1, 2 * n, 2))]
                mesh(name, ring, tread + caps, look, car, 0.03).location = x, y, 0.34
    tail, head = material("Tail light", (0.9, 0.02, 0.01), 0.4, glow=1.6), material("Head light", (1, 0.86, 0.62), 0.3, glow=22)
    for x in (-0.56, 0.56):
        box("Tail light", (0.42, 0.05, 0.13), (x, 2.185, 0.70), tail, car, 0.01)
        box("Head light", (0.30, 0.06, 0.13), (x, -2.10, 0.60), head, car, 0.01)
        beam = bpy.data.lights.new("Beam", "SPOT")
        beam.energy, beam.color, beam.spot_size, beam.spot_blend, beam.shadow_soft_size = 2600, (1, 0.84, 0.6), math.radians(58), 0.7, 0.08
        o = add("Beam", beam, car)
        o.location, o.rotation_euler = (x, -2.25, 0.62), (math.radians(-83), 0, 0)
    box("Number plate", (0.44, 0.03, 0.12), (0, 2.20, 0.50), material("Number plate", (0.8, 0.78, 0.7), 0.5), car)
    box("Rear bumper", (1.62, 0.12, 0.11), (0, 2.20, 0.38), chrome, car, 0.03)
    box("Front bumper", (1.56, 0.12, 0.10), (0, -2.14, 0.40), chrome, car, 0.03)
    glow = bpy.data.lights.new("Tail glow", "POINT")
    glow.energy, glow.color, glow.shadow_soft_size = 16, (1, 0.06, 0.02), 0.4
    add("Tail glow", glow, car).location = 0, 2.7, 0.7
    return car


def drive(car):
    """In the right lane, over a road that is not quite flat."""
    heading = lambda d: math.atan2(ahead(d, 2).x, -ahead(d, 2).y)
    for frame in range(1, FRAMES + 1):
        d = START + SPEED * (frame - 1) / FPS
        car.location = at(d) + right(d) * 2 + Vector((0, 0, 0.012 * math.sin(d * 2.1) + 0.008 * math.sin(d * 4.7 + 1)))
        bend = heading(d + 2) - heading(d - 2)
        car.rotation_euler = (-math.asin(ahead(d, 1.3).z) + 0.012 * math.sin(d * 2.1 + 0.8),
                              0.9 * bend + 0.01 * math.sin(d * 1.3), heading(d))
        car.keyframe_insert("location", frame=frame)
        car.keyframe_insert("rotation_euler", frame=frame)


def camera(name, car, place, look_at, lens):
    """`place` and `look_at` are seen from the car."""
    data = bpy.data.cameras.new(name)
    data.lens, data.clip_end = lens, 3000
    a, b = (car.matrix_world @ Vector(p) for p in (place, look_at))
    o = add(name, data)
    o.matrix_world = Matrix.Translation(a) @ (b - a).to_track_quat("-Z", "Y").to_matrix().to_4x4()
    return o


scene.render.fps, scene.frame_start, scene.frame_end = FPS, 1, FRAMES
scene.render.resolution_x, scene.render.resolution_y = 1920, 1080
scene.view_settings.view_transform = "AgX"
scene.view_settings.look = "AgX - Medium High Contrast"
build_road()
build_poles()
build_land()
build_sky()
the_car = build_car()
drive(the_car)
scene.frame_set(120)
scene.camera = camera("Chase", the_car, (2.5, 7.0, 1.5), (-0.9, -6, 0.75), 32)
camera("Bonnet", the_car, (-1.7, -6.4, 0.74), (0.15, 0, 0.74), 50)
camera("Hill", the_car, (24, -34, 9.5), (0, -2, 0.3), 75)
if hasattr(the_car, "motionstage_exposed"):
    the_car.motionstage_exposed = True  # the same as "Put on stage" in the MotionStage tab
