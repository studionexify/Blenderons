# Bambu Slicer (Blender 4.2+ extension)

Slices the selected mesh with the Bambu Studio CLI and previews the G-code toolpath in the 3D viewport
(N-panel → **Bambu Slicer**).

- Install: zip the repo root (`blender build` / `blender --command extension build`) or *Install from Disk*.
- Preferences: executable + profiles folder (`…/profiles/BBL`, or the copy in Bambu Studio's config dir
  `…/BambuStudio/system/BBL`). Both are auto-detected when empty.
- Tests (no Blender required): `python3 tests/test_core.py`

Status: unit-tested outside Blender only; not yet run against a real Bambu Studio CLI.
