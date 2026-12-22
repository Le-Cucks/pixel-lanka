"""Download and sample SRTM/Terrarium elevation data for Sri Lanka.

Fetches public AWS Mapzen Terrarium tiles (zoom 8, ~6 PNGs, <1 MB) covering
AREAS["sri-lanka"], decodes elevation in metres, and stores a cropped float32
grid at data/sri-lanka/dem.npz for fast hillshading in render workers.
"""

import io
import math
import subprocess
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

from fetch_overture import AREAS, DATA

DEM_PATH = DATA / "sri-lanka" / "dem.npz"
TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
ZOOM = 8
PAD_DEG = 0.05


def _lonlat_to_tile_xy(lon: float, lat: float, z: int) -> tuple[float, float]:
    n = 1 << z
    x = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(lat)
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    return x, y


def _tile_xy_to_lonlat(x: float, y: float, z: int) -> tuple[float, float]:
    n = 1 << z
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n))))
    return lon, lat


def download_dem(bbox=AREAS["sri-lanka"], zoom: int = ZOOM, out_path: Path = DEM_PATH) -> Path:
    lon0, lat0, lon1, lat1 = bbox[0] - PAD_DEG, bbox[1] - PAD_DEG, bbox[2] + PAD_DEG, bbox[3] + PAD_DEG
    tx0_f, ty0_f = _lonlat_to_tile_xy(lon0, lat1, zoom)
    tx1_f, ty1_f = _lonlat_to_tile_xy(lon1, lat0, zoom)
    tx0, ty0 = math.floor(tx0_f), math.floor(ty0_f)
    tx1, ty1 = math.floor(tx1_f), math.floor(ty1_f)

    tw = (tx1 - tx0 + 1) * 256
    th = (ty1 - ty0 + 1) * 256
    mosaic = np.zeros((th, tw), dtype=np.float32)

    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            url = TERRARIUM_URL.format(z=zoom, x=tx, y=ty)
            try:
                raw = subprocess.check_output(["curl", "-fsSL", "--max-time", "20", url])
            except Exception:
                req = urllib.request.Request(url, headers={"User-Agent": "pixel-lanka/0.1"})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
            tile = np.asarray(Image.open(io.BytesIO(raw)).convert("RGB"), dtype=np.float32)
            elev = (tile[..., 0] * 256.0 + tile[..., 1] + tile[..., 2] / 256.0) - 32768.0
            ox, oy = (tx - tx0) * 256, (ty - ty0) * 256
            mosaic[oy : oy + 256, ox : ox + 256] = elev

    # Resample onto a uniform lon/lat grid for O(1) bilinear lookup in workers.
    px0 = max(0, math.floor((tx0_f - tx0) * 256))
    px1 = min(tw, math.ceil((tx1_f - tx0) * 256))
    py0 = max(0, math.floor((ty0_f - ty0) * 256))
    py1 = min(th, math.ceil((ty1_f - ty0) * 256))
    grid_w = max(64, px1 - px0)
    grid_h = max(64, py1 - py0)

    lons = np.linspace(lon0, lon1, grid_w, dtype=np.float64)
    lats = np.linspace(lat1, lat0, grid_h, dtype=np.float64)  # north-to-south rows
    n = 1 << zoom
    gx = ((lons + 180.0) / 360.0 * n - tx0) * 256.0 - 0.5
    lat_r = np.radians(lats)
    gy = ((1.0 - np.arcsinh(np.tan(lat_r)) / math.pi) / 2.0 * n - ty0) * 256.0 - 0.5

    gx = np.clip(gx, 0.0, tw - 1.001)
    gy = np.clip(gy, 0.0, th - 1.001)
    x0 = np.floor(gx).astype(np.int32)
    y0 = np.floor(gy).astype(np.int32)
    fx = (gx - x0).astype(np.float32)[None, :]
    fy = (gy - y0).astype(np.float32)[:, None]

    v00 = mosaic[y0[:, None], x0[None, :]]
    v10 = mosaic[y0[:, None], x0[None, :] + 1]
    v01 = mosaic[y0[:, None] + 1, x0[None, :]]
    v11 = mosaic[y0[:, None] + 1, x0[None, :] + 1]
    elev_grid = (v00 * (1 - fx) + v10 * fx) * (1 - fy) + (v01 * (1 - fx) + v11 * fx) * fy

    out_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out_path,
        elev=elev_grid.astype(np.float32),
        lon0=np.float64(lon0),
        lat0=np.float64(lat0),
        lon1=np.float64(lon1),
        lat1=np.float64(lat1),
    )
    print(f"DEM saved to {out_path}: shape={elev_grid.shape}, min={elev_grid.min():.1f}m, max={elev_grid.max():.1f}m")
    return out_path


class ElevationGrid:
    """Fast bilinear sampler and quantized pixel-art ENE hillshader for DEM grids."""

    def __init__(self, elev: np.ndarray, lon0: float, lat0: float, lon1: float, lat1: float):
        self.elev = elev.astype(np.float32, copy=False)
        self.h, self.w = self.elev.shape
        self.lon0 = float(lon0)
        self.lat0 = float(lat0)
        self.lon1 = float(lon1)
        self.lat1 = float(lat1)
        # Precompute east/north gradients in m/m for crisp ENE-lit hillshading.
        dlon_m = (self.lon1 - self.lon0) / max(1, self.w - 1) * 111320.0 * math.cos(math.radians((self.lat0 + self.lat1) / 2))
        dlat_m = (self.lat1 - self.lat0) / max(1, self.h - 1) * 110574.0
        # Row 0 is north, so -d/drow is north gradient (+dn).
        gy, gx = np.gradient(self.elev, dlat_m, dlon_m)
        de_dx = gx
        de_dn = -gy
        # ENE light direction (sun opposite SHADOW = (-0.55, 0.12) => light toward (+0.55, -0.12), elevated).
        slope = de_dx * 0.92 + de_dn * 0.39
        # Quantize into crisp pixel-art shade bands: deep shadow, mild shadow, neutral, sunlit ridge.
        shade = np.ones_like(slope, dtype=np.float32)
        shade[slope > 0.08] = 0.90
        shade[slope > 0.19] = 0.80
        shade[slope < -0.08] = 1.07
        shade[slope < -0.19] = 1.12
        self.shade_grid = shade

    @classmethod
    def load(cls, path: Path = DEM_PATH):
        if not path.exists():
            return None
        d = np.load(path)
        return cls(d["elev"], float(d["lon0"]), float(d["lat0"]), float(d["lon1"]), float(d["lat1"]))

    def _sample(self, grid: np.ndarray, lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
        fx = np.clip((lon - self.lon0) / (self.lon1 - self.lon0) * (self.w - 1), 0.0, self.w - 1.001)
        fy = np.clip((self.lat1 - lat) / (self.lat1 - self.lat0) * (self.h - 1), 0.0, self.h - 1.001)
        x0 = fx.astype(np.int32)
        y0 = fy.astype(np.int32)
        dx = (fx - x0).astype(np.float32)
        dy = (fy - y0).astype(np.float32)
        v00 = grid[y0, x0]
        v10 = grid[y0, x0 + 1]
        v01 = grid[y0 + 1, x0]
        v11 = grid[y0 + 1, x0 + 1]
        return (v00 * (1 - dx) + v10 * dx) * (1 - dy) + (v01 * (1 - dx) + v11 * dx) * dy

    def shade(self, iso, rx: int, ry: int, w: int, h: int) -> tuple[np.ndarray, np.ndarray]:
        """Return (elev_m, shade_factor) arrays of shape (h, w) aligned with screen region (rx, ry, w, h)."""
        c = math.sqrt(0.5)
        sx = np.arange(w, dtype=np.float64) + rx + 0.5
        sy = np.arange(h, dtype=np.float64)[:, None] + ry + 0.5
        a = (sx + iso.ox) / (c * iso.px)
        b = -(sy + iso.oy) / (0.5 * c * iso.px)
        e = (a + b) * 0.5
        n = (b - a) * 0.5
        lon = iso.lon0 + e / iso.mx
        lat = iso.lat0 + n / iso.my
        elev = self._sample(self.elev, lon, lat)
        # Nearest-neighbor sample on quantized shade grid preserves crisp pixel-art steps.
        ix = np.clip(np.round((lon - self.lon0) / (self.lon1 - self.lon0) * (self.w - 1)).astype(np.int32), 0, self.w - 1)
        iy = np.clip(np.round((self.lat1 - lat) / (self.lat1 - self.lat0) * (self.h - 1)).astype(np.int32), 0, self.h - 1)
        return elev, self.shade_grid[iy, ix]


def main():
    download_dem()


if __name__ == "__main__":
    main()
