# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reading, moving and keying Blender objects. Knows nothing about networking."""
import contextlib
import itertools
import math
import re
import time
import uuid

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Euler, Matrix, Quaternion, Vector

from .motionstage import space
from .motionstage.host import camera as camera_subject

ID = "motionstage_id"


def tidy(v):
    """Blender stores 32-bit floats. Compare and publish at a precision that survives it."""
    return float("%.5g" % v)


def unit(scene):
    """Blender units per metre."""
    return 1.0 / (scene.unit_settings.scale_length or 1.0)


def aspect(scene):
    r = scene.render
    return (r.resolution_x * r.pixel_aspect_x) / max(1e-6, r.resolution_y * r.pixel_aspect_y)


def frame_rate(scene):
    return scene.render.fps / (scene.render.fps_base or 1.0)


def set_frame_rate(scene, fps):
    whole = round(fps)
    scene.render.fps = max(1, math.ceil(fps - 1e-6))
    # 23.976 and friends are a whole rate slowed down by 1.001.
    scene.render.fps_base = 1.0 if abs(fps - whole) < 1e-3 else scene.render.fps / fps if abs(scene.render.fps / fps - 1.001) > 1e-4 else 1.001


# -- identity ----------------------------------------------------------------

class Directory:
    """Subject id to object. Ids live on the object, so takes still match next week.

    Objects are never held on to: undo and file loads replace them behind our back.
    """

    def __init__(self):
        self.by_uid = {}
        self.names = {}

    def scan(self, scene):
        found = {}
        # The scene's own camera comes first, so it is camera A on every device.
        for o in sorted(scene.objects, key=lambda o: (o.type != "CAMERA", o != scene.camera, o.name)):
            if o.type != "CAMERA" and not o.motionstage_exposed and not o.motionstage_controls:
                continue
            uid = o.session_uid
            sid = self.by_uid.get(uid) or o.get(ID)
            if not sid or sid in found:  # new, or a duplicate that copied its source's id
                sid = "o" + uuid.uuid4().hex[:10]
            self.by_uid[uid] = sid
            if o.get(ID) != sid:
                try:
                    o[ID] = sid
                except (AttributeError, TypeError, RuntimeError):
                    pass  # linked from a library: the id lasts for this session
            found[sid] = o
        self.names = {k: o.name for k, o in found.items()}
        return found

    def get(self, sid):
        name = self.names.get(sid)
        o = bpy.data.objects.get(name) if name else None
        if name and (o is None or self.by_uid.get(o.session_uid) != sid):  # it has another name since the last scan, or is gone
            o = next((x for x in bpy.data.objects if self.by_uid.get(x.session_uid) == sid), None)
            self.names[sid] = o.name if o else None
        return o


# -- channels ----------------------------------------------------------------

def _focus_get(o, scene):
    dof = o.data.dof
    if dof.focus_object:
        local = o.matrix_world.inverted() @ dof.focus_object.matrix_world.translation
        return max(0.0, -local.z) / unit(scene)
    return dof.focus_distance / unit(scene)


def describe(o, scene):
    """The subject document for an object."""
    if o.type == "CAMERA":
        d = o.data
        s = camera_subject(o.name, tidy(aspect(scene)), tidy(d.lens), tidy(_focus_get(o, scene)),
                           tidy(d.dof.aperture_fstop), tidy(d.sensor_width))
        s["focus"] = {"mode": "manual" if d.dof.use_dof else "off"}
    else:
        s = {"name": o.name, "kind": "light" if o.type == "LIGHT" else "object", "aspect": 1.0, "channels": {}}
        if o.type == "LIGHT":
            top = 10.0 if o.data.type == "SUN" else 5000.0
            s["channels"]["energy"] = {"label": "Power", "value": tidy(o.data.energy), "min": 0.0,
                                       "max": max(top, tidy(o.data.energy)), "unit": "" if o.data.type == "SUN" else "W"}
    for key, v in o.items():
        if key == ID or not isinstance(v, float):
            continue
        ui = o.id_properties_ui(key).as_dict()
        lo, hi = ui.get("soft_min", 0.0), ui.get("soft_max", 1.0)
        if hi - lo > 1e6:
            lo, hi = min(0.0, v), max(1.0, v)
        s["channels"]["prop:" + key] = {"label": key.replace("_", " ").capitalize(), "value": tidy(v),
                                        "min": lo, "max": hi, "unit": ""}
    for c in o.motionstage_controls:
        at = control(o, c.path)
        if at and not has_wheel(o, c.path):  # older files can have both
            s["channels"]["path:" + c.path] = {"label": c.name, "value": tidy(at[0]() * at[2]), "min": c.low, "max": c.high, "unit": at[3]}
    return s


def has_wheel(o, path):
    """Whether a number is on a wheel by itself while its object is on stage. With two, a take would not know which one counts."""
    own = {"CAMERA": ("data.lens", "data.dof.aperture_fstop", "data.dof.focus_distance"), "LIGHT": ("data.energy",)}
    return path in own.get(o.type, ()) or any(isinstance(v, float) and path in (k, '["%s"]' % bpy.utils.escape_identifier(k)) for k, v in o.items())


def _modifiers(o):
    """How paths of modifiers start: in Blender, and as we remember them. A modifier's number outlives its name."""
    return [('modifiers["%s"].' % bpy.utils.escape_identifier(m.name), "modifiers[#%d]." % m.persistent_uid)
            for m in o.modifiers if hasattr(m, "persistent_uid")]


def keep(o, path):
    """The path to remember for a path from Blender."""
    for theirs, ours in _modifiers(o):
        if path.startswith(theirs):
            return ours + path[len(theirs):]
    return path


def find(o, path):
    """(owner, property, index or None, path in Blender without the index) for a path we remember, or None."""
    if '"' in path:
        return None  # it goes by a name, such as a constraint's, and would break with the next rename
    for theirs, ours in _modifiers(o):
        if path.startswith(ours):
            path = theirs + path[len(ours):]
            break
    m = re.fullmatch(r"(?:(.+)\.)?(\w+)(?:\[(\d+)\])?", path)
    try:
        owner = o.path_resolve(m[1]) if m[1] else o
        return owner, owner.bl_rna.properties[m[2]], m[3] and int(m[3]), path[:m.end(2)]
    except (KeyError, ValueError, AttributeError, TypeError):
        return None


def control(o, path):
    """Any number of an object, its modifiers or its data, such as `rotation_euler[0]` or `data.energy`.

    Returns (get, set, shown per stored, unit), or None when there is no such number.
    """
    at = find(o, path)
    if at is None:
        return None
    block, prop, index, _ = at
    name = prop.identifier
    try:
        value = getattr(block, name) if index is None else getattr(block, name)[index]
    except (AttributeError, IndexError, TypeError):
        return None
    if prop.type not in {"FLOAT", "INT"} or prop.is_readonly or not prop.is_animatable or not isinstance(value, (int, float)):
        return None
    whole = prop.type == "INT"

    def put(v):
        v = round(v) if whole else v
        if index is None:
            setattr(block, name, v)
        else:
            getattr(block, name)[index] = v

    angle = prop.unit == "ROTATION"
    return (lambda: getattr(block, name) if index is None else getattr(block, name)[index]), put, 180 / math.pi if angle else 1.0, "°" if angle else ""


def reach(o, path):
    """A useful range for a wheel: the property's own, or one around where it is now."""
    get, _, k, _ = control(o, path)
    prop = find(o, path)[1]
    lo, hi, v = prop.soft_min * k, prop.soft_max * k, get() * k
    if k != 1.0 and hi - lo > 360:
        return -180.0, 180.0
    if hi - lo > 1e5:
        r = max(5.0, 2 * abs(v))
        return (0.0 if lo == 0 else v - r), v + r
    return lo, hi


def set_channel(o, scene, name, value):
    if name.startswith("prop:"):
        o[name[5:]] = value
        o.update_tag()
    elif name.startswith("path:"):
        at = control(o, name[5:])
        if at:
            at[1](value / at[2])
    elif o.type == "CAMERA":
        d = o.data
        if name == "focal":
            d.lens = value
        elif name == "sensor":
            d.sensor_width = value
        elif name == "fstop":
            d.dof.aperture_fstop = value
        elif name == "focus":
            if d.dof.focus_object:  # even None to None makes Blender sort out the whole scene again
                d.dof.focus_object = None
            d.dof.focus_distance = value * unit(scene)
    elif name == "energy" and o.type == "LIGHT":
        o.data.energy = value


# -- poses -------------------------------------------------------------------

def get_pose(o, scene):
    p, q, _ = o.matrix_world.decompose()
    return space.from_z_up(tuple(p), (q.x, q.y, q.z, q.w), unit(scene))


def matrix_for(o, scene, position, rotation):
    (x, y, z), (qx, qy, qz, qw) = space.to_z_up(position, rotation, unit(scene))
    size = o.matrix_world.to_scale()
    if not all(size):
        size = Vector(s or 1.0 for s in size)  # a parent is scaled to nothing now, but may not stay that way
    return Matrix.LocRotScale(Vector((x, y, z)), Quaternion((qw, qx, qy, qz)), size)


def set_pose(o, scene, position, rotation):
    o.matrix_world = matrix_for(o, scene, position, rotation)


def depth(o):
    """How many parents are above an object."""
    return depth(o.parent) + 1 if o.parent else 0


# -- picking -----------------------------------------------------------------

def pick(o, scene, depsgraph, u, v):
    """What the camera sees at u right, v down (0 to 1). Returns (object, depth, point on the object) or None."""
    tr, br, bl, tl = (Vector(c) for c in o.data.view_frame(scene=scene))
    at = tl + (tr - tl) * u + (bl - tl) * v
    m = o.matrix_world.normalized()
    if o.data.type == "ORTHO":
        origin, aim = m @ Vector((at.x, at.y, 0.0)), m.to_3x3() @ Vector((0, 0, -1))
    else:
        origin, aim = m.translation, m.to_3x3() @ at.normalized()
    hit, where, _, _, target, placed = scene.ray_cast(depsgraph, origin, aim)
    if not hit:
        return None
    # Focus is a plane, so measure along the view axis, not along the ray.
    return target, depth_of(o, scene, where), placed.inverted_safe() @ where


def depth_of(o, scene, where):
    return -(o.matrix_world.normalized().inverted() @ where).z / unit(scene)


def where(o, scene, world):
    """(u, v, depth in metres) of a world point in a camera's picture."""
    p = world_to_camera_view(scene, o, world)
    return p.x, 1.0 - p.y, depth_of(o, scene, world)


def face(o):
    """Where to focus on a character: its head bone, or the top of whatever it is."""
    if o.type == "ARMATURE":
        heads = [b for b in o.pose.bones if "head" in b.name.lower()]
        if heads:
            b = min(heads, key=lambda b: len(b.name))
            return o.matrix_world @ ((b.head + b.tail) / 2)
    corners = [o.matrix_world @ Vector(c) for c in o.bound_box]
    top = max(c.z for c in corners)
    mid = sum(corners, Vector()) / 8
    return Vector((mid.x, mid.y, mid.z + 0.75 * (top - mid.z)))


def subject_in_frame(o, scene, depsgraph, current):
    """The character or stage prop nearest the middle of the picture that nothing stands in front of."""
    best = None
    eye = o.matrix_world.translation
    for x in scene.objects:
        if x.type not in {"ARMATURE", "MESH"} or (x.type == "MESH" and not x.motionstage_exposed) or not x.visible_get():
            continue
        p = face(x)
        u, v, d = where(o, scene, p)
        if d < 0.1 or not (0.03 < u < 0.97 and 0.0 < v < 1.0):
            continue
        # The one we have wins a close call, so focus does not hop between two people.
        score = abs(u - 0.5) + 0.012 * d - (0.08 if x.name == current else 0.0)
        if best and score >= best[0]:
            continue
        way = p - eye
        hit, at, *_ = scene.ray_cast(depsgraph, eye, way.normalized())
        if hit and (at - eye).length < way.length - 0.6 * unit(scene):
            continue
        best = (score, x.name)
    return best and best[1]


# -- takes -------------------------------------------------------------------

def _curves(block, name, keep):
    """A new action on `block` and a function that fills one F-curve of it.

    With `keep` it starts as a copy of the action that was there, so the other animation goes on.
    """
    data = block.animation_data or block.animation_data_create()
    old, slot = data.action, getattr(data, "action_slot", None)
    if old:
        old.use_fake_user = True  # earlier takes stay in the file
    keep = keep and old
    if keep:
        action = old.copy()
        action.name = name
    else:
        action = bpy.data.actions.new(name)
    action.use_fake_user = True
    if hasattr(action, "slots"):  # 4.4 and newer
        slot = keep and slot and action.slots.get(slot.identifier) or action.slots.new(id_type=block.id_type, name=block.name)
        layer = action.layers[0] if action.layers else action.layers.new("Take")
        strip = layer.strips[0] if layer.strips else layer.strips.new(type="KEYFRAME")
        curves = strip.channelbag(slot, ensure=True).fcurves
        data.action = action
        data.action_slot = slot
    else:
        curves = action.fcurves
        data.action = action

    def fill(path, index, frames, values):
        there = curves.find(path, index=index)
        if there:
            curves.remove(there)
        fc = curves.new(path, index=index)
        n = len(values)
        fc.keyframe_points.add(n)
        co = [0.0] * (2 * n)
        co[0::2], co[1::2] = frames, values
        fc.keyframe_points.foreach_set("co", co)
        linear = bpy.types.Keyframe.bl_rna.properties["interpolation"].enum_items["LINEAR"].value
        fc.keyframe_points.foreach_set("interpolation", [linear] * n)
        fc.update()

    return fill


def _home(o, scene, name):
    """Where a channel is keyed: (on the object's data?, data path, index, stored per shown)."""
    if name.startswith("prop:"):
        return False, '["%s"]' % bpy.utils.escape_identifier(name[5:]), 0, 1.0
    if name.startswith("path:"):
        at = control(o, name[5:])
        if at is None:
            return None
        _, _, index, path = find(o, name[5:])
        return path.startswith("data."), path.removeprefix("data."), index or 0, 1.0 / at[2]
    if o.type == "CAMERA":
        return {"focal": (True, "lens", 0, 1.0), "fstop": (True, "dof.aperture_fstop", 0, 1.0),
                "focus": (True, "dof.focus_distance", 0, unit(scene))}.get(name)
    if o.type == "LIGHT" and name == "energy":
        return True, "energy", 0, 1.0
    return None


def animated(o):
    return any(b is not None and b.animation_data and b.animation_data.action for b in (o, o.data))


class Rendering(Exception):
    """Blender renders, and these keys have to wait until it is done."""


def rendering():
    return bpy.app.is_job_running("RENDER")


def bake(scene, take, found):
    """One key per frame for each (object, track) of a take. Returns the objects that got any.

    A take says where things are in the world. Keys are in the space of the parent, wherever that is in each frame. So the
    timeline shows an object where the take has it, also if its parent has another way to go since then. Constraints and
    drivers of the object itself act on top of its keys, as they do while the take plays.
    """
    in_take = {o for o, _ in found}
    ride = {o: track for o, track in found if track["pose"] and _may_move(o.parent, o.parent_type, in_take)}
    if ride and rendering():
        raise Rendering  # to add and remove objects while a render goes on can crash Blender
    keys = {o: _key_values(o, scene, take, track) for o, track in found}  # first, because a lens or a wheel can drive the parent
    for o, track in found:
        if track["pose"] and o not in ride:
            _key_poses(o, scene, take, track, *keys[o])
    # The take can move the parent too, or something that the parent follows. That is keyed before what it carries.
    needs = {o: _above(scene, o) for o in ride}
    while ride:
        ready = [o for o in ride if not any(x in needs[o] for x in ride if x != o)] or list(ride)  # Blender cannot solve a ring either
        spaces = _follow(scene, ready, _frames(take), set().union(*(needs[o] for o in ready)))
        for o in ready:
            _key_poses(o, scene, take, ride.pop(o), *keys[o], spaces[o])
    return [o for o, _ in found if keys[o][0]]


def _frames(take):
    return [take["start"] + i for i in range(take["frames"])]


def _may_move(parent, how, in_take):
    """Whether a parent may move by itself. When in doubt it does, which only costs a moment."""
    if parent is None:
        return False
    data = parent.animation_data
    if data and (data.action or data.nla_tracks or data.drivers) or parent.constraints or parent.rigid_body:
        return True
    if parent in in_take or how != "OBJECT" or parent.type == "CURVE" or _scripts():
        return True
    return _may_move(parent.parent, parent.parent_type, in_take)


def _scripts():
    """What others run in every new frame. It can move anything."""
    return [f for f in (*bpy.app.handlers.frame_change_pre, *bpy.app.handlers.frame_change_post)
            if not str(getattr(f, "__module__", "")).startswith(__package__)]


@contextlib.contextmanager
def _stand_ins(scene, objects, there=False):
    """An empty under the same parent for each object, in a scene of our own. Yields (scene, layer, empties).

    There Blender works out only what these hang on, whatever that is. It takes microseconds where a frame of the user's
    scene can take a tenth of a second. And the user's scene keeps its frame, and what somebody moved but did not key.
    That is only so without `layer.update()`: it makes Blender write what it works out here into the objects themselves.
    With `there` the empties go into the user's scene after all.
    """
    stage, layer, empties = scene, bpy.context.view_layer, []
    if not there:
        stage = bpy.data.scenes.new("MotionStage")
        layer = stage.view_layers[0]
    handlers = () if there else (bpy.app.handlers.frame_change_pre, bpy.app.handlers.frame_change_post)
    scripts = [list(h) for h in handlers]
    try:
        for h in handlers:
            h.clear()  # scripts look for their objects in the scene that they get, and find nothing in ours
        if not there:
            stage.frame_current, stage.active_clip = scene.frame_current, scene.active_clip
            for name in ("fps", "fps_base", "frame_map_old", "frame_map_new", "use_simplify", "simplify_subdivision",
                         "resolution_x", "resolution_y", "pixel_aspect_x", "pixel_aspect_y"):
                setattr(stage.render, name, getattr(scene.render, name))
            for theirs, ours in ((scene, stage), (bpy.context.view_layer, layer)):
                for name, value in theirs.items():  # drivers can ask for a number of the active scene
                    if isinstance(value, (int, float)):
                        ours[name] = value
        for o in objects:
            e = bpy.data.objects.new("MotionStage", None)
            empties.append(e)
            for name in o.bl_rna.properties.keys():
                if "parent" in name.split("_"):  # its type, bone, vertices and inverse too
                    setattr(e, name, getattr(o, name))
            stage.collection.objects.link(e)
        if not there:
            stage.frame_set(stage.frame_current)
        yield stage, layer, empties
    finally:
        for h, was in zip(handlers, scripts):
            h[:] = was
        for e in empties:
            bpy.data.objects.remove(e)
        if not there:
            bpy.data.scenes.remove(stage)


def _above(scene, o):
    """The objects that have a say in where the parent of an object is, and the scene if one of them reads something from it."""
    with _stand_ins(scene, [o]) as (_, layer, empties):
        # `depsgraph.ids` leaves out the targets of constraints and drivers.
        return {x for x in (*bpy.data.objects, scene) if x not in empties and x.evaluated_get(layer.depsgraph).is_evaluated}


def _simulated_from(scene, things, first):
    """The first frame of the simulations that move some of these, or None. They run only in the user's scene, from frame to frame."""
    caches = []
    for x in things - {scene}:
        if x.rigid_body and scene.rigidbody_world:
            caches.append(scene.rigidbody_world.point_cache)
        for m in x.modifiers:
            if m.type in {"CLOTH", "SOFT_BODY"}:
                caches.append(m.point_cache)
            elif m.type == "DYNAMIC_PAINT" and m.canvas_settings:
                caches += [s.point_cache for s in m.canvas_settings.canvas_surfaces]
            elif m.type == "PARTICLE_INSTANCE" and m.object:
                caches += [p.point_cache for p in m.object.particle_systems]
            elif m.type == "NODES" and getattr(m, "bakes", None):
                caches.append(None)
    return min((first if c and c.is_baked else min(first, c.frame_start if c else scene.frame_start) for c in caches), default=None)


def _in_doubt(scene, things):
    """Whether some of these may ask for something that only the user's scene has, such as its camera."""
    if _scripts() or scene in things and scene.animation_data:
        return True
    for x in things - {scene}:
        nodes = [m.node_group for m in x.modifiers if m.type == "NODES" and m.node_group]
        for i in (x, x.data, getattr(x.data, "shape_keys", None), *nodes):
            for d in i.animation_data.drivers if i and i.animation_data else ():
                if any(v.type == "CONTEXT_PROP" for v in d.driver.variables) or d.driver.type == "SCRIPTED" and not d.driver.is_simple_expression:
                    return True  # any Python can be in there
        if any(c.type in {"FOLLOW_TRACK", "CAMERA_SOLVER", "OBJECT_SOLVER"} for c in x.constraints):
            return True
        if nodes and any(n.bl_idname == "GeometryNodeInputActiveCamera" for t in bpy.data.node_groups for n in t.nodes):
            return True
    return False


def _follow(scene, objects, frames, needs):
    """{object: [the space it is in, for each frame]}. `needs` is what has a say in that."""
    first = math.floor(frames[0])
    start = _simulated_from(scene, needs, first)
    if start is None:
        spaces = _walk(scene, objects, frames, needs)
        if not _in_doubt(scene, needs):
            return spaces
        # A few frames of the user's scene show whether ours is right. Not at even distances, because things go round.
        # This is for the few cases that need it: a new frame there takes back what somebody moved but did not key.
        some = sorted({round(k * (len(frames) - 1)) for k in (0, 0.17, 0.45, 0.71, 1)})
        if _walk(scene, objects, [frames[i] for i in some]) == {o: [s[i] for i in some] for o, s in spaces.items()}:
            return spaces
        start = first
    lead = range(start, first)
    return {o: s[len(lead):] for o, s in _walk(scene, objects, [*lead, *frames]).items()}


def _walk(scene, objects, frames, needs=None):
    """{object: [the space it is in, for each of these frames]}, in a scene of our own if we know what they need."""
    was, part = scene.frame_current, scene.frame_subframe
    there = needs is None
    spaces = {o: [] for o in objects}
    with _stand_ins(scene, objects, there) as (stage, layer, empties):
        try:
            for f in _count(frames):
                if not there and scene in needs:
                    scene.evaluated_get(layer.depsgraph).frame_current = math.floor(f)  # drivers read the frame from this copy
                stage.frame_set(math.floor(f), subframe=f % 1)
                for o, e in zip(objects, empties):
                    spaces[o].append(e.evaluated_get(layer.depsgraph).matrix_world.copy())
        finally:
            if there:
                scene.frame_set(was, subframe=part)
    return spaces


def _count(frames):
    """Goes through the frames. If that takes a while, the mouse pointer counts to 100."""
    wm, due, shown = bpy.context.window_manager, time.perf_counter() + 0.5, False
    try:
        for i, f in enumerate(frames):
            yield f
            if time.perf_counter() > due:
                if not shown:
                    wm.progress_begin(0, 100)
                shown, due = True, time.perf_counter() + 0.1
                wm.progress_update(100 * i // len(frames))
    finally:
        if shown:
            wm.progress_end()


def _stretched(scene, take):
    """Where the keys go. With Time Stretching, Blender looks for those of a frame somewhere else."""
    k = scene.render.frame_map_old / scene.render.frame_map_new
    return [f * k for f in _frames(take)]


def _key_values(o, scene, take, track):
    """Keys everything but the places of one object. Returns what fills its curves, None if the take has nothing for it, and the curves it has now."""
    label = "%s %s" % (take["name"], o.name)
    posed = bool(track["pose"])
    frames = _stretched(scene, take)
    mine, data = [], []  # curves for the object, and for its camera or light
    for name, values in track.get("channels", {}).items():
        if posed and name.startswith(("path:location[", "path:rotation_")):
            continue  # the poses have it
        home = _home(o, scene, name)
        if home and values:
            on_data, path, index, k = home
            (data if on_data else mine).append((path, index, [v * k for v in values]))
    if o.type == "CAMERA" and "focus" in track.get("channels", {}):
        o.data.dof.focus_object = None
    fill = None
    for block, name, curves in ((o.data, label + (" lens" if o.type == "CAMERA" else " data"), data), (o, label, mine)):
        if curves or posed and block == o:
            fill = _curves(block, name, keep=not posed)
            for path, index, values in curves:
                fill(path, index, frames[:len(values)], values)
    return fill, mine


def _key_poses(o, scene, take, track, fill, mine, spaces=None):
    """Keys the places of one object. `spaces` is what it is in, frame by frame. Without them its parent stands still."""
    still = (o.parent.matrix_world @ o.matrix_parent_inverse).inverted_safe() if o.parent else Matrix()
    to_local = (m.inverted_safe() for m in spaces) if spaces else itertools.repeat(still)
    mode = o.rotation_mode
    shift, turn = o.delta_location.copy(), Quaternion()  # Blender adds the deltas to the keys
    if mode == "QUATERNION":
        turn = o.delta_rotation_quaternion.inverted()
    elif mode != "AXIS_ANGLE":
        turn = Euler(o.delta_rotation_euler, mode).to_quaternion().inverted()
    by_quaternion = mode in {"QUATERNION", "AXIS_ANGLE"}
    loc, rot = [], []
    last = None
    for p, to in zip(track["pose"], to_local):
        m = to @ matrix_for(o, scene, p[:3], p[3:])
        loc.append(m.to_translation() - shift)
        q = turn @ m.to_quaternion()
        if by_quaternion:
            if last and last.dot(q) < 0:
                q.negate()
            last = q
            if mode == "AXIS_ANGLE":
                axis, angle = q.to_axis_angle()
                q = (angle, *axis)
        else:
            last = q = q.to_euler(mode, last) if last else q.to_euler(mode)
        rot.append(tuple(q))
    frames = _stretched(scene, take)
    path = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}.get(mode, "rotation_euler")
    places = [(path, i, [v[i] for v in values]) for path, values in (("location", loc), (path, rot)) for i in range(len(values[0]))]
    for path, index, values in places + mine:  # the others once more, so the places come first in the editors
        fill(path, index, frames[:len(values)], values)


def add_camera(scene, like=None):
    """A new camera where `like` is, or at the origin at eye height."""
    data = like.data.copy() if like and like.type == "CAMERA" else bpy.data.cameras.new("Camera")
    if data.animation_data:
        data.animation_data_clear()
    o = bpy.data.objects.new("Camera", data)
    scene.collection.objects.link(o)
    if like:
        o.matrix_world = like.matrix_world.normalized()
    else:
        set_pose(o, scene, (0.0, 1.6, 0.0), (0.0, 0.0, 0.0, 1.0))
    if scene.camera is None:
        scene.camera = o
    return o
