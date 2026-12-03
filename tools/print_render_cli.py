"""Headless print renders.

    blender -b -P tools/print_render_cli.py -- model.3mf [more.3mf ...] [--out DIR] [--quality draft|final]
        [--views hero,front,side,top,back,detail] [--layer 0.2] [--line 0.42] [--finish matte|satin|silk|petg]
        [--aspect 4:3] [--size 2000] [--lens 70]

Each file is rendered in a fresh scene: <out>/<file>_<view>.png plus <file>_sheet.png.
"""
import argparse
import importlib.util
import os
import sys

import bpy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_package():
    spec = importlib.util.spec_from_file_location("print_render_pkg", os.path.join(ROOT, "__init__.py"), submodule_search_locations=[ROOT])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules["print_render_pkg"] = pkg
    spec.loader.exec_module(pkg)
    return pkg.printrender


def main(argv):
    pr = load_package()
    ap = argparse.ArgumentParser(prog="print_render_cli")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--out", default="renders")
    ap.add_argument("--quality", default="final", choices=["draft", "final"])
    ap.add_argument("--views", default="hero,front,side,top,detail")
    ap.add_argument("--layer", type=float, default=0.2)
    ap.add_argument("--line", type=float, default=0.42)
    ap.add_argument("--finish", default="matte", choices=[k.lower() for k in pr.FINISHES])
    ap.add_argument("--aspect", default="4:3", choices=list(pr.ASPECTS))
    ap.add_argument("--size", type=int, default=2000)
    ap.add_argument("--lens", type=float, default=70.0)
    a = ap.parse_args(argv)
    bad = [v for v in a.views.split(",") if v not in pr.VIEWS]
    if bad:
        ap.error("unknown view(s): %s" % ", ".join(bad))

    s = pr.Defaults()
    s.quality, s.finish, s.aspect = a.quality.upper(), a.finish.upper(), a.aspect
    s.layer_height, s.line_width, s.long_edge, s.lens = a.layer, a.line, a.size, a.lens
    s.output_dir = os.path.abspath(a.out)
    for v in pr.VIEWS:
        setattr(s, "view_" + v, v in a.views.split(","))

    for f in a.files:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        scene = bpy.context.scene
        pr.import_3mf(os.path.abspath(f), s, scene)
        name = os.path.splitext(os.path.basename(f))[0]
        for path in pr.render_views(s, scene, name, progress=lambda i, n, v: print("[%s] view %d/%d: %s" % (name, i + 1, n, v), flush=True)):
            print("wrote", path, flush=True)


if __name__ == "__main__":
    main(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
