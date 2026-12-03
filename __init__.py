"""Bambu Slicer – slice with the Bambu Studio CLI, preview G-code and render prints in Blender."""

if "bpy" in locals():  # support "Reload Scripts"
    import importlib

    for _m in ("profiles", "gcode_parser", "properties", "slicer", "ui", "threemf", "printrender"):
        if _m in locals():
            importlib.reload(locals()[_m])

import bpy
from bpy.props import BoolProperty, StringProperty
from bpy.types import AddonPreferences, Operator

from . import gcode_parser, printrender, profiles, properties, slicer, threemf, ui


def _paths_changed(self, context):
    properties.schedule_reload()


class BAMBU_OT_detect_paths(Operator):
    bl_idname = "bambu.detect_paths"
    bl_label = "Auto-detect"
    bl_description = "Look for Bambu Studio and its profile folder in the usual install locations"

    def execute(self, context):
        prefs = context.preferences.addons[__package__].preferences
        exe = profiles.detect_executable()
        prof = profiles.detect_profiles_dir(exe)
        prefs.executable_path = exe
        prefs.profiles_path = prof
        if not exe:
            self.report({"WARNING"}, "Bambu Studio executable not found – set it manually")
        if not prof:
            self.report({"WARNING"}, "Profiles folder (…/profiles/BBL) not found – set it manually")
        return {"FINISHED"}


class BambuPreferences(AddonPreferences):
    bl_idname = __package__

    executable_path: StringProperty(
        name="Bambu Studio Executable",
        description="Leave empty to auto-detect",
        subtype="FILE_PATH",
        update=_paths_changed,
    )
    profiles_path: StringProperty(
        name="Profiles Folder",
        description="The BBL folder (contains machine/, process/, filament/) or one of its parents. "
        "Leave empty to auto-detect",
        subtype="DIR_PATH",
        update=_paths_changed,
    )
    extra_args: StringProperty(
        name="Extra CLI Arguments",
        description="Appended to the slicing command, e.g. --arrange 1",
    )
    keep_temp_files: BoolProperty(
        name="Keep Temporary Files",
        description="Keep the STL, JSON presets, log and G-code of successful runs in the temp folder",
        default=False,
    )

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, "executable_path")
        layout.prop(self, "profiles_path")
        exe = profiles.detect_executable()
        det_root = profiles.detect_profiles_dir(self.executable_path or exe)
        box = layout.box()
        box.label(text="Detected executable: %s" % (exe or "not found"), icon="CHECKMARK" if exe else "ERROR")
        box.label(text="Detected profiles: %s" % (det_root or "not found"), icon="CHECKMARK" if det_root else "ERROR")
        row = layout.row()
        row.operator("bambu.detect_paths", icon="VIEWZOOM")
        row.operator("bambu.reload_profiles", icon="FILE_REFRESH")
        layout.prop(self, "extra_args")
        layout.prop(self, "keep_temp_files")


_classes = (BAMBU_OT_detect_paths, BambuPreferences)


def register():
    for c in _classes:
        bpy.utils.register_class(c)
    properties.register()
    slicer.register()
    ui.register()
    printrender.register()
    gcode_parser.register_handler()


def unregister():
    gcode_parser.unregister_handler()
    printrender.unregister()
    ui.unregister()
    slicer.unregister()
    properties.unregister()
    for c in reversed(_classes):
        bpy.utils.unregister_class(c)
