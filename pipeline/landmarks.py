"""Resolve Sri Lanka landmarks to Overture/OSM positions and render crisp @2x pixel-art cards from live tiles."""

import hashlib
import json
import math
from pathlib import Path

from PIL import Image

from fetch_overture import AREAS
from tiles import MAPS, OUT, Source, level_dims, make_iso, map_bbox, rle_decode_grid

LANDMARKS = [
    ("lotus-tower", "Lotus Tower", "නෙළුම් කුළුණ", "தாமரைக் கோபுரம்", 79.8585, 6.9271, "%Lotus Tower%",
     ["Nelum Kuluna"], "South Asia's tallest freestanding tower, shaped like an unopened lotus bud."),
    ("gangaramaya", "Gangaramaya Temple", "ගංගාරාමය", "கங்காராமய", 79.8566, 6.9167, "%Gangarama%",
     ["Gangaramaya"], "One of Colombo's most important Buddhist temples, beside Beira Lake."),
    ("galle-face", "Galle Face Green", "ගාලු මුවදොර පිටිය", "காலி முகத்திடல்", 79.8442, 6.9270, "%Galle Face Green%",
     ["Galle Face"], "A seafront promenade laid out in 1859, crowded at sunset with kites and food carts."),
    ("independence-hall", "Independence Memorial Hall", "නිදහස් චතුරස්‍රය", "சுதந்திர சதுக்கம்", 79.8673, 6.9044, "%Independence%Hall%",
     ["Independence Square"], "Stone pavilion built for independence in 1948, modelled on Kandy's audience hall."),
    ("red-mosque", "Jami Ul-Alfar Mosque", "රතු පල්ලිය", "சிவப்புப் பள்ளிவாசல்", 79.8517, 6.9383, "%Alfar%",
     ["Red Mosque", "Pettah"], "The red-and-white striped mosque at the heart of Pettah, built in 1909."),
    ("kelaniya", "Kelaniya Raja Maha Viharaya", "කැලණි රජ මහා විහාරය", "களனி விகாரை", 79.9186, 6.9553, "%Kelaniya%Vihar%",
     ["Kelaniya Temple"], "Ancient riverside temple east of Colombo, known for its murals and annual pageant."),
    ("temple-of-the-tooth", "Temple of the Tooth", "ශ්‍රී දළදා මාලිගාව", "தலதா மாளிகை", 80.6413, 7.2936, "%Temple of the Tooth%",
     ["Sri Dalada Maligawa", "Kandy"], "Kandy's golden-roofed temple housing the relic of the Buddha's tooth."),
    ("sigiriya", "Sigiriya", "සීගිරිය", "சிகிரியா", 80.7603, 7.9570, "%Sigiriya Rock%",
     ["Lion Rock"], "A 5th-century rock fortress rising 200 m above the plains, ringed by water gardens and a moat."),
    ("dambulla", "Dambulla Cave Temple", "දඹුල්ල රජමහා විහාරය", "தம்புள்ளை", 80.6489, 7.8567, "%Dambulla%",
     ["Golden Temple"], "Five cave shrines holding more than 150 Buddha statues and centuries of painted ceilings."),
    ("ruwanwelisaya", "Ruwanwelisaya", "රුවන්වැලිසෑය", "ருவன்வெலிசாய", 80.3964, 8.3500, "%Ruwanweli%",
     ["Anuradhapura"], "The great white stupa of Anuradhapura, built by King Dutugemunu around 140 BC."),
    ("mihintale", "Mihintale", "මිහින්තලේ", "மிகிந்தலை", 80.509623, 8.35264, "%Mihintale%Stupa%",
     ["Mihintale"], "A hilltop monastery east of Anuradhapura, revered as where Buddhism reached Sri Lanka."),
    ("polonnaruwa", "Gal Vihara, Polonnaruwa", "ගල් විහාරය", "கல் விகாரை", 81.0049, 7.9658, "%Gal Vihar%",
     ["Polonnaruwa"], "Four rock-cut Buddhas carved from a single granite face in the 12th-century capital."),
    ("galle-fort", "Galle Fort", "ගාලු කොටුව", "காலி கோட்டை", 80.2170, 6.0260, "%Galle Fort%",
     ["Galle"], "A 17th-century Dutch sea fort whose ramparts enclose a walled town of narrow streets."),
    ("sri-pada", "Sri Pada", "ශ්‍රී පාදය", "சிவனொளிபாத மலை", 80.4994, 6.8096, "%Sri Pada%",
     ["Adam's Peak", "Samanala Kanda"], "The sacred conical peak climbed by pilgrims by torchlight for sunrise."),
    ("nine-arch-bridge", "Nine Arch Bridge", "ආරුක්කු නවය පාලම", "ஒன்பது வளைவுப் பாலம்", 81.0608, 6.8768, "%Nine Arch%",
     ["Ella", "Demodara"], "A stone-and-brick railway viaduct above the tea hills near Ella."),
    ("gregory-lake", "Gregory Lake", "ග්‍රෙගරි වැව", "கிரிகோரி ஏரி", 80.7779, 6.9569, "%Gregory%",
     ["Nuwara Eliya"], "The hill-station lake at Nuwara Eliya, in the island's tea country."),
    ("jaffna-fort", "Jaffna Fort", "යාපනය කොටුව", "யாழ்ப்பாணக் கோட்டை", 80.0086, 9.6621, "%Jaffna Fort%",
     ["Jaffna"], "A star-shaped fort built by the Portuguese and expanded by the Dutch beside Jaffna lagoon."),
    ("nallur", "Nallur Kandaswamy Kovil", "නල්ලූර් කෝවිල", "நல்லூர் கந்தசுவாமி", 80.0294, 9.6745, "%Nallur%",
     ["Nallur"], "Jaffna's great Hindu temple to Lord Murugan, famed for its 25-day summer festival."),
    ("koneswaram", "Koneswaram Temple", "කෝනේශ්වරම් කෝවිල", "கோணேஸ்வரம்", 81.2453, 8.5833, "Kone%",
     ["Trincomalee"], "A clifftop Hindu temple on Swami Rock above Trincomalee's harbour."),
]

SNAP_RADIUS = 2500  # metres
THUMB = (600, 380)  # @2x retina thumbnails for 300x190 UI cards
THUMB_Z = {"lotus-tower": 176.0, "sigiriya": 30.0}
_NOISE_WORDS = ("restaurant", "barista", "hotel", "mall", "cafe", "resort", "calamander", "kisham", "royal ", "naval rest", "rs villa")
_MANIFEST_CACHE: dict[str, tuple[dict, list[tuple[int, int]]]] = {}


def snap(src, iso, lon, lat, pattern):
    best = None
    for table, geom in (("places", "geometry"), ("buildings", "ST_Centroid(geometry)")):
        for name, x, y in src.con.execute(
                f"SELECT name, ST_X({geom}), ST_Y({geom}) FROM {table} WHERE name ILIKE ? "
                f"AND ST_Intersects(geometry, ST_MakeEnvelope(?, ?, ?, ?))",
                [pattern, lon - 0.03, lat - 0.03, lon + 0.03, lat + 0.03]).fetchall():
            low = name.lower()
            if any(w in low for w in _NOISE_WORDS):
                continue
            d = math.dist(iso.en(lon, lat), iso.en(x, y))
            if d < SNAP_RADIUS and (best is None or d < best[0]):
                best = (d, name, x, y)
    return best


def detail_map(lon, lat):
    inside = [n for n, c in MAPS.items() if map_bbox(c)[0] <= lon <= map_bbox(c)[2]
              and map_bbox(c)[1] <= lat <= map_bbox(c)[3]]
    return max(inside, key=lambda n: MAPS[n]["px"])


def _stitch_from_live(map_name: str, lv: int, x0: int, y0: int, w: int, h: int, mode: str = "RGB") -> Image.Image:
    m_root = OUT / map_name
    if map_name not in _MANIFEST_CACHE:
        mf = json.loads((m_root / "manifest.json").read_text())
        n_lv = len(mf["levels"])
        _MANIFEST_CACHE[map_name] = (mf, level_dims(mf["width"], mf["height"], n_lv))
    mf, dims = _MANIFEST_CACHE[map_name]
    ts = mf["tileSize"]
    lw, lh = dims[lv]
    cols, rows = math.ceil(lw / ts), math.ceil(lh / ts)
    grid = rle_decode_grid(mf["levels"][str(lv)], cols, rows)
    m_dir = m_root / f"{map_name}_files" / str(lv)
    c_dir = m_root / "_c"
    bg = (0, 0, 0, 0) if mode == "RGBA" else (32, 30, 28)
    canvas = Image.new(mode, (w, h), bg)
    c0, c1 = max(0, x0 // ts), min(cols - 1, (x0 + w - 1) // ts)
    r0, r1 = max(0, y0 // ts), min(rows - 1, (y0 + h - 1) // ts)
    for r in range(r0, r1 + 1):
        for c in range(c0, c1 + 1):
            code = int(grid[r, c])
            if code == 0:
                continue
            tp = (m_dir / f"{c}_{r}.webp") if code == 1 else (c_dir / mf["canonical"][code - 2])
            if tp.exists():
                t = Image.open(tp).convert(mode)
                canvas.paste(t, (c * ts - x0, r * ts - y0))
    return canvas


def thumbnail(lon, lat, path: Path, z: float = 0.0):
    name = detail_map(lon, lat)
    cfg = MAPS[name]
    iso = make_iso(cfg)
    x, y = iso.xy(*iso.en(lon, lat), z)
    w, h = THUMB
    levels = math.ceil(math.log2(max(iso.w, iso.h))) + 1
    if cfg["overlay"]:
        lv = levels - 2
        x0, y0 = round(x / 2 - w / 2), round(y / 2 - h / 2)
        ov_img = _stitch_from_live(name, lv, x0, y0, w, h, mode="RGBA")
        # Composite transparent Bayer-fade edges cleanly over live island L17 tiles (no black corners!).
        isl_cfg = MAPS["island"]
        isl_iso = make_iso(isl_cfg)
        isl_lv = math.ceil(math.log2(max(isl_iso.w, isl_iso.h)))
        scale = (iso.px / 2.0) / isl_iso.px
        ix0 = (x0 * 2 + iso.ox) / (iso.px / isl_iso.px) - isl_iso.ox
        iy0 = (y0 * 2 + iso.oy) / (iso.px / isl_iso.px) - isl_iso.oy
        iw, ih = math.ceil(w / scale) + 2, math.ceil(h / scale) + 2
        base_i = _stitch_from_live("island", isl_lv, math.floor(ix0), math.floor(iy0), iw, ih, mode="RGB")
        up_i = base_i.resize((round(iw * scale), round(ih * scale)), Image.Resampling.NEAREST)
        dx = round((ix0 - math.floor(ix0)) * scale)
        dy = round((iy0 - math.floor(iy0)) * scale)
        bg = up_i.crop((dx, dy, dx + w, dy + h)).convert("RGBA")
        bg.alpha_composite(ov_img)
        img = bg.convert("RGB")
    else:
        lv = levels - 1
        rw, rh = w // 2, h // 2
        img = _stitch_from_live(name, lv, round(x - rw / 2), round(y - rh / 2), rw, rh, mode="RGB")
        img = img.resize(THUMB, Image.Resampling.NEAREST)
    img.save(path, format="WEBP", lossless=True, quality=80, method=4)


def main():
    assert "sri-lanka" in AREAS
    _MANIFEST_CACHE.clear()
    cfg = MAPS["island"]
    iso = make_iso(cfg)
    src = Source(cfg["area"])
    thumbs = OUT / "landmarks"
    thumbs.mkdir(parents=True, exist_ok=True)
    out = []
    for lid, name, si, ta, lon, lat, pattern, aliases, blurb in LANDMARKS:
        hit = snap(src, iso, lon, lat, pattern)
        if hit:
            d, matched, lon, lat = hit
            print(f"{lid:22} snapped to {matched!r} ({d:.0f} m away)")
        else:
            print(f"{lid:22} NOT FOUND in data, using curated position")
        thumb_path = thumbs / f"{lid}.webp"
        thumbnail(lon, lat, thumb_path, THUMB_Z.get(lid, 0.0))
        thumb_v = hashlib.sha1(thumb_path.read_bytes()).hexdigest()[:8]
        out.append(dict(id=lid, name=name, si=si, ta=ta, blurb=blurb, aliases=aliases,
                        lon=round(lon, 6), lat=round(lat, 6), thumb=f"landmarks/{lid}.webp?v={thumb_v}"))
    (OUT / "landmarks.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"{len(out)} landmarks written")


if __name__ == "__main__":
    main()
