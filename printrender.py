"""Print Render: product renders of 3D-printed parts with Cycles.

Imports coloured 3MF files (Modeller, NexSpiro, Bambu, Orca, Prusa), gives every filament colour a printed-plastic
material with real layer lines (a shader, so the mesh stays as printed), builds a grey studio sweep with soft
lighting and renders several views plus a contact sheet. Works from the N-panel or headless
(tools/print_render_cli.py).

Layer lines follow the object's local Z (the build direction of a 3MF), in millimetres, and fade out once a layer
is smaller than about a pixel, so zoomed-out shots stay clean while close-ups show every line.
"""
import math
import os

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup
from bpy_extras.io_utils import ImportHelper
from mathutils import Vector

from . import threemf

STUDIO = "PR Studio"
GROUP = "PR Print Lines"
FINISHES = {  # Principled values per filament finish
    "MATTE": dict(rough=0.55, metal=0.0, coat=0.0, sss=0.04),
    "SATIN": dict(rough=0.38, metal=0.0, coat=0.12, sss=0.04),
    "SILK": dict(rough=0.25, metal=0.35, coat=0.3, sss=0.0),
    "PETG": dict(rough=0.14, metal=0.0, coat=0.3, sss=0.12),
}
VIEWS = {  # azimuth from the front (-Y) towards +X, elevation, distance factor
    "hero": (32, 26, 1.0),
    "front": (0, 8, 1.0),
    "side": (90, 10, 1.0),
    "top": (0, 84, 1.0),
    "back": (150, 24, 1.0),
    "detail": (32, 22, 0.3),
}
ASPECTS = {"1:1": 1.0, "4:3": 4 / 3, "4:5": 0.8, "16:9": 16 / 9}
# (max samples, adaptive noise threshold): OIDN cleans the rest, adaptive sampling stops converged pixels early
QUALITY = {
    "DRAFT": ("Draft", "Quick check of framing and colour", 16, 0.1),
    "WEB": ("Web", "Clean images for model sites and shops", 64, 0.04),
    "FINAL": ("Final", "Cleanest result, slowest", 160, 0.02),
    "CUSTOM": ("Custom", "Set samples, noise and denoising yourself", 0, 0),
}
SIZES = {  # long edge in pixels
    "XS": ("Tiny 640 px", "Thumbnails, quick tests", 640),
    "S": ("Small 1080 px", "Social posts, Patreon post images", 1080),
    "M": ("Web 1600 px", "MakerWorld, Printables, Thangs, Cult3D, Patreon", 1600),
    "L": ("Etsy 2700 px", "2000 px on the short side at 4:3, for Etsy zoom", 2700),
    "XL": ("Huge 4000 px", "Banners, print, heavy cropping", 4000),
    "CUSTOM": ("Custom", "Use the Long Edge value", 0),
}


class Defaults:
    """Settings for headless runs (same names as the scene's PrintRenderSettings)."""
    layer_height = 0.2
    line_width = 0.42
    line_strength = 1.0
    finish = "MATTE"
    quality = "WEB"
    samples = 64
    noise = 0.04
    denoise = True
    size = "M"
    long_edge = 1600
    aspect = "4:3"
    lens = 70.0
    backdrop = (0.74, 0.74, 0.73)
    view_hero = view_front = view_side = view_top = view_detail = True
    view_back = False
    output_dir = "//renders/"


# ---------------------------------------------------------------- helpers
def srgb_to_linear(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def linear_to_srgb(c):
    c = min(max(c, 0.0), 1.0)
    return c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def hex_to_linear(h):
    h = h.lstrip("#")
    return tuple(srgb_to_linear(int(h[i:i + 2], 16) / 255) for i in (0, 2, 4))


def bu_per_mm(scene):
    """Blender units per millimetre."""
    return 0.001 / (scene.unit_settings.scale_length or 1.0)


def products(scene):
    """Objects that get rendered: marked prints, else every visible mesh outside the studio."""
    studio = bpy.data.collections.get(STUDIO)
    meshes = [o for o in scene.objects if o.type == "MESH" and o.visible_get() and not (studio and o.name in studio.objects)]
    marked = [o for o in meshes if o.get("pr_print")]
    return marked or meshes


def bounds(objs):
    bpy.context.view_layer.update()  # matrix_world is stale right after moving objects
    lo, hi = Vector((1e30,) * 3), Vector((-1e30,) * 3)
    for o in objs:
        for c in o.bound_box:
            p = o.matrix_world @ Vector(c)
            lo = Vector(map(min, lo, p))
            hi = Vector(map(max, hi, p))
    if lo.x > hi.x:
        lo, hi = Vector((-0.05, -0.05, 0)), Vector((0.05, 0.05, 0.1))
    return lo, hi


def mark(obj, scene):
    """Remember how object-space units map to millimetres (the layer-line shader reads it)."""
    s = obj.matrix_world.to_scale()
    obj["pr_print"] = 1
    obj["pr_mm"] = (abs(s.x) + abs(s.y) + abs(s.z)) / 3 / bu_per_mm(scene)


# ---------------------------------------------------------------- shader
class _Nodes:
    def __init__(self, tree):
        self.t = tree

    def new(self, kind, **kw):
        n = self.t.nodes.new(kind)
        for k, v in kw.items():
            setattr(n, k, v)
        return n

    def feed(self, sock, v):
        if isinstance(v, (int, float)):
            sock.default_value = v
        else:
            self.t.links.new(v, sock)

    def math(self, op, a, b=0.0, c=0.0):
        n = self.new("ShaderNodeMath", operation=op)
        for i, v in enumerate((a, b, c)):
            self.feed(n.inputs[i], v)
        return n.outputs[0]

    def remap(self, v, a, b, x, y):
        n = self.new("ShaderNodeMapRange", interpolation_type="SMOOTHSTEP", clamp=True)
        for name, val in (("Value", v), ("From Min", a), ("From Max", b), ("To Min", x), ("To Max", y)):
            self.feed(n.inputs[name], val)
        return n.outputs["Result"]

    def bead(self, phase):
        """Rounded extrusion profile: 1 at the middle of a line, 0 in the groove between two lines."""
        x = self.math("MULTIPLY_ADD", self.math("FRACT", phase), 2.0, -1.0)
        return self.math("SQRT", self.math("MAXIMUM", self.math("SUBTRACT", 1.0, self.math("MULTIPLY", x, x)), 0.0))


def print_lines_group():
    """Height of the printed surface (0..1): layer beads on walls, 45° top-surface lines on top faces."""
    ng = bpy.data.node_groups.get(GROUP)
    if ng:
        return ng
    ng = bpy.data.node_groups.new(GROUP, "ShaderNodeTree")
    for name in ("Layer Height", "Line Width", "Strength"):
        ng.interface.new_socket(name, in_out="INPUT", socket_type="NodeSocketFloat")
    ng.interface.new_socket("Height", in_out="OUTPUT", socket_type="NodeSocketFloat")
    N = _Nodes(ng)
    gi, go = N.new("NodeGroupInput"), N.new("NodeGroupOutput")
    layer, width, strength = gi.outputs["Layer Height"], gi.outputs["Line Width"], gi.outputs["Strength"]

    mm = N.new("ShaderNodeAttribute", attribute_type="OBJECT", attribute_name="pr_mm").outputs["Fac"]
    p = N.new("ShaderNodeVectorMath", operation="SCALE")
    N.feed(p.inputs[0], N.new("ShaderNodeTexCoord").outputs["Object"])
    N.feed(p.inputs["Scale"], mm)
    xyz = N.new("ShaderNodeSeparateXYZ")
    N.feed(xyz.inputs[0], p.outputs[0])
    wobble = N.new("ShaderNodeTexNoise")  # slow drift so lines are not machine-perfect
    N.feed(wobble.inputs["Vector"], p.outputs[0])
    wobble.inputs["Scale"].default_value = 0.4
    drift = N.math("SUBTRACT", wobble.outputs["Fac"], 0.5)

    # walls: one bead per layer, each layer a little different
    t = N.math("DIVIDE", xyz.outputs["Z"], layer)
    jitter = N.new("ShaderNodeTexWhiteNoise", noise_dimensions="1D")
    N.feed(jitter.inputs["W"], N.math("FLOOR", t))
    amp = N.math("MULTIPLY_ADD", jitter.outputs["Value"], 0.5, 0.75)
    wall = N.math("MULTIPLY", N.bead(N.math("MULTIPLY_ADD", drift, 0.12, t)), amp)

    # top faces: monotonic lines at 45°
    u = N.math("DIVIDE", N.math("MULTIPLY", N.math("ADD", xyz.outputs["X"], xyz.outputs["Y"]), 0.7071), width)
    top = N.math("MULTIPLY", N.bead(N.math("MULTIPLY_ADD", drift, 0.3, u)), 0.6)

    nrm = N.new("ShaderNodeVectorTransform", vector_type="NORMAL", convert_from="WORLD", convert_to="OBJECT")
    N.feed(nrm.inputs[0], N.new("ShaderNodeNewGeometry").outputs["Normal"])
    nz = N.new("ShaderNodeSeparateXYZ")
    N.feed(nz.inputs[0], nrm.outputs[0])
    wall_mask = N.remap(N.math("ABSOLUTE", nz.outputs["Z"]), 0.75, 0.97, 1.0, 0.0)
    top_mask = N.remap(nz.outputs["Z"], 0.9, 0.99, 0.0, 1.0)  # bottom faces stay smooth (bed side)

    # fade once a layer is smaller than about a pixel: pr_px_mm = mm covered by one pixel per unit of distance
    px = N.new("ShaderNodeAttribute", attribute_type="VIEW_LAYER", attribute_name="pr_px_mm").outputs["Fac"]
    foot = N.math("MULTIPLY", N.new("ShaderNodeCameraData").outputs["View Distance"], px)
    fade = N.remap(foot, N.math("MULTIPLY", layer, 0.5), N.math("MULTIPLY", layer, 1.5), 1.0, 0.0)

    h = N.math("ADD", N.math("MULTIPLY", wall, wall_mask), N.math("MULTIPLY", top, top_mask))
    N.feed(go.inputs["Height"], N.math("MULTIPLY", N.math("MULTIPLY", h, fade), strength))
    return ng


def print_material(color, settings, scene, name=None):
    """Printed-plastic material for a linear RGB colour (reused per colour and finish)."""
    hexname = "#%02X%02X%02X" % tuple(round(255 * linear_to_srgb(c)) for c in color)
    name = name or "PR %s" % hexname
    m = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    m["pr_color"] = list(color)
    m.diffuse_color = (*color, 1.0)
    m.use_nodes = True
    nt = m.node_tree
    if not nt.nodes.get("PR BSDF"):
        nt.nodes.clear()
        N = _Nodes(nt)
        out = N.new("ShaderNodeOutputMaterial")
        bsdf = N.new("ShaderNodeBsdfPrincipled", name="PR BSDF")
        grp = N.new("ShaderNodeGroup", name="PR Lines")
        grp.node_tree = print_lines_group()
        bevel = N.new("ShaderNodeBevel", name="PR Bevel")
        bump = N.new("ShaderNodeBump", name="PR Bump")
        N.feed(bump.inputs["Height"], grp.outputs["Height"])
        N.feed(bump.inputs["Normal"], bevel.outputs["Normal"])
        N.feed(bsdf.inputs["Normal"], bump.outputs["Normal"])
        N.feed(out.inputs["Surface"], bsdf.outputs["BSDF"])
        for i, n in enumerate((grp, bevel, bump, bsdf, out)):
            n.location = (i * 240 - 600, 0)
    sync_material(m, settings, scene)
    return m


def sync_material(m, settings, scene):
    nt = m.node_tree
    bsdf, grp = nt.nodes["PR BSDF"], nt.nodes["PR Lines"]
    f = FINISHES[settings.finish]
    color = m.get("pr_color", (0.8, 0.8, 0.8))
    mm = bu_per_mm(scene)
    bsdf.inputs["Base Color"].default_value = (*color, 1.0)
    bsdf.inputs["Roughness"].default_value = f["rough"]
    bsdf.inputs["Metallic"].default_value = f["metal"]
    bsdf.inputs["IOR"].default_value = 1.46
    bsdf.inputs["Coat Weight"].default_value = f["coat"]
    bsdf.inputs["Coat Roughness"].default_value = 0.2
    bsdf.inputs["Subsurface Weight"].default_value = f["sss"]
    bsdf.inputs["Subsurface Radius"].default_value = (1.0, 0.6, 0.4)
    bsdf.inputs["Subsurface Scale"].default_value = 1.0 * mm
    grp.inputs["Layer Height"].default_value = settings.layer_height
    grp.inputs["Line Width"].default_value = settings.line_width
    grp.inputs["Strength"].default_value = settings.line_strength
    nt.nodes["PR Bevel"].inputs["Radius"].default_value = 0.3 * mm  # printed edges are never razor sharp
    nt.nodes["PR Bevel"].samples = 4  # 0.3 mm round-over: 4 rays are indistinguishable from 8
    bsdf.subsurface_method = "BURLEY"  # the faint plastic glow, far cheaper than random walk on CPU
    nt.nodes["PR Bump"].inputs["Distance"].default_value = settings.layer_height * 0.9 * mm


def sync_all(settings, scene):
    for m in bpy.data.materials:
        if m.get("pr_color") is not None and m.node_tree and m.node_tree.nodes.get("PR BSDF"):
            sync_material(m, settings, scene)
    for o in products(scene):
        if o.get("pr_print"):
            mark(o, scene)


# ---------------------------------------------------------------- import
def import_3mf(path, settings, scene, collection=None):
    """Adds one object per printable 3MF item, one material slot per filament colour; returns the objects."""
    import numpy as np

    data = threemf.read_3mf(path)
    colors = data["colors"] or ["#D8D8D8"]
    col = collection or scene.collection
    mm = bu_per_mm(scene)
    made = []
    for o in data["objects"]:
        p = np.asarray(o["soup"], dtype=np.float64).reshape(-1, 3)
        key, inv = np.unique(np.round(p * 1e4).astype(np.int64), axis=0, return_inverse=True)
        faces = inv.reshape(-1, 3)
        n = len(faces)
        if o["slots"]:
            fil = np.asarray([s - 1 if s else (o["filament"] or 0) for s in o["slots"]], dtype=np.int64)
        else:
            fil = np.full(n, o["filament"] or 0, dtype=np.int64)
        keep = (faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])
        faces, fil = faces[keep], fil[keep]
        used = sorted(set(fil.tolist()))
        me = bpy.data.meshes.new(o["name"])
        me.from_pydata((key / 1e4 * mm).tolist(), [], faces.tolist())
        me.validate()
        for k in used:
            me.materials.append(print_material(hex_to_linear(colors[k % len(colors)]), settings, scene))
        slot = {k: i for i, k in enumerate(used)}
        me.polygons.foreach_set("material_index", np.asarray([slot[k] for k in fil.tolist()], dtype=np.int32))
        me.shade_smooth()
        me.set_sharp_from_angle(angle=math.radians(30))
        ob = bpy.data.objects.new(o["name"], me)
        col.objects.link(ob)
        made.append(ob)
    # sit the set on the floor, centred
    lo, hi = bounds(made)
    for ob in made:
        ob.location = (-(lo.x + hi.x) / 2, -(lo.y + hi.y) / 2, -lo.z)
        mark(ob, scene)
    return made


def apply_print_material(objs, settings, scene):
    """Swap every material on the objects for the printed one in the same colour."""
    for ob in objs:
        if ob.type != "MESH":
            continue
        if not ob.material_slots:
            ob.data.materials.append(None)
        for s in ob.material_slots:
            col = (0.8, 0.8, 0.8)
            m = s.material
            if m is not None:
                if m.get("pr_color") is not None:
                    col = tuple(m["pr_color"])
                elif m.use_nodes and m.node_tree and m.node_tree.nodes.get("Principled BSDF"):
                    col = tuple(m.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value)[:3]
                else:
                    col = tuple(m.diffuse_color)[:3]
            s.material = print_material(col, settings, scene)
        mark(ob, scene)


# ---------------------------------------------------------------- studio
def _studio_collection(scene):
    c = bpy.data.collections.get(STUDIO)
    if c is None:
        c = bpy.data.collections.new(STUDIO)
    if c.name not in scene.collection.children:
        scene.collection.children.link(c)
    for o in list(c.objects):  # rebuild from scratch each time
        data = o.data
        bpy.data.objects.remove(o)
        if data is not None and data.users == 0:
            bpy.data.batch_remove([data])  # one call frees it from whichever collection it lives in
    return c


def _sweep(span, color, scene):
    """Seamless backdrop: floor in front, quarter-circle cove at the back (+Y), wall up."""
    w, front, back, r, wall = span * 40, span * 18, span * 2.5, span * 2.0, span * 25
    prof = [(-front, 0.0), (back, 0.0)]
    for i in range(1, 17):
        a = i / 16 * math.pi / 2
        prof.append((back + math.sin(a) * r, r - math.cos(a) * r))
    prof.append((back + r, r + wall))
    verts, faces = [], []
    for i, (y, z) in enumerate(prof):
        verts += [(-w / 2, y, z), (w / 2, y, z)]
        if i:
            a = (i - 1) * 2
            faces.append((a, a + 1, a + 3, a + 2))
    me = bpy.data.meshes.new("PR Backdrop")
    me.from_pydata(verts, [], faces)
    me.shade_smooth()
    m = bpy.data.materials.get("PR Backdrop") or bpy.data.materials.new("PR Backdrop")
    m.use_nodes = True
    b = m.node_tree.nodes.get("Principled BSDF")
    b.inputs["Base Color"].default_value = (*color, 1.0)
    b.inputs["Roughness"].default_value = 0.9
    b.inputs["Specular IOR Level"].default_value = 0.25
    me.materials.append(m)
    return bpy.data.objects.new("PR Backdrop", me)


def _light(name, kind_size, energy, center, az, el, dist):
    size_x, size_y = kind_size
    ld = bpy.data.lights.new(name, "AREA")
    ld.shape = "RECTANGLE"
    ld.size, ld.size_y = size_x, size_y
    ld.energy = energy
    ob = bpy.data.objects.new(name, ld)
    d = Vector(_dir(az, el))
    ob.location = center + d * dist
    ob.rotation_euler = (-d).to_track_quat("-Z", "Y").to_euler()
    return ob


def _dir(az, el):
    a, e = math.radians(az), math.radians(el)
    return (math.sin(a) * math.cos(e), -math.cos(a) * math.cos(e), math.sin(e))


def build_studio(settings, scene):
    """Grey sweep, big overhead softbox, broad front key, low fill, neutral world; Cycles + Khronos Neutral."""
    objs = products(scene)
    lo, hi = bounds(objs)
    center = (lo + hi) / 2
    span = max((hi - lo).length, 0.02)
    c = _studio_collection(scene)
    # backdrop and lights hang on a rig that turns with the camera, so every view gets the same studio
    rig = bpy.data.objects.new("PR Rig", None)
    rig.location = (center.x, center.y, lo.z)
    c.objects.link(rig)
    bd = _sweep(span, settings.backdrop, scene)
    bd.parent = rig
    c.objects.link(bd)
    # irradiance at the product (W/m²) -> power of an area light at that distance: P = E·π·d²
    local = Vector((0, 0, (hi.z - lo.z) / 2))
    for name, size, irr, az, el, dist in (
        ("PR Overhead", (2.2, 2.2), 2.2, 10, 68, 3.0),
        ("PR Key", (1.8, 1.4), 1.0, -38, 30, 3.0),
        ("PR Fill", (2.0, 1.6), 0.35, 70, 18, 3.2),
    ):
        d = dist * span
        li = _light(name, (size[0] * span, size[1] * span), irr * math.pi * d * d, local, az, el, d)
        li.parent = rig
        c.objects.link(li)
    world = scene.world or bpy.data.worlds.new("PR World")
    scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    bg.inputs["Color"].default_value = (0.8, 0.8, 0.8, 1)
    bg.inputs["Strength"].default_value = 0.25
    cam = bpy.data.objects.new("PR Camera", bpy.data.cameras.new("PR Camera"))
    c.objects.link(cam)
    scene.camera = cam
    setup_render(settings, scene)
    sync_all(settings, scene)
    return cam


def setup_render(settings, scene, quality=None, size=None):
    """Apply Cycles settings; quality / size override the chosen ones (used by the quick preview)."""
    r, cy = scene.render, scene.cycles
    r.engine = "CYCLES"
    quality = quality or settings.quality
    _, _, samples, noise = QUALITY[quality]
    denoise = True
    if quality == "CUSTOM":
        samples, noise, denoise = settings.samples, settings.noise, settings.denoise
    cy.samples, cy.adaptive_threshold, cy.use_adaptive_sampling = samples, noise, True
    cy.use_denoising, cy.denoiser = denoise, "OPENIMAGEDENOISE"
    cy.denoising_input_passes, cy.denoising_prefilter = "RGB_ALBEDO_NORMAL", "ACCURATE"
    # opaque plastic in a white studio: light settles after two bounces, more only costs time
    cy.max_bounces, cy.diffuse_bounces, cy.glossy_bounces = 4, 2, 2
    cy.transmission_bounces, cy.transparent_max_bounces, cy.volume_bounces = 2, 2, 0
    cy.caustics_reflective = cy.caustics_refractive = False
    cy.blur_glossy = 1.0
    cy.sample_clamp_indirect = 5.0  # kills fireflies that would otherwise need many more samples
    cy.use_light_tree = False  # three area lights: the tree costs more than it saves
    r.use_persistent_data = True  # keep the scene loaded between views instead of rebuilding it
    cy.tile_size = 1024  # bounded memory on 8 GB machines
    cy.device = _pick_device()
    try:
        scene.view_settings.view_transform = "Khronos PBR Neutral"  # keeps filament colours true
    except TypeError:
        scene.view_settings.view_transform = "AgX"
    scene.view_settings.look = "None"
    scene.view_settings.exposure = 0.0
    a, edge = ASPECTS[settings.aspect], long_edge(settings, size)
    r.resolution_x, r.resolution_y = (edge, round(edge / a)) if a >= 1 else (round(edge * a), edge)
    r.resolution_percentage = 100
    r.film_transparent = False
    r.image_settings.file_format = "PNG"
    r.image_settings.color_depth = "8"


def long_edge(settings, size=None):
    size = size or settings.size
    return SIZES[size][2] or settings.long_edge


def _pick_device():
    """GPU when Cycles has one (OptiX / CUDA / HIP / Metal / oneAPI), else CPU (e.g. Intel UHD laptops)."""
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
    except (KeyError, AttributeError):
        return "CPU"
    for kind in ("OPTIX", "CUDA", "HIP", "METAL", "ONEAPI"):
        try:
            prefs.compute_device_type = kind
            prefs.get_devices()
        except TypeError:
            continue
        gpus = [d for d in prefs.devices if d.type == kind]
        if gpus:
            for d in prefs.devices:
                d.use = d.type == kind
            return "GPU"
    prefs.compute_device_type = "NONE"
    return "CPU"


def aim_camera(cam, settings, scene, view):
    """Frame the products for one view; returns the camera distance."""
    az, el, k = VIEWS[view]
    lo, hi = bounds(products(scene))
    center = (lo + hi) / 2
    radius = max((hi - lo).length / 2, 0.01)
    rig = bpy.data.objects.get("PR Rig")
    if rig:
        rig.rotation_euler.z = math.radians(az)
    cd = cam.data
    cd.lens, cd.sensor_width, cd.sensor_fit = settings.lens, 36.0, "AUTO"
    a = ASPECTS[settings.aspect]
    tx = 18.0 / settings.lens * (1 if a >= 1 else a)  # tan of the half field of view, across and up
    ty = tx / a
    target = center.copy()
    target.z = lo.z + (hi.z - lo.z) * 0.45
    if view == "detail":  # close-up of the front upper edge, where layer lines read best
        target = center + Vector(_dir(az, 0)) * radius * 0.45
        target.z = lo.z + (hi.z - lo.z) * 0.75
    d = Vector(_dir(az, el))
    rot = (-d).to_track_quat("-Z", "Y")
    right, up = rot @ Vector((1, 0, 0)), rot @ Vector((0, 1, 0))
    dist = 0.0  # smallest distance that keeps every bounding-box corner in frame
    for c in ((x, y, z) for x in (lo.x, hi.x) for y in (lo.y, hi.y) for z in (lo.z, hi.z)):
        v = Vector(c) - target
        dist = max(dist, v.dot(d) + abs(v.dot(right)) / tx, v.dot(d) + abs(v.dot(up)) / ty)
    dist *= 1.08 * k
    cam.location = target + d * dist
    cam.rotation_euler = rot.to_euler()
    cd.clip_start, cd.clip_end = dist * 0.01, dist * 100
    cd.dof.use_dof = view == "detail"
    cd.dof.focus_distance, cd.dof.aperture_fstop = dist, 16.0
    # mm per pixel per unit of view distance, for the layer-line fade
    res = max(scene.render.resolution_x, scene.render.resolution_y)
    scene["pr_px_mm"] = (36.0 / settings.lens) / res / bu_per_mm(scene)
    # the 0.3 mm edge round-over costs ~20 % render time: trace it only where it spans 2+ pixels
    _use_bevel(0.3 / (scene["pr_px_mm"] * dist) >= 2.0)
    return dist


def _use_bevel(on):
    for m in bpy.data.materials:
        nt = m.node_tree if m.get("pr_color") is not None else None
        if not (nt and nt.nodes.get("PR Bevel")):
            continue
        bevel, bump = nt.nodes["PR Bevel"], nt.nodes["PR Bump"]
        if on and not bump.inputs["Normal"].is_linked:
            nt.links.new(bevel.outputs["Normal"], bump.inputs["Normal"])
        elif not on:
            for l in list(bump.inputs["Normal"].links):
                nt.links.remove(l)


def selected_views(settings):
    return [v for v in VIEWS if getattr(settings, "view_" + v, False)]


def studio_ready(scene):
    return "PR Camera" in scene.objects and "PR Rig" in scene.objects


def out_dir(settings):
    d = settings.output_dir
    return bpy.path.abspath(d) if bpy.data.filepath or not d.startswith("//") else os.path.abspath(d.lstrip("/"))


def render_views(settings, scene, name="render", progress=None):
    """Render every chosen view to PNG plus a contact sheet (headless / CLI); returns the file paths."""
    cam = build_studio(settings, scene)
    out = out_dir(settings)
    os.makedirs(out, exist_ok=True)
    files = []
    views = selected_views(settings)
    for i, v in enumerate(views):
        if progress:
            progress(i, len(views), v)
        aim_camera(cam, settings, scene, v)
        path = os.path.join(out, "%s_%s.png" % (name, v))
        scene.render.filepath = path
        bpy.ops.render.render(write_still=True)
        files.append(path)
    if len(files) > 1:
        files.append(contact_sheet(files, os.path.join(out, "%s_sheet.png" % name)))
    return files


def contact_sheet(files, path, thumb=900, cols=3):
    """All views in one image, three per row."""
    import numpy as np

    tiles = []
    for f in files:
        im = bpy.data.images.load(f, check_existing=False)
        w, h = im.size
        px = np.empty(w * h * 4, dtype=np.float32)
        im.pixels.foreach_get(px)
        bpy.data.images.remove(im)
        s = max(1, math.ceil(max(w, h) / thumb))
        tiles.append(px.reshape(h, w, 4)[::s, ::s])
    th, tw = max(t.shape[0] for t in tiles), max(t.shape[1] for t in tiles)
    rows = math.ceil(len(tiles) / cols)
    gap = 12
    H, W = rows * th + (rows + 1) * gap, min(cols, len(tiles)) * tw + (min(cols, len(tiles)) + 1) * gap
    sheet = np.ones((H, W, 4), dtype=np.float32)
    for i, t in enumerate(tiles):
        r, c = divmod(i, cols)
        y = H - gap - (r + 1) * th - r * gap  # image rows run bottom-up
        x = gap + c * (tw + gap)
        sheet[y:y + t.shape[0], x:x + t.shape[1]] = t
    im = bpy.data.images.new("PR Sheet", W, H, alpha=True)
    im.pixels.foreach_set(sheet.ravel())
    im.filepath_raw, im.file_format = path, "PNG"
    im.save()
    bpy.data.images.remove(im)
    return path


# ---------------------------------------------------------------- UI
def _sync(self, context):
    sync_all(self, context.scene)


class PrintRenderSettings(PropertyGroup):
    layer_height: FloatProperty(name="Layer Height", default=0.2, min=0.04, max=1.0, unit="NONE", description="Printed layer height, mm", update=_sync)
    line_width: FloatProperty(name="Line Width", default=0.42, min=0.1, max=1.5, description="Top-surface line width, mm", update=_sync)
    line_strength: FloatProperty(name="Line Depth", default=1.0, min=0.0, max=3.0, description="How deep layer lines read (0 = smooth)", update=_sync)
    finish: EnumProperty(name="Finish", items=[("MATTE", "PLA Matte", ""), ("SATIN", "PLA Satin", ""), ("SILK", "PLA Silk", ""), ("PETG", "PETG", "")], update=_sync)
    quality: EnumProperty(name="Quality", items=[(k, n, d) for k, (n, d, _, _) in QUALITY.items()], default="WEB")
    samples: IntProperty(name="Samples", default=64, min=1, max=4096, description="Maximum samples per pixel; adaptive sampling may stop earlier")
    noise: FloatProperty(name="Noise Threshold", default=0.04, min=0.0, max=0.5, precision=3, description="Higher = faster and grainier before denoising")
    denoise: BoolProperty(name="Denoise", default=True, description="Clean the grain with Intel Open Image Denoise")
    preview_view: EnumProperty(name="Preview View", items=[(k, k.title(), "") for k in VIEWS], default="hero")
    previewed: BoolProperty(default=False, options={"HIDDEN"})
    size: EnumProperty(name="Size", items=[(k, n, d) for k, (n, d, _) in SIZES.items()], default="M")
    long_edge: IntProperty(name="Long Edge", default=1600, min=256, max=8192, subtype="PIXEL")
    aspect: EnumProperty(name="Aspect", items=[(k, k, "") for k in ASPECTS], default="4:3")
    lens: FloatProperty(name="Lens", default=70.0, min=24.0, max=200.0, subtype="DISTANCE_CAMERA")
    backdrop: FloatVectorProperty(name="Backdrop", subtype="COLOR", default=(0.74, 0.74, 0.73), min=0, max=1)
    output_dir: StringProperty(name="Output", default="//renders/", subtype="DIR_PATH")
    view_hero: BoolProperty(name="Hero 3/4", default=True)
    view_front: BoolProperty(name="Front", default=True)
    view_side: BoolProperty(name="Side", default=True)
    view_top: BoolProperty(name="Top", default=True)
    view_back: BoolProperty(name="Back 3/4", default=False)
    view_detail: BoolProperty(name="Close-up", default=True)


class PRINTRENDER_OT_import_3mf(Operator, ImportHelper):
    bl_idname = "printrender.import_3mf"
    bl_label = "Import 3MF (coloured)"
    bl_description = "Import a 3MF with its filament colours as printed-plastic materials"
    bl_options = {"REGISTER", "UNDO"}
    filename_ext = ".3mf"
    filter_glob: StringProperty(default="*.3mf", options={"HIDDEN"})

    def execute(self, context):
        try:
            objs = import_3mf(self.filepath, context.scene.print_render, context.scene)
        except (ValueError, OSError, KeyError) as e:
            self.report({"ERROR"}, "3MF import failed: %s" % e)
            return {"CANCELLED"}
        for o in context.selected_objects:
            o.select_set(False)
        for o in objs:
            o.select_set(True)
        context.view_layer.objects.active = objs[0]
        self.report({"INFO"}, "Imported %d object(s)" % len(objs))
        return {"FINISHED"}


class PRINTRENDER_OT_apply(Operator):
    bl_idname = "printrender.apply_material"
    bl_label = "Make Selected Printed"
    bl_description = "Give the selected meshes printed-plastic materials (keeps their colours) and layer lines"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        apply_print_material(context.selected_objects, context.scene.print_render, context.scene)
        return {"FINISHED"}


class PRINTRENDER_OT_studio(Operator):
    bl_idname = "printrender.build_studio"
    bl_label = "Add Render Props"
    bl_description = "Add the backdrop, lights and camera around the printed objects"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.print_render
        if not products(context.scene):
            self.report({"WARNING"}, "Import or mark a printed model first")
            return {"CANCELLED"}
        cam = build_studio(s, context.scene)
        aim_camera(cam, s, context.scene, "hero")
        s.previewed = False
        return {"FINISHED"}


_RUN = {}  # live state of the running job; empty when idle


def _redraw():
    for w in bpy.context.window_manager.windows:
        for a in w.screen.areas:
            a.tag_redraw()


def _on_done(*_):
    _RUN["busy"] = False
    _RUN["i"] += 1


def _on_cancel(*_):
    _RUN["busy"] = False
    _RUN["stop"] = True


def _end(context, message=None, level="INFO"):
    h = bpy.app.handlers
    for lst, fn in ((h.render_complete, _on_done), (h.render_cancel, _on_cancel)):
        if fn in lst:
            lst.remove(fn)
    wm = context.window_manager
    wm.event_timer_remove(_RUN["timer"])
    wm.progress_end()
    context.workspace.status_text_set(None)
    _RUN.clear()
    _redraw()


class PRINTRENDER_OT_run(Operator):
    bl_idname = "printrender.run"
    bl_label = "Run"
    bl_description = "Render one view at a time, in the render window, with progress"
    mode: EnumProperty(items=[("PREVIEW", "Preview", ""), ("RENDER", "Render", "")], options={"HIDDEN"})

    def invoke(self, context, event):
        sc = context.scene
        s = sc.print_render
        if _RUN:
            self.report({"WARNING"}, "A render is already running")
            return {"CANCELLED"}
        if not studio_ready(sc):
            self.report({"WARNING"}, "Click Add Render Props first")
            return {"CANCELLED"}
        if self.mode == "PREVIEW":
            jobs = [(s.preview_view, "DRAFT", "XS", None)]
        else:
            if not selected_views(s):
                self.report({"WARNING"}, "Tick at least one view")
                return {"CANCELLED"}
            if s.output_dir.startswith("//") and not bpy.data.filepath:
                self.report({"WARNING"}, "Save the .blend first, or set an absolute output folder")
                return {"CANCELLED"}
            out = out_dir(s)
            os.makedirs(out, exist_ok=True)
            name = bpy.path.display_name_from_filepath(bpy.data.filepath) or "render"
            jobs = [(v, None, None, os.path.join(out, "%s_%s.png" % (name, v))) for v in selected_views(s)]
            _RUN["sheet"] = os.path.join(out, "%s_sheet.png" % name)
        wm = context.window_manager
        _RUN.update(jobs=jobs, i=0, busy=False, stop=False, mode=self.mode, text="Starting...",
                    timer=wm.event_timer_add(0.5, window=context.window))
        bpy.app.handlers.render_complete.append(_on_done)
        bpy.app.handlers.render_cancel.append(_on_cancel)
        wm.progress_begin(0, len(jobs))
        wm.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type != "TIMER" or _RUN.get("busy"):
            return {"PASS_THROUGH"}
        sc, s, wm = context.scene, context.scene.print_render, context.window_manager
        jobs, i = _RUN["jobs"], _RUN["i"]
        if _RUN["stop"]:
            _end(context)
            self.report({"WARNING"}, "Stopped")
            return {"CANCELLED"}
        if i >= len(jobs):
            return self._finish(context)
        view, quality, size, path = jobs[i]
        _RUN["text"] = "%s %d/%d: %s" % ("Previewing" if self.mode == "PREVIEW" else "Rendering", i + 1, len(jobs), view)
        wm.progress_update(i)
        context.workspace.status_text_set("Print Render  |  %s  |  Esc in the render window stops" % _RUN["text"])
        _redraw()
        setup_render(s, sc, quality, size)
        aim_camera(sc.camera, s, sc, view)
        if path:
            sc.render.filepath = path
        _RUN["busy"] = True
        bpy.ops.render.render("INVOKE_DEFAULT", write_still=bool(path))
        return {"PASS_THROUGH"}

    def _finish(self, context):
        sc, s = context.scene, context.scene.print_render
        files = [j[3] for j in _RUN["jobs"] if j[3] and os.path.exists(j[3])]
        sheet = _RUN.get("sheet")
        setup_render(s, sc)  # put the chosen quality back after a draft preview
        _end(context)
        if self.mode == "PREVIEW":
            s.previewed = True
            self.report({"INFO"}, "Preview done. Happy with it? Render, or move the view and preview again")
        else:
            if len(files) > 1:
                contact_sheet(files, sheet)
            self.report({"INFO"}, "Saved %d image(s) to %s" % (len(files), os.path.dirname(files[0]) if files else "?"))
        return {"FINISHED"}


class PRINTRENDER_PT_main(Panel):
    bl_idname = "PRINTRENDER_PT_main"
    bl_label = "Print Render"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Print Render"

    def draw(self, context):
        sc = context.scene
        s, L = sc.print_render, self.layout
        busy, ready = bool(_RUN), studio_ready(sc)

        def box(title):
            b = L.box()
            b.label(text=title)
            c = b.column(align=True)
            c.use_property_split = True
            c.use_property_decorate = False
            return b, c

        b, c = box("1  Bring in the model")
        b.operator("printrender.import_3mf", icon="IMPORT")
        b.operator("printrender.apply_material", icon="MATERIAL")
        c.prop(s, "finish")
        c.prop(s, "layer_height", text="Layer (mm)")
        c.prop(s, "line_width", text="Line (mm)")
        c.prop(s, "line_strength")
        b.label(text="Then move the model where you want it", icon="INFO")

        b, c = box("2  Add render props")
        c.prop(s, "backdrop")
        c.prop(s, "lens")
        c.prop(s, "aspect")
        r = b.row()
        r.enabled = not busy
        r.operator("printrender.build_studio", icon="LIGHT_AREA")

        b, c = box("3  Preview")
        c.prop(s, "preview_view", text="View")
        r = b.row()
        r.enabled = ready and not busy
        r.operator("printrender.run", text="Preview", icon="RESTRICT_RENDER_OFF").mode = "PREVIEW"

        b, c = box("4  Render")
        c.prop(s, "size")
        if s.size == "CUSTOM":
            c.prop(s, "long_edge")
        c.prop(s, "quality")
        if s.quality == "CUSTOM":
            c.prop(s, "samples")
            c.prop(s, "noise")
            c.prop(s, "denoise")
        c.prop(s, "output_dir", text="Output")
        g = b.grid_flow(columns=2, align=True)
        for v in VIEWS:
            g.prop(s, "view_" + v)
        r = b.row()
        r.enabled = ready and s.previewed and not busy
        r.scale_y = 1.4
        r.operator("printrender.run", text="Render", icon="RENDER_STILL").mode = "RENDER"
        if ready and not s.previewed and not busy:
            b.label(text="Preview once to unlock Render", icon="LOCKED")
        if busy:
            n = len(_RUN["jobs"])
            b.progress(factor=min(_RUN["i"] / n, 1.0), text=_RUN["text"])
        if sc.cycles.device == "CPU":
            b.label(text="CPU render: Draft/Web are quick, Final takes minutes", icon="INFO")


def _menu_import(self, context):
    self.layout.operator(PRINTRENDER_OT_import_3mf.bl_idname, text="3MF, coloured (.3mf)")


_classes = (PrintRenderSettings, PRINTRENDER_OT_import_3mf, PRINTRENDER_OT_apply, PRINTRENDER_OT_studio, PRINTRENDER_OT_run, PRINTRENDER_PT_main)


def register():
    for c in _classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.print_render = PointerProperty(type=PrintRenderSettings)
    bpy.types.TOPBAR_MT_file_import.append(_menu_import)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(_menu_import)
    del bpy.types.Scene.print_render
    for c in reversed(_classes):
        bpy.utils.unregister_class(c)
