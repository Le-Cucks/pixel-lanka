"""Load and composite geo-aligned AI pixel-art patches and the island overview."""

import json
from pathlib import Path

from PIL import Image

from fetch_overture import ROOT

ASSETS_DIR = ROOT / "pipeline" / "assets"
OVERVIEW_PATH = ASSETS_DIR / "island_overview.webp"


def load_island_overview(assets_dir: Path = ASSETS_DIR) -> Image.Image | None:
    path = assets_dir / "island_overview.webp"
    if not path.exists():
        return None
    return Image.open(path).convert("RGB")


class PatchRegistry:
    """Lazy-loading registry of geo-anchored RGBA pixel-art landmark and zone patches."""

    def __init__(self, assets_dir: Path = ASSETS_DIR):
        self.assets_dir = Path(assets_dir)
        self.patches: list[dict] = []
        self._cache: dict[str, Image.Image] = {}
        manifest = self.assets_dir / "patches.json"
        if manifest.exists():
            data = json.loads(manifest.read_text())
            if isinstance(data, list):
                self.patches = sorted(data, key=lambda p: (p.get("priority", 0), p["id"]))

    def has_patch(self, patch_id: str, map_name: str | None = None) -> bool:
        for p in self.patches:
            if p["id"] != patch_id:
                continue
            if map_name is None or map_name in p.get("maps", [p.get("map")]):
                return (self.assets_dir / p["file"]).exists()
        return False

    def _get_image(self, rel_file: str) -> Image.Image | None:
        if rel_file not in self._cache:
            path = self.assets_dir / rel_file
            if not path.exists():
                return None
            self._cache[rel_file] = Image.open(path).convert("RGBA")
        return self._cache[rel_file]

    def composite_region(self, img: Image.Image, iso, map_name: str, rx: int, ry: int) -> int:
        """Alpha-composite every matching patch overlapping screen rect (rx, ry, w, h)."""
        if not self.patches:
            return 0
        rw, rh = img.size
        applied = 0
        base_rgba: Image.Image | None = None

        for p in self.patches:
            maps = p.get("maps", [p.get("map")])
            if map_name not in maps:
                continue
            scale = iso.px / float(p["px"])
            anchor_x, anchor_y = iso.xy(*iso.en(p["lon"], p["lat"]), 0.0)
            # iso.xy already subtracts iso.ox/iso.oy (world coords of full map).
            px0 = anchor_x + p["dx"] * scale
            py0 = anchor_y + p["dy"] * scale
            pw = max(1, round(p["w"] * scale))
            ph = max(1, round(p["h"] * scale))
            px0_i = round(px0)
            py0_i = round(py0)

            # Intersection with region (rx, ry, rx + rw, ry + rh).
            ix0 = max(px0_i, rx)
            iy0 = max(py0_i, ry)
            ix1 = min(px0_i + pw, rx + rw)
            iy1 = min(py0_i + ph, ry + rh)
            if ix1 <= ix0 or iy1 <= iy0:
                continue

            patch_img = self._get_image(p["file"])
            if patch_img is None:
                continue
            if patch_img.size != (pw, ph):
                resample = Image.Resampling.NEAREST if scale >= 1.5 and scale == round(scale) else Image.Resampling.LANCZOS
                scaled = patch_img.resize((pw, ph), resample)
            else:
                scaled = patch_img

            crop = scaled.crop((ix0 - px0_i, iy0 - py0_i, ix1 - px0_i, iy1 - py0_i))
            if base_rgba is None:
                base_rgba = img.convert("RGBA")
            base_rgba.alpha_composite(crop, dest=(ix0 - rx, iy0 - ry))
            applied += 1

        if base_rgba is not None:
            out = base_rgba.convert(img.mode)
            img.paste(out)
        return applied
