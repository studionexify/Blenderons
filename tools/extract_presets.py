"""Developer tool: turn sample G-code / .gcode.3mf files into bundled preset JSON files.

Usage:
  python3 tools/extract_presets.py --shape A1.gcode.3mf FILE [FILE ...]

``--shape`` is a Bambu Studio .gcode.3mf: its project_settings.config tells which keys are
lists and which are scalars, and which keys Bambu Studio knows at all (unknown keys, e.g.
Orca-only ones, are dropped).  Output goes to ../custom_profiles/{machine,process,filament}.
"""
import argparse, json, os, re, sys, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(os.path.dirname(HERE), "custom_profiles")

FILAMENT_KEYS = {
    "nozzle_temperature", "nozzle_temperature_initial_layer", "nozzle_temperature_range_low",
    "nozzle_temperature_range_high", "fan_max_speed", "fan_min_speed", "fan_cooling_layer_time",
    "close_fan_the_first_x_layers", "full_fan_speed_layer", "overhang_fan_speed", "overhang_fan_threshold",
    "slow_down_min_speed", "slow_down_layer_time", "reduce_fan_stop_start_freq", "enable_pressure_advance",
    "pressure_advance", "required_nozzle_HRC", "temperature_vitrification", "additional_cooling_fan_speed",
    "activate_air_filtration", "during_print_exhaust_fan_speed", "complete_print_exhaust_fan_speed",
    "support_material_interface_fan_speed", "dont_slow_down_outer_wall", "default_filament_colour",
    "idle_temperature", "chamber_temperatures", "adaptive_pressure_advance", "slow_down_for_layer_cooling",
}
MACHINE_PREFIX = ("machine_", "printer_", "extruder_", "retract", "deretraction", "z_hop", "thumbnail",
                  "bed_custom", "bed_exclude", "printable_", "nozzle_diameter", "nozzle_type", "nozzle_volume",
                  "nozzle_hrc", "host_type", "scan_first", "use_relative_e", "use_firmware", "wipe",
                  "long_retractions", "travel_slope", "auxiliary_fan", "support_air_filtration",
                  "support_chamber", "cooling_filter", "silent_mode", "change_filament_gcode",
                  "layer_change_gcode", "before_layer_change_gcode", "time_lapse_gcode", "template_custom_gcode",
                  "default_filament_profile", "default_print_profile", "curr_bed_type", "high_current",
                  "disable_m73", "emit_machine", "gcode_flavor", "single_extruder", "purge_in_prime",
                  "enable_filament_ramming", "preferred_orientation", "head_wrap", "hotend_cooling",
                  "fan_kickstart", "fan_speedup", "min_layer_height", "max_layer_height", "extra_loading_move",
                  "bbl_", "pellet", "cooling_tube", "parking_pos", "support_multi_bed", "z_offset")
SKIP = {"name", "from", "inherits", "version", "print_settings_id", "printer_settings_id", "filament_settings_id",
        "compatible_printers", "compatible_printers_condition"}


def kind_of(key):
    if key.startswith("filament_") or key in FILAMENT_KEYS or re.search(r"_plate_temp(_initial_layer)?$", key):
        return "filament"
    if key.startswith(MACHINE_PREFIX):
        return "machine"
    return "process"


def read_config_block(text):
    cfg, on = {}, False
    for line in text.splitlines():
        if line.startswith("; CONFIG_BLOCK_START"):
            on = True
        elif line.startswith("; CONFIG_BLOCK_END"):
            break
        elif on and line.startswith("; ") and " = " in line or (on and line.rstrip().endswith(" =")):
            k, _, v = line[2:].partition(" =")
            cfg[k.strip()] = v.strip()
    return cfg


def unesc(s):
    return s.replace("\\n", "\n").replace('\\"', '"')


def convert(key, raw, shape):
    ref = shape[key]
    if isinstance(ref, str):
        return unesc(raw)
    if key == "bed_exclude_area" and raw in ("", "0x0"):
        return []
    if raw == "":
        return []
    if '"' in raw:
        items = [unesc(m) for m in re.findall(r'"((?:[^"\\]|\\.)*)"', raw)]
    elif any(e and not re.fullmatch(r"[-\d.eE+]+(x[-\d.eE+]+)?|nil", e) for e in ref) or ";" in raw:
        items = raw.split(";")
    else:
        items = raw.split(",")
    return items


def build(cfg, shape, single_extruder):
    out = {"machine": {}, "process": {}, "filament": {}}
    for key, raw in cfg.items():
        if key in SKIP or key not in shape:
            continue
        val = convert(key, raw, shape)
        if single_extruder and isinstance(val, list) and len(val) == 4 and len(shape[key]) in (1, 2):
            val = val[:1]
        out[kind_of(key)][key] = val
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shape", required=True)
    ap.add_argument("files", nargs="+")
    a = ap.parse_args()
    with zipfile.ZipFile(a.shape) as z:
        shape = json.loads(z.read("Metadata/project_settings.config"))
    for path in a.files:
        if path.endswith(".3mf"):
            with zipfile.ZipFile(path) as z:
                text = z.read("Metadata/plate_1.gcode").decode("utf-8", "replace")
        else:
            text = open(path, encoding="utf-8", errors="replace").read()
        cfg = read_config_block(text)
        multi = len(cfg.get("nozzle_diameter", "0.4").split(",")) > 1
        parts = build(cfg, shape, single_extruder=multi)
        m_name = cfg["printer_settings_id"]
        p_name = cfg["print_settings_id"]
        f_name = re.findall(r'"([^"]+)"', cfg["filament_settings_id"])[0] if '"' in cfg["filament_settings_id"] else cfg["filament_settings_id"].split(";")[0]
        meta = {
            "machine": dict(type="machine", name=m_name, instantiation="true", printer_model=cfg["printer_model"],
                            printer_variant=cfg.get("printer_variant", "0.4")),
            "process": dict(type="process", name=p_name, instantiation="true", compatible_printers=[m_name]),
            "filament": dict(type="filament", name=f_name, instantiation="true", compatible_printers=[m_name]),
        }
        for kind in meta:
            d = dict(parts[kind]); d.update(meta[kind]); d["from"] = "User"
            os.makedirs(os.path.join(OUT, kind), exist_ok=True)
            fn = re.sub(r"[^\w.@() -]+", "_", d["name"]) + ".json"
            with open(os.path.join(OUT, kind, fn), "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=1, sort_keys=True)
            print(kind, "->", fn, len(d), "keys")
        pa = parts["machine"].get("printable_area"), parts["machine"].get("printable_height")
        print("  ", m_name, "area", pa, "multi-extruder collapsed" if multi else "")


if __name__ == "__main__":
    main()
