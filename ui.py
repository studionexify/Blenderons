"""N-panel UI: 3D Viewport sidebar, tab "Bambu Slicer"."""

import bpy
from bpy.types import Panel

from . import gcode_parser, profiles, properties

CATEGORY = "Bambu Slicer"


class _Base:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = CATEGORY


class BAMBU_PT_main(_Base, Panel):
    bl_idname = "BAMBU_PT_main"
    bl_label = "Bambu Slicer"

    def draw(self, context):
        layout = self.layout
        s = context.scene.bambu
        db = properties.get_db()

        if not db or db.is_empty():
            box = layout.box()
            box.label(text="No Bambu Studio profiles found", icon="ERROR")
            box.operator("bambu.reload_profiles", icon="FILE_REFRESH")
            box.operator("preferences.addon_show", text="Open Preferences", icon="PREFERENCES").module = __package__
            return

        col = layout.column(align=True)
        col.use_property_split = True
        col.use_property_decorate = False
        col.prop(s, "model")
        col.prop(s, "nozzle")
        col.prop(s, "material")
        col.prop(s, "filament", text="Filament")
        col.prop(s, "process", text="Process")
        col.prop(s, "unit_mode", text="Units")
        col.prop(s, "placement")
        col.prop(s, "show_volume")
        row = layout.row(align=True)
        row.operator("bambu.reset_to_preset", icon="LOOP_BACK")
        row.operator("bambu.reload_profiles", text="", icon="FILE_REFRESH")

        a = s.bed_area
        box = layout.box()
        box.label(text="Build volume: %g × %g × %g mm" % (a[2] - a[0], a[3] - a[1], s.bed_height), icon="MESH_CUBE")
        bb = gcode_parser.selection_bbox_bu(context.selected_objects)
        if bb:
            us = context.scene.unit_settings
            mm = 1.0 if (s.unit_mode == "MM" or us.system == "NONE") else us.scale_length * 1000.0
            fits, size, over = gcode_parser.volume_check(bb, a, s.bed_height, mm, s.placement == "KEEP")
            box.label(text="Model: %.1f × %.1f × %.1f mm" % size)
            if fits:
                box.label(text="Fits on the plate", icon="CHECKMARK")
            else:
                box.alert = True
                box.label(text="Out of bounds by %.1f mm" % over, icon="ERROR")

        layout.separator()
        col = layout.column()
        col.scale_y = 1.6
        col.operator("bambu.slice_selected", icon="MOD_BUILD")
        if s.busy:
            layout.label(text=s.status or "Working…", icon="SORTTIME")
            layout.label(text="Press Esc over the viewport to cancel", icon="INFO")
        elif s.status:
            layout.label(text=s.status, icon="CHECKMARK" if s.status.startswith("Done") else "INFO")
        if s.gcode_path and not s.busy:
            layout.operator("bambu.save_gcode", icon="EXPORT")


def _make_group_panel(gid, label):
    specs = [sp for sp in profiles.SETTINGS if sp["group"] == gid]

    def draw(self, context):
        s = context.scene.bambu
        col = self.layout.column(align=True)
        col.use_property_split = True
        col.use_property_decorate = False
        for sp in specs:
            sub = col
            if gid == "support" and sp["key"] != "enable_support":
                sub = col.column(align=True)
                sub.active = s.enable_support
            sub.prop(s, sp["key"], text=sp["label"])

    return type(
        "BAMBU_PT_" + gid,
        (_Base, Panel),
        {
            "bl_idname": "BAMBU_PT_" + gid,
            "bl_label": label,
            "bl_parent_id": "BAMBU_PT_main",
            "bl_options": {"DEFAULT_CLOSED"},
            "draw": draw,
        },
    )


class BAMBU_PT_preview(_Base, Panel):
    bl_idname = "BAMBU_PT_preview"
    bl_label = "Toolpath Preview"

    def draw_header(self, context):
        self.layout.prop(context.scene.bambu_preview, "show", text="")

    def draw(self, context):
        layout = self.layout
        ps = context.scene.bambu_preview
        tp = gcode_parser.toolpath()
        layout.operator("bambu.load_gcode", icon="FILE_FOLDER")
        if not tp:
            layout.label(text="Slice a mesh to see its toolpath", icon="INFO")
            return
        n = max(tp.n_layers - 1, 0)
        stats = gcode_parser._state.get("stats", {})
        layout.label(text="%d layers · %d/%d segments" % (tp.n_layers, stats.get("segments", 0), stats.get("total", 0)))
        for k, v in tp.meta.items():
            if "estimated" in k or "filament" in k:
                layout.label(text="%s: %s" % (k.capitalize(), v))

        col = layout.column(align=True)
        col.use_property_split = True
        col.prop(ps, "layer_min")
        col.prop(ps, "layer_max")
        col.label(text="Layers 0 – %d" % n)
        layout.operator("bambu.show_all_layers", icon="VIEWZOOM")
        col = layout.column(align=True)
        col.use_property_split = True
        col.prop(ps, "color_mode")
        col.prop(ps, "line_width")
        col.prop(ps, "show_travel")
        box = layout.box()
        box.label(text="Features")
        grid = box.grid_flow(columns=1, align=True)
        for i in gcode_parser.present_feature_ids():
            name = gcode_parser.FEATURES[i][0]
            grid.prop(ps, "show_feat_%d" % i, text=name)
        layout.operator("bambu.clear_preview", icon="X")


classes = [BAMBU_PT_main]
classes += [_make_group_panel(gid, label) for gid, label in profiles.GROUPS]
classes.append(BAMBU_PT_preview)


def register():
    for c in classes:
        bpy.utils.register_class(c)


def unregister():
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
