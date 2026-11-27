"""Bambu Studio profile discovery, parsing and inheritance resolution.

This module is intentionally free of ``bpy`` imports so it can be unit-tested
with a plain Python interpreter.

Bambu Studio presets are JSON files below ``<profiles>/BBL/{machine,process,
filament}``.  A preset may carry an ``"inherits"`` key that holds the *name*
(not the file name) of its parent preset.  :meth:`ProfileDB.resolve` walks that
chain and merges everything, children overriding parents.
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys

KINDS = ("machine", "process", "filament")


# ---------------------------------------------------------------------------
# Install / profile folder auto-detection
# ---------------------------------------------------------------------------

def _existing(paths):
    out = []
    for p in paths:
        if p and os.path.exists(p) and p not in out:
            out.append(p)
    return out


def candidate_executables():
    """Return plausible Bambu Studio executables for the current OS (existing only)."""
    home = os.path.expanduser("~")
    cands = []
    if sys.platform.startswith("win"):
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                cands.append(os.path.join(base, "Bambu Studio", "bambu-studio.exe"))
                cands.append(os.path.join(base, "Programs", "Bambu Studio", "bambu-studio.exe"))
    elif sys.platform == "darwin":
        cands += [
            "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
            os.path.join(home, "Applications/BambuStudio.app/Contents/MacOS/BambuStudio"),
        ]
    else:
        cands += [
            "/usr/bin/bambu-studio",
            "/usr/local/bin/bambu-studio",
            "/opt/BambuStudio/bin/bambu-studio",
            "/opt/bambu-studio/bin/bambu-studio",
        ]
        for pat in (
            os.path.join(home, "Applications", "Bambu*Studio*.AppImage"),
            os.path.join(home, "Downloads", "Bambu*Studio*.AppImage"),
            os.path.join(home, "Bambu*Studio*.AppImage"),
            "/opt/Bambu*Studio*.AppImage",
        ):
            cands += sorted(glob.glob(pat))
    return _existing(cands)


def detect_executable():
    found = candidate_executables()
    if found:
        return found[0]
    # PATH lookup (Linux packages, Homebrew shims ...)
    from shutil import which

    for exe in ("bambu-studio", "BambuStudio", "bambu-studio.exe"):
        p = which(exe)
        if p:
            return p
    return ""


def normalize_profiles_dir(path):
    """Accept the BBL folder itself or any common parent and return the BBL folder.

    Returns "" if no folder containing ``machine/``, ``process/`` and
    ``filament/`` can be derived from ``path``.
    """
    if not path:
        return ""
    path = os.path.abspath(os.path.expanduser(path))
    probes = [
        "",
        "BBL",
        os.path.join("profiles", "BBL"),
        os.path.join("resources", "profiles", "BBL"),
        os.path.join("Resources", "profiles", "BBL"),
        os.path.join("Contents", "Resources", "profiles", "BBL"),
        os.path.join("system", "BBL"),
    ]
    for rel in probes:
        d = os.path.join(path, rel) if rel else path
        if os.path.isdir(os.path.join(d, "machine")) and os.path.isdir(os.path.join(d, "process")):
            return d
    return ""


def candidate_profile_dirs(exe_path=""):
    """Existing profile folders, most specific / most up to date first."""
    home = os.path.expanduser("~")
    cands = []
    # Bambu Studio keeps an updated copy of the system profiles in its config dir.
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        if appdata:
            cands.append(os.path.join(appdata, "BambuStudio", "system", "BBL"))
    elif sys.platform == "darwin":
        cands.append(os.path.join(home, "Library/Application Support/BambuStudio/system/BBL"))
    else:
        cands += [
            os.path.join(home, ".config/BambuStudio/system/BBL"),
            os.path.join(home, ".var/app/com.bambulab.BambuStudio/config/BambuStudio/system/BBL"),
        ]

    # Relative to the executable.
    if exe_path:
        exe_dir = os.path.dirname(os.path.abspath(exe_path))
        for rel in (
            "resources/profiles/BBL",
            "../resources/profiles/BBL",
            "../Resources/profiles/BBL",  # macOS: Contents/MacOS -> Contents/Resources
            "../share/BambuStudio/profiles/BBL",
        ):
            cands.append(os.path.normpath(os.path.join(exe_dir, rel)))

    # Fixed install locations.
    if sys.platform.startswith("win"):
        for env in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env)
            if base:
                cands.append(os.path.join(base, "Bambu Studio", "resources", "profiles", "BBL"))
    elif sys.platform == "darwin":
        cands.append("/Applications/BambuStudio.app/Contents/Resources/profiles/BBL")
    else:
        cands += [
            "/usr/share/BambuStudio/profiles/BBL",
            "/usr/local/share/BambuStudio/profiles/BBL",
            "/opt/BambuStudio/resources/profiles/BBL",
            "/var/lib/flatpak/app/com.bambulab.BambuStudio/current/active/files/share/BambuStudio/profiles/BBL",
        ]
    out = []
    for c in cands:
        n = normalize_profiles_dir(c)
        if n and n not in out:
            out.append(n)
    return out


def detect_profiles_dir(exe_path=""):
    found = candidate_profile_dirs(exe_path)
    return found[0] if found else ""


# ---------------------------------------------------------------------------
# Profile database + inheritance resolver
# ---------------------------------------------------------------------------

def _truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes")


def first(v, default=""):
    """First element of a one-element-list style Bambu value, else the value itself."""
    if isinstance(v, (list, tuple)):
        return v[0] if v else default
    return default if v is None else v


class ProfileDB:
    """In-memory index of all Bambu Studio JSON presets below one ``BBL`` folder."""

    def __init__(self, root, extra_roots=()):
        self.root = normalize_profiles_dir(root) or root if root else ""
        self.extra_roots = [r for r in extra_roots if r and os.path.isdir(r)]
        self.index = {k: {} for k in KINDS}  # kind -> preset name -> raw dict
        self.errors = []
        self._resolved = {}
        self._filament_types = {}
        self.scan()

    # -- loading ------------------------------------------------------------
    def scan(self):
        for kind, root in [(k, r) for r in [self.root] + self.extra_roots if r for k in KINDS]:
            base = os.path.join(root, kind)
            if not os.path.isdir(base):
                continue
            for dirpath, _dirs, files in os.walk(base):
                for fn in files:
                    if not fn.lower().endswith(".json"):
                        continue
                    path = os.path.join(dirpath, fn)
                    try:
                        with open(path, "r", encoding="utf-8-sig") as fh:
                            data = json.load(fh)
                    except (OSError, ValueError) as exc:
                        self.errors.append("%s: %s" % (path, exc))
                        continue
                    if not isinstance(data, dict):
                        continue
                    name = data.get("name") or os.path.splitext(fn)[0]
                    data.setdefault("name", name)
                    self.index[kind][name] = data
        self._resolved.clear()
        self._filament_types.clear()

    def is_empty(self):
        return not any(self.index[k] for k in KINDS)

    # -- inheritance --------------------------------------------------------
    def resolve(self, kind, name):
        """Return the fully merged preset ``name`` (``inherits`` flattened).

        Parents are applied first so child keys win.  Cycles and dangling
        parents are tolerated (recorded in ``errors``).
        """
        key = (kind, name)
        if key in self._resolved:
            return dict(self._resolved[key])
        chain, seen, cur = [], set(), name
        while cur and cur not in seen:
            seen.add(cur)
            data = self.index[kind].get(cur)
            if data is None:
                # Tolerate a parent registered under another kind.
                for other in KINDS:
                    if cur in self.index[other]:
                        data = self.index[other][cur]
                        break
            if data is None:
                self.errors.append("Missing parent preset %r (%s) while resolving %r" % (cur, kind, name))
                break
            chain.append(data)
            cur = data.get("inherits") or ""
        else:
            if cur:
                self.errors.append("Inheritance cycle at %r while resolving %r" % (cur, name))
        merged = {}
        for data in reversed(chain):
            merged.update(data)
        merged.pop("inherits", None)
        if chain:
            merged["name"] = chain[0].get("name", name)
        self._resolved[key] = merged
        return dict(merged)

    # -- listing ------------------------------------------------------------
    def _instantiated(self, kind):
        for name, data in self.index[kind].items():
            if data.get("type", kind) == kind and _truthy(data.get("instantiation", "false")):
                yield name

    def machine_models(self):
        models = {}
        for name in self._instantiated("machine"):
            m = self.resolve("machine", name)
            model = m.get("printer_model") or name
            models[model] = True
        return sorted(models)

    def nozzles_for_model(self, model):
        out = set()
        for name in self._instantiated("machine"):
            m = self.resolve("machine", name)
            if (m.get("printer_model") or name) == model:
                out.add(str(first(m.get("nozzle_diameter"), "0.4")))
        return sorted(out, key=lambda s: float(s) if _isnum(s) else 0.0)

    def machine_preset(self, model, nozzle):
        for name in sorted(self._instantiated("machine")):
            m = self.resolve("machine", name)
            if (m.get("printer_model") or name) == model and str(first(m.get("nozzle_diameter"), "0.4")) == str(nozzle):
                return name
        return ""

    def _compatible(self, kind, machine_name):
        out = []
        for name in sorted(self._instantiated(kind)):
            p = self.resolve(kind, name)
            compat = p.get("compatible_printers")
            if isinstance(compat, str):
                compat = [c for c in re.split(r"[;,]", compat) if c]
            if not compat or machine_name in compat:
                out.append(name)
        return out

    def processes_for(self, machine_name):
        return self._compatible("process", machine_name)

    def filament_type(self, name):
        if name not in self._filament_types:
            self._filament_types[name] = str(first(self.resolve("filament", name).get("filament_type"), "")).upper()
        return self._filament_types[name]

    def filaments_for(self, machine_name, material=None):
        names = self._compatible("filament", machine_name)
        if material and material != "ALL":
            names = [n for n in names if self.filament_type(n) == material]
        return names

    def materials_for(self, machine_name):
        mats = sorted({self.filament_type(n) for n in self._compatible("filament", machine_name)} - {""})
        return mats

    def bundle(self, machine, process, filament):
        """Resolved ``{"machine":…, "process":…, "filament":…}`` dict triple."""
        return {
            "machine": self.resolve("machine", machine) if machine else {},
            "process": self.resolve("process", process) if process else {},
            "filament": self.resolve("filament", filament) if filament else {},
        }


def _isnum(s):
    try:
        float(s)
        return True
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Typed settings schema (mirrors the Bambu Studio parameter keys)
# ---------------------------------------------------------------------------

def _items(*pairs):
    return [(a, b, "") for a, b in pairs]


SEAM_ITEMS = _items(("nearest", "Nearest"), ("aligned", "Aligned"), ("back", "Back"), ("random", "Random"))
WALL_GEN_ITEMS = _items(("classic", "Classic"), ("arachne", "Arachne"))
INFILL_ITEMS = _items(
    ("concentric", "Concentric"), ("zig-zag", "Rectilinear (zig-zag)"), ("grid", "Grid"),
    ("line", "Line"), ("cubic", "Cubic"), ("triangles", "Triangles"),
    ("tri-hexagon", "Tri-hexagon"), ("gyroid", "Gyroid"), ("honeycomb", "Honeycomb"),
    ("adaptive-cubic", "Adaptive cubic"), ("alignedrectilinear", "Aligned rectilinear"),
    ("3dhoneycomb", "3D honeycomb"), ("hilbertcurve", "Hilbert curve"),
    ("archimedeanchords", "Archimedean chords"), ("octagramspiral", "Octagram spiral"),
    ("supportcubic", "Support cubic"), ("lightning", "Lightning"), ("crosshatch", "Cross hatch"),
)
SURFACE_ITEMS = _items(
    ("concentric", "Concentric"), ("zig-zag", "Rectilinear"), ("monotonic", "Monotonic"),
    ("monotonicline", "Monotonic line"), ("alignedrectilinear", "Aligned rectilinear"),
    ("hilbertcurve", "Hilbert curve"), ("archimedeanchords", "Archimedean chords"),
    ("octagramspiral", "Octagram spiral"),
)
SUPPORT_TYPE_ITEMS = _items(
    ("normal(auto)", "Normal (auto)"), ("tree(auto)", "Tree (auto)"),
    ("normal(manual)", "Normal (manual)"), ("tree(manual)", "Tree (manual)"),
)
BRIM_ITEMS = _items(
    ("auto_brim", "Auto"), ("brim_ears", "Mouse ears"), ("outer_only", "Outer brim only"),
    ("inner_only", "Inner brim only"), ("outer_and_inner", "Outer and inner brim"), ("no_brim", "None"),
)

# kind: int | float | bool | percent | enum
# file: which preset the key lives in.
# list: value is stored as a one-element list in Bambu JSON (even if absent in parent).
SETTINGS = []


def _s(key, kind, file, label, group, default, **kw):
    spec = dict(key=key, kind=kind, file=file, label=label, group=group, default=default)
    spec.update(kw)
    SETTINGS.append(spec)


# Quality
_s("layer_height", "float", "process", "Layer Height", "quality", 0.2, min=0.01, max=10.0, desc="mm")
_s("initial_layer_print_height", "float", "process", "First Layer Height", "quality", 0.2, min=0.01, max=10.0, desc="mm")
_s("line_width", "float", "process", "Default Line Width", "quality", 0.42, min=0.0, max=10.0, desc="mm")
_s("initial_layer_line_width", "float", "process", "First Layer Line Width", "quality", 0.5, min=0.0, max=10.0, desc="mm")
_s("outer_wall_line_width", "float", "process", "Outer Wall Line Width", "quality", 0.42, min=0.0, max=10.0, desc="mm")
_s("inner_wall_line_width", "float", "process", "Inner Wall Line Width", "quality", 0.45, min=0.0, max=10.0, desc="mm")
_s("sparse_infill_line_width", "float", "process", "Sparse Infill Line Width", "quality", 0.45, min=0.0, max=10.0, desc="mm")
_s("seam_position", "enum", "process", "Seam Position", "quality", "aligned", items=SEAM_ITEMS)
_s("arachne_enabled", "bool", "process", "Arachne Engine", "quality", True, virtual="arachne",
   desc="Shortcut for wall_generator = arachne")
_s("wall_generator", "enum", "process", "Wall Generator", "quality", "classic", items=WALL_GEN_ITEMS)
# Strength
_s("wall_loops", "int", "process", "Wall Loops", "strength", 2, min=1, max=1000)
_s("top_shell_layers", "int", "process", "Top Shell Layers", "strength", 5, min=0, max=1000)
_s("top_shell_thickness", "float", "process", "Top Shell Thickness", "strength", 0.0, min=0.0, max=100.0, desc="mm")
_s("bottom_shell_layers", "int", "process", "Bottom Shell Layers", "strength", 3, min=0, max=1000)
_s("bottom_shell_thickness", "float", "process", "Bottom Shell Thickness", "strength", 0.0, min=0.0, max=100.0, desc="mm")
_s("sparse_infill_density", "percent", "process", "Sparse Infill Density", "strength", 15.0, min=0.0, max=100.0)
_s("sparse_infill_pattern", "enum", "process", "Sparse Infill Pattern", "strength", "grid", items=INFILL_ITEMS)
_s("top_surface_pattern", "enum", "process", "Top Surface Pattern", "strength", "monotonicline", items=SURFACE_ITEMS)
_s("bottom_surface_pattern", "enum", "process", "Bottom Surface Pattern", "strength", "monotonic", items=SURFACE_ITEMS)
# Speed (mm/s, mm/s^2)
for _k, _l, _d in (
    ("initial_layer_speed", "First Layer Speed", 50),
    ("initial_layer_infill_speed", "First Layer Infill Speed", 105),
    ("outer_wall_speed", "Outer Wall Speed", 200),
    ("inner_wall_speed", "Inner Wall Speed", 300),
    ("sparse_infill_speed", "Sparse Infill Speed", 270),
    ("internal_solid_infill_speed", "Internal Solid Infill Speed", 250),
    ("top_surface_speed", "Top Surface Speed", 200),
    ("travel_speed", "Travel Speed", 500),
):
    _s(_k, "float", "process", _l, "speed", float(_d), min=0.0, max=10000.0, desc="mm/s")
_s("default_acceleration", "float", "process", "Default Acceleration", "speed", 10000.0, min=0.0, max=100000.0, desc="mm/s²")
_s("outer_wall_acceleration", "float", "process", "Outer Wall Acceleration", "speed", 5000.0, min=0.0, max=100000.0, desc="mm/s²")
# Support
_s("enable_support", "bool", "process", "Enable Support", "support", False)
_s("support_type", "enum", "process", "Support Type", "support", "tree(auto)", items=SUPPORT_TYPE_ITEMS)
_s("support_threshold_angle", "int", "process", "Threshold Angle", "support", 30, min=0, max=90, desc="degrees")
_s("support_on_build_plate_only", "bool", "process", "On Build Plate Only", "support", False)
_s("support_top_z_distance", "float", "process", "Top Z Distance", "support", 0.2, min=0.0, max=10.0, desc="mm")
_s("support_bottom_z_distance", "float", "process", "Bottom Z Distance", "support", 0.2, min=0.0, max=10.0, desc="mm")
_s("support_interface_top_layers", "int", "process", "Top Interface Layers", "support", 3, min=0, max=100)
# Others
_s("brim_type", "enum", "process", "Brim Type", "others", "auto_brim", items=BRIM_ITEMS)
_s("brim_width", "float", "process", "Brim Width", "others", 5.0, min=0.0, max=100.0, desc="mm")
_s("skirt_loops", "int", "process", "Skirt Loops", "others", 0, min=0, max=100)
_s("skirt_distance", "float", "process", "Skirt Distance", "others", 2.0, min=0.0, max=100.0, desc="mm")
_s("retraction_length", "float", "machine", "Retraction Length", "others", 0.8, min=0.0, max=100.0, list=True, desc="mm")
_s("retraction_speed", "float", "machine", "Retraction Speed", "others", 30.0, min=0.0, max=1000.0, list=True, desc="mm/s")
_s("z_hop", "float", "machine", "Z Hop", "others", 0.4, min=0.0, max=50.0, list=True, desc="mm")
_s("nozzle_temperature", "int", "filament", "Nozzle Temperature", "others", 220, min=0, max=500, list=True, desc="°C")
_s("nozzle_temperature_initial_layer", "int", "filament", "Nozzle Temp. (First Layer)", "others", 220, min=0, max=500, list=True, desc="°C")
_s("bed_temperature", "int", "filament", "Bed Temperature", "others", 55, min=0, max=200, list=True, virtual="bed", desc="°C (current plate type)")
_s("bed_temperature_initial_layer", "int", "filament", "Bed Temp. (First Layer)", "others", 55, min=0, max=200, list=True, virtual="bed_initial", desc="°C (current plate type)")

SETTINGS_BY_KEY = {s["key"]: s for s in SETTINGS}
GROUPS = [
    ("quality", "Quality"),
    ("strength", "Strength"),
    ("speed", "Speed"),
    ("support", "Support"),
    ("others", "Others"),
]

BED_KEYS = {
    "cool plate": "cool_plate_temp",
    "engineering plate": "eng_plate_temp",
    "high temp plate": "hot_plate_temp",
    "textured pei plate": "textured_plate_temp",
}


def bed_key(bundle, initial=False):
    """Filament key holding the bed temperature for the machine's current plate."""
    plate = str(first(bundle.get("machine", {}).get("curr_bed_type"), "Textured PEI Plate")).strip().lower()
    key = BED_KEYS.get(plate, "textured_plate_temp")
    return key + "_initial_layer" if initial else key


def _real_key(bundle, spec):
    virt = spec.get("virtual")
    if virt == "bed":
        return bed_key(bundle)
    if virt == "bed_initial":
        return bed_key(bundle, initial=True)
    return spec["key"]


def convert_raw(raw, kind, default=None):
    """Bambu raw JSON value (string / one-element list / ``15%``) -> typed Python value."""
    raw = first(raw, None)
    if raw is None or raw == "":
        return default
    try:
        if kind == "bool":
            return str(raw).strip().lower() in ("1", "true", "yes")
        if kind == "int":
            return int(round(float(str(raw).rstrip("%"))))
        if kind in ("float", "percent"):
            return float(str(raw).rstrip("%"))
    except ValueError:
        return default
    return str(raw)


def _fmt_float(v):
    s = ("%.4f" % v).rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def to_raw(value, kind):
    """Typed value -> Bambu string representation."""
    if kind == "bool":
        return "1" if value else "0"
    if kind == "int":
        return str(int(round(value)))
    if kind == "percent":
        return _fmt_float(float(value)) + "%"
    if kind == "float":
        return _fmt_float(float(value))
    return str(value)


def read_spec(bundle, spec):
    """Typed value of ``spec`` taken from a resolved preset bundle."""
    target = bundle.get(spec["file"], {})
    if spec.get("virtual") == "arachne":
        return str(first(target.get("wall_generator"), "classic")) == "arachne"
    raw = target.get(_real_key(bundle, spec))
    return convert_raw(raw, spec["kind"], spec["default"])


def write_spec(bundle, spec, value):
    """Store ``value`` into the bundle, preserving the original list / scalar shape."""
    target = bundle.setdefault(spec["file"], {})
    if spec.get("virtual") == "arachne":
        target["wall_generator"] = "arachne" if value else "classic"
        return
    key = _real_key(bundle, spec)
    old = target.get(key)
    raw = to_raw(value, spec["kind"])
    if isinstance(old, list):
        target[key] = [raw] * max(1, len(old))
    elif old is None and spec.get("list"):
        target[key] = [raw]
    else:
        target[key] = raw


def _same(a, b, kind):
    if kind in ("float", "percent"):
        return abs(float(a) - float(b)) < 1e-4
    return a == b


def apply_overrides(bundle, values, skip=()):
    """Write every UI value that differs from the preset into ``bundle``.

    Unchanged values are left byte-for-byte as in the preset.  Returns a
    ``{key: value}`` dict of the actual overrides.
    """
    changed = {}
    for spec in SETTINGS:
        key = spec["key"]
        if key not in values or key in skip:
            continue
        if spec.get("virtual") == "arachne":
            continue  # wall_generator carries the information
        original = read_spec(bundle, spec)
        if not _same(original, values[key], spec["kind"]):
            write_spec(bundle, spec, values[key])
            changed[key] = values[key]
    return changed


def prepare_for_cli(bundle, machine_name, process_name, filament_name):
    """Make the three presets standalone for ``--load-settings`` / ``--load-filaments``."""
    m, p, f = (dict(bundle[k]) for k in KINDS)
    for d in (m, p, f):
        d.pop("inherits", None)
        # Bambu Studio's CLI (BambuStudio.cpp) takes a machine's "system name" from its own name when
        # from == "system", otherwise from "inherits" (which we flattened away).
        d["from"] = "system"
    m["type"], p["type"], f["type"] = "machine", "process", "filament"
    m["name"], p["name"], f["name"] = machine_name, process_name, filament_name
    m["printer_settings_id"] = machine_name
    p["print_settings_id"] = process_name
    f["filament_settings_id"] = [filament_name]
    # The CLI rejects presets whose compatibility list does not name the machine.
    # The CLI requires process.compatible_printers to CONTAIN the machine's system name (an empty list fails
    # with "printer is not compatible with the process preset", return code -17).
    for d in (p, f):
        d["compatible_printers"] = [machine_name]
        d["compatible_printers_condition"] = ""
    return {"machine": m, "process": p, "filament": f}


def printable_area(machine):
    """((min_x, min_y), (max_x, max_y), height) of the build volume in mm."""
    pts = []
    for item in machine.get("printable_area") or []:
        try:
            x, y = str(item).lower().split("x")
            pts.append((float(x), float(y)))
        except ValueError:
            continue
    if not pts:
        pts = [(0.0, 0.0), (256.0, 256.0)]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    try:
        height = float(first(machine.get("printable_height"), 250))
    except ValueError:
        height = 250.0
    return (min(xs), min(ys)), (max(xs), max(ys)), height
