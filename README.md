# Bambu Slicer (Blender 4.2+ extension)

Slices the selected mesh with the Bambu Studio CLI and previews the G-code toolpath in the 3D viewport
(N-panel → **Bambu Slicer**).

- Install: zip the repo root (`blender build` / `blender --command extension build`) or *Install from Disk*.
- Preferences: executable + profiles folder (`…/profiles/BBL`, or the copy in Bambu Studio's config dir
  `…/BambuStudio/system/BBL`). Both are auto-detected when empty.
- Tests (no Blender required): `python3 tests/test_core.py`

Status: unit-tested outside Blender only; not yet run against a real Bambu Studio CLI.

## Print Render (N-panel → **Print Render**)

Product renders of 3D-printed parts in Cycles: grey studio sweep, soft overhead + front light, true filament colours
(Khronos PBR Neutral view transform) and real layer lines.

1. **Import 3MF (coloured)** (also *File → Import*): Modeller, NexSpiro, Bambu Studio, Orca and PrusaSlicer files,
   painted colours included. One material per filament colour. For other meshes (STL, OBJ…), select them and
   press **Make Selected Printed** (keeps their colours).
2. Set **Finish** (PLA matte / satin / silk, PETG), **Layer** and **Line** width to match the print.
3. **Add Render Props**: backdrop, lights and camera. Move the model where you want it first.
4. **Preview**: a quick draft of one view opens in the render window. This unlocks **Render**.
5. **Render**: one view at a time in the render window, with a progress bar in the panel and the status bar.
   Pick a **Size** and **Quality** (choose *Custom* for samples, noise threshold and denoise). PNGs go next to the
   .blend (`//renders/`) plus a contact sheet. Esc in the render window stops the run.

Layer lines are a shader on the object's local Z (the 3MF build direction): beads on walls, 45° lines on top
faces, smooth bottoms. They fade out once a layer is smaller than about a pixel, so zoomed-out shots stay clean and
close-ups show every line. Pick a bigger **Size** to see them in wider shots.

Headless, a whole folder at once:

```
blender -b -P tools/print_render_cli.py -- part.3mf other.3mf --out renders --quality final --views hero,front,side,top,detail
```

Speed: Cycles uses a GPU when it has one (OptiX, CUDA, HIP, Metal, oneAPI) and the CPU otherwise. Intel UHD
graphics are not supported by Cycles, so those laptops render on the CPU: use **Draft** to check a scene, then
**Web** for marketplace images (the default: 1600 px). **Final** is cleaner but slower.
