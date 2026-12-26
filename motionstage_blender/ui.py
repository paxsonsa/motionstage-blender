# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""One sidebar tab. Starts the stage, pairs devices, lists cameras and takes."""
import bpy
import bpy.utils.previews
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, StringProperty

from . import scene as sc
from .motionstage import CallFailed, LinkClosed
from .session import STAGE

_previews = None
_qr = (None, 0)


def qr_icon():
    """The pairing QR code as an icon, redrawn only when it changes."""
    global _qr
    rows = (STAGE.pairing or {}).get("qr") or []
    key = "".join(rows)
    if not rows:
        return 0
    if _qr[0] != key:
        k, quiet = 6, 3
        n = (len(rows) + 2 * quiet) * k
        px = [1.0] * (n * n * 4)
        for y, row in enumerate(rows):
            for x, bit in enumerate(row):
                if bit == "1":
                    for j in range(k):
                        at = ((n - 1 - ((y + quiet) * k + j)) * n + (x + quiet) * k) * 4
                        px[at:at + 4 * k] = [0.0, 0.0, 0.0, 1.0] * k
        _previews.clear()
        p = _previews.new("qr")
        p.image_size = (n, n)
        p.image_pixels_float = px
        _qr = (key, p.icon_id)
    return _qr[1]


class Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    auto_key: BoolProperty(name="Key takes when you cut", default=True,
                           description="Turn each new take into keyframes right away. Earlier takes stay in the file as actions")
    clean: BoolProperty(name="Hide overlays in the live view", default=True,
                        description="Leave the grid, outlines and gizmos out of what devices see")
    max_height: EnumProperty(name="Live view", default="1080", items=[
        ("540", "540p", "For heavy scenes"), ("720", "720p", ""), ("1080", "1080p", "")],
        description="Upper limit. The picture shrinks by itself when Blender cannot keep up")

    def draw(self, _context):
        settings(self.layout, self)


def settings(layout, p):
    col = layout.column()
    col.prop(p, "auto_key")
    col.prop(p, "clean")
    col.prop(p, "max_height")


class Control(bpy.types.PropertyGroup):
    """A number of an object that devices can put on a wheel."""
    path: StringProperty(override={"LIBRARY_OVERRIDABLE"})
    low: FloatProperty(name="From", override={"LIBRARY_OVERRIDABLE"})
    high: FloatProperty(name="To", override={"LIBRARY_OVERRIDABLE"})


# -- operators ---------------------------------------------------------------

class _Op(bpy.types.Operator):
    """Reports hub errors instead of raising them."""

    def execute(self, context):
        try:
            self.go(context)
        except (CallFailed, LinkClosed, TimeoutError, RuntimeError) as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        return {"FINISHED"}


class MOTIONSTAGE_OT_start(_Op):
    bl_idname = "motionstage.start"
    bl_label = "Start stage"
    bl_description = "Let phones and tablets on your network film this scene"

    def go(self, _context):
        STAGE.start()


class MOTIONSTAGE_OT_stop(_Op):
    bl_idname = "motionstage.stop"
    bl_label = "Stop stage"
    bl_description = "Disconnect all devices. A running take is saved first"

    def go(self, _context):
        STAGE.stop()


class MOTIONSTAGE_OT_page(_Op):
    bl_idname = "motionstage.page"
    bl_label = "Hub page"
    bl_description = "Open the monitor, all takes and the hub settings in your browser"

    def go(self, _context):
        STAGE.open_page()


class MOTIONSTAGE_OT_forget(_Op):
    bl_idname = "motionstage.forget"
    bl_label = "Forget paired devices"
    bl_description = "Every device has to enter a new pairing code next time it connects"

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def go(self, _context):
        STAGE.host.request("hub.forget")
        STAGE.pairing = STAGE.host.request("hub.pairing")


class MOTIONSTAGE_OT_copy_link(_Op):
    bl_idname = "motionstage.copy_link"
    bl_label = "Copy link"
    bl_description = "Copy the pairing link, for a Raspberry Pi or a script that cannot scan the code"

    def go(self, context):
        context.window_manager.clipboard = STAGE.host.request("hub.pairing")["url"]


class MOTIONSTAGE_OT_record(_Op):
    bl_idname = "motionstage.record"
    bl_label = "Record"
    bl_description = "Record everything that is being operated, starting at the current frame"

    def go(self, _context):
        rolling = STAGE.host.stage["timeline"]["state"] == "recording"
        STAGE.host.request("take.cut" if rolling else "take.record")


class MOTIONSTAGE_OT_take(_Op):
    bl_idname = "motionstage.take"
    bl_label = "Take"
    take: StringProperty()
    action: EnumProperty(items=[("play", "Review", "Play this take on the stage"),
                                ("bake", "Key", "Turn this take into keyframes"),
                                ("rate", "Circle", "Mark this as a take you like"),
                                ("drop", "Remove", "Move this take to the trash folder next to your takes")])

    @classmethod
    def description(cls, _context, p):
        return cls.bl_rna.properties["action"].enum_items[p.action].description

    def go(self, _context):
        h = STAGE.host
        if self.action == "play":
            if h.stage["timeline"]["take"] == self.take and h.stage["timeline"]["state"] == "playing":
                h.request("timeline.pause")
            else:
                h.request("take.play", {"take": self.take})
        elif self.action == "bake":
            STAGE.bake(self.take)
        elif self.action == "rate":
            h.request("take.edit", {"take": self.take, "rating": 0 if h.stage["takes"][self.take]["rating"] else 1})
        else:
            h.request("take.drop", {"take": self.take})


class MOTIONSTAGE_OT_look(_Op):
    bl_idname = "motionstage.look"
    bl_label = "Look through"
    bl_description = "Show this camera in the viewport. Depth of field reaches the live view this way"
    subject: StringProperty()

    def go(self, context):
        o = STAGE.objects.get(self.subject)
        if o is None:
            raise RuntimeError("That camera is gone")
        context.scene.camera = o
        if context.region_data:
            context.region_data.view_perspective = "CAMERA"


def number_under_mouse(context):
    """(object, path) of the number that was right-clicked."""
    block, path, index = context.property or (None, "", -1)
    for o in [context.object, *context.selected_objects]:
        if o is not None and block is not None and block in (o, o.data):
            path = path if block == o else ("data." + path).replace("data.[", "data[")
            return o, path + ("[%d]" % index if index >= 0 else "")
    return None, ""


class MOTIONSTAGE_OT_control_add(_Op):
    bl_idname = "motionstage.control_add"
    bl_label = "Put on MotionStage"
    bl_description = "Let devices drive this value from a wheel, and record it with takes"
    bl_options = {"REGISTER", "UNDO"}
    path: StringProperty(options={"SKIP_SAVE"})

    def go(self, context):
        o, path = (context.object, self.path) if self.path else number_under_mouse(context)
        if o is None:
            raise RuntimeError("Only numbers of the selected object, its modifiers, its light or its camera can go on stage")
        if sc.has_wheel(o, path):
            o.motionstage_exposed = True
            self.report({"INFO"}, "%s is on stage and has a wheel for this" % o.name)
            return
        said, path = path, sc.keep(o, path)
        if sc.control(o, path) is None:
            raise RuntimeError("%s cannot go on stage.\nPick a single number of the object, its modifiers, its light or its camera, "
                               "or a float property you added to the object" % said)
        if any(c.path == path for c in o.motionstage_controls):
            return
        _, prop, index, _ = sc.find(o, path)
        c = o.motionstage_controls.add()
        c.path = path
        axes = "WXYZ" if prop.subtype in {"QUATERNION", "AXISANGLE"} else "XYZW"
        c.name = prop.name.replace("Euler ", "") + (" " + axes[index] if index is not None and index < 4 else "")
        c.low, c.high = sc.reach(o, path)


class MOTIONSTAGE_OT_control_remove(_Op):
    bl_idname = "motionstage.control_remove"
    bl_label = "Take off stage"
    bl_description = "Devices can no longer change this value"
    bl_options = {"REGISTER", "UNDO"}
    index: IntProperty()

    def go(self, context):
        context.object.motionstage_controls.remove(self.index)


def button_menu(self, context):
    prop = getattr(context, "button_prop", None)
    if prop is not None and prop.type in {"FLOAT", "INT"}:
        self.layout.separator()
        self.layout.operator("motionstage.control_add", icon="VIEW_CAMERA")


# -- panels ------------------------------------------------------------------

class _Panel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MotionStage"

    @classmethod
    def poll(cls, _context):
        return STAGE.on


class MOTIONSTAGE_PT_main(_Panel, bpy.types.Panel):
    bl_label = "MotionStage"

    @classmethod
    def poll(cls, _context):
        return True

    def draw(self, _context):
        col = self.layout.column()
        if not STAGE.on:
            if STAGE.error:
                box = col.box()
                for line in wrap(STAGE.error):
                    box.label(text=line)
            big = col.column()
            big.scale_y = 1.8
            big.operator("motionstage.start", icon="PLAY")
            return
        t = STAGE.host.stage["timeline"]
        row = col.row(align=True)
        row.scale_y = 1.5
        rolling = t["state"] == "recording"
        rec = row.row(align=True)
        rec.alert = rolling
        rec.enabled = rolling or any(r["operator"] for r in STAGE.host.stage["rigs"].values())
        rec.operator("motionstage.record", text="Stop" if rolling else "Record", icon="SNAP_FACE" if rolling else "REC")
        row.operator("motionstage.stop", text="", icon="QUIT")
        col.operator("motionstage.page", icon="WINDOW")
        if STAGE.no_viewport:
            col.label(text="Open a 3D viewport to stream", icon="ERROR")
        elif rolling and STAGE.host.stage["slate"]:
            s = STAGE.host.stage["slate"]
            col.label(text="Recording %s%s take %d" % (s["scene"], s["shot"], s["take"]))
        elif STAGE.notice:
            col.label(text=STAGE.notice)


class MOTIONSTAGE_PT_devices(_Panel, bpy.types.Panel):
    bl_label = "Devices"
    bl_parent_id = "MOTIONSTAGE_PT_main"

    def draw(self, _context):
        col = self.layout.column()
        devices = [c for c in STAGE.host.stage["clients"].values() if c["role"] == "device"]
        for c in devices:
            row = col.row()
            row.enabled = c["online"]
            row.label(text=c["name"] if c["online"] else c["name"] + " (reconnecting)", icon="CHECKMARK" if c["online"] else "TIME")
        if devices:
            _, body = col.panel("motionstage_add_device", default_closed=True)
            _.label(text="Add a device")
            if body:
                pairing(body)
        else:
            pairing(col)


def pairing(layout):
    p = STAGE.pairing
    if not p:
        return
    col = layout.column()
    for line in ("Scan with the MotionStage app,", "or pick this stage in the app and enter"):
        col.label(text=line)
    row = col.row()
    row.alignment = "CENTER"
    row.scale_y = 1.4
    row.label(text="%s %s" % (p["code"][:3], p["code"][3:]))
    icon = qr_icon()
    if icon:
        col.template_icon(icon, scale=9)
    row = col.row()
    row.alignment = "CENTER"
    row.enabled = False
    row.label(text="%s:%s" % (p["address"], p["port"]))
    col.operator("motionstage.copy_link", icon="COPYDOWN")
    if p.get("paired"):
        col.operator("motionstage.forget")


class MOTIONSTAGE_PT_subjects(_Panel, bpy.types.Panel):
    bl_label = "Cameras and props"
    bl_parent_id = "MOTIONSTAGE_PT_main"

    def draw(self, context):
        stage = STAGE.host.stage
        col = self.layout.column()
        if not stage["subjects"]:
            col.label(text="Add a camera to the scene")
        icons = {"camera": "CAMERA_DATA", "light": "LIGHT_DATA"}
        for sid, s in sorted(stage["subjects"].items(), key=lambda s: s[1]["handle"]):
            op = (stage["rigs"].get(sid) or {}).get("operator")
            row = col.row()
            row.label(text=s["name"], icon=icons.get(s["kind"], "OBJECT_DATA"))
            if op in stage["clients"]:
                who = row.row()
                who.alignment = "RIGHT"
                who.label(text=stage["clients"][op]["name"])
            if s["kind"] == "camera":
                row.operator("motionstage.look", text="", icon="VIEW_CAMERA", emboss=False).subject = sid
        o = context.object
        if o is not None and o.type != "CAMERA":
            col.separator()
            col.prop(o, "motionstage_exposed", text="Put %s on stage" % o.name)
        if o is not None and o.motionstage_controls:
            col.separator()
            col.label(text="Wheels for %s" % o.name)
            for i, c in enumerate(o.motionstage_controls):
                row = col.row(align=True)
                row.prop(c, "name", text="")
                row.prop(c, "low", text="")
                row.prop(c, "high", text="")
                row.operator("motionstage.control_remove", text="", icon="X").index = i


class MOTIONSTAGE_PT_takes(_Panel, bpy.types.Panel):
    bl_label = "Takes"
    bl_parent_id = "MOTIONSTAGE_PT_main"

    def draw(self, _context):
        stage = STAGE.host.stage
        col = self.layout.column(align=True)
        takes = sorted(stage["takes"].items(), key=lambda t: (-t[1]["created"], -t[1]["number"]))
        if not takes:
            col.label(text="Takes you record appear here")
        for tid, t in takes[:12]:
            row = col.row(align=True)

            def op(action, icon):
                b = row.operator("motionstage.take", text="", icon=icon, emboss=False)
                b.take, b.action = tid, action

            playing = stage["timeline"]["take"] == tid and stage["timeline"]["state"] == "playing"
            op("play", "PAUSE" if playing else "PLAY")
            row.label(text=t["name"], icon="ERROR" if t["flag"] else "NONE")
            secs = row.row()
            secs.alignment = "RIGHT"
            secs.label(text="%.1f s" % (t["frames"] / t["fps"]))
            op("rate", "SOLO_ON" if t["rating"] else "SOLO_OFF")
            op("bake", "KEYFRAME_HLT")
            op("drop", "X")
        if len(takes) > 12:
            col.label(text="and %d older" % (len(takes) - 12))


class MOTIONSTAGE_PT_settings(_Panel, bpy.types.Panel):
    bl_label = "Settings"
    bl_parent_id = "MOTIONSTAGE_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, _context):
        return True

    def draw(self, context):
        a = context.preferences.addons.get(__package__)
        if a:
            settings(self.layout, a.preferences)


def wrap(text, width=34):
    lines = [""]
    for word in text.split():
        if len(lines[-1]) + len(word) + 1 > width:
            lines.append("")
        lines[-1] = (lines[-1] + " " + word).strip()
    return lines


_CLASSES = (Preferences, Control, MOTIONSTAGE_OT_control_add, MOTIONSTAGE_OT_control_remove, MOTIONSTAGE_OT_start, MOTIONSTAGE_OT_stop, MOTIONSTAGE_OT_page, MOTIONSTAGE_OT_forget, MOTIONSTAGE_OT_copy_link, MOTIONSTAGE_OT_record,
            MOTIONSTAGE_OT_take, MOTIONSTAGE_OT_look, MOTIONSTAGE_PT_main, MOTIONSTAGE_PT_devices,
            MOTIONSTAGE_PT_subjects, MOTIONSTAGE_PT_takes, MOTIONSTAGE_PT_settings)


def register():
    global _previews
    _previews = bpy.utils.previews.new()
    for c in _CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Object.motionstage_exposed = BoolProperty(
        name="On stage", description="Let devices see and move this object. Its custom float properties go on wheels",
        override={"LIBRARY_OVERRIDABLE"})
    bpy.types.Object.motionstage_controls = CollectionProperty(type=Control, override={"LIBRARY_OVERRIDABLE", "USE_INSERTION"})
    bpy.types.UI_MT_button_context_menu.append(button_menu)


def unregister():
    global _qr
    bpy.types.UI_MT_button_context_menu.remove(button_menu)
    del bpy.types.Object.motionstage_exposed
    del bpy.types.Object.motionstage_controls
    for c in reversed(_CLASSES):
        bpy.utils.unregister_class(c)
    bpy.utils.previews.remove(_previews)
    _qr = (None, 0)
