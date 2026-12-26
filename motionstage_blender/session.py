# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""The running stage: owns the hub process and moves data on Blender's main thread.

Everything happens in `tick`, a timer. Network threads never touch bpy.
"""
import datetime
import math
import os
import pathlib
import shutil
import stat
import sys
import time
import traceback
import webbrowser

import bpy
from bpy.app.handlers import persistent

from . import scene as sc
from .motionstage import CallFailed, Host, HubProcess, LinkClosed
from .views import Samples, View

HERE = pathlib.Path(__file__).parent
CAN = ["pick", "track", "bake", "camera", "focus", "restart"]
PULL = 6.0  # how briskly auto focus moves, per second


def prefs():
    a = bpy.context.preferences.addons.get(__package__)
    return a.preferences if a else None


def user_dir():
    """Pairings, logs and takes of files that were never saved. Survives updates."""
    override = os.environ.get("MOTIONSTAGE_DATA")
    return pathlib.Path(override or bpy.utils.user_resource("DATAFILES", path="motionstage", create=True))


class Session:
    def __init__(self):
        self.hub = None
        self.host = None
        self.port = None  # the same one every time, so an open hub page and scanned codes find the next hub
        self.error = ""
        self.pairing = None
        self.notice = ""
        self.samples = Samples()
        self._reset()

    def _reset(self):
        self.objects = sc.Directory()
        self.known = {}
        self.poses = {}
        self.stamp = {}
        self.views = {}
        self.follow = {}  # camera -> (object name, point on it) while somebody tracks a spot
        self.chosen = {}  # camera -> object that auto focus is on
        self.restate = set()  # cameras whose distance the hub must hear again, changed or not
        self.told = {}  # camera -> focus mode we asked for because of the checkbox
        self.seen = {}  # camera -> where we last said the target is
        self.touched = set()  # subjects whose values were changed during this recording
        self.next_look = self.last_focus = 0.0
        self.frame = None
        self.clock = None
        self.recording = False
        self.next_scan = self.next_pose = self.next_seek = self.next_pairing = 0.0
        self.unsaved = None
        self.takes_dir = None
        self.seq = 0
        self.no_viewport = False
        self.applying = False
        self.again = False  # the hub page asked for a fresh hub

    @property
    def on(self):
        return self.host is not None

    # -- lifecycle -----------------------------------------------------------

    def start(self):
        if self.on:
            return
        self._reset()
        self.error = self.notice = ""
        binary = HERE / "bin" / ("motionstage.exe" if sys.platform == "win32" else "motionstage")
        binary = pathlib.Path(os.environ.get("MOTIONSTAGE_HUB", binary))
        try:
            if not binary.exists():
                raise RuntimeError("This build of the add-on has no hub for your system")
            if sys.platform != "win32" and not os.access(binary, os.X_OK):
                binary.chmod(binary.stat().st_mode | stat.S_IXUSR)  # zip files lose the flag
            home = user_dir()
            home.mkdir(parents=True, exist_ok=True)
            self.hub = HubProcess(binary, name=self.stage_name(), data_dir=home, port=self.port, log=home / "hub.log")
            self.port = self.hub.info["port"]
            self.host = Host("Blender " + bpy.app.version_string.split()[0], self.hub.info)
            self.host.on_call = self.on_call
            self.host.on_patch = self.on_patch
            self.publish()
            self.pairing = self.host.request("hub.pairing")
        except (OSError, RuntimeError, TimeoutError, LinkClosed) as e:
            self.stop()
            self.error = str(e)
            raise RuntimeError(self.error) from e
        if not bpy.app.timers.is_registered(tick):
            bpy.app.timers.register(tick, persistent=True)

    def stop(self):
        self.samples.restore()
        for v in self.views.values():
            v.free()
        if self.host:
            self.host.close()
        if self.hub:
            self.hub.stop()
        self.host = self.hub = self.pairing = None
        self._reset()
        redraw()

    def restart(self):
        """A new hub with the same takes, pairings and page address. The old one saves a running take first."""
        self.stop()
        self.start()

    def open_page(self):
        """The hub page: a monitor, all takes, and the settings of the hub. Only this computer can open it."""
        webbrowser.open(self.hub.info["page"])

    # -- publishing ----------------------------------------------------------

    def stage_name(self):
        return pathlib.Path(bpy.data.filepath).stem or "Untitled"

    def folder(self):
        """Takes live next to the .blend. Until it is saved they wait somewhere durable."""
        if bpy.data.filepath:
            return pathlib.Path(bpy.path.abspath("//motionstage_takes"))
        if self.unsaved is None:
            self.unsaved = user_dir() / "unsaved_takes" / datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        return self.unsaved

    def clock_of(self, scene):
        return {"fps": sc.frame_rate(scene), "start": scene.frame_start, "end": scene.frame_end}

    def publish(self):
        scene = bpy.context.scene
        self.known = {k: sc.describe(o, scene) for k, o in self.objects.scan(scene).items()}
        self.clock = self.clock_of(scene)
        self.takes_dir = self.folder()
        self.host.publish(self.stage_name(), self.known, self.clock, str(self.takes_dir), CAN)
        self.poses.clear()
        self.send_poses(scene)
        self.frame = scene.frame_current
        self.host.notify("timeline.seek", {"frame": self.frame})

    def scan(self, scene):
        found = self.objects.scan(scene)
        for sid, o in found.items():
            d = sc.describe(o, scene)
            if d != self.known.get(sid):
                self.known[sid] = d
                self.host.put(sid, d)
                self.dirty()
        for sid in [k for k in self.known if k not in found]:
            del self.known[sid]
            self.poses.pop(sid, None)
            self.host.drop(sid)
        for sid, o in found.items():
            # The checkbox in Blender and the focus mode on the devices are one thing.
            mode = self.focus_mode(sid)
            if o.type == "CAMERA" and mode and o.data.dof.use_dof != (mode != "off"):
                self.told[sid] = "manual" if o.data.dof.use_dof else "off"
                self.host.notify("focus.set", {"subject": sid, "mode": self.told[sid]})
        clock = self.clock_of(scene)
        if clock != self.clock:
            self.clock = clock
            self.host.notify("timeline.set", clock)

    def send_poses(self, scene, only=None):
        """Tell the hub about objects that Blender moved, so grabbing one starts in the right place."""
        for sid in self.known if only is None else only:
            o = self.objects.get(sid)
            handle = self.host.handles.get(sid)
            if o is None or handle is None or self.engaged(sid):
                continue
            p, q = sc.get_pose(o, scene)
            now, was = (*p, *q), self.poses.get(sid)
            if was is None or max(abs(a - b) for a, b in zip(now, was)) > 1e-5:
                self.poses[sid] = now
                self.seq += 1
                self.host.send_pose(handle, self.seq, 0, p, q)

    # -- reading the stage ---------------------------------------------------

    def rig(self, sid):
        return self.host.stage["rigs"].get(sid) or {}

    def focus_mode(self, sid):
        s = self.host.stage["subjects"].get(sid)
        return s and s["focus"]["mode"]

    def engaged(self, sid):
        return bool(self.rig(sid).get("engaged"))

    def on_patch(self, ops):
        scene = bpy.context.scene
        for op in ops:
            path = op[0]
            if path[0] == "subjects" and len(path) == 5 and path[2] == "channels" and path[4] == "value":
                self.apply_channel(scene, path[1], path[3], op[1])
            elif path[0] == "subjects" and len(path) == 4 and path[2:] == ["focus", "mode"]:
                o = self.objects.get(path[1])
                if op[1] != "track":
                    self.follow.pop(path[1], None)
                self.chosen.pop(path[1], None)
                # A distance that came in the same patch as this was not applied, so say where we really are.
                self.restate.add(path[1])
                self.seen.pop(path[1], None)
                # The echo of our own checkbox is old news. Somebody may have clicked it again since.
                echo = self.told.pop(path[1], None) == op[1]
                if o is not None and not echo and o.data.dof.use_dof != (op[1] != "off"):
                    o.data.dof.use_dof = op[1] != "off"
                    self.dirty(path[1])
            elif path == ["timeline", "fps"] and abs(sc.frame_rate(scene) - op[1]) > 1e-3:
                sc.set_frame_rate(scene, op[1])
                self.clock = self.clock_of(scene)
            elif path[0] == "takes" and len(path) == 2 and len(op) == 2 and self.recording:
                self.cut(path[1], op[1])
        if any(op[0][0] != "timeline" for op in ops):
            redraw()

    def apply_channel(self, scene, sid, name, value):
        o = self.objects.get(sid)
        known = self.known.get(sid, {}).get("channels", {}).get(name)
        if o is None or known is None or known["value"] == sc.tidy(value):
            return
        if name == "focus" and self.focus_mode(sid) in ("auto", "track") and not self.host.stage["timeline"]["take"]:
            return  # our own value coming back
        if self.host.stage["timeline"]["state"] == "recording":
            self.touched.add(sid)
        sc.set_channel(o, scene, name, value)
        known["value"] = sc.describe(o, scene)["channels"][name]["value"]
        self.dirty(sid)

    def cut(self, take_id, take):
        p = prefs()
        self.notice = "%s: %d frames" % (take["name"], take["frames"])
        if p is None or p.auto_key:
            try:
                self.bake(take_id)
            except CallFailed as e:
                self.notice = str(e)

    # -- calls from devices --------------------------------------------------

    def on_call(self, method, p, client):
        scene = bpy.context.scene
        if method == "host.restart":
            self.again = True  # not from in here, this link is still in use
            return {}
        if method == "host.bake":
            return {"objects": self.bake(p.get("take"))}
        if method == "host.camera":
            o = sc.add_camera(scene, self.objects.get(p.get("from")))
            bpy.context.view_layer.update()
            self.scan(scene)
            self.send_poses(scene)
            undo("Add camera")
            return {"subject": self.objects.by_uid[o.session_uid]}
        if method in ("host.pick", "host.track"):
            o = self.objects.get(p.get("subject"))
            if o is None or o.type != "CAMERA":
                raise CallFailed("not_found", "That camera is gone")
            found = sc.pick(o, scene, bpy.context.evaluated_depsgraph_get(), float(p["u"]), float(p["v"]))
            if found is None:
                return {"hit": False}
            target, depth, point = found
            if method == "host.track":
                self.follow[p["subject"]] = (target.name, point)
                self.seen.pop(p["subject"], None)
            return {"hit": True, "depth": depth, "name": target.name}
        raise CallFailed("unknown", "Blender does not support %s" % method)

    def bake(self, take_id):
        """Turn a take into actions. Returns the names of the keyed objects."""
        scene = bpy.context.scene
        take = self.host.request("take.get", {"take": take_id})
        done = []
        for sid, track in take["subjects"].items():
            o = self.objects.get(sid) or bpy.data.objects.get(track["name"])
            if o is None:
                continue
            if sc.bake(o, scene, take, track):
                done.append(o.name)
        if not done:
            raise CallFailed("not_found", "Nothing in this scene matches %s" % take["name"])
        end = int(take["start"] + take["frames"] - 1)
        if end > scene.frame_end:
            scene.frame_end = end
        undo("Key " + take["name"])
        self.host.notify("take.edit", {"take": take_id, "sent": True})
        self.notice = "%s is on the timeline of %s" % (take["name"], ", ".join(done))
        self.dirty()
        return done

    # -- the loop ------------------------------------------------------------

    def dirty(self, sid=None):
        for k, v in self.views.items():
            if sid is None or k == sid:
                v.dirty = True

    def tick(self):
        host = self.host
        if host.closed:
            why = "The hub stopped (%s). Start the stage again." % host.closed
            self.stop()
            self.error = why
            return None
        now = time.perf_counter()  # monotonic only moves every 16 ms on Windows
        scene = bpy.context.scene
        host.poll()
        if self.again:
            self.restart()
            return 0.05
        self.run_timeline(scene, now)
        self.apply_poses(scene)
        self.follow_focus(scene, now)
        if now >= self.next_scan:
            self.next_scan = now + 0.35
            self.scan(scene)
        if now >= self.next_pose:
            self.next_pose = now + 0.1
            self.send_poses(scene)
        followed = host.stage.get("motion")  # a motion base or a camera head wants every movement
        if followed:
            self.send_poses(scene, followed)
        if now >= self.next_pairing:
            self.next_pairing = now + 2.0
            host.call("hub.pairing", {}, self.got_pairing)
        self.render_views(scene, now)
        self.recording = host.stage["timeline"]["state"] == "recording"
        if not self.recording:
            self.touched.clear()
        busy = host.stage["views"] or followed or self.recording or any(self.focus_mode(k) in ("auto", "track") for k in self.known) or any(r["engaged"] for r in host.stage["rigs"].values())
        return 0.003 if busy else 0.05

    def got_pairing(self, result, _error):
        if result and result != self.pairing:
            self.pairing = result
            redraw()

    def apply_poses(self, scene):
        moved = self.host.take_poses()
        if not moved:
            return
        by_handle = {h: k for k, h in self.host.handles.items()}
        for p in moved:
            sid = by_handle.get(p.handle)
            o = self.objects.get(sid) if sid else None
            if o is None:
                continue
            sc.set_pose(o, scene, p.position, p.rotation)
            self.poses[sid] = (*p.position, *p.rotation)
            if p.t:
                self.stamp[sid] = p.t
            self.dirty()  # a moving object shows up in every view

    def follow_focus(self, scene, now):
        """Tracking keeps the exact spot that was touched. Auto finds the person nearest the middle and eases over."""
        if now - self.last_focus < 0.012:
            return
        dt, self.last_focus = min(now - self.last_focus, 0.1), now
        look = now >= self.next_look
        if look:
            self.next_look = now + 0.12
        if self.host.stage["timeline"]["take"]:
            return  # a take is playing with its own focus
        for sid in list(self.known):
            mode = self.focus_mode(sid)
            o = self.objects.get(sid)
            known = self.known[sid]["channels"].get("focus")
            if mode not in ("auto", "track") or o is None or known is None:
                continue
            point = name = None
            if mode == "track":
                name, local = self.follow.get(sid, (None, None))
                target = bpy.data.objects.get(name) if name else None
                if target is None:
                    self.host.notify("focus.set", {"subject": sid, "mode": "manual"})  # it is gone, stay where we are
                    self.follow.pop(sid, None)
                    continue
                point = target.matrix_world @ local
                want = sc.depth_of(o, scene, point)
            else:
                if look:
                    name = sc.subject_in_frame(o, scene, bpy.context.evaluated_depsgraph_get(), self.chosen.get(sid, (None,))[0])
                    depth = None
                    if name is None:  # nobody in the picture: whatever is in the middle
                        hit = sc.pick(o, scene, bpy.context.evaluated_depsgraph_get(), 0.5, 0.5)
                        depth = hit[1] if hit else known["value"]
                    self.chosen[sid] = (name, depth)
                name, want = self.chosen.get(sid, (None, known["value"]))
                target = bpy.data.objects.get(name) if name else None
                if target is not None:
                    point = sc.face(target)
                    want = sc.depth_of(o, scene, point)
                want = known["value"] if want is None else max(want, 0.01)
                near = abs(want - known["value"]) < 0.002 * want  # there, so stop
                k = 0.0 if near else 1.0 - math.exp(-dt * PULL)
                want = math.exp(math.log(max(known["value"], 0.01)) * (1 - k) + math.log(want) * k)
            say = {}
            d = sc.tidy(min(max(want, known["min"]), known["max"]))
            if abs(d - known["value"]) > 0.0001 * d:
                sc.set_channel(o, scene, "focus", d)
                known["value"] = sc.tidy(d)
                say["depth"] = d
                self.dirty(sid)
            if sid in self.restate:
                self.restate.discard(sid)
                say["depth"] = known["value"]
            self.report(sid, o, scene, name or "", point, say, now)

    def report(self, sid, o, scene, name, point, say, now):
        """Tell the devices what focus is on and where that is in the picture."""
        was, at_time = self.seen.get(sid, ((None, None), 0.0))
        at = None
        if point is not None:
            u, v, d = sc.where(o, scene, point)
            if d > 0 and 0 <= u <= 1 and 0 <= v <= 1:
                at = (round(u, 4), round(v, 4))
        moved = (at is None) != (was[1] is None) or (at and max(abs(at[0] - was[1][0]), abs(at[1] - was[1][1])) > 0.002)
        if name != was[0] or (moved and now - at_time > 0.03):
            self.seen[sid] = ((name, at), now)
            say.update(target=name, at=at)
        if say:
            self.host.notify("focus.set", dict(say, subject=sid))

    def run_timeline(self, scene, now):
        t = self.host.stage["timeline"]
        want = int(self.host.frame_now())
        have = scene.frame_current
        if t["state"] == "stopped" and have != self.frame:
            # Someone scrubbed in Blender. Follow them, at a rate a phone can use.
            if now >= self.next_seek:
                self.next_seek = now + 0.05
                self.frame = have
                t["frame"] = have
                self.host.notify("timeline.seek", {"frame": have})
            return
        if want == have:
            self.frame = have
            return
        self.applying = True
        try:
            scene.frame_set(want)
        finally:
            self.applying = False
        self.frame = scene.frame_current
        # Playback just put animated objects back on their curves. Operated ones stay in hand.
        for sid, pose in self.poses.items():
            if self.engaged(sid) or t["take"]:
                o = self.objects.get(sid)
                if o is not None and o.animation_data and o.animation_data.action:
                    sc.set_pose(o, scene, pose[:3], pose[3:])
        # The same goes for lenses and dials, or the last take would keep pulling focus during this one.
        for sid, s in self.known.items():
            if t["take"] or sid in self.touched or self.rig(sid).get("operator"):
                o = self.objects.get(sid)
                if o is not None and sc.animated(o):
                    for name, ch in s["channels"].items():
                        sc.set_channel(o, scene, name, ch["value"])
        self.dirty()

    def render_views(self, scene, now):
        wanted = self.host.stage["views"]
        for sid in [k for k in self.views if k not in wanted]:
            self.views.pop(sid).free()
        p = prefs()
        limit = int(p.max_height) if p else 1080
        for sid in wanted:
            self.views.setdefault(sid, View())
        if wanted:
            self.samples.lower(scene)
        elif self.samples.own:
            self.samples.restore()
        # The hub takes one picture at a time. Whoever has waited longest goes first, or a busy camera starves the rest.
        for sid, w in sorted(wanted.items(), key=lambda i: self.views[i[0]].due):
            v = self.views[sid]
            o = self.objects.get(sid)
            handle = self.host.handles.get(sid)
            if o is None or handle is None or o.type != "CAMERA" or now < v.due or not self.host.can_send_pixels:
                continue
            if not v.dirty and now - v.last < 1.0:
                continue
            v.dirty = False
            v.last = now
            # Count from the due time, not from now, or timer jitter eats frames.
            v.due = max(v.due + 1.0 / w["fps"], now)
            others = sum(x.cost * wanted[k]["fps"] for k, x in self.views.items() if k != sid)
            budget = max(0.4, 1.0 - others) / w["fps"]
            got = v.render(scene, o, min(w["height"], limit), budget, sc.aspect(scene), p is None or p.clean)
            self.no_viewport = got is None
            if got:
                stamp = self.stamp.get(sid, 0)
                fresh = stamp if stamp != v.sent_t else 0
                v.sent_t = stamp
                self.host.send_pixels(handle, got[0], got[1], got[2], t=fresh, bottom_up=True)


STAGE = Session()


def tick():
    if not STAGE.on:
        return None
    try:
        return STAGE.tick()
    except Exception:
        traceback.print_exc()
        return 0.5


def undo(label):
    try:
        bpy.ops.ed.undo_push(message=label)
    except RuntimeError:
        pass  # no window, as in background mode


def carry(old, new):
    """Bring the takes along when the file is saved for the first time."""
    new.mkdir(parents=True, exist_ok=True)
    for f in [*old.glob("*.mstake"), *old.glob("*.pic"), *old.glob("shots.json"), *old.glob("*.mp4")]:
        to = new / f.name
        if f.suffix == ".mp4" and not to.exists():
            try:
                os.link(f, to)  # movies are big and never change, so both folders can share one
                continue
            except OSError:
                pass  # another disk
        shutil.copy2(f, to)


def redraw():
    """Refresh the sidebar only. The 3D picture has not changed."""
    wm = getattr(bpy.context, "window_manager", None)
    for window in wm.windows if wm else ():
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                for r in area.regions:
                    if r.type == "UI":
                        r.tag_redraw()


@persistent
def _on_load(*_):
    STAGE.samples.own.clear()
    if STAGE.on:
        STAGE.objects = sc.Directory()
        STAGE.unsaved = None
        STAGE.publish()


@persistent
def _before_save(*_):
    # The file keeps the user's own setting. The next picture lowers it again.
    STAGE.samples.restore()


@persistent
def _on_save(*_):
    if not STAGE.on or STAGE.folder() == STAGE.takes_dir:
        return
    old, new = STAGE.takes_dir, STAGE.folder()
    if old and old == STAGE.unsaved and old.exists():
        carry(old, new)
    STAGE.publish()


@persistent
def _on_change(_scene, depsgraph):
    if STAGE.on and STAGE.views and not STAGE.applying and len(depsgraph.updates):
        STAGE.dirty()


def register():
    bpy.app.handlers.load_post.append(_on_load)
    bpy.app.handlers.save_pre.append(_before_save)
    bpy.app.handlers.save_post.append(_on_save)
    bpy.app.handlers.depsgraph_update_post.append(_on_change)


def unregister():
    STAGE.stop()
    for handlers, f in ((bpy.app.handlers.load_post, _on_load), (bpy.app.handlers.save_pre, _before_save),
                        (bpy.app.handlers.save_post, _on_save),
                        (bpy.app.handlers.depsgraph_update_post, _on_change)):
        if f in handlers:
            handlers.remove(f)
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
