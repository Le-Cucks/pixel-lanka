"""Render a fetched Overture area as one isometric pixel-art PNG."""

import argparse
import hashlib
import math

import duckdb
import numpy as np
import shapely
from PIL import Image, ImageDraw, ImageFilter
from shapely import STRtree, wkb
from shapely.affinity import translate
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import unary_union

from fetch_overture import AREAS, DATA, ROOT
from pixelart import (
    CROP_TILE,
    CROP_TILE_1,
    FOREST_TILE,
    FOREST_TILE_1,
    GRASS_TILE,
    GRASS_TILE_1,
    LAND_TILE,
    LAND_TILE_1,
    SHRUB_TILE,
    SHRUB_TILE_1,
)

C = math.sqrt(0.5)
ZK = 0.82  # screen height per metre of elevation, relative to ground scale
FLOOR = 3.2
SHADOW = (-0.55, 0.12)  # ground offset per metre of height; sun from the east-north-east


def hexc(h):
    return tuple(int(h[i : i + 2], 16) for i in (1, 3, 5))


def mul(c, k):
    return tuple(max(0, min(255, round(v * k))) for v in c)


def mix(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def rnd(key, salt=""):
    return int(hashlib.md5(f"{key}{salt}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF


def pick(seq, key, salt=""):
    return seq[int(rnd(key, salt) * len(seq)) % len(seq)]


# Palette aligned strictly to pipeline/pixelart.py HEX_PAL for cohesive retro pixel art.
P = {k: hexc(v) for k, v in {
    "bg": "#201e1c", "ocean": "#2c6a90", "wave": "#7ec5d8", "shallow": "#4aa5be", "foam": "#d2edf2",
    "land": "#7f945d", "grass": "#66a648", "park": "#4b8b3c", "beach": "#e6d29d",
    "lake": "#3b83ab", "pool": "#4aa5be", "road": "#4a4741", "major": "#3a352f", "curb": "#8a8275",
    "foot": "#cbb890", "ballast": "#7d6b55", "rail": "#2a2622", "trunk": "#5a4636",
    "tree0": "#2b5c2b", "tree1": "#387236", "tree2": "#66a648", "outline": "#2a2622",
    "dash": "#e5dcc8", "forest": "#387236", "crop": "#88bf58", "shrub": "#64804a",
    "wetland": "#4d6b3b", "mangrove": "#2b5c2b", "barren": "#cbb890",
    "ridge_hi": "#c8d6bd", "ridge_lo": "#1e4522",
}.items()}

WALLS = [hexc(h) for h in ("#e5dcc8", "#f2ede1", "#dfd0b2", "#d8b5a8", "#c8d6bd",
                           "#e8d493", "#c2d2db", "#d6c8af", "#e89c62")]
ROOFS_FLAT = [hexc(h) for h in ("#bfa98e", "#a89278", "#d6c8af", "#9e8b70")]
ROOFS_TILE = [hexc(h) for h in ("#b2492d", "#cb6038", "#8f3723", "#de7b47", "#b2492d")]
TALL_WALLS = [hexc(h) for h in ("#9eb4c2", "#c2d2db", "#7094a8", "#4b6d82")]

GROUND = {
    ("land", "land"): "land", ("land", "island"): "land", ("grass", "grass"): "grass",
    ("grass", "grassland"): "grass", ("sand", "beach"): "beach", ("shrub", "scrub"): "park",
    ("tree", "tree"): "park",
}
LANDUSE_GREEN = {"grass", "park", "garden", "pitch", "playground", "recreation_ground",
                 "village_green", "cemetery", "golf_course"}
ROAD_W = {"motorway": 14, "trunk": 12, "primary": 10, "secondary": 9, "tertiary": 8,
          "residential": 6, "unclassified": 6, "living_street": 5, "service": 4,
          "pedestrian": 4, "footway": 2, "path": 2, "steps": 2, "cycleway": 2}
MAJOR = {"motorway", "trunk", "primary", "secondary"}
FOOT = {"pedestrian", "footway", "path", "steps", "cycleway"}


def polys(g):
    if isinstance(g, Polygon):
        return [] if g.is_empty else [g]
    if isinstance(g, (MultiPolygon, GeometryCollection)):
        return [p for sub in g.geoms for p in polys(sub)]
    return []


class Frame:
    """Local metre grid (east, north) centred on the area's bbox."""

    def __init__(self, bbox, px, frame=None):
        fx0, fy0, fx1, fy1 = frame or bbox
        self.lon0, self.lat0 = (fx0 + fx1) / 2, (fy0 + fy1) / 2
        self.mx = 111320 * math.cos(math.radians(self.lat0))
        self.my = 110574.0
        self.px = px
        xmin, ymin, xmax, ymax = bbox
        self.clip = box(*self.en(xmin, ymin), *self.en(xmax, ymax))

    def en(self, lon, lat):
        return (lon - self.lon0) * self.mx, (lat - self.lat0) * self.my

    def to_m(self, g):
        return shapely.transform(g, lambda a: (a - [self.lon0, self.lat0]) * [self.mx, self.my])

    def to_ll(self, e, n):
        return self.lon0 + e / self.mx, self.lat0 + n / self.my

    def ring(self, coords, z=0.0):
        return [self.xy(c[0], c[1], z) for c in coords]


class Iso(Frame):
    def __init__(self, bbox, px, max_h, frame=None):
        super().__init__(bbox, px, frame)
        self.ox = self.oy = 0
        pts = [self.xy(x, y) for x, y in self.clip.exterior.coords]
        margin = 16
        self.ox = min(p[0] for p in pts) - margin
        self.oy = min(p[1] for p in pts) - max_h * ZK * px - margin
        self.w = round(max(p[0] for p in pts) - self.ox + margin)
        self.h = round(max(p[1] for p in pts) - self.oy + margin)

    def xy(self, e, n, z=0.0):
        return ((e - n) * C * self.px - self.ox,
                (-(e + n) * C * 0.5 - z * ZK) * self.px - self.oy)


class TopDown(Frame):
    def __init__(self, bbox, px, clip=None):
        super().__init__(bbox, px)
        if clip is not None:
            self.clip = clip
        self.x0, self.y0, self.x1, self.y1 = self.clip.bounds
        self.w = math.ceil((self.x1 - self.x0) * px)
        self.h = math.ceil((self.y1 - self.y0) * px)

    def xy(self, e, n, z=0.0):
        return (e - self.x0) * self.px, (self.y1 - n) * self.px


def load(con, area, layer):
    src = DATA / area / f"{layer}.parquet"
    if not src.exists():
        return
    cur = con.execute(f"SELECT * EXCLUDE geometry, ST_AsWKB(geometry) AS g FROM '{src}'")
    cols = [d[0] for d in cur.description]
    for row in cur.fetchall():
        d = dict(zip(cols, row))
        d["g"] = wkb.loads(bytes(d["g"]))
        yield d


def fill(img, iso, geoms, color):
    mask = Image.new("L", img.size, 0)
    d = ImageDraw.Draw(mask)
    for p in (p for g in geoms for p in polys(g)):
        d.polygon(iso.ring(p.exterior.coords), fill=255)
        for hole in p.interiors:
            d.polygon(iso.ring(hole.coords), fill=0)
    img.paste(color, (0, 0), mask)
    return mask


def building_height(b, poly):
    if b["height"]:
        return float(b["height"])
    if b["num_floors"]:
        return b["num_floors"] * FLOOR + 1
    a, r = poly.area, rnd(b["id"], "h")
    for limit, lo, span in ((50, 4, 2), (200, 6, 6), (1000, 8, 10), (5000, 10, 14)):
        if a < limit:
            return lo + span * r
    return 12 + 12 * r


def building_style(b, poly, h):
    key = b["id"]
    if h >= 35:
        wall = pick(TALL_WALLS, key)
        return dict(wall=wall, roof=hexc("#d6c8af"), win=hexc("#4b6d82"), glint=hexc("#dceaf2"))
    wall = pick(WALLS, key)
    tiled = poly.area < 800 and h < 14 and rnd(key, "t") < 0.78
    roof = pick(ROOFS_TILE if tiled else ROOFS_FLAT, key, "r")
    return dict(wall=wall, roof=roof, win=mul(wall, 0.5), glint=None, tiled=tiled)


def draw_building(d, iso, poly, h, s):
    poly = orient(poly, 1.0)
    ring = list(poly.exterior.coords)
    walls = []
    for (x1, y1, *_), (x2, y2, *_) in zip(ring, ring[1:]):
        dx, dy = x2 - x1, y2 - y1
        L = math.hypot(dx, dy)
        if L < 1e-6:
            continue
        nx, ny = dy / L, -dx / L
        if nx + ny >= 0:
            continue
        walls.append(((x1 + x2 + y1 + y2) * C / 2, x1, y1, x2, y2, nx, ny, L))
    walls.sort(reverse=True)

    for _, x1, y1, x2, y2, nx, ny, L in walls:
        t = ((nx - ny) * C + 1) / 2
        shade_min = 0.72 if iso.px < 0.75 else 0.66
        col = mix(mul(s["wall"], shade_min), s["wall"], t)
        d.polygon([iso.xy(x1, y1), iso.xy(x2, y2), iso.xy(x2, y2, h), iso.xy(x1, y1, h)], fill=col)
        if h < 5 or L < 2.5 or s.get("nowin") or iso.px < 1:
            continue
        win = mix(mul(s["win"], 0.8), s["win"], t)
        n = int(L / 2.6)
        half = 0.6 / L
        for k in range(int((h - 1) / FLOOR)):
            z0 = k * FLOOR + 1.0
            for i in range(n):
                a = (i + 0.5) / n
                ax, ay = x1 + (x2 - x1) * (a - half), y1 + (y2 - y1) * (a - half)
                bx, by = x1 + (x2 - x1) * (a + half), y1 + (y2 - y1) * (a + half)
                c = s["glint"] if s["glint"] and rnd(f"{x1}{k}{i}") < 0.08 else win
                d.polygon([iso.xy(ax, ay, z0), iso.xy(bx, by, z0),
                           iso.xy(bx, by, z0 + 1.4), iso.xy(ax, ay, z0 + 1.4)], fill=c)

    roof = iso.ring(ring, h)
    if iso.px < 0.75:
        outl = mul(s["roof"], 0.70) if poly.area >= 350 else None
        d.polygon(roof, fill=s["roof"], outline=outl)
        return
    d.polygon(roof, fill=mul(s["roof"], 0.82))
    for p in polys(poly.buffer(-0.9, join_style=2)):
        d.polygon(iso.ring(p.exterior.coords, h), fill=s["roof"])
        if s.get("tiled"):
            c = p.centroid
            d.line([iso.xy(c.x - 2.0, c.y + 2.0, h), iso.xy(c.x + 2.0, c.y - 2.0, h)],
                   fill=mul(s["roof"], 1.14))
            d.line([iso.xy(c.x - 2.0, c.y + 1.0, h), iso.xy(c.x + 2.0, c.y - 3.0, h)],
                   fill=mul(s["roof"], 0.88))
        elif iso.px >= 1.0 and p.area >= 80:
            c = p.centroid
            u = min(2.4, math.sqrt(p.area) * 0.14)
            unit = [iso.xy(c.x + dx, c.y + dy, h + 0.6) for dx, dy in ((-u, -u), (u, -u), (u, u), (-u, u))]
            d.polygon(unit, fill=mul(s["roof"], 0.90), outline=P["outline"])
    d.polygon(roof, outline=P["outline"])


def draw_tree(d, iso, e, n, key):
    r = 2.2 + rnd(key) * 2.0
    bx, by = iso.xy(e, n)
    if rnd(key, "palm") < 0.35 and iso.px >= 0.5:
        # Tropical coconut palm silhouette for Sri Lanka character.
        top_h = 4.5 + rnd(key, "ph") * 3.0
        lean = (rnd(key, "pl") - 0.5) * 1.8
        tx, ty = iso.xy(e + lean, n, top_h)
        d.line([(bx, by), (tx, ty)], fill=P["trunk"], width=max(1, round(iso.px * 0.6)))
        frond = r * iso.px * 1.15
        for ang in (0.15, 1.0, 2.1, 3.0, 4.1, 5.2):
            fx = tx + math.cos(ang) * frond
            fy = ty + math.sin(ang) * frond * 0.55 + frond * 0.12
            col = P["tree2"] if ang > 3.5 else (P["tree1"] if ang > 1.5 else P["tree0"])
            d.line([(tx, ty), (fx, fy)], fill=col, width=max(1, round(iso.px * 0.9)))
        return
    d.rectangle([bx - 1, by - 2.5 * ZK * iso.px, bx, by], fill=P["trunk"])
    cx, cy = iso.xy(e, n, 2.0 + r)
    rx, ry = r * iso.px, r * iso.px * 0.9
    d.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=P["tree0"])
    d.ellipse([cx - rx * 0.85, cy - ry, cx + rx * 0.6, cy + ry * 0.55], fill=P["tree1"])
    d.ellipse([cx - rx * 0.5, cy - ry * 0.8, cx + rx * 0.05, cy - ry * 0.2], fill=P["tree2"])


class GroundLayers:
    """Ground features in metres with spatial indexes; source(layer) yields feature dicts."""

    ORDER = ("land", "crop", "shrub", "forest", "wetland", "mangrove", "barren", "beach", "grass", "park",
             "lake", "foot", "curb", "road", "major", "ballast")
    COVER = {"crop": "crop", "shrub": "shrub", "forest": "forest", "wetland": "wetland",
             "mangrove": "mangrove", "barren": "barren", "grass": "grass"}

    def __init__(self, frame, source):
        clip = frame.clip
        L = {k: [] for k in (*self.ORDER, "pool", "rail", "major_line")}
        for f in source("land"):
            key = GROUND.get((f["subtype"], f["class"]))
            if key:
                L[key].append(frame.to_m(f["g"]).intersection(clip))
        for f in source("land_cover"):
            key = self.COVER.get(f["subtype"])
            if key and (f["max_zoom"] or 0) >= 15:
                L[key].append(frame.to_m(f["g"]).intersection(clip))
        for f in source("land_use"):
            if f["class"] in LANDUSE_GREEN:
                L["grass"].append(frame.to_m(f["g"]).intersection(clip))
            elif f["class"] in ("farmland", "paddy", "orchard", "plantation"):
                L["crop"].append(frame.to_m(f["g"]).intersection(clip))
        for f in source("water"):
            if f["class"] not in ("ocean", "sea"):
                key = "pool" if f["class"] == "swimming_pool" else "lake"
                L[key].append(frame.to_m(f["g"]).intersection(clip))
        for f in source("roads"):
            g = frame.to_m(f["g"]).intersection(clip)
            if g.is_empty:
                continue
            if f["subtype"] == "rail":
                L["rail"].append(g)
                L["ballast"].append(g.buffer(2.2, 4))
                continue
            w = ROAD_W.get(f["class"])
            if not w:
                continue
            if f["class"] in FOOT:
                L["foot"].append(g.buffer(w / 2, 4))
            else:
                L["curb"].append(g.buffer(w / 2 + 1, 4))
                if f["class"] in MAJOR:
                    L["major"].append(g.buffer(w / 2, 4))
                    L["major_line"].append(g)
                else:
                    L["road"].append(g.buffer(w / 2, 4))
        self.layers = {k: [g for g in v if not g.is_empty] for k, v in L.items()}
        self.trees = {k: STRtree(v) for k, v in self.layers.items()}

    def get(self, key, clip):
        geoms = self.layers[key]
        return [geoms[i].intersection(clip) for i in self.trees[key].query(clip)]


WAVES = np.random.default_rng(7).random((256, 256)) < 0.0015
SPECKLE = np.tile(np.random.default_rng(11).random((64, 64)), (4, 4))


def tiled(pattern, shape, phase):
    py, px = phase
    ph, pw = pattern.shape[:2]
    ys = (np.arange(shape[0]) + py) % ph
    xs = (np.arange(shape[1]) + px) % pw
    return pattern[np.ix_(ys, xs)]


def draw_ground(img, proj, ground, phase=(0, 0), elevation=None, region_origin=(0, 0), tex_block=2):
    """Ocean, coastal shallows, land cover, hillshading, water, roads and rail inside proj.clip.

    phase is the (row, col) offset of img inside the full image modulo 256, so textures line up across tiles."""
    clip = proj.clip
    fill(img, proj, [clip], P["ocean"])
    ocean = np.array(img)
    land_geoms = ground.get("land", clip)

    for key in GroundLayers.ORDER:
        fill(img, proj, ground.get(key, clip), P[key])

    d = ImageDraw.Draw(img)
    if proj.px >= 0.9:
        # Subtle dashed lane centerlines on major roads in high-detail city overlays.
        for r in ground.get("major_line", clip):
            for line in getattr(r, "geoms", [r]):
                if line.geom_type != "LineString" or len(line.coords) < 2:
                    continue
                pts = proj.ring(line.coords)
                for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                    dist = math.hypot(x1 - x0, y1 - y0)
                    if dist < 6:
                        continue
                    step = 10.0
                    n_seg = int(dist / step)
                    for i in range(0, n_seg, 2):
                        t0, t1 = i / max(1, n_seg), min(1.0, (i + 0.9) / max(1, n_seg))
                        d.line(
                            [(x0 + (x1 - x0) * t0, y0 + (y1 - y0) * t0),
                             (x0 + (x1 - x0) * t1, y0 + (y1 - y0) * t1)],
                            fill=P["dash"], width=1,
                        )
    for r in ground.get("rail", clip):
        for line in getattr(r, "geoms", [r]):
            if line.geom_type != "LineString":
                continue
            for off in ((-0.75, 0.75) if proj.px >= 1 else (0,)):
                o = line.offset_curve(off) if off else line
                for part in getattr(o, "geoms", [o]):
                    if len(part.coords) > 1:
                        d.line(proj.ring(part.coords), fill=P["rail"])
    fill(img, proj, ground.get("pool", clip), P["pool"])

    arr = np.array(img)
    clip_mask = (ocean == P["ocean"]).all(-1)
    is_sea_pre = clip_mask & (arr == P["ocean"]).all(-1)
    is_land_pre = (~is_sea_pre) & (arr != P["bg"]).any(-1)

    # Erode clip interior by 3px so 1-2px clip-rounding slivers on inland borders never draw cyan shallows/foam.
    if is_sea_pre.any() and is_land_pre.any():
        interior_mask = np.asarray(
            Image.fromarray((clip_mask * 255).astype(np.uint8), "L").filter(ImageFilter.MinFilter(7))
        ) > 127
        interior_sea = is_sea_pre & interior_mask
        if interior_sea.sum() < 256:
            arr[is_sea_pre] = P["land"]
            is_sea_pre[:] = False
        else:
            sea_reach = np.asarray(
                Image.fromarray((interior_sea * 255).astype(np.uint8), "L").filter(ImageFilter.MaxFilter(9))
            ) > 127
            rim_sliver = is_sea_pre & (~sea_reach) & (~interior_mask)
            if rim_sliver.any():
                arr[rim_sliver] = P["land"]
                is_sea_pre = is_sea_pre & (~rim_sliver)
        is_land_pre = (~is_sea_pre) & (arr != P["bg"]).any(-1)

    # Fast raster coastal shallows & foam (~2ms; skipped completely on pure-ocean or inland regions).
    if proj.px <= 2.5 and is_sea_pre.any() and is_land_pre.any():
        lm_img = Image.fromarray((is_land_pre * 255).astype(np.uint8), "L")
        sh_k = 7 if tex_block == 1 else (11 if proj.px >= 1.0 else 7)
        fm_k = 3 if tex_block == 1 else (5 if proj.px >= 1.0 else 3)
        dil_sh = np.asarray(lm_img.filter(ImageFilter.MaxFilter(sh_k))) > 127
        dil_fm = np.asarray(lm_img.filter(ImageFilter.MaxFilter(fm_k))) > 127
        arr[is_sea_pre & dil_sh] = P["shallow"]
        arr[is_sea_pre & dil_fm] = P["foam"]

    # Record land mask before stamping textures so crop-tile water furrows still receive hillshading.
    is_land_elev = ~(
        is_sea_pre
        | (arr == P["bg"]).all(-1)
        | (arr == P["lake"]).all(-1)
        | (arr == P["pool"]).all(-1)
    )

    if tex_block == 1:
        tex_map = (
            ("forest", FOREST_TILE_1),
            ("mangrove", FOREST_TILE_1),
            ("shrub", SHRUB_TILE_1),
            ("crop", CROP_TILE_1),
            ("land", LAND_TILE_1),
            ("grass", GRASS_TILE_1),
            ("park", GRASS_TILE_1),
        )
    else:
        tex_map = (
            ("forest", FOREST_TILE),
            ("mangrove", FOREST_TILE),
            ("shrub", SHRUB_TILE),
            ("crop", CROP_TILE),
            ("land", LAND_TILE),
            ("grass", GRASS_TILE),
            ("park", GRASS_TILE),
        )

    # Extract masks from the untextured base pass so overlapping texture colors never stomp earlier layers.
    base_arr = arr.copy()
    shape_hw = base_arr.shape[:2]
    for key, tile_pat in tex_map:
        m = (base_arr == P[key]).all(-1)
        if m.any():
            tex = tiled(tile_pat, shape_hw, phase)
            arr[m] = tex[m]

    speck = tiled(SPECKLE, shape_hw, phase)
    for key, dark, light, dk, lk in (
        ("beach", 0.10, 0.09, 0.95, 1.04),
        ("road", 0.09, 0.08, 0.93, 1.07),
        ("major", 0.09, 0.08, 0.93, 1.07),
    ):
        m = (base_arr == P[key]).all(-1)
        if m.any():
            arr[m & (speck < dark)] = mul(P[key], dk)
            arr[m & (speck > 1 - light)] = mul(P[key], lk)

    lake_mask = (base_arr == P["lake"]).all(-1)
    if lake_mask.any():
        l_waves = lake_mask & tiled(WAVES, lake_mask.shape, phase)
        arr[l_waves] = mix(P["lake"], P["wave"], 0.45)

    if elevation is not None and land_geoms and is_land_elev.any():
        elev, shade = elevation.shade(proj, region_origin[0], region_origin[1], img.size[0], img.size[1])
        f = arr.astype(np.float32)
        high = is_land_elev & (elev > 1000.0)
        mid = is_land_elev & (elev > 400.0) & ~high
        f[mid] = f[mid] * 0.88 + np.array([56, 114, 54], dtype=np.float32) * 0.12
        f[high] = f[high] * 0.78 + np.array([75, 139, 60], dtype=np.float32) * 0.22
        f[is_land_elev] *= shade[is_land_elev, None]
        arr = np.clip(np.round(f), 0, 255).astype(np.uint8)

    sea = is_sea_pre & (arr == P["ocean"]).all(-1)
    waves = sea & tiled(WAVES, sea.shape, phase)
    for dx in range(3):
        arr[:, dx:][waves[:, : arr.shape[1] - dx]] = P["wave"]
    return Image.fromarray(arr)


def render(area, px):
    con = duckdb.connect()
    con.execute("LOAD spatial")
    tmp = Iso(AREAS[area], px, 0)

    buildings = []
    for b in load(con, area, "buildings"):
        g = tmp.to_m(b["g"])
        if not tmp.clip.contains(g.centroid):
            continue
        for p in polys(g):
            h = building_height(b, p)
            buildings.append((p, h, building_style(b, p, h)))
    iso = Iso(AREAS[area], px, max(h for _, h, _ in buildings))
    clip = iso.clip

    img = draw_ground(Image.new("RGB", (iso.w, iso.h), P["bg"]), iso, GroundLayers(iso, lambda layer: load(con, area, layer)))

    shadows = []
    for p, h, _ in buildings:
        sh = min(h, 90)
        moved = translate(p, SHADOW[0] * sh, SHADOW[1] * sh)
        shadows.append(unary_union([p, moved]).convex_hull if len(p.exterior.coords) < 12
                       else unary_union([p, moved]))
    mask = np.array(fill(Image.new("L", img.size, 0), iso, shadows, 255)) > 0
    arr = np.array(img)
    arr[mask] = (arr[mask] * np.array([0.66, 0.68, 0.76])).astype(np.uint8)

    img = Image.fromarray(arr)
    d = ImageDraw.Draw(img)

    items = [((p.centroid.x + p.centroid.y) * C, 0, p, h, s) for p, h, s in buildings]
    for f in load(con, area, "land"):
        if f["class"] == "tree" and f["g"].geom_type == "Point":
            g = iso.to_m(f["g"])
            if clip.contains(g):
                items.append(((g.x + g.y) * C, 1, g, f["id"], None))
    items.sort(key=lambda t: -t[0])
    for _, kind, g, a, s in items:
        if kind == 0:
            draw_building(d, iso, g, a, s)
        else:
            draw_tree(d, iso, g.x, g.y, a)
    return img


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("area", choices=AREAS)
    ap.add_argument("--px", type=float, default=2.0, help="pixels per metre")
    args = ap.parse_args()
    img = render(args.area, args.px)
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    path = out / f"{args.area}.png"
    img.save(path, optimize=True)
    print(path, img.size)


if __name__ == "__main__":
    main()
