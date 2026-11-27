"""Headless Bambu Studio slicing: STL export, CLI runner, ``.gcode.3mf`` unpacking."""

import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

import bpy
from bpy.props import StringProperty
from bpy.types import Operator

from . import gcode_parser, profiles, properties


class SliceError(Exception):
    pass


# ---------------------------------------------------------------------------
# Pure helpers (no Blender state)
# ---------------------------------------------------------------------------

def write_binary_stl(path, tris):
    """``tris``: float array (N, 3, 3) in millimetres."""
    import numpy as np

    tris = np.ascontiguousarray(tris, dtype="<f4")
    n = len(tris)
    rec = np.zeros(n, dtype=np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("a", "<u2")]))
    nrm = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    ln = np.linalg.norm(nrm, axis=1, keepdims=True)
    rec["n"] = np.divide(nrm, ln, out=np.zeros_like(nrm), where=ln > 0)
    rec["v"] = tris
    with open(path, "wb") as fh:
        fh.write(b"Blender Bambu Slicer".ljust(80, b" "))
        fh.write(struct.pack("<I", n))
        fh.write(rec.tobytes())


def unpack_gcode_3mf(path, out_dir):
    """Extract the first ``Metadata/plate_N.gcode`` from a ``.gcode.3mf``; return its path."""
    with zipfile.ZipFile(path) as zf:
        plates = []
        for info in zf.infolist():
            m = re.search(r"(?:^|/)plate_(\d+)\.gcode$", info.filename, re.I)
            if m:
                plates.append((int(m.group(1)), info))
        if not plates:
            gc = [i for i in zf.infolist() if i.filename.lower().endswith(".gcode")]
            if not gc:
                raise SliceError("No G-code found inside %s" % os.path.basename(path))
            plates = [(1, gc[0])]
        plates.sort(key=lambda t: t[0])
        info = plates[0][1]
        dest = os.path.join(out_dir, os.path.basename(info.filename))
        with zf.open(info) as src, open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst)
    return dest


def build_cli_args(exe, work_dir, stl, extra=""):
    args = [
        exe, "--slice", "0",
        "--load-settings", "machine.json;process.json",
        "--load-filaments", "filament.json",
    ]
    args += shlex.split(extra) if extra else []
    args += ["--export-3mf", os.path.join(work_dir, "output.gcode.3mf"), stl]
    return args


def tail(path, nbytes=4096):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - nbytes))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Scene export
# ---------------------------------------------------------------------------

def mm_per_bu(scene, mode):
    us = scene.unit_settings
    if mode == "MM" or us.system == "NONE":
        return 1.0
    return us.scale_length * 1000.0


def collect_triangles(context, objects):
    """World-space triangles (BU) of the evaluated meshes, shape (N, 3, 3)."""
    import numpy as np

    dg = context.evaluated_depsgraph_get()
    chunks = []
    for ob in objects:
        ev = ob.evaluated_get(dg)
        me = ev.to_mesh()
        try:
            me.calc_loop_triangles()
            nv, nt = len(me.vertices), len(me.loop_triangles)
            if not nt:
                continue
            co = np.empty(nv * 3, dtype=np.float32)
            me.vertices.foreach_get("co", co)
            idx = np.empty(nt * 3, dtype=np.int32)
            me.loop_triangles.foreach_get("vertices", idx)
            mat = np.array(ev.matrix_world, dtype=np.float64)
            world = co.reshape(-1, 3).astype(np.float64) @ mat[:3, :3].T + mat[:3, 3]
            tri = idx.reshape(-1, 3)
            if np.linalg.det(mat[:3, :3]) < 0:  # mirrored object: keep outward winding
                tri = tri[:, ::-1]
            chunks.append(world[tri])
        finally:
            ev.to_mesh_clear()
    if not chunks:
        raise SliceError("Selected meshes contain no faces")
    return np.concatenate(chunks)


# ---------------------------------------------------------------------------
# Job state shared between the operator and the UI
# ---------------------------------------------------------------------------

class Job:
    def __init__(self):
        self.proc = None
        self.log_fh = None
        self.log_path = ""
        self.work_dir = ""
        self.out_3mf = ""
        self.started = 0.0
        self.parse_thread = None
        self.parse_result = {}
        self.stage = "slicing"
        self.mm_to_bu = 1.0
        self.bbox_bu = None


_job = [None]


def is_busy():
    return _job[0] is not None


def _redraw():
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type in {"VIEW_3D", "PROPERTIES"}:
                area.tag_redraw()


def _kill(job):
    if job.proc and job.proc.poll() is None:
        job.proc.terminate()
        try:
            job.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            job.proc.kill()
    if job.log_fh:
        job.log_fh.close()
        job.log_fh = None


class BAMBU_OT_slice_selected(Operator):
    bl_idname = "bambu.slice_selected"
    bl_label = "Slice Selected"
    bl_description = "Slice the selected mesh objects with Bambu Studio and preview the toolpath"

    _timer = None

    @classmethod
    def poll(cls, context):
        return not is_busy() and any(o.type == "MESH" for o in context.selected_objects)

    # -- start ----------------------------------------------------------
    def invoke(self, context, event):
        try:
            job = self._prepare(context)
        except SliceError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        except Exception as exc:  # noqa: BLE001 - surface any unexpected failure to the user
            self.report({"ERROR"}, "Slice setup failed: %s" % exc)
            return {"CANCELLED"}
        _job[0] = job
        s = context.scene.bambu
        s.busy, s.status = True, "Slicing…"
        gcode_parser.clear()
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.25, window=context.window)
        wm.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def _prepare(self, context):
        import numpy as np

        scene = context.scene
        s = scene.bambu
        prefs = properties.get_prefs(context)
        exe = bpy.path.abspath(prefs.executable_path) if prefs and prefs.executable_path else profiles.detect_executable()
        if not exe or not os.path.exists(exe):
            raise SliceError("Bambu Studio executable not found – set it in the add-on preferences")
        db = properties.get_db()
        machine = properties.machine_name(s)
        if not db or not machine or s.process == "NONE" or s.filament == "NONE":
            raise SliceError("No printer/filament/process preset selected (check the profiles folder in preferences)")
        objs = [o for o in context.selected_objects if o.type == "MESH"]
        if not objs:
            raise SliceError("Select at least one mesh object")

        # Presets -> user overrides -> standalone CLI files.
        bundle = db.bundle(machine, s.process, s.filament)
        values = {spec["key"]: getattr(s, spec["key"]) for spec in profiles.SETTINGS}
        overrides = profiles.apply_overrides(bundle, values, skip=properties.failed_keys())
        cli = profiles.prepare_for_cli(bundle, machine, s.process, s.filament)

        # Geometry (mm), centred on the plate, resting on Z = 0.
        factor = mm_per_bu(scene, s.unit_mode)
        tris_bu = collect_triangles(context, objs)
        lo_bu, hi_bu = tris_bu.reshape(-1, 3).min(axis=0), tris_bu.reshape(-1, 3).max(axis=0)
        (px0, py0), (px1, py1), pz = profiles.printable_area(cli["machine"])
        keep = s.placement == "KEEP"
        fits, size_mm, over = gcode_parser.volume_check(
            (tuple(lo_bu), tuple(hi_bu)), (px0, py0, px1, py1), pz, factor, keep)
        if not fits:
            msg = ("Model is %.0f×%.0f×%.0f mm and sticks out of the %.0f×%.0f×%.0f mm build volume by %.1f mm"
                   % (tuple(size_mm) + (px1 - px0, py1 - py0, pz, over)))
            if keep:
                raise SliceError(msg + ". Move it inside the yellow box (plate centre = world origin) or use "
                                       "Placement: Centre on Plate.")
            self.report({"WARNING"}, msg + ". Check the Scene Units setting.")
        cx, cy = (px0 + px1) / 2, (py0 + py1) / 2
        if keep:  # plate centre = world origin, model where it is
            tris_mm = tris_bu * factor + np.array([cx, cy, 0.0])
        else:     # centre on the plate and rest on it
            tris_mm = (tris_bu - np.array([(lo_bu[0] + hi_bu[0]) / 2, (lo_bu[1] + hi_bu[1]) / 2, lo_bu[2]])) * factor
            tris_mm += np.array([cx, cy, 0.0])

        job = Job()
        job.work_dir = tempfile.mkdtemp(prefix="bambu_slice_")
        stl = os.path.join(job.work_dir, "model.stl")
        write_binary_stl(stl, tris_mm)
        for kind in profiles.KINDS:
            with open(os.path.join(job.work_dir, kind + ".json"), "w", encoding="utf-8") as fh:
                json.dump(cli[kind], fh, indent=2)
        with open(os.path.join(job.work_dir, "overrides.json"), "w", encoding="utf-8") as fh:
            json.dump({"machine": machine, "process": s.process, "filament": s.filament,
                       "overrides": overrides, "active_settings": values}, fh, indent=2)

        job.out_3mf = os.path.join(job.work_dir, "output.gcode.3mf")
        job.log_path = os.path.join(job.work_dir, "bambu_cli.log")
        job.log_fh = open(job.log_path, "wb")
        args = build_cli_args(exe, job.work_dir, stl, prefs.extra_args if prefs else "")
        kwargs = {}
        if sys.platform.startswith("win"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            job.proc = subprocess.Popen(args, cwd=job.work_dir, stdout=job.log_fh, stderr=subprocess.STDOUT, **kwargs)
        except OSError as exc:
            job.log_fh.close()
            raise SliceError("Could not start Bambu Studio: %s" % exc)
        job.started = time.time()
        job.mm_to_bu = 1.0 / factor
        job.bbox_bu = (tuple(lo_bu), tuple(hi_bu))
        return job

    # -- modal ----------------------------------------------------------
    def modal(self, context, event):
        job = _job[0]
        if job is None:
            return self._finish(context, {"CANCELLED"})
        if event.type == "ESC":
            _kill(job)
            self._status(context, "Cancelled")
            return self._finish(context, {"CANCELLED"})
        if event.type != "TIMER":
            return {"PASS_THROUGH"}

        elapsed = time.time() - job.started
        s = context.scene.bambu
        if job.stage == "slicing":
            rc = job.proc.poll()
            lines = [ln.strip() for ln in tail(job.log_path, 2048).splitlines() if ln.strip()]
            s.status = "Slicing… %ds%s" % (elapsed, " – " + lines[-1][:60] if lines else "")
            _redraw()
            if rc is None:
                return {"RUNNING_MODAL"}
            job.log_fh.close()
            job.log_fh = None
            if rc != 0 or not os.path.exists(job.out_3mf):
                msg = " | ".join(tail(job.log_path, 1500).strip().splitlines()[-3:])
                try:  # Bambu Studio writes the real reason to result.json
                    with open(os.path.join(job.work_dir, "result.json"), encoding="utf-8") as fh:
                        msg = json.load(fh).get("error_string") or msg
                except (OSError, ValueError):
                    pass
                self.report({"ERROR"}, "Bambu Studio failed (exit %s): %s  [log: %s]" % (rc, msg, job.log_path))
                self._status(context, "Slicing failed")
                return self._finish(context, {"CANCELLED"}, keep_dir=True)
            try:
                gcode = unpack_gcode_3mf(job.out_3mf, job.work_dir)
            except (SliceError, zipfile.BadZipFile) as exc:
                self.report({"ERROR"}, str(exc))
                self._status(context, "Unpacking failed")
                return self._finish(context, {"CANCELLED"}, keep_dir=True)
            s.gcode_path = gcode
            job.stage = "parsing"
            job.parse_result = {"progress": 0.0}

            def work():
                try:
                    job.parse_result["tp"] = gcode_parser.parse_gcode(
                        gcode, progress=lambda f: job.parse_result.__setitem__("progress", f))
                except Exception as exc:  # noqa: BLE001
                    job.parse_result["error"] = str(exc)

            job.parse_thread = threading.Thread(target=work, daemon=True)
            job.parse_thread.start()
            return {"RUNNING_MODAL"}

        # parsing stage
        if job.parse_thread.is_alive():
            s.status = "Parsing G-code… %d%%" % (job.parse_result.get("progress", 0) * 100)
            _redraw()
            return {"RUNNING_MODAL"}
        if "error" in job.parse_result:
            self.report({"ERROR"}, "G-code parse failed: " + job.parse_result["error"])
            self._status(context, "Parse failed")
            return self._finish(context, {"CANCELLED"}, keep_dir=True)
        tp = job.parse_result["tp"]
        offset = gcode_parser.compute_alignment(tp, job.bbox_bu, job.mm_to_bu)
        install_toolpath(context.scene, tp, job.mm_to_bu, offset)
        info = tp.meta.get("total estimated time") or tp.meta.get("estimated printing time (normal mode)") or ""
        self._status(context, "Done: %d layers, %d segments %s" % (tp.n_layers, len(tp), info))
        self.report({"INFO"}, "G-code ready: %s" % s.gcode_path)
        return self._finish(context, {"FINISHED"}, keep_dir=True)

    def cancel(self, context):
        if _job[0]:
            _kill(_job[0])
        self._finish(context, {"CANCELLED"})

    def _status(self, context, text):
        context.scene.bambu.status = text

    def _finish(self, context, result, keep_dir=False):
        wm = context.window_manager
        if self._timer:
            wm.event_timer_remove(self._timer)
            self._timer = None
        job = _job[0]
        if job:
            _kill(job)
            prefs = properties.get_prefs(context)
            if not keep_dir and not (prefs and prefs.keep_temp_files):
                shutil.rmtree(job.work_dir, ignore_errors=True)
        _job[0] = None
        context.scene.bambu.busy = False
        _redraw()
        return result


def install_toolpath(scene, tp, mm_to_bu, offset):
    ps = scene.bambu_preview
    with gcode_parser.suspend_rebuild():
        ps.layer_min = 0
        ps.layer_max = max(tp.n_layers - 1, 0)
        ps.show = True
        for i in range(len(gcode_parser.FEATURES)):
            setattr(ps, "show_feat_%d" % i, True)
    gcode_parser.set_toolpath(tp, mm_to_bu, offset)


class BAMBU_OT_load_gcode(Operator):
    bl_idname = "bambu.load_gcode"
    bl_label = "Load G-code…"
    bl_description = "Preview an existing .gcode or .gcode.3mf file (placed at the selection, or the origin)"

    filepath: StringProperty(subtype="FILE_PATH")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        path = bpy.path.abspath(self.filepath)
        try:
            if path.lower().endswith(".3mf"):
                path = unpack_gcode_3mf(path, tempfile.mkdtemp(prefix="bambu_gcode_"))
            tp = gcode_parser.parse_gcode(path)
        except (OSError, SliceError, zipfile.BadZipFile) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        s = context.scene.bambu
        factor = mm_per_bu(context.scene, s.unit_mode)
        objs = [o for o in context.selected_objects if o.type == "MESH"]
        bbox = None
        if objs:
            import numpy as np

            t = collect_triangles(context, objs).reshape(-1, 3)
            bbox = (tuple(t.min(axis=0)), tuple(t.max(axis=0)))
        offset = gcode_parser.compute_alignment(tp, bbox, 1.0 / factor) if bbox else (0.0, 0.0, 0.0)
        s.gcode_path = path
        install_toolpath(context.scene, tp, 1.0 / factor, offset)
        return {"FINISHED"}


class BAMBU_OT_clear_preview(Operator):
    bl_idname = "bambu.clear_preview"
    bl_label = "Clear Preview"

    def execute(self, context):
        gcode_parser.clear()
        return {"FINISHED"}


class BAMBU_OT_show_all_layers(Operator):
    bl_idname = "bambu.show_all_layers"
    bl_label = "All Layers"

    def execute(self, context):
        tp = gcode_parser.toolpath()
        if tp:
            ps = context.scene.bambu_preview
            with gcode_parser.suspend_rebuild():
                ps.layer_min = 0
                ps.layer_max = max(tp.n_layers - 1, 0)
            gcode_parser.rebuild()
        return {"FINISHED"}


class BAMBU_OT_save_gcode(Operator):
    bl_idname = "bambu.save_gcode"
    bl_label = "Save G-code…"
    bl_description = "Copy the generated G-code to a location of your choice"

    filepath: StringProperty(subtype="FILE_PATH")

    def invoke(self, context, event):
        src = context.scene.bambu.gcode_path
        self.filepath = os.path.splitext(os.path.basename(src))[0] + ".gcode" if src else "model.gcode"
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        src = context.scene.bambu.gcode_path
        if not src or not os.path.exists(src):
            self.report({"ERROR"}, "No generated G-code available")
            return {"CANCELLED"}
        shutil.copyfile(src, bpy.path.abspath(self.filepath))
        return {"FINISHED"}


class BAMBU_OT_reload_profiles(Operator):
    bl_idname = "bambu.reload_profiles"
    bl_label = "Reload Profiles"
    bl_description = "Re-scan the Bambu Studio profile folder and reload the selected presets"

    def execute(self, context):
        properties.reload_profiles(context.scene)
        db = properties.get_db()
        if not db or db.is_empty():
            self.report({"WARNING"}, "No Bambu Studio profiles found – set the profiles folder in preferences")
        return {"FINISHED"}


class BAMBU_OT_reset_to_preset(Operator):
    bl_idname = "bambu.reset_to_preset"
    bl_label = "Reset to Preset"
    bl_description = "Discard manual changes and reload all values from the selected presets"

    def execute(self, context):
        properties.load_presets(context.scene.bambu)
        return {"FINISHED"}


classes = (
    BAMBU_OT_slice_selected,
    BAMBU_OT_load_gcode,
    BAMBU_OT_clear_preview,
    BAMBU_OT_show_all_layers,
    BAMBU_OT_save_gcode,
    BAMBU_OT_reload_profiles,
    BAMBU_OT_reset_to_preset,
)


def register():
    for c in classes:
        bpy.utils.register_class(c)


def unregister():
    job = _job[0]
    if job:
        _kill(job)
        shutil.rmtree(job.work_dir, ignore_errors=True)
        _job[0] = None
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
