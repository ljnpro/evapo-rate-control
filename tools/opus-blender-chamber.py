"""Derived chamber visuals for the KCM-XJ4 dashboard (offline asset pipeline).

Run INSIDE a Blender 5.2 session that already has the source assembly
`Evapo-Rate-Current-Assembly.blend` open read-only (use_scripts=False).
This module never saves the .blend file and never writes next to the source;
all outputs go to app/assets/evapo-rate-runtime/chamber/.

Usage from the Blender MCP / console:
    import runpy
    ns = runpy.run_path(r"<source>/tools/opus-blender-chamber.py")
    ns["guard"]()            # refuses to run against an unexpected file
    ns["run_all"]()          # prepare the camera and generate the overview assets

Design notes (see the artwork notes alongside the assembly in the handoff):
- One composed hero camera looks through the chamber's access door (-X side)
  so the cold plate (back wall), PTC heater (-Y wall), ultrasonic heads (+Y
  wall) and the drying beds (behind) are visible in a single plate.
- Film is transparent and the presentation floor is a shadow catcher, so the
  UI can place the apparatus on its own studio backdrop.
- State layers are tightly cropped renders of the same camera; the UI
  cross-fades them over the base plate. Nothing here is telemetry.
"""
import json
import math
import os
import time

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Matrix, Vector

REPO = os.environ.get("EVAPO_SOURCE_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE_SUFFIX = "Evapo-Rate-Current-Assembly.blend"
OUT = os.path.join(REPO, "app", "assets", "evapo-rate-runtime", "chamber")
CAMERA_NAME = "Opus hero camera"
RES = (2560, 1440)

# Hero framing: look through the access door (-X) from slightly +Y and above.
CAMERA = {
    "target_mm": (360.0, 175.0, 170.0),
    "direction": (-0.80, 0.42, 0.43),   # from target towards the camera
    "distance_m": 2.55,
    "lens_mm": 85.0,
    "shift": (0.0, 0.0),
}


def mm(v):
    return Vector(v) * 0.001


def guard():
    path = bpy.data.filepath
    if not path.endswith(SOURCE_SUFFIX):
        raise RuntimeError("Unexpected file loaded: " + path)
    os.makedirs(OUT, exist_ok=True)
    return {"file": path, "out": OUT}


def _bounds(objs):
    pts = []
    for o in objs:
        pts += [o.matrix_world @ Vector(c) for c in o.bound_box]
    mn = Vector([min(p[i] for p in pts) for i in range(3)])
    mx = Vector([max(p[i] for p in pts) for i in range(3)])
    return mn, mx


def make_camera(cfg=None):
    cfg = cfg or CAMERA
    sc = bpy.context.scene
    cam = bpy.data.objects.get(CAMERA_NAME)
    if cam is None:
        data = bpy.data.cameras.new(CAMERA_NAME)
        cam = bpy.data.objects.new(CAMERA_NAME, data)
        sc.collection.objects.link(cam)
    target = mm(cfg["target_mm"])
    direction = Vector(cfg["direction"]).normalized()
    cam.location = target + direction * cfg["distance_m"]
    cam.rotation_euler = (target - cam.location).to_track_quat("-Z", "Y").to_euler()
    cam.data.type = "PERSP"
    cam.data.lens = cfg["lens_mm"]
    cam.data.sensor_width = 36.0
    cam.data.sensor_fit = "HORIZONTAL"
    cam.data.shift_x, cam.data.shift_y = cfg.get("shift", (0.0, 0.0))
    cam.data.clip_start = 0.05
    cam.data.clip_end = 20.0
    sc.camera = cam
    bpy.context.view_layer.update()   # matrix_world must be current before projecting
    return cam


def apparatus_objects():
    """Render-visible apparatus meshes (excludes the presentation floor)."""
    sc = bpy.context.scene
    return [o for o in sc.objects
            if o.type == "MESH" and not o.hide_render and o.name != "Render environment floor"
            and o.visible_get()]


def projected_bounds(objs=None):
    sc = bpy.context.scene
    objs = objs if objs is not None else apparatus_objects()
    xs, ys = [], []
    for o in objs:
        for c in o.bound_box:
            p = world_to_camera_view(sc, sc.camera, o.matrix_world @ Vector(c))
            xs.append(p.x)
            ys.append(1.0 - p.y)
    return min(xs), min(ys), max(xs), max(ys)


def fit_camera(cfg=None, margin_x=0.16, margin_top=0.07, margin_bottom=0.11, iterations=6):
    """Dolly and lens-shift so the apparatus fills the frame with set margins."""
    cfg = dict(cfg or CAMERA)
    sc = bpy.context.scene
    cam = make_camera(cfg)
    aspect = sc.render.resolution_x / sc.render.resolution_y
    for _ in range(iterations):
        x0, y0, x1, y1 = projected_bounds()
        want_w = 1.0 - 2 * margin_x
        want_h = 1.0 - margin_top - margin_bottom
        scale = max((x1 - x0) / want_w, (y1 - y0) / want_h)
        cfg["distance_m"] *= scale
        cam = make_camera(cfg)
        x0, y0, x1, y1 = projected_bounds()
        # shift is in units of the larger sensor dimension (horizontal here)
        dx = (x0 + x1) / 2 - 0.5
        dy = (y0 + y1) / 2 - (margin_top + (1.0 - margin_top - margin_bottom) / 2)
        sx, sy = cfg.get("shift", (0.0, 0.0))
        cfg["shift"] = (sx + dx, sy - dy / aspect)
        cam = make_camera(cfg)
    CAMERA.update(cfg)
    return {"distance_m": round(cfg["distance_m"], 4), "shift": [round(v, 4) for v in cfg["shift"]],
            "bounds": [round(v, 4) for v in projected_bounds()]}


def prepare(samples=192, res=RES, cfg=None):
    """Render settings and visibility. In-memory only; never saved."""
    sc = bpy.context.scene
    # Hidden legacy/old-scale meshes must stay out of every render.
    hidden = 0
    for o in sc.objects:
        if o.type == "MESH" and (o.hide_get() or o.hide_viewport):
            o.hide_render = True
            hidden += 1
    # The presentation floor stays in the scene for bounce light and
    # reflections but is never seen by the camera: the plate's alpha is the
    # apparatus alone. The grounding shadow is a separate, shaped pass
    # (render_shadow/process_shadow) so the UI shows no plate rectangle.
    floor = bpy.data.objects.get("Render environment floor")
    if floor is not None:
        floor.hide_render = False
        floor.is_shadow_catcher = False
        floor.visible_camera = False
    r = sc.render
    r.engine = "CYCLES"
    r.film_transparent = True
    r.resolution_x, r.resolution_y = res
    r.resolution_percentage = 100
    r.use_persistent_data = True
    r.image_settings.file_format = "PNG"
    r.image_settings.color_mode = "RGBA"
    r.image_settings.color_depth = "8"
    cy = sc.cycles
    cy.device = "GPU"
    cy.samples = samples
    cy.use_adaptive_sampling = True
    cy.adaptive_threshold = 0.01
    cy.use_denoising = True
    cy.denoiser = "OPENIMAGEDENOISE"
    cy.max_bounces = 16
    cy.transmission_bounces = 16
    cy.transparent_max_bounces = 32
    cy.glossy_bounces = 6
    cy.diffuse_bounces = 4
    cy.caustics_reflective = False
    cy.caustics_refractive = False
    cy.seed = 7
    # Clear acrylic must reveal the UI backdrop rather than refract a dark world.
    cy.film_transparent_glass = True
    cy.film_transparent_roughness = 0.12
    world = sc.world
    if world and world.node_tree:
        bg = world.node_tree.nodes.get("Background")
        if bg is not None:
            bg.inputs["Color"].default_value = (0.82, 0.82, 0.81, 1.0)
            bg.inputs["Strength"].default_value = 0.45
    sc.view_settings.view_transform = "AgX"
    sc.view_settings.look = "AgX - Medium High Contrast"
    make_camera(cfg)
    return {"hidden_render_meshes": hidden, "camera": CAMERA_NAME}


def project(world_point):
    """World point -> normalized image coords (x right, y down) + depth."""
    sc = bpy.context.scene
    co = world_to_camera_view(sc, sc.camera, world_point)
    return [round(co.x, 5), round(1.0 - co.y, 5), round(co.z, 4)]


_CLEAR_CACHE = {}


def is_clear(obj):
    """True when every material slot is mostly transmissive / transparent."""
    if obj is None:
        return False
    key = obj.name
    if key in _CLEAR_CACHE:
        return _CLEAR_CACHE[key]
    clear = bool(obj.material_slots)
    for slot in obj.material_slots:
        m = slot.material
        ok = False
        if m and m.use_nodes and m.node_tree:
            for n in m.node_tree.nodes:
                if n.type == "BSDF_PRINCIPLED":
                    tw = n.inputs.get("Transmission Weight")
                    al = n.inputs.get("Alpha")
                    if (tw is not None and tw.default_value > 0.5) or (al is not None and al.default_value < 0.6):
                        ok = True
                elif n.type in ("BSDF_GLASS", "BSDF_REFRACTION", "BSDF_TRANSPARENT"):
                    ok = True
        clear = clear and ok
    _CLEAR_CACHE[key] = clear
    return clear


def visibility(world_point, target_names=(), max_layers=6):
    """Ray-march from the camera: 1 direct, 0.6 behind clear parts, 0 occluded."""
    sc = bpy.context.scene
    dg = bpy.context.evaluated_depsgraph_get()
    origin = sc.camera.matrix_world.translation.copy()
    direction = (world_point - origin)
    dist = direction.length
    direction.normalize()
    start = origin.copy()
    travelled = 0.0
    through_clear = False
    for _ in range(max_layers):
        hit, loc, _n, _i, obj, _m = sc.ray_cast(dg, start, direction, distance=dist - travelled - 0.002)
        if not hit:
            return 0.6 if through_clear else 1.0
        if obj is not None and obj.name in target_names:
            return 0.6 if through_clear else 1.0
        if obj is not None and obj.name == "Render environment floor":
            return 0.0
        if is_clear(obj):
            through_clear = True
            step = (loc - start).length + 0.0005
            start = loc + direction * 0.0005
            travelled += step
            continue
        return 0.0
    return 0.3


HERO = {
    "target_mm": (360.0, 175.0, 170.0),
    "direction": (-0.62, -0.62, 0.50),
    "distance_m": 2.6,
    "lens_mm": 85.0,
    "shift": (0.0, 0.0),
}
HERO_RES = (2880, 1440)


def setup_hero(samples=128):
    """Final hero camera: 2:1 frame, apparatus height-limited and centred."""
    prepare(samples=samples, res=HERO_RES, cfg=dict(HERO))
    fit = fit_camera(dict(HERO), margin_x=0.05, margin_top=0.06, margin_bottom=0.10)
    return fit


def _png_to_webp(png_path, webp_path, quality=90, feather_px=0):
    """Optionally feather the alpha border, then write lossy WebP with alpha."""
    import numpy as np
    img = bpy.data.images.load(png_path, check_existing=False)
    try:
        w, h = img.size
        if feather_px > 0:
            px = np.empty(w * h * 4, dtype=np.float32)
            img.pixels.foreach_get(px)
            px = px.reshape(h, w, 4)
            yy = np.minimum(np.arange(h), np.arange(h)[::-1]).astype(np.float32)
            xx = np.minimum(np.arange(w), np.arange(w)[::-1]).astype(np.float32)
            fy = np.clip(yy / feather_px, 0, 1)
            fx = np.clip(xx / feather_px, 0, 1)
            f = np.minimum(fy[:, None], fx[None, :])
            f = f * f * (3 - 2 * f)              # smoothstep
            px[:, :, 3] *= f
            img.pixels.foreach_set(px.ravel())
        img.file_format = "WEBP"
        img.filepath_raw = webp_path
        img.save(quality=quality)
        return {"path": webp_path, "size": [w, h], "bytes": os.path.getsize(webp_path)}
    finally:
        bpy.data.images.remove(img)


def render_png(path, samples=128, border=None):
    """border = (x0, y0, x1, y1) in normalized image coords, y down."""
    sc = bpy.context.scene
    r = sc.render
    sc.cycles.samples = samples
    if border:
        x0, y0, x1, y1 = border
        r.use_border = True
        r.use_crop_to_border = True
        r.border_min_x, r.border_max_x = max(0.0, x0), min(1.0, x1)
        r.border_min_y, r.border_max_y = max(0.0, 1.0 - y1), min(1.0, 1.0 - y0)
    else:
        r.use_border = False
        r.use_crop_to_border = False
    r.filepath = path
    t0 = time.time()
    bpy.ops.render.render(write_still=True)
    r.use_border = False
    r.use_crop_to_border = False
    return round(time.time() - t0, 1)


def pixel_rect(border):
    """Normalized border -> integer pixel rect actually rendered by Cycles."""
    W, H = HERO_RES
    x0, y0, x1, y1 = border
    px0 = int(max(0.0, x0) * W)
    px1 = int(min(1.0, x1) * W)
    py0 = int(max(0.0, y0) * H)
    py1 = int(min(1.0, y1) * H)
    return [px0, py0, px1 - px0, py1 - py0]


# Drying circulation in flow order per pump loop: (hose, start part, end part).
# Pump A is the head nearer the heater side (smaller Y); this pairing follows
# the source part names and is illustrative routing, not measured flow.
HOSE_FLOW = [
    ("AH-H-low-to-pump-A", "PC-H-low-body", "pump-head-0"),
    ("AH-pump-A-to-lower-H", "pump-head-0", "dry_lower_H_pl10_03_body"),
    ("AH-lower-U-to-U-high", "dry_lower_U_pl10_03_body", "PC-U-high-body"),
    ("AH-U-low-to-pump-B", "PC-U-low-body", "pump-head-1"),
    ("AH-pump-B-to-upper-U", "pump-head-1", "dry_upper_U_pl10_03_body"),
    ("AH-upper-H-to-H-high", "dry_upper_H_pl10_03_body", "PC-H-high-body"),
]
HOSES = [h[0] for h in HOSE_FLOW]
# Desiccant bed axes (metres), oriented with the loop flow.
BED_FLOW = [
    ("bed-lower", (0.365, 0.020, 0.225), (0.365, 0.285, 0.225)),
    ("bed-upper", (0.365, 0.285, 0.340), (0.365, 0.020, 0.340)),
]


def hose_centerline(obj, voxel=0.014, step=0.006):
    """Approximate a swept tube's axis from its vertices (world metres)."""
    import heapq
    import numpy as np
    me = obj.data
    n = len(me.vertices)
    co = np.empty(n * 3, dtype=np.float64)
    me.vertices.foreach_get("co", co)
    M = np.array(obj.matrix_world)
    wv = co.reshape(n, 3) @ M[:3, :3].T + M[:3, 3]
    # Area-weighted surface samples: straight runs often have vertices only
    # at their ends, so raw vertices leave gaps along the tube.
    me.calc_loop_triangles()
    nt = len(me.loop_triangles)
    tri = np.empty(nt * 3, dtype=np.int64)
    me.loop_triangles.foreach_get("vertices", tri)
    tri = tri.reshape(nt, 3)
    a, b, c = wv[tri[:, 0]], wv[tri[:, 1]], wv[tri[:, 2]]
    area = 0.5 * np.linalg.norm(np.cross(b - a, c - a), axis=1)
    rng = np.random.default_rng(11)
    k = 40000
    pick = rng.choice(nt, size=k, p=area / area.sum())
    u = rng.random(k)
    v = rng.random(k)
    flip = u + v > 1
    u[flip], v[flip] = 1 - u[flip], 1 - v[flip]
    w = a[pick] + (b[pick] - a[pick]) * u[:, None] + (c[pick] - a[pick]) * v[:, None]
    keys = np.floor(w / voxel).astype(np.int64)
    _, inv = np.unique(keys, axis=0, return_inverse=True)
    inv = inv.ravel()
    cnt = np.bincount(inv)
    cent = np.stack([np.bincount(inv, weights=w[:, i]) / cnt for i in range(3)], axis=1)
    m = len(cent)
    d = np.linalg.norm(cent[:, None, :] - cent[None, :, :], axis=2)
    limit = voxel * 2.2
    adj = [[(j, d[i, j]) for j in np.argsort(d[i])[1:7] if d[i, j] < limit] for i in range(m)]

    def dijkstra(src):
        dist = [float("inf")] * m
        prev = [-1] * m
        dist[src] = 0.0
        q = [(0.0, src)]
        while q:
            dv, v = heapq.heappop(q)
            if dv > dist[v]:
                continue
            for u, wgt in adj[v]:
                nd = dv + wgt
                if nd < dist[u]:
                    dist[u], prev[u] = nd, v
                    heapq.heappush(q, (nd, u))
        return dist, prev

    # Start inside the largest connected component (end fittings can form
    # small separate fragments).
    comp = [-1] * m
    sizes = []
    for s0 in range(m):
        if comp[s0] != -1:
            continue
        cid = len(sizes)
        stack, size = [s0], 0
        comp[s0] = cid
        while stack:
            v0 = stack.pop()
            size += 1
            for u0, _w in adj[v0]:
                if comp[u0] == -1:
                    comp[u0] = cid
                    stack.append(u0)
        sizes.append(size)
    main = max(range(len(sizes)), key=lambda i: sizes[i])
    seed = comp.index(main)
    dist0, _ = dijkstra(seed)
    a = max(range(m), key=lambda i: dist0[i] if dist0[i] < float("inf") else -1)
    dista, preva = dijkstra(a)
    b = max(range(m), key=lambda i: dista[i] if dista[i] < float("inf") else -1)
    path = []
    v = b
    while v != -1:
        path.append(cent[v])
        v = preva[v]
    path = np.array(path[::-1])
    if len(path) >= 5:  # light smoothing, endpoints kept
        sm = path.copy()
        sm[1:-1] = (path[:-2] + 2 * path[1:-1] + path[2:]) / 4.0
        path = sm
    seg = np.linalg.norm(np.diff(path, axis=0), axis=1)
    s = np.concatenate([[0.0], np.cumsum(seg)])
    total = float(s[-1])
    count = max(2, int(total / step) + 1)
    ts = np.linspace(0.0, total, count)
    res = np.stack([np.interp(ts, s, path[:, i]) for i in range(3)], axis=1)
    return [Vector(p) for p in res], total


def export_anchors(path=None):
    """Projected anchors, crop rects and drying hose paths for the UI (JSON)."""
    sc = bpy.context.scene
    W, H = HERO_RES

    def center_of(names):
        mn, mx = _bounds([bpy.data.objects[n] for n in names])
        return (mn + mx) * 0.5

    def pt(world):
        p = project(world)
        return [p[0], p[1]]

    def screen_rect(names, pad=0.0):
        objs = [bpy.data.objects[n] for n in names if n in bpy.data.objects]
        x0, y0, x1, y1 = projected_bounds(objs)
        return [round(x0 - pad, 4), round(y0 - pad * 2, 4), round(x1 + pad, 4), round(y1 + pad * 2, 4)]

    ptc = center_of(["H__PTC"])
    heater_names = [o.name for o in sc.objects if o.name.startswith("H__") and not o.hide_render]
    plate = center_of(["RF-evaporator-plate"])
    atom = [center_of(["U__ceramic_0"]), center_of(["U__ceramic_1"])]
    chamber_lo, chamber_hi = Vector((0.02, 0.02, 0.02)), Vector((0.285, 0.285, 0.285))
    corners = [Vector((x, y, z)) for x in (chamber_lo.x, chamber_hi.x)
               for y in (chamber_lo.y, chamber_hi.y) for z in (chamber_lo.z, chamber_hi.z)]
    cc = (chamber_lo + chamber_hi) * 0.5
    data = {
        "version": 1,
        "image": {"width": W, "height": H},
        "camera": {"name": CAMERA_NAME, "lens_mm": sc.camera.data.lens,
                   "location_m": [round(v, 4) for v in sc.camera.location],
                   "shift": [round(sc.camera.data.shift_x, 4), round(sc.camera.data.shift_y, 4)]},
        "apparatus_rect": [round(v, 4) for v in projected_bounds()],
        "chamber": {"center": pt(cc), "corners": [pt(c) for c in corners]},
        "heating": {
            "anchor": pt(ptc),
            "visibility": visibility(ptc, ("H__PTC",)),
            "outlet": pt(ptc + Vector((0.0, 0.06, 0.0))),
            "into_chamber": pt(Vector((ptc.x, 0.09, ptc.z + 0.03))),
            "rect": screen_rect(heater_names),
        },
        "cooling": {
            "anchor": pt(plate),
            "visibility": visibility(plate, ("RF-evaporator-plate",)),
            "plate_corners": [pt(Vector((0.268, y, z))) for y, z in ((0.025, 0.025), (0.28, 0.025), (0.28, 0.28), (0.025, 0.28))],
            "into_chamber": pt(plate + Vector((-0.12, 0.0, -0.05))),
            "condenser": pt(center_of(["RF-condenser-coil"])),
            "condenser_top": pt(center_of(["RF-condenser-coil"]) + Vector((0.0, 0.0, 0.11))),
            "rect": screen_rect(["RF-evaporator-plate", "RF-evaporator-coil"]),
        },
        "humidifying": {
            "anchors": [pt(a) for a in atom],
            "visibility": [visibility(a, (n,)) for a, n in zip(atom, ("U__ceramic_0", "U__ceramic_1"))],
            "into_chamber": [pt(a + Vector((0.0, -0.12, -0.03))) for a in atom],
            "reservoir": pt(center_of(["U__lid"])),
            "rect": screen_rect(["U__atomiser_0", "U__atomiser_1", "U__lid", "U__floor"]),
        },
        "drying": {
            "anchor": pt(center_of(["dry_upper_body", "dry_lower_body"])),
            "beds": [pt(center_of(["dry_upper_body"])), pt(center_of(["dry_lower_body"]))],
            "pump": pt(center_of(["pump-motor", "pump-head-0", "pump-head-1"])),
            "rect": screen_rect(["dry_upper_body", "dry_lower_body", "pump-motor", "pump-head-0", "pump-head-1"] + HOSES),
            "hoses": [],
        },
    }
    for name, start_ref, end_ref in HOSE_FLOW:
        obj = bpy.data.objects.get(name)
        if obj is None:
            continue
        pts, length = hose_centerline(obj)
        span = max(obj.dimensions)
        for voxel in (0.018, 0.024):
            if length >= 0.6 * span:
                break
            pts, length = hose_centerline(obj, voxel=voxel)
        if start_ref in bpy.data.objects and end_ref in bpy.data.objects:
            s0 = center_of([start_ref])
            e0 = center_of([end_ref])
            forward = (pts[0] - s0).length + (pts[-1] - e0).length
            backward = (pts[-1] - s0).length + (pts[0] - e0).length
            if backward < forward:
                pts.reverse()
        data["drying"]["hoses"].append({
            "name": name, "from": start_ref, "to": end_ref,
            "length_mm": round(length * 1000, 1),
            "points": [pt(p) + [visibility(p, (name,))] for p in pts],
        })
    for name, a, b in BED_FLOW:
        a, b = Vector(a), Vector(b)
        count = 24
        pts = [a.lerp(b, i / (count - 1)) for i in range(count)]
        data["drying"]["hoses"].append({
            "name": name, "from": "bed inlet", "to": "bed outlet",
            "length_mm": round((b - a).length * 1000, 1),
            "points": [pt(p) + [visibility(p, ())] for p in pts],
        })
    path = path or os.path.join(OUT, "anchors.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    return {"path": path, "hoses": [(h["name"], len(h["points"]), h["length_mm"]) for h in data["drying"]["hoses"]]}


class _Override:
    """Temporary material swaps and helper objects; always restored/removed."""

    def __init__(self):
        self.slots = []
        self.objects = []
        self.datablocks = []

    def emissive(self, names, color, strength, base=None, roughness=None):
        for name in names:
            obj = bpy.data.objects.get(name)
            if obj is None:
                continue
            for i, slot in enumerate(obj.material_slots):
                mat = slot.material
                if mat is None or not mat.use_nodes:
                    continue
                copy = mat.copy()
                self.datablocks.append(copy)
                for n in copy.node_tree.nodes:
                    if n.type == "BSDF_PRINCIPLED":
                        n.inputs["Emission Color"].default_value = (*color, 1.0)
                        n.inputs["Emission Strength"].default_value = strength
                        if base is not None:
                            n.inputs["Base Color"].default_value = (*base, 1.0)
                        if roughness is not None:
                            n.inputs["Roughness"].default_value = roughness
                self.slots.append((obj, i, slot.link, mat))
                slot.link = "OBJECT"
                slot.material = copy

    def light(self, kind, location, color, energy, size=0.02, rotation=(0.0, 0.0, 0.0)):
        data = bpy.data.lights.new("opus-temp-light", kind)
        data.color = color
        data.energy = energy
        if kind == "AREA":
            data.size = size
        else:
            data.shadow_soft_size = size
        obj = bpy.data.objects.new("opus-temp-light", data)
        obj.location = location
        obj.rotation_euler = rotation
        bpy.context.scene.collection.objects.link(obj)
        self.objects.append(obj)
        self.datablocks.append(data)
        return obj

    def mist(self, center, radii):
        # Context-free (bmesh), so it works in background and headless sessions.
        import bmesh
        me = bpy.data.meshes.new("opus-temp-mist")
        bm = bmesh.new()
        bmesh.ops.create_uvsphere(bm, u_segments=48, v_segments=24, radius=1.0)
        bm.to_mesh(me)
        bm.free()
        obj = bpy.data.objects.new("opus-temp-mist", me)
        obj.location = center
        obj.scale = radii
        bpy.context.scene.collection.objects.link(obj)
        mat = bpy.data.materials.new("opus-temp-mist")
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out = nt.nodes.new("ShaderNodeOutputMaterial")
        vol = nt.nodes.new("ShaderNodeVolumePrincipled")
        tex = nt.nodes.new("ShaderNodeTexCoord")
        grad = nt.nodes.new("ShaderNodeTexGradient")
        grad.gradient_type = "SPHERICAL"
        noise = nt.nodes.new("ShaderNodeTexNoise")
        noise.inputs["Scale"].default_value = 3.2
        noise.inputs["Detail"].default_value = 4.0
        mul = nt.nodes.new("ShaderNodeMath")
        mul.operation = "MULTIPLY"
        mul2 = nt.nodes.new("ShaderNodeMath")
        mul2.operation = "MULTIPLY"
        mul2.inputs[1].default_value = 65.0
        nt.links.new(tex.outputs["Object"], grad.inputs["Vector"])
        nt.links.new(tex.outputs["Object"], noise.inputs["Vector"])
        nt.links.new(grad.outputs["Fac"], mul.inputs[0])
        nt.links.new(noise.outputs["Fac"], mul.inputs[1])
        nt.links.new(mul.outputs[0], mul2.inputs[0])
        nt.links.new(mul2.outputs[0], vol.inputs["Density"])
        vol.inputs["Color"].default_value = (0.92, 0.97, 0.97, 1.0)
        vol.inputs["Anisotropy"].default_value = 0.35
        nt.links.new(vol.outputs["Volume"], out.inputs["Volume"])
        obj.data.materials.append(mat)
        self.objects.append(obj)
        self.datablocks += [mat, obj.data]
        return obj

    def restore(self):
        for obj, i, link, mat in reversed(self.slots):
            obj.material_slots[i].material = None
            obj.material_slots[i].link = link
            if link == "OBJECT":
                obj.material_slots[i].material = mat
        for obj in self.objects:
            bpy.data.objects.remove(obj, do_unlink=True)
        for db in self.datablocks:
            try:
                if isinstance(db, bpy.types.Material):
                    bpy.data.materials.remove(db)
                elif isinstance(db, bpy.types.Light):
                    bpy.data.lights.remove(db)
                elif isinstance(db, bpy.types.Mesh):
                    bpy.data.meshes.remove(db)
            except (ReferenceError, RuntimeError):
                pass
        self.slots, self.objects, self.datablocks = [], [], []


def _pad(rect, pad_x, pad_y):
    x0, y0, x1, y1 = rect
    return [max(0.0, x0 - pad_x), max(0.0, y0 - pad_y), min(1.0, x1 + pad_x), min(1.0, y1 + pad_y)]


def _union(*rects):
    return [min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects)]


def layer_specs(anchors):
    """State layer definitions. Colours follow the UI channel palette."""
    h, c, u, d = anchors["heating"], anchors["cooling"], anchors["humidifying"], anchors["drying"]
    liners = [o.name for o in bpy.context.scene.objects
              if o.name.startswith(("dry_lower_liner", "dry_upper_liner")) and not o.hide_render]
    filters = [o.name for o in bpy.context.scene.objects
               if o.name.startswith(("dry_lower_", "dry_upper_")) and o.name.endswith("_filter") and not o.hide_render]
    return {
        "heating": {
            "rect": _pad(_union(h["rect"], [h["into_chamber"][0] - 0.02, h["into_chamber"][1] - 0.03,
                                            h["into_chamber"][0] + 0.02, h["into_chamber"][1]]), 0.02, 0.03),
            "apply": lambda o: (
                o.emissive(["H__PTC"], (1.0, 0.33, 0.07), 11.0),
                o.light("POINT", mm((135, -3, 65)), (1.0, 0.46, 0.16), 2.4, 0.03),
                o.light("POINT", mm((135, 30, 70)), (1.0, 0.50, 0.20), 1.0, 0.05)),
        },
        "cooling": {
            "rect": _pad(c["rect"], 0.025, 0.035),
            "apply": lambda o: (
                o.emissive(["RF-evaporator-plate"], (0.22, 0.50, 1.0), 0.45, base=(0.70, 0.83, 1.0), roughness=0.62),
                o.emissive(["RF-evaporator-coil"], (0.20, 0.48, 1.0), 0.40),
                o.light("AREA", mm((262, 152, 152)), (0.32, 0.58, 1.0), 1.3, 0.24,
                        rotation=(0.0, math.radians(90.0), 0.0))),   # emits along -X, into the chamber
        },
        "humidifying": {
            "rect": _pad(_union(u["rect"],
                                [min(p[0] for p in u["into_chamber"]) - 0.03, min(p[1] for p in u["into_chamber"]) - 0.04,
                                 max(p[0] for p in u["into_chamber"]) + 0.03, max(p[1] for p in u["into_chamber"]) + 0.04]),
                         0.015, 0.03),
            "apply": lambda o: (
                o.emissive(["U__ceramic_0", "U__ceramic_1"], (0.78, 1.0, 0.96), 22.0),
                o.mist(mm((152, 232, 205)), mm((118, 46, 58))),
                o.light("POINT", mm((152, 262, 215)), (0.70, 1.0, 0.95), 1.4, 0.06)),
        },
        "drying": {
            "rect": _pad(d["rect"], 0.012, 0.02),
            "apply": lambda o: (
                o.emissive(liners, (1.0, 0.64, 0.22), 3.2),
                o.emissive(filters, (1.0, 0.75, 0.40), 1.2),
                o.emissive(HOSES, (1.0, 0.72, 0.35), 0.35)),
        },
    }


def render_layers(names=None, samples=128, feather_px=36, quality=88):
    with open(os.path.join(OUT, "anchors.json"), encoding="utf-8") as f:
        anchors = json.load(f)
    specs = layer_specs(anchors)
    manifest = {}
    for name, spec in specs.items():
        if names and name not in names:
            continue
        o = _Override()
        try:
            # Same floor state as the base (bounce only, not seen by the
            # camera), so layers never contain any floor or shadow pixels.
            spec["apply"](o)
            png = os.path.join(OUT, "_layer_" + name + ".png")
            secs = render_png(png, samples=samples, border=spec["rect"])
        finally:
            o.restore()
        webp = os.path.join(OUT, "layer_" + name + ".webp")
        info = _png_to_webp(png, webp, quality=quality, feather_px=feather_px)
        manifest[name] = {"file": os.path.basename(webp), "rect": [round(v, 5) for v in spec["rect"]],
                          "size": info["size"], "bytes": info["bytes"], "render_s": secs}
    raw_path = os.path.join(OUT, "layers_raw.json")
    merged = {}
    if os.path.exists(raw_path):
        with open(raw_path, encoding="utf-8") as fh:
            merged = json.load(fh)
    merged.update(manifest)
    with open(raw_path, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, indent=1)
    return manifest


UI_BACKDROP = (0.933, 0.937, 0.949)   # sRGB of the stage backdrop behind the apparatus


def _load_rgba(path):
    import numpy as np
    img = bpy.data.images.load(path, check_existing=False)
    w, h = img.size
    px = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    bpy.data.images.remove(img)
    return px.reshape(h, w, 4)[::-1].copy()   # top-down


def _box_blur(a, r):
    import numpy as np
    if r <= 0:
        return a
    k = 2 * r + 1
    pad = np.pad(a, r, mode="edge")
    c = np.cumsum(np.cumsum(pad, axis=0), axis=1)
    c = np.pad(c, ((1, 0), (1, 0)))
    return (c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]) / (k * k)


def _transparent_shadow_copy(mat, transmit=0.8):
    """Copy of a clear material that lets `transmit` of shadow rays through.

    Cycles treats refractive acrylic as opaque for shadow rays, which made the
    clear chamber cast a dense black footprint. Shadow pass only.
    """
    copy = mat.copy()
    nt = copy.node_tree
    outs = [n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"]
    out = next((n for n in outs if n.is_active_output), outs[0] if outs else None)
    if out is None or not out.inputs["Surface"].links:
        return copy
    src = out.inputs["Surface"].links[0].from_socket
    lp = nt.nodes.new("ShaderNodeLightPath")
    mul = nt.nodes.new("ShaderNodeMath")
    mul.operation = "MULTIPLY"
    mul.inputs[1].default_value = transmit
    tr = nt.nodes.new("ShaderNodeBsdfTransparent")
    mix = nt.nodes.new("ShaderNodeMixShader")
    nt.links.new(lp.outputs["Is Shadow Ray"], mul.inputs[0])
    nt.links.new(mul.outputs[0], mix.inputs["Fac"])
    nt.links.new(src, mix.inputs[1])
    nt.links.new(tr.outputs[0], mix.inputs[2])
    nt.links.new(mix.outputs[0], out.inputs["Surface"])
    return copy


def render_shadow(samples=96, overhead_energy=260.0):
    """Shadow-only pass: apparatus invisible to the camera, floor as catcher.

    Lighting for this pass is a large soft overhead source plus the studio
    world, giving a grounded contact shadow instead of a long cast shadow.
    """
    sc = bpy.context.scene
    floor = bpy.data.objects.get("Render environment floor")
    objs = apparatus_objects()
    o = _Override()
    saved_cam = [(ob, ob.visible_camera) for ob in objs]
    lights = [ob for ob in sc.objects if ob.type == "LIGHT" and not ob.hide_render]
    try:
        for ob in objs:
            ob.visible_camera = False
            if is_clear(ob):
                for i, slot in enumerate(ob.material_slots):
                    if slot.material is None or not slot.material.use_nodes:
                        continue
                    copy = _transparent_shadow_copy(slot.material)
                    o.datablocks.append(copy)
                    o.slots.append((ob, i, slot.link, slot.material))
                    slot.link = "OBJECT"
                    slot.material = copy
        for ob in lights:
            ob.hide_render = True
        mn, mx = _bounds(objs)
        center = (mn + mx) * 0.5
        o.light("AREA", Vector((center.x + 0.10, center.y + 0.06, 2.1)), (1.0, 1.0, 1.0),
                overhead_energy, 1.8)
        if floor is not None:
            floor.visible_camera = True
            floor.is_shadow_catcher = True
        secs = render_png(os.path.join(OUT, "_shadow.png"), samples=samples)
    finally:
        if floor is not None:
            floor.is_shadow_catcher = False
            floor.visible_camera = False
        for ob in lights:
            ob.hide_render = False
        for ob, vis in saved_cam:
            ob.visible_camera = vis
        o.restore()
    return secs


def process_shadow(max_opacity=0.42, gamma=0.85, blur_px=8, ambient_px=64,
                   contact_weight=0.80, ambient_weight=0.60, scale=2, quality=88,
                   tint=(0.10, 0.11, 0.14)):
    """Shape the raw catcher alpha into a soft shadow that is exactly zero
    well inside the frame (no plate edge can ever show), then downsample.

    contact: lightly blurred catcher alpha (defines where parts meet the floor)
    ambient: widely blurred alpha (soft occlusion halo that grounds the mass)
    """
    import numpy as np
    sc = bpy.context.scene
    W, H = HERO_RES
    raw = _load_rgba(os.path.join(OUT, "_shadow.png"))
    a0 = raw[:, :, 3].astype(np.float32)
    peak = float(np.percentile(a0[a0 > 0.01], 99.5)) if np.any(a0 > 0.01) else 1.0
    a0 = np.clip(a0 / max(peak, 1e-3), 0.0, 1.0)
    # Cumulative-sum blurs can leave tiny negative residues; clamp before pow.
    contact = np.clip(_box_blur(a0, blur_px), 0.0, 1.0) ** gamma
    ambient = np.clip(_box_blur(_box_blur(a0, ambient_px // 2), ambient_px // 2), 0.0, None)
    ambient = np.clip(ambient / max(float(ambient.max()), 1e-3), 0.0, 1.0)
    a = 1.0 - (1.0 - contact_weight * contact) * (1.0 - ambient_weight * ambient)
    # Elliptical falloff around the apparatus footprint at floor level.
    objs = apparatus_objects()
    mn, mx = _bounds(objs)
    floor = bpy.data.objects.get("Render environment floor")
    z = floor.matrix_world.translation.z if floor is not None else mn.z
    corners = [Vector((x, y, z)) for x in (mn.x, mx.x) for y in (mn.y, mx.y)]
    pts = [project(c) for c in corners]
    xs = [p[0] * W for p in pts]
    ys = [p[1] * H for p in pts]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    rx, ry = (max(xs) - min(xs)) / 2 * 1.05, (max(ys) - min(ys)) / 2 * 1.10
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    r = np.sqrt(((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2)
    fall = np.clip((1.25 - r) / 0.50, 0.0, 1.0)
    fall = fall * fall * (3 - 2 * fall)
    # Hard guarantee: zero in an outer band of the frame.
    bx = np.clip(np.minimum(xx, W - 1 - xx) / (0.12 * W), 0, 1)
    by = np.clip(np.minimum(yy, H - 1 - yy) / (0.06 * H), 0, 1)
    edge = np.minimum(bx, by)
    a = a * fall * (edge * edge * (3 - 2 * edge)) * max_opacity
    small = a.reshape(H // scale, scale, W // scale, scale).mean(axis=(1, 3))
    out = np.zeros((H // scale, W // scale, 4), dtype=np.float32)
    out[:, :, 0], out[:, :, 1], out[:, :, 2] = tint
    out[:, :, 3] = small
    path = os.path.join(OUT, "shadow.webp")
    size = _save_rgba(out, path, fmt="WEBP", quality=quality)
    border = max(float(small[0].max()), float(small[-1].max()),
                 float(small[:, 0].max()), float(small[:, -1].max()))
    return {"file": "shadow.webp", "size": [W // scale, H // scale], "bytes": size,
            "peak_alpha": round(float(small.max()), 4), "edge_alpha_max": round(border, 6),
            "ellipse_px": [round(cx), round(cy), round(rx), round(ry)]}


def _shadow_rgba_fullres():
    """Processed shadow at plate resolution (for compositing reviews/refine)."""
    import numpy as np
    W, H = HERO_RES
    s = _load_rgba(os.path.join(OUT, "shadow.webp"))
    f = W // s.shape[1]
    return np.repeat(np.repeat(s, f, axis=0), f, axis=1)[:H, :W]


def refine_layers(quality=90, gain=12.0, dead_zone=0.018, feather_px=40, margin_px=24):
    """Convert raw crops into effect-masked layers.

    RGB = what the region looks like with the effect on (over base + backdrop),
    alpha = where the effect adds light/colour. Overlapping layers therefore
    compose, and floor-shadow or darkening artefacts never enter a layer.
    """
    import numpy as np
    W, H = HERO_RES
    bg = np.array(UI_BACKDROP, dtype=np.float32)
    base = _load_rgba(os.path.join(OUT, "_base.png"))
    # What the UI shows under a layer: backdrop, then the shaped shadow, then the plate.
    shadow = _shadow_rgba_fullres()
    under = shadow[:, :, :3] * shadow[:, :, 3:4] + bg * (1 - shadow[:, :, 3:4])
    base_c = base[:, :, :3] * base[:, :, 3:4] + under * (1 - base[:, :, 3:4])
    # Always start from the raw render crops so refinement is repeatable.
    with open(os.path.join(OUT, "layers_raw.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    lum = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
    for name, info in manifest.items():
        raw = _load_rgba(os.path.join(OUT, "_layer_" + name + ".png"))
        lh, lw = raw.shape[:2]
        x0, y0 = int(round(info["rect"][0] * W)), int(round(info["rect"][1] * H))
        region = base_c[y0:y0 + lh, x0:x0 + lw]
        lh, lw = region.shape[:2]
        raw = raw[:lh, :lw]
        lit = raw[:, :, :3] * raw[:, :, 3:4] + region * (1 - raw[:, :, 3:4])
        d = lit - region
        brighten = np.maximum(0.0, d @ lum)
        chroma = np.abs((d - (d @ lum)[:, :, None])).sum(axis=2)
        score = (brighten + 0.6 * chroma - dead_zone) * gain   # ignore faint incidental spill
        m = np.clip(score, 0.0, 1.0)
        m = m * m * (3 - 2 * m)
        m = np.maximum(m, _box_blur(m, 3))          # gentle dilation
        m = np.clip(_box_blur(m, 4) * 1.15, 0.0, 1.0)
        # Feather against the render crop so a layer never ends on a hard edge.
        yy = np.minimum(np.arange(lh), np.arange(lh)[::-1]).astype(np.float32)
        xx = np.minimum(np.arange(lw), np.arange(lw)[::-1]).astype(np.float32)
        edge = np.minimum(np.clip(yy / feather_px, 0, 1)[:, None], np.clip(xx / feather_px, 0, 1)[None, :])
        m = m * (edge * edge * (3 - 2 * edge))
        ys, xs = np.nonzero(m > 0.02)
        if len(xs) == 0:
            continue
        cx0, cx1 = max(0, xs.min() - margin_px), min(lw, xs.max() + margin_px)
        cy0, cy1 = max(0, ys.min() - margin_px), min(lh, ys.max() + margin_px)
        out = np.concatenate([lit, m[:, :, None]], axis=2)[cy0:cy1, cx0:cx1]
        path = os.path.join(OUT, "layer_" + name + ".webp")
        size = _save_rgba(out, path, fmt="WEBP", quality=quality)
        cx0, cx1, cy0, cy1 = int(cx0), int(cx1), int(cy0), int(cy1)
        px0, py0 = int(x0 + cx0), int(y0 + cy0)
        info.update(file=os.path.basename(path), bytes=size,
                    rect=[round(px0 / W, 5), round(py0 / H, 5),
                          round((px0 + (cx1 - cx0)) / W, 5), round((py0 + (cy1 - cy0)) / H, 5)],
                    pixel_rect=[px0, py0, int(cx1 - cx0), int(cy1 - cy0)],
                    size=[int(cx1 - cx0), int(cy1 - cy0)], mask="effect")
    with open(os.path.join(OUT, "layers.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1)
    return manifest


def _save_rgba(arr, path, fmt="PNG", quality=90):
    """arr: float32 (h, w, 4) top-down, straight alpha, display-referred."""
    import numpy as np
    h, w = arr.shape[:2]
    img = bpy.data.images.new("opus_out", w, h, alpha=True)
    img.pixels.foreach_set(np.ascontiguousarray(arr[::-1]).ravel())
    img.file_format = fmt
    img.filepath_raw = path
    if fmt in ("WEBP", "JPEG"):
        img.save(quality=quality)
    else:
        img.save()
    bpy.data.images.remove(img)
    return os.path.getsize(path)


def make_sprites():
    """Tiny procedural sprites for the UI's motion layer (soft, premultiplied-safe)."""
    import numpy as np
    rng = np.random.default_rng(3)
    out = {}

    def radial(size, sigma, power=1.0):
        y, x = np.mgrid[0:size, 0:size].astype(np.float32)
        c = (size - 1) / 2.0
        r = np.sqrt((x - c) ** 2 + (y - c) ** 2) / c
        return np.exp(-(r / sigma) ** 2 * 2.0) ** power * (r <= 1.0)

    def puff(size=128):
        base = radial(size, 0.62)
        # Low-frequency noise for a soft, irregular edge.
        n = rng.random((9, 9)).astype(np.float32)
        yy = np.linspace(0, 8, size)
        xx = np.linspace(0, 8, size)
        iy = np.clip(yy.astype(int), 0, 7)
        ix = np.clip(xx.astype(int), 0, 7)
        fy = (yy - iy)[:, None]
        fx = (xx - ix)[None, :]
        a = n[iy][:, ix]
        b = n[iy][:, ix + 1]
        cc = n[iy + 1][:, ix]
        d = n[iy + 1][:, ix + 1]
        noise = (a * (1 - fx) + b * fx) * (1 - fy) + (cc * (1 - fx) + d * fx) * fy
        return np.clip(base * (0.62 + 0.55 * noise), 0, 1)

    sprites = {
        "puff_mist.png": (puff(), (0.97, 1.0, 1.0)),
        "puff_warm.png": (puff(), (1.0, 0.80, 0.62)),
        "puff_cold.png": (puff(), (0.80, 0.90, 1.0)),
        "glow_heat.png": (radial(256, 0.55), (1.0, 0.52, 0.22)),
        "glow_cool.png": (radial(256, 0.55), (0.40, 0.65, 1.0)),
        "glow_humid.png": (radial(256, 0.55), (0.45, 0.92, 0.86)),
        "glow_dry.png": (radial(256, 0.55), (1.0, 0.72, 0.30)),
        "dot_flow.png": (radial(48, 0.42, 1.2), (1.0, 0.80, 0.42)),
    }
    for name, (alpha, color) in sprites.items():
        h, w = alpha.shape
        rgba = np.zeros((h, w, 4), dtype=np.float32)
        rgba[:, :, 0], rgba[:, :, 1], rgba[:, :, 2] = color
        rgba[:, :, 3] = alpha
        out[name] = _save_rgba(rgba, os.path.join(OUT, name))
    return out


def finalize(base_quality=90):
    """Write base/preview WebP and the QML data module from current outputs."""
    import numpy as np
    base_png = os.path.join(OUT, "_base.png")
    info = _png_to_webp(base_png, os.path.join(OUT, "base.webp"), quality=base_quality)
    img = bpy.data.images.load(base_png, check_existing=False)
    w, h = img.size
    px = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    bpy.data.images.remove(img)
    px = px.reshape(h, w, 4)[::-1]
    f = 4  # 720 x 360 box-filtered preview, premultiplied while averaging
    pre = px.copy()
    pre[:, :, :3] *= pre[:, :, 3:4]
    small = pre.reshape(h // f, f, w // f, f, 4).mean(axis=(1, 3))
    alpha = np.clip(small[:, :, 3:4], 1e-6, 1.0)
    small[:, :, :3] = np.where(small[:, :, 3:4] > 1e-5, small[:, :, :3] / alpha, 0.0)
    preview_bytes = _save_rgba(small, os.path.join(OUT, "base_preview.webp"), fmt="WEBP", quality=80)
    with open(os.path.join(OUT, "anchors.json"), encoding="utf-8") as fh:
        anchors = json.load(fh)
    with open(os.path.join(OUT, "layers.json"), encoding="utf-8") as fh:
        layers = json.load(fh)
    shadow_meta = {"file": "shadow.webp", "rect": [0, 0, 1, 1]}
    shadow_json = os.path.join(OUT, "shadow.json")
    if os.path.exists(shadow_json):
        with open(shadow_json, encoding="utf-8") as fh:
            shadow_meta.update(json.load(fh))
    module = ("// Generated by tools/opus-blender-chamber.py from the hero camera.\n"
              "// Normalized image coordinates (x right, y down). Not telemetry.\n"
              ".pragma library\n"
              "var anchors = " + json.dumps(anchors, separators=(",", ":")) + ";\n"
              "var layers = " + json.dumps(layers, separators=(",", ":")) + ";\n"
              "var shadow = " + json.dumps(shadow_meta, separators=(",", ":")) + ";\n")
    with open(os.path.join(OUT, "ChamberData.js"), "w", encoding="utf-8") as fh:
        fh.write(module)
    return {"base": info, "preview_bytes": preview_bytes,
            "module_bytes": os.path.getsize(os.path.join(OUT, "ChamberData.js"))}


def run_all(samples=128, keep_intermediates=False):
    """Regenerate every runtime asset from the loaded source (about 1-2 min on
    an RTX 4090 Laptop GPU with OptiX/OIDN). Never saves the .blend."""
    timings = {}
    t0 = time.time()
    guard()
    timings["camera"] = setup_hero(samples=samples)
    timings["base_render_s"] = render_png(os.path.join(OUT, "_base.png"), samples=samples)
    timings["shadow_render_s"] = render_shadow()
    shadow = process_shadow()
    with open(os.path.join(OUT, "shadow.json"), "w", encoding="utf-8") as fh:
        json.dump(shadow, fh, indent=1)
    timings["shadow"] = shadow
    export_anchors()
    timings["layers"] = render_layers(samples=samples)
    refine_layers()
    make_sprites()
    timings["finalize"] = finalize()
    if not keep_intermediates:
        timings["removed"] = cleanup_review_files()
    timings["total_s"] = round(time.time() - t0, 1)
    return timings


def cleanup_review_files():
    """Remove this pipeline's own intermediate/review files (prefixed '_')."""
    removed = []
    for name in os.listdir(OUT):
        if name.startswith("_") and name.lower().endswith((".png", ".jpg")):
            os.remove(os.path.join(OUT, name))
            removed.append(name)
    return removed


def composite_preview(png_path, out_path, bg=(0.933, 0.937, 0.949), scale=0.5):
    """Review aid: composite an RGBA plate over the UI backdrop colour (sRGB)."""
    import numpy as np
    img = bpy.data.images.load(png_path, check_existing=False)
    try:
        w, h = img.size
        px = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(px)
        px = px.reshape(h, w, 4)
        a = px[:, :, 3:4]
        rgb = px[:, :, :3] * a + np.array(bg, dtype=np.float32) * (1 - a)
        out = np.concatenate([rgb, np.ones_like(a)], axis=2)
        step = max(1, int(round(1 / scale)))
        out = out[::step, ::step]
        oh, ow = out.shape[:2]
        prev = bpy.data.images.new("opus_preview", ow, oh, alpha=True)
        prev.pixels.foreach_set(np.ascontiguousarray(out).ravel())
        prev.file_format = "JPEG"
        prev.filepath_raw = out_path
        prev.save(quality=88)
        bpy.data.images.remove(prev)
        return out_path
    finally:
        bpy.data.images.remove(img)


def preview_workbench(path, res=(960, 540)):
    """Fast composition check (not a deliverable)."""
    sc = bpy.context.scene
    r = sc.render
    saved = (r.engine, r.resolution_x, r.resolution_y, r.film_transparent)
    r.engine = "BLENDER_WORKBENCH"
    r.resolution_x, r.resolution_y = res
    r.film_transparent = False
    sc.display.shading.light = "STUDIO"
    sc.display.shading.color_type = "MATERIAL"
    r.filepath = path
    t0 = time.time()
    bpy.ops.render.render(write_still=True)
    r.engine, r.resolution_x, r.resolution_y, r.film_transparent = saved
    return {"path": path, "seconds": round(time.time() - t0, 1)}
