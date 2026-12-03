"""Plain-Python tests (no Blender needed): python3 tests/test_core.py"""
import importlib.util, json, os, sys, tempfile, types, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


profiles = load("profiles")
gp = load("gcode_parser")
tm = load("threemf")


def write(base, kind, fname, data):
    d = os.path.join(base, kind)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, fname), "w") as fh:
        json.dump(data, fh)


def make_tree(base):
    write(base, "machine", "fdm_machine_common.json", {
        "type": "machine", "name": "fdm_machine_common", "retraction_length": ["1"], "z_hop": ["0.4"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "256"})
    write(base, "machine", "fdm_bbl_3dp_001_common.json", {
        "type": "machine", "name": "fdm_bbl_3dp_001_common", "inherits": "fdm_machine_common",
        "retraction_speed": ["30"], "curr_bed_type": "Textured PEI Plate"})
    for noz in ("0.4", "0.6"):
        write(base, "machine", "A1 %s.json" % noz, {
            "type": "machine", "name": "Bambu Lab A1 %s nozzle" % noz, "inherits": "fdm_bbl_3dp_001_common",
            "instantiation": "true", "printer_model": "Bambu Lab A1", "nozzle_diameter": [noz],
            "retraction_length": ["0.8"]})
    write(base, "process", "fdm_process_common.json", {
        "type": "process", "name": "fdm_process_common", "layer_height": "0.2", "wall_loops": "2",
        "sparse_infill_density": "15%", "wall_generator": "classic", "enable_support": "0",
        "outer_wall_speed": "60", "compatible_printers": []})
    write(base, "process", "fdm_process_bbl_common.json", {
        "type": "process", "name": "fdm_process_bbl_common", "inherits": "fdm_process_common",
        "wall_generator": "arachne", "outer_wall_speed": "200"})
    write(base, "process", "std.json", {
        "type": "process", "name": "0.20mm Standard @BBL A1", "inherits": "fdm_process_bbl_common",
        "instantiation": "true", "sparse_infill_density": "20%",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle"]})
    write(base, "process", "fine.json", {
        "type": "process", "name": "0.12mm Fine @BBL A1 0.6", "inherits": "fdm_process_bbl_common",
        "instantiation": "true", "compatible_printers": ["Bambu Lab A1 0.6 nozzle"]})
    write(base, "filament", "fdm_filament_common.json", {
        "type": "filament", "name": "fdm_filament_common", "filament_type": ["PLA"],
        "nozzle_temperature": ["220"], "nozzle_temperature_initial_layer": ["220"],
        "textured_plate_temp": ["55"], "textured_plate_temp_initial_layer": ["55"]})
    write(base, "filament", "pla.json", {
        "type": "filament", "name": "Bambu PLA Basic @BBL A1", "inherits": "fdm_filament_common",
        "instantiation": "true", "nozzle_temperature": ["230"], "compatible_printers": ["Bambu Lab A1 0.4 nozzle"]})
    write(base, "filament", "petg.json", {
        "type": "filament", "name": "Generic PETG", "inherits": "fdm_filament_common", "instantiation": "true",
        "filament_type": ["PETG"], "compatible_printers": []})


def test_profiles():
    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.join(tmp, "BBL")
        make_tree(root)
        # parent folder accepted too
        assert profiles.normalize_profiles_dir(tmp) == root
        db = profiles.ProfileDB(tmp)
        assert db.machine_models() == ["Bambu Lab A1"]
        assert db.nozzles_for_model("Bambu Lab A1") == ["0.4", "0.6"]
        m = db.machine_preset("Bambu Lab A1", "0.4")
        assert m == "Bambu Lab A1 0.4 nozzle"
        res = db.resolve("machine", m)
        assert "inherits" not in res
        assert res["retraction_length"] == ["0.8"]          # child wins
        assert res["retraction_speed"] == ["30"]            # grandparent chain: level 2
        assert res["z_hop"] == ["0.4"]                      # level 3
        proc = db.processes_for(m)
        assert proc == ["0.20mm Standard @BBL A1"], proc
        assert db.processes_for("Bambu Lab A1 0.6 nozzle") == ["0.12mm Fine @BBL A1 0.6"]
        assert db.filaments_for(m) == ["Bambu PLA Basic @BBL A1", "Generic PETG"]
        assert db.filaments_for(m, "PETG") == ["Generic PETG"]
        b = db.bundle(m, proc[0], "Bambu PLA Basic @BBL A1")
        assert b["process"]["wall_generator"] == "arachne"
        assert b["process"]["outer_wall_speed"] == "200"
        S = profiles.SETTINGS_BY_KEY
        assert profiles.read_spec(b, S["sparse_infill_density"]) == 20.0
        assert profiles.read_spec(b, S["nozzle_temperature"]) == 230
        assert profiles.read_spec(b, S["bed_temperature"]) == 55
        assert profiles.read_spec(b, S["arachne_enabled"]) is True
        assert profiles.read_spec(b, S["retraction_length"]) == 0.8

        # untouched values -> no overrides, raw shapes preserved
        values = {s["key"]: profiles.read_spec(b, s) for s in profiles.SETTINGS}
        before = json.dumps(b, sort_keys=True)
        assert profiles.apply_overrides(b, values) == {}
        assert json.dumps(b, sort_keys=True) == before

        # round trip of user edits keeps shape (% suffix, one-element lists)
        values.update(sparse_infill_density=35.0, nozzle_temperature=245, retraction_length=1.2,
                      layer_height=0.16, enable_support=True, bed_temperature=60, wall_loops=4)
        ch = profiles.apply_overrides(b, values)
        assert set(ch) == {"sparse_infill_density", "nozzle_temperature", "retraction_length", "layer_height",
                           "enable_support", "bed_temperature", "wall_loops"}, ch
        assert b["process"]["sparse_infill_density"] == "35%"
        assert b["filament"]["nozzle_temperature"] == ["245"]
        assert b["machine"]["retraction_length"] == ["1.2"]
        assert b["process"]["layer_height"] == "0.16"
        assert b["process"]["enable_support"] == "1"
        assert b["filament"]["textured_plate_temp"] == ["60"]
        assert b["process"]["wall_loops"] == "4"
        cli = profiles.prepare_for_cli(b, m, proc[0], "Bambu PLA Basic @BBL A1")
        assert cli["process"]["from"] == "system" and cli["process"]["compatible_printers"] == [m] and cli["machine"]["from"] == "system" and "inherits" not in cli["machine"]
        json.dumps(cli)

        # cycle + dangling parent tolerated
        write(root, "process", "cyc_a.json", {"type": "process", "name": "A", "inherits": "B"})
        write(root, "process", "cyc_b.json", {"type": "process", "name": "B", "inherits": "A", "x": "1"})
        write(root, "process", "dang.json", {"type": "process", "name": "D", "inherits": "nope", "y": "2"})
        db2 = profiles.ProfileDB(root)
        assert db2.resolve("process", "A")["x"] == "1"
        assert db2.resolve("process", "D")["y"] == "2"
        assert profiles.printable_area(res) == ((0.0, 0.0), (256.0, 256.0), 256.0)


GCODE = """\
; HEADER_BLOCK_START
; total layer number: 2
; estimated printing time (normal mode) = 1m 2s
M83
G90
G1 X0 Y0 Z0.2 F3000
G1 X0 Y-3 E5
G1 X0 Y0 F9000
; CHANGE_LAYER
; Z_HEIGHT: 0.2
; FEATURE: Outer wall
G1 X10 Y0 E0.5 F1800
G1 X10 Y10 E0.5
G1 E-0.8 F1800
G1 X20 Y10 F9000
; FEATURE: Sparse infill
G1 X20 Y20 E0.4
G3 X10 Y20 I-5 J0 E1.0
; CHANGE_LAYER
; Z_HEIGHT: 0.4
G1 Z0.4
; FEATURE: Top surface
G1 X0 Y20 E0.4
G92 E0
G91
G1 X5 Y0 E0.2
G90
"""


def test_gcode():
    tp = gp.parse_gcode(GCODE.splitlines())
    kinds = list(tp.kind)
    feats = [gp.FEATURES[f][0] for f, k in zip(tp.feat, kinds) if k]
    assert tp.n_layers == 2, tp.n_layers
    assert kinds.count(0) >= 3          # initial move, retract-less travel, z move
    assert feats[0] == "Custom" and feats[1:3] == ["Outer wall", "Outer wall"]
    assert "Sparse infill" in feats and feats[-2:] == ["Top surface", "Top surface"], feats
    n_arc = feats.count("Sparse infill") - 1
    assert n_arc >= 3, n_arc            # half circle linearised into several segments
    # arc endpoint hits the commanded target and stays on the circle (centre 15,20 r 5)
    idx = [i for i, (f, k) in enumerate(zip(tp.feat, kinds)) if k and gp.FEATURES[f][0] == "Sparse infill"]
    last = tp.pts[idx[-1] * 6 + 3: idx[-1] * 6 + 6]
    assert abs(last[0] - 10) < 1e-4 and abs(last[1] - 20) < 1e-4
    mid = tp.pts[idx[1] * 6 + 3: idx[1] * 6 + 5]
    assert abs(((mid[0] - 15) ** 2 + (mid[1] - 20) ** 2) ** 0.5 - 5) < 1e-3
    assert tp.meta.get("total layer number") == "2"
    assert tp.bbox[3] == 20.0 and tp.bbox[2] == 0.2
    assert tp.bbox[1] == -3.0 and tp.model_bbox[1] == 0.0      # purge line ignored for alignment
    off = gp.compute_alignment(tp, ((0, 0, 0), (20, 20, 1)), 1.0)
    assert abs(off[1] - (10 - 12.5)) < 1e-6 and abs(off[2] - (0 - 0.2)) < 1e-6, off
    # relative XYZ (G91) with relative E produced an extrusion from X0 -> X5
    assert tp.pts[-6] == 0.0 and tp.pts[-3] == 5.0 and tp.kind[-1] == 1
    # Prusa/Cura style markers
    tp2 = gp.parse_gcode([";LAYER:0", ";TYPE:WALL-OUTER", "G1 X1 Y0 E1", ";TYPE:FILL", "M82", "G1 X2 Y0 E2"])
    assert [gp.FEATURES[f][0] for f in tp2.feat] == ["Outer wall", "Sparse infill"]


def test_preview_arrays():
    import numpy as np
    tp = gp.parse_gcode(GCODE.splitlines())
    arrays = (np.frombuffer(tp.pts, np.float32), np.frombuffer(tp.layer, np.int32), np.frombuffer(tp.feat, np.int8),
              np.frombuffer(tp.kind, np.int8), np.frombuffer(tp.speed, np.float32))
    vis = [True] * len(gp.FEATURES)
    pos, col = gp.build_vertices(arrays, 0.001, (1, 2, 3), 0, 1, vis, False, "FEATURE")
    assert pos.shape[0] == col.shape[0] and pos.shape[0] == 2 * sum(tp.kind)
    pos2, _ = gp.build_vertices(arrays, 1.0, (0, 0, 0), 0, 0, vis, True, "SPEED")
    assert len(pos2) < len(gp.build_vertices(arrays, 1.0, (0, 0, 0), 0, 1, vis, True, "LAYER")[0])
    vis[0] = False
    assert len(gp.build_vertices(arrays, 1, (0, 0, 0), 0, 1, vis, False, "FEATURE")[0]) < pos.shape[0]
    off = gp.compute_alignment(tp, ((0, 0, 0), (1, 1, 1)), 1.0)
    assert len(off) == 3


def test_volume_and_custom_profiles():
    ok, size, over = gp.volume_check(((0, 0, 0), (20, 20, 20)), (0, 0, 256, 256), 256, 1.0, False)
    assert ok and over == 0
    ok, size, over = gp.volume_check(((0, 0, 0), (300, 20, 20)), (0, 0, 256, 256), 256, 1.0, False)
    assert not ok and abs(over - 44) < 1e-6
    # KEEP mode: plate centre is world origin -> a box at x 120..150 sticks out of a 256 plate
    ok, _s, over = gp.volume_check(((120, 0, 0), (150, 10, 10)), (0, 0, 256, 256), 256, 1.0, True)
    assert not ok and abs(over - 22) < 1e-6, over
    ok, _s, over = gp.volume_check(((-10, -10, 0), (10, 10, 10)), (0, 0, 256, 256), 256, 1.0, True)
    assert ok
    db = profiles.ProfileDB("", extra_roots=[os.path.join(ROOT, "custom_profiles")])
    assert {"Elegoo Neptune 4 Max", "Snapmaker U1"} <= set(db.machine_models())
    m = db.machine_preset("Elegoo Neptune 4 Max", "0.4")
    assert profiles.printable_area(db.resolve("machine", m)) == ((0.0, 0.0), (420.0, 420.0), 480.0)
    assert db.processes_for(m) and db.filaments_for(m)
    assert "PRINT_START" in db.resolve("machine", db.machine_preset("Snapmaker U1", "0.4"))["machine_start_gcode"]


def fake_bpy():
    """Minimal bpy stand-in so the Blender-facing modules at least import."""
    bpy = types.ModuleType("bpy")
    class _B: pass
    bpy.types = types.SimpleNamespace(Operator=_B, Panel=_B, PropertyGroup=_B, AddonPreferences=_B,
                                      Scene=_B, SpaceView3D=_B)
    props = types.ModuleType("bpy.props")
    for n in ("BoolProperty", "EnumProperty", "FloatProperty", "FloatVectorProperty", "IntProperty", "StringProperty", "PointerProperty"):
        setattr(props, n, lambda *a, **k: (n, k))
    bpy.props = props
    bpy.app = types.SimpleNamespace(handlers=types.SimpleNamespace(persistent=lambda f: f, load_post=[]),
                                    timers=types.SimpleNamespace(register=lambda *a, **k: None))
    bpy.path = types.SimpleNamespace(abspath=lambda p: p)
    bpy.utils = types.SimpleNamespace(register_class=lambda c: None, unregister_class=lambda c: None)
    bpy.context = types.SimpleNamespace()
    sys.modules.update({"bpy": bpy, "bpy.props": props, "bpy.types": bpy.types})
    sys.modules["bpy.types"] = bpy.types  # attribute access works for ``from bpy.types import``


def test_blender_modules_import():
    import numpy as np
    fake_bpy()
    sys.modules["bpy.types"] = sys.modules["bpy"].types
    pkg = types.ModuleType("bambu_slicer"); pkg.__path__ = [ROOT]; sys.modules["bambu_slicer"] = pkg
    for name in ("profiles", "gcode_parser", "properties", "slicer", "ui"):
        spec = importlib.util.spec_from_file_location("bambu_slicer." + name, os.path.join(ROOT, name + ".py"),
                                                      submodule_search_locations=None)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["bambu_slicer." + name] = mod
        setattr(pkg, name, mod)
        spec.loader.exec_module(mod)
    pr = sys.modules["bambu_slicer.properties"]
    items = pr._mk(["a", "b"])
    assert all(len(i) == 5 for i in items) and items[0][4] != items[1][4]
    st = types.SimpleNamespace(p="b")
    pr._set_enum(st, "p", items, "a"); assert st.p == "b"          # valid current value is kept
    st.p = ""; pr._set_enum(st, "p", items, "a"); assert st.p == "a"  # invalid -> preferred
    st.p = "zz"; pr._set_enum(st, "p", items, None); assert st.p == "a"  # no preferred -> first
    b = {"process": {"layer_height": "0.2"}}
    assert profiles.apply_overrides(b, {"layer_height": 0.3}, skip={"layer_height"}) == {}
    ann = pr.BambuSettings.__annotations__
    assert all(s["key"] in ann for s in profiles.SETTINGS) and "model" in ann
    ui = sys.modules["bambu_slicer.ui"]
    assert len(ui.classes) == 1 + len(profiles.GROUPS) + 1
    # STL writer + 3mf unpack
    sl = sys.modules["bambu_slicer.slicer"]
    with tempfile.TemporaryDirectory() as tmp:
        tri = np.array([[[0, 0, 0], [1, 0, 0], [0, 1, 0]]], dtype=np.float32)
        stl = os.path.join(tmp, "m.stl"); sl.write_binary_stl(stl, tri)
        assert os.path.getsize(stl) == 84 + 50
        z = os.path.join(tmp, "o.gcode.3mf")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("Metadata/plate_2.gcode", "G1 X2"); zf.writestr("Metadata/plate_1.gcode", "G1 X1")
            zf.writestr("Metadata/plate_1.gcode.md5", "x")
        out = sl.unpack_gcode_3mf(z, tmp)
        assert open(out).read() == "G1 X1"
        args = sl.build_cli_args("bs", tmp, "m.stl", "--arrange 1")
        assert args[:3] == ["bs", "--slice", "0"] and args[-1] == "m.stl" and "--arrange" in args


def test_threemf():
    # Bambu / Modeller project layout: every object file uses object id 1, colours per triangle
    core = 'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"'
    tet = '<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/><vertex x="0" y="0" z="10"/></vertices>'
    sub = lambda tris: '<model %s><resources><basematerials id="1"><base displaycolor="#FF0000FF"/><base displaycolor="#00FF00FF"/></basematerials><object id="1" type="model" pid="1" pindex="0"><mesh>%s<triangles>%s</triangles></mesh></object></resources><build/></model>' % (core, tet, tris)
    a = sub('<triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3" pid="1" p1="1"/><triangle v1="1" v2="2" v3="3" paint_color="8"/><triangle v1="0" v2="3" v3="2"/>')
    b = sub('<triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/><triangle v1="0" v2="3" v3="2"/>')
    root = '<model %s><resources><object id="1" name="A"><components><component p:path="/3D/Objects/object_1.model" objectid="1"/></components></object><object id="2" name="B"><components><component p:path="/3D/Objects/object_2.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 100 0 0"/></components></object></resources><build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 5"/><item objectid="2"/></build></model>' % core
    with tempfile.TemporaryDirectory() as tmp:
        f = os.path.join(tmp, "m.3mf")
        with zipfile.ZipFile(f, "w") as z:
            z.writestr("_rels/.rels", '<Relationships><Relationship Target="/3D/3dmodel.model" Id="r" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
            z.writestr("3D/3dmodel.model", root)
            z.writestr("3D/Objects/object_1.model", a)
            z.writestr("3D/Objects/object_2.model", b)
        r = tm.read_3mf(f)
    A, B = r["objects"]
    assert (A["name"], B["name"]) == ("A", "B") and len(A["soup"]) == len(B["soup"]) == 36
    assert r["colors"][:2] == ["#FF0000", "#00FF00"]
    assert A["slots"] == [1, 2, 2, 1]                 # pindex default, p1, paint state 2 = second filament
    assert A["filament"] is None and B["slots"] is None and B["filament"] == 0
    assert min(A["soup"][2::3]) == 5 and min(B["soup"][0::3]) == 100  # build-item and component transforms
    assert tm.paint_state("4") == 1 and tm.paint_state("8") == 2 and tm.paint_state("0C") == 3
    leaves = []
    tm.paint_split("841", (0, 0, 0), (2, 0, 0), (0, 2, 0), leaves)  # one split: two halves, states 2 and 1
    assert sorted(l[3] for l in leaves) == [1, 2]


if __name__ == "__main__":
    for fn in (test_profiles, test_gcode, test_preview_arrays, test_volume_and_custom_profiles, test_blender_modules_import, test_threemf):
        fn(); print("ok", fn.__name__)
