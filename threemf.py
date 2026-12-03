"""3MF reader (no bpy), ported from NexSpiro src/io/threemf.ts – keep the two in step.

Reads the start part named in _rels/.rels and every model file its components point at (Bambu / Orca projects
keep each object in 3D/Objects/object_N.model, all with object id 1), applying component and build-item
transforms. Returns one triangle soup per printable build item, in millimetres, Z up.

Colour, in the order it is looked for:
 - painted colour per triangle: Orca / Bambu `paint_color`, PrusaSlicer `slic3rpe:mmu_segmentation`
   (a hex-coded triangle-split tree; split triangles are cut the way the slicer cut them);
 - the filament of each part / object from Metadata/model_settings.config or Slic3r_PE_model.config;
 - core 3MF materials: <basematerials> / <m:colorgroup> referenced by pid / p1.
Slots are 1-based per triangle (0 = the object's own filament); `colors` lists the filament colours.
"""
import json
import re
import zipfile

IDENT = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)  # 3x4 affine, 3MF order (row vectors)
_ATTR = re.compile(r'([\w:.-]+)\s*=\s*("([^"]*)"|\'([^\']*)\')')


def _parse_mat(s):
    try:
        v = [float(x) for x in (s or "").split()]
    except ValueError:
        return IDENT
    return tuple(v) if len(v) == 12 else IDENT


def _mul(a, b):
    """a then b."""
    r = [0.0] * 12
    for i in range(4):
        for j in range(3):
            s = b[9 + j] if i == 3 else 0.0
            for k in range(3):
                s += (a[9 + k] if i == 3 else a[i * 3 + k]) * b[k * 3 + j]
            r[i * 3 + j] = s
    return tuple(r)


def _attrs(tag):
    return {m.group(1): m.group(3) if m.group(3) is not None else (m.group(4) or "") for m in _ATTR.finditer(tag)}


def _at(a, name):
    """Attribute by local name (ignores the namespace prefix)."""
    if name in a:
        return a[name]
    for k, v in a.items():
        if k.split(":")[-1] == name:
            return v
    return None


def _elements(xml, name, start=0, end=None):
    """Every element <name ...> (any prefix): (attrs, tag start, (inner start, inner end) or None)."""
    end = len(xml) if end is None else end
    rx = re.compile(r"<(?:[\w.-]+:)?%s(?=[\s/>])" % name)
    pos = start
    while True:
        m = rx.search(xml, pos)
        if not m or m.start() >= end:
            return
        close = xml.find(">", m.start())
        if close < 0:
            return
        head = xml[m.start():close + 1]
        inner = None
        pos = close + 1
        if not head.endswith("/>"):
            prefix = m.group(0)[1:len(m.group(0)) - len(name)]
            c = xml.find("</%s%s>" % (prefix, name), close)
            inner = (close + 1, end if c < 0 else c)
            pos = end if c < 0 else c
        yield _attrs(head), m.start(), inner


def _unesc(s):
    return s.replace("&quot;", '"').replace("&apos;", "'").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


# ---------- painted colour (TriangleSelector serialisation) ----------
def _reader(code):
    pos = [len(code) - 1]

    def nxt():
        if pos[0] < 0:
            return 0
        c = code[pos[0]]
        pos[0] -= 1
        try:
            return int(c, 16)
        except ValueError:
            return 0

    return nxt, pos


def paint_state(code):
    """The colour that covers most of a painted triangle (read from the end, one hex digit at a time:
    low 2 bits = split sides, high 2 bits = state, 3 = next digit + 3)."""
    if not code:
        return 0
    nxt, _ = _reader(code)
    area = {}

    def walk(share):
        d = nxt()
        split = d & 3
        if split:
            for _ in range(split + 1):
                walk(share / (split + 1))
            return
        st = d >> 2
        if st == 3:
            st = nxt() + 3
        area[st] = area.get(st, 0) + share

    try:
        walk(1.0)
    except RecursionError:
        return 0
    best, best_a = 0, 0.0
    for st, a in area.items():
        if a > best_a + 1e-9 or (abs(a - best_a) < 1e-9 and st > best):
            best, best_a = st, a
    return best


def _mid(a, b):
    return ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2)


def paint_split(code, v0, v1, v2, out):
    """A painted triangle cut the way the painting slicer cut it: appends (p0, p1, p2, state) per leaf."""
    nxt, pos = _reader(code)

    def walk(a, b, c):
        d = nxt()
        split = d & 3
        if not split:
            st = d >> 2
            if st == 3:
                while True:
                    x = nxt()
                    st += x
                    if not (x == 15 and pos[0] >= 0):
                        break
            out.append((a, b, c, st))
            return
        sp = d >> 2
        r = (a, b, c)
        w0, w1, w2 = r[sp % 3], r[(sp + 1) % 3], r[(sp + 2) % 3]
        if split == 1:
            m = _mid(w1, w2)
            kids = [(w0, w1, m), (m, w2, w0)]
        elif split == 2:
            m0, m1 = _mid(w0, w1), _mid(w2, w0)
            kids = [(w0, m0, m1), (m0, w1, m1), (w1, w2, m1)]
        else:
            m0, m1, m2 = _mid(w0, w1), _mid(w1, w2), _mid(w2, w0)
            kids = [(w0, m0, m2), (m0, w1, m1), (m1, w2, m2), (m0, m1, m2)]
        for k in reversed(kids):  # stored last-first
            walk(*k)

    walk(v0, v1, v2)


# ---------- reader ----------
_VERT = re.compile(r"<(?:[\w.-]+:)?vertex\s([^>]*)>")
_TRI = re.compile(r"<(?:[\w.-]+:)?triangle\s([^>]*)>")
_MESH = re.compile(r"<(?:[\w.-]+:)?(mesh|components)[\s>]")


def read_3mf(path_or_file):
    """Returns {"objects": [{"name", "soup": [x,y,z,...] (9 floats per triangle, mm), "slots": [int per tri]
    or None, "filament": 0-based int or None}], "colors": ["#rrggbb", ...]}."""
    with zipfile.ZipFile(path_or_file) as z:
        names = {n.lower(): n for n in z.namelist()}

        def text(p):
            n = names.get(p.lstrip("/").lower())
            return z.read(n).decode("utf-8", "replace") if n else None

        root_path = "3D/3dmodel.model"
        rels = text("_rels/.rels")
        if rels:
            for a, _, _ in _elements(rels, "Relationship"):
                if re.search(r"3dmodel$", a.get("Type", ""), re.I) and a.get("Target"):
                    root_path = a["Target"].lstrip("/")
                    break

        colors = []
        proj = text("Metadata/project_settings.config")
        if proj:
            try:
                j = json.loads(proj)
                c = j.get("filament_colour") or j.get("filament_color")
                if isinstance(c, list):
                    colors += [str(x) for x in c]
            except (ValueError, AttributeError):
                pass
        if not colors:
            m = re.search(r";\s*extruder_colour\s*=\s*(.+)", text("Metadata/Slic3r_PE.config") or "")
            if m:
                colors += [s.strip() for s in m.group(1).split(";") if s.strip().startswith("#")]

        docs = {}

        def load(path):
            key = path.lstrip("/").lower()
            if key in docs:
                return docs[key]
            xml = text(path)
            if xml is None:
                raise ValueError("3MF is missing %s" % path.lstrip("/"))
            objs = {a["id"]: (a, inner) for a, _, inner in _elements(xml, "object") if a.get("id")}
            mats = {}
            for a, _, inner in _elements(xml, "basematerials"):
                if a.get("id") and inner:
                    mats[a["id"]] = [(b.get("displaycolor") or "#808080")[:7] for b, _, _ in _elements(xml, "base", *inner)]
            for a, _, inner in _elements(xml, "colorgroup"):
                if a.get("id") and inner:
                    mats[a["id"]] = [(b.get("color") or "#808080")[:7] for b, _, _ in _elements(xml, "color", *inner)]
            d = {"xml": xml, "objects": objs, "materials": mats}
            docs[key] = d
            return d

        root = load(root_path)

        obj_fil, part_fil, skip, obj_name = {}, {}, set(), {}
        ms = text("Metadata/model_settings.config") or text("Metadata/Slic3r_PE_model.config")
        if ms:
            for a, _, inner in _elements(ms, "object"):
                if not inner:
                    continue
                oid = a.get("id")
                ranges = []
                for pa, _, pin in _elements(ms, "part", *inner):
                    if not pin:
                        continue
                    ranges.append(pin)
                    key = "%s/%s" % (oid, pa.get("id"))
                    if pa.get("subtype") and pa["subtype"] != "normal_part":
                        skip.add(key)  # modifiers, negative volumes, support blockers are not printed
                    for md, _, _ in _elements(ms, "metadata", *pin):
                        k, v = md.get("key"), md.get("value")
                        if k == "name" and v:
                            obj_name[oid] = _unesc(v)
                        if k == "extruder" and v and float(v) > 0:
                            part_fil[key] = int(float(v))
                        if k == "volume_type" and v and v != "ModelPart":
                            skip.add(key)
                for md, st, _ in _elements(ms, "metadata", *inner):
                    if any(r0 <= st < r1 for r0, r1 in ranges):
                        continue
                    k, v = md.get("key"), md.get("value")
                    if k == "name" and v:
                        obj_name[oid] = _unesc(v)
                    if k == "extruder" and v and float(v) > 0:
                        obj_fil[oid] = int(float(v))

        mat_slot = {}

        def slot_of(c):
            key = c.lower()
            if key not in mat_slot:
                k = next((i for i, x in enumerate(colors) if x.lower()[:7] == key), -1)
                if k < 0:
                    colors.append(c)
                    k = len(colors) - 1
                mat_slot[key] = k + 1
            return mat_slot[key]

        def collect(doc, oid, m, slot, top, pos, col, state):
            ob = doc["objects"].get(oid)
            if not ob or not ob[1]:
                return ""
            a, (b0, b1) = ob
            if re.match(r"^(other|support)$", a.get("type", "")) or "%s/%s" % (top, oid) in skip:
                return ""
            xml = doc["xml"]
            pid, pindex = a.get("pid"), a.get("pindex")
            obj_mat = doc["materials"][pid][int(pindex or 0)] if pid in doc["materials"] else None
            own = part_fil.get("%s/%s" % (top, oid)) or (obj_fil.get(oid) if doc is root else None)
            base = own or (slot_of(obj_mat) if obj_mat else slot)
            first = _MESH.search(xml, b0)
            if first and first.start() < b1 and first.group(1) == "mesh":
                v_end = xml.find("triangles", b0)
                lim = b1 if v_end < 0 else v_end
                vs = []
                for v in _VERT.finditer(xml, b0, lim):
                    va = _attrs(v.group(1))
                    vs.append((float(va["x"]), float(va["y"]), float(va["z"])))
                tv = [(x * m[0] + y * m[3] + z * m[6] + m[9], x * m[1] + y * m[4] + z * m[7] + m[10],
                       x * m[2] + y * m[5] + z * m[8] + m[11]) for x, y, z in vs]
                for t in _TRI.finditer(xml, b0 if v_end < 0 else v_end, b1):
                    ta = _attrs(t.group(1))
                    p0, p1, p2 = tv[int(ta["v1"])], tv[int(ta["v2"])], tv[int(ta["v3"])]
                    paint = _at(ta, "paint_color") or _at(ta, "mmu_segmentation")
                    if paint and len(paint) > 1:
                        leaves = []
                        paint_split(paint, p0, p1, p2, leaves)
                        for q0, q1, q2, st in leaves:
                            pos.extend((*q0, *q1, *q2))
                            c = st or base
                            state["any"] |= bool(c)
                            col.append(min(255, c))
                        continue
                    pos.extend((*p0, *p1, *p2))
                    c = 0
                    if paint:
                        c = paint_state(paint)
                    elif ta.get("pid") in doc["materials"]:
                        g = doc["materials"][ta["pid"]]
                        i = int(ta.get("p1") or pindex or 0)
                        if i < len(g):
                            c = slot_of(g[i])
                    c = c or base
                    state["any"] |= bool(c)
                    col.append(min(255, c))
            for ca, _, _ in _elements(xml, "component", b0, b1):
                path = _at(ca, "path")
                sub = load(path) if path else doc
                collect(sub, ca.get("objectid"), _mul(_parse_mat(ca.get("transform")), m), base, top, pos, col, state)
            return _unesc(a.get("name", ""))

        objects = []
        for a, _, _ in list(_elements(root["xml"], "item")):
            if a.get("printable") == "0":
                continue
            oid = a.get("objectid")
            pos, col, state = [], [], {"any": False}
            name = collect(root, oid, _parse_mat(a.get("transform")), 0, oid, pos, col, state)
            if not pos:
                continue
            o = {"name": obj_name.get(oid) or name or "Object %d" % (len(objects) + 1), "soup": pos, "slots": None, "filament": None}
            if state["any"]:
                used = set(col)
                if len(used) == 1:
                    o["filament"] = max(0, used.pop() - 1)
                else:
                    o["slots"] = col
            objects.append(o)
        if not objects:
            raise ValueError("3MF contains no printable meshes.")
        return {"objects": objects, "colors": [c[:7] if re.match(r"^#[0-9a-fA-F]{6}", c) else "#808080" for c in colors]}
