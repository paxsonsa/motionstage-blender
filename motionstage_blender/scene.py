# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reading, moving and keying Blender objects. Knows nothing about networking."""
import math
import re
import uuid

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Matrix, Quaternion, Vector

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
    return Matrix.LocRotScale(Vector((x, y, z)), Quaternion((qw, qx, qy, qz)), o.matrix_world.to_scale())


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


def bake(o, scene, take, track):
    """One key per frame. Parented objects get keys in their parent's space, as it is now."""
    label = "%s %s" % (take["name"], o.name)
    posed = bool(track["pose"])
    frames = [take["start"] + i for i in range(take["frames"])]
    mine, data = [], []  # curves for the object, and for its camera or light
    if posed:
        to_local = (o.parent.matrix_world @ o.matrix_parent_inverse).inverted() if o.parent else Matrix()
        loc, rot = [], []
        mode = o.rotation_mode
        last = None
        for p in track["pose"]:
            m = to_local @ matrix_for(o, scene, p[:3], p[3:])
            loc.append(m.to_translation())
            q = m.to_quaternion()
            if mode == "QUATERNION":
                if last and last.dot(q) < 0:
                    q.negate()
                last = q
            elif mode == "AXIS_ANGLE":
                axis, angle = q.to_axis_angle()
                q = (angle, *axis)
            else:
                last = q = q.to_euler(mode, last) if last else q.to_euler(mode)
            rot.append(tuple(q))
        mine += [("location", i, [v[i] for v in loc]) for i in range(3)]
        path = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}.get(mode, "rotation_euler")
        mine += [(path, i, [v[i] for v in rot]) for i in range(len(rot[0]))]
    for name, values in track.get("channels", {}).items():
        if posed and name.startswith(("path:location[", "path:rotation_")):
            continue  # the poses have it
        home = _home(o, scene, name)
        if home and values:
            on_data, path, index, k = home
            (data if on_data else mine).append((path, index, [v * k for v in values]))
    if o.type == "CAMERA" and "focus" in track.get("channels", {}):
        o.data.dof.focus_object = None
    for block, name, curves in ((o, label, mine), (o.data, label + (" lens" if o.type == "CAMERA" else " data"), data)):
        if curves:
            fill = _curves(block, name, keep=not posed)
            for path, index, values in curves:
                fill(path, index, frames[:len(values)], values)
    return len(mine) + len(data)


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
