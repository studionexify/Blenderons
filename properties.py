"""Blender property groups mirroring Bambu Studio's slicing settings."""

import os
import zlib

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty, StringProperty

from . import gcode_parser, profiles

# ---------------------------------------------------------------------------
# Profile database access + dynamic enum item caches
# ---------------------------------------------------------------------------

_db = {"db": None, "root": None}
# Item lists must stay referenced from Python, otherwise Blender reads freed strings.
_ITEMS = {"model": [], "nozzle": [], "material": [], "filament": [], "process": []}
_NONE_ITEM = [("NONE", "(none)", "", "NONE", 0)]
_guard = [False]
_KEEP = []  # old item lists stay referenced: Blender may still point at their strings (blank dropdown otherwise)


def _set_items(name, items):
    _KEEP.append(_ITEMS[name])
    del _KEEP[:-500]
    _ITEMS[name] = items
_failed = set()  # setting keys whose preset value could not be shown in the UI


def failed_keys():
    return set(_failed)


def get_prefs(context=None):
    ctx = context or bpy.context
    addon = ctx.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def get_db(force=False):
    prefs = get_prefs()
    exe = (prefs.executable_path if prefs else "") or profiles.detect_executable()
    root = (prefs.profiles_path if prefs and prefs.profiles_path else "") or profiles.detect_profiles_dir(exe)
    root = profiles.normalize_profiles_dir(bpy.path.abspath(root)) if root else ""
    if force or _db["root"] != root or _db["db"] is None:
        _db["root"] = root
        # custom_profiles/ ships extra printers (Elegoo Neptune 4 Max, Snapmaker U1) extracted from sample G-code
        extra = os.path.join(os.path.dirname(os.path.abspath(__file__)), "custom_profiles")
        _db["db"] = profiles.ProfileDB(root, extra_roots=[extra])
    return _db["db"]


def _enum_cb(name):
    def cb(self, context):
        return _ITEMS[name] or _NONE_ITEM
    return cb


def _mk(values, labels=None):
    # Explicit, name-derived numbers keep the stored enum value stable when the list changes.
    return [(v, (labels or {}).get(v, v), "", "NONE", (zlib.crc32(v.encode()) & 0x7FFFFFFF) or 1) for v in values]


def _set_enum(settings, prop, items, preferred=None):
    """Keep the current value if still valid, else ``preferred``, else the first item."""
    ids = [i[0] for i in items]
    if not ids or getattr(settings, prop) in ids:
        return
    setattr(settings, prop, preferred if preferred in ids else ids[0])


class _Guard:
    def __enter__(self):
        self.prev = _guard[0]
        _guard[0] = True

    def __exit__(self, *exc):
        _guard[0] = self.prev


# ---------------------------------------------------------------------------
# Pipeline: model -> nozzle -> (material, filament, process) -> values
# ---------------------------------------------------------------------------

def refresh_models(s):
    db = get_db()
    _set_items("model", _mk(db.machine_models()) if db else [])
    _set_enum(s, "model", _ITEMS["model"], "Bambu Lab A1" if "Bambu Lab A1" in [i[0] for i in _ITEMS["model"]] else None)


def refresh_nozzles(s):
    db = get_db()
    nozzles = db.nozzles_for_model(s.model) if db and s.model != "NONE" else []
    _set_items("nozzle", _mk(nozzles, {n: "%s mm" % n for n in nozzles}))
    _set_enum(s, "nozzle", _ITEMS["nozzle"], "0.4")


def machine_name(s):
    db = get_db()
    if not db or s.model == "NONE" or s.nozzle == "NONE":
        return ""
    return db.machine_preset(s.model, s.nozzle)


def refresh_materials(s):
    db = get_db()
    machine = machine_name(s)
    mats = db.materials_for(machine) if db and machine else []
    _set_items("material", [("ALL", "All", "", "NONE", 1)] + _mk(mats))
    _set_enum(s, "material", _ITEMS["material"], "ALL")


def refresh_filaments_processes(s):
    db = get_db()
    machine = machine_name(s)
    fil = db.filaments_for(machine, s.material) if db and machine else []
    proc = db.processes_for(machine) if db and machine else []
    _set_items("filament", _mk(fil))
    _set_items("process", _mk(proc))
    pref_f = next((n for n in fil if "Bambu PLA Basic" in n), None) or next((n for n in fil if "PLA" in n), None)
    pref_p = next((n for n in proc if n.startswith("0.20mm Standard")), None)
    _set_enum(s, "filament", _ITEMS["filament"], pref_f)
    _set_enum(s, "process", _ITEMS["process"], pref_p)


def load_presets(s):
    """Resolve the selected presets and push every value into the UI properties."""
    db = get_db()
    machine = machine_name(s)
    if not db or not machine or s.process == "NONE" or s.filament == "NONE":
        return False
    bundle = db.bundle(machine, s.process, s.filament)
    (x0, y0), (x1, y1), h = profiles.printable_area(bundle["machine"])
    s.bed_area = (x0, y0, x1, y1)
    s.bed_height = h
    _failed.clear()
    with _Guard():
        for spec in profiles.SETTINGS:
            try:
                setattr(s, spec["key"], profiles.read_spec(bundle, spec))
            except (TypeError, ValueError, AttributeError):
                _failed.add(spec["key"])  # e.g. enum value unknown to this add-on version
    s.initialized = True
    return True


def reload_profiles(scene, force=True):
    """Re-scan profiles and repopulate the dropdowns (call from a normal context).

    Manual edits are kept unless the selected presets changed or nothing was loaded yet.
    """
    s = scene.bambu
    get_db(force=force)
    before = (s.model, s.nozzle, s.filament, s.process)
    with _Guard():
        refresh_models(s)
        refresh_nozzles(s)
        refresh_materials(s)
        refresh_filaments_processes(s)
    if not s.initialized or before != (s.model, s.nozzle, s.filament, s.process):
        load_presets(s)


def _safe(fn):
    def wrapper(self, context):
        try:
            fn(self, context)
        except Exception as exc:  # noqa: BLE001
            import traceback

            traceback.print_exc()
            self.status = "Preset error: %s" % exc
    return wrapper


@_safe
def _on_model(self, context):
    if _guard[0]:
        return
    with _Guard():
        refresh_nozzles(self)
        refresh_materials(self)
        refresh_filaments_processes(self)
    load_presets(self)


@_safe
def _on_nozzle(self, context):
    if _guard[0]:
        return
    with _Guard():
        refresh_materials(self)
        refresh_filaments_processes(self)
    load_presets(self)


@_safe
def _on_material(self, context):
    if _guard[0]:
        return
    with _Guard():
        refresh_filaments_processes(self)
    load_presets(self)


@_safe
def _on_preset(self, context):
    if not _guard[0]:
        load_presets(self)


def _on_arachne(self, context):
    if not _guard[0]:
        with _Guard():
            self.wall_generator = "arachne" if self.arachne_enabled else "classic"


def _on_wall_generator(self, context):
    if not _guard[0]:
        with _Guard():
            self.arachne_enabled = self.wall_generator == "arachne"


_UPDATES = {"arachne_enabled": _on_arachne, "wall_generator": _on_wall_generator}


def _prop_for(spec):
    kw = {"name": spec["label"], "description": spec.get("desc", "") or spec["label"]}
    if spec["key"] in _UPDATES:
        kw["update"] = _UPDATES[spec["key"]]
    kind, d = spec["kind"], spec["default"]
    if kind == "bool":
        return BoolProperty(default=d, **kw)
    if kind == "int":
        return IntProperty(default=d, min=spec.get("min", 0), max=spec.get("max", 100000), **kw)
    if kind == "float":
        return FloatProperty(default=d, min=spec.get("min", 0.0), max=spec.get("max", 100000.0), precision=3, **kw)
    if kind == "percent":
        return FloatProperty(default=d, min=0.0, max=100.0, precision=1, subtype="PERCENTAGE", **kw)
    return EnumProperty(items=spec["items"], default=d, **kw)


def _build_settings_class():
    annotations = {
        "model": EnumProperty(name="Printer", items=_enum_cb("model"), update=_on_model),
        "nozzle": EnumProperty(name="Nozzle", items=_enum_cb("nozzle"), update=_on_nozzle),
        "material": EnumProperty(name="Material", items=_enum_cb("material"), update=_on_material),
        "filament": EnumProperty(name="Filament", items=_enum_cb("filament"), update=_on_preset),
        "process": EnumProperty(name="Process", items=_enum_cb("process"), update=_on_preset),
        "unit_mode": EnumProperty(
            name="Scene Units",
            description="How Blender units map to millimetres in the exported STL",
            items=[
                ("MM", "1 BU = 1 mm", "Export coordinates unchanged (global_scale = 1.0)"),
                ("AUTO", "Follow Scene Units", "1 BU = Unit Scale metres, i.e. a 1.0 scale scene is metres → ×1000"),
            ],
            default="MM",
        ),
        "initialized": BoolProperty(default=False, description="Preset values have been loaded once"),
        "bed_area": FloatVectorProperty(size=4, default=(0, 0, 256, 256)),
        "bed_height": FloatProperty(default=256.0),
        "show_volume": BoolProperty(
            name="Show Build Volume", default=True, update=lambda s, c: gcode_parser.tag_redraw(),
            description="Draw the printer's build volume and the selection's bounding box in the viewport"),
        "placement": EnumProperty(
            name="Placement",
            description="Where the model sits on the plate when sliced",
            items=[
                ("CENTER", "Centre on Plate", "Centre the selection on the plate, resting on it (size check only)"),
                ("KEEP", "As in Viewport", "The plate centre is the world origin; slice exactly where the model is"),
            ],
            default="CENTER"),
        "busy": BoolProperty(default=False),
        "status": StringProperty(default=""),
        "gcode_path": StringProperty(default="", subtype="FILE_PATH"),
    }
    for spec in profiles.SETTINGS:
        annotations[spec["key"]] = _prop_for(spec)
    return type("BambuSettings", (bpy.types.PropertyGroup,), {"__annotations__": annotations})


BambuSettings = _build_settings_class()


# ---------------------------------------------------------------------------
# Preview settings
# ---------------------------------------------------------------------------

def _rebuild(self, context):
    if gcode_parser._suspend[0]:
        return
    n = gcode_parser.toolpath().n_layers if gcode_parser.has_toolpath() else 0
    if n and (self.layer_max > n - 1 or self.layer_min > self.layer_max):
        with gcode_parser.suspend_rebuild():
            self.layer_max = min(self.layer_max, n - 1)
            self.layer_min = min(self.layer_min, self.layer_max)
    gcode_parser.rebuild()


def _build_preview_class():
    ann = {
        "show": BoolProperty(name="Show Preview", default=True, update=_rebuild),
        "show_travel": BoolProperty(name="Travel Moves", default=False, update=_rebuild),
        "layer_min": IntProperty(name="From Layer", default=0, min=0, max=1000000, update=_rebuild),
        "layer_max": IntProperty(name="To Layer", default=1000000, min=0, max=1000000, update=_rebuild),
        "color_mode": EnumProperty(name="Colour By", items=gcode_parser.COLOR_MODES, default="FEATURE", update=_rebuild),
        "line_width": FloatProperty(name="Line Width", default=2.5, min=0.5, max=20.0, update=_rebuild),
    }
    for i, (name, _c) in enumerate(gcode_parser.FEATURES):
        ann["show_feat_%d" % i] = BoolProperty(name=name, default=True, update=_rebuild)
    return type("BambuPreviewSettings", (bpy.types.PropertyGroup,), {"__annotations__": ann})


BambuPreviewSettings = _build_preview_class()


def _deferred_init():
    """Populate dropdowns once Blender is fully started (scene writes are restricted at register)."""
    try:
        if bpy.context.scene is not None:
            reload_profiles(bpy.context.scene, force=False)
    except Exception as exc:  # never break startup
        print("[Bambu Slicer] profile init failed:", exc)
    return None


@bpy.app.handlers.persistent
def _on_load_post(_dummy):
    bpy.app.timers.register(_deferred_init, first_interval=0.5)


def schedule_reload():
    bpy.app.timers.register(lambda: (reload_profiles(bpy.context.scene), None)[1], first_interval=0.1)


classes = (BambuSettings, BambuPreviewSettings)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.bambu = bpy.props.PointerProperty(type=BambuSettings)
    bpy.types.Scene.bambu_preview = bpy.props.PointerProperty(type=BambuPreviewSettings)
    bpy.app.handlers.load_post.append(_on_load_post)
    bpy.app.timers.register(_deferred_init, first_interval=0.5)


def unregister():
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    del bpy.types.Scene.bambu_preview
    del bpy.types.Scene.bambu
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
