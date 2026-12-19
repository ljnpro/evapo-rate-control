"""Isolated subsystem plates for the dashboard's focus view (offline pipeline).

Run INSIDE the Blender session that has `Evapo-Rate-Current-Assembly.blend`
open read-only (use_scripts=False) AFTER the chamber pipeline module has been
loaded and `setup_hero()` has reproduced the hero camera:

    import runpy
    ns = runpy.run_path(r"<source>/tools/opus-blender-chamber.py")
    ns["guard"](); ns["setup_hero"]()
    bpy.app.driver_namespace["opus"] = ns
    fx = runpy.run_path(r"<source>/tools/opus-blender-focus.py")
    fx["run_all"]()

Why this works: every `Subsystem - X` collection holds exactly that
subsystem's parts at their assembly transforms (same objects as the dedicated
Heating/Cooling/Drying/Humidification .blend files). Rendering only that
collection through the unchanged hero camera gives a plate that is pixel
aligned with the overview plate, so the UI can dissolve everything else away
while the selected subsystem stays exactly in place, then push in on a crop
rendered at 2-3x the overview density so it is sharp full screen.

Never saves the .blend; writes only under app/assets/evapo-rate-runtime/chamber.
"""
import json
import math
import os
import time

import bpy
from mathutils import Vector

KEYS = {
    "heating": "Subsystem - Heating",
    "cooling": "Subsystem - Cooling",
    "drying": "Subsystem - Drying",
    "humidifying": "Subsystem - Humidification",
}
LONG_SIDE = 1760                         # focus crop long side, pixels
CANVAS = (242 / 255, 242 / 255, 244 / 255)   # UI canvas #F2F2F4 (display-referred)
SUBJECT_PAD = 0.012                      # camera-fit margin around the parts (normalized y units)
CROP_PAD = 0.055                         # image margin for shadow / glow falloff


def chamber():
    return bpy.app.driver_namespace["opus"]


def subsystem_objects(key):
    app = set(o.name for o in chamber()["apparatus_objects"]())
    return [o for o in bpy.data.collections[KEYS[key]].all_objects if o.type == "MESH" and o.name in app]


class Isolated:
    """Hide every render-visible apparatus mesh outside one subsystem."""

    def __init__(self, key):
        self.key = key
        self.saved = []

    def __enter__(self):
        keep = set(o.name for o in subsystem_objects(self.key))
        for o in chamber()["apparatus_objects"]():
            if o.name not in keep:
                self.saved.append(o)
                o.hide_render = True
        return self

    def __exit__(self, *exc):
        for o in self.saved:
            o.hide_render = False
        self.saved = []
        return False


def _aspect():
    W, H = chamber()["HERO_RES"]
    return W / H


def subject_rect(key):
    x0, y0, x1, y1 = chamber()["projected_bounds"](subsystem_objects(key))
    a = _aspect()
    p = SUBJECT_PAD
    return [x0 - p / a, y0 - p, x1 + p / a, y1 + p]


def _extra_regions(key, anchors):
    """Plate regions an effect occupies beyond the parts (mist plume etc.)."""
    if key == "humidifying":
        pts = anchors["humidifying"]["into_chamber"] + anchors["humidifying"]["anchors"]
        return [[min(p[0] for p in pts) - 0.03, min(p[1] for p in pts) - 0.03,
                 max(p[0] for p in pts) + 0.03, max(p[1] for p in pts) + 0.05]]
    if key == "heating":
        p = anchors["heating"]["into_chamber"]
        return [[p[0] - 0.03, p[1] - 0.05, p[0] + 0.03, p[1] + 0.01]]
    return []


def crop_plan(key, anchors):
    """Pixel-aligned crop (normalized) and render scale for one subsystem."""
    W, H = chamber()["HERO_RES"]
    s = subject_rect(key)
    rects = [s] + _extra_regions(key, anchors)
    u = [min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects)]
    a = _aspect()
    c = [u[0] - CROP_PAD / a, u[1] - CROP_PAD, u[2] + CROP_PAD / a, u[3] + CROP_PAD]
    c = [max(0.0, c[0]), max(0.0, c[1]), min(1.0, c[2]), min(1.0, c[3])]
    scale = LONG_SIDE / max((c[2] - c[0]) * W, (c[3] - c[1]) * H)
    # Exact 2:1 so the projection matches the overview plate (sensor fit is horizontal).
    RX = 2 * int(round(W * scale / 2))
    RY = RX * H // W
    # Snap the border to whole output pixels so the image rect is exact.
    px0, px1 = math.floor(c[0] * RX), math.ceil(c[2] * RX)
    py0, py1 = math.floor(c[1] * RY), math.ceil(c[3] * RY)
    return {"subject": [round(v, 5) for v in s], "res": [RX, RY],
            "pixels": [px0, py0, px1 - px0, py1 - py0],
            "rect": [px0 / RX, py0 / RY, px1 / RX, py1 / RY]}


def render_crop(path, plan, samples=128):
    sc = bpy.context.scene
    r = sc.render
    saved = (r.resolution_x, r.resolution_y, r.use_border, r.use_crop_to_border,
             r.border_min_x, r.border_max_x, r.border_min_y, r.border_max_y)
    RX, RY = plan["res"]
    px0, py0, pw, ph = plan["pixels"]
    try:
        r.resolution_x, r.resolution_y = RX, RY
        r.use_border = True
        r.use_crop_to_border = True
        # Blender truncates border * resolution to whole pixels (y is bottom-up);
        # a quarter-pixel bias makes the truncation land on the planned pixels.
        r.border_min_x, r.border_max_x = (px0 + 0.25) / RX, (px0 + pw + 0.25) / RX
        r.border_min_y, r.border_max_y = (RY - py0 - ph + 0.25) / RY, (RY - py0 + 0.25) / RY
        sc.cycles.samples = samples
        r.filepath = path
        t0 = time.time()
        bpy.ops.render.render(write_still=True)
        return round(time.time() - t0, 1)
    finally:
        (r.resolution_x, r.resolution_y, r.use_border, r.use_crop_to_border,
         r.border_min_x, r.border_max_x, r.border_min_y, r.border_max_y) = saved


def render_shadow_crop(key, path, plan, samples=64, energy=260.0):
    """Contact shadow on a temporary catcher at the subsystem's own base.

    The isolated part is presented resting on the canvas, so the catcher sits
    at the subsystem's lowest point rather than the far presentation floor.
    """
    import bmesh
    ch = chamber()
    sc = bpy.context.scene
    objs = subsystem_objects(key)
    mn, mx = ch["_bounds"](objs)
    floor = bpy.data.objects.get("Render environment floor")
    o = ch["_Override"]()
    lights = [ob for ob in sc.objects if ob.type == "LIGHT" and not ob.hide_render]
    saved_cam = [(ob, ob.visible_camera) for ob in objs]
    me = bpy.data.meshes.new("opus-temp-catcher")
    bm = bmesh.new()
    bmesh.ops.create_grid(bm, x_segments=1, y_segments=1, size=2.5)
    bm.to_mesh(me)
    bm.free()
    plane = bpy.data.objects.new("opus-temp-catcher", me)
    plane.location = ((mn.x + mx.x) / 2, (mn.y + mx.y) / 2, mn.z - 0.0005)
    plane.is_shadow_catcher = True
    sc.collection.objects.link(plane)
    o.objects.append(plane)
    o.datablocks.append(me)
    floor_render = floor.hide_render if floor else None
    try:
        if floor is not None:
            floor.hide_render = True
        for ob in objs:
            ob.visible_camera = False
            if ch["is_clear"](ob):
                for i, slot in enumerate(ob.material_slots):
                    if slot.material is None or not slot.material.use_nodes:
                        continue
                    copy = ch["_transparent_shadow_copy"](slot.material)
                    o.datablocks.append(copy)
                    o.slots.append((ob, i, slot.link, slot.material))
                    slot.link = "OBJECT"
                    slot.material = copy
        for ob in lights:
            ob.hide_render = True
        c = (mn + mx) * 0.5
        o.light("AREA", Vector((c.x + 0.05, c.y + 0.03, mn.z + 1.9)), (1.0, 1.0, 1.0), energy, 1.6)
        return render_crop(path, plan, samples=samples)
    finally:
        if floor is not None:
            floor.hide_render = floor_render
        for ob in lights:
            ob.hide_render = False
        for ob, vis in saved_cam:
            ob.visible_camera = vis
        o.restore()


def _load(path):
    return chamber()["_load_rgba"](path)


def _blur(a, r):
    return chamber()["_box_blur"](a, r)


def shape_shadow(key, raw, plan, max_opacity=0.38, gamma=0.85):
    """Soft contact + ambient shadow, exactly zero on the crop border."""
    import numpy as np
    h, w = raw.shape[:2]
    f = plan["res"][0] / chamber()["HERO_RES"][0]
    a0 = raw[:, :, 3].astype(np.float32)
    peak = float(np.percentile(a0[a0 > 0.01], 99.5)) if np.any(a0 > 0.01) else 1.0
    a0 = np.clip(a0 / max(peak, 1e-3), 0.0, 1.0)
    contact = np.clip(_blur(a0, max(2, int(6 * f))), 0.0, 1.0) ** gamma
    amb_r = max(8, int(28 * f))
    ambient = np.clip(_blur(_blur(a0, amb_r // 2), amb_r // 2), 0.0, None)
    ambient = np.clip(ambient / max(float(ambient.max()), 1e-3), 0.0, 1.0)
    a = 1.0 - (1.0 - 0.80 * contact) * (1.0 - 0.55 * ambient)
    # Falloff around the subsystem footprint at its base.
    ch = chamber()
    objs = subsystem_objects(key)
    mn, mx = ch["_bounds"](objs)
    RX, RY = plan["res"]
    px0, py0 = plan["pixels"][0], plan["pixels"][1]
    pts = [ch["project"](Vector((x, y, mn.z))) for x in (mn.x, mx.x) for y in (mn.y, mx.y)]
    xs = [p[0] * RX - px0 for p in pts]
    ys = [p[1] * RY - py0 for p in pts]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    rx, ry = max(8.0, (max(xs) - min(xs)) / 2 * 1.08), max(8.0, (max(ys) - min(ys)) / 2 * 1.15)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r = np.sqrt(((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2)
    fall = np.clip((1.3 - r) / 0.5, 0.0, 1.0)
    fall = fall * fall * (3 - 2 * fall)
    band = max(12.0, 0.06 * min(w, h))
    edge = np.clip(np.minimum(np.minimum(xx, w - 1 - xx), np.minimum(yy, h - 1 - yy)) / band, 0, 1)
    return a * fall * (edge * edge * (3 - 2 * edge)) * max_opacity


def compose(obj, shadow_a, tint=(0.10, 0.11, 0.14)):
    """Object over its shadow -> straight-alpha RGBA (top-down)."""
    import numpy as np
    oa = obj[:, :, 3:4]
    sa = shadow_a[:, :, None]
    a = oa + sa * (1 - oa)
    pre = obj[:, :, :3] * oa + np.array(tint, dtype=np.float32) * sa * (1 - oa)
    rgb = np.where(a > 1e-5, pre / np.maximum(a, 1e-5), 0.0)
    return np.concatenate([rgb, a], axis=2).astype(np.float32)


def over_canvas(rgba):
    import numpy as np
    return rgba[:, :, :3] * rgba[:, :, 3:4] + np.array(CANVAS, dtype=np.float32) * (1 - rgba[:, :, 3:4])


def effect_layer(lit_raw, base_rgba, gain=12.0, dead_zone=0.018, feather=None, margin=None):
    """Effect-masked layer (same rule as the overview layers): RGB = the lit
    look over the canvas, alpha = where the effect adds light or colour."""
    import numpy as np
    h, w = base_rgba.shape[:2]
    feather = feather or max(16, int(0.025 * min(w, h)))
    margin = margin or max(8, feather // 2)
    region = over_canvas(base_rgba)
    lit = lit_raw[:, :, :3] * lit_raw[:, :, 3:4] + region * (1 - lit_raw[:, :, 3:4])
    lum = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
    d = lit - region
    brighten = np.maximum(0.0, d @ lum)
    chroma = np.abs(d - (d @ lum)[:, :, None]).sum(axis=2)
    m = np.clip((brighten + 0.6 * chroma - dead_zone) * gain, 0.0, 1.0)
    m = m * m * (3 - 2 * m)
    m = np.maximum(m, _blur(m, 3))
    m = np.clip(_blur(m, 4) * 1.15, 0.0, 1.0)
    yy = np.minimum(np.arange(h), np.arange(h)[::-1]).astype(np.float32)
    xx = np.minimum(np.arange(w), np.arange(w)[::-1]).astype(np.float32)
    e = np.minimum(np.clip(yy / feather, 0, 1)[:, None], np.clip(xx / feather, 0, 1)[None, :])
    m = m * (e * e * (3 - 2 * e))
    ys, xs = np.nonzero(m > 0.02)
    if len(xs) == 0:
        return None, None
    x0, x1 = max(0, xs.min() - margin), min(w, xs.max() + margin)
    y0, y1 = max(0, ys.min() - margin), min(h, ys.max() + margin)
    return np.concatenate([lit, m[:, :, None]], axis=2)[y0:y1, x0:x1], [int(x0), int(y0), int(x1 - x0), int(y1 - y0)]


def _save(arr, path, quality=90):
    return chamber()["_save_rgba"](arr, path, fmt="WEBP", quality=quality)


def build(key, samples=128, quality=90, keep=False):
    """Render and process one subsystem; returns its manifest entry."""
    import numpy as np
    ch = chamber()
    out = ch["OUT"]
    with open(os.path.join(out, "anchors.json"), encoding="utf-8") as fh:
        anchors = json.load(fh)
    plan = crop_plan(key, anchors)
    timings = {}
    off_png = os.path.join(out, "_focus_" + key + ".png")
    on_png = os.path.join(out, "_focus_" + key + "_on.png")
    sh_png = os.path.join(out, "_focus_" + key + "_shadow.png")
    with Isolated(key):
        timings["off_s"] = render_crop(off_png, plan, samples=samples)
        timings["shadow_s"] = render_shadow_crop(key, sh_png, plan)
        specs = ch["layer_specs"](anchors)
        o = ch["_Override"]()
        try:
            specs[key]["apply"](o)
            timings["on_s"] = render_crop(on_png, plan, samples=samples)
        finally:
            o.restore()
    obj = _load(off_png)
    PW, PH = plan["pixels"][2], plan["pixels"][3]
    assert obj.shape[1] == PW and obj.shape[0] == PH, (obj.shape, plan["pixels"])
    shadow = shape_shadow(key, _load(sh_png), plan)
    base = compose(obj, shadow)
    # The parts and their grounding shadow ship separately: the UI shows the
    # parts the moment they are selected (over the still-visible apparatus)
    # and lets the shadow settle in only once the surroundings have gone.
    off_file = "focus_" + key + ".webp"
    off_bytes = _save(obj, os.path.join(out, off_file), quality=quality)
    sh_small = shadow[:PH - PH % 2, :PW - PW % 2].reshape(PH // 2, 2, PW // 2, 2).mean(axis=(1, 3))
    sh_rgba = np.zeros(sh_small.shape + (4,), dtype=np.float32)
    sh_rgba[:, :, 0], sh_rgba[:, :, 1], sh_rgba[:, :, 2] = (0.10, 0.11, 0.14)
    sh_rgba[:, :, 3] = sh_small
    sh_file = "focus_" + key + "_shadow.webp"
    sh_bytes = _save(sh_rgba, os.path.join(out, sh_file), quality=85)
    lit = _load(on_png)
    layer, box = effect_layer(lit, base)
    entry = {
        "file": off_file, "bytes": off_bytes, "size": [PW, PH],
        "rect": [round(v, 6) for v in plan["rect"]], "subject": plan["subject"],
        "scale": round(plan["res"][0] / ch["HERO_RES"][0], 4),
        "edge_alpha_max": round(float(max(base[0, :, 3].max(), base[-1, :, 3].max(),
                                          base[:, 0, 3].max(), base[:, -1, 3].max())), 5),
        "shadow": {"file": sh_file, "bytes": sh_bytes, "size": [PW // 2, PH // 2],
                   "peak_alpha": round(float(sh_small.max()), 4)},
        "timings": timings,
    }
    if layer is not None:
        on_file = "focus_" + key + "_on.webp"
        RX, RY = plan["res"]
        px0, py0 = plan["pixels"][0] + box[0], plan["pixels"][1] + box[1]
        entry["on"] = {"file": on_file, "bytes": _save(layer, os.path.join(out, on_file), quality=quality),
                       "size": [box[2], box[3]],
                       "rect": [round(px0 / RX, 6), round(py0 / RY, 6),
                                round((px0 + box[2]) / RX, 6), round((py0 + box[3]) / RY, 6)]}
    # Review composite (not shipped): off and on over the canvas, side by side.
    review = np.concatenate([over_canvas(base), over_canvas(base)], axis=1)
    if layer is not None:
        y0, x0 = box[1], PW + box[0]
        m = layer[:, :, 3:4]
        review[y0:y0 + box[3], x0:x0 + box[2]] = layer[:, :, :3] * m + review[y0:y0 + box[3], x0:x0 + box[2]] * (1 - m)
    rv = np.concatenate([review, np.ones(review.shape[:2] + (1,), np.float32)], axis=2)
    step = 2
    ch["_save_rgba"](rv[::step, ::step], os.path.join(ch["REPO"], "analysis", "opus-focus-review-" + key + ".jpg"),
                     fmt="JPEG", quality=86)
    if not keep:
        for p in (off_png, on_png, sh_png):
            if os.path.exists(p):
                os.remove(p)
    return entry


def isolated_hose_visibility():
    """Visibility of each drying flow point with only the drying parts present
    (the overview value accounts for the chamber and other parts in front)."""
    ch = chamber()
    with open(os.path.join(ch["OUT"], "anchors.json"), encoding="utf-8") as fh:
        anchors = json.load(fh)
    keep = set(o.name for o in subsystem_objects("drying"))
    sc = bpy.context.scene
    dg = bpy.context.evaluated_depsgraph_get()
    cam = sc.camera
    out = []
    # Rebuild the same 3D flow points the overview used (deterministic).
    hoses = {}
    for name, start_ref, end_ref in ch["HOSE_FLOW"]:
        obj = bpy.data.objects.get(name)
        pts, length = ch["hose_centerline"](obj)
        span = max(obj.dimensions)
        for voxel in (0.018, 0.024):
            if length >= 0.6 * span:
                break
            pts, length = ch["hose_centerline"](obj, voxel=voxel)
        hoses[name] = pts
    for h in anchors["drying"]["hoses"]:
        name = h["name"]
        if name in hoses:
            pts = hoses[name]
            if len(pts) != len(h["points"]):
                raise RuntimeError("hose point mismatch " + name)
            # Match direction to the stored order.
            p0 = ch["project"](pts[0])
            if abs(p0[0] - h["points"][0][0]) + abs(p0[1] - h["points"][0][1]) > 1e-3:
                pts = list(reversed(pts))
        else:
            spec = next(b for b in ch["BED_FLOW"] if b[0] == name)
            a, b = Vector(spec[1]), Vector(spec[2])
            pts = [a.lerp(b, i / 23) for i in range(24)]
        vis = []
        for p in pts:
            origin = cam.matrix_world.translation.copy()
            d = p - origin
            dist = d.length
            d.normalize()
            start, travelled, through_clear, v = origin.copy(), 0.0, False, None
            for _ in range(12):
                hit, loc, _n, _i, obj, _m = sc.ray_cast(dg, start, d, distance=dist - travelled - 0.002)
                if not hit or obj is None or obj.name == name:
                    v = 0.6 if through_clear else 1.0
                    break
                if obj.name not in keep or ch["is_clear"](obj):
                    if obj.name in keep:
                        through_clear = True
                    step = (loc - start).length + 0.0005
                    start = loc + d * 0.0005
                    travelled += step
                    continue
                v = 0.0
                break
            vis.append(0.3 if v is None else v)
        out.append({"name": name, "visibility": vis})
    return out


def write_data(entries, hose_vis):
    """Merge focus metadata into anchors.json and regenerate ChamberData.js."""
    ch = chamber()
    out = ch["OUT"]
    path = os.path.join(out, "anchors.json")
    with open(path, encoding="utf-8") as fh:
        anchors = json.load(fh)
    by_name = {h["name"]: h["visibility"] for h in hose_vis}
    for h in anchors["drying"]["hoses"]:
        iso = by_name.get(h["name"])
        if iso and len(iso) == len(h["points"]):
            for p, v in zip(h["points"], iso):
                del p[3:]
                p.append(v)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(anchors, fh, indent=1)
    with open(os.path.join(out, "focus.json"), "w", encoding="utf-8") as fh:
        json.dump(entries, fh, indent=1)
    module_path = os.path.join(out, "ChamberData.js")
    with open(module_path, encoding="utf-8") as fh:
        lines = [l for l in fh.read().splitlines() if not l.startswith(("var anchors", "var focus"))]
    slim = {k: {kk: vv for kk, vv in v.items() if kk != "timings"} for k, v in entries.items()}
    head = ["// Generated by tools/opus-blender-chamber.py and tools/opus-blender-focus.py from the hero camera.",
            "// Normalized image coordinates (x right, y down). Not telemetry.", ".pragma library"]
    body = [l for l in lines if l.startswith("var ")]
    body.insert(0, "var anchors = " + json.dumps(anchors, separators=(",", ":")) + ";")
    body.append("var focus = " + json.dumps(slim, separators=(",", ":")) + ";")
    with open(module_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(head + body) + "\n")
    return {"module_bytes": os.path.getsize(module_path)}


def run_all(samples=128, keys=None):
    ch = chamber()
    ch["guard"]()
    entries = {}
    t0 = time.time()
    for key in (keys or list(KEYS)):
        entries[key] = build(key, samples=samples)
    focus_path = os.path.join(ch["OUT"], "focus.json")
    if keys and os.path.exists(focus_path):
        with open(focus_path, encoding="utf-8") as fh:
            merged = json.load(fh)
        merged.update(entries)
        entries = merged
    info = write_data(entries, isolated_hose_visibility())
    info["total_s"] = round(time.time() - t0, 1)
    info["entries"] = {k: {kk: v[kk] for kk in ("file", "bytes", "size", "scale", "edge_alpha_max")} for k, v in entries.items()}
    return info
