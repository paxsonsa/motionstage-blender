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
from .views import View, active_window, restore_samples

HERE = pathlib.Path(__file__).parent
CAN = ["pick", "track", "bake", "camera", "focus", "restart"]
PULL = 6.0  # how briskly auto focus moves, per second
RENDERING = "Blender is rendering. Try again when it is done"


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
        self._reset()

    def _reset(self):
        self.objects = sc.Directory()
        self.known = {}
        self.poses = {}
        self.framed = {}  # subject -> the frame we last sent its place in
        self.stamp = {}
        self.held = {}  # subject -> hub time at which a device had it where it is
        self.clocks = {}  # device -> (how far the hub's clock is ahead of its own, when a pose last agreed with that)
        self.riders = {}  # subject on hold that hangs on something in hand -> hub time at which that was where it is
        self.views = {}
        self.follow = {}  # camera -> (object name, point on it) while somebody tracks a spot
        self.chosen = {}  # camera -> object that auto focus is on
        self.restate = set()  # cameras whose distance the hub must hear again, changed or not
        self.told = {}  # camera -> focus mode we asked for because of the checkbox
        self.seen = {}  # camera -> where we last said the target is
        self.touched = set()  # (subject, channel) that were changed during this recording
        self.moved = {}  # subject that a device moved during this recording -> its operator, None once that link is lost for good
        self.still = {}  # those of them on hold -> where they stay, under their parent
        self.played = {}  # subject -> its poses and values in the take that is open
        self.heard = {}  # subject of that take -> where the hub last had it, which we did not listen to
        self.began = 0  # frame that take starts at
        self.rolled = 0  # hub time at which the take started that we follow, or 0
        self.slipped = False  # Blender changed the frame or took a step back, and what devices hold is not where they have it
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
        self.busy = None  # why Blender cannot show another frame right now
        self.keying = False  # we may go through the frames of the scene ourselves
        self.to_key = []  # takes that get their keys by themselves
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
        if self.views:
            restore_samples()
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
        self.heard.clear()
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

    def send_poses(self, scene, only=None, t=None):
        """Tell the hub about objects that Blender moved, so grabbing one starts in the right place."""
        if self.busy and self.rolled:
            return  # nothing goes on in Blender, and the take is about to end
        frame = scene.frame_current
        t = self.host.time_of(frame) if t is None else t  # Blender shows a frame a while after the timeline got there
        for sid in self.known if only is None else only:
            o = self.objects.get(sid)
            handle = self.host.handles.get(sid)
            if o is None or handle is None or self.in_hand(sid):
                continue
            p, q = sc.get_pose(o, scene)
            now, was = (*p, *q), self.poses.get(sid)
            taped = self.rolled and sid in self.host.stage["rigs"] and self.framed.get(sid) != frame  # also where it stands still
            if was is None or taped or max(abs(a - b) for a, b in zip(now, was)) > 1e-5:
                self.poses[sid], self.framed[sid] = now, frame
                self.seq += 1
                self.host.send_pose(handle, self.seq, self.riders.get(sid, t), p, q)

    def find_riders(self):
        """What the take wants and what moves between two frames, because it hangs on something that a device has in hand."""
        rigs = self.host.stage["rigs"] if self.host.stage["timeline"]["state"] == "recording" else {}
        self.riders = {k: t for k in rigs if not self.engaged(k) and (t := self.carried(self.objects.get(k)))}
        if self.riders:
            bpy.context.view_layer.update()  # what a device has just moved takes them along only now

    def carried(self, o, seen=()):
        for x in (o.parent, *(getattr(c, "target", None) for c in o.constraints)) if o and o not in seen else ():
            sid = x and self.objects.by_uid.get(x.session_uid)
            t = self.held.get(sid) if self.engaged(sid) else self.carried(x, (*seen, o))
            if t:
                return t

    # -- reading the stage ---------------------------------------------------

    def rig(self, sid):
        return self.host.stage["rigs"].get(sid) or {}

    def focus_mode(self, sid):
        s = self.host.stage["subjects"].get(sid)
        return s and s["focus"]["mode"]

    def engaged(self, sid):
        return bool(self.rig(sid).get("engaged"))

    def in_hand(self, sid):
        """Whether a device or the open take says where a subject is."""
        return self.engaged(sid) or sid in self.played and bool(self.played[sid]["pose"])

    def reviewed(self, sid):
        """Whether the take that plays says where a subject is. The hub says it too, but often a frame ahead of Blender, so nobody listens."""
        return self.host.stage["timeline"]["state"] == "playing" and sid in self.played and not self.engaged(sid)

    def taping(self):
        """The hub time at which the running take started, or 0."""
        t = self.host.stage["timeline"]
        return t["at"] if t["state"] == "recording" else 0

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
            elif path == ["timeline", "take"]:
                self.look_up(op[1])
            elif path[0] == "takes" and len(path) == 2 and len(op) == 2 and self.rolled not in (0, self.taping()):
                self.cut(path[1], op[1])  # if ours still records, somebody only brought an old one back
        if self.taping() not in (0, self.rolled):  # a take begins, maybe while we were still busy with the last one
            self.rolled, self.recording, self.next_pose = self.taping(), False, 0.0
            self.framed.clear()
            self.touched.clear()
            self.moved.clear()
        if any(op[0][0] != "timeline" for op in ops):
            redraw()

    def look_up(self, take_id):
        """Find out what the take that plays now moves and turns."""
        over, self.played = self.played, {}
        try:
            take = take_id and self.host.request("take.get", {"take": take_id})
        except CallFailed:
            take = None  # somebody dropped it
        if take and self.host.stage["timeline"]["take"] == take_id:  # or another one began while we asked
            self.played, self.began = take["subjects"], int(take["start"])
            self.slipped = True  # Blender may show the first frame already
        for sid in over:  # the hub says a value once, and we did not listen to it while that take played
            for name, c in self.host.stage["subjects"].get(sid, {"channels": {}})["channels"].items():
                self.apply_channel(bpy.context.scene, sid, name, c["value"])

    def apply_channel(self, scene, sid, name, value):
        o = self.objects.get(sid)
        known = self.known.get(sid, {}).get("channels", {}).get(name)
        if o is None or known is None or known["value"] == sc.tidy(value) or self.reviewed(sid) and self.played[sid]["channels"].get(name):
            return
        if name == "focus" and self.focus_mode(sid) in ("auto", "track") and not self.host.stage["timeline"]["take"]:
            return  # our own value coming back
        if self.host.stage["timeline"]["state"] == "recording":
            self.touched.add((sid, name))
        sc.set_channel(o, scene, name, value)
        # Without its modifier, the number is gone.
        known["value"] = sc.describe(o, scene)["channels"].get(name, known)["value"]
        self.dirty(sid)

    def cut(self, take_id, take):
        p, scene, n = prefs(), bpy.context.scene, take["frames"] - 1
        if not self.busy and not self.taping() and scene.frame_current < take["start"] + n:  # it ended before we got to its last frame
            self.show(scene, int(take["start"]) + n)
            self.send_poses(scene, t=int(self.rolled + n / take["fps"] * 1e6))
        self.rolled = 0
        self.notice = "%s: %d frames" % (take["name"], take["frames"])
        if p is None or p.auto_key:
            self.to_key.append(take_id)
            self.key_new_takes()

    def key_new_takes(self):
        while self.to_key:
            take_id = self.to_key.pop(0)
            try:
                self.bake(take_id)
            except CallFailed as e:
                self.notice = str(e)
                if e.code == "busy":
                    self.to_key.insert(0, take_id)  # and later takes wait too, or this one would replace them on the timeline
                    self.notice = "The keys come when Blender is done rendering"
                    return

    # -- calls from devices --------------------------------------------------

    def on_call(self, method, p, client):
        scene = bpy.context.scene
        if method == "host.restart":
            self.again = True  # not from in here, this link is still in use
            return {}
        if method == "host.bake":
            return {"objects": self.bake(p.get("take"))}
        if method == "host.camera":
            if sc.rendering():
                raise CallFailed("busy", RENDERING)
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
        if sc.rendering():
            raise CallFailed("busy", RENDERING)  # new actions and objects can crash it
        scene = bpy.context.scene
        take = self.host.request("take.get", {"take": take_id})
        found = [(o, track) for sid, track in take["subjects"].items()
                 if (o := self.objects.get(sid) or bpy.data.objects.get(track["name"])) is not None]
        self.keying = True
        try:
            done = [o.name for o in sc.bake(scene, take, found)]
        finally:
            self.keying = False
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
        self.look_busy()  # first, because a take that has just ended wants its last frame
        host.poll()
        if self.again:
            self.restart()
            return 0.05
        self.keep_still()
        self.run_timeline(scene, now)
        if self.slipped:
            self.after_frame(scene)
            bpy.context.view_layer.update()  # the pictures below show what Blender evaluated last
        self.apply_poses(scene)
        self.follow_focus(scene, now)
        if now >= self.next_scan:
            self.next_scan = now + 0.35
            self.scan(scene)
        self.find_riders()
        if now >= self.next_pose:
            self.next_pose = now + 0.1
            self.send_poses(scene)
        followed = {*host.stage.get("motion", ()), *self.riders}  # a motion base or a camera head wants every movement
        if followed:
            self.send_poses(scene, followed)
        if now >= self.next_pairing:
            self.next_pairing = now + 2.0
            host.call("hub.pairing", {}, self.got_pairing)
        self.render_views(scene, now)
        self.recording = host.stage["timeline"]["state"] == "recording"
        if not self.recording:
            self.touched.clear()
            if self.to_key and not sc.rendering():
                self.key_new_takes()
        busy = host.stage["views"] or followed or self.recording or any(self.focus_mode(k) in ("auto", "track") for k in self.known) or any(r["engaged"] for r in host.stage["rigs"].values())
        return 0.003 if busy else 0.05

    def got_pairing(self, result, _error):
        if result and result != self.pairing:
            self.pairing = result
            redraw()

    def apply_poses(self, scene):
        moved = self.host.take_poses()
        if not moved and not self.heard:
            return
        by_handle = {h: k for k, h in self.host.handles.items()}
        moved = {sid: p for p in moved if (sid := by_handle.get(p.handle))}
        # The end of a review sends things back once, and that often gets here before we hear that it is over. So it waits.
        wait = {k for k in moved if self.reviewed(k) and self.played[k]["pose"]}
        self.heard.update(moved)
        moved = {k: self.heard.pop(k) for k in [*self.heard] if k not in self.played or k in moved and k not in wait}
        if not moved:
            return
        now = self.host.hub_now()
        for sid, p in moved.items():
            self.poses[sid] = (*p.position, *p.rotation)
            self.held[sid] = now
            if p.t:
                self.stamp[sid] = p.t
                # The pose that was quickest to get here says how far the clock of its device is off. It can drift,
                # and it stands still while the device sleeps. If nothing agrees for a second, start again.
                who, late = self.rig(sid).get("operator"), now - p.t
                ahead, at = self.clocks.get(who, (late, now))
                if late > ahead + 5e4 and now - at > 1e6:
                    ahead = late
                ahead = min(late, ahead + (now - at) / 5000)
                if late < ahead + 5e4:
                    self.clocks[who] = ahead, now
                self.held[sid] = max(0, p.t + ahead)
        self.place(scene, {*moved, *(k for k in self.poses if self.in_hand(k))})  # one of these may have another as its parent
        self.dirty()  # a moving object shows up in every view

    def keep_still(self):
        """What a device moved in this recording and then put on hold stays there, also when the last take left keys on it.

        It ends when somebody moves it again or lets it go, and with the recording. A device that lost its link for good
        did not let go, and it does not when it comes back.
        """
        stage = self.host.stage
        self.moved = {k: self.rig(k).get("operator") for k, who in self.moved.items()
                      if stage["timeline"]["state"] == "recording" and (self.rig(k).get("operator") or who not in stage["clients"])}
        held = {k: o for k in self.moved if not self.engaged(k) and (o := self.objects.get(k)) is not None}
        if self.slipped:  # Blender has just put them somewhere else
            self.still = {k: m for k, m in self.still.items() if k in held}
        else:
            self.still = {k: o.matrix_basis.copy() for k, o in held.items()}

    def place(self, scene, sids):
        """Put objects where the hub says. Parents first, because they take their children along."""
        if self.recording:  # not yet when it has just begun: the end of a review puts things back then
            self.moved.update((k, who) for k in sids if (who := self.rig(k).get("operator")))
        found = [(sc.depth(o), o, self.poses[k]) for k in sids if (o := self.objects.get(k)) is not None]
        placed, level = set(), 0
        for depth, o, pose in sorted(found, key=lambda f: f[0]):
            if placed and depth > level and (o.parent not in placed or sc.guided(o.parent)):
                bpy.context.view_layer.update()  # its parent may hang on one of those, and has to move along first
                level = depth
            sc.set_pose(o, scene, pose[:3], pose[3:])
            placed.add(o)
        if level or any(sc.guided(o) for o in placed):
            bpy.context.view_layer.update()  # or the next picture shows it halfway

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

    def look_busy(self):
        """A new frame during a render ends the render or crashes Blender, whose own play button does not work then either.

        Pictures for a device go on, and so does moving things by hand, which is as safe as moving them in Blender itself.
        """
        busy = RENDERING if sc.rendering() else None
        if busy != self.busy:
            self.busy = busy
            self.host.notify("stage.busy", {"why": busy})  # this ends a running take, and it is kept

    def run_timeline(self, scene, now):
        if self.busy:
            return  # the frame of the scene is the one that renders
        t = self.host.stage["timeline"]
        want = int(self.host.frame_now())
        have = scene.frame_current
        if t["state"] == "recording" and not self.recording:
            want = int(t["frame"])  # the take needs its first frame, also when we are late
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
        self.show(scene, want)

    def show(self, scene, frame):
        self.applying = True
        try:
            scene.frame_set(frame)
        finally:
            self.applying = False
        self.frame = scene.frame_current

    def after_frame(self, scene):
        """The new frame put everything on its curves. What a device has in hand goes back, and what the open take moves goes where it is in this frame.

        What a device moved in this recording and then put on hold stays there. Everything else follows its own animation, also while a take plays.
        The same goes after a step back in Blender while a take records.
        """
        slipped, self.slipped = self.slipped, False
        if self.still:
            bpy.context.view_layer.update()  # dragging the playhead leaves work behind that would undo the next lines
            for k, m in self.still.items():
                o = self.objects.get(k)
                if o is not None and o.matrix_basis != m:
                    o.matrix_basis = m
            bpy.context.view_layer.update()  # something in hand may have one of these as its parent
        i = max(0, scene.frame_current - self.began)
        # The hub sends this too, but it hears later of a frame that Blender chose. Whoever took over wins.
        taken = {k: t for k, t in self.played.items() if not self.engaged(k)}
        self.poses.update((k, t["pose"][min(i, len(t["pose"]) - 1)]) for k, t in taken.items() if t["pose"])
        # What was put on hold in this very run is not in `still` yet, and goes where the device had it last.
        self.place(scene, [k for k in self.poses if self.in_hand(k) or k in self.moved and k not in self.still])
        # The same goes for lenses and dials, or the last take would keep pulling focus during this one.
        for sid, s in self.known.items():
            operated = self.engaged(sid) or sid in self.moved or self.applying and self.rig(sid).get("operator")
            values = {n: c["value"] for n, c in s["channels"].items() if operated or (sid, n) in self.touched}
            if sid in taken:
                values.update((n, v[min(i, len(v) - 1)]) for n, v in taken[sid]["channels"].items() if v and n in s["channels"])
            o = self.objects.get(sid) if values else None
            if o is not None and (slipped or sid in taken or sc.animated(o)):
                for name, value in values.items():
                    sc.set_channel(o, scene, name, value)
                    if sid in taken:
                        s["channels"][name]["value"] = sc.tidy(value)  # or the hub would hear it as a change

    def render_views(self, scene, now):
        wanted = self.host.stage["views"]
        if self.views and not wanted:
            restore_samples()
        for sid in [k for k in self.views if k not in wanted]:
            self.views.pop(sid).free()
        p = prefs()
        limit = int(p.max_height) if p else 1080
        for sid in wanted:
            self.views.setdefault(sid, View())
        # The hub takes one picture at a time. Whoever has waited longest goes first, or a busy camera starves the rest.
        for sid, w in sorted(wanted.items(), key=lambda i: self.views[i[0]].due):
            v = self.views[sid]
            o = self.objects.get(sid)
            handle = self.host.handles.get(sid)
            if o is None or handle is None or o.type != "CAMERA" or now < v.due or not self.host.can_send_pixels:
                continue
            if not v.dirty and now - v.last < 1.0:
                continue
            active = active_window()
            if active is None:
                return  # a window just closed. Everything stays due for the next run
            v.dirty = False
            v.last = now
            # Count from the due time, not from now, or timer jitter eats frames.
            v.due = max(v.due + 1.0 / w["fps"], now)
            others = sum(x.cost * wanted[k]["fps"] for k, x in self.views.items() if k != sid)
            budget = max(0.4, 1.0 - others) / w["fps"]
            got = v.render(scene, o, active, min(w["height"], limit), budget, sc.aspect(scene), p is None or p.clean)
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
    if STAGE.on:
        STAGE.objects = sc.Directory()
        STAGE.unsaved = None
        STAGE.publish()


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


@persistent
def _on_undo(*_):
    """Undo and redo bring old places and lenses back, also of what a device moves or keeps still in this take."""
    if STAGE.recording:
        STAGE.slipped = True


def by_hand():
    """Whether somebody plays or drags the playhead in Blender."""
    return any(w.screen.is_animation_playing or w.screen.is_scrubbing for w in bpy.context.window_manager.windows)


@persistent
def _on_frame(scene, depsgraph):
    """Runs for every new frame. Blender evaluates what this changes before anybody draws or reads it."""
    if not STAGE.on or depsgraph.mode != "VIEWPORT" or scene != bpy.context.scene:  # a final render has its own copy of the scene
        return
    STAGE.dirty()  # _on_change does not run for these
    if STAGE.recording:
        STAGE.next_pose = 0.0  # the take wants every frame of what moves by itself or with its parent
    if STAGE.applying:
        STAGE.after_frame(scene)
    elif by_hand() and not STAGE.keying:
        STAGE.after_frame(scene)
        if STAGE.views:
            # The pictures come before the viewport. They hide its overlays for a moment, and Blender would draw it a second time.
            bpy.app.timers.unregister(tick)
            bpy.app.timers.register(tick, persistent=True)
    else:
        STAGE.slipped = True  # it may be an export or a script that wants the keys, so wait until it is done


def register():
    bpy.app.handlers.load_post.append(_on_load)
    bpy.app.handlers.save_post.append(_on_save)
    bpy.app.handlers.depsgraph_update_post.append(_on_change)
    bpy.app.handlers.frame_change_post.append(_on_frame)
    bpy.app.handlers.undo_post.append(_on_undo)
    bpy.app.handlers.redo_post.append(_on_undo)


def unregister():
    STAGE.stop()
    for handlers, f in ((bpy.app.handlers.load_post, _on_load), (bpy.app.handlers.save_post, _on_save),
                        (bpy.app.handlers.depsgraph_update_post, _on_change), (bpy.app.handlers.frame_change_post, _on_frame),
                        (bpy.app.handlers.undo_post, _on_undo), (bpy.app.handlers.redo_post, _on_undo)):
        if f in handlers:
            handlers.remove(f)
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
