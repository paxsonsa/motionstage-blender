# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""The whole path: phone, hub, Blender and back. Tests run in order on one Blender."""
import math
import os
import pathlib
import subprocess
import time

import pytest

from desk import Desk
from motionstage import CallFailed, Device
from motionstage.check import FIX, check

CAM = "bpy.data.objects['Camera']"


def sid(b):
    return b.run("result = S.objects.by_uid[%s.session_uid]" % CAM)


@pytest.fixture(scope="session")
def phone(b):
    url = b.run("S.start(); result = S.pairing['url']")
    d = Device(url, "Test phone")
    d.frames = []
    d.on_video = d.frames.append
    b.links.append(d)
    return d


def test_the_scene_is_on_stage(b, phone):
    cams = [s for s in phone.stage["subjects"].values() if s["kind"] == "camera"]
    assert [c["name"] for c in cams] == ["Camera"]
    assert cams[0]["channels"]["focal"]["value"] == 50 and cams[0]["aspect"] == pytest.approx(16 / 9, abs=1e-3)
    assert phone.stage["host"]["app"].startswith("Blender")


def test_walking_moves_the_camera_the_right_way(b, phone):
    cam = sid(b)
    # Level camera at the origin looking along Blender's +Y.
    b.run("from mathutils import Matrix\n%s.matrix_world = Matrix.Rotation(1.5707963, 4, 'X')" % CAM)
    time.sleep(0.3)
    phone.request("rig.grab", {"subject": cam})
    phone.request("rig.config", {"steady": 0})
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.6, every=lambda: (phone.pose((0.5, 1.75, -2.0)), time.sleep(0.01)))
    loc, fwd = b.run("from mathutils import Vector\nm=%s.matrix_world\nresult=[list(m.translation), list(m.to_3x3()@Vector((0,0,-1)))]" % CAM)
    # Right is +X, forward is +Y, up is +Z.
    assert loc == pytest.approx([0.5, 2.0, 0.25], abs=1e-3)
    assert fwd == pytest.approx([0, 1, 0], abs=1e-3)


def test_dials_go_both_ways(b, phone):
    cam = sid(b)
    phone.request("channel.set", {"subject": cam, "channel": "focal", "value": 85})
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 4.2})
    b.wait(lambda: b.run("result=round(%s.data.lens,3)" % CAM) == 85)
    assert b.run("result=round(%s.data.dof.focus_distance,3)" % CAM) == pytest.approx(4.2)
    b.run("%s.data.lens = 24" % CAM)
    b.wait(lambda: phone.stage["subjects"][cam]["channels"]["focal"]["value"] == 24)
    # Nothing records, so an undo step also counts for what a device has in hand.
    b.run("%s\n%s.data.lens = 35\n%s" % (PUSH, CAM, PUSH))
    b.wait(lambda: phone.stage["subjects"][cam]["channels"]["focal"]["value"] == 35)
    step(b, "undo")
    b.wait(lambda: phone.stage["subjects"][cam]["channels"]["focal"]["value"] == 24)


LOOK = "[a.spaces[0].shading for a in bpy.context.window_manager.windows[0].screen.areas if a.type=='VIEW_3D'][0].type='%s'"
SAMPLES = "result = bpy.context.scene.eevee.taa_samples"
DRAWN = "result = bpy.context.window_manager.windows[0].view_layer.depsgraph.scene_eval.eevee.taa_samples"


@pytest.mark.parametrize("look", ["SOLID", "MATERIAL"])
def test_live_view_rate_latency_and_picture(b, phone, look):
    b.run(LOOK % look)
    cam = sid(b)
    phone.request("rig.engage", {"on": False})
    # Aim at the default cube.
    b.run("""from mathutils import Matrix, Vector
c=%s
c.data.lens = 35
c.matrix_world = Matrix.Translation((7.36,-6.93,4.96)) @ Vector((-7.36,6.93,-4.96)).to_track_quat('-Z','Y').to_matrix().to_4x4()""" % CAM)
    time.sleep(0.4)
    phone.request("rig.engage", {"on": True})
    lags = []

    def got(v):
        phone.frames.append(v)
        if v.t:
            lags.append((time.perf_counter_ns() // 1000 - v.t) / 1000)

    phone.on_video = got
    phone.frames.clear()
    phone.request("view.open", {"subject": cam, "height": 720, "fps": 30})
    t0 = time.monotonic()
    pitch = -0.46

    def walk():
        t = time.monotonic() - t0
        phone.pose((0.3 * math.sin(t * 2), 1.5, 0), (math.sin(pitch / 2), 0, 0, math.cos(pitch / 2)))
        time.sleep(1 / 90)

    b.wait(lambda: time.monotonic() - t0 > 1, every=walk)
    warm = len(phone.frames)
    lags.clear()
    b.wait(lambda: time.monotonic() - t0 > 4, timeout=9, every=walk)
    frames = list(phone.frames)
    lags.sort()
    out = pathlib.Path(os.environ.get("MS_SHOTS", b.box))
    data = bytearray()
    for f in frames:
        i = 0
        while i < len(f.data):
            n = int.from_bytes(f.data[i:i + 4], "big")
            data += b"\0\0\0\1" + f.data[i + 4:i + 4 + n]
            i += 4 + n
    (b.box / "view.h264").write_bytes(data)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", b.box / "view.h264", "-vf", "select=eq(n\\,40)",
                    "-frames:v", "1", out / "view.png"], check=True)
    fps, mid = (len(frames) - warm) / 3, lags[len(lags) // 2]
    b.run(LOOK % "SOLID")
    line = look.lower() + " live view %dx%d: %.1f fps, pose to frame received: median %.1f ms, p95 %.1f ms, %.1f Mbit/s" % (
        frames[-1].width, frames[-1].height, fps, mid, lags[int(len(lags) * .95)], sum(len(f.data) for f in frames) * 8 / 4e6)
    print("\n" + line)
    assert frames[-1].height == 720 and fps > 24 and mid < 50


def test_tap_to_focus_hits_the_cube(b, phone):
    cam = sid(b)
    got = phone.request("host.pick", {"subject": cam, "u": 0.5, "v": 0.5})
    assert got["hit"] and got["name"] == "Cube" and 9 < got["depth"] < 13
    assert phone.request("host.pick", {"subject": cam, "u": 0.01, "v": 0.01}) == {"hit": False}
    assert phone.request("host.track", {"subject": cam, "u": 0.5, "v": 0.5})["name"] == "Cube"
    # Focus stays on that spot while the object moves, and lets go when someone sets a distance.
    focus = lambda: phone.stage["subjects"][cam]["channels"]["focus"]["value"]
    b.wait(lambda: abs(focus() - got["depth"]) < 0.02)
    b.run("bpy.data.objects['Cube'].location += %s.matrix_world.to_3x3().col[2] * 2" % CAM)
    b.wait(lambda: abs(focus() - (got["depth"] - 2)) < 0.02)
    b.run("bpy.data.objects['Cube'].location = (0, 0, 0)")
    b.wait(lambda: abs(focus() - got["depth"]) < 0.02)
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 5})
    b.run("bpy.data.objects['Cube'].location.x += 0.5")
    time.sleep(0.3)
    b.wait(lambda: abs(focus() - 5) < 1e-3 and abs(b.run("result=%s.data.dof.focus_distance" % CAM) - 5) < 1e-3)
    b.run("bpy.data.objects['Cube'].location.x = 0")


def test_a_take_becomes_keyframes_that_match_what_was_seen(b, phone):
    cam = sid(b)
    b.run("bpy.context.scene.frame_set(10)")
    b.wait(lambda: phone.stage["timeline"]["frame"] == 10)
    phone.request("take.record")
    t0 = time.monotonic()

    def walk():
        phone.pose((time.monotonic() - t0, 1.5, 0))
        time.sleep(1 / 90)

    b.wait(lambda: time.monotonic() - t0 > 1.0, every=walk)
    # The scene plays along while recording.
    assert b.run("result=bpy.context.scene.frame_current") > 25
    b.wait(lambda: time.monotonic() - t0 > 1.5, every=walk)
    take = phone.request("take.cut")
    phone.request("rig.engage", {"on": False})
    data = phone.request("take.get", {"take": take["id"]})
    n = data["frames"]
    assert data["start"] == 10 and 30 <= n <= 42
    b.wait(lambda: b.run("result=S.notice").startswith("1A_T01 is on"))
    a = b.run("d=%s.animation_data\nresult=[d.action.name, list(d.action.frame_range), d.action_slot is not None]" % CAM)
    assert a == ["1A_T01 Camera", [10.0, 10.0 + n - 1], True]
    phone.request("rig.release")
    i = n // 2
    x, y, z = data["subjects"][cam]["pose"][i][:3]
    loc = b.run("s=bpy.context.scene\ns.frame_set(%d)\nresult=list(%s.evaluated_get(bpy.context.evaluated_depsgraph_get()).matrix_world.translation)" % (10 + i, CAM))
    assert loc == pytest.approx([x, -z, y], abs=1e-3)
    assert b.run("result=%s.data.animation_data.action.name" % CAM) == "1A_T01 Camera lens"


def test_review_overrides_and_undo_does_not_break_the_stage(b, phone):
    take = next(iter(phone.stage["takes"]))
    phone.request("take.play", {"take": take})
    b.wait(lambda: phone.stage["timeline"]["state"] == "playing" and phone.frame_now() > 14)
    phone.request("timeline.pause")
    before = sid(b)
    b.run("w=bpy.context.window_manager.windows[0]\nwith bpy.context.temp_override(window=w):\n    bpy.ops.ed.undo()")
    time.sleep(0.6)
    assert sid(b) == before
    phone.request("host.pick", {"subject": before, "u": 0.5, "v": 0.5})


def test_new_camera_props_and_lights(b, phone):
    made = phone.request("host.camera", {"from": sid(b)})["subject"]
    b.wait(lambda: made in phone.stage["subjects"])
    b.run("c=bpy.data.objects['Cube']; c['wobble']=0.5; c.motionstage_exposed=True; bpy.data.objects['Light'].motionstage_exposed=True")
    cube = b.wait(lambda: next((k for k, s in phone.stage["subjects"].items() if s["name"] == "Cube"), None))
    b.wait(lambda: any(s["kind"] == "light" and "energy" in s["channels"] for s in phone.stage["subjects"].values()))
    phone.request("channel.set", {"subject": cube, "channel": "prop:wobble", "value": 0.9})
    b.wait(lambda: abs(b.run("result=bpy.data.objects['Cube']['wobble']") - 0.9) < 1e-5)
    # Duplicating an object must not produce two subjects with one id.
    b.run("bpy.context.scene.collection.objects.link(bpy.data.objects['Cube'].copy())")
    b.wait(lambda: len([1 for s in phone.stage["subjects"].values() if s["name"].startswith("Cube")]) == 2)


def test_focus_off_and_the_checkbox_are_one_thing(b, phone):
    cam = sid(b)
    dof = lambda: b.run("result=%s.data.dof.use_dof" % CAM)
    mode = lambda: phone.stage["subjects"][cam]["focus"]["mode"]
    phone.request("focus.set", {"subject": cam, "mode": "off"})
    b.wait(lambda: not dof())
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 6})
    b.wait(dof)
    b.run("%s.data.dof.use_dof = False" % CAM)
    b.wait(lambda: mode() == "off")
    b.run("%s.data.dof.use_dof = True" % CAM)
    b.wait(lambda: mode() == "manual")


def test_auto_focus_stays_with_the_person_nearest_the_middle(b, phone):
    cam = sid(b)
    phone.request("take.close")  # a playing take has its own focus
    b.wait(lambda: b.run("result = S.host.stage['timeline']['take']") is None)
    time.sleep(0.3)  # its last pose may still be on the way, and would move the camera back
    b.run("""from mathutils import Matrix
c=%s
c.animation_data_clear(); c.data.animation_data_clear()
c.matrix_world = Matrix.Translation((0,-30,1.6)) @ Matrix.Rotation(1.5707963, 4, 'X')
c.data.lens = 35
for n, x, y in (('Ana', 0.3, -25), ('Ben', 2.2, -22)):
    a = bpy.data.objects.new(n, bpy.data.armatures.new(n))
    bpy.context.scene.collection.objects.link(a)
    a.location = (x, y, 0)
    bpy.context.view_layer.objects.active = a
    bpy.ops.object.mode_set(mode='EDIT')
    e = a.data.edit_bones.new('Head'); e.head, e.tail = (0, 0, 1.5), (0, 0, 1.8)
    bpy.ops.object.mode_set(mode='OBJECT')""" % CAM)
    focus = lambda: phone.stage["subjects"][cam]["focus"]
    dist = lambda: phone.stage["subjects"][cam]["channels"]["focus"]["value"]
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 12})
    phone.request("focus.set", {"subject": cam, "mode": "auto"})
    seen = []
    b.wait(lambda: abs(dist() - 5) < 0.05, every=lambda: seen.append(dist()))
    assert len(set(seen)) > 8, "it eases over, it does not jump"
    b.wait(lambda: focus()["target"] == "Ana")
    u, v = focus()["at"]
    assert 0.5 < u < 0.62 and v == pytest.approx(0.5, abs=0.05)
    # A new distance and auto focus in one breath: the hub and Blender must not end up apart.
    phone.request("focus.set", {"subject": cam, "mode": "manual"})
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 5})
    b.wait(lambda: abs(b.run("result=%s.data.dof.focus_distance" % CAM) - 5) < 1e-3)
    phone.notify("channel.set", {"subject": cam, "channel": "focus", "value": 12})
    phone.notify("focus.set", {"subject": cam, "mode": "auto"})
    b.wait(lambda: focus()["mode"] == "auto" and abs(dist() - 5) < 0.05)
    # Ana walks out of the middle and Ben takes over. Then somebody pulls by hand.
    b.run("bpy.data.objects['Ana'].location.x = 1.9; bpy.data.objects['Ben'].location.x = 0")
    b.wait(lambda: focus()["target"] == "Ben" and abs(dist() - 8) < 0.1)
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 3})
    time.sleep(0.4)
    b.wait(lambda: dist() == 3 and focus() == {"mode": "manual", "target": "", "at": None})
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Ana', 'Ben')]")


def test_any_number_goes_on_a_wheel_and_into_the_take(b, phone):
    cam = sid(b)
    b.run("""o=bpy.data.objects['Cube']
bpy.context.view_layer.objects.active = o
bpy.ops.motionstage.control_add(path='rotation_euler[0]')
bpy.ops.motionstage.control_add(path='location[2]')
o.keyframe_insert('location', index=0, frame=1)
l=bpy.data.objects['Light']
bpy.context.view_layer.objects.active = l
bpy.ops.motionstage.control_add(path='data.shadow_soft_size')""")
    cube = b.wait(lambda: next((k for k, s in phone.stage["subjects"].items() if s["name"] == "Cube" and "path:location[2]" in s["channels"]), None))
    pitch = phone.stage["subjects"][cube]["channels"]["path:rotation_euler[0]"]
    assert (pitch["label"], pitch["unit"], pitch["min"], pitch["max"]) == ("Rotation X", "°", -180, 180)
    b.wait(lambda: any("path:data.shadow_soft_size" in s["channels"] for s in phone.stage["subjects"].values()))
    phone.request("rig.grab", {"subject": cam})
    phone.request("timeline.seek", {"frame": 1})
    phone.request("take.record")
    time.sleep(0.2)
    phone.request("channel.go", {"subject": cube, "channel": "path:rotation_euler[0]", "value": 90, "time": 0.4})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.7)
    take = phone.request("take.cut")
    b.wait(lambda: "Cube" in b.run("result=S.notice"))
    curves = b.run("""a=bpy.data.objects['Cube'].animation_data
bag=a.action.layers[0].strips[0].channelbag(a.action_slot)
result=[[f.data_path, f.array_index, len(f.keyframe_points), f.evaluate(1), f.evaluate(%d)] for f in bag.fcurves]""" % take["take"]["frames"])
    keyed = {(c[0], c[1]): c[2:] for c in curves}
    assert keyed[("location", 0)][0] == 1, "other animation on it stays"
    n, first, last = keyed[("rotation_euler", 0)]
    assert n == take["take"]["frames"] and first == pytest.approx(0, abs=1e-3) and last == pytest.approx(math.pi / 2, abs=0.02)
    assert ("location", 2) not in keyed, "only what changed is keyed"


EDITOR = """w = bpy.context.window_manager.windows[0]
a = next(a for a in w.screen.areas if a.type == 'PROPERTIES')
r = next(r for r in a.regions if r.type == 'WINDOW')
"""
ODD = 'a "b".c[0]\\ \u00fc\u65e5'  # what people call things


def hover(b, tab, path, index=-1, find=""):
    """Put the mouse on a number in the Properties editor. Blender says which one it is over."""
    b.run(EDITOR + "a.spaces[0].context, a.spaces[0].search_filter = %r, %r" % (tab, find))
    x, top, low = b.run(EDITOR + "result = [r.x + r.width * 3 // 5, r.y + r.height, r.y]")
    y = top

    def step():
        nonlocal y
        y = y - 14 if y - 14 > low else top
        b.run("bpy.context.window_manager.windows[0].event_simulate(type='MOUSEMOVE', value='NOTHING', x=%d, y=%d)" % (x, y))

    b.wait(lambda: b.run(EDITOR + """with bpy.context.temp_override(window=w, area=a, region=r):
    p = bpy.context.property
    result = p and [p[1], p[2]]""") == [path, index], 15, every=step)
    return x, y


def put_on_stage(b, *where, **more):
    """Right-click a number and take the last entry of Blender's menu, which is ours."""
    x, y = hover(b, *where, **more)
    for key in ("RIGHTMOUSE", "END", "RET"):
        for value in ("PRESS", "RELEASE"):
            b.run("bpy.context.window_manager.windows[0].event_simulate(type=%r, value=%r, x=%d, y=%d)" % (key, value, x, y))
        time.sleep(0.2)


def pick_object(b, name):
    b.run("""o = bpy.data.objects[%r]
bpy.context.view_layer.objects.active = o
for x in bpy.context.view_layer.objects:
    x.select_set(x == o)""" % name)
    time.sleep(0.2)  # the editor shows its tabs after a redraw


UNDO, REDO, PUSH = ("with bpy.context.temp_override(window=bpy.context.window_manager.windows[0]):\n    bpy.ops.ed." + s for s in ("undo()", "redo()", "undo_push(message='A step')"))


def step(b, way):
    """Undo or redo, as from the keyboard."""
    b.run({"undo": UNDO, "redo": REDO}[way])


WHEELS = "result = [[c.name, c.path] for c in bpy.context.object.motionstage_controls]"


def test_a_right_click_puts_a_number_on_a_wheel(b, phone):
    b.run("""for name, data in ((%r, bpy.data.lights.new(%r, 'SUN')), ('Box', bpy.data.objects['Cube'].data.copy())):
    bpy.context.scene.collection.objects.link(bpy.data.objects.new(name, data))
o = bpy.data.objects['Box']
o.modifiers.new(%r, 'BEVEL').width = 0.1
o.constraints.new('LIMIT_DISTANCE')
o[%r] = 0.5
o['count'] = 3""" % (ODD, ODD, ODD, ODD))
    esc = b.run("result = bpy.utils.escape_identifier(%r)" % ODD)
    channels = lambda name: next((s["channels"] for s in phone.stage["subjects"].values() if s["name"] == name), {})

    pick_object(b, ODD)
    put_on_stage(b, "DATA", "energy")
    b.wait(lambda: channels(ODD).get("energy", {}).get("max") == 10)
    put_on_stage(b, "DATA", "angle")
    b.wait(lambda: b.run(WHEELS) == [["Angle", "data.angle"]])
    b.wait(lambda: channels(ODD).get("path:data.angle", {}).get("unit") == "°")

    # The lens is on a wheel already. A second one would key over what the first one did.
    pick_object(b, "Camera")
    put_on_stage(b, "DATA", "lens")
    put_on_stage(b, "DATA", "clip_end")
    b.wait(lambda: b.run(WHEELS) == [["Clip End", "data.clip_end"]])

    pick_object(b, "Box")
    put_on_stage(b, "OBJECT", "delta_location", 1, find="Delta")
    b.wait(lambda: [w[1] for w in b.run(WHEELS)] == ["delta_location[1]"])
    # A float property of the object gets the same wheel as from "Put on stage".
    put_on_stage(b, "OBJECT", '["%s"]' % esc, find="count")
    b.wait(lambda: "prop:" + ODD in channels("Box"))
    assert len(b.run(WHEELS)) == 1

    # A modifier keeps its wheel when it gets another name, and so do its takes.
    put_on_stage(b, "MODIFIER", 'modifiers["%s"].width' % esc)
    b.wait(lambda: len(b.run(WHEELS)) == 2)
    label, path = b.run(WHEELS)[1]
    assert label == "Width"
    b.wait(lambda: channels("Box").get("path:" + path, {}).get("value") == pytest.approx(0.1))
    b.run("o = bpy.data.objects['Box']; o.modifiers[0].name = 'Soft \"edge\"'; o.name = 'Crate'")
    crate = b.wait(lambda: next((k for k, s in phone.stage["subjects"].items() if s["name"] == "Crate"), None))
    phone.request("rig.grab", {"subject": sid(b)})
    phone.request("take.record")
    time.sleep(0.2)
    phone.request("channel.set", {"subject": crate, "channel": "path:" + path, "value": 0.3})
    b.wait(lambda: abs(b.run("result = bpy.data.objects['Crate'].modifiers[0].width") - 0.3) < 1e-5)
    time.sleep(0.2)  # until the take has a frame with it
    phone.request("take.cut")
    b.wait(lambda: "Crate" in b.run("result = S.notice"))
    assert b.run("""a = bpy.data.objects['Crate'].animation_data
curves = a.action.layers[0].strips[0].channelbag(a.action_slot).fcurves
result = [[c.data_path, round(c.keyframe_points[-1].co.y, 4)] for c in curves]""") == [['modifiers["Soft \\"edge\\""].width', 0.3]]

    # What cannot go on a wheel says so.
    for where, why in ((("CONSTRAINT", 'constraints["Limit Distance"].distance'), "constraints"), (("OBJECT", '["count"]', -1, "count"), "count"),
                       (("WORLD", "mist_settings.start", -1, "Mist"), "Only numbers of the selected object")):
        hover(b, *where)
        said = b.run(EDITOR + """with bpy.context.temp_override(window=w, area=a, region=r):
    try:
        result = str(bpy.ops.motionstage.control_add())
    except RuntimeError as e:
        result = str(e)""")
        assert why in said and "on stage" in said and "Traceback" not in said, said
    assert len(b.run(WHEELS)) == 2

    # Undo takes the last wheel away, redo brings it back.
    put_on_stage(b, "MODIFIER", 'modifiers["Soft \\"edge\\""].segments')
    b.wait(lambda: len(b.run(WHEELS)) == 3)
    step(b, "undo")
    b.wait(lambda: len(b.run(WHEELS)) == 2)
    step(b, "redo")
    b.wait(lambda: len(b.run(WHEELS)) == 3)


def test_a_wheel_does_not_spoil_a_take(b, phone):
    b.run("""cube = bpy.data.objects['Cube'].data.copy()
o = bpy.data.objects.new('Cart', cube)
c = bpy.data.objects.new('Old camera', bpy.data.cameras.new('Old camera'))
for x in (o, c):
    bpy.context.scene.collection.objects.link(x)
o.rotation_mode = 'QUATERNION'
o.modifiers.new('Edge', 'BEVEL').width = 0.1
bpy.context.view_layer.objects.active = o
for path in ('location[0]', 'rotation_quaternion[0]', 'modifiers["Edge"].width'):
    bpy.ops.motionstage.control_add(path=path)
c.motionstage_controls.add().path = 'data.lens'  # from a file that was saved before the lens had only one wheel
bpy.context.view_layer.objects.active = c
bpy.ops.motionstage.control_add(path='data.sensor_width')""")
    of = lambda name: next(((k, s["channels"]) for k, s in phone.stage["subjects"].items() if s["name"] == name), (None, {}))
    b.wait(lambda: "path:data.sensor_width" in of("Old camera")[1] and len(of("Cart")[1]) == 3)
    assert "path:data.lens" not in of("Old camera")[1]
    cart, wheels = of("Cart")
    assert wheels["path:rotation_quaternion[0]"]["label"].endswith("W")
    width = next(k for k in wheels if k.endswith("width"))
    # Blender has no keyframes for the field of view.
    assert "cannot go on stage" in b.run("""try:
    result = str(bpy.ops.motionstage.control_add(path='data.angle'))
except RuntimeError as e:
    result = str(e)""")

    # The poses count, also for an axis that has a wheel.
    phone.request("rig.grab", {"subject": cart})
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    phone.request("timeline.seek", {"frame": 1})
    phone.request("take.record")
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 1.0, every=lambda: (phone.pose((time.monotonic() - t0, 1.5, 0)), time.sleep(0.01)))
    phone.request("take.cut")
    b.wait(lambda: "Cart" in b.run("result = S.notice"))
    first, last = b.run("""a = bpy.data.objects['Cart'].animation_data
curve = a.action.layers[0].strips[0].channelbag(a.action_slot).fcurves.find('location', index=0)
result = [curve.keyframe_points[0].co.y, curve.keyframe_points[-1].co.y]""")
    assert last - first > 0.7
    phone.request("rig.release")

    # Somebody removes the modifier while a device turns its wheel. Everything else goes on.
    turn = lambda: (phone.notify("channel.set", {"subject": cart, "channel": width, "value": 0.1 + time.monotonic() % 1 / 10}), time.sleep(0.01))
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.3, every=turn)
    b.run("bpy.data.objects['Cart'].modifiers.clear()")
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.5, every=turn)
    phone.request("channel.set", {"subject": of("Old camera")[0], "channel": "focal", "value": 61})
    b.wait(lambda: b.run("result = bpy.data.cameras['Old camera'].lens") == 61, 2)
    b.run("for n in ('Cart', 'Old camera'): bpy.data.objects.remove(bpy.data.objects[n])")
    b.wait(lambda: of("Cart")[0] is None and of("Old camera")[0] is None)
    phone.request("rig.grab", {"subject": sid(b)})


def test_the_last_take_does_not_pull_focus_during_the_next(b, phone):
    cam = sid(b)
    phone.request("channel.set", {"subject": cam, "channel": "focal", "value": 28})
    phone.request("take.record")
    time.sleep(0.3)
    phone.request("take.cut")
    b.wait(lambda: b.run("result=bool(%s.data.animation_data and %s.data.animation_data.action)" % (CAM, CAM)))
    phone.request("take.record")
    phone.request("channel.set", {"subject": cam, "channel": "focal", "value": 75})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 1.0)
    assert phone.stage["subjects"][cam]["channels"]["focal"]["value"] == 75
    take = phone.request("take.get", {"take": phone.request("take.cut")["id"]})
    assert take["subjects"][cam]["channels"]["focal"][-1] == 75


def test_a_device_sets_the_frame_rate(b, phone):
    phone.request("timeline.set", {"fps": 23.976})
    b.wait(lambda: b.run("r=bpy.context.scene.render; result=[r.fps, round(r.fps_base,4)]") == [24, 1.001])
    time.sleep(0.5)
    phone.poll()
    assert phone.stage["timeline"]["fps"] == pytest.approx(23.976, abs=1e-3)
    phone.request("timeline.set", {"fps": 24})
    b.wait(lambda: b.run("r=bpy.context.scene.render; result=[r.fps, r.fps_base]") == [24, 1.0])


def test_a_busy_camera_does_not_starve_the_others(b, phone):
    cam, made = [k for k, s in phone.stage["subjects"].items() if s["kind"] == "camera"][:2]
    seen = {}
    phone.on_video = lambda v: seen.__setitem__(v.handle, seen.get(v.handle, 0) + 1)
    b.run(LOOK % "MATERIAL")
    phone.request("view.open", {"subject": cam, "height": 1080, "fps": 60})
    phone.request("view.open", {"subject": made, "height": 240, "fps": 8})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 3, every=lambda: b.run("bpy.data.objects['Cube'].location.x += 0.001; S.dirty()"))
    busy, small = (seen.get(phone.stage["subjects"][k]["handle"], 0) for k in (cam, made))
    b.run(LOOK % "SOLID")
    phone.request("view.close", {"subject": made})
    assert small >= 12 and busy > small, (busy, small)


def test_a_machine_follows_what_blender_animates(b, phone):
    """A motion base wants every frame of the car, not ten a second, and nobody has to watch it."""
    b.run("""import math
o = bpy.data.objects.new("Buck", None)
bpy.context.scene.collection.objects.link(o)
o.motionstage_exposed = True
for f in range(1, 73):
    o.location.z = f / 24
    o.rotation_euler.x = -math.radians(f / 4)
    o.keyframe_insert("location", frame=f)
    o.keyframe_insert("rotation_euler", frame=f)""")
    car = b.wait(lambda: next((k for k, s in phone.stage["subjects"].items() if s["name"] == "Buck"), None))
    for cam in list(phone.stage["views"]):
        phone.request("view.close", {"subject": cam})
    before = phone.stage["timeline"]["frame"]
    phone.request("timeline.seek", {"frame": 1})
    handle = phone.request("motion.open", {"subject": car})["handle"]
    time.sleep(0.2)
    phone.take_poses()
    got = []
    phone.request("timeline.play")
    b.wait(lambda: got and got[-1].position[1] > 2, every=lambda: got.extend(p for p in phone.take_poses() if p.handle == handle))
    phone.request("timeline.pause")
    phone.request("motion.close", {"subject": car})
    heights = [round(p.position[1] * 24) for p in got]
    print("followed %d of %d frames" % (len(set(heights)), heights[-1] - heights[0] + 1))
    assert len(set(heights)) >= 0.9 * (heights[-1] - heights[0] + 1)
    # The time it says it moved is the time the timeline had that frame.
    late = [(p.t - got[0].t) / 1e6 - (h - heights[0]) / 24 for p, h in zip(got, heights)]
    assert max(map(abs, late)) < 0.045, late
    b.run("bpy.data.objects.remove(bpy.data.objects['Buck'])")
    b.wait(lambda: car not in phone.stage["subjects"])
    phone.request("timeline.seek", {"frame": before})
    b.wait(lambda: b.run("result=bpy.context.scene.frame_current") == before)


VIEWS = "import sys\nV = next(m for n, m in sys.modules.items() if n.endswith('.motionstage.views')).View\n"
PLAY = "with bpy.context.temp_override(window=bpy.context.window_manager.windows[0]):\n    bpy.ops.screen.animation_play()"
AUTO_KEY = "bpy.context.preferences.addons['bl_ext.user_default.motionstage'].preferences.auto_key = %s"


@pytest.fixture
def pictures(b, phone):
    """Where everything is in each picture drawn for a camera, as [frame, {name: place}]. As Blender evaluated it, not as it is stored."""
    b.run(AUTO_KEY % False)
    b.run(VIEWS + """import builtins
builtins.drawn, builtins.old_render = drawn, old = [], V.render
builtins.lenses, builtins.eyes = lenses, eyes = [], []
def render(self, scene, *a):
    got = old(self, scene, *a)
    now = bpy.context.window_manager.windows[0].view_layer.depsgraph  # as it was drawn, this does not bring it up to date
    drawn.append([scene.frame_current, {o.name: list(o.evaluated_get(now).matrix_world.translation) for o in scene.objects}])
    eyes.append(list(a[0].matrix_world.translation))
    lenses.append([scene.frame_current, a[0].data.lens])
    return got
V.render = render
def prop(name, y, parent=None, keys=True, offered=True):
    o = bpy.data.objects.new(name, None)
    bpy.context.scene.collection.objects.link(o)
    o.parent, o.motionstage_exposed, o.location.y = parent, offered, y
    for f in range(1, 200) if keys else ():
        o.location.x = f / 10
        o.keyframe_insert("location", index=0, frame=f)
    return o
builtins.prop = prop""")
    before = phone.stage["timeline"]["frame"]
    phone.request("view.open", {"subject": sid(b), "height": 240, "fps": 30})
    yield lambda: b.run("result = list(drawn); drawn.clear()")
    phone.request("view.close", {"subject": sid(b)})
    phone.request("timeline.seek", {"frame": before})
    b.wait(lambda: b.run("result=bpy.context.scene.frame_current") == before)
    b.run(VIEWS + "V.render = old_render\n" + AUTO_KEY % True)


def called(phone, name):
    return next((k for k, s in phone.stage["subjects"].items() if s["name"] == name), None)


def test_a_take_leaves_everything_else_to_its_animation(b, phone, pictures):
    """What the take does not move goes on by itself, in every picture and for a motion base that follows it."""
    cam = sid(b)
    b.run("""prop('Van', 0)
lamp = bpy.data.objects.new('Lamp', bpy.data.lights.new('Lamp', 'POINT'))
other = bpy.data.objects.new('Other camera', bpy.data.cameras.new('Other camera'))
for o in (lamp, other):
    bpy.context.scene.collection.objects.link(o)
lamp.motionstage_exposed = True
lamp.motionstage_controls.add().path = 'data.shadow_soft_size'
for f in range(1, 200):
    lamp.data.energy = f
    lamp.data.keyframe_insert('energy', frame=f)
other.keyframe_insert('location', frame=1)
other.data.dof.focus_object = bpy.data.objects['Van']""")
    lit = "result = [bpy.context.scene.frame_current, bpy.data.lights['Lamp'].energy]"
    van, lamp = b.wait(lambda: called(phone, "Van") and called(phone, "Lamp") and called(phone, "Other camera") and (called(phone, "Van"), called(phone, "Lamp")))
    phone.request("rig.grab", {"subject": cam})
    phone.request("timeline.seek", {"frame": 1})
    phone.request("take.record")
    time.sleep(0.3)
    phone.request("channel.set", {"subject": lamp, "channel": "path:data.shadow_soft_size", "value": 0.5})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.8)
    recorded = b.run(lit)
    take = phone.request("take.cut")["id"]
    handle = phone.request("motion.open", {"subject": van})["handle"]
    pictures()
    phone.request("take.play", {"take": take})
    got = []
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 1.0, every=lambda: got.extend(p.position[0] for p in phone.take_poses() if p.handle == handle))
    played = b.run(lit)
    phone.request("timeline.pause")
    seen = pictures()
    away = [(f, at["Van"][0]) for f, at in seen if abs(at["Van"][0] - f / 10) > 1e-3]
    assert not away, "%d of %d pictures" % (len(away), len(seen))
    assert len(seen) > 8
    assert recorded[0] == recorded[1] and played[0] == played[1], "only the value that somebody changed is held"
    assert len({round(x, 1) for x in got}) > 12, "the motion base goes on too"
    assert b.run("result = bpy.data.objects['Other camera'].data.dof.focus_object is not None")
    phone.request("take.close")
    phone.request("motion.close", {"subject": van})
    phone.request("take.drop", {"take": take})
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Van', 'Lamp', 'Other camera')]")
    b.wait(lambda: not called(phone, "Van"))


def test_a_device_sees_what_somebody_plays_or_drags_in_blender(b, phone, pictures):
    """Also when nothing but the frame changes, and without more work for Blender's own viewport."""
    b.run("""prop('Van', 0)
import builtins
builtins.shown = shown = []
builtins.viewport = bpy.types.SpaceView3D.draw_handler_add(lambda: shown.append(bpy.context.scene.frame_current), (), 'WINDOW', 'POST_PIXEL')""")
    phone.request("timeline.seek", {"frame": 1})
    b.wait(lambda: called(phone, "Van") and b.run("result = bpy.context.scene.frame_current") == 1)
    time.sleep(0.5)
    got = []
    phone.on_video = got.append
    pictures()
    b.run("shown.clear()\n" + PLAY)
    time.sleep(1.5)
    b.run(PLAY)
    seen, shown = pictures(), b.run("result = list(shown)")
    played = len(set(shown))
    print("Blender played %d frames in %d draws, %d of them drawn for the device, %d arrived" % (played, len(shown), len({f for f, _ in seen}), len(got)))
    assert played > 10 and len({f for f, _ in seen}) >= 0.8 * played and len(got) > 8
    assert len(shown) < 1.5 * played

    x, y, width = b.run("""w = bpy.context.window_manager.windows[0]
a = next(a for a in w.screen.areas if a.type == 'DOPESHEET_EDITOR')
r = next(r for r in a.regions if r.type == 'WINDOW')
result = [r.x, r.y + r.height - 12, r.width]""")
    mouse = lambda kind, value, k: b.run("bpy.context.window_manager.windows[0].event_simulate(type=%r, value=%r, x=%d, y=%d)" % (kind, value, x + k * width, y))
    mouse("MOUSEMOVE", "NOTHING", 0.2)
    mouse("LEFTMOUSE", "PRESS", 0.2)
    for i in range(20):
        mouse("MOUSEMOVE", "NOTHING", 0.2 + 0.02 * i)
        time.sleep(0.04)
    mouse("LEFTMOUSE", "RELEASE", 0.58)
    time.sleep(0.3)
    dragged = pictures()
    assert len({f for f, _ in dragged}) > 10
    assert dragged[-1][0] == b.run("result = bpy.context.scene.frame_current") > 20
    away = [(f, at["Van"][0]) for f, at in [*seen, dragged[-1]] if abs(at["Van"][0] - f / 10) > 1e-3]
    assert not away, "%d of %d pictures" % (len(away), len(seen))
    b.run("bpy.types.SpaceView3D.draw_handler_remove(viewport, 'WINDOW')\nbpy.data.objects.remove(bpy.data.objects['Van'])")
    b.wait(lambda: not called(phone, "Van"))


def test_what_a_device_holds_does_not_jump_to_its_animation(b, phone, pictures):
    """Whoever moves the timeline. Also with keys of its own, on a moving parent, and on something that hangs on what another hand holds."""
    second = Device(b.run("result = S.host.request('hub.pairing')['url']"), "Second phone")
    b.links.append(second)
    b.run("""prop('A top', 2, prop('Arm', 1, prop('Z base', 0), keys=False, offered=False))
prop('Seat', 4, prop('Mover', 6), keys=False)
bpy.context.scene.frame_set(5)""")
    b.wait(lambda: called(second, "Seat") and called(phone, "Seat"))
    hands = {}

    def grab(device, name):
        device.request("rig.grab", {"subject": called(phone, name)})
        device.request("rig.config", {"steady": 0})
        hands[device] = (0, 1.5, 0)
        device.pose(hands[device])
        device.request("rig.engage", {"on": True})

    def still():
        for device, at in hands.items():
            device.pose(at() if callable(at) else at)
        time.sleep(1 / 60)

    def run(seconds):
        t0 = time.monotonic()
        b.wait(lambda: time.monotonic() - t0 > seconds, every=still)

    def check(what, *names, ways=("the hub plays", "recording", "Blender plays", "jumping in Blender")):
        run(0.5)  # until it has levelled out
        at = b.run("bpy.context.view_layer.update()\nresult = {n: list(bpy.data.objects[n].matrix_world.translation) for n in %r}" % (names,))
        for how in ways:
            pictures()
            if how == "the hub plays":
                phone.request("timeline.play")
                run(0.7)
                phone.request("timeline.pause")
            elif how == "recording":
                phone.request("take.record")
                run(0.7)
                phone.request("take.drop", {"take": phone.request("take.cut")["id"]})
            elif how == "Blender plays":
                b.run(PLAY)
                run(0.7)
                b.run(PLAY)
            else:
                for f in range(20, 60, 4):
                    b.run("bpy.context.scene.frame_set(%d)" % f)
                    run(0.05)
            seen = pictures()
            away = [(f, n, now[n]) for f, now in seen for n in names if max(abs(p - q) for p, q in zip(now[n], at[n])) > 2e-3]
            assert not away, "%s, %s: %d of %d, %s" % (what, how, len(away), len(seen), away[:3])
            assert len(seen) > 8

    grab(phone, "Seat")
    check("on a moving parent", "Seat")
    grab(phone, "Z base")
    grab(second, "A top")
    check("one on the other", "Z base", "A top")
    hands[phone] = lambda: (math.sin(time.monotonic() * 5), 1.5, 0)
    check("on something that another hand moves", "A top", ways=("the hub plays", "recording"))
    hands[phone] = (0, 1.5, 0)
    # A take of both plays them back where the hands were, and lets go afterwards.
    phone.request("take.record")
    run(1.0)
    at = b.run("result = list(bpy.data.objects['A top'].matrix_world.translation)")
    take = phone.request("take.cut")["id"]
    for device in (phone, second):
        device.request("rig.release")
    phone.request("take.play", {"take": take})
    b.wait(lambda: b.run("result = S.host.stage['timeline']['take']"))
    time.sleep(0.2)
    pictures()
    time.sleep(0.6)
    phone.request("timeline.pause")
    seen = pictures()
    assert len(seen) > 8 and all(now["A top"] == pytest.approx(at, abs=2e-3) for _, now in seen)
    b.run(PLAY)  # it is still open
    time.sleep(0.6)
    b.run(PLAY)
    seen = pictures()
    assert len(seen) > 8 and all(now["A top"] == pytest.approx(at, abs=2e-3) for _, now in seen)
    phone.request("take.close")
    phone.request("take.drop", {"take": take})
    phone.request("timeline.play")
    time.sleep(0.2)
    pictures()
    time.sleep(0.4)
    phone.request("timeline.pause")
    seen = pictures()
    assert len(seen) > 5 and all(now["A top"][0] == pytest.approx(f / 5, abs=1e-3) for f, now in seen)
    b.links.remove(second)
    second.close()
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('A top', 'Arm', 'Z base', 'Seat', 'Mover')]")
    phone.request("rig.grab", {"subject": sid(b)})


def test_hold_keeps_what_a_device_moved_in_this_take(b, phone, pictures):
    """The last take left keys on it. What nobody moved in this take goes on along its own animation, and so does everything while the scene only plays."""
    b.run("""prop('Rider', 4, prop('Bus', 2), keys=False)['Dial'] = 0.0
prop('Untouched', 6)
o = prop('Last take', 0)
for o['Dial'], f in ((0.0, 1), (1.0, 199)):
    o.keyframe_insert('["Dial"]', frame=f)
""" + PUSH)
    b.wait(lambda: all(called(phone, n) for n in ("Rider", "Last take", "Untouched")))
    held = called(phone, "Last take")
    phone.request("channel.set", {"subject": held, "channel": "prop:Dial", "value": 0.7})

    def walk(seconds):
        t0 = time.monotonic()
        b.wait(lambda: time.monotonic() - t0 > seconds, every=lambda: (phone.pose((time.monotonic() - began, 1.5, 0)), time.sleep(1 / 60)))

    def hold(on):
        phone.request("rig.engage", {"on": not on})
        b.wait(lambda: b.run("result = S.engaged(%r)" % called(phone, name)) != on)

    # The bus moves 0.1 in each frame. The hub hears of a frame a little after it began, on a busy computer up to one frame.
    for name, parent, near in (("Last take", 0, 2e-3), ("Rider", 0.1, 0.12)):
        began = time.monotonic()
        phone.request("rig.grab", {"subject": called(phone, name)})
        phone.request("rig.config", {"steady": 0})
        phone.request("timeline.seek", {"frame": 1})
        hold(False)
        walk(0.3)
        phone.request("take.record")
        walk(0.5)
        stood = []
        for _ in range(2):
            hold(True)
            pictures()
            walk(0.6)
            seen = pictures()
            places = [at[name][0] - parent * f for f, at in seen]
            assert len(seen) > 8 and max(places) - min(places) < 1e-3, (name, seen[0], seen[-1])
            stood += seen
            hold(False)
            walk(0.3)
        if name == "Last take":
            phone.request("channel.set", {"subject": called(phone, "Rider"), "channel": "prop:Dial", "value": 0.7})
            time.sleep(0.2)
            # Hold arrives while a script changes the frame.
            stop = b.run("""result = bpy.data.objects['Last take'].location.x
S.host.stage['rigs'][%r]['engaged'] = False
bpy.context.scene.frame_set(int(S.host.frame_now()))
S.next_scan = 0""" % held)
            hold(True)
            b.run("bpy.data.objects['Bus'].location.z += 1\n" + PUSH)
            swap = "a, c = bpy.data.objects['Last take'], bpy.data.objects['Untouched']\na.name = 'x'\nc.name, a.name = 'Last take', 'Untouched'"
            for what, now in (("pass", name), (UNDO, name), (REDO, name), (swap, "Untouched"), (swap, name)):
                b.run(what + "\ndrawn.clear()")
                walk(0.5)
                seen = [at[now][0] for _, at in pictures()]
                assert len(seen) > 8 and seen == pytest.approx([stop] * len(seen), abs=1e-3), what
                assert b.run("result = [bpy.data.objects[n]['Dial'] for n in (%r, 'Rider')]" % now) == pytest.approx([0.7, 0.7]), what
        hold(True)
        # The hub frees it ten seconds after the link is lost. That is too long to wait for here, so pretend.
        assert b.run("""k, stage = %r, S.host.stage
rig, clients = stage['rigs'][k], stage['clients']
who, there = rig['operator'], dict(clients)
rig['operator'] = None
del clients[who]
S.keep_still()
result = [k in S.still]
clients.update(there)
S.keep_still()
result.append(k in S.still)
rig['operator'] = who""" % called(phone, name)) == [True, True], "a device that lost its link did not let go, also when it is back"
        take = phone.request("take.cut")["id"]
        data = phone.request("take.get", {"take": take})
        poses = data["subjects"][called(phone, name)]["pose"]
        away = [(f, at[name][0], poses[f - 1][0]) for f, at in stood if abs(at[name][0] - poses[f - 1][0]) > near]
        assert data["start"] == 1 and not away, "the take has what the pictures show"
        if name == "Last take":
            phone.request("host.bake", {"take": take})
            keys = b.run("c = bpy.data.objects['Last take'].animation_data\nc = c.action.layers[0].strips[0].channelbag(c.action_slot).fcurves[0]\nresult = [c.evaluate(f + 1) for f in range(%d)]" % len(poses))
            assert keys == pytest.approx([p[0] for p in poses], abs=1e-3)
            pictures()
            phone.request("timeline.play")
            walk(0.8)
            phone.request("timeline.pause")
            seen = [(f, at[name][0]) for f, at in pictures() if f < len(keys)]
            assert len(seen) > 8 and all(x == pytest.approx(keys[f - 1], abs=1e-3) for f, x in seen), "the take is over"
        phone.request("take.drop", {"take": take})

    phone.request("rig.grab", {"subject": called(phone, "Untouched")})
    phone.request("take.record")
    time.sleep(0.2)
    pictures()
    time.sleep(0.6)
    seen = pictures()
    phone.request("take.drop", {"take": phone.request("take.cut")["id"]})
    assert len(seen) > 8 and all(at["Untouched"][0] == pytest.approx(f / 10, abs=1e-3) for f, at in seen)
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Rider', 'Bus', 'Last take', 'Untouched')]")
    phone.request("rig.grab", {"subject": sid(b)})


WORST = """import math
from mathutils import Matrix, Quaternion, Vector
def worst(o, take, track):
    # How far the timeline has an object from where the take has it, in millimetres and degrees.
    s, was, first, far, turned = bpy.context.scene, bpy.context.scene.frame_current, int(take['start']), 0.0, 0.0
    for f in range(1, first + take['frames']):  # a simulation needs all of them
        s.frame_set(f)
        if f >= first:
            x, y, z, *q = track['pose'][f - first]
            at, facing, _ = o.evaluated_get(bpy.context.evaluated_depsgraph_get()).matrix_world.decompose()
            off = (Quaternion((1, 0, 0), math.pi / 2) @ Quaternion((q[3], *q[:3]))).inverted() @ facing
            far = max(far, 1000 * (at - Vector((x, -z, y))).length)
            turned = max(turned, math.degrees(2 * math.asin(min(1.0, Vector(off[1:]).length))))
    s.frame_set(was)
    return [far, turned]
"""


def test_keys_match_the_take_in_a_moving_car(b, phone, pictures):
    """In hand for the whole take. The take, its review and the timeline have to show the same shot, and one undo step takes the keys back."""
    b.run(AUTO_KEY % True)
    b.run("""car = prop('Car', 1)
for f in range(1, 200):
    car.rotation_euler = (f / 300, 0, f / 60)
    car.keyframe_insert('rotation_euler', frame=f)
o = bpy.data.objects.new('Rider', bpy.data.cameras.new('Rider'))
bpy.context.scene.collection.objects.link(o)
o.parent, o.location = car, (0, 1, 1)
o.matrix_parent_inverse = car.matrix_world.inverted()""")
    rider = b.wait(lambda: called(phone, "Rider"))
    phone.request("rig.grab", {"subject": rider})
    phone.request("timeline.seek", {"frame": 5})
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    b.wait(lambda: b.run("result = bpy.context.scene.frame_current") == 5)
    keys = "a = bpy.data.objects['Rider'].animation_data\nresult = [a and a.action and a.action.name, bpy.context.scene.frame_end, len(bpy.data.actions), len(bpy.data.scenes)]"
    b.run(PUSH)
    before = b.run(keys)
    phone.request("take.record")
    t0 = time.monotonic()

    def walk():
        t = time.monotonic() - t0
        phone.pose((math.sin(3 * t), 1.5, t), (0, math.sin(t / 2), 0, math.cos(t / 2)))
        time.sleep(1 / 90)

    b.wait(lambda: time.monotonic() - t0 > 1.5, every=walk)
    take = phone.request("take.cut")["id"]
    phone.request("rig.release")
    b.wait(lambda: phone.stage["takes"][take]["sent"])
    data = phone.request("take.get", {"take": take})
    worst = WORST + "take = %r\nresult = worst(bpy.data.objects['Rider'], take, take['subjects'][%r])" % (data, rider)
    far, turned = b.run(worst)
    print("%d frames in the car, the keys are off by %.3f mm and %.4f degrees" % (data["frames"], far, turned))
    assert far < 1 and turned < 0.01

    way = {5 + i: (x, -z, y) for i, (x, y, z, *_) in enumerate(data["subjects"][rider]["pose"])}
    for start, stop in (("take.play", "take.close"), ("timeline.play", "timeline.pause")):
        phone.request("timeline.seek", {"frame": 5})
        time.sleep(0.3)
        pictures()
        phone.request(start, {"take": take} if start == "take.play" else {})
        time.sleep(1.0)
        phone.request("timeline.pause")
        seen = [(f, at["Rider"]) for f, at in pictures() if f in way]
        phone.request(stop)
        away = [f for f, at in seen if math.dist(at, way[f]) > 1e-3]
        assert len(seen) > 8 and not away, (start, away)

    b.run(UNDO)
    assert b.run(keys) == before

    # An older take, after the car got another way to go. What somebody moved and did not key yet has to stay.
    b.run("""car = bpy.data.objects['Car']
car.animation_data_clear()
for f in range(1, 200):
    car.location, car.scale = (-f / 7, f / 20, 0), (2, 2, 2)
    car.keyframe_insert('location', frame=f)
prop('Parked', 9)
bpy.context.scene.frame_set(20)
bpy.data.objects['Parked'].location.x = car.location.z = 77""")
    b.wait(lambda: phone.stage["timeline"]["frame"] == 20)
    now = "result = [bpy.context.scene.frame_current, bpy.data.objects['Parked'].location.x, bpy.data.objects['Car'].location.z, [o.name for o in bpy.context.selected_objects], len(bpy.data.scenes), len(bpy.data.objects)]"
    before = b.run(now)
    phone.request("host.bake", {"take": take})
    assert b.run(now) == before and before[1:3] == [77, 77]
    far, turned = b.run(worst)
    assert far < 1 and turned < 0.01
    phone.request("take.drop", {"take": take})
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Car', 'Rider', 'Parked')]")
    phone.request("rig.grab", {"subject": sid(b)})


def test_pictures_show_what_a_constraint_makes_of_a_move(b, phone, pictures):
    """A camera that stays on its rail, or that a driver lifts, while a device moves it to where it may not be."""
    cam = sid(b)
    b.run("""o = bpy.data.objects['Camera']
rail = o.constraints.new('LIMIT_LOCATION')
rail.name, rail.use_max_x, rail.max_x = 'Rail', True, 0.2
v = o.driver_add('location', 2)
v.driver.expression = '7'""")
    phone.request("rig.grab", {"subject": cam})
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    t0 = time.monotonic()
    b.run("eyes.clear()")

    def walk():
        t = time.monotonic() - t0
        phone.pose((2 + 3 * t, 1.5 + math.sin(9 * t), 0))
        time.sleep(1 / 90)

    b.wait(lambda: time.monotonic() - t0 > 1.5, every=walk)
    eyes = b.run("""result = list(eyes)
o = bpy.data.objects['Camera']
o.constraints.remove(o.constraints['Rail'])
o.driver_remove('location', 2)""")
    phone.request("rig.release")
    wrong = [e for e in eyes if e[0] > 0.2 + 1e-4 or abs(e[2] - 7) > 1e-4]
    assert len(eyes) > 15 and not wrong, "%d of %d pictures" % (len(wrong), len(eyes))


def test_a_review_shows_the_take_frame_by_frame(b, phone, pictures):
    """The hub is often a moment ahead of Blender. Each picture has to show the camera, its lens and the rest of the scene in the same frame."""
    cam = sid(b)
    b.run("prop('Sledge', 3)")
    phone.request("rig.grab", {"subject": cam})
    phone.request("timeline.seek", {"frame": 5})
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    phone.request("take.record")
    t0 = time.monotonic()

    def walk():
        t = time.monotonic() - t0
        phone.pose((math.sin(3 * t), 1.5, t))
        phone.call("channel.set", {"subject": cam, "channel": "focal", "value": 50 + 20 * t})
        time.sleep(1 / 60)

    b.wait(lambda: time.monotonic() - t0 > 2, every=walk)
    take = phone.request("take.cut")["id"]
    phone.request("rig.release")
    data = phone.request("take.get", {"take": take})
    way, focal = data["subjects"][cam]["pose"], data["subjects"][cam]["channels"]["focal"]
    time.sleep(0.5)
    b.run("drawn.clear(); lenses.clear()")
    phone.request("take.play", {"take": take})
    time.sleep(1.5)
    phone.request("timeline.pause")
    time.sleep(0.2)
    seen, lenses = pictures(), b.run("result = lenses")
    phone.request("take.drop", {"take": take})
    b.run("bpy.data.objects.remove(bpy.data.objects['Sledge'])")
    i = [f - 5 for f, _ in seen]
    assert len(set(i)) > 20
    away = [f for f, at in seen if math.dist(at["Camera"], (way[f - 5][0], -way[f - 5][2], way[f - 5][1])) > 1e-3 or abs(at["Sledge"][0] - f / 10) > 1e-3]
    turned = [f for f, mm in lenses if abs(mm - focal[f - 5]) > 1e-3]
    assert (away, turned) == ([], []), "%d pictures" % len(seen)


def test_a_review_that_ends_puts_everything_back(b, phone, pictures):
    """The hub says that once. Blender hears it in the middle of a frame, before it knows that the review is over."""
    cam = sid(b)
    lens = lambda v: phone.request("channel.set", {"subject": cam, "channel": "focal", "value": v})
    phone.request("rig.grab", {"subject": cam})
    phone.request("timeline.seek", {"frame": 5})
    lens(35)
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    phone.request("take.record")
    t0 = time.monotonic()

    def walk():
        phone.pose((time.monotonic() - t0, 1.5, 0))
        time.sleep(1 / 60)

    b.wait(lambda: time.monotonic() - t0 > 0.8, every=walk)
    lens(85)
    b.wait(lambda: time.monotonic() - t0 > 1.6, every=walk)
    take = phone.request("take.cut")["id"]
    phone.request("rig.engage", {"on": False})
    zoom = 5 + next(i for i, v in enumerate(phone.request("take.get", {"take": take})["subjects"][cam]["channels"]["focal"]) if v > 80)
    time.sleep(0.3)
    now = "o = %s\nresult = [*o.location, o.data.lens]" % CAM
    before = b.run(now)
    b.run(SLOW % ("playing", 0.5))
    phone.request("take.play", {"take": take})
    b.wait(lambda: phone.stage["timeline"]["state"] == "playing" and phone.frame_now() > zoom + 2)
    phone.request("take.close")
    time.sleep(1.2)
    shown = b.run(FAST)
    assert 5 < max(shown) < zoom, "Blender was too quick to test anything"
    assert before[3] == 85 and b.run(now) == pytest.approx(before, abs=1e-4)
    phone.request("take.drop", {"take": take})


SLOW = """import builtins
builtins.shown = shown = []
def slow(scene, *_):
    if S.host.stage['timeline']['state'] == %r:
        shown.append(scene.frame_current)
        time.sleep(%r)
builtins.slow = slow
bpy.app.handlers.frame_change_pre.append(slow)"""
FAST = "bpy.app.handlers.frame_change_pre.remove(slow)\nresult = shown"
TRAM = """tram = prop('Tram', 1)
for f in range(1, 200):
    tram.location.x = 11 * f / 24
    tram.keyframe_insert('location', index=0, frame=f)
o = bpy.data.objects.new('Guest', bpy.data.cameras.new('Guest'))
bpy.context.scene.collection.objects.link(o)
o.parent, o.location = tram, (0, 1, 1)"""


def off_the_tram(take, guest):
    """How far the camera on it is from its seat in each frame of a take."""
    first = int(take["start"])
    return {first + i: math.dist(p[:3], (11 * (first + i) / 24, 1, -2)) for i, p in enumerate(take["subjects"][guest]["pose"])}


@pytest.mark.parametrize("seconds", [0, 0.07])
def test_a_camera_on_hold_in_a_moving_car_does_not_wobble(b, phone, pictures, seconds):
    """Blender shows a frame a while after the timeline got there, and skips some if it needs `seconds` for each."""
    b.run(TRAM)
    b.run(SLOW % ("recording", seconds))
    guest = b.wait(lambda: called(phone, "Guest"))
    phone.request("rig.grab", {"subject": guest})
    phone.request("timeline.seek", {"frame": 5})
    b.wait(lambda: b.run("result = bpy.context.scene.frame_current") == 5)
    phone.request("take.record")
    time.sleep(1.5)
    take = phone.request("take.cut")["id"]
    time.sleep(0.3)
    shown = b.run(FAST)
    off = off_the_tram(phone.request("take.get", {"take": take}), guest)
    seen = [off[f] for f in shown if f in off]
    print("%d of %d frames shown, off by %.3f mm there and %.0f mm in between" % (len(seen), len(off), 1000 * max(seen), 1000 * max(off.values())))
    assert len(seen) > 8 and max(seen) < 1e-3 and max(off.values()) < 0.25
    phone.request("take.drop", {"take": take})
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Tram', 'Guest')]")
    phone.request("rig.grab", {"subject": sid(b)})
    b.wait(lambda: not called(phone, "Guest"))


def test_a_take_starts_right_however_it_starts(b, phone, pictures):
    """While the timeline runs, or before Blender is done with the last take. And nobody notices that an old take comes back meanwhile."""
    b.run(TRAM + "\nbpy.context.scene.render.fps = 2")
    guest = b.wait(lambda: called(phone, "Guest"))
    b.wait(lambda: phone.stage["timeline"]["fps"] == 2)
    phone.request("rig.grab", {"subject": guest})
    phone.request("timeline.seek", {"frame": 100})
    b.wait(lambda: b.run("result = bpy.context.scene.frame_current") == 100)
    b.run(SLOW % ("playing", 0.7))
    phone.request("timeline.play")
    b.wait(lambda: phone.stage["timeline"]["state"] == "playing" and phone.frame_now() > 102.6)
    phone.request("take.record")  # when Blender hears of this, it is time for the second frame
    time.sleep(1.2)
    old = phone.request("take.cut")["id"]
    time.sleep(0.3)
    b.run(FAST)
    off = off_the_tram(phone.request("take.get", {"take": old}), guest)
    assert len(off) > 2 and max(off.values()) < 1e-3, off

    phone.request("take.drop", {"take": old})
    b.run("bpy.context.scene.render.fps = 24")
    b.wait(lambda: phone.stage["timeline"]["fps"] == 24)
    phone.request("timeline.seek", {"frame": 5})
    b.wait(lambda: b.run("result = bpy.context.scene.frame_current") == 5)
    b.run(SLOW % ("recording", 0.3))
    phone.request("take.record")
    time.sleep(0.8)
    takes = [phone.request("take.cut")["id"]]
    phone.request("timeline.seek", {"frame": 5})
    phone.request("take.record")
    time.sleep(1.0)
    phone.request("take.restore", {"take": old})
    time.sleep(0.6)
    takes.append(phone.request("take.cut")["id"])
    time.sleep(0.6)
    shown = b.run(FAST)
    assert max(shown) < 90, "it went to the end of the old take"
    off = off_the_tram(phone.request("take.get", {"take": takes[1]}), guest)
    seen = [off[f] for f in shown[shown.index(5):]]
    assert len(seen) > 3 and max(seen) < 1e-3, (shown, off)
    for take in (old, *takes):
        phone.request("take.drop", {"take": take})
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Tram', 'Guest')]")
    phone.request("rig.grab", {"subject": sid(b)})
    b.wait(lambda: not called(phone, "Guest"))


def test_a_camera_stays_in_a_car_that_another_device_moves(b, phone, pictures):
    """Also after that device was off, and its clock starts again."""
    b.run("""o = bpy.data.objects.new('Lodger', bpy.data.cameras.new('Lodger'))
bpy.context.scene.collection.objects.link(o)
o.parent, o.location = prop('Bus', 1, keys=False), (0, 1, 1)""")
    lodger, bus = b.wait(lambda: called(phone, "Lodger")), b.wait(lambda: called(phone, "Bus"))
    phone.request("view.open", {"subject": lodger, "height": 240, "fps": 30})
    phone.request("rig.grab", {"subject": lodger})
    url, token = b.run("result = S.host.request('hub.pairing')['url']"), None
    for clock in (0, time.perf_counter() - 1):
        driver = Device(url, "Driver", device_id="driver-0001", token=token)
        b.links.append(driver)
        token = driver.token

        def drive():
            t = time.perf_counter()
            driver.pose((1.5 * math.sin(2 * t), 1.5, 0), t=int((t - clock) * 1e6))
            time.sleep(1 / 90)

        def run(seconds):
            t0 = time.monotonic()
            b.wait(lambda: time.monotonic() - t0 > seconds, every=drive)

        driver.request("rig.grab", {"subject": bus})
        driver.request("rig.config", {"steady": 0})
        drive()
        driver.request("rig.engage", {"on": True})
        run(0.5)
        pictures()
        phone.request("take.record")
        run(1.5)
        assert len(pictures()) > 15
        take = phone.request("take.cut")["id"]
        time.sleep(0.2)
        where = phone.request("take.get", {"take": take})["subjects"]
        seat = [[p - q for p, q in zip(x[:3], y)] for x, y in zip(where[lodger]["pose"], where[bus]["pose"])]
        off = [math.dist(at, seat[-1]) for at in seat]
        assert len(off) > 30 and max(off[1:]) < 0.05, off  # the hub had an old place for the first frame
        phone.request("take.drop", {"take": take})
        b.links.remove(driver)
        driver.close()
        time.sleep(1.1)
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Lodger', 'Bus')]")
    phone.request("rig.grab", {"subject": sid(b)})
    b.wait(lambda: not called(phone, "Lodger"))


def test_a_render_goes_on_and_no_take_is_lost(b, phone, pictures):
    """A new frame, a new object or new keys during a render end it or crash Blender. To look through a camera and to move it does no harm."""
    b.run(AUTO_KEY % True)
    b.run("""import builtins, tempfile
o = bpy.data.objects.new('Pilot', bpy.data.cameras.new('Pilot'))
bpy.context.scene.collection.objects.link(o)
o.parent = prop('Plane', 1)
s, r = bpy.context.scene, bpy.context.scene.render
builtins.settings = [(s, "frame_end", s.frame_end), (bpy.context.preferences.view, "render_display_type", "WINDOW")]
builtins.settings += [(r, k, getattr(r, k)) for k in ("engine", "filepath", "resolution_percentage")]
bpy.context.preferences.view.render_display_type = "NONE"
s.frame_end, r.engine, r.filepath, r.resolution_percentage = 200, "BLENDER_WORKBENCH", tempfile.mkdtemp() + "/", 25""")
    pilot = b.wait(lambda: called(phone, "Pilot"))
    phone.request("timeline.seek", {"frame": 5})
    phone.request("view.close", {"subject": sid(b)})
    phone.request("view.open", {"subject": pilot, "height": 240, "fps": 30})
    phone.request("rig.grab", {"subject": pilot})
    t0 = time.monotonic()

    def walk():
        phone.pose((math.sin(time.monotonic() - t0), 1.5, 0))
        time.sleep(1 / 90)

    walk()
    phone.request("rig.engage", {"on": True})
    phone.request("take.record")
    b.wait(lambda: time.monotonic() - t0 > 0.5, every=walk)
    b.run("with bpy.context.temp_override(window=bpy.context.window_manager.windows[0]):\n    bpy.ops.render.render('INVOKE_DEFAULT', animation=True)")
    b.wait(lambda: phone.stage["host"].get("busy") and phone.stage["timeline"]["state"] == "stopped", every=walk)
    take = max(phone.stage["takes"], key=lambda t: phone.stage["takes"][t]["number"])
    assert phone.stage["takes"][take]["frames"] > 8 and not phone.stage["takes"][take]["sent"]
    for call, p in (("take.record", {}), ("take.play", {"take": take}), ("timeline.play", {}), ("timeline.seek", {"frame": 9}), ("host.bake", {"take": take}), ("host.camera", {})):
        with pytest.raises(CallFailed, match="Blender is rendering. Try again") as e:
            phone.request(call, p)
        assert e.value.code == "busy"
    pictures()
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.6, every=walk)
    seen = [at["Pilot"][0] for _, at in pictures()]
    assert b.run("result = bpy.app.is_job_running('RENDER')"), "it was too quick to test anything"
    assert len(seen) > 8 and len({round(x, 3) for x in seen}) > 8, "the picture stands still"

    b.wait(lambda: phone.stage["takes"][take]["sent"], 30, every=walk)  # the keys have waited for the end
    assert "busy" not in phone.stage["host"]
    assert b.run("import os\nresult = len(os.listdir(bpy.context.scene.render.filepath))") == 200
    assert b.run("result = bpy.data.objects['Pilot'].animation_data.action.name") == phone.stage["takes"][take]["name"] + " Pilot"
    phone.request("take.drop", {"take": take})

    # It starts in the moment in which somebody ends a take, and Blender is behind.
    b.run("import tempfile\nbpy.context.scene.frame_end, bpy.context.scene.render.filepath = 40, tempfile.mkdtemp() + '/'")
    phone.request("take.record")
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.5, every=walk)
    b.run("""def go():
    time.sleep(0.4)
    with bpy.context.temp_override(window=bpy.context.window_manager.windows[0]):
        bpy.ops.render.render('INVOKE_DEFAULT', animation=True)
bpy.app.timers.register(go)""")
    time.sleep(0.2)
    take = phone.request("take.cut")["id"]
    b.wait(lambda: phone.stage["takes"][take]["sent"], 30, every=walk)
    assert b.run("import os\nresult = len(os.listdir(bpy.context.scene.render.filepath))") == 40
    phone.request("take.drop", {"take": take})
    phone.request("rig.release")
    phone.request("view.close", {"subject": pilot})
    b.run("[setattr(*x) for x in settings]\n[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Plane', 'Pilot')]")
    phone.request("rig.grab", {"subject": sid(b)})


def test_keys_match_the_take_however_the_parent_moves(b, phone, pictures):
    ways = {
        "a constraint": "c.parent = new('Trailer')\nc.parent.constraints.new('CHILD_OF').target = car",
        "a driver": "c.parent = new('Crane')\ndrive(c.parent, 'sin(frame / 9) * 3')",
        "a driver that asks the scene": "c.parent = new('Crane')\ndrive(c.parent, 'x / 9', bpy.context.scene, 'frame_current')",
        "a scene with keys": """s['way'] = 0.0
s.keyframe_insert('["way"]', frame=1)
s['way'] = 9.0
s.keyframe_insert('["way"]', frame=60)
c.parent = new('Crane')
drive(c.parent, 'x', s, '["way"]')""",
        "an NLA strip": """a = car.animation_data
a.nla_tracks.new().strips.new('Drive', 4, a.action).scale = 1.5
a.action = None
c.parent = car""",
        "a bone": """arm = new('Boat', bpy.data.armatures.new('Boat'))
bpy.context.view_layer.objects.active = arm
bpy.ops.object.mode_set(mode='EDIT')
arm.data.edit_bones.new('Mast').tail = (0, 1, 2)
bpy.ops.object.mode_set(mode='OBJECT')
arm.pose.bones['Mast'].constraints.new('COPY_TRANSFORMS').target = car
c.parent, c.parent_type, c.parent_bone = arm, 'BONE', 'Mast'""",
        "a vertex": """sea = new('Sea', bpy.data.objects['Cube'].data.copy())
sea.modifiers.new('Waves', 'WAVE').height = 2
c.parent, c.parent_type, c.parent_vertices = sea, 'VERTEX_3', (0, 3, 5)""",
        "physics": """ball = new('Ball', bpy.data.objects['Cube'].data.copy())
with bpy.context.temp_override(window=bpy.context.window_manager.windows[0], object=ball, active_object=ball, selected_objects=[ball]):
    bpy.ops.rigidbody.world_add()
    bpy.ops.rigidbody.object_add()
c.parent = ball""",
        "a script": """def script(scene, *_):
    scene.objects['Crane'].location.x = scene.frame_current * scene['speed'] + bpy.context.scene.frame_current / 7
c.parent, s['speed'] = new('Crane'), 0.2
bpy.app.handlers.frame_change_pre.append(script)""",
        "a number of the active scene": """c.parent, s['height'] = new('Crane'), 3.0  # it never moves
drive(c.parent, 'x', 'ACTIVE_SCENE', '["height"]')""",
        "the camera of the active scene": """c.parent, s.camera = new('Crane'), new('Main', bpy.data.cameras.new('Main'))
for f in (1, 60):
    s.camera.location.x = f / 5
    s.camera.keyframe_insert('location', index=0, frame=f)
drive(c.parent, 'x', 'ACTIVE_SCENE', 'camera.location[0]')""",
        "the active clip": """c.parent, plate = new('Marker'), bpy.data.images.new('Plate', 64, 36)
plate.filepath_raw, plate.file_format = bpy.app.tempdir + 'plate.png', 'PNG'
plate.save()
s.active_clip = bpy.data.movieclips.load(plate.filepath_raw)
spot = s.active_clip.tracking.tracks.new(name='Spot', frame=1)
for f in range(1, 60):
    spot.markers.insert_frame(f, co=(0.3 + f / 150, 0.4))
tie = c.parent.constraints.new('FOLLOW_TRACK')
tie.track, tie.camera = 'Spot', s.camera""",
        "a wheel on the camera": """c.parent, c['crane'] = new('Crane'), 0.0
drive(c.parent, 'x', c, '["crane"]')
found[0][1]['channels']['prop:crane'] = [i / 9 for i in range(40)]""",
        "the same take": "c.parent = car\nfound.append((car, walk(2)))",
        "a constraint to something in the same take": """x, c.parent = new('Hook'), new('Trailer')
x.parent = car
c.parent.constraints.new('COPY_TRANSFORMS').target = x
found.append((x, walk(3)))""",
        "a scaled and mirrored parent": "car.scale, c.parent = (-3, 3, 3), car",
        "a camera with an offset": """c.parent, c.rotation_mode = car, 'QUATERNION'
c.delta_location, c.delta_rotation_quaternion = (1, 2, 3), Quaternion((0.8, 0.6, 0, 0))""",
        "keys with an axis and an angle": "c.parent, c.rotation_mode = car, 'AXIS_ANGLE'",
        "a stretched timeline": "s.render.frame_map_new, c.parent = 200, car",
        "nothing": "c.parent = new('House')\nc.parent.rotation_euler = (0.3, 0.2, 1)\nsc._follow = None  # a parent that stands still must not cost anything",
    }
    b.run("""from mathutils import Quaternion
import builtins, math
def new(name, data=None):
    o = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(o)
    return o
def drive(o, expression, whose=None, path=None):
    d = o.driver_add('location', 0).driver
    if path:
        v = d.variables.new()
        v.name = 'x'
        if whose == 'ACTIVE_SCENE':
            v.type, v.targets[0].context_property = 'CONTEXT_PROP', whose
        else:
            v.targets[0].id_type, v.targets[0].id = whose.id_type, whose
        v.targets[0].data_path = path
    d.expression = expression
def walk(seed):
    q = [Quaternion((0, 1, 0), i / 9 + seed) @ Quaternion((1, 0, 0), math.sin(i / 7)) for i in range(40)]
    return {'name': 'Way', 'kind': 'object', 'channels': {}, 'pose': [[math.sin(i / 8 + seed), 1.5, i / 20, *r[1:], r[0]] for i, r in enumerate(q)]}
builtins.new, builtins.drive, builtins.walk, builtins.follow = new, drive, walk, sc._follow""")
    off = {}
    for way, code in ways.items():
        got = b.run(WORST + """s, there = bpy.context.scene, set(bpy.data.objects)
main = s.camera
car, c = prop('Car', 1), new('Rider', bpy.data.cameras.new('Rider'))
for f in range(1, 200, 9):
    car.rotation_euler = (f / 200, 0, f / 50)
    car.keyframe_insert('rotation_euler', frame=f)
found = [(c, walk(1))]
def script(): pass
try:
    s.frame_set(20)
    c.matrix_parent_inverse = Matrix.Translation((1, 2, 3)) @ Matrix.Rotation(1, 4, 'Y')
    %s
    bpy.context.view_layer.update()
    s.frame_set(20)
    take = {'name': 'Way', 'start': 12.0, 'frames': 40, 'subjects': {}}
    sc.bake(s, take, found)
    a = c.animation_data
    turns = [k.co.y for curve in a.action.layers[0].strips[0].channelbag(a.action_slot).fcurves if curve.data_path.startswith('rotation') for k in curve.keyframe_points]
    spin = max(abs(p - q) for i, (p, q) in enumerate(zip(turns, turns[1:])) if (i + 1) %% 40)
    result = [s.frame_current, spin, *(n for o, track in found for n in worst(o, take, track))]
finally:
    sc._follow = follow
    if script in bpy.app.handlers.frame_change_pre:
        bpy.app.handlers.frame_change_pre.remove(script)
    if s.rigidbody_world:
        with bpy.context.temp_override(window=bpy.context.window_manager.windows[0]):
            bpy.ops.rigidbody.world_remove()
    s.animation_data_clear()
    s.render.frame_map_new, s.active_clip, s.camera = 100, None, main
    [s.pop(k, None) for k in ('way', 'speed', 'height')]
    for o in set(bpy.data.objects) - there:
        bpy.data.objects.remove(o)""" % code.replace("\n", "\n    "))
        frame, spin, *worst = got
        print("%-45s %s" % (way, "  ".join("%.4f" % n for n in worst)))
        # With a jump from one key to the next, motion blur shows a spin.
        if frame != 20 or spin > 1 or max(worst[0::2]) > 1 or max(worst[1::2]) > 0.01:
            off[way] = got
    assert not off


def test_exports_and_scripts_see_the_animation(b, phone, pictures):
    """They step through the frames without the timer. A device that has something in hand or a take open must not freeze it for them."""
    b.run("prop('Held', 0)\nprop('Taken', 2)")
    taken, held = b.wait(lambda: called(phone, "Taken") and called(phone, "Held") and (called(phone, "Taken"), called(phone, "Held")))
    phone.request("rig.grab", {"subject": taken})
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    phone.request("take.record")
    time.sleep(0.6)
    take = phone.request("take.cut")["id"]
    phone.request("rig.grab", {"subject": held})
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    steps = """s, seen = bpy.context.scene, []
for f in range(1, 40):
    s.frame_set(f)
    now = bpy.context.evaluated_depsgraph_get()
    seen.append([f / 10] + [bpy.data.objects[n].evaluated_get(now).matrix_world.translation.x for n in ('Held', 'Taken')])
s.frame_set(%d)
result = seen"""
    where = "result = bpy.data.objects['Held'].matrix_world.translation.x"
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.5, every=lambda: (phone.pose((0, 1.5, 0)), time.sleep(1 / 60)))
    at = b.run(where)
    assert all(x == pytest.approx(want, abs=1e-3) for want, *there in b.run(steps % 30) for x in there), "while a device holds it"
    b.wait(lambda: b.run(where) == pytest.approx(at, abs=1e-3))  # and then it is back in the hand
    phone.request("take.play", {"take": take})
    time.sleep(0.3)
    phone.request("timeline.pause")
    b.wait(lambda: b.run("result = S.host.stage['timeline']['take'] and S.host.stage['timeline']['state']") == "stopped")
    assert all(x == pytest.approx(want, abs=1e-3) for want, *there in b.run(steps % 5) for x in there), "while a take is open"
    phone.request("take.close")
    phone.request("take.drop", {"take": take})
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Held', 'Taken')]")
    phone.request("rig.grab", {"subject": sid(b)})


def test_the_hub_page_opens_and_shows_what_blender_keyed(b, phone):
    b.run("""import webbrowser
webbrowser.open = lambda url: opened.append(url)
import builtins
builtins.opened = opened = []
bpy.ops.motionstage.page()""")
    page = b.run("result=opened[0]")
    assert page == b.run("result=S.hub.info['page']")
    d = Desk(page)
    b.links.append(d)
    d.poll()
    take = next(iter(d.stage["takes"]))
    assert d.stage["takes"][take]["sent"], "auto key counts too"
    assert "restart" in d.stage["host"]["can"]
    # The picture of every take was saved as a movie, watched or not.
    b.wait(lambda: d.stage["takes"][take]["films"])
    status, _, movie = d.get("/film/%s/0" % take, Range="bytes=0-63")
    assert status == 206 and movie[4:8] == b"ftyp"


def test_undo_and_files_keep_the_users_own_samples(b, phone):
    """Steps made while somebody watched must not bring the few samples of the live view along."""
    cam = sid(b)
    nudge = "bpy.context.view_layer.objects.active = bpy.data.objects['Cube']\nbpy.ops.transform.translate('EXEC_DEFAULT', True, value=(0.1, 0, 0))"

    def watch(on):
        for v in list(phone.stage["views"]):
            phone.request("view.close", {"subject": v})
        if on:
            phone.request("view.open", {"subject": cam, "height": 240, "fps": 10})

    def saved():
        f = str(b.box / "samples.blend")
        return b.run("""bpy.ops.wm.save_as_mainfile(filepath=%r, copy=True)
with bpy.data.libraries.load(%r, link=True) as (there, here):
    here.scenes = there.scenes[:1]
result = here.scenes[0].eevee.taa_samples
bpy.data.libraries.remove(here.scenes[0].library)""" % (f, f))

    watch(False)
    b.run("bpy.context.scene.eevee.taa_samples = 32; bpy.ops.ed.undo_push(message='Samples')")
    b.wait(lambda: b.run(DRAWN) == 32)
    watch(True)
    b.wait(lambda: b.run(DRAWN) == 4)
    b.run(nudge)
    watch(False)
    b.wait(lambda: b.run(DRAWN) == 32)
    b.run(nudge)
    for way in ("undo", "undo", "redo", "redo", "undo"):
        step(b, way)
        assert b.run(SAMPLES) == 32, "after " + way
        time.sleep(0.1)
        assert b.run(DRAWN) == 32, "after " + way
    assert saved() == 32
    # The same while somebody is still watching, and the live view stays quick.
    watch(True)
    b.wait(lambda: b.run(DRAWN) == 4)
    for way in ("undo", "redo"):
        step(b, way)
        b.wait(lambda: b.run(DRAWN) == 4)
        assert b.run(SAMPLES) == 32, "after " + way
    assert saved() == 32
    # Any number is the user's to pick, before or during, even the one we use.
    for n in (20, 4, 16):
        b.run("bpy.context.scene.eevee.taa_samples = %d" % n)
        b.wait(lambda: b.run(DRAWN) == 4)
        watch(False)
        b.wait(lambda: b.run(DRAWN) == n)
        assert b.run(SAMPLES) == n
        watch(True)
    watch(False)


def test_saving_moves_takes_next_to_the_file_and_reload_keeps_working(b, phone):
    f = b.box / "shot" / "scene.blend"
    f.parent.mkdir(exist_ok=True)
    before, count = sid(b), len(phone.stage["takes"])
    wheels = lambda: sorted(c for s in phone.stage["subjects"].values() for c in s["channels"] if c.startswith("path:"))
    had = wheels()
    # Fewer samples while somebody watches, and the user's own number in the file.
    phone.request("view.open", {"subject": before, "height": 240, "fps": 10})
    b.wait(lambda: b.run(DRAWN) == 4)
    b.run("bpy.ops.wm.save_as_mainfile(filepath=%r)" % str(f))
    assert len(list((f.parent / "motionstage_takes").glob("*.mstake"))) == len(phone.stage["takes"])
    movies = sum(len(t["films"]) for t in phone.stage["takes"].values())
    assert movies and len(list((f.parent / "motionstage_takes").glob("*.mp4"))) == movies
    b.wait(lambda: phone.stage["name"] == "scene" and len(phone.stage["takes"]) == count)
    b.wait(lambda: b.run(DRAWN) == 4)
    for v in [k for k, s in phone.stage["subjects"].items() if s["kind"] == "camera"]:
        phone.request("view.close", {"subject": v})
    b.wait(lambda: b.run(DRAWN) == 16)
    b.run("bpy.ops.wm.open_mainfile(filepath=%r)" % str(f))
    assert b.run(SAMPLES) == 16
    b.wait(lambda: before in phone.stage["subjects"] and len(phone.stage["takes"]) == count and wheels() == had)
    assert sid(b) == before


def test_a_window_with_another_scene_does_not_crash_blender(b, phone):
    cam, seen = sid(b), []
    phone.on_video = seen.append
    b.run("""with bpy.context.temp_override(window=bpy.context.window_manager.windows[0]):
    bpy.ops.wm.window_new_main()
bpy.context.window_manager.windows[1].scene = bpy.data.scenes.new('Other')""")
    phone.request("view.open", {"subject": cam, "height": 240, "fps": 30})
    move = lambda: b.run("%s.location.x += 0.01; S.dirty()" % CAM)
    b.wait(lambda: seen, every=move)
    # The only 3D viewport left belongs to the other scene.
    b.run("""for a in bpy.context.window_manager.windows[0].screen.areas:
    if a.type == 'VIEW_3D':
        a.type = 'TEXT_EDITOR'""")
    time.sleep(0.3)
    phone.poll()
    seen.clear()
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 1.0, every=move)
    assert b.proc.poll() is None and not seen
    b.run("""ws = bpy.context.window_manager.windows
for a in ws[0].screen.areas:
    if a.type == 'TEXT_EDITOR':
        a.type = 'VIEW_3D'
with bpy.context.temp_override(window=ws[1]):
    bpy.ops.wm.window_close()
bpy.data.scenes.remove(bpy.data.scenes['Other'])""")
    b.wait(lambda: seen, every=move)
    phone.request("view.close", {"subject": cam})


SECOND_WINDOW = "with bpy.context.temp_override(window=bpy.context.window_manager.windows[0]):\n    bpy.ops.wm.window_new_main()"
CLOSE_IT = "with bpy.context.temp_override(window=bpy.context.window_manager.windows[1]):\n    bpy.ops.wm.window_close()"


def test_closing_a_window_does_not_crash_blender(b, phone):
    """No window is active then until Blender draws again, and the timer runs before that. With a picture due it has to wait."""
    cam, seen = sid(b), []
    phone.on_video = seen.append
    move = lambda: b.run("%s.location.x += 0.01; S.dirty()" % CAM)
    b.run(SECOND_WINDOW)
    phone.request("view.open", {"subject": cam, "height": 240, "fps": 30})
    b.wait(lambda: seen, every=move)
    b.run("while not S.host.can_send_pixels:\n    time.sleep(0.001)\n" + CLOSE_IT + """
S.dirty()
for v in S.views.values():
    v.due = 0
S.tick()""")
    seen.clear()
    b.wait(lambda: seen, every=move)
    phone.request("view.close", {"subject": cam})


def test_pictures_are_whole_whichever_window_is_active(b, phone):
    """What was made while one window was active stays empty while another one is, or when the first is gone."""
    cam = sid(b)
    b.run(SECOND_WINDOW)
    b.run(VIEWS + """import builtins, gpu
builtins.drawn, builtins.old_render, builtins.painted = drawn, old, painted = [], V.render, [0]
active = []
def render(self, *a):
    got, window = old(self, *a), gpu.state.active_framebuffer_get()
    if window not in active:
        active.append(window)
    drawn.append([active.index(window), max(bytes(got[2])[::4])])  # nothing but 0 when it is empty
    return got
V.render = render
def paint():  # the window that Blender drew last is the active one
    if not painted:
        return None
    for a in bpy.context.window_manager.windows[painted[0]].screen.areas:
        a.tag_redraw()
    return 0.0
bpy.app.timers.register(paint)""")

    def pictures(window):
        b.run("painted[0] = %d; drawn.clear()" % window)
        b.wait(lambda: b.run("result = len(drawn) > 10"), every=lambda: b.run("S.dirty()"))
        got = b.run("result = list(drawn)")
        assert all(light for _, light in got), got
        return {active for active, _ in got}

    phone.request("view.open", {"subject": cam, "height": 240, "fps": 30})
    assert len(pictures(1) | pictures(0) | pictures(1)) == 2
    b.run("painted[0] = 0\n" + CLOSE_IT)
    assert len(pictures(0)) == 1
    assert b.run("result = [len(v.offscreens) for v in S.views.values()]") == [1], "what was made for the other window is freed"
    phone.request("view.close", {"subject": cam})
    b.run(VIEWS + "V.render = old_render\npainted.clear()")


def test_the_hub_page_can_restart_the_hub(b, phone):
    old = b.run("result=S.hub.process.pid")
    page, takes = b.run("result=S.hub.info['page']"), set(phone.stage["takes"])
    b.links[-1].request("hub.restart")
    b.wait(lambda: b.links[-1].closed)
    assert b.links[-1].bye == {"t": "bye", "again": True}
    b.links.clear()
    b.wait(lambda: b.run("result=S.on and S.hub.process.pid") not in (False, old), 10)
    assert b.run("result=[S.hub.info['page'], S.error]") == [page, ""], "an open page finds the new hub"
    d = Desk(page)
    b.links.append(d)
    assert set(d.stage["takes"]) == takes


def test_the_checker_has_nothing_to_fix(b, phone):
    """The same check we give to people who write their own integration."""
    b.links.clear()
    # Blender's own camera, which looks down at the cube.
    b.run("[bpy.data.objects.remove(o) for o in list(bpy.data.objects) if o.type == 'CAMERA' and o != %s]" % CAM)
    b.run("%s.matrix_world = __import__('mathutils').Matrix.LocRotScale((7.36, -6.93, 4.96), __import__('mathutils').Euler((1.109, 0, 0.815)), None)" % CAM)
    b.run("%s.animation_data_clear()" % CAM)
    b.wait(lambda: b.run("result = [s['kind'] for s in S.host.stage['subjects'].values()].count('camera')") == 1)
    keys = "result = len(bpy.data.actions)"
    had = b.run(keys)
    found = check(b.run("result = S.host.request('hub.pairing')['url']"))
    print(*("%-5s %-12s %s" % f for f in found), sep="\n")
    assert len(found) > 10 and not [f for f in found if f.level == FIX]
    assert b.run(keys) > had


def test_the_link_can_be_copied(b, phone):
    """A Raspberry Pi has no camera to scan the code with."""
    got = b.run("""import sys, types
ui = next(m for n, m in sys.modules.items() if n.endswith('.motionstage.ui'))
c = types.SimpleNamespace(window_manager=types.SimpleNamespace(clipboard=''))  # not the real one, that is yours
ui.MOTIONSTAGE_OT_copy_link.go(None, c)
result = c.window_manager.clipboard""")
    assert got.startswith("motionstage://") and "fp=" in got and "code=" in got


def test_no_errors_were_logged(b, phone):
    b.run("S.stop()")
    log = (b.box / "blender.log").read_text()
    assert "Traceback" not in log, log[-3000:]
