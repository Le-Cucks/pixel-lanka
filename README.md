# Pixel Lanka

All of Sri Lanka as one explorable isometric pixel-art map, built from open map data and geo-aligned AI pixel-art plates.

**Live: https://le-cucks.github.io/pixel-lanka/**

<p align="center">
  <img src="docs/images/island.webp" alt="The whole island of Sri Lanka as an isometric pixel-art map" width="49%">
  <img src="docs/images/colombo.webp" alt="Colombo in detail, centred on the Lotus Tower" width="49%">
</p>

[![Deploy](https://github.com/Le-Cucks/pixel-lanka/actions/workflows/deploy.yml/badge.svg)](https://github.com/Le-Cucks/pixel-lanka/actions/workflows/deploy.yml)
[![License: MIT](https://img.shields.io/badge/code-MIT-blue.svg)](LICENSE)
[![Map data: ODbL](https://img.shields.io/badge/map%20data-ODbL-green.svg)](DATA_LICENSE.md)

## Features

- Whole island at `0.25 px/m` (`125,003 × 62,591`) with a stitched `7,813 × 3,912` AI isometric overview (`L0–L13`), seamless `L14` cross-blend, and SRTM/Terrarium elevation hillshading across the Central Highlands
- 5 high-detail feathered overlays: **Colombo** (`2.0 px/m`), **Kandy** (`2.0 px/m`), **Galle Fort** (`2.0 px/m`), **Sigiriya** (`2.0 px/m`), and **Jaffna** (`1.5 px/m`)
- All 19 landmark cards (English, Sinhala and Tamil) and 3 extra heritage zone plates rendered as geo-aligned AI pixel-art patches with `@2x` thumbnails
- Search across ~95,000 places via prefix-sharded JSON (`~13.5 KB` Brotli initial load instead of `5.67 MB`), or type `lat, long`
- Optimized sparse `512px` Deep Zoom pyramid: empty-tile skipping, content-addressed canonical ocean dedup, adaptive WebP encoding, RLE `manifest.json`, and `?v=` immutable cache-busting (~`1,014 MB` apparent / `1.1 GB` disk, `16,696` `.webp` files across all 6 maps and landmark cards, down from `3.59 GB` / `647,533` files)
- Shareable views via `?at=lat,lon,zoom`

## Quick start

Needs [uv](https://docs.astral.sh/uv/), Node.js 20.9+ and about 4 GB of disk.

```bash
make setup   # install dependencies
make data    # download Overture data (~2.4 GB)
make dem     # download Sri Lanka SRTM/Terrarium elevation grid (~1.2 MB)
make tiles   # render all 6 maps and the landmark cards
make dev     # http://localhost:3000
make check   # lint, typecheck and tests
```

## Layout

| Path | What |
|---|---|
| `pipeline/` | Python: download data (`fetch_overture.py`), elevation (`elevation.py`), AI patch compositing (`ai_assets.py`), shared 60-color pixel-art palette & textures (`pixelart.py`), draw (`render.py`), sparse tiling (`tiles.py`), landmarks (`landmarks.py`), ref/stitch helpers (`generate_refs.py`, `muse_overlays.py`) |
| `pipeline/assets/` | Tracked compact AI overview (`island_overview.webp`), style guide, and 22 feathered RGBA WebP landmark/zone plates (~`5.0 MB` lossless WebP) |
| `site/` | Next.js + OpenSeadragon viewer with sparse RLE `TileSource` and prefix-sharded search |
| `tests/` | Projection, overlay alignment, edge fade, RLE manifest, encoding, and patch compositing tests |

## Deployment

Pushes to `main` run CI and deploy the static site to GitHub Pages. The tiles (~`1,014 MB` across all 6 maps) are hosted separately; set the repo variable `TILES_BASE_URL` to their URL.

## License

Code is [MIT](LICENSE). Map data comes from [Overture Maps](https://overturemaps.org) and OpenStreetMap (ODbL), plus AWS Terrain Tiles; see [DATA_LICENSE.md](DATA_LICENSE.md).

Contributions welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).
