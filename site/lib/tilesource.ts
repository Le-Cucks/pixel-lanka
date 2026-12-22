import OpenSeadragon from 'openseadragon';
import type { MapLayer } from './geo';

export type TileManifest = {
  tileSize: number;
  width: number;
  height: number;
  maxLevel: number;
  canonical: string[];
  levels: Record<string, number[]>;
};

type LevelGrid = { cols: number; rows: number; grid: Uint8Array };

// Decodes flat row-major [count, code, count, code, ...] into a compact Uint8Array.
export function decodeLevel(rle: number[], total: number): Uint8Array {
  const out = new Uint8Array(total);
  let pos = 0;
  for (let i = 0; i < rle.length; i += 2) {
    const count = rle[i];
    const code = rle[i + 1];
    out.fill(code, pos, Math.min(pos + count, total));
    pos += count;
  }
  return out;
}

// Sparse, deduplicated tile source backed by <map>/manifest.json.
// Code 0 = empty (skipped, zero HTTP request), 1 = unique tile, >= 2 = shared canonical tile URL.
export function createLayerTileSource(
  tilesBase: string,
  mapName: string,
  layer: MapLayer,
  manifest: TileManifest | null,
  version?: string,
): OpenSeadragon.TileSource | string {
  const qs = version ? `?v=${encodeURIComponent(version)}` : '';
  if (!manifest) return `${tilesBase}/${layer.dzi}${qs}`;

  const grids = new Map<number, LevelGrid>();
  for (let lv = 0; lv <= manifest.maxLevel; lv++) {
    const scale = 2 ** (manifest.maxLevel - lv);
    const lw = Math.ceil(manifest.width / scale);
    const lh = Math.ceil(manifest.height / scale);
    const cols = Math.ceil(lw / manifest.tileSize);
    const rows = Math.ceil(lh / manifest.tileSize);
    const rle = manifest.levels[String(lv)];
    if (rle) {
      grids.set(lv, { cols, rows, grid: decodeLevel(rle, cols * rows) });
    }
  }

  const codeAt = (level: number, x: number, y: number): number => {
    const info = grids.get(level);
    if (!info || x < 0 || y < 0 || x >= info.cols || y >= info.rows) return 0;
    return info.grid[y * info.cols + x];
  };

  const ts = new OpenSeadragon.TileSource({
    width: manifest.width,
    height: manifest.height,
    tileSize: manifest.tileSize,
    tileOverlap: 0,
    minLevel: 0,
    maxLevel: manifest.maxLevel,
  });
  ts.minLevel = 0;
  ts.maxLevel = manifest.maxLevel;

  ts.tileExists = (level: number, x: number, y: number): boolean => codeAt(level, x, y) !== 0;

  ts.getTileUrl = (level: number, x: number, y: number): string => {
    const code = codeAt(level, x, y);
    if (code >= 2) {
      const file = manifest.canonical[code - 2];
      return file ? `${tilesBase}/${mapName}/_c/${file}${qs}` : '';
    }
    if (code === 1) {
      return `${tilesBase}/${mapName}/${mapName}_files/${level}/${x}_${y}.webp${qs}`;
    }
    return '';
  };

  ts.hasTransparency = (): boolean => Boolean(layer.overlay);
  ts.equals = (other: OpenSeadragon.TileSource): boolean => other === ts;

  return ts;
}
