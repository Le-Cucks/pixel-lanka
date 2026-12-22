"""Export geo-projected Overture/OSM + SRTM reference renders for AI restyling,
and stitch/feather approved AI outputs into pipeline/assets/.

Subcommands:
  overview-refs    Render Level-13 island overview base + land mask + overlapping crops.
  landmark-refs    Render geo-projected base frames for all 19 landmarks.
  zone-refs        Render geo-projected base frames for extra urban heritage zones.
  stitch-overview  Blend AI overview crops onto island_base_L13 with exact coastline mask.
  build-patches    Feather AI landmark/zone plates into RGBA WebPs + patches.json.
"""

import argparse
import copy
import json
import math
from pathlib import Path

import duckdb
import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from shapely import wkb

from elevation import ElevationGrid
from fetch_overture import AREAS, DATA, ROOT, TILES
from landmarks import LANDMARKS, snap
from pixelart import bayer_alpha, pixelize_rgb
from render import Iso, P, hexc
from tiles import FADE_LAND, FADE_SEA, FRAME, MAPS, MAX_H, Source, edge_distance, init_worker, level_dims, make_iso, render_region

ASSETS_DIR = ROOT / "pipeline" / "assets"

# Heritage zone plates (separate from the 19 landmarks so nothing is duplicated).
ZONE_SPECS = [
    dict(
        id="colombo-fort",
        map="colombo",
        maps=["colombo", "island"],
        lon=79.8442,
        lat=6.9336,
        px=2.0,
        w=1152,
        h=768,
        dx=-576,
        dy=-384,
        priority=10,
    ),
    dict(
        id="kandy-center",
        map="kandy",
        maps=["kandy", "island"],
        lon=80.6358,
        lat=7.2918,
        px=2.0,
        w=1152,
        h=768,
        dx=-576,
        dy=-384,
        priority=10,
    ),
    dict(
        id="galle-fort-north",
        map="galle",
        maps=["galle", "island"],
        lon=80.2155,
        lat=6.0320,
        px=2.0,
        w=1152,
        h=768,
        dx=-576,
        dy=-384,
        priority=10,
    ),
]

# Regional crops on the Level-13 island canvas (approx 7813x3912).
# Normalized centers (fx, fy) in land bounding box, cropped to fixed pixel size with generous overlap.
OVERVIEW_REGIONS = [
    ("north_jaffna", 0.08, 0.24, "Jaffna Peninsula, islands, lagoon, Jaffna Fort, Nallur Kovil, Point Pedro"),
    ("nw_mannar", 0.24, 0.30, "Mannar Island causeway, Vavuniya, Kilinochchi, Palk Strait coastline"),
    ("nc_anuradhapura", 0.40, 0.40, "Anuradhapura ancient tanks and stupas, Puttalam lagoon, Wilpattu forests"),
    ("ne_trinco", 0.44, 0.64, "Trincomalee natural harbour, Koneswaram cliff, Polonnaruwa reservoirs, Sigiriya plains"),
    ("west_colombo", 0.59, 0.36, "Colombo metropolis, Negombo lagoon, Gampaha, Kurunegala, western coastline"),
    ("central_highlands", 0.64, 0.55, "Central Highlands, Kandy, Nuwara Eliya, Pidurutalagala, Knuckles, Sri Pada tea hills"),
    ("east_batticaloa", 0.62, 0.80, "Batticaloa lagoon, Ampara paddy plains, eastern golden beaches"),
    ("sw_galle", 0.80, 0.46, "Kalutara, Ratnapura, Sinharaja rainforest, Galle Fort peninsula, Matara coast"),
    ("se_yala", 0.84, 0.72, "Ella Nine Arch highlands, Hambantota port, Kataragama, Yala wildlife coast"),
]


def _detail_spec_for_landmark(lid: str, lon: float, lat: float):
    # Match each landmark to its highest-detail overlay map, or px=1.0 standalone plate for island-only landmarks.
    for mname in ("colombo", "kandy", "galle", "sigiriya", "jaffna"):
        if mname not in AREAS:
            continue
        x0, y0, x1, y1 = AREAS[mname]
        if x0 <= lon <= x1 and y0 <= lat <= y1:
            px = 1.5 if mname == "jaffna" else 2.0
            maps = [mname, "island"]
            dy = -500 if lid == "lotus-tower" else -390
            return mname, maps, px, 960, 640, -480, dy
    return "island", ["island"], 1.0, 960, 640, -480, -380


def _overview_iso_and_dims():
    full_iso = Iso(AREAS["sri-lanka"], 0.25, MAX_H, frame=FRAME)
    levels = math.ceil(math.log2(max(full_iso.w, full_iso.h))) + 1
    dims = level_dims(full_iso.w, full_iso.h, levels)
    ov_lv = 13
    ov_w, ov_h = dims[ov_lv]
    scale = ov_w / full_iso.w
    ov_iso = Iso(AREAS["sri-lanka"], 0.25 * scale, MAX_H, frame=FRAME)
    ov_iso.w, ov_iso.h = ov_w, ov_h
    ov_iso.ox = full_iso.ox * scale
    ov_iso.oy = full_iso.oy * scale
    return ov_lv, ov_iso


def _fill_geoms(img: Image.Image, iso: Iso, con, query: str, color):
    mask = Image.new("L", img.size, 0)
    d = ImageDraw.Draw(mask)
    for (g_bytes,) in con.execute(query).fetchall():
        geom = wkb.loads(bytes(g_bytes))
        m = iso.to_m(geom)
        stack = [m]
        while stack:
            g = stack.pop()
            gt = g.geom_type
            if gt == "Polygon" and not g.is_empty:
                d.polygon(iso.ring(g.exterior.coords), fill=255)
                for hole in g.interiors:
                    d.polygon(iso.ring(hole.coords), fill=0)
            elif hasattr(g, "geoms"):
                stack.extend(g.geoms)
    img.paste(color, (0, 0), mask)
    return mask


def _draw_lines(draw: ImageDraw.ImageDraw, iso: Iso, con, query: str, color, width: int):
    for (g_bytes,) in con.execute(query).fetchall():
        geom = wkb.loads(bytes(g_bytes))
        m = iso.to_m(geom)
        stack = [m]
        while stack:
            g = stack.pop()
            if g.geom_type == "LineString" and len(g.coords) > 1:
                draw.line(iso.ring(g.coords), fill=color, width=width)
            elif hasattr(g, "geoms"):
                stack.extend(g.geoms)


def cmd_overview_refs(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ov_lv, iso = _overview_iso_and_dims()
    w, h = iso.w, iso.h
    print(f"Overview level {ov_lv}: {w}x{h}px (px={iso.px:.6f})")

    con = duckdb.connect(str(DATA / "sri-lanka" / "index.duckdb"), read_only=True)
    con.execute("LOAD spatial")

    img = Image.new("RGB", (w, h), P["bg"])
    # Clip frame ocean fill.
    frame_mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(frame_mask).polygon(iso.ring(iso.clip.exterior.coords), fill=255)
    img.paste(P["ocean"], (0, 0), frame_mask)

    # Land mask (land / island polygons).
    land_mask = _fill_geoms(
        img, iso, con,
        "SELECT ST_AsWKB(geometry) FROM land WHERE subtype = 'land' AND class IN ('land', 'island')",
        P["land"],
    )
    # Remove any small outside-frame land spill.
    lm_arr = np.asarray(land_mask) & np.asarray(frame_mask)
    land_mask = Image.fromarray(lm_arr, "L")

    # Land cover layers (only coarse cartographic shapes or large polygons for speed & clarity).
    for subtype, color in (
        ("crop", P["crop"]),
        ("shrub", P["shrub"]),
        ("grass", P["grass"]),
        ("forest", P["forest"]),
        ("wetland", P["wetland"]),
        ("mangrove", P["mangrove"]),
        ("barren", P["barren"]),
    ):
        _fill_geoms(
            img, iso, con,
            f"SELECT ST_AsWKB(geometry) FROM land_cover WHERE subtype = '{subtype}' AND COALESCE(max_zoom, 0) >= 15",
            color,
        )
    # Farmland / parks from land_use.
    _fill_geoms(
        img, iso, con,
        "SELECT ST_AsWKB(geometry) FROM land_use WHERE class IN ('farmland', 'paddy', 'orchard', 'plantation')",
        P["crop"],
    )
    _fill_geoms(
        img, iso, con,
        "SELECT ST_AsWKB(geometry) FROM land_use WHERE class IN ('grass', 'park', 'golf_course', 'recreation_ground')",
        P["park"],
    )
    # Sand / beaches.
    _fill_geoms(
        img, iso, con,
        "SELECT ST_AsWKB(geometry) FROM land WHERE subtype = 'sand' AND class = 'beach'",
        P["beach"],
    )
    # Inland lakes, reservoirs/tanks, and wide rivers.
    _fill_geoms(
        img, iso, con,
        "SELECT ST_AsWKB(geometry) FROM water WHERE class NOT IN ('ocean', 'sea', 'swimming_pool')",
        P["lake"],
    )

    # Apply SRTM relief shading + highland forest tinting.
    dem = ElevationGrid.load()
    arr = np.asarray(img, dtype=np.float32)
    is_land = lm_arr > 127
    if dem is not None:
        elev, shade = dem.shade(iso, 0, 0, w, h)
        # Keep inland lakes unshaded for clean water.
        lake_px = np.all(np.asarray(img) == P["lake"], axis=-1)
        land_noshade = is_land & ~lake_px
        high = land_noshade & (elev > 900.0)
        mid = land_noshade & (elev > 350.0) & ~high
        arr[mid] = arr[mid] * 0.85 + np.array([56, 118, 62], dtype=np.float32) * 0.15
        arr[high] = arr[high] * 0.72 + np.array([72, 134, 88], dtype=np.float32) * 0.28
        arr[land_noshade] *= shade[land_noshade, None]

    # Subtle coastal shallow turquoise band on sea side of coastline (only within frame).
    sea = (np.asarray(frame_mask) > 127) & ~is_land
    dil1 = np.asarray(land_mask.filter(ImageFilter.MaxFilter(9))) > 127
    dil2 = np.asarray(land_mask.filter(ImageFilter.MaxFilter(19))) > 127
    arr[sea & dil2] = hexc("#3580a4")
    arr[sea & dil1] = hexc("#46a1bd")

    img = Image.fromarray(np.clip(np.round(arr), 0, 255).astype(np.uint8))

    # Urban clusters binned straight in DuckDB SQL from all 8.9M buildings (super fast!).
    print("Querying urban building density bins...")
    k_iso = math.sqrt(0.5) * iso.px
    e_expr = f"(ST_X(ST_Centroid(geometry)) - {iso.lon0}) * {iso.mx}"
    n_expr = f"(ST_Y(ST_Centroid(geometry)) - {iso.lat0}) * {iso.my}"
    rows = con.execute(
        f"SELECT "
        f"CAST(floor((({e_expr} - {n_expr}) * {k_iso} - {iso.ox}) / 4) AS INT) AS bx, "
        f"CAST(floor((-({e_expr} + {n_expr}) * {k_iso * 0.5} - {iso.oy}) / 4) AS INT) AS by, "
        f"count(*) AS cnt FROM buildings GROUP BY 1, 2 HAVING count(*) >= 8"
    ).fetchall()
    d = ImageDraw.Draw(img)
    for bx, by, cnt in rows:
        px0, py0 = bx * 4, by * 4
        if 0 <= px0 < w and 0 <= py0 < h:
            col = hexc("#d46a47") if cnt >= 60 else (hexc("#c88a66") if cnt >= 25 else hexc("#bfb19a"))
            d.rectangle([px0, py0, px0 + 3, py0 + 3], fill=col)

    # Major roads & rail so AI restyling preserves Sri Lanka's exact transport network.
    print("Drawing railways and major highways...")
    _draw_lines(
        d, iso, con,
        "SELECT ST_AsWKB(geometry) FROM roads WHERE subtype = 'rail'",
        P["rail"], 2,
    )
    _draw_lines(
        d, iso, con,
        "SELECT ST_AsWKB(geometry) FROM roads WHERE class IN ('tertiary', 'secondary')",
        hexc("#6e6a64"), 1,
    )
    _draw_lines(
        d, iso, con,
        "SELECT ST_AsWKB(geometry) FROM roads WHERE class IN ('primary', 'trunk', 'motorway')",
        hexc("#4b4945"), 3,
    )
    # Mark key roads lightly so AI clearly tracks expressways & A-roads.
    _draw_lines(
        d, iso, con,
        "SELECT ST_AsWKB(geometry) FROM roads WHERE class IN ('motorway', 'trunk')",
        hexc("#e6c77a"), 1,
    )

    # Apply subtle edge fade matching tiles.py.
    dist = edge_distance(iso, 0, 0, w, h)
    arr = np.asarray(img, dtype=np.float32)
    sea_rgb = (np.asarray(frame_mask) > 127) & ~is_land
    t = np.clip(dist / np.where(sea_rgb, FADE_SEA, FADE_LAND), 0.0, 1.0)
    t = (1.0 - (1.0 - t) ** 2)[..., None]
    bg = np.array(P["bg"], dtype=np.float32)
    img = Image.fromarray(np.round(bg + (arr - bg) * t).astype(np.uint8))

    base_path = out / "island_base_L13.png"
    mask_path = out / "land_mask.png"
    img.save(base_path)
    land_mask.save(mask_path)

    # Compute bounding box of landmass in L13 coordinates so crops cover Sri Lanka tightly.
    ys, xs = np.nonzero(lm_arr)
    lx0, lx1 = int(xs.min()), int(xs.max())
    ly0, ly1 = int(ys.min()), int(ys.max())
    lw, lh = lx1 - lx0, ly1 - ly0
    crop_w, crop_h = 1536, 1536
    crops = []
    for name, fx, fy, desc in OVERVIEW_REGIONS:
        cx = lx0 + round(fx * lw)
        cy = ly0 + round(fy * lh)
        x0 = max(0, min(w - crop_w, cx - crop_w // 2))
        y0 = max(0, min(h - crop_h, cy - crop_h // 2))
        crop_img = img.crop((x0, y0, x0 + crop_w, y0 + crop_h))
        fname = f"region_{name}.png"
        crop_img.save(out / fname)
        crops.append(dict(id=name, file=fname, x0=x0, y0=y0, w=crop_w, h=crop_h, desc=desc))

    manifest = dict(
        level=ov_lv,
        width=w,
        height=h,
        px=iso.px,
        base=base_path.name,
        land_mask=mask_path.name,
        crops=crops,
    )
    (out / "overview_crops.json").write_text(json.dumps(manifest, indent=2))
    print(f"Saved {base_path}, {mask_path}, and {len(crops)} overlapping region crops in {out}")


def _render_box(map_name: str, lon: float, lat: float, px: float, w: int, h: int, dx: int, dy: int, use_map_name: str):
    cfg = copy.deepcopy(MAPS.get(map_name, MAPS["island"]))
    cfg["px"] = px
    iso = make_iso(cfg)
    sx, sy = iso.xy(*iso.en(lon, lat), 0.0)
    rx = round(sx) + dx
    ry = round(sy) + dy
    init_worker(use_map_name, Source(cfg["area"]).featured(iso))
    # Temporarily match worker iso to exact px if island-only landmark rendered at px=1.0.
    import tiles as _tiles
    orig_iso = _tiles.W["iso"]
    _tiles.W["iso"] = iso
    try:
        img = render_region(rx, ry, w, h)
    finally:
        _tiles.W["iso"] = orig_iso
    return img, rx, ry


def cmd_landmark_refs(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    saved_landmarks = {}
    lm_json = TILES / "landmarks.json"
    if lm_json.exists():
        for item in json.loads(lm_json.read_text()):
            saved_landmarks[item["id"]] = (item["lon"], item["lat"])

    island_iso = make_iso(MAPS["island"])
    island_src = Source(MAPS["island"]["area"])
    refs = []
    for lid, name, _si, _ta, lon, lat, pattern, _aliases, _blurb in LANDMARKS:
        if lid in saved_landmarks:
            lon, lat = saved_landmarks[lid]
        else:
            hit = snap(island_src, island_iso, lon, lat, pattern)
            if hit:
                _, _, lon, lat = hit
        map_name, maps, px, w, h, dx, dy = _detail_spec_for_landmark(lid, lon, lat)
        use_map = "colombo" if map_name == "colombo" else "island"
        # Render at exact target px using custom Iso.
        cfg = dict(area="colombo" if map_name == "colombo" else "sri-lanka", px=px, overlay=False)
        iso = Iso(AREAS[cfg["area"]], px, MAX_H, frame=FRAME)
        sx, sy = iso.xy(*iso.en(lon, lat), 0.0)
        rx = round(sx) + dx
        ry = round(sy) + dy
        init_worker(use_map, Source(cfg["area"]).featured(iso))
        import tiles as _tiles
        _tiles.W["iso"] = iso
        img = render_region(rx, ry, w, h)
        fname = f"lm_{lid}.png"
        img.save(out / fname)
        refs.append(dict(
            id=lid,
            name=name,
            kind="landmark",
            maps=maps,
            lon=round(lon, 6),
            lat=round(lat, 6),
            px=px,
            w=w,
            h=h,
            dx=dx,
            dy=dy,
            priority=20,
            file=fname,
        ))
        print(f"  landmark ref {lid:22} ({map_name}, px={px}) -> {fname}")
    (out / "landmark_refs.json").write_text(json.dumps(refs, indent=2))


def cmd_zone_refs(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    refs = []
    for spec in ZONE_SPECS:
        use_map = "colombo" if spec["map"] == "colombo" else "island"
        area = "colombo" if spec["map"] == "colombo" else "sri-lanka"
        iso = Iso(AREAS[area], spec["px"], MAX_H, frame=FRAME)
        sx, sy = iso.xy(*iso.en(spec["lon"], spec["lat"]), 0.0)
        rx = round(sx) + spec["dx"]
        ry = round(sy) + spec["dy"]
        init_worker(use_map, Source(area).featured(iso))
        import tiles as _tiles
        _tiles.W["iso"] = iso
        img = render_region(rx, ry, spec["w"], spec["h"])
        fname = f"zone_{spec['id']}.png"
        img.save(out / fname)
        refs.append({**spec, "kind": "zone", "file": fname})
        print(f"  zone ref {spec['id']:22} ({spec['map']}, px={spec['px']}) -> {fname}")
    (out / "zone_refs.json").write_text(json.dumps(refs, indent=2))


def _feather_weights(w: int, h: int, frac: float = 0.16) -> np.ndarray:
    """Smooth raised-cosine 2D weight mask falling from 1.0 in interior to 0.0 at edges."""
    mx = max(1.0, w * frac)
    my = max(1.0, h * frac)
    xs = np.minimum(np.arange(w, dtype=np.float32) + 0.5, w - (np.arange(w, dtype=np.float32) + 0.5))
    ys = np.minimum(np.arange(h, dtype=np.float32) + 0.5, h - (np.arange(h, dtype=np.float32) + 0.5))
    wx = np.clip(xs / mx, 0.0, 1.0)
    wy = np.clip(ys / my, 0.0, 1.0)
    wx = 0.5 - 0.5 * np.cos(wx * math.pi)
    wy = 0.5 - 0.5 * np.cos(wy * math.pi)
    return wy[:, None] * wx[None, :]


def cmd_stitch_overview(args):
    refs_dir = Path(args.refs_dir)
    ai_dir = Path(args.ai_dir)
    out_path = Path(args.out)
    meta = json.loads((refs_dir / "overview_crops.json").read_text())
    w, h = meta["width"], meta["height"]
    base = np.asarray(Image.open(refs_dir / meta["base"]).convert("RGB"), dtype=np.float32)
    land_mask = Image.open(refs_dir / meta["land_mask"]).convert("L")
    lm_arr = np.asarray(land_mask) > 127

    # Allow AI land detail to extend up to a modest coastal shallow halo (~10px), keeping outer sea crisp & uniform.
    coastal_halo = np.asarray(land_mask.filter(ImageFilter.MaxFilter(21))) > 127

    # Pass 1: measure median land RGB mean/std across the 8 agy tiles for unified Reinhard color grading.
    agy_means, agy_stds = [], []
    for crop in meta["crops"]:
        if crop["id"] == "se_yala":
            continue
        ai_path = ai_dir / crop["file"]
        if not ai_path.exists():
            continue
        x0, y0, cw, ch = crop["x0"], crop["y0"], crop["w"], crop["h"]
        sub_land = lm_arr[y0 : y0 + ch, x0 : x0 + cw]
        if sub_land.sum() < 2000:
            continue
        sample = np.asarray(Image.open(ai_path).convert("RGB").resize((cw, ch), Image.Resampling.LANCZOS), dtype=np.float32)[sub_land]
        agy_means.append(sample.mean(axis=0))
        agy_stds.append(sample.std(axis=0))
    target_mean = np.median(agy_means, axis=0) if agy_means else np.array([98.0, 128.0, 74.0], dtype=np.float32)
    target_std = np.median(agy_stds, axis=0) if agy_stds else np.array([38.0, 32.0, 30.0], dtype=np.float32)

    acc = np.zeros((h, w, 3), dtype=np.float32)
    wsum = np.zeros((h, w), dtype=np.float32)

    for crop in meta["crops"]:
        ai_path = ai_dir / crop["file"]
        if not ai_path.exists():
            print(f"  WARN missing AI crop {ai_path}, skipping")
            continue
        x0, y0, cw, ch = crop["x0"], crop["y0"], crop["w"], crop["h"]
        tile = Image.open(ai_path).convert("RGB").resize((cw, ch), Image.Resampling.LANCZOS)
        if crop["id"] == "se_yala":
            # Soften muse's sharper pine stipples slightly so SE/Yala matches the 8 agy tiles seamlessly.
            tile = tile.filter(ImageFilter.GaussianBlur(radius=0.65))
        t_arr = np.asarray(tile, dtype=np.float32)

        sub_land = lm_arr[y0 : y0 + ch, x0 : x0 + cw]
        if sub_land.sum() > 2000:
            src_mean = t_arr[sub_land].mean(axis=0)
            src_std = np.maximum(t_arr[sub_land].std(axis=0), 8.0)
            scale = np.clip(target_std / src_std, 0.72, 1.30)
            reinhard = np.clip((t_arr - src_mean) * scale + target_mean, 0, 255)
            strength = 0.72 if crop["id"] == "se_yala" else 0.35
            t_arr = t_arr * (1.0 - strength) + reinhard * strength

        wt = _feather_weights(cw, ch, frac=0.18)
        acc[y0 : y0 + ch, x0 : x0 + cw] += t_arr * wt[..., None]
        wsum[y0 : y0 + ch, x0 : x0 + cw] += wt

    has_ai = wsum > 1e-4
    blended = base.copy()
    blended[has_ai] = acc[has_ai] / wsum[has_ai, None]

    # Feather back to exact base ocean & edge fade outside coastal_halo so coastline & outer sea stay spotless.
    inner_mask = Image.fromarray((lm_arr * 255).astype(np.uint8), "L").filter(ImageFilter.MaxFilter(5))
    halo_alpha = np.asarray(inner_mask.filter(ImageFilter.GaussianBlur(radius=4.5)), dtype=np.float32) / 255.0
    halo_alpha[~coastal_halo] = 0.0
    final = base * (1.0 - halo_alpha[..., None]) + blended * halo_alpha[..., None]
    is_pure_bg = np.all(np.abs(final - np.array(P["bg"], dtype=np.float32)) < 1.5, axis=-1)
    out_img = Image.fromarray(np.clip(np.round(final), 0, 255).astype(np.uint8))
    out_arr = np.asarray(pixelize_rgb(out_img, w, h, block=2, dither=12.0)).copy()
    out_arr[is_pure_bg] = P["bg"]
    out_img = Image.fromarray(out_arr, "RGB")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_img.save(out_path, format="WEBP", lossless=True, quality=80, method=6)
    print(f"Stitched overview saved to {out_path} ({out_path.stat().st_size / 1e6:.2f} MB, {w}x{h})")


def _patch_alpha(w: int, h: int, frac: float = 0.14, patch_id: str = "", rgb: np.ndarray | None = None) -> np.ndarray:
    """Rounded-box feather mask fading smoothly to 0 along the outer margin."""
    wt = _feather_weights(w, h, frac=frac)
    if patch_id == "lotus-tower" and rgb is not None:
        # Preserve only the magenta lotus bud, green shaft, and bright silver spire tip (no orange roof halo).
        r, g, b = rgb[..., 0].astype(np.int16), rgb[..., 1].astype(np.int16), rgb[..., 2].astype(np.int16)
        lum = (r + g + b) / 3.0
        yy, xx = np.mgrid[0:h, 0:w]
        bud_box = (yy < int(h * 0.28)) & (xx >= int(w * 0.44)) & (xx <= int(w * 0.56))
        shaft_box = (yy < int(h * 0.28)) & (xx >= int(w * 0.47)) & (xx <= int(w * 0.53))
        tip_box = (yy < int(h * 0.06)) & (xx >= int(w * 0.485)) & (xx <= int(w * 0.515))
        magenta = bud_box & (r > g + 18) & (b > g - 5)
        shaft = shaft_box & (g > r + 6)
        spire_tip = tip_box & (lum > 175)
        keep_mask = magenta | shaft | spire_tip
        dilated = np.asarray(Image.fromarray((keep_mask * 255).astype(np.uint8), "L").filter(ImageFilter.MaxFilter(5)))
        keep_wt = (dilated > 127).astype(np.float32)
        wt = np.maximum(wt, keep_wt)
    return bayer_alpha(wt, block=2)


def _harmonize_patch(rgb: np.ndarray, ref_path: Path | None) -> np.ndarray:
    """Pull outer color balance & contrast subtly toward the exact procedural reference border."""
    if ref_path is None or not ref_path.exists():
        return rgb
    h, w = rgb.shape[:2]
    ref_arr = np.asarray(Image.open(ref_path).convert("RGB").resize((w, h), Image.Resampling.LANCZOS), dtype=np.float32)
    border = np.ones((h, w), dtype=bool)
    my, mx = max(1, int(h * 0.20)), max(1, int(w * 0.20))
    border[my : h - my, mx : w - mx] = False
    ai_f = rgb.astype(np.float32)
    s_mean = ai_f[border].mean(axis=0)
    s_std = np.maximum(ai_f[border].std(axis=0), 10.0)
    r_mean = ref_arr[border].mean(axis=0)
    r_std = np.maximum(ref_arr[border].std(axis=0), 10.0)
    gain = np.clip(r_std / s_std, 0.80, 1.20)
    matched = np.clip((ai_f - s_mean) * gain + r_mean, 0, 255)
    out = ai_f * 0.70 + matched * 0.30
    return np.clip(np.round(out), 0, 255).astype(np.uint8)


def cmd_build_patches(args):
    assets_dir = Path(args.assets_dir)
    ai_dir = Path(args.ai_dir)
    manifest_path = assets_dir / "patches.json"
    registry = {}
    if manifest_path.exists():
        for entry in json.loads(manifest_path.read_text()):
            registry[entry["id"]] = entry

    refs = json.loads(Path(args.refs_manifest).read_text())
    for ref in refs:
        src = ai_dir / ref["file"]
        if not src.exists():
            print(f"  WARN missing AI plate {src}, skipping")
            continue
        w, h = ref["w"], ref["h"]
        img = Image.open(src).convert("RGB").resize((w, h), Image.Resampling.LANCZOS)
        ref_dir = Path(args.refs_manifest).parent
        rgb = _harmonize_patch(np.asarray(img), ref_dir / ref["file"])
        alpha = _patch_alpha(w, h, frac=0.14, patch_id=ref["id"], rgb=rgb)
        rgb = np.asarray(pixelize_rgb(Image.fromarray(rgb, "RGB"), w, h, block=2, dither=14.0))
        rgba = Image.fromarray(np.dstack([rgb, alpha]), "RGBA")
        subdir = "landmarks" if ref["kind"] == "landmark" else "zones"
        out_dir = assets_dir / subdir
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = f"{subdir}/{ref['id']}.webp"
        out_path = assets_dir / out_file
        rgba.save(out_path, format="WEBP", lossless=True, quality=80, method=6)
        registry[ref["id"]] = dict(
            id=ref["id"],
            kind=ref["kind"],
            maps=ref["maps"],
            lon=ref["lon"],
            lat=ref["lat"],
            px=ref["px"],
            w=w,
            h=h,
            dx=ref["dx"],
            dy=ref["dy"],
            priority=ref["priority"],
            file=out_file,
        )
        print(f"  built patch {out_file} ({out_path.stat().st_size / 1024:.0f} KB)")

    entries = sorted(registry.values(), key=lambda e: (e["priority"], e["id"]))
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(entries, indent=1))
    print(f"Updated {manifest_path} with {len(entries)} patches")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ov = sub.add_parser("overview-refs")
    p_ov.add_argument("--out", required=True)

    p_lm = sub.add_parser("landmark-refs")
    p_lm.add_argument("--out", required=True)

    p_zn = sub.add_parser("zone-refs")
    p_zn.add_argument("--out", required=True)

    p_st = sub.add_parser("stitch-overview")
    p_st.add_argument("--refs-dir", required=True)
    p_st.add_argument("--ai-dir", required=True)
    p_st.add_argument("--out", default=str(ASSETS_DIR / "island_overview.webp"))

    p_bp = sub.add_parser("build-patches")
    p_bp.add_argument("--refs-manifest", required=True)
    p_bp.add_argument("--ai-dir", required=True)
    p_bp.add_argument("--assets-dir", default=str(ASSETS_DIR))

    args = ap.parse_args()
    {
        "overview-refs": cmd_overview_refs,
        "landmark-refs": cmd_landmark_refs,
        "zone-refs": cmd_zone_refs,
        "stitch-overview": cmd_stitch_overview,
        "build-patches": cmd_build_patches,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
