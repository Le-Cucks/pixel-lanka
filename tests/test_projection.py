"""Projection, overlay alignment, edge fade, RLE manifest, and AI patch compositing tests."""

import errno
import io
import json
import math
import os
from multiprocessing import get_context

import numpy as np
import pytest
from PIL import Image

from ai_assets import PatchRegistry
from pixelart import PAL_U8, bayer_alpha, pixelize_rgb
from render import GroundLayers, Iso, P, building_style, draw_building, draw_ground
from tiles import (
    FADE_LAND,
    FADE_SEA,
    MAPS,
    edge_distance,
    encode_tile_webp,
    fade_edges,
    feather_overlay_alpha,
    level_dims,
    link_canonical,
    make_iso,
    map_bbox,
    rle_decode_grid,
    rle_encode_grid,
    unproject,
    with_alpha,
)

ISLAND = make_iso(MAPS["island"])
COLOMBO = make_iso(MAPS["colombo"])
POINTS = [(79.8585, 6.9271), (80.6413, 7.2936), (80.0080, 9.6615), (81.2453, 8.5833), (80.2170, 6.0269)]
OVERLAY_NAMES = [n for n, c in MAPS.items() if c["overlay"]]


@pytest.mark.parametrize("lon,lat", POINTS)
def test_lonlat_round_trip(lon, lat):
    e, n = ISLAND.en(lon, lat)
    assert ISLAND.to_ll(e, n) == pytest.approx((lon, lat), abs=1e-9)


@pytest.mark.parametrize("lon,lat", POINTS)
def test_screen_round_trip(lon, lat):
    e, n = ISLAND.en(lon, lat)
    assert unproject(ISLAND, *ISLAND.xy(e, n)) == pytest.approx((e, n), abs=1e-6)


@pytest.mark.parametrize("name", OVERLAY_NAMES)
def test_maps_share_one_frame(name):
    ov = make_iso(MAPS[name])
    assert (ov.lon0, ov.lat0, ov.mx, ov.my) == (ISLAND.lon0, ISLAND.lat0, ISLAND.mx, ISLAND.my)


@pytest.mark.parametrize("name", OVERLAY_NAMES)
def test_overlay_aligns_with_base(name):
    """Mirror of site/lib/geo.ts placement(): every overlay pixel lands on the exact island spot."""
    ov = make_iso(MAPS[name])
    bx0, by0, bx1, by1 = map_bbox(MAPS[name])
    lon, lat = (bx0 + bx1) / 2, (by0 + by1) / 2
    k = ISLAND.px / ov.px
    e, n = ISLAND.en(lon, lat)
    cx, cy = ov.xy(e, n)
    bx, by = ISLAND.xy(e, n)
    assert (cx * k + (ov.ox * k - ISLAND.ox), cy * k + (ov.oy * k - ISLAND.oy)) == pytest.approx((bx, by), abs=1e-6)


@pytest.mark.parametrize("name", OVERLAY_NAMES)
def test_overlay_is_inside_the_island_frame(name):
    cx0, cy0, cx1, cy1 = map_bbox(MAPS[name])
    fx0, fy0, fx1, fy1 = map_bbox(MAPS["island"])
    assert fx0 <= cx0 < cx1 <= fx1 and fy0 <= cy0 < cy1 <= fy1


def test_edge_distance_at_frame_and_centre():
    x0, y0, x1, y1 = ISLAND.clip.bounds
    sx, sy = ISLAND.xy(x0, (y0 + y1) / 2)  # middle of the west edge
    assert edge_distance(ISLAND, sx - 0.5, sy - 0.5, 1, 1)[0, 0] == pytest.approx(0, abs=5)
    cx, cy = ISLAND.xy((x0 + x1) / 2, (y0 + y1) / 2)
    assert edge_distance(ISLAND, cx, cy, 1, 1)[0, 0] == pytest.approx(min(x1 - x0, y1 - y0) / 2, rel=1e-3)


def sea(w=64, h=64):
    return Image.new("RGB", (w, h), P["ocean"])


def test_fade_leaves_the_interior_alone():
    x0, y0, x1, y1 = ISLAND.clip.bounds
    cx, cy = ISLAND.xy((x0 + x1) / 2, (y0 + y1) / 2)
    img = sea()
    assert np.array_equal(np.asarray(fade_edges(ISLAND, img, round(cx), round(cy))), np.asarray(img))


def test_fade_reaches_background_at_the_edge_and_keeps_land_crisper():
    x0, y0, x1, y1 = ISLAND.clip.bounds
    sx, sy = ISLAND.xy(x0 + FADE_LAND / 2, (y0 + y1) / 2)  # inside the frame, within both fade bands
    rx, ry = round(sx) - 1, round(sy) - 1
    water = np.asarray(fade_edges(ISLAND, sea(3, 3), rx, ry))[1, 1].astype(int)
    land = np.asarray(fade_edges(ISLAND, Image.new("RGB", (3, 3), P["forest"]), rx, ry))[1, 1].astype(int)
    bg = np.array(P["bg"])

    def remaining(c, original):
        return np.abs(c - bg).sum() / np.abs(np.array(original) - bg).sum()

    t_sea = 1 - (1 - (FADE_LAND / 2) / FADE_SEA) ** 2
    t_land = 1 - (1 - 0.5) ** 2
    assert remaining(water, P["ocean"]) == pytest.approx(t_sea, abs=0.03)
    assert remaining(land, P["forest"]) == pytest.approx(t_land, abs=0.03)


def test_overlay_alpha_marks_only_drawn_pixels():
    img = Image.new("RGB", (4, 1), P["bg"])
    img.putpixel((2, 0), P["road"])
    assert list(np.asarray(with_alpha(img))[0, :, 3]) == [0, 0, 255, 0]


def test_level_dims_halve_down_to_one_pixel():
    w, h = 1000, 300
    levels = math.ceil(math.log2(max(w, h))) + 1
    dims = level_dims(w, h, levels)
    assert dims[-1] == (w, h) and dims[0] == (1, 1)
    assert all(math.ceil(a[0] / 2) == b[0] for b, a in zip(dims, dims[1:]))


def test_rle_round_trip():
    grid = np.array([
        [0, 0, 0, 2, 2],
        [2, 1, 1, 0, 3],
        [3, 3, 1, 0, 0],
    ], dtype=np.int32)
    encoded = rle_encode_grid(grid)
    decoded = rle_decode_grid(encoded, 5, 3)
    assert np.array_equal(grid, decoded)


def test_encode_tile_webp_valid_and_lossless_for_flat():
    img = Image.new("RGB", (64, 64), P["ocean"])
    img.paste(P["forest"], (10, 10, 40, 40))
    data = encode_tile_webp(img)
    decoded = Image.open(io.BytesIO(data)).convert("RGB")
    assert np.array_equal(np.asarray(decoded), np.asarray(img))


def test_patch_registry_seamless_across_split_regions(tmp_path):
    patch_w, patch_h = 80, 60
    rng = np.random.default_rng(42)
    rgb = rng.integers(0, 256, size=(patch_h, patch_w, 3), dtype=np.uint8)
    alpha = np.full((patch_h, patch_w), 200, dtype=np.uint8)
    patch_img = Image.fromarray(np.dstack([rgb, alpha]), "RGBA")
    patch_path = tmp_path / "test_patch.webp"
    patch_img.save(patch_path, format="WEBP", lossless=True)

    lon, lat = 79.8585, 6.9271
    sx, sy = COLOMBO.xy(*COLOMBO.en(lon, lat), 0.0)
    dx, dy = -patch_w // 2, -patch_h // 2
    manifest = [dict(
        id="test",
        kind="landmark",
        maps=["colombo"],
        lon=lon,
        lat=lat,
        px=COLOMBO.px,
        w=patch_w,
        h=patch_h,
        dx=dx,
        dy=dy,
        priority=10,
        file="test_patch.webp",
    )]
    (tmp_path / "patches.json").write_text(json.dumps(manifest))
    reg = PatchRegistry(tmp_path)

    split_x = round(sx)
    rx0, ry0 = split_x - 60, round(sy) - 50
    full = Image.new("RGB", (120, 100), P["land"])
    reg.composite_region(full, COLOMBO, "colombo", rx0, ry0)

    left = Image.new("RGB", (60, 100), P["land"])
    right = Image.new("RGB", (60, 100), P["land"])
    reg.composite_region(left, COLOMBO, "colombo", rx0, ry0)
    reg.composite_region(right, COLOMBO, "colombo", rx0 + 60, ry0)

    stitched = Image.new("RGB", (120, 100), P["land"])
    stitched.paste(left, (0, 0))
    stitched.paste(right, (60, 0))
    assert np.array_equal(np.asarray(full), np.asarray(stitched))


def _link_worker(args):
    store, out_path = args
    link_canonical(store, "blank", out_path, lambda: Image.new("RGB", (8, 8), P["bg"]))


def test_link_canonical_is_race_free(tmp_path):
    store = tmp_path / "_store"
    store.mkdir()
    with get_context("spawn").Pool(8) as pool:
        for round_idx in range(10):
            key_dir = tmp_path / str(round_idx)
            key_dir.mkdir()
            sub_store = store / str(round_idx)
            sub_store.mkdir()
            jobs = [(sub_store, key_dir / f"{i}.webp") for i in range(8)]
            pool.map(_link_worker, jobs)
            assert all(p.exists() for _, p in jobs)


def test_link_canonical_rolls_over_on_emlink(tmp_path, monkeypatch):
    store = tmp_path / "_store"
    store.mkdir()
    real_link = os.link

    def capped_link(src, dst):
        if os.stat(src).st_nlink >= 3 and "blank" in str(src):
            raise OSError(errno.EMLINK, "Too many links")
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", capped_link)
    for i in range(6):
        out = tmp_path / f"{i}.webp"
        link_canonical(store, "blank", out, lambda: Image.new("RGB", (8, 8), P["bg"]))
        assert out.exists()
    assert (store / "blank.webp").exists()
    assert (store / "blank-1.webp").exists()
    assert (store / "blank-2.webp").exists()


def test_feather_overlay_alpha_fades_at_edge():
    x0, y0, x1, y1 = COLOMBO.clip.bounds
    sx_edge, sy_edge = COLOMBO.xy(x0 + 180, (y0 + y1) / 2)
    sx_mid, sy_mid = COLOMBO.xy((x0 + x1) / 2, (y0 + y1) / 2)
    edge_img = Image.new("RGB", (16, 16), P["forest"])
    mid_img = Image.new("RGB", (16, 16), P["forest"])
    edge_a = np.asarray(feather_overlay_alpha(COLOMBO, edge_img, round(sx_edge), round(sy_edge)))[..., 3]
    mid_a = np.asarray(feather_overlay_alpha(COLOMBO, mid_img, round(sx_mid), round(sy_mid)))[..., 3]
    assert set(np.unique(edge_a)).issubset({0, 255})
    assert 0.0 < (edge_a == 255).mean() < 1.0
    assert (mid_a == 255).all()


def test_pixelize_rgb_uses_palette_and_block_grid():
    rng = np.random.default_rng(7)
    src = Image.fromarray(rng.integers(0, 256, size=(32, 48, 3), dtype=np.uint8), "RGB")
    out = np.asarray(pixelize_rgb(src, 48, 32, block=2, dither=14.0))
    pal_set = {tuple(c) for c in PAL_U8.tolist()}
    assert {tuple(c) for c in out.reshape(-1, 3).tolist()}.issubset(pal_set)
    assert np.array_equal(out[0::2, 0::2], out[1::2, 0::2])
    assert np.array_equal(out[0::2, 0::2], out[0::2, 1::2])
    assert np.array_equal(out[0::2, 0::2], out[1::2, 1::2])


def test_bayer_alpha_is_binary_and_block_aligned():
    wt = np.linspace(0.0, 1.0, 32, dtype=np.float32)[None, :].repeat(16, axis=0)
    wt[:, :2] = 0.0
    wt[:, -2:] = 1.0
    a = bayer_alpha(wt, block=2)
    assert set(np.unique(a)).issubset({0, 255})
    assert (a[:, :2] == 0).all()
    assert (a[:, -2:] == 255).all()
    assert (a[:, 8:24] == 255).mean() > 0.2
    assert (a[:, 8:24] == 0).mean() > 0.2
    assert np.array_equal(a[0::2, 0::2], a[1::2, 1::2])


def test_inland_draw_ground_has_no_spurious_cyan_border():
    bbox = (80.74, 7.94, 80.78, 7.97)
    iso = Iso(bbox, 0.25, 0)
    # Slightly inset land polygon to simulate clip-rounding ocean slivers along the diagonal edge.
    land_poly = iso.clip.buffer(-1.2)
    ground = GroundLayers(iso, lambda layer: [])
    ground.layers["land"] = [land_poly]
    ground.trees["land"] = __import__("shapely").STRtree([land_poly])
    img = Image.new("RGB", (iso.w, iso.h), P["bg"])
    out = np.asarray(draw_ground(img, iso, ground, tex_block=1))
    for k in ("ocean", "shallow", "foam"):
        assert not (out == P[k]).all(-1).any(), f"unexpected {k} pixel on inland clip border"


def test_small_scale_building_has_no_black_outline():
    from PIL import ImageDraw
    from shapely.geometry import box

    iso = Iso((79.82, 7.19, 79.85, 7.22), 0.25, 40)
    poly = box(0, 0, 8, 8)
    s = dict(wall=P["beach"], roof=P["foot"], win=P["outline"], glint=None, tiled=True)
    # Use a real terracotta roof from building_style fallback check too
    real_style = building_style({"id": "small-house-1"}, poly, 6.0)
    s["roof"] = real_style["roof"]
    img = Image.new("RGB", (64, 64), P["land"])
    cx, cy = iso.xy(4, 4, 0)
    iso.ox += cx - 32
    iso.oy += cy - 32
    d = ImageDraw.Draw(img)
    draw_building(d, iso, poly, 6.0, s)
    arr = np.asarray(img)
    assert not (arr == P["outline"]).all(-1).any()
    assert (arr == s["roof"]).all(-1).any()


def test_patch_registry_water_mask_and_downscale_alpha(tmp_path):
    patch = Image.fromarray(np.full((80, 120, 4), [200, 80, 60, 128], dtype=np.uint8), "RGBA")
    patch_path = tmp_path / "p.webp"
    patch.save(patch_path, format="WEBP", lossless=True)
    lon, lat = 80.5, 6.81
    manifest = [dict(
        id="p", kind="landmark", maps=["island"], lon=lon, lat=lat,
        px=1.0, w=120, h=80, dx=-60, dy=-40, priority=10, file="p.webp",
    )]
    (tmp_path / "patches.json").write_text(json.dumps(manifest))
    reg = PatchRegistry(tmp_path)
    sx, sy = ISLAND.xy(*ISLAND.en(lon, lat), 0.0)
    rx, ry = round(sx) - 40, round(sy) - 40
    img = Image.new("RGB", (80, 80), P["land"])
    wm = np.zeros((80, 80), dtype=bool)
    wm[:, :40] = True
    reg.composite_region(img, ISLAND, "island", rx, ry, water_mask=wm)
    out = np.asarray(img)
    assert (out[:, :40] == P["land"]).all()
    changed = (out[:, 40:] != P["land"]).any(-1)
    assert changed.any() and (~changed).any()
