'use client';

import Link from 'next/link';
import OpenSeadragon from 'openseadragon';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { baseLayer, formatAt, inBounds, parseAt, placement, toImage, toLonLat, type MapLayer, type World } from '@/lib/geo';
import { createLayerTileSource, type TileManifest } from '@/lib/tilesource';
import { LandmarkCard, LandmarkStrip, type Landmark } from './Landmarks';
import Search, { type Place } from './Search';

// Tiles may live on another host (they are too big for most static hosts); fetch() doesn't add basePath itself.
const TILES = process.env.NEXT_PUBLIC_TILES_BASE || `${process.env.NEXT_PUBLIC_BASE_PATH ?? ''}/tiles`;

// With several images open, viewport-level conversions are inaccurate; convert through the base image.
function baseItem(v: OpenSeadragon.Viewer, base: MapLayer) {
  for (let i = 0; i < v.world.getItemCount(); i++) {
    const it = v.world.getItemAt(i);
    if (it.getContentSize().x === base.width) return it;
  }
  return v.world.getItemAt(0);
}

const DETAIL_PIXELS = 1.5; // screen pixels per pixel of the most detailed map covering a place
const OVERLAY_FADE_START_PX = 320; // begin blending detail overlay in
const OVERLAY_FADE_FULL_PX = 720; // overlay reaches 100% opacity

export default function MapViewer() {
  const el = useRef<HTMLDivElement>(null);
  const viewer = useRef<OpenSeadragon.Viewer | null>(null);
  const pin = useRef<HTMLDivElement | null>(null);
  const [world, setWorld] = useState<World | null>(null);
  const [toast, setToast] = useState('');
  const [landmarks, setLandmarks] = useState<Landmark[]>([]);
  const [selected, setSelected] = useState<Landmark | null>(null);

  useEffect(() => {
    fetch(`${TILES}/landmarks.json`, { cache: 'no-cache' })
      .then((r) => (r.ok ? r.json() : []))
      .then(setLandmarks)
      .catch(() => {});
  }, []);

  useEffect(() => {
    let v: OpenSeadragon.Viewer | undefined;
    let cancelled = false;
    fetch(`${TILES}/world.json`, { cache: 'no-cache' })
      .then((r) => r.json())
      .then(async (w: World) => {
        if (cancelled || !el.current) return;
        const entries = Object.entries(w.maps);
        const manifests = new Map<string, TileManifest | null>();
        await Promise.all(
          entries.map(async ([name, layer]) => {
            if (!layer.manifest) {
              manifests.set(name, null);
              return;
            }
            try {
              const lv = layer.v ?? w.v;
              const res = await fetch(`${TILES}/${layer.manifest}${lv ? `?v=${encodeURIComponent(lv)}` : ''}`, { cache: 'no-cache' });
              manifests.set(name, res.ok ? ((await res.json()) as TileManifest) : null);
            } catch {
              manifests.set(name, null);
            }
          }),
        );
        if (cancelled || !el.current) return;
        setWorld(w);

        const base = baseLayer(w);
        const baseEntry = entries.find(([, m]) => m === base) ?? entries[0];
        const overlayEntries = entries.filter((e) => e !== baseEntry);

        v = OpenSeadragon({
          element: el.current,
          tileSources: [
            { tileSource: createLayerTileSource(TILES, baseEntry[0], baseEntry[1], manifests.get(baseEntry[0]) ?? null, baseEntry[1].v ?? w.v) },
            ...overlayEntries.map(([name, m]) => ({
              tileSource: createLayerTileSource(TILES, name, m, manifests.get(name) ?? null, m.v ?? w.v),
              ...placement(base, m),
            })),
          ],
          showNavigationControl: false,
          showNavigator: true,
          navigatorPosition: 'BOTTOM_RIGHT',
          navigatorSizeRatio: 0.16,
          drawer: 'canvas', // the WebGL drawer mis-blends transparent overlay tiles
          imageSmoothingEnabled: false,
          immediateRender: true,
          preload: false,
          imageLoaderLimit: 6,
          maxImageCacheCount: 400,
          minPixelRatio: 0.75,
          placeholderFillStyle: '#201e1c',
          maxZoomPixelRatio: 16,
          minZoomImageRatio: 0.9,
          visibilityRatio: 0.4,
          animationTime: 0.9,
          blendTime: 0,
          gestureSettingsMouse: { clickToZoom: false, dblClickToZoom: true },
        } as OpenSeadragon.Options);
        viewer.current = v;

        const syncOverlayVisibility = () => {
          if (!v || !v.viewport || v.world.getItemCount() === 0) return;
          const vp = v.viewport;
          const baseIt = baseItem(v, base);
          const vb = vp.getBounds(true);
          let localPx = base.px;
          for (let i = 0; i < v.world.getItemCount(); i++) {
            const it = v.world.getItemAt(i);
            if (it === baseIt) {
              it.setOpacity(1);
              continue;
            }
            const bounds = it.getBounds();
            const px = vp.deltaPixelsFromPoints(new OpenSeadragon.Point(bounds.width, 0), true);
            const opacity = Math.max(0, Math.min(1, (Math.abs(px.x) - OVERLAY_FADE_START_PX) / (OVERLAY_FADE_FULL_PX - OVERLAY_FADE_START_PX)));
            it.setOpacity(opacity);
            const cs = it.getContentSize();
            const layer = overlayEntries.find(([, layerCfg]) => layerCfg.width === cs.x && layerCfg.height === cs.y)?.[1];
            if (
              layer &&
              bounds.x < vb.x + vb.width &&
              bounds.x + bounds.width > vb.x &&
              bounds.y < vb.y + vb.height &&
              bounds.y + bounds.height > vb.y
            ) {
              localPx = Math.max(localPx, layer.px);
            }
          }
          (vp as unknown as { maxZoomLevel: number }).maxZoomLevel = baseIt.imageToViewportZoom(layerMaxRatio(base, localPx));
        };

        v.addOnceHandler('open', () => {
          const vp = v!.viewport;
          const img = baseItem(v!, base);
          const at = parseAt(new URLSearchParams(location.search).get('at'));
          const start = Object.values(w.maps).find((m) => m.start)?.start;
          if (at && inBounds(base, at.lon, at.lat)) {
            const destPx = pxAtPoint(w, base, at.lon, at.lat);
            const maxVpZoom = img.imageToViewportZoom(layerMaxRatio(base, destPx));
            const vpAny = vp as unknown as { maxZoomLevel: number };
            vpAny.maxZoomLevel = Math.max(vpAny.maxZoomLevel ?? 0, maxVpZoom);
            const p = toImage(w.frame, base, at.lon, at.lat);
            vp.panTo(img.imageToViewportCoordinates(p.x, p.y), true);
            vp.zoomTo(at.zoom, undefined, true);
          } else if (start) {
            const destPx = pxAtPoint(w, base, start.lon, start.lat);
            const maxVpZoom = img.imageToViewportZoom(layerMaxRatio(base, destPx));
            const vpAny = vp as unknown as { maxZoomLevel: number };
            vpAny.maxZoomLevel = Math.max(vpAny.maxZoomLevel ?? 0, maxVpZoom);
            const p = toImage(w.frame, base, start.lon, start.lat);
            vp.panTo(img.imageToViewportCoordinates(p.x, p.y), true);
            vp.zoomTo(img.imageToViewportZoom(detailRatio(w, base, start.lon, start.lat) / 3), undefined, true);
          }
          syncOverlayVisibility();
        });
        v.world.addHandler('add-item', syncOverlayVisibility);
        v.addHandler('pan', syncOverlayVisibility);
        v.addHandler('zoom', syncOverlayVisibility);
        v.addHandler('resize', syncOverlayVisibility);
        v.addHandler('animation-finish', () => {
          syncOverlayVisibility();
          const vp = v!.viewport;
          const c = baseItem(v!, base).viewportToImageCoordinates(vp.getCenter(true));
          const ll = toLonLat(w.frame, base, c.x, c.y);
          history.replaceState(null, '', `?at=${formatAt(ll.lat, ll.lon, vp.getZoom(true))}`);
        });
      });
    return () => {
      cancelled = true;
      v?.destroy();
      viewer.current = null;
    };
  }, []);

  const flyTo = useCallback(
    (lon: number, lat: number) => {
      const v = viewer.current;
      if (!v || !world) return;
      const base = baseLayer(world);
      const vp = v.viewport;
      const p = toImage(world.frame, base, lon, lat);
      const img = baseItem(v, base);
      const point = img.imageToViewportCoordinates(p.x, p.y);
      const destPx = pxAtPoint(world, base, lon, lat);
      const vpAny = vp as unknown as { maxZoomLevel: number };
      vpAny.maxZoomLevel = Math.max(vpAny.maxZoomLevel ?? 0, img.imageToViewportZoom(layerMaxRatio(base, destPx)));
      vp.panTo(point);
      vp.zoomTo(img.imageToViewportZoom(detailRatio(world, base, lon, lat)));
      if (pin.current) v.removeOverlay(pin.current);
      const div = document.createElement('div');
      div.className = 'pin';
      pin.current = div;
      v.addOverlay({ element: div, location: point, placement: OpenSeadragon.Placement.BOTTOM });
    },
    [world],
  );

  const flash = (msg: string) => {
    setToast(msg);
    setTimeout(() => setToast(''), 2200);
  };

  const onLatLon = (lat: number, lon: number) => {
    if (!world) return;
    if (!inBounds(baseLayer(world), lon, lat)) return flash('That point is outside the map of Sri Lanka');
    flyTo(lon, lat);
  };

  const share = async () => {
    try {
      await navigator.clipboard.writeText(location.href);
      flash('Link copied');
    } catch {
      flash(location.href);
    }
  };

  const placesUrls = useMemo(
    () => (world ? Object.values(world.maps).map((m) => `${TILES}/${m.places}`) : []),
    [world],
  );
  const placesShards = useMemo(
    () =>
      world
        ? Object.values(world.maps)
            .map((m) => (m.placesShards ? `${TILES}/${m.placesShards}` : null))
            .filter((x): x is string => Boolean(x))
        : [],
    [world],
  );
  const extraPlaces = useMemo(
    () => landmarks.flatMap((l) => [l.name, ...l.aliases].map((n): Place => [n, 'landmark', l.lon, l.lat, 2])),
    [landmarks],
  );

  return (
    <>
      <div ref={el} className="map" role="application" aria-label="Map of Sri Lanka. Drag to move, scroll or pinch to zoom." />
      <header className="brand">
        <Link
          className="logo chip"
          href="/"
          aria-label="Pixel Lanka, whole map"
          onClick={(e) => {
            e.preventDefault();
            viewer.current?.viewport.goHome();
          }}
        >
          <span className="logo-en">Pixel Lanka</span>
          <span className="logo-local">
            <span lang="si">ශ්‍රී ලංකා</span> · <span lang="ta">இலங்கை</span>
          </span>
        </Link>
      </header>
      <div className="topright">
        <Search
          placesUrls={placesUrls}
          placesShards={placesShards}
          extra={extraPlaces}
          onPlace={(p: Place) => {
            flyTo(p[2], p[3]);
            setSelected(landmarks.find((l) => l.lon === p[2] && l.lat === p[3]) ?? null);
          }}
          onLatLon={onLatLon}
        />
        <button className="chip share" onClick={share}>
          Share this view
        </button>
      </div>
      {selected && <LandmarkCard tiles={TILES} landmark={selected} onClose={() => setSelected(null)} />}
      {landmarks.length > 0 && (
        <LandmarkStrip
          tiles={TILES}
          landmarks={landmarks}
          selected={selected?.id ?? null}
          onPick={(l) => {
            setSelected(l);
            flyTo(l.lon, l.lat);
          }}
        />
      )}
      <div className="credit chip">
        © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors · <a href="https://overturemaps.org">Overture Maps</a> · Google Open Buildings · Microsoft · ESA WorldCover · AWS Terrain
      </div>
      {toast && (
        <div className="toast chip" role="status">
          {toast}
        </div>
      )}
    </>
  );
}

function pxAtPoint(w: World, base: MapLayer, lon: number, lat: number) {
  return Math.max(...Object.values(w.maps).filter((m) => inBounds(m, lon, lat)).map((m) => m.px), base.px);
}

function layerMaxRatio(base: MapLayer, px: number) {
  return px === base.px ? 2.5 : 2.0 * (px / base.px);
}

// Zoom (in base-image pixels per screen pixel) that shows the most detailed map at a point crisply.
function detailRatio(w: World, base: MapLayer, lon: number, lat: number) {
  return (DETAIL_PIXELS * pxAtPoint(w, base, lon, lat)) / base.px;
}
