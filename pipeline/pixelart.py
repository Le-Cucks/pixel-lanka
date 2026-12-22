"""Shared retro pixel-art palette, Bayer dithering, and seamless ground textures."""

import math

import numpy as np
from PIL import Image, ImageDraw

# Curated 60-color Sri Lanka isometric pixel-art palette calibrated to island_overview.webp
# and verified on proto_sigiriya_pixel.png / proto_lotus_pixel.png.
HEX_PAL = [
    # Neutrals / outlines / roads
    "#201e1c", "#2a2622", "#3a352f", "#4a4741", "#615d55", "#8a8275",
    # Ocean / shallows / foam / lakes
    "#1c4c6e", "#2c6a90", "#3b83ab", "#4aa5be", "#7ec5d8", "#d2edf2",
    # Jungle / canopy / tropical greens
    "#1e4522", "#2b5c2b", "#387236", "#4b8b3c", "#66a648", "#88bf58", "#a8cf68",
    # Olive / dry-zone scrub / inland land
    "#4d6b3b", "#64804a", "#7f945d", "#99a873",
    # Sand / earth / trunks / paths
    "#cbb890", "#e6d29d", "#f0e1b9", "#9e8b70", "#7d6b55", "#5a4636",
    # Plaster / colonial walls / concrete / pastel walls
    "#f2ede1", "#e5dcc8", "#d6c8af", "#bfa98e", "#a89278",
    "#dfd0b2", "#d8b5a8", "#c8d6bd", "#e8d493", "#c2d2db",
    # Terracotta / clay tile roofs / Sigiriya rock
    "#6b2b1d", "#8f3723", "#b2492d", "#cb6038", "#de7b47", "#e89c62",
    # Glass / skyscrapers / steel
    "#4b6d82", "#7094a8", "#9eb4c2", "#dceaf2",
    # Lotus Tower accents / temple accents
    "#7c2963", "#b34890", "#d975b8", "#8eb897", "#b8d6bd",
    "#c99728", "#e8be42", "#f5de7a", "#b82828", "#e04848", "#2d68b8",
]

PAL_U8 = np.array(
    [[int(h[i : i + 2], 16) for i in (1, 3, 5)] for h in HEX_PAL],
    dtype=np.uint8,
)
PAL = PAL_U8.astype(np.float32)

# Normalized 4x4 Bayer ordered-dither threshold matrix in [-0.5, +0.5].
_BAYER4_INT = np.array([
    [0, 8, 2, 10],
    [12, 4, 14, 6],
    [3, 11, 1, 9],
    [15, 7, 13, 5],
], dtype=np.float32)
BAYER4_01 = (_BAYER4_INT + 0.5) / 16.0
BAYER4 = BAYER4_01 - 0.5

# Perceptual RGB distance weights (red/green/blue).
_WEIGHTS = np.array([2.0, 4.0, 3.0], dtype=np.float32)


def _hexc(h: str) -> tuple[int, int, int]:
    return (int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16))


def quantize_array(arr: np.ndarray, dither: float = 14.0, ox: int = 0, oy: int = 0) -> np.ndarray:
    """Snap an (H, W, 3) uint8/float array to PAL using 4x4 Bayer dithering."""
    h, w = arr.shape[:2]
    f = arr.astype(np.float32)
    if dither > 0.0:
        yy = (np.arange(h) + oy) % 4
        xx = (np.arange(w) + ox) % 4
        f = np.clip(f + BAYER4[np.ix_(yy, xx)][..., None] * dither, 0.0, 255.0)
    flat = f.reshape(-1, 3)
    out = np.empty((flat.shape[0], 3), dtype=np.uint8)
    chunk = 65536
    for i in range(0, flat.shape[0], chunk):
        c = flat[i : i + chunk]
        diff = c[:, None, :] - PAL[None, :, :]
        dist = ((diff * diff) * _WEIGHTS).sum(axis=2)
        out[i : i + chunk] = PAL_U8[np.argmin(dist, axis=1)]
    return out.reshape(h, w, 3)


def pixelize_rgb(img: Image.Image, target_w: int, target_h: int, block: int = 2, dither: float = 14.0) -> Image.Image:
    """Downsample by block, ordered-dither onto PAL, and NEAREST-upscale to exact target size."""
    bw = max(1, target_w // block)
    bh = max(1, target_h // block)
    small = img.convert("RGB").resize((bw, bh), Image.Resampling.LANCZOS)
    q = quantize_array(np.asarray(small), dither=dither)
    out = Image.fromarray(q, "RGB")
    if block > 1 or out.size != (target_w, target_h):
        out = out.resize((target_w, target_h), Image.Resampling.NEAREST)
    return out


def bayer_alpha(wt: np.ndarray, block: int = 2, ox: int = 0, oy: int = 0) -> np.ndarray:
    """Convert float opacity weights [0..1] into crisp binary 0/255 alpha on a block x block grid."""
    h, w = wt.shape
    if block > 1:
        bw = math.ceil(w / block)
        bh = math.ceil(h / block)
        # Pool at block centers so each block x block pixel has one clean opacity sample.
        ys = np.minimum(np.arange(bh) * block + block // 2, h - 1)
        xs = np.minimum(np.arange(bw) * block + block // 2, w - 1)
        wt_b = wt[np.ix_(ys, xs)]
        by = (np.arange(bh) + oy // block) % 4
        bx = (np.arange(bw) + ox // block) % 4
        thr = BAYER4_01[np.ix_(by, bx)]
        on_b = np.where(wt_b >= 0.99, True, np.where(wt_b <= 0.01, False, wt_b >= thr))
        a_b = np.where(on_b, np.uint8(255), np.uint8(0))
        return np.repeat(np.repeat(a_b, block, axis=0), block, axis=1)[:h, :w]
    by = (np.arange(h) + oy) % 4
    bx = (np.arange(w) + ox) % 4
    thr = BAYER4_01[np.ix_(by, bx)]
    on = np.where(wt >= 0.99, True, np.where(wt <= 0.01, False, wt >= thr))
    return np.where(on, np.uint8(255), np.uint8(0))


def _draw_wrapped_ellipse(d: ImageDraw.ImageDraw, cx: int, cy: int, rx: int, ry: int, fill, size: int):
    for dx in (-size, 0, size):
        for dy in (-size, 0, size):
            x0, y0 = cx + dx - rx, cy + dy - ry
            x1, y1 = cx + dx + rx, cy + dy + ry
            if x1 >= 0 and y1 >= 0 and x0 < size and y0 < size:
                d.ellipse((x0, y0, x1, y1), fill=fill)


def _draw_wrapped_line(d: ImageDraw.ImageDraw, x0: int, y0: int, x1: int, y1: int, fill, size: int, width: int = 1):
    for dx in (-size, 0, size):
        for dy in (-size, 0, size):
            d.line(((x0 + dx, y0 + dy), (x1 + dx, y1 + dy)), fill=fill, width=width)


def _build_forest_tile(size: int = 256, block: int = 2, seed: int = 101) -> np.ndarray:
    """Seamless dense isometric pixel-art tropical canopy texture."""
    cs = size // block
    rng = np.random.default_rng(seed)
    c_deep = _hexc("#1e4522")
    c_dark = _hexc("#2b5c2b")
    c_mid = _hexc("#387236")
    c_leaf = _hexc("#4b8b3c")
    c_hi = _hexc("#66a648")
    c_sun = _hexc("#88bf58")
    c_trunk = _hexc("#5a4636")

    img = Image.new("RGB", (cs, cs), c_dark)
    d = ImageDraw.Draw(img)

    # Subtle mottled undergrowth before canopy crowns.
    u = rng.random((cs, cs))
    arr = np.array(img)
    arr[u < 0.24] = c_deep
    arr[u > 0.80] = c_mid
    img = Image.fromarray(arr, "RGB")
    d = ImageDraw.Draw(img)

    # Overlapping rounded tree crowns on a jittered grid so canopies tile densely with no flat gaps.
    spacing = 8 if cs >= 128 else 7
    grid_n = max(4, round(cs / spacing))
    step = cs / grid_n
    crowns = []
    for gy in range(grid_n):
        for gx in range(grid_n):
            cx = int((gx + 0.15 + rng.random() * 0.70) * step) % cs
            cy = int((gy + 0.15 + rng.random() * 0.70) * step) % cs
            rx = int(rng.integers(3, 6))
            ry = max(2, int(round(rx * 0.82)))
            palm = rng.random() < 0.08
            crowns.append((cy, cx, rx, ry, palm, int(rng.integers(0, 3))))

    for cy, cx, rx, ry, palm, variant in sorted(crowns, key=lambda t: t[0]):
        if palm:
            _draw_wrapped_ellipse(d, cx - 1, cy + 2, rx, max(2, ry - 1), c_deep, cs)
            for k in range(5):
                ang = k * (2.0 * math.pi / 5.0) + 0.35
                fx = int(round(cx + math.cos(ang) * (rx + 1)))
                fy = int(round(cy + math.sin(ang) * (ry + 1) * 0.75))
                col = c_sun if ang > 3.2 else c_hi
                _draw_wrapped_line(d, cx, cy, fx, fy, col, cs, width=1)
            for dx in (-cs, 0, cs):
                for dy in (-cs, 0, cs):
                    px, py = cx + dx, cy + dy
                    if 0 <= px < cs and 0 <= py < cs:
                        d.point((px, py), fill=c_trunk)
            continue
        # Ground drop shadow on SW side (sun from ENE).
        _draw_wrapped_ellipse(d, cx - 1, cy + 2, rx, max(2, ry - 1), c_deep, cs)
        # Crown silhouette + shaded underside + bright ENE highlight.
        _draw_wrapped_ellipse(d, cx, cy, rx, ry, c_dark, cs)
        base_col = c_mid if variant < 2 else c_leaf
        hi_col = c_leaf if variant == 0 else (c_hi if variant == 1 else c_sun)
        _draw_wrapped_ellipse(d, cx, cy - 1, max(2, rx - 1), max(2, ry - 1), base_col, cs)
        _draw_wrapped_ellipse(d, cx + 1, cy - 2, max(1, rx - 2), max(1, ry - 2), hi_col, cs)
        if variant == 2 and rx >= 4:
            for dx in (-cs, 0, cs):
                for dy in (-cs, 0, cs):
                    px, py = cx + 1 + dx, cy - 2 + dy
                    if 0 <= px < cs and 0 <= py < cs:
                        d.point((px, py), fill=c_sun)

    out = np.asarray(img)
    if block > 1:
        out = np.repeat(np.repeat(out, block, axis=0), block, axis=1)
    return out[:size, :size].copy()


def _build_shrub_tile(size: int = 256, block: int = 2, seed: int = 202) -> np.ndarray:
    """Seamless dry-zone scrubland pixel texture with olive bushes and bare earth flecks."""
    cs = size // block
    rng = np.random.default_rng(seed)
    c_base = _hexc("#64804a")
    c_olive = _hexc("#7f945d")
    c_deep = _hexc("#4d6b3b")
    c_bush = _hexc("#387236")
    c_hi = _hexc("#88bf58")
    c_earth = _hexc("#9e8b70")

    arr = np.full((cs, cs, 3), c_base, dtype=np.uint8)
    u = rng.random((cs, cs))
    arr[u < 0.22] = c_olive
    arr[u > 0.84] = c_deep
    arr[(u > 0.48) & (u < 0.53)] = c_earth

    img = Image.fromarray(arr, "RGB")
    d = ImageDraw.Draw(img)
    n_bushes = max(24, (cs * cs) // 120)
    for _ in range(n_bushes):
        cx = int(rng.integers(0, cs))
        cy = int(rng.integers(0, cs))
        rx = int(rng.integers(1, 3))
        ry = max(1, rx - 1)
        _draw_wrapped_ellipse(d, cx, cy + 1, rx, ry, c_deep, cs)
        _draw_wrapped_ellipse(d, cx, cy, rx, ry, c_bush, cs)
        if rng.random() < 0.55:
            d.point((cx % cs, cy % cs), fill=c_hi)

    out = np.asarray(img)
    if block > 1:
        out = np.repeat(np.repeat(out, block, axis=0), block, axis=1)
    return out[:size, :size].copy()


def _build_crop_tile(size: int = 256, block: int = 2, seed: int = 303) -> np.ndarray:
    """Seamless 2:1 isometric terraced paddy and tea-field pixel texture."""
    cs = size // block
    rng = np.random.default_rng(seed)
    c_bright = _hexc("#a8cf68")
    c_mid = _hexc("#88bf58")
    c_deep = _hexc("#66a648")
    c_bund = _hexc("#7f945d")
    c_water = _hexc("#4aa5be")
    c_earth = _hexc("#cbb890")

    yy, xx = np.mgrid[0:cs, 0:cs]
    # Period-matched 2:1 isometric stripes (yy * 2 + xx wraps cleanly mod cs).
    diag = (xx + yy * 2) % 16
    field_id = ((xx + yy * 2) // 32) ^ ((xx - yy * 2) // 32)
    arr = np.full((cs, cs, 3), c_mid, dtype=np.uint8)
    arr[(field_id & 1) == 1] = c_deep
    arr[((field_id & 3) == 2)] = c_bright
    # Row furrows along 2:1 iso axis.
    arr[(diag == 0)] = c_bund
    arr[(diag == 1) & ((field_id & 3) == 0)] = c_water
    arr[(diag == 8) & ((field_id & 1) == 1)] = c_mid
    # Occasional dry-bund footpath cross-lines.
    cross = (xx - yy * 2) % 32
    arr[cross == 0] = c_earth
    noise = rng.random((cs, cs))
    arr[(noise > 0.92) & (diag != 0)] = c_bright
    arr[(noise < 0.06) & (diag != 0)] = c_deep

    out = arr
    if block > 1:
        out = np.repeat(np.repeat(out, block, axis=0), block, axis=1)
    return out[:size, :size].copy()


def _build_land_tile(size: int = 256, block: int = 2, seed: int = 404) -> np.ndarray:
    """Seamless village-garden and inland earth dither texture."""
    cs = size // block
    rng = np.random.default_rng(seed)
    c_base = _hexc("#7f945d")
    c_hi = _hexc("#99a873")
    c_lo = _hexc("#64804a")
    c_earth = _hexc("#9e8b70")

    arr = np.full((cs, cs, 3), c_base, dtype=np.uint8)
    u = rng.random((cs, cs))
    yy, xx = np.mgrid[0:cs, 0:cs]
    checker = ((xx + yy) & 1) == 0
    arr[(u < 0.22) & checker] = c_lo
    arr[(u > 0.78) & (~checker)] = c_hi
    arr[u < 0.03] = c_earth
    # Occasional tiny garden shrub tufts.
    arr[(u > 0.975)] = _hexc("#4b8b3c")

    out = arr
    if block > 1:
        out = np.repeat(np.repeat(out, block, axis=0), block, axis=1)
    return out[:size, :size].copy()


def _build_grass_tile(size: int = 256, block: int = 2, seed: int = 505) -> np.ndarray:
    """Seamless pixel-art meadow/park grass texture with crisp tufts."""
    cs = size // block
    rng = np.random.default_rng(seed)
    c_base = _hexc("#66a648")
    c_dark = _hexc("#4b8b3c")
    c_hi = _hexc("#88bf58")
    c_tip = _hexc("#a8cf68")

    arr = np.full((cs, cs, 3), c_base, dtype=np.uint8)
    u = rng.random((cs, cs))
    arr[u < 0.16] = c_dark
    arr[u > 0.86] = c_hi
    # Small 2-pixel grass blade tufts.
    for _ in range(max(40, (cs * cs) // 90)):
        x = int(rng.integers(0, cs))
        y = int(rng.integers(0, cs))
        arr[y, x] = c_dark
        arr[(y - 1) % cs, x] = c_hi if rng.random() < 0.75 else c_tip
        arr[(y - 1) % cs, (x + 1) % cs] = c_hi

    out = arr
    if block > 1:
        out = np.repeat(np.repeat(out, block, axis=0), block, axis=1)
    return out[:size, :size].copy()


# block=2 textures for full-res renders (e.g., island px=0.25)
FOREST_TILE = _build_forest_tile(256, block=2)
SHRUB_TILE = _build_shrub_tile(256, block=2)
CROP_TILE = _build_crop_tile(256, block=2)
LAND_TILE = _build_land_tile(256, block=2)
GRASS_TILE = _build_grass_tile(256, block=2)

# block=1 textures for half-res overlay renders upscaled 2x NEAREST (exact block=2 final pixels)
FOREST_TILE_1 = _build_forest_tile(256, block=1)
SHRUB_TILE_1 = _build_shrub_tile(256, block=1)
CROP_TILE_1 = _build_crop_tile(256, block=1)
LAND_TILE_1 = _build_land_tile(256, block=1)
GRASS_TILE_1 = _build_grass_tile(256, block=1)
