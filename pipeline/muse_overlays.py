"""Export procedural half-scale refs, stitch full Meta Muse overlays & overview, and build organic island patches."""

import argparse
import copy
import hashlib
import json
import math
import os
import shutil
import time
from multiprocessing import get_context
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from shapely.affinity import translate
from shapely.geometry import Point, Polygon

from ai_assets import ASSETS_DIR
from elevation import ElevationGrid
from fetch_overture import ROOT, TILES
from landmarks import LANDMARKS, snap
from pixelart import bayer_alpha, quantize_array
from render import (
    SHADOW,
    C,
    GroundLayers,
    P,
    building_height,
    building_style,
    draw_building,
    draw_ground,
    draw_tree,
    fill,
    polys,
)
from tiles import (
    FETCH_MARGIN,
    LOTUS_TOP,
    MAPS,
    TILE,
    Source,
    build_manifest,
    build_places,
    build_pyramid,
    classify_and_save_tile,
    draw_lotus,
    env_ll,
    feather_overlay_alpha,
    level_dims,
    make_iso,
    map_bbox,
    overlaps,
    screen_box,
    unproject,
    write_places_shards,
)

Image.MAX_IMAGE_PIXELS = None

OVERLAY_MAPS = ("colombo", "kandy", "galle", "sigiriya", "jaffna")
REGEN_ISLAND_LMS = ("sri-pada", "nine-arch-bridge", "polonnaruwa", "mihintale", "koneswaram")
ALL_ISLAND_LMS = ("sri-pada", "koneswaram", "nine-arch-bridge", "polonnaruwa", "mihintale",
                  "dambulla", "ruwanwelisaya", "gregory-lake")

FW, FH = 1920, 1280
STEP_X, STEP_Y = 1584, 1056  # ~17.5% overlap
WORK_ROOT = ROOT / "out" / "muse_v2"
BASES_DIR = WORK_ROOT / "bases"
REFS_DIR = WORK_ROOT / "refs"
AI_DIR = WORK_ROOT / "ai"
STITCHED_DIR = WORK_ROOT / "stitched"

WATER_COLORS = (P["ocean"], P["wave"], P["shallow"], P["foam"], P["lake"], P["pool"])


def _water_mask(arr: np.ndarray) -> np.ndarray:
    m = np.zeros(arr.shape[:2], dtype=bool)
    for col in WATER_COLORS:
        m |= (arr == col).all(-1)
    return m


def _raised_cosine_weights(w: int, h: int, frac: float = 0.17) -> np.ndarray:
    mx = max(1.0, w * frac)
    my = max(1.0, h * frac)
    xs = np.minimum(np.arange(w, dtype=np.float32) + 0.5, w - (np.arange(w, dtype=np.float32) + 0.5))
    ys = np.minimum(np.arange(h, dtype=np.float32) + 0.5, h - (np.arange(h, dtype=np.float32) + 0.5))
    wx = 0.5 - 0.5 * np.cos(np.clip(xs / mx, 0.0, 1.0) * math.pi)
    wy = 0.5 - 0.5 * np.cos(np.clip(ys / my, 0.0, 1.0) * math.pi)
    return wy[:, None] * wx[None, :]


def _render_procedural_region(iso, src, featured, elevation, rx_full: int, ry_full: int,
                              w_full: int, h_full: int, half: bool = True) -> Image.Image:
    """Render procedural base without AI patches at half-scale (for overlays) or full-scale (for island)."""
    rw = math.ceil(w_full / 2) if half else w_full
    rh = math.ceil(h_full / 2) if half else h_full
    v = copy.copy(iso)
    if half:
        v.px = iso.px / 2.0
        v.ox = (iso.ox + rx_full) / 2.0
        v.oy = (iso.oy + ry_full) / 2.0
        v.w, v.h = rw, rh
        phase = ((ry_full // 2) % 256, (rx_full // 2) % 256)
    else:
        v.ox, v.oy, v.w, v.h = iso.ox + rx_full, iso.oy + ry_full, rw, rh
        phase = (ry_full % 256, rx_full % 256)

    region = Polygon([unproject(iso, rx_full + dx, ry_full + dy)
                      for dx, dy in ((-8, -8), (w_full + 8, -8), (w_full + 8, h_full + 8), (-8, h_full + 8))])
    v.clip = region.intersection(iso.clip)
    if v.clip.is_empty:
        return Image.new("RGB", (rw, rh), P["bg"])

    img = Image.new("RGB", (rw, rh), P["bg"])
    ground_env = env_ll(iso, v.clip.bounds)
    img = draw_ground(
        img, v, GroundLayers(v, lambda layer: src.fetch(layer, ground_env)),
        phase=phase, elevation=elevation, region_origin=(0, 0), tex_block=1,
    )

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
            shadow = translate(p, SHADOW[0] * sh, SHADOW[1] * sh)
            if overlaps(screen_box(v, *shadow.exterior.coords.xy), rw, rh):
                shadows.append(shadow)
            if overlaps(screen_box(v, xs, ys, h_), rw, rh):
                items.append(((c.x + c.y) * C, 0, p, h_, building_style(b, p, h_)))

    for f in src.fetch("land", near):
        if f["class"] == "tree" and f["g"].geom_type == "Point":
            g = iso.to_m(f["g"])
            if iso.clip.contains(g) and overlaps(screen_box(v, [g.x], [g.y], 10, pad=12), rw, rh):
                items.append(((g.x + g.y) * C, 1, g, f["id"], None))

    for f in featured:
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
    return img


def _grid_origins(total: int, frame: int, step: int) -> list[int]:
    if total <= frame:
        return [0]
    vals = []
    pos = 0
    while True:
        o = min(pos, total - frame)
        if not vals or vals[-1] != o:
            vals.append(o)
        if o >= total - frame:
            break
        pos += step
    return vals


def _export_overlay(name: str):
    cfg = MAPS[name]
    iso = make_iso(cfg)
    src = Source(cfg["area"])
    featured = src.featured(iso)
    elevation = ElevationGrid.load()
    hw, hh = math.ceil(iso.w / 2), math.ceil(iso.h / 2)

    bdir = BASES_DIR / name
    rdir = REFS_DIR / name
    bdir.mkdir(parents=True, exist_ok=True)
    rdir.mkdir(parents=True, exist_ok=True)

    print(f"Exporting {name}: full={iso.w}x{iso.h}, half={hw}x{hh}...", flush=True)
    canvas = Image.new("RGB", (hw, hh), P["bg"])
    chunk = 2048
    for ry_h in range(0, hh, chunk):
        for rx_h in range(0, hw, chunk):
            cw_h = min(chunk, hw - rx_h)
            ch_h = min(chunk, hh - ry_h)
            sub = _render_procedural_region(iso, src, featured, elevation, rx_h * 2, ry_h * 2, cw_h * 2, ch_h * 2, half=True)
            canvas.paste(sub.crop((0, 0, cw_h, ch_h)), (rx_h, ry_h))

    canvas.save(bdir / "base_final.png")
    arr = np.asarray(canvas)
    wmask = _water_mask(arr)
    bgmask = (arr == P["bg"]).all(-1)
    Image.fromarray((wmask * 255).astype(np.uint8), "L").save(bdir / "open_water_mask.png")
    Image.fromarray((bgmask * 255).astype(np.uint8), "L").save(bdir / "bg_mask.png")

    fw = min(FW, hw)
    fh = min(FH, hh)
    xs = _grid_origins(hw, fw, STEP_X)
    ys = _grid_origins(hh, fh, STEP_Y)
    frames = []
    for ri, y0 in enumerate(ys):
        for ci, x0 in enumerate(xs):
            sub_land = (~wmask[y0 : y0 + fh, x0 : x0 + fw]) & (~bgmask[y0 : y0 + fh, x0 : x0 + fw])
            if int(sub_land.sum()) < 500:
                continue
            fid = f"r{ri:02d}_c{ci:02d}"
            fname = f"{fid}.png"
            crop = canvas.crop((x0, y0, x0 + fw, y0 + fh))
            if (fw, fh) != (FW, FH):
                pad = Image.new("RGB", (FW, FH), P["bg"])
                pad.paste(crop, (0, 0))
                crop = pad
            crop.save(rdir / fname)
            frames.append(dict(id=fid, map=name, file=fname, x0=x0, y0=y0, w=fw, h=fh, land_px=int(sub_land.sum())))
    (rdir / "frames.json").write_text(json.dumps(dict(map=name, full_w=iso.w, full_h=iso.h, half_w=hw, half_h=hh, frames=frames), indent=1))
    print(f"  {name}: {len(frames)} land-covering frames written to {rdir}", flush=True)


def _export_overview():
    ov_ref_dir = ROOT / "out" / "refs" / "overview"
    meta = json.loads((ov_ref_dir / "overview_crops.json").read_text())
    base = Image.open(ov_ref_dir / meta["base"]).convert("RGB")
    lm = np.asarray(Image.open(ov_ref_dir / meta["land_mask"]).convert("L")) > 127
    w, h = base.size

    rdir = REFS_DIR / "overview"
    rdir.mkdir(parents=True, exist_ok=True)
    xs = _grid_origins(w, FW, STEP_X)
    ys = _grid_origins(h, FH, STEP_Y)
    frames = []
    for ri, y0 in enumerate(ys):
        for ci, x0 in enumerate(xs):
            sub_lm = lm[y0 : y0 + FH, x0 : x0 + FW]
            if int(sub_lm.sum()) < 500:
                continue
            fid = f"ov_r{ri:02d}_c{ci:02d}"
            fname = f"{fid}.png"
            base.crop((x0, y0, x0 + FW, y0 + FH)).save(rdir / fname)
            frames.append(dict(id=fid, map="overview", file=fname, x0=x0, y0=y0, w=FW, h=FH, land_px=int(sub_lm.sum())))
    (rdir / "frames.json").write_text(json.dumps(dict(map="overview", w=w, h=h, frames=frames), indent=1))
    print(f"  overview: {len(frames)} land-covering frames written to {rdir}", flush=True)


def _export_island_landmarks():
    iso = make_iso(MAPS["island"])
    src = Source(MAPS["island"]["area"])
    elevation = ElevationGrid.load()
    featured = src.featured(iso)
    lm_lookup = {entry[0]: entry for entry in LANDMARKS}

    rdir = REFS_DIR / "island_landmarks"
    rdir.mkdir(parents=True, exist_ok=True)
    items = []
    rw, rh = 480, 320
    for lid in ALL_ISLAND_LMS:
        _, _, _, _, lon, lat, pattern, _, _ = lm_lookup[lid]
        hit = snap(src, iso, lon, lat, pattern)
        if hit:
            _, _, lon, lat = hit
        sx, sy = iso.xy(*iso.en(lon, lat), 0.0)
        rx, ry = round(sx - rw / 2), round(sy - rh / 2)
        crop = _render_procedural_region(iso, src, featured, elevation, rx, ry, rw, rh, half=False)
        raw_name = f"{lid}_ref480.png"
        up_name = f"{lid}.png"
        crop.save(rdir / raw_name)
        crop.resize((FW, FH), Image.Resampling.NEAREST).save(rdir / up_name)
        items.append(dict(
            id=lid,
            file=up_name,
            raw_file=raw_name,
            lon=round(lon, 6),
            lat=round(lat, 6),
            px=iso.px,
            w=rw,
            h=rh,
            dx=-rw // 2,
            dy=-rh // 2,
            regen=lid in REGEN_ISLAND_LMS,
        ))
        print(f"  island lm ref {lid:18} ({lon:.4f}, {lat:.4f}) regen={lid in REGEN_ISLAND_LMS}", flush=True)
    (rdir / "frames.json").write_text(json.dumps(items, indent=1))


def cmd_export_bases(args):
    targets = [args.map] if args.map else list(OVERLAY_MAPS)
    for name in targets:
        _export_overlay(name)
    if not args.map or args.include_extra:
        _export_overview()
        _export_island_landmarks()


def _reinhard_stats(arr: np.ndarray, mask: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    if mask.sum() < 2000:
        return None
    pts = arr[mask].astype(np.float32)
    return pts.mean(axis=0), np.maximum(pts.std(axis=0), 8.0)


def _apply_reinhard(arr: np.ndarray, src_stats, tgt_stats, strength: float) -> np.ndarray:
    s_mean, s_std = src_stats
    t_mean, t_std = tgt_stats
    gain = np.clip(t_std / s_std, 0.80, 1.25)
    f = arr.astype(np.float32)
    matched = np.clip((f - s_mean) * gain + t_mean, 0.0, 255.0)
    return f * (1.0 - strength) + matched * strength


def _stitch_overlay_array(name: str, require_all: bool = False) -> tuple[np.ndarray, dict, int]:
    meta = json.loads((REFS_DIR / name / "frames.json").read_text())
    bdir = BASES_DIR / name
    adir = AI_DIR / name
    base = np.asarray(Image.open(bdir / "base_final.png").convert("RGB"))
    wmask = np.asarray(Image.open(bdir / "open_water_mask.png").convert("L")) > 127
    bgmask = np.asarray(Image.open(bdir / "bg_mask.png").convert("L")) > 127
    land_all = (~wmask) & (~bgmask)

    hh, hw = base.shape[:2]
    loaded = []
    means, stds = [], []
    missing = 0
    for fr in meta["frames"]:
        ap = adir / fr["file"]
        if not ap.exists():
            missing += 1
            if require_all:
                raise FileNotFoundError(f"Missing AI frame {ap}")
            continue
        x0, y0, fw, fh = fr["x0"], fr["y0"], fr["w"], fr["h"]
        img = Image.open(ap).convert("RGB")
        if img.size != (FW, FH):
            img = img.resize((FW, FH), Image.Resampling.LANCZOS)
        crop = np.asarray(img.crop((0, 0, fw, fh)), dtype=np.uint8)
        sub_land = land_all[y0 : y0 + fh, x0 : x0 + fw]
        st = _reinhard_stats(crop, sub_land)
        if st is not None:
            means.append(st[0])
            stds.append(st[1])
        loaded.append((fr, crop, st))

    if means:
        tgt_stats = (np.median(means, axis=0), np.median(stds, axis=0))
    else:
        tgt_stats = _reinhard_stats(base, land_all)

    acc = np.zeros((hh, hw, 3), dtype=np.float32)
    wsum = np.zeros((hh, hw), dtype=np.float32)
    for fr, crop, st in loaded:
        x0, y0, fw, fh = fr["x0"], fr["y0"], fr["w"], fr["h"]
        f = _apply_reinhard(crop, st, tgt_stats, 0.45) if (st is not None and tgt_stats is not None) else crop.astype(np.float32)
        wt = _raised_cosine_weights(fw, fh, frac=0.17)
        acc[y0 : y0 + fh, x0 : x0 + fw] += f * wt[..., None]
        wsum[y0 : y0 + fh, x0 : x0 + fw] += wt

    has_ai = wsum > 1e-4
    blended = base.astype(np.float32).copy()
    blended[has_ai] = acc[has_ai] / wsum[has_ai, None]
    out_f = np.clip(np.round(blended), 0, 255).astype(np.uint8)

    # Exact coastline & water lock:
    lock = wmask | bgmask
    out_f[lock] = base[lock]

    # Fast separable ~20px dilation (4x downsampled MaxFilter(11) -> ~0.15s even on 14858x7732 Colombo).
    dw, dh = max(1, (hw + 3) // 4), max(1, (hh + 3) // 4)
    wm_small = Image.fromarray((wmask * 255).astype(np.uint8), "L").resize((dw, dh), Image.Resampling.BOX)
    wm_dil = wm_small.point(lambda v: 255 if v > 0 else 0).filter(ImageFilter.MaxFilter(11))
    coast_band = np.asarray(wm_dil.resize((hw, hh), Image.Resampling.NEAREST)) > 127
    coast_land = coast_band & land_all & has_ai
    if coast_land.any():
        r_b, b_b = base[..., 0].astype(np.int16), base[..., 2].astype(np.int16)
        r_m, g_m, b_m = out_f[..., 0].astype(np.int16), out_f[..., 1].astype(np.int16), out_f[..., 2].astype(np.int16)
        base_is_blue_glass = b_b > r_b + 15
        muse_fake_sea = (b_m > r_m + 22) & (b_m > g_m + 8)
        revert = coast_land & (~base_is_blue_glass) & muse_fake_sea
        out_f[revert] = base[revert]

    q_mask = has_ai & (~lock)
    if q_mask.any():
        tile_s = 1024
        for yy in range(0, hh, tile_s):
            y1 = min(hh, yy + tile_s)
            for xx in range(0, hw, tile_s):
                x1 = min(hw, xx + tile_s)
                sub_m = q_mask[yy:y1, xx:x1]
                if not sub_m.any():
                    continue
                sub_q = quantize_array(out_f[yy:y1, xx:x1], dither=10.0, ox=xx, oy=yy)
                out_f[yy:y1, xx:x1][sub_m] = sub_q[sub_m]

    return out_f, meta, missing


def _overlay_tile_worker(job):
    name, rx, ry, w, h, top, canon_dir, half_path = job
    iso = make_iso(MAPS[name])
    src_img = Image.open(half_path).convert("RGB")
    hx0, hy0 = rx // 2, ry // 2
    hw, hh = math.ceil(w / 2), math.ceil(h / 2)
    crop_h = src_img.crop((hx0, hy0, min(src_img.width, hx0 + hw), min(src_img.height, hy0 + hh)))
    up = crop_h.resize((crop_h.width * 2, crop_h.height * 2), Image.Resampling.NEAREST).crop((0, 0, w, h))
    img = feather_overlay_alpha(iso, up, rx, ry)
    top_p, canon_p = Path(top), Path(canon_dir)
    results = []
    for tx in range(0, w, TILE):
        for ty in range(0, h, TILE):
            col, row = (rx + tx) // TILE, (ry + ty) // TILE
            crop = img.crop((tx, ty, min(tx + TILE, w), min(ty + TILE, h)))
            res = classify_and_save_tile(crop, top_p / f"{col}_{row}.webp", canon_p, True)
            if res != 0:
                results.append((col, row, res))
    return results


def cmd_stitch_overlay(args):
    name = args.map
    t0 = time.time()
    STITCHED_DIR.mkdir(parents=True, exist_ok=True)
    half_path = STITCHED_DIR / f"{name}_half.png"
    if args.from_half:
        half_img = Image.open(half_path).convert("RGB")
        print(f"Loaded existing {half_path}: {half_img.size}", flush=True)
    else:
        out_arr, meta, missing = _stitch_overlay_array(name, require_all=args.build_tiles and not args.allow_missing)
        half_img = Image.fromarray(out_arr, "RGB")
        half_img.save(half_path)
        prev_w = min(1800, half_img.width)
        prev_h = round(prev_w * half_img.height / half_img.width)
        half_img.resize((prev_w, prev_h), Image.Resampling.NEAREST).save(STITCHED_DIR / f"{name}_preview.png")
        print(f"Stitched {name}: {half_img.size} (missing={missing}/{len(meta['frames'])}) -> {half_path}", flush=True)

    if not args.build_tiles:
        return

    cfg = MAPS[name]
    iso = make_iso(cfg)
    W_, H_ = iso.w, iso.h
    levels = math.ceil(math.log2(max(W_, H_))) + 1
    dims = level_dims(W_, H_, levels)

    final_out = TILES / name
    out = TILES / f".{name}.tmp"
    if out.exists():
        shutil.rmtree(out)
    files = out / f"{name}_files"
    canon_dir = out / "_c"
    top = files / str(levels - 1)
    top.mkdir(parents=True)
    canon_dir.mkdir(parents=True)

    R = 4096
    jobs = [(name, rx, ry, min(R, W_ - rx), min(R, H_ - ry), str(top), str(canon_dir), str(half_path))
            for ry in range(0, H_, R) for rx in range(0, W_, R)]
    print(f"Tiling {name}: {W_}x{H_}px, {len(jobs)} regions, {levels} levels, workers={args.workers}", flush=True)
    top_entries = {}
    with get_context("spawn").Pool(args.workers) as pool:
        for i, res_list in enumerate(pool.imap_unordered(_overlay_tile_worker, jobs), 1):
            for c, r, val in res_list:
                top_entries[(c, r)] = val
            if i % max(1, len(jobs) // 10) == 0 or i == len(jobs):
                print(f"  regions {i}/{len(jobs)} ({time.time() - t0:.0f}s)", flush=True)
        levels, dims, level_entries = build_pyramid(pool, files, canon_dir, W_, H_, True, top_entries)

    manifest = build_manifest(W_, H_, levels, dims, level_entries)
    (out / "manifest.json").write_text(json.dumps(manifest, separators=(",", ":")))
    dzi = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Image xmlns="http://schemas.microsoft.com/deepzoom/2008" '
        f'TileSize="{TILE}" Overlap="0" Format="webp"><Size Width="{W_}" Height="{H_}"/></Image>\n'
    )
    (out / f"{name}.dzi").write_text(dzi)
    src = Source(cfg["area"])
    places = build_places(src, cfg)
    (out / "places.json").write_text(json.dumps(places, ensure_ascii=False, separators=(",", ":")))
    n_shards = write_places_shards(out, places)

    ver = hashlib.sha1(f"{name}-{time.time_ns()}".encode()).hexdigest()[:8]
    entry = dict(
        v=ver,
        dzi=f"{name}/{name}.dzi",
        manifest=f"{name}/manifest.json",
        places=f"{name}/places.json",
        placesShards=f"{name}/places",
        tileSize=TILE,
        width=W_,
        height=H_,
        px=iso.px,
        ox=iso.ox,
        oy=iso.oy,
        overlay=True,
        bbox=list(map_bbox(cfg)),
    )

    if name == "colombo":
        featured = src.featured(iso)
        lotus = next((f for f in featured if f["kind"] == "lotus"), None)
        if lotus:
            sx, sy = iso.xy(lotus["x"], lotus["y"], 176)
            hx, hy = max(0, round(sx / 2) - 300), max(0, round(sy / 2) - 157)
            og = half_img.crop((hx, hy, hx + 600, hy + 315)).resize((1200, 630), Image.Resampling.NEAREST)
            og.save(ROOT / "site" / "app" / "opengraph-image.png", optimize=True)
            hx2, hy2 = max(0, round(sx / 2) - 360), max(0, round(sy / 2) - 225)
            dc = half_img.crop((hx2, hy2, hx2 + 720, hy2 + 450)).resize((1440, 900), Image.Resampling.NEAREST)
            dc.save(ROOT / "docs" / "images" / "colombo.webp", format="WEBP", lossless=True, quality=80, method=4)
            lon, lat = iso.to_ll(*unproject(iso, *iso.xy(lotus["x"], lotus["y"], 150)))
            entry["start"] = dict(lon=round(lon, 6), lat=round(lat, 6))

    old_out = TILES / f".{name}.old"
    if old_out.exists():
        shutil.rmtree(old_out)
    if final_out.exists():
        final_out.rename(old_out)
    out.rename(final_out)
    if old_out.exists():
        shutil.rmtree(old_out)

    world_path = TILES / "world.json"
    world = json.loads(world_path.read_text()) if world_path.exists() else {"maps": {}}
    world["v"] = ver
    world["frame"] = dict(lon0=iso.lon0, lat0=iso.lat0, mx=iso.mx, my=iso.my)
    world["maps"][name] = entry
    w_tmp = TILES / "world.json.tmp"
    w_tmp.write_text(json.dumps(world, indent=1))
    os.replace(w_tmp, world_path)
    n_files = sum(1 for _ in (final_out / f"{name}_files").rglob("*.webp"))
    n_canon = len(manifest["canonical"])
    print(f"done {name} in {time.time() - t0:.0f}s: {n_files} tiles + {n_canon} canonical, {n_shards} shards", flush=True)


def cmd_stitch_overview(_args):
    ov_ref_dir = ROOT / "out" / "refs" / "overview"
    meta_ref = json.loads((ov_ref_dir / "overview_crops.json").read_text())
    meta_f = json.loads((REFS_DIR / "overview" / "frames.json").read_text())
    base = np.asarray(Image.open(ov_ref_dir / meta_ref["base"]).convert("RGB"), dtype=np.float32)
    lm_img = Image.open(ov_ref_dir / meta_ref["land_mask"]).convert("L")
    lm_arr = np.asarray(lm_img) > 127
    coastal_halo = np.asarray(lm_img.filter(ImageFilter.MaxFilter(21))) > 127
    h, w = base.shape[:2]

    adir = AI_DIR / "overview"
    loaded, means, stds = [], [], []
    for fr in meta_f["frames"]:
        ap = adir / fr["file"]
        if not ap.exists():
            raise FileNotFoundError(f"Missing overview AI frame {ap}")
        x0, y0, fw, fh = fr["x0"], fr["y0"], fr["w"], fr["h"]
        crop = np.asarray(Image.open(ap).convert("RGB").resize((fw, fh), Image.Resampling.LANCZOS), dtype=np.uint8)
        st = _reinhard_stats(crop, lm_arr[y0 : y0 + fh, x0 : x0 + fw])
        if st is not None:
            means.append(st[0])
            stds.append(st[1])
        loaded.append((fr, crop, st))

    tgt_stats = (np.median(means, axis=0), np.median(stds, axis=0))
    acc = np.zeros((h, w, 3), dtype=np.float32)
    wsum = np.zeros((h, w), dtype=np.float32)
    for fr, crop, st in loaded:
        x0, y0, fw, fh = fr["x0"], fr["y0"], fr["w"], fr["h"]
        f = _apply_reinhard(crop, st, tgt_stats, 0.40) if st is not None else crop.astype(np.float32)
        wt = _raised_cosine_weights(fw, fh, frac=0.17)
        acc[y0 : y0 + fh, x0 : x0 + fw] += f * wt[..., None]
        wsum[y0 : y0 + fh, x0 : x0 + fw] += wt

    has_ai = wsum > 1e-4
    blended = base.copy()
    blended[has_ai] = acc[has_ai] / wsum[has_ai, None]

    inner_mask = lm_img.filter(ImageFilter.MaxFilter(5))
    halo_alpha = np.asarray(inner_mask.filter(ImageFilter.GaussianBlur(radius=4.0)), dtype=np.float32) / 255.0
    halo_alpha[~coastal_halo] = 0.0
    final = base * (1.0 - halo_alpha[..., None]) + blended * halo_alpha[..., None]

    is_pure_bg = np.all(np.abs(final - np.array(P["bg"], dtype=np.float32)) < 1.5, axis=-1)
    is_pure_ocean = np.all(np.abs(final - np.array(P["ocean"], dtype=np.float32)) < 1.5, axis=-1) & (~coastal_halo)
    out_arr = quantize_array(np.clip(np.round(final), 0, 255).astype(np.uint8), dither=10.0)
    out_arr[is_pure_bg] = P["bg"]
    out_arr[is_pure_ocean] = P["ocean"]

    out_path = ASSETS_DIR / "island_overview.webp"
    out_img = Image.fromarray(out_arr, "RGB")
    out_img.save(out_path, format="WEBP", lossless=True, quality=80, method=6)
    out_img.resize((1600, round(1600 * h / w)), Image.Resampling.NEAREST).save(
        ROOT / "docs" / "images" / "island.webp", format="WEBP", lossless=True, quality=80, method=4
    )
    print(f"Stitched pure-Muse overview: {out_path} ({out_path.stat().st_size / 1e6:.2f} MB, {w}x{h})", flush=True)


def _organic_radial_alpha(w: int, h: int) -> np.ndarray:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
    r = np.sqrt(((xx - cx) / (0.48 * w)) ** 2 + ((yy - cy) / (0.48 * h)) ** 2)
    t = np.clip((0.98 - r) / (0.98 - 0.58), 0.0, 1.0)
    wt = 0.5 - 0.5 * np.cos(t * math.pi)
    return bayer_alpha(wt, block=1)


def _harmonize_border(rgb: np.ndarray, ref_arr: np.ndarray, strength: float = 0.65) -> np.ndarray:
    h, w = rgb.shape[:2]
    border = np.ones((h, w), dtype=bool)
    my, mx = max(1, int(h * 0.22)), max(1, int(w * 0.22))
    border[my : h - my, mx : w - mx] = False
    ai_f = rgb.astype(np.float32)
    ref_f = ref_arr.astype(np.float32)
    s_mean = ai_f[border].mean(axis=0)
    s_std = np.maximum(ai_f[border].std(axis=0), 8.0)
    r_mean = ref_f[border].mean(axis=0)
    r_std = np.maximum(ref_f[border].std(axis=0), 8.0)
    gain = np.clip(r_std / s_std, 0.72, 1.32)
    matched = np.clip((ai_f - s_mean) * gain + r_mean, 0.0, 255.0)
    return np.clip(np.round(ai_f * (1.0 - strength) + matched * strength), 0, 255).astype(np.uint8)


def cmd_build_island_patches(_args):
    items = json.loads((REFS_DIR / "island_landmarks" / "frames.json").read_text())
    old_refs_p = ROOT / "out" / "refs" / "landmarks" / "landmark_refs.json"
    old_refs = {r["id"]: r for r in json.loads(old_refs_p.read_text())} if old_refs_p.exists() else {}
    lm_dir = ASSETS_DIR / "landmarks"
    lm_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for item in items:
        lid = item["id"]
        new_src = AI_DIR / "island_landmarks" / item["file"]
        old_src = ROOT / "out" / "ai" / f"lm_{lid}.png"
        if new_src.exists():
            src_path = new_src
            w, h, px, dx, dy = item["w"], item["h"], item["px"], item["dx"], item["dy"]
            ref_path = REFS_DIR / "island_landmarks" / item["raw_file"]
        elif old_src.exists() and lid in old_refs:
            src_path = old_src
            r = old_refs[lid]
            w, h, px, dx, dy = 640, 426, r["px"], round(r["dx"] * 640 / r["w"]), round(r["dy"] * 426 / r["h"])
            ref_path = ROOT / "out" / "refs" / "landmarks" / r["file"]
        else:
            print(f"  WARN skipping {lid} (missing source)")
            continue

        img = Image.open(src_path).convert("RGB").resize((w, h), Image.Resampling.LANCZOS)
        rgb = np.asarray(img)
        if ref_path.exists():
            ref_arr = np.asarray(Image.open(ref_path).convert("RGB").resize((w, h), Image.Resampling.LANCZOS))
            rgb = _harmonize_border(rgb, ref_arr, strength=0.65)
        rgb = quantize_array(rgb, dither=10.0)
        alpha = _organic_radial_alpha(w, h)
        out_file = f"landmarks/{lid}.webp"
        Image.fromarray(np.dstack([rgb, alpha]), "RGBA").save(
            ASSETS_DIR / out_file, format="WEBP", lossless=True, quality=80, method=6
        )
        entries.append(dict(
            id=lid,
            kind="landmark",
            maps=["island"],
            lon=item["lon"],
            lat=item["lat"],
            px=px,
            w=w,
            h=h,
            dx=dx,
            dy=dy,
            priority=10,
            file=out_file,
        ))
        sz = (ASSETS_DIR / out_file).stat().st_size / 1024
        print(f"  built island patch {out_file} ({w}x{h} @ px={px}, {sz:.0f} KB from {src_path.name})", flush=True)

    (ASSETS_DIR / "patches.json").write_text(json.dumps(entries, indent=1))
    print(f"Updated patches.json with {len(entries)} island-only landmark patches", flush=True)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    pe = sub.add_parser("export-bases")
    pe.add_argument("--map", choices=OVERLAY_MAPS)
    pe.add_argument("--include-extra", action="store_true")

    ps = sub.add_parser("stitch-overlay")
    ps.add_argument("--map", required=True, choices=OVERLAY_MAPS)
    ps.add_argument("--build-tiles", action="store_true")
    ps.add_argument("--allow-missing", action="store_true")
    ps.add_argument("--from-half", action="store_true")
    ps.add_argument("--workers", type=int, default=6)

    sub.add_parser("stitch-overview")
    sub.add_parser("build-island-patches")

    args = ap.parse_args()
    {
        "export-bases": cmd_export_bases,
        "stitch-overlay": cmd_stitch_overlay,
        "stitch-overview": cmd_stitch_overview,
        "build-island-patches": cmd_build_island_patches,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
