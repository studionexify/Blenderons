"""Fast G-code parser and 3D-viewport toolpath preview.

The parsing half (``parse_gcode``) has no ``bpy`` dependency and is safe to run
in a worker thread.  The preview half (below the ``Preview`` banner) builds a
GPU batch and draws it from a ``SpaceView3D`` draw handler.
"""

from __future__ import annotations

import math
import re
from array import array

# ---------------------------------------------------------------------------
# Feature table
# ---------------------------------------------------------------------------

FEATURES = [
    # (name, (r, g, b))
    ("Outer wall", (1.00, 0.45, 0.10)),
    ("Inner wall", (1.00, 0.85, 0.20)),
    ("Overhang wall", (0.15, 0.45, 1.00)),
    ("Sparse infill", (0.85, 0.25, 0.25)),
    ("Internal solid infill", (0.65, 0.20, 0.60)),
    ("Top surface", (0.90, 0.20, 0.20)),
    ("Bottom surface", (0.25, 0.55, 0.85)),
    ("Bridge", (0.40, 0.65, 0.80)),
    ("Gap infill", (1.00, 1.00, 1.00)),
    ("Skirt / Brim", (0.30, 0.80, 0.55)),
    ("Support", (0.20, 0.75, 0.20)),
    ("Support interface", (0.45, 0.90, 0.45)),
    ("Prime tower", (0.55, 0.50, 0.30)),
    ("Ironing", (0.95, 0.65, 0.70)),
    ("Custom", (0.60, 0.60, 0.60)),
    ("Other", (0.50, 0.50, 0.50)),
]
FEATURE_ID = {name: i for i, (name, _c) in enumerate(FEATURES)}
CUSTOM, OTHER = FEATURE_ID["Custom"], FEATURE_ID["Other"]
_NON_MODEL = {CUSTOM, OTHER, FEATURE_ID["Prime tower"], FEATURE_ID["Skirt / Brim"]}

_ALIASES = {
    # Bambu Studio / Orca ("; FEATURE: ...")
    "outer wall": "Outer wall", "inner wall": "Inner wall", "overhang wall": "Overhang wall",
    "sparse infill": "Sparse infill", "internal solid infill": "Internal solid infill",
    "top surface": "Top surface", "bottom surface": "Bottom surface", "bridge": "Bridge",
    "gap infill": "Gap infill", "skirt": "Skirt / Brim", "brim": "Skirt / Brim",
    "support": "Support", "support interface": "Support interface",
    "support transition": "Support", "prime tower": "Prime tower", "wipe tower": "Prime tower",
    "ironing": "Ironing", "custom": "Custom",
    # PrusaSlicer / SuperSlicer (";TYPE:...")
    "external perimeter": "Outer wall", "perimeter": "Inner wall", "overhang perimeter": "Overhang wall",
    "internal infill": "Sparse infill", "solid infill": "Internal solid infill",
    "top solid infill": "Top surface", "bridge infill": "Bridge", "gap fill": "Gap infill",
    "skirt/brim": "Skirt / Brim", "support material": "Support",
    "support material interface": "Support interface",
    # Cura
    "wall-outer": "Outer wall", "wall-inner": "Inner wall", "skin": "Top surface", "fill": "Sparse infill",
    "support-interface": "Support interface",
    # seen in real Bambu Studio / Snapmaker Orca output
    "floating vertical shell": "Overhang wall", "internal bridge": "Bridge",
}

_META_KEYS = (
    "total layer number", "total estimated time", "estimated printing time", "total filament length",
    "total filament weight", "total filament cost", "model printing time",
)

_RE_FEATURE = re.compile(r"^;\s*(?:FEATURE|TYPE)\s*:\s*(.+?)\s*$", re.I)
_RE_Z_HEIGHT = re.compile(r"^;\s*Z_HEIGHT\s*:\s*([-\d.]+)", re.I)
_RE_LAYER_NUM = re.compile(r"^;\s*LAYER\s*:\s*(-?\d+)\s*$", re.I)
_RE_META = re.compile(r"^;\s*([A-Za-z][A-Za-z \[\]()]*?)\s*[:=]\s*(.+?)\s*$")


def normalize_feature(text):
    return FEATURE_ID.get(_ALIASES.get(text.strip().lower(), ""), OTHER)


class ToolPath:
    """Flat segment arrays; ``pts`` holds x0,y0,z0,x1,y1,z1 per segment (mm)."""

    def __init__(self):
        self.pts = array("f")
        self.layer = array("i")
        self.feat = array("b")
        self.kind = array("b")  # 1 = extrusion, 0 = travel
        self.speed = array("f")  # mm/s
        self.layer_z = []
        self.n_layers = 0
        self.bbox = None  # extrusion bbox (min_x, min_y, min_z, max_x, max_y, max_z)
        self.model_bbox = None  # same, but model features only (no purge line / prime tower / skirt)
        self.meta = {}
        self.feature_counts = [0] * len(FEATURES)

    def __len__(self):
        return len(self.layer)


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def parse_gcode(source, progress=None, arc_tolerance=0.05):
    """Parse G-code into a :class:`ToolPath`.

    ``source``: path string or iterable of lines.  ``progress(fraction)`` is called
    occasionally when ``source`` is a path.  Handles G0/G1/G2/G3, G90/G91, M82/M83
    and G92.  A move counts as extrusion only when E advances while XY moves.
    """
    tp = ToolPath()
    total = 0
    fh = None
    if isinstance(source, str):
        import os

        total = os.path.getsize(source) or 1
        fh = open(source, "r", encoding="utf-8", errors="replace")
        lines = fh
    else:
        lines = source

    pts, lay_a, feat_a, kind_a, spd_a = tp.pts, tp.layer, tp.feat, tp.kind, tp.speed
    counts = tp.feature_counts
    layer_z = {}
    x = y = z = e = 0.0
    feed = 1800.0
    abs_xyz = True
    abs_e = True
    layer = -1
    feat = CUSTOM
    bmin = [math.inf] * 3
    bmax = [-math.inf] * 3
    mmin = [math.inf] * 3
    mmax = [-math.inf] * 3
    max_layer = 0
    read = 0

    def emit(x0, y0, z0, x1, y1, z1, extruding):
        cl = layer if layer > 0 else 0
        pts.extend((x0, y0, z0, x1, y1, z1))
        lay_a.append(cl)
        feat_a.append(feat if extruding else CUSTOM)
        kind_a.append(1 if extruding else 0)
        spd_a.append(feed / 60.0)
        if extruding:
            counts[feat] += 1
            if cl not in layer_z:
                layer_z[cl] = z1
            model = feat not in _NON_MODEL
            for pt in ((x0, y0, z0), (x1, y1, z1)):
                for i, v in enumerate(pt):
                    if v < bmin[i]:
                        bmin[i] = v
                    if v > bmax[i]:
                        bmax[i] = v
                    if model:
                        if v < mmin[i]:
                            mmin[i] = v
                        if v > mmax[i]:
                            mmax[i] = v

    try:
        for lineno, raw in enumerate(lines):
            if fh is not None:
                read += len(raw)
                if progress and (lineno & 0xFFFF) == 0xFFFF:
                    progress(min(1.0, read / total))
            line = raw.strip()
            if not line:
                continue
            c0 = line[0]
            if c0 == ";":
                m = _RE_FEATURE.match(line)
                if m:
                    feat = normalize_feature(m.group(1))
                    continue
                up = line[1:].strip().upper()
                if up in ("CHANGE_LAYER", "LAYER_CHANGE"):
                    layer += 1
                    if layer > max_layer:
                        max_layer = layer
                    continue
                m = _RE_LAYER_NUM.match(line)
                if m:
                    layer = int(m.group(1))
                    max_layer = max(max_layer, layer)
                    continue
                low = line.lower()
                for key in _META_KEYS:
                    if key in low:
                        mm = _RE_META.match(line)
                        if mm:
                            tp.meta[mm.group(1).strip().lower()] = mm.group(2)
                        break
                continue
            if c0 != "G" and c0 != "M":
                continue
            i = line.find(";")
            if i >= 0:
                line = line[:i]
            parts = line.split()
            cmd = parts[0]
            if cmd == "G1" or cmd == "G0":
                nx, ny, nz, ne = x, y, z, None
                for p in parts[1:]:
                    ch = p[0]
                    try:
                        v = float(p[1:])
                    except ValueError:
                        continue
                    if ch == "X":
                        nx = v if abs_xyz else x + v
                    elif ch == "Y":
                        ny = v if abs_xyz else y + v
                    elif ch == "Z":
                        nz = v if abs_xyz else z + v
                    elif ch == "E":
                        ne = v
                    elif ch == "F":
                        feed = v
                de = 0.0
                if ne is not None:
                    if abs_e:
                        de = ne - e
                        e = ne
                    else:
                        de = ne
                        e += ne
                if nx != x or ny != y or nz != z:
                    xy_moved = nx != x or ny != y
                    emit(x, y, z, nx, ny, nz, de > 1e-9 and xy_moved)
                    x, y, z = nx, ny, nz
            elif cmd == "G2" or cmd == "G3":
                nx, ny, nz, ne = x, y, z, None
                ci = cj = 0.0
                for p in parts[1:]:
                    ch = p[0]
                    try:
                        v = float(p[1:])
                    except ValueError:
                        continue
                    if ch == "X":
                        nx = v if abs_xyz else x + v
                    elif ch == "Y":
                        ny = v if abs_xyz else y + v
                    elif ch == "Z":
                        nz = v if abs_xyz else z + v
                    elif ch == "E":
                        ne = v
                    elif ch == "I":
                        ci = v
                    elif ch == "J":
                        cj = v
                    elif ch == "F":
                        feed = v
                de = 0.0
                if ne is not None:
                    if abs_e:
                        de = ne - e
                        e = ne
                    else:
                        de = ne
                        e += ne
                extruding = de > 1e-9
                cx, cy = x + ci, y + cj
                r = math.hypot(ci, cj)
                if r < 1e-9:
                    emit(x, y, z, nx, ny, nz, extruding)
                else:
                    a0 = math.atan2(y - cy, x - cx)
                    a1 = math.atan2(ny - cy, nx - cx)
                    da = a1 - a0
                    if cmd == "G2":  # clockwise
                        if da >= -1e-9:
                            da -= 2 * math.pi
                    else:
                        if da <= 1e-9:
                            da += 2 * math.pi
                    step = 2 * math.acos(max(0.0, 1.0 - arc_tolerance / r)) if r > arc_tolerance else math.pi / 4
                    n = max(1, min(720, int(math.ceil(abs(da) / max(step, 1e-3)))))
                    px, py, pz = x, y, z
                    for k in range(1, n + 1):
                        t = k / n
                        if k == n:
                            qx, qy, qz = nx, ny, nz
                        else:
                            a = a0 + da * t
                            qx, qy, qz = cx + r * math.cos(a), cy + r * math.sin(a), z + (nz - z) * t
                        emit(px, py, pz, qx, qy, qz, extruding)
                        px, py, pz = qx, qy, qz
                x, y, z = nx, ny, nz
            elif cmd == "G90":
                abs_xyz = True
            elif cmd == "G91":
                abs_xyz = False
            elif cmd == "M82":
                abs_e = True
            elif cmd == "M83":
                abs_e = False
            elif cmd == "G92":
                for p in parts[1:]:
                    try:
                        v = float(p[1:])
                    except ValueError:
                        continue
                    ch = p[0]
                    if ch == "E":
                        e = v
                    elif ch == "X":
                        x = v
                    elif ch == "Y":
                        y = v
                    elif ch == "Z":
                        z = v
    finally:
        if fh is not None:
            fh.close()

    tp.n_layers = (max(lay_a) + 1) if len(lay_a) else 0
    tp.layer_z = [layer_z.get(i, 0.0) for i in range(tp.n_layers)]
    if bmin[0] != math.inf:
        tp.bbox = tuple(bmin) + tuple(bmax)
    if mmin[0] != math.inf:
        tp.model_bbox = tuple(mmin) + tuple(mmax)
    if progress:
        progress(1.0)
    return tp


# ===========================================================================
# Preview (Blender viewport) -------------------------------------------------
# ===========================================================================

try:  # pragma: no cover - only available inside Blender
    import bpy
    import gpu
    from gpu_extras.batch import batch_for_shader
except ImportError:  # unit tests / headless Python
    bpy = gpu = batch_for_shader = None

COLOR_MODES = [
    ("FEATURE", "Feature", "Colour by feature type"),
    ("SPEED", "Speed", "Colour by commanded feed rate"),
    ("LAYER", "Layer", "Colour by layer index"),
]

_state = {
    "tp": None, "arrays": None, "factor": 1.0, "offset": (0.0, 0.0, 0.0),
    "batch": None, "shader": None, "handle": None, "polyline": True, "stats": {},
}
_suspend = [0]


class suspend_rebuild:
    """Context manager: skip preview rebuilds while the UI props are set in bulk."""

    def __enter__(self):
        _suspend[0] += 1

    def __exit__(self, *exc):
        _suspend[0] -= 1


def has_toolpath():
    return _state["tp"] is not None


def toolpath():
    return _state["tp"]


def present_feature_ids():
    tp = _state["tp"]
    if not tp:
        return []
    return [i for i, n in enumerate(tp.feature_counts) if n]


def compute_alignment(tp, bbox_bu, mm_to_bu):
    """Offset (BU) mapping G-code mm coords onto the selection's world bbox.

    The slicer places the model on the plate, so XY centre and min-Z are matched.
    """
    bb = tp.model_bbox or tp.bbox
    if not bb or not bbox_bu:
        return (0.0, 0.0, 0.0)
    gx = (bb[0] + bb[3]) * 0.5 * mm_to_bu
    gy = (bb[1] + bb[4]) * 0.5 * mm_to_bu
    gz = bb[2] * mm_to_bu
    (bx0, by0, bz0), (bx1, by1, _bz1) = bbox_bu
    return ((bx0 + bx1) * 0.5 - gx, (by0 + by1) * 0.5 - gy, bz0 - gz)


def build_vertices(arrays, factor, offset, layer_min, layer_max, feature_visible, show_travel, color_mode,
                   feature_colors=None):
    """Return ``(positions[2N,3] f32, colors[2N,4] f32)`` for the visible segments."""
    import numpy as np

    pts, layer, feat, kind, speed = arrays
    feature_colors = feature_colors or [c for _n, c in FEATURES]
    pal = np.array([c + (1.0,) for c in feature_colors], dtype=np.float32)
    vis = np.asarray(feature_visible, dtype=bool)
    ext = kind == 1
    mask = (layer >= layer_min) & (layer <= layer_max) & ((ext & vis[feat]) | (~ext & bool(show_travel)))
    sel = np.nonzero(mask)[0]
    if sel.size == 0:
        return np.zeros((0, 3), np.float32), np.zeros((0, 4), np.float32)
    seg = pts.reshape(-1, 6)[sel]
    pos = seg.reshape(-1, 3) * np.float32(factor) + np.asarray(offset, dtype=np.float32)

    if color_mode == "SPEED":
        s = speed[sel]
        hi = max(float(speed[ext].max()) if ext.any() else 1.0, 1.0)
        lo = float(speed[ext].min()) if ext.any() else 0.0
        col = _ramp(np.clip((s - lo) / max(hi - lo, 1e-6), 0.0, 1.0))
    elif color_mode == "LAYER":
        n = max(int(layer.max()), 1)
        col = _ramp(layer[sel].astype(np.float32) / n)
    else:
        col = pal[feat[sel]].copy()
    col[~ext[sel]] = (0.45, 0.55, 0.70, 0.35)  # travel moves
    return np.ascontiguousarray(pos, dtype=np.float32), np.ascontiguousarray(np.repeat(col, 2, axis=0), dtype=np.float32)


def _ramp(t):
    """Blue -> cyan -> green -> yellow -> red."""
    import numpy as np

    t = np.asarray(t, dtype=np.float32)
    r = np.clip(4 * t - 2, 0, 1)
    g = np.clip(np.minimum(4 * t, 4 - 4 * t), 0, 1)
    b = np.clip(2 - 4 * t, 0, 1)
    return np.stack([r, g, b, np.ones_like(t)], axis=1).astype(np.float32)


def tag_redraw():
    _tag_redraw()


def selection_bbox_bu(objects):
    """World bbox (min, max) in Blender units of MESH objects, from their bound boxes."""
    from mathutils import Vector

    lo = [math.inf] * 3
    hi = [-math.inf] * 3
    for ob in objects:
        if ob.type != "MESH":
            continue
        mw = ob.matrix_world
        for c in ob.bound_box:
            p = mw @ Vector(c)
            for i in range(3):
                lo[i] = min(lo[i], p[i])
                hi[i] = max(hi[i], p[i])
    return None if lo[0] == math.inf else (tuple(lo), tuple(hi))


def volume_check(bb, area, height, mm_per_bu, keep):
    """Return (fits, size_mm, overshoot_mm).  ``area`` = (x0,y0,x1,y1) mm; bed centre = world origin when ``keep``."""
    (lx, ly, lz), (hx, hy, hz) = bb
    size = ((hx - lx) * mm_per_bu, (hy - ly) * mm_per_bu, (hz - lz) * mm_per_bu)
    w, d = area[2] - area[0], area[3] - area[1]
    over = max(size[0] - w, size[1] - d, size[2] - height, 0.0)
    if keep:
        cx, cy = (area[0] + area[2]) / 2, (area[1] + area[3]) / 2
        x_lo, x_hi = lx * mm_per_bu + cx, hx * mm_per_bu + cx
        y_lo, y_hi = ly * mm_per_bu + cy, hy * mm_per_bu + cy
        over = max(over, area[0] - x_lo, x_hi - area[2], area[1] - y_lo, y_hi - area[3], -lz * mm_per_bu,
                   hz * mm_per_bu - height)
    return over <= 1e-6, size, max(over, 0.0)


def _box_lines(lo, hi):
    x0, y0, z0 = lo
    x1, y1, z1 = hi
    c = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    e = [(0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6), (6, 7), (7, 4), (0, 4), (1, 5), (2, 6), (3, 7)]
    return [c[i] for pair in e for i in pair]


def _draw_volume():  # pragma: no cover - needs a GL context
    ctx = bpy.context
    s = getattr(ctx.scene, "bambu", None)
    if s is None or not s.show_volume:
        return
    us = ctx.scene.unit_settings
    mm_per_bu = 1.0 if (s.unit_mode == "MM" or us.system == "NONE") else us.scale_length * 1000.0
    k = 1.0 / mm_per_bu
    keep = s.placement == "KEEP"
    a = s.bed_area
    bb = selection_bbox_bu(ctx.selected_objects)
    boxes = []
    if keep or bb is None:
        cx, cy = (a[0] + a[2]) / 2, (a[1] + a[3]) / 2
        ox, oy = -cx, -cy  # plate coordinate -> world: shift so plate centre is the origin
    else:
        ox = oy = 0.0
    fits = True
    if bb:
        fits, _size, _over = volume_check(bb, a, s.bed_height, mm_per_bu, keep)
    if keep or bb is None:
        lo = ((a[0] + ox) * k, (a[1] + oy) * k, 0.0)
        hi = ((a[2] + ox) * k, (a[3] + oy) * k, s.bed_height * k)
    else:  # centre mode: show a volume-sized box around the selection footprint
        mx, my = (bb[0][0] + bb[1][0]) / 2, (bb[0][1] + bb[1][1]) / 2
        w, d = (a[2] - a[0]) * k, (a[3] - a[1]) * k
        lo = (mx - w / 2, my - d / 2, bb[0][2])
        hi = (mx + w / 2, my + d / 2, bb[0][2] + s.bed_height * k)
    boxes.append((_box_lines(lo, hi), (0.95, 0.75, 0.2, 0.9) if fits else (1.0, 0.25, 0.2, 0.95)))
    if bb:
        boxes.append((_box_lines(*bb), (0.2, 0.9, 0.4, 1.0) if fits else (1.0, 0.1, 0.1, 1.0)))
    try:
        sh = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
        poly = True
    except Exception:
        sh = gpu.shader.from_builtin("UNIFORM_COLOR")
        poly = False
    region = ctx.region
    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("NONE")
    sh.bind()
    for pts, col in boxes:
        batch = batch_for_shader(sh, "LINES", {"pos": pts})
        if poly:
            sh.uniform_float("viewportSize", (region.width, region.height))
            sh.uniform_float("lineWidth", 2.0)
        else:
            gpu.state.line_width_set(2.0)
        sh.uniform_float("color", col)
        batch.draw(sh)
    gpu.state.blend_set("NONE")


def register_handler():
    if bpy is not None and _state["handle"] is None:
        _state["handle"] = bpy.types.SpaceView3D.draw_handler_add(_draw, (), "WINDOW", "POST_VIEW")
    if bpy is not None and _state.get("vol_handle") is None:
        _state["vol_handle"] = bpy.types.SpaceView3D.draw_handler_add(_draw_volume, (), "WINDOW", "POST_VIEW")


def _tag_redraw():
    if not bpy or not bpy.context.window_manager:
        return
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def set_toolpath(tp, mm_to_bu, offset):
    """Install a parsed toolpath (main thread only; builds the GPU batch)."""
    import numpy as np

    _state["tp"] = tp
    _state["arrays"] = (
        np.frombuffer(tp.pts, dtype=np.float32) if len(tp) else np.zeros(0, np.float32),
        np.frombuffer(tp.layer, dtype=np.int32) if len(tp) else np.zeros(0, np.int32),
        np.frombuffer(tp.feat, dtype=np.int8) if len(tp) else np.zeros(0, np.int8),
        np.frombuffer(tp.kind, dtype=np.int8) if len(tp) else np.zeros(0, np.int8),
        np.frombuffer(tp.speed, dtype=np.float32) if len(tp) else np.zeros(0, np.float32),
    )
    _state["factor"] = mm_to_bu
    _state["offset"] = offset
    register_handler()
    rebuild()


def clear():
    _state.update(tp=None, arrays=None, batch=None)
    _tag_redraw()


def rebuild():
    """Re-create the batch from the scene's preview settings."""
    if _suspend[0] or not _state["tp"] or bpy is None:
        return
    ps = getattr(bpy.context.scene, "bambu_preview", None)
    if ps is None:
        return
    tp = _state["tp"]
    visible = [bool(getattr(ps, "show_feat_%d" % i)) for i in range(len(FEATURES))]
    pos, col = build_vertices(
        _state["arrays"], _state["factor"], _state["offset"],
        ps.layer_min, ps.layer_max, visible, ps.show_travel, ps.color_mode,
    )
    n_seg = len(pos) // 2
    _state["stats"] = {"segments": n_seg, "total": len(tp)}
    if n_seg == 0:
        _state["batch"] = None
    else:
        if _state["shader"] is None:
            try:
                _state["shader"] = gpu.shader.from_builtin("POLYLINE_FLAT_COLOR")
                _state["polyline"] = True
            except Exception:
                _state["shader"] = gpu.shader.from_builtin("FLAT_COLOR")
                _state["polyline"] = False
        _state["batch"] = batch_for_shader(_state["shader"], "LINES", {"pos": pos, "color": col})
    _tag_redraw()


def _draw():  # pragma: no cover - needs a GL context
    batch, shader = _state["batch"], _state["shader"]
    ps = getattr(bpy.context.scene, "bambu_preview", None)
    if batch is None or shader is None or ps is None or not ps.show:
        return
    region = bpy.context.region
    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("LESS_EQUAL")
    shader.bind()
    if _state["polyline"]:
        shader.uniform_float("viewportSize", (region.width, region.height))
        shader.uniform_float("lineWidth", ps.line_width)
    else:
        gpu.state.line_width_set(ps.line_width)
    batch.draw(shader)
    gpu.state.depth_test_set("NONE")
    gpu.state.blend_set("NONE")


def unregister_handler():
    if bpy is not None and _state["handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_state["handle"], "WINDOW")
        _state["handle"] = None
    if bpy is not None and _state.get("vol_handle") is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_state["vol_handle"], "WINDOW")
        _state["vol_handle"] = None
    _state.update(tp=None, arrays=None, batch=None, shader=None)
