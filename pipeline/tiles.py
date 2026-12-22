"""Render maps as huge isometric pixel-art images, tiled as sparse Deep Zoom (DZI) pyramids.

All maps share one projection frame (the Sri Lanka bbox), so every detailed city/heritage map
is an exact, scaled sub-rectangle of the island map and the site can stack it on top as an overlay.

Optimizations:
- 512x512 tiles (~4x fewer HTTP requests and filesystem inodes than 256x256)
- Sparse empty-tile skipping (pure background / pure transparent tiles are never written or fetched)
- Content-addressed canonical ocean dedup in <map>/_c/<hash>.webp (shared URL + browser cache reuse)
- Adaptive WebP encoding (lossless m6 for flat pixel art, lossy q86 when smaller on AI/downsampled tiles)
- Optional stitched AI overview injected at Level 13 for the island map
- Compact RLE tile manifest (<map>/manifest.json) + prefix-sharded search index (<map>/places/)
"""

import argparse
import copy
import errno
import hashlib
import io
import itertools
import json
import math
import os
import shutil
import time
from multiprocessing import get_context
from pathlib import Path

import duckdb
import numpy as np
from PIL import Image, ImageDraw
from shapely import wkb
from shapely.affinity import translate
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from ai_assets import PatchRegistry, load_island_overview
from elevation import ElevationGrid
from fetch_overture import AREAS, DATA, LAYERS, ROOT, TILES
from pixelart import bayer_alpha
from render import (
    SHADOW,
    ZK,
    C,
    GroundLayers,
    Iso,
    P,
    building_height,
    building_style,
    draw_building,
    draw_ground,
    draw_tree,
    fill,
    hexc,
    mix,
    mul,
    polys,
)

TILE = 512
REGION = 4096
MAX_H = 360
FETCH_MARGIN = 300  # metres: buildings just south of a region still poke up into it (landmarks are drawn separately)
FRAME = AREAS["sri-lanka"]
OUT = TILES
FEATURED = {"Colombo Lotus Tower": "lotus"}
LOTUS_TOP = 352
BUD = [(7, 226), (14, 236), (21, 248), (23, 258), (22, 266), (17, 277), (9, 287), (3, 293), (0.5, 297)]

# Base maps dissolve into the background at the frame edge instead of ending in a hard line.
# Sea fades over a wide band; anything else (land cut by the frame, e.g. India) only in the outermost strip,
# so a coast near the edge (Point Pedro is 2.7 km from it) stays crisp.
FADE_SEA, FADE_LAND = 10000, 1500  # metres

MAPS = {
    "island": dict(area="sri-lanka", px=0.25, overlay=False, min_confidence=0.8, region=2048),
    "colombo": dict(area="colombo", px=2.0, overlay=True, min_confidence=0.6),
    "kandy": dict(area="sri-lanka", bbox=AREAS["kandy"], px=2.0, overlay=True, min_confidence=0.7),
    "galle": dict(area="sri-lanka", bbox=AREAS["galle"], px=2.0, overlay=True, min_confidence=0.7),
    "sigiriya": dict(area="sri-lanka", bbox=AREAS["sigiriya"], px=2.0, overlay=True, min_confidence=0.7),
    "jaffna": dict(area="sri-lanka", bbox=AREAS["jaffna"], px=1.5, overlay=True, min_confidence=0.7),
}


def packed(c):
    return (c[0] << 16) | (c[1] << 8) | c[2]


SIMPLE = np.array([packed(P["bg"]), packed(P["ocean"]), packed(P["wave"])], dtype=np.uint32)
EMPTY_CODE = 0
NORMAL_CODE = 1


# ---------- geometry helpers ----------

def unproject(iso, sx, sy):
    a = (sx + iso.ox) / (C * iso.px)
    b = -(sy + iso.oy) / (0.5 * C * iso.px)
    return (a + b) / 2, (b - a) / 2


def screen_box(iso, xs, ys, z_top=0.0, pad=2):
    xs, ys = np.asarray(xs), np.asarray(ys)
    sx = (xs - ys) * C * iso.px - iso.ox
    sy = -(xs + ys) * C * 0.5 * iso.px - iso.oy
    return sx.min() - pad, sy.min() - z_top * ZK * iso.px - pad, sx.max() + pad, sy.max() + pad


def overlaps(bx, w, h):
    return bx[2] >= 0 and bx[0] <= w and bx[3] >= 0 and bx[1] <= h


def map_bbox(cfg):
    return cfg.get("bbox", AREAS[cfg["area"]])


def make_iso(cfg):
    return Iso(map_bbox(cfg), cfg["px"], MAX_H, frame=FRAME)


# ---------- Lotus Tower landmark ----------

def bud_radius(z):
    for (r0, z0), (r1, z1) in zip(BUD, BUD[1:]):
        if z0 <= z <= z1:
            return r0 + (r1 - r0) * (z - z0) / (z1 - z0)
    return 0.0


def draw_lotus(d, iso, cx, cy):
    px = iso.px
    draw_building(d, iso, Point(cx, cy).buffer(30, 24), 8,
                  dict(wall=hexc("#ece4d3"), roof=hexc("#cfc6b4"), win=hexc("#8a8070"), glint=None))
    for i in range(18):
        a = i / 18 * math.tau
        sx, sy = iso.xy(cx + math.cos(a) * 31, cy + math.sin(a) * 31, 9)
        d.ellipse([sx - 3 * px, sy - 2.2 * px, sx + 3 * px, sy + 1.4 * px],
                  fill=hexc("#b65a9c") if i % 2 else hexc("#9c4688"))
    draw_building(d, iso, Point(cx, cy).buffer(7, 20), 228,
                  dict(wall=hexc("#9cc7a4"), roof=hexc("#9cc7a4"), win=hexc("#9cc7a4"), glint=None, nowin=True))
    petal_lo, petal_hi = hexc("#b0508f"), hexc("#d27db4")

    def petals(front):
        for i in range(10):
            a = i / 10 * math.tau + 0.3
            ex, ey = math.cos(a), math.sin(a)
            if ((ex + ey) < 0) != front:
                continue
            base = [iso.xy(cx + math.cos(a + s) * 12, cy + math.sin(a + s) * 12, 229) for s in (-0.28, 0.28)]
            mid = [iso.xy(cx + math.cos(a + s) * 19, cy + math.sin(a + s) * 19, 243) for s in (0.2, -0.2)]
            tip = iso.xy(cx + ex * 23, cy + ey * 23, 254)
            shade = (math.cos(a) - math.sin(a)) * C * 0.5 + 0.5
            d.polygon([base[0], base[1], mid[0], tip, mid[1]], fill=mix(mul(petal_lo, 0.75), petal_hi, shade))

    petals(front=False)
    dark, mid, light = hexc("#7d2f6a"), hexc("#a8458e"), hexc("#cd6fb0")
    for z in np.arange(226, 297.5, 0.5):
        r = bud_radius(z)
        sx, sy = iso.xy(cx, cy, z)
        rx, ry = r * px, r * px * 0.5
        d.ellipse([sx - rx, sy - ry, sx + rx, sy + ry], fill=dark)
        d.ellipse([sx - rx * 0.55, sy - ry, sx + rx, sy + ry * 0.92], fill=mid)
        d.ellipse([sx + rx * 0.2, sy - ry * 0.9, sx + rx * 0.75, sy + ry * 0.5], fill=light)
    petals(front=True)
    d.line([iso.xy(cx, cy, 297), iso.xy(cx, cy, LOTUS_TOP)], fill=hexc("#e2e2e2"), width=max(1, round(px)))
    d.line([iso.xy(cx, cy, 297), iso.xy(cx, cy, 330)], fill=hexc("#bdbdbd"), width=max(1, round(px * 1.6)))


# ---------- data access ----------

def index_path(area):
    return DATA / area / "index.duckdb"


def build_index(area):
    db = index_path(area)
    if db.exists():
        return
    tmp = db.with_name("index.tmp.duckdb")
    tmp.unlink(missing_ok=True)
    con = duckdb.connect(str(tmp))
    con.execute("LOAD spatial")
    for layer in LAYERS:
        src = DATA / area / f"{layer}.parquet"
        if src.exists():
            con.execute(f"CREATE TABLE {layer} AS SELECT * FROM '{src}'")
            con.execute(f"CREATE INDEX {layer}_rtree ON {layer} USING RTREE (geometry)")
    con.close()
    tmp.rename(db)


class Source:
    def __init__(self, area):
        self.con = duckdb.connect(str(index_path(area)), read_only=True,
                                  config={"memory_limit": "768MB", "threads": 2})  # one per worker: keep each small
        self.con.execute("LOAD spatial")
        self.tables = {r[0] for r in self.con.execute("SELECT table_name FROM information_schema.tables").fetchall()}

    def fetch(self, layer, env):
        if layer not in self.tables:
            return
        x0, y0, x1, y1 = env
        cur = self.con.execute(
            f"SELECT * EXCLUDE geometry, ST_AsWKB(geometry) AS g FROM {layer} "
            f"WHERE ST_Intersects(geometry, ST_MakeEnvelope({x0}, {y0}, {x1}, {y1}))")
        cols = [d[0] for d in cur.description]
        for row in cur.fetchall():
            d = dict(zip(cols, row))
            d["g"] = wkb.loads(bytes(d["g"]))
            yield d

    def featured(self, iso):
        names = ", ".join(f"'{n}'" for n in FEATURED)
        out = []
        for name, g in self.con.execute(
                f"SELECT name, ST_AsWKB(geometry) FROM buildings WHERE name IN ({names})").fetchall():
            m = iso.to_m(wkb.loads(bytes(g)))
            if iso.clip.contains(m.centroid):
                out.append(dict(kind=FEATURED[name], name=name, x=m.centroid.x, y=m.centroid.y,
                                r=math.sqrt(m.area / math.pi)))
        return out


def env_ll(iso, bounds, margin=0.0):
    x0, y0, x1, y1 = bounds
    lo = iso.to_ll(x0 - margin, y0 - margin)
    hi = iso.to_ll(x1 + margin, y1 + margin)
    return lo[0], lo[1], hi[0], hi[1]


# ---------- encoding & RLE manifest helpers ----------

def encode_tile_webp(img: Image.Image) -> bytes:
    """Lossless WebP (m4) for flat pixel art; fast lossy q86 (m4) for rich AI/downsampled tiles."""
    if img.getcolors(maxcolors=512) is None:
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=86, alpha_quality=95, method=4)
        return buf.getvalue()
    buf = io.BytesIO()
    img.save(buf, format="WEBP", lossless=True, quality=75, method=4)
    return buf.getvalue()


def rle_encode_grid(grid: np.ndarray) -> list[int]:
    flat = np.asarray(grid, dtype=np.int32).ravel()
    if flat.size == 0:
        return []
    out: list[int] = []
    cur = int(flat[0])
    run = 1
    for v in flat[1:]:
        iv = int(v)
        if iv == cur:
            run += 1
        else:
            out.extend((run, cur))
            cur = iv
            run = 1
    out.extend((run, cur))
    return out


def rle_decode_grid(rle: list[int], cols: int, rows: int) -> np.ndarray:
    total = cols * rows
    out = np.zeros(total, dtype=np.int32)
    pos = 0
    for i in range(0, len(rle), 2):
        count = int(rle[i])
        code = int(rle[i + 1])
        out[pos : min(pos + count, total)] = code
        pos += count
    return out.reshape((rows, cols))


def write_canonical(canon_dir: Path, key: str, img: Image.Image) -> str:
    """Atomically store a canonical tile once by content hash; returns filename."""
    fname = f"{key}.webp"
    canon = canon_dir / fname
    if not canon.exists():
        tmp = canon_dir / f"{key}.{os.getpid()}.tmp"
        try:
            tmp.write_bytes(encode_tile_webp(img))
            os.link(tmp, canon)
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    return fname


def classify_and_save_tile(img: Image.Image, path: Path, canon_dir: Path, overlay: bool) -> str | int:
    """Save tile with empty-skipping and canonical dedup.

    Returns 0 (empty, skipped), 1 (written to path), or canonical filename str (stored once in canon_dir).
    """
    a = np.asarray(img)
    if overlay:
        if img.mode == "RGBA" and (a[..., 3] == 0).all():
            return EMPTY_CODE
        opaque = img.mode != "RGBA" or (a[..., 3] == 255).all()
    else:
        if (a[..., :3] == P["bg"]).all():
            return EMPTY_CODE
        opaque = True

    if opaque and img.size == (TILE, TILE):
        rgb = a[..., :3].astype(np.uint32)
        if np.isin((rgb[..., 0] << 16) | (rgb[..., 1] << 8) | rgb[..., 2], SIMPLE).all():
            key = hashlib.sha1(a.tobytes()).hexdigest()[:12]
            return write_canonical(canon_dir, key, img)

    path.write_bytes(encode_tile_webp(img))
    return NORMAL_CODE


# ---------- region rendering (runs in workers) ----------

W = {}


def init_worker(name, featured):
    cfg = MAPS[name]
    patches = PatchRegistry()
    elevation = None if cfg["overlay"] else ElevationGrid.load()
    W.update(name=name, cfg=cfg, iso=make_iso(cfg), src=Source(cfg["area"]),
             featured=featured, patches=patches, elevation=elevation)


def render_region(rx, ry, w, h):
    iso, src, featured = W["iso"], W["src"], W["featured"]
    patches = W.get("patches")
    elevation = W.get("elevation")
    map_name = W.get("name", "")
    half = iso.px >= 1.5
    rw = math.ceil(w / 2) if half else w
    rh = math.ceil(h / 2) if half else h
    v = copy.copy(iso)
    if half:
        v.px = iso.px / 2.0
        v.ox = (iso.ox + rx) / 2.0
        v.oy = (iso.oy + ry) / 2.0
        v.w, v.h = rw, rh
        phase = ((ry // 2) % 256, (rx // 2) % 256)
        tex_block = 1
    else:
        v.ox, v.oy, v.w, v.h = iso.ox + rx, iso.oy + ry, w, h
        phase = (ry % 256, rx % 256)
        tex_block = 1
    region = Polygon([unproject(iso, rx + dx, ry + dy) for dx, dy in ((-8, -8), (w + 8, -8), (w + 8, h + 8), (-8, h + 8))])
    v.clip = region.intersection(iso.clip)
    if v.clip.is_empty:
        return Image.new("RGB", (w, h), P["bg"])

    img = Image.new("RGB", (rw, rh), P["bg"])
    ground_env = env_ll(iso, v.clip.bounds)
    # v.ox/v.oy already include (rx, ry), so pass region_origin=(0, 0) to elevation.shade(v, ...).
    img = draw_ground(
        img, v, GroundLayers(v, lambda layer: src.fetch(layer, ground_env)),
        phase=phase, elevation=elevation, region_origin=(0, 0), tex_block=tex_block,
    )
    water_mask = None
    if patches is not None:
        ga = np.asarray(img)
        wm = np.zeros(ga.shape[:2], dtype=bool)
        for wc in (P["ocean"], P["wave"], P["shallow"], P["foam"], P["lake"], P["pool"]):
            wm |= (ga == wc).all(-1)
        water_mask = wm

    near = env_ll(iso, v.clip.bounds, FETCH_MARGIN)
    items, shadows = [], []
    for b in src.fetch("buildings", near):
        g = iso.to_m(b["g"])
        c = g.centroid
        if not iso.clip.contains(c):
            continue
        if any(math.dist((c.x, c.y), (f["x"], f["y"])) < max(f["r"], 30) + 4 for f in featured):
            continue
        for p in polys(g):
            h_ = building_height(b, p)
            xs, ys = p.exterior.coords.xy
            sh = min(h_, 90)
            moved = translate(p, SHADOW[0] * sh, SHADOW[1] * sh)
            if iso.px < 0.5:
                shadow = moved
            else:
                u = unary_union([p, moved])
                shadow = u.convex_hull if len(p.exterior.coords) < 12 or u.geom_type != "Polygon" else u
            if overlaps(screen_box(v, *shadow.exterior.coords.xy), rw, rh):
                shadows.append(shadow)
            if overlaps(screen_box(v, xs, ys, h_), rw, rh):
                items.append(((c.x + c.y) * C, 0, p, h_, building_style(b, p, h_)))
    for f in src.fetch("land", near):
        if f["class"] == "tree" and f["g"].geom_type == "Point":
            g = iso.to_m(f["g"])
            if iso.clip.contains(g) and overlaps(screen_box(v, [g.x], [g.y], 10, pad=12), rw, rh):
                items.append(((g.x + g.y) * C, 1, g, f["id"], None))

    has_ai_lotus = patches is not None and patches.has_patch("lotus-tower", map_name)
    for f in featured:
        if f["kind"] == "lotus" and has_ai_lotus:
            continue
        if overlaps(screen_box(v, [f["x"] - 45, f["x"] + 45], [f["y"] - 45, f["y"] + 45], LOTUS_TOP + 5), rw, rh):
            items.append(((f["x"] + f["y"]) * C, 2, Point(f["x"], f["y"]), f["kind"], None))

    if shadows:
        mask = np.array(fill(Image.new("L", img.size, 0), v, shadows, 255)) > 0
        arr = np.array(img)
        fac = np.array([0.78, 0.79, 0.84]) if iso.px < 0.75 else np.array([0.66, 0.68, 0.76])
        arr[mask] = (arr[mask] * fac).astype(np.uint8)
        img = Image.fromarray(arr)
    d = ImageDraw.Draw(img)
    for _, kind, g, a, s in sorted(items, key=lambda t: -t[0]):
        if kind == 0:
            draw_building(d, v, g, a, s)
        elif kind == 1:
            draw_tree(d, v, g.x, g.y, a)
        else:
            draw_lotus(d, v, g.x, g.y)

    if half:
        img = img.resize((rw * 2, rh * 2), Image.Resampling.NEAREST).crop((0, 0, w, h))
        if water_mask is not None:
            wm_img = Image.fromarray((water_mask * 255).astype(np.uint8), "L").resize(
                (rw * 2, rh * 2), Image.Resampling.NEAREST
            ).crop((0, 0, w, h))
            water_mask = np.asarray(wm_img) > 127
    if patches is not None:
        patches.composite_region(img, iso, map_name, rx, ry, water_mask=water_mask)
    return img


def with_alpha(img):
    a = np.asarray(img)
    alpha = ((a != P["bg"]).any(-1) * 255).astype(np.uint8)
    return Image.fromarray(np.dstack([a, alpha]), "RGBA")


def feather_overlay_alpha(iso, img, rx, ry):
    """Feather overlay edges smoothly into the island map, with a wider fade over open ocean."""
    w, h = img.size
    a = np.asarray(img)
    drawn = (a != P["bg"]).any(-1)
    if not drawn.any():
        return Image.fromarray(np.dstack([a, np.zeros((h, w), dtype=np.uint8)]), "RGBA")
    e0, n0, e1, n1 = iso.clip.bounds
    fade_m = min(600.0, 0.16 * min(e1 - e0, n1 - n0))
    sea_fade_m = max(fade_m * 2.2, 900.0)
    d = edge_distance(iso, rx, ry, w, h)
    rgb = a.astype(np.uint32)
    packed_rgb = (rgb[..., 0] << 16) | (rgb[..., 1] << 8) | rgb[..., 2]
    is_sea = np.isin(packed_rgb, SIMPLE[1:])
    band = np.where(is_sea, sea_fade_m, fade_m)
    tt = np.clip(d / band, 0.0, 1.0)
    ease = 1.0 - (1.0 - tt) ** 2
    alpha = np.where(drawn, bayer_alpha(ease, block=2, ox=rx, oy=ry), np.uint8(0))
    return Image.fromarray(np.dstack([a, alpha]), "RGBA")


def link_canonical(store, key, path, make):
    img = None
    for idx in itertools.count():
        canon = store / (f"{key}.webp" if idx == 0 else f"{key}-{idx}.webp")
        if not canon.exists():
            if img is None:
                img = make()
            tmp = store / f"{key}.{os.getpid()}.tmp"
            try:
                img.save(tmp, format="WEBP", lossless=True, method=4)
                os.link(tmp, canon)  # atomic publish: never replace an existing canon while peers link to it
            except FileExistsError:
                pass
            finally:
                tmp.unlink(missing_ok=True)
        try:
            os.link(canon, path)
            return
        except OSError as e:
            if e.errno != errno.EMLINK:  # ext4 caps hard links at 65,000 per inode; roll over to a new shard
                raise


def save_tile(img, path, store):
    """Legacy helper: write a tile; plain sea/blank tiles are stored once and hard-linked."""
    a = np.asarray(img)
    if img.size == (TILE, TILE):
        rgb = a[..., :3].astype(np.uint32)
        if np.isin((rgb[..., 0] << 16) | (rgb[..., 1] << 8) | rgb[..., 2], SIMPLE).all():
            return link_canonical(store, hashlib.sha1(a.tobytes()).hexdigest(), path, lambda: img)
    path.write_bytes(encode_tile_webp(img))


def edge_distance(iso, rx, ry, w, h):
    """Ground distance in metres from each pixel centre to the map frame edge (negative outside)."""
    sx = np.arange(w) + rx + 0.5
    sy = np.arange(h)[:, None] + ry + 0.5
    a = (sx + iso.ox) / (C * iso.px)
    b = -(sy + iso.oy) / (0.5 * C * iso.px)
    e, n = (a + b) / 2, (b - a) / 2
    e0, n0, e1, n1 = iso.clip.bounds
    return np.minimum(np.minimum(e - e0, e1 - e), np.minimum(n - n0, n1 - n))


def near_edge(iso, rx, ry, w, h):
    # distance is a minimum of linear functions, so over a rectangle its minimum is at a corner
    corners = [edge_distance(iso, x, y, 1, 1)[0, 0] for x in (rx, rx + w) for y in (ry, ry + h)]
    return min(corners) < FADE_SEA and max(corners) > -2 * TILE / iso.px


def fade_edges(iso, img, rx, ry):
    w, h = img.size
    if not near_edge(iso, rx, ry, w, h):
        return img
    a = np.asarray(img).astype(np.float32)
    d = edge_distance(iso, rx, ry, w, h)
    rgb = a.astype(np.uint32)
    sea = np.isin((rgb[..., 0] << 16) | (rgb[..., 1] << 8) | rgb[..., 2], SIMPLE[1:])
    t = np.clip(d / np.where(sea, FADE_SEA, FADE_LAND), 0, 1)
    t = (1 - (1 - t) ** 2)[..., None]  # ease-out: stays blue near the coast, darkens mostly at the very edge
    bg = np.array(P["bg"], np.float32)
    return Image.fromarray(np.round(bg + (a - bg) * t).astype(np.uint8))


def region_task(job):
    rx, ry, w, h, top, canon_dir = job
    overlay = W["cfg"]["overlay"]
    img = render_region(rx, ry, w, h)
    if overlay:
        img = feather_overlay_alpha(W["iso"], img, rx, ry)
    else:
        img = fade_edges(W["iso"], img, rx, ry)
    results = []
    top_p, canon_p = Path(top), Path(canon_dir)
    for tx in range(0, w, TILE):
        for ty in range(0, h, TILE):
            col, row = (rx + tx) // TILE, (ry + ty) // TILE
            crop = img.crop((tx, ty, min(tx + TILE, w), min(ty + TILE, h)))
            res = classify_and_save_tile(crop, top_p / f"{col}_{row}.webp", canon_p, overlay)
            if res != EMPTY_CODE:
                results.append((col, row, res))
    return results


# ---------- pyramid ----------

def level_dims(w, h, levels):
    return [(math.ceil(w / 2 ** (levels - 1 - lv)), math.ceil(h / 2 ** (levels - 1 - lv))) for lv in range(levels)]


def shrink(img, mode, size=(TILE, TILE)):
    if mode == "RGBA":
        return img.convert("RGBa").resize(size, Image.BOX).convert("RGBA")
    return img.resize(size, Image.BOX)


def parent_task(job):
    files, canon_dir, lv, col, dims, overlay, child_col_data = job
    files_p, canon_p = Path(files), Path(canon_dir)
    (lw, lh), (cw, ch) = dims
    mode, bg = ("RGBA", (0, 0, 0, 0)) if overlay else ("RGB", P["bg"])
    out_entries = []
    rows = math.ceil(lh / TILE)
    for row in range(rows):
        x0, y0 = col * TILE, row * TILE
        tw, th = min(TILE, lw - x0), min(TILE, lh - y0)
        kids = []
        for dc in (0, 1):
            for dr in (0, 1):
                kc, kr = col * 2 + dc, row * 2 + dr
                if kc * TILE < cw and kr * TILE < ch:
                    kval = child_col_data.get((dc, kr), EMPTY_CODE)
                    if kval != EMPTY_CODE:
                        kids.append((dc, dr, kc, kr, kval))
        if not kids:
            continue

        out = files_p / str(lv) / f"{col}_{row}.webp"

        def compose(crop=True, kids=kids, tw=tw, th=th, x0=x0, y0=y0):
            canvas = Image.new(mode, (TILE * 2, TILE * 2), bg)
            for dc, dr, kc, kr, kval in kids:
                p = (canon_p / kval) if isinstance(kval, str) else (files_p / str(lv + 1) / f"{kc}_{kr}.webp")
                canvas.paste(Image.open(p).convert(mode), (dc * TILE, dr * TILE))
            if crop:
                canvas = canvas.crop((0, 0, min(tw * 2, cw - x0 * 2), min(th * 2, ch - y0 * 2)))
            return shrink(canvas, mode, (tw, th))

        if (len(kids) == 4 and (tw, th) == (TILE, TILE)
                and isinstance(kids[0][4], str) and len({k[4] for k in kids}) == 1):
            key = hashlib.sha1(f"parent-{kids[0][4]}".encode()).hexdigest()[:12]
            res = write_canonical(canon_p, key, compose(crop=False))
        else:
            res = classify_and_save_tile(compose(), out, canon_p, overlay)
        if res != EMPTY_CODE:
            out_entries.append((col, row, res))
    return out_entries


def inject_overview_level(ov_img: Image.Image, lv: int, lw: int, lh: int, files: Path, canon_dir: Path) -> dict:
    if ov_img.size != (lw, lh):
        ov_img = ov_img.resize((lw, lh), Image.Resampling.LANCZOS)
    lv_dir = files / str(lv)
    lv_dir.mkdir(parents=True, exist_ok=True)
    entries = {}
    cols = math.ceil(lw / TILE)
    rows = math.ceil(lh / TILE)
    for row in range(rows):
        for col in range(cols):
            x0, y0 = col * TILE, row * TILE
            crop = ov_img.crop((x0, y0, min(x0 + TILE, lw), min(y0 + TILE, lh)))
            res = classify_and_save_tile(crop, lv_dir / f"{col}_{row}.webp", canon_dir, False)
            if res != EMPTY_CODE:
                entries[(col, row)] = res
    return entries


def blend_l14_with_overview(ov_img: Image.Image, lv: int, lw: int, lh: int, files: Path, canon_dir: Path, cur: dict):
    """Cross-blend land tiles at level 14 with 28% upscaled L13 AI overview for a seamless zoom transition."""
    ov_up = ov_img.resize((lw, lh), Image.Resampling.NEAREST)
    lv_dir = files / str(lv)
    blended_count = 0
    for (col, row), val in list(cur.items()):
        if isinstance(val, str):
            continue  # leave canonical ocean/bg tiles untouched
        tile_path = lv_dir / f"{col}_{row}.webp"
        if not tile_path.exists():
            continue
        t_img = Image.open(tile_path).convert("RGB")
        t_arr = np.asarray(t_img, dtype=np.float32)
        x0, y0 = col * TILE, row * TILE
        ov_crop = np.asarray(ov_up.crop((x0, y0, min(x0 + TILE, lw), min(y0 + TILE, lh))), dtype=np.float32)
        # Only blend land pixels (exclude bg, pure ocean, coastal shallow, and wave highlights).
        is_bg = np.all(np.abs(t_arr - np.array(P["bg"], np.float32)) < 4, axis=-1)
        is_ocean = np.all(np.abs(t_arr - np.array(P["ocean"], np.float32)) < 8, axis=-1)
        mask = ~(is_bg | is_ocean)
        if not mask.any():
            continue
        out = t_arr.copy()
        out[mask] = t_arr[mask] * 0.72 + ov_crop[mask] * 0.28
        tile_path.write_bytes(encode_tile_webp(Image.fromarray(np.clip(np.round(out), 0, 255).astype(np.uint8))))
        blended_count += 1
    print(f"  cross-blended {blended_count} L{lv} land tiles with AI overview", flush=True)


def build_pyramid(pool, files: Path, canon_dir: Path, W_: int, H_: int, overlay: bool,
                  top_entries: dict, overview_img: Image.Image | None = None, overview_level: int = 13,
                  start_level: int | None = None):
    levels = math.ceil(math.log2(max(W_, H_))) + 1
    dims = level_dims(W_, H_, levels)
    level_entries: dict[int, dict] = {}
    if start_level is None:
        level_entries[levels - 1] = top_entries
        lv_range = range(levels - 2, -1, -1)
    else:
        level_entries[start_level] = top_entries
        lv_range = range(start_level - 1, -1, -1)

    for lv in lv_range:
        (files / str(lv)).mkdir(exist_ok=True)
        if overview_img is not None and not overlay and lv == overview_level:
            lw, lh = dims[lv]
            level_entries[lv] = inject_overview_level(overview_img, lv, lw, lh, files, canon_dir)
            print(f"  injected AI island overview at level {lv} ({lw}x{lh}, {len(level_entries[lv])} non-empty tiles)", flush=True)
            continue

        child = level_entries[lv + 1]
        by_col: dict[int, list[tuple[int, object]]] = {}
        for (c, r), val in child.items():
            by_col.setdefault(c, []).append((r, val))
        cols = math.ceil(dims[lv][0] / TILE)
        jobs = []
        for col in range(cols):
            sub = {}
            for dc in (0, 1):
                for r, val in by_col.get(col * 2 + dc, ()):
                    sub[(dc, r)] = val
            if sub:
                jobs.append((str(files), str(canon_dir), lv, col, (dims[lv], dims[lv + 1]), overlay, sub))
        cur = {}
        for out_list in pool.imap_unordered(parent_task, jobs, chunksize=4):
            for c, r, val in out_list:
                cur[(c, r)] = val
        if overview_img is not None and not overlay and lv == overview_level + 1:
            blend_l14_with_overview(overview_img, lv, dims[lv][0], dims[lv][1], files, canon_dir, cur)
        level_entries[lv] = cur
    return levels, dims, level_entries


def build_manifest(W_: int, H_: int, levels: int, dims: list[tuple[int, int]], level_entries: dict[int, dict]) -> dict:
    canonical_files: list[str] = []
    canon_to_code: dict[str, int] = {}
    encoded_levels: dict[str, list[int]] = {}
    for lv in range(levels):
        lw, lh = dims[lv]
        cols = math.ceil(lw / TILE)
        rows = math.ceil(lh / TILE)
        grid = np.zeros((rows, cols), dtype=np.int32)
        for (c, r), val in level_entries.get(lv, {}).items():
            if isinstance(val, str):
                code = canon_to_code.get(val)
                if code is None:
                    code = 2 + len(canonical_files)
                    canonical_files.append(val)
                    canon_to_code[val] = code
                grid[r, c] = code
            else:
                grid[r, c] = NORMAL_CODE
        encoded_levels[str(lv)] = rle_encode_grid(grid)
    return dict(
        tileSize=TILE,
        width=W_,
        height=H_,
        maxLevel=levels - 1,
        canonical=canonical_files,
        levels=encoded_levels,
    )


# ---------- search index ----------

def build_places(src, cfg):
    bx0, by0, bx1, by1 = map_bbox(cfg)
    inside = f"ST_Intersects(geometry, ST_MakeEnvelope({bx0}, {by0}, {bx1}, {by1}))"
    rows = [(n, c or "building", x, y, 1.0, 50.0) for n, c, x, y in src.con.execute(
        f"SELECT name, class, ST_X(ST_Centroid(geometry)), ST_Y(ST_Centroid(geometry)) FROM buildings "
        f"WHERE name IS NOT NULL AND {inside}").fetchall()]
    rows += [(n, (c or "").replace("_", " "), x, y, conf, 50.0) for n, c, x, y, conf in src.con.execute(
        f"SELECT name, category, ST_X(geometry), ST_Y(geometry), confidence FROM places "
        f"WHERE name IS NOT NULL AND confidence >= {cfg['min_confidence']} AND {inside}").fetchall()]
    rows += [(n, "street", x, y, 0.5, 1500.0) for n, x, y in src.con.execute(
        f"SELECT name, ST_X(ST_PointOnSurface(geometry)), ST_Y(ST_PointOnSurface(geometry)) FROM roads "
        f"WHERE name IS NOT NULL AND subtype = 'road' AND {inside}").fetchall()]
    mx, my = 111320 * math.cos(math.radians((by0 + by1) / 2)), 110574.0
    seen, out = set(), []
    for name, cat, lon, lat, score, cell in rows:
        key = (name.lower(), round(lon * mx / cell), round(lat * my / cell))
        if key not in seen:
            seen.add(key)
            out.append([name, cat, round(lon, 5), round(lat, 5), round(score, 2)])
    out.sort(key=lambda t: (-t[4], t[0].lower()))
    return out


def write_places_shards(out_dir: Path, places: list):
    shards_dir = out_dir / "places"
    if shards_dir.exists():
        shutil.rmtree(shards_dir)
    shards_dir.mkdir(parents=True)
    top = places[:1500]
    (shards_dir / "top.json").write_text(json.dumps(top, ensure_ascii=False, separators=(",", ":")))
    buckets: dict[str, list] = {}
    for p in places:
        ch = p[0].strip().lower()[:1]
        key = ch if (ch.isascii() and ch.isalnum()) else "_"
        buckets.setdefault(key, []).append(p)
    for key, items in buckets.items():
        (shards_dir / f"{key}.json").write_text(json.dumps(items, ensure_ascii=False, separators=(",", ":")))
    return len(buckets)


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("map", choices=MAPS)
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--skip-overview", action="store_true", help="do not inject AI island_overview.webp at level 13")
    ap.add_argument("--overview-only", action="store_true", help="build island levels 0..13 only from island_overview.webp")
    ap.add_argument("--only-patches", action="store_true", help="reuse existing L17 tiles, re-render patch regions, and rebuild pyramid")
    args = ap.parse_args()
    cfg = MAPS[args.map]
    t0 = time.time()

    build_index(cfg["area"])
    iso = make_iso(cfg)
    src = Source(cfg["area"])
    featured = src.featured(iso)
    W_, H_ = iso.w, iso.h
    levels = math.ceil(math.log2(max(W_, H_))) + 1
    dims = level_dims(W_, H_, levels)

    # Atomic staging: build completely into .<map>.tmp before swapping over live tiles.
    final_out = OUT / args.map
    out = OUT / f".{args.map}.tmp"
    if out.exists():
        shutil.rmtree(out)
    files, canon_dir = out / f"{args.map}_files", out / "_c"
    canon_dir.mkdir(parents=True)

    ov_img = None
    if args.map == "island" and not args.skip_overview:
        ov_img = load_island_overview()
        if ov_img is not None:
            print(f"  loaded AI island overview: {ov_img.size}", flush=True)

    if args.only_patches:
        assert not cfg["overlay"] and (final_out / "manifest.json").exists(), "--only-patches requires existing island build"
        old_mf = json.loads((final_out / "manifest.json").read_text())
        top_lv = levels - 1
        top = files / str(top_lv)
        top.mkdir(parents=True)
        old_top = final_out / f"{args.map}_files" / str(top_lv)
        for src_tile in old_top.glob("*.webp"):
            os.link(src_tile, top / src_tile.name)
        old_canon = final_out / "_c"
        if old_canon.exists():
            for cf in old_canon.glob("*.webp"):
                os.link(cf, canon_dir / cf.name)
        cols_t, rows_t = math.ceil(W_ / TILE), math.ceil(H_ / TILE)
        old_grid = rle_decode_grid(old_mf["levels"][str(top_lv)], cols_t, rows_t)
        old_canons = old_mf["canonical"]
        top_entries = {}
        for r in range(rows_t):
            for c in range(cols_t):
                code = int(old_grid[r, c])
                if code == 1:
                    top_entries[(c, r)] = NORMAL_CODE
                elif code >= 2:
                    top_entries[(c, r)] = old_canons[code - 2]
        reg = PatchRegistry()
        R = cfg.get("region", REGION)
        p_boxes = []
        for p in reg.patches:
            if args.map not in p.get("maps", [p.get("map")]):
                continue
            scale = iso.px / float(p["px"])
            ax, ay = iso.xy(*iso.en(p["lon"], p["lat"]), 0.0)
            px0, py0 = ax + p["dx"] * scale, ay + p["dy"] * scale
            pw, ph = p["w"] * scale, p["h"] * scale
            p_boxes.append((px0 - 16, py0 - 16, px0 + pw + 16, py0 + ph + 16))
        jobs = []
        for ry in range(0, H_, R):
            for rx in range(0, W_, R):
                rw, rh = min(R, W_ - rx), min(R, H_ - ry)
                if any(bx0 < rx + rw and bx1 > rx and by0 < ry + rh and by1 > ry for bx0, by0, bx1, by1 in p_boxes):
                    jobs.append((rx, ry, rw, rh, str(top), str(canon_dir)))
        print(f"{args.map} --only-patches: re-rendering {len(jobs)} patch regions ({len(p_boxes)} patches)", flush=True)
        with get_context("spawn").Pool(min(args.workers, max(1, len(jobs))), initializer=init_worker, initargs=(args.map, featured),
                                         maxtasksperchild=40) as pool:
            for i, res_list in enumerate(pool.imap_unordered(region_task, jobs), 1):
                for c, r, val in res_list:
                    top_entries[(c, r)] = val
                print(f"  patch regions {i}/{len(jobs)} ({time.time() - t0:.0f}s)", flush=True)
            levels, dims, level_entries = build_pyramid(
                pool, files, canon_dir, W_, H_, False, top_entries,
                overview_img=ov_img, overview_level=13,
            )
    elif args.overview_only:
        assert args.map == "island" and ov_img is not None, "--overview-only requires island + island_overview.webp"
        ov_lv = 13
        lw, lh = dims[ov_lv]
        top_entries = inject_overview_level(ov_img, ov_lv, lw, lh, files, canon_dir)
        print(f"island --overview-only: level {ov_lv} ({lw}x{lh}, {len(top_entries)} tiles)", flush=True)
        with get_context("spawn").Pool(min(args.workers, 4)) as pool:
            levels, dims, level_entries = build_pyramid(
                pool, files, canon_dir, W_, H_, False, top_entries,
                overview_img=ov_img, overview_level=ov_lv, start_level=ov_lv,
            )
    else:
        top = files / str(levels - 1)
        top.mkdir(parents=True)
        R = cfg.get("region", REGION)
        jobs = [(rx, ry, min(R, W_ - rx), min(R, H_ - ry), str(top), str(canon_dir))
                for ry in range(0, H_, R) for rx in range(0, W_, R)]
        print(f"{args.map}: {W_}x{H_}px, {len(jobs)} regions, {levels} levels, tile={TILE}px, {args.workers} workers", flush=True)
        top_entries = {}
        with get_context("spawn").Pool(args.workers, initializer=init_worker, initargs=(args.map, featured),
                                         maxtasksperchild=80) as pool:
            for i, res_list in enumerate(pool.imap_unordered(region_task, jobs), 1):
                for c, r, val in res_list:
                    top_entries[(c, r)] = val
                if i % max(1, len(jobs) // 20) == 0 or i == len(jobs):
                    print(f"  regions {i}/{len(jobs)} ({time.time() - t0:.0f}s)", flush=True)
            levels, dims, level_entries = build_pyramid(
                pool, files, canon_dir, W_, H_, cfg["overlay"], top_entries,
                overview_img=ov_img, overview_level=13,
            )
    print(f"  pyramid done ({time.time() - t0:.0f}s)", flush=True)

    manifest = build_manifest(W_, H_, levels, dims, level_entries)
    (out / "manifest.json").write_text(json.dumps(manifest, separators=(",", ":")))
    (out / f"{args.map}.dzi").write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<Image xmlns="http://schemas.microsoft.com/deepzoom/2008" '
        f'TileSize="{TILE}" Overlap="0" Format="webp"><Size Width="{W_}" Height="{H_}"/></Image>\n')
    places = build_places(src, cfg)
    (out / "places.json").write_text(json.dumps(places, ensure_ascii=False, separators=(",", ":")))
    n_shards = write_places_shards(out, places)

    ver = hashlib.sha1(f"{args.map}-{time.time_ns()}".encode()).hexdigest()[:8]
    entry = dict(
        v=ver,
        dzi=f"{args.map}/{args.map}.dzi",
        manifest=f"{args.map}/manifest.json",
        places=f"{args.map}/places.json",
        placesShards=f"{args.map}/places",
        tileSize=TILE,
        width=W_,
        height=H_,
        px=iso.px,
        ox=iso.ox,
        oy=iso.oy,
        overlay=cfg["overlay"],
        bbox=list(map_bbox(cfg)),
    )
    lotus = next((f for f in featured if f["kind"] == "lotus"), None)
    if lotus and args.map == "colombo":
        init_worker(args.map, featured)
        sx, sy = iso.xy(lotus["x"], lotus["y"], 176)
        render_region(round(sx) - 600, round(sy) - 315, 1200, 630).save(ROOT / "site" / "app" / "opengraph-image.png", optimize=True)
        lon, lat = iso.to_ll(*unproject(iso, *iso.xy(lotus["x"], lotus["y"], 150)))
        entry["start"] = dict(lon=round(lon, 6), lat=round(lat, 6))

    # Atomically swap staged tile directory over live directory.
    old_out = OUT / f".{args.map}.old"
    if old_out.exists():
        shutil.rmtree(old_out)
    if final_out.exists():
        final_out.rename(old_out)
    out.rename(final_out)
    if old_out.exists():
        shutil.rmtree(old_out)

    world_path = OUT / "world.json"
    world = json.loads(world_path.read_text()) if world_path.exists() else {"maps": {}}
    world["v"] = ver
    world["frame"] = dict(lon0=iso.lon0, lat0=iso.lat0, mx=iso.mx, my=iso.my)
    world["maps"][args.map] = entry
    world_tmp = OUT / "world.json.tmp"
    world_tmp.write_text(json.dumps(world, indent=1))
    os.replace(world_tmp, world_path)
    n_files = sum(1 for _ in (final_out / f"{args.map}_files").rglob("*.webp"))
    n_canon = len(manifest["canonical"])
    print(f"done in {time.time() - t0:.0f}s: {n_files} tiles + {n_canon} canonical, {len(places)} places ({n_shards} shards)")


if __name__ == "__main__":
    main()
