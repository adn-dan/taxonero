"""Small made-up library for the tests: photos (served by fake_immich.py), their detections in every state, and the GBIF
answers about the species they show. No network, no real photo."""

import io
import json
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from taxonero import ranges, store
from taxonero.taxonomy import RANKS, TAXON_VERSION
from taxonero.worker import ANALYZER_ID

from fake_immich import draw_photo

# GBIF records of the species shown: key, names, classification, IUCN status.
SPECIES = [
    (5219243, "Vulpes vulpes", "Renard roux", "Red fox", "Animalia Chordata Mammalia Carnivora Canidae", "LEAST_CONCERN"),
    (5218887, "Martes foina", "Fouine", "Beech marten", "Animalia Chordata Mammalia Carnivora Mustelidae", "LEAST_CONCERN"),
    (5219173, "Canis lupus", "Loup", "Grey wolf", "Animalia Chordata Mammalia Carnivora Canidae", "LEAST_CONCERN"),
    (2480487, "Circus cyaneus", "Busard Saint-Martin", "Hen Harrier", "Animalia Chordata Aves Accipitriformes Accipitridae", "LEAST_CONCERN"),
    (2487879, "Cyanistes caeruleus", "Mésange bleue", "Eurasian blue tit", "Animalia Chordata Aves Passeriformes Paridae", "LEAST_CONCERN"),
    (2492462, "Erithacus rubecula", "Rouge-gorge familier", "European robin", "Animalia Chordata Aves Passeriformes Muscicapidae", "LEAST_CONCERN"),
    (4535827, "Aglais io", "Paon du jour", "European Peacock", "Animalia Arthropoda Insecta Lepidoptera Nymphalidae", "NOT_EVALUATED"),
    (2878688, "Quercus robur", "Chêne pédonculé", "Pedunculate oak", "Plantae Tracheophyta Magnoliopsida Fagales Fagaceae", "LEAST_CONCERN"),
    (3117424, "Bellis perennis", "Pâquerette", "Daisy", "Plantae Tracheophyta Magnoliopsida Asterales Asteraceae", "NOT_EVALUATED"),
    (8168319, "Amanita muscaria", "Amanite tue-mouches", "Fly Agaric", "Fungi Basidiomycota Agaricomycetes Agaricales Amanitaceae", "NOT_EVALUATED"),
]
HIGHER = {9701: ("Canidae", "family", "Canidés", "Dogs", "Animalia Chordata Mammalia Carnivora Canidae")}
for _s in SPECIES:   # the ranks above them (made-up keys, no common name of their own)
    for _i, _name in enumerate(_s[4].split()):
        if _name not in {h[0] for h in HIGHER.values()}:
            HIGHER[900_000_000 + len(HIGHER)] = (_name, RANKS[_i], _name, _name, " ".join(_s[4].split()[:_i + 1]))
AUTO, USER, PENDING, EMPTY = 30, 18, 20, 6   # photos in each state
PLACES = [("Grenoble", "Isère", 45.19, 5.72), ("Millau", "Aveyron", 44.10, 3.08), ("Brest", "Finistère", 48.39, -4.49)]


def taxon(key: int) -> dict:
    if key in HIGHER:
        name, rank, fr, en, line = HIGHER[key]
        iucn, lineage = None, dict(zip(RANKS, line.split()))
    else:
        _, name, fr, en, line, iucn = next(s for s in SPECIES if s[0] == key)
        rank, lineage = "species", dict(zip(RANKS, [*line.split(), name.split()[0], name]))
    return {"gbif_key": key, "scientific_name": name, "rank": rank, "lineage": lineage, "vernacular": {"fr": fr, "en": en},
            "iucn": iucn, "wikidata": None, "wikipedia": {}, "wikispecies": None, "authority": None,
            "v": TAXON_VERSION, "nv": 1, "wv": 1}


def _candidates(first: int, geotagged: bool) -> list[dict]:
    """The species and the two that look most like it (same kingdom)."""
    kingdom = taxon(first)["lineage"]["kingdom"]
    others = [s[0] for s in SPECIES if s[0] != first and s[4].startswith(kingdom)][:2]
    return [{"name": taxon(k)["scientific_name"], "gbif_key": k, "p": p, "model_score": p,
             "plausibility": "green" if geotagged else "unknown", "lineage": taxon(k)["lineage"]}
            for k, p in zip([first, *others], (0.62, 0.21, 0.09))]


def assets() -> list[dict]:
    """Photos over eight months, one out of four without GPS, one out of five in portrait."""
    out = []
    for i in range(AUTO + USER + PENDING + EMPTY):
        month, day = 8 - i // 10, 27 - i % 10 * 2
        city, state, lat, lon = PLACES[i % 3]
        taken, geotagged = f"2026-{month:02d}-{day:02d}T10:{i % 60:02d}:00.000Z", i % 4 != 3
        w, h = (1600, 2400) if i % 5 == 4 else (2400, 1600)
        exif = {"dateTimeOriginal": taken, "exifImageWidth": w, "exifImageHeight": h, "make": "Canon" if i % 2 else "NIKON",
                "model": "EOS R7" if i % 2 else "Z 6", "lensModel": None, "description": "",
                "latitude": lat + i / 100 if geotagged else None, "longitude": lon if geotagged else None,
                "city": city if geotagged else None, "state": state if geotagged else None, "country": "France" if geotagged else None}
        out.append({"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"photo-{i}")), "checksum": f"sum-{i}", "originalFileName": f"SYN_{i:04d}.jpg",
                    "type": "IMAGE", "updatedAt": taken, "exifInfo": exif})
    return out


def make_db(path: Path) -> None:
    """Library analysed: detections confirmed by the threshold, by the user, awaiting review (one, or two on the photo),
    and photos with nothing found."""
    db = store.connect(path)
    now = time.time()
    for s in SPECIES:
        store.save_taxon(db, s[0], json.dumps(taxon(s[0]), ensure_ascii=False))
    for key in [9701]:   # the others: asked from GBIF when their page is opened
        store.save_taxon(db, key, json.dumps(taxon(key), ensure_ascii=False))
    ranges.cached(db, 0)   # creates the table
    area = {"v": ranges.FORMAT, "z": ranges.ZOOM, "tile": ranges.TILE, "hex": ranges.HEX_COARSE, "tiles": {"9": 0.0},
            "cells": [[9, i, i % 2 + 2 * j, 10 * i + j + 1] for i in range(2, 8) for j in range(2, 6)]}
    db.executemany("INSERT INTO taxon_range VALUES (?, ?, ?)", [(k, json.dumps(area), now) for k in [*(s[0] for s in SPECIES), *HIGHER]])

    def detect(aid: str, key: int, status: str, by: str | None, geotagged: bool, box=(0.3, 0.25, 0.4, 0.5)) -> None:
        kingdom = taxon(key)["lineage"]["kingdom"]
        db.execute("INSERT INTO detection (asset_id, x, y, w, h, det_score, box_label, detector, source, status, confirmed_by, taxon_key, "
                   "taxon_rank, score, margin, plausibility, candidates, model_key, model_rank, model_conf, created_at, reviewed_at) "
                   "VALUES (?, ?, ?, ?, ?, 0.9, ?, 'md', 'auto', ?, ?, ?, 'species', ?, 0.4, ?, ?, ?, 'species', 0.62, ?, ?)",
                   (aid, *box, {"Plantae": "plant", "Fungi": "fungus"}.get(kingdom, "animal"), status, by, key, 0.97 if by else 0.62,
                    "green" if geotagged else "unknown", json.dumps(_candidates(key, geotagged), ensure_ascii=False), key, now,
                    now if by == "user" else None))

    for i, a in enumerate(assets()):
        store.upsert_asset(db, a, with_people=True)
        geotagged = a["exifInfo"]["latitude"] is not None
        key = SPECIES[0][0] if i % 3 == 0 else SPECIES[i % len(SPECIES)][0]
        if i < AUTO:
            detect(a["id"], key, "confirmed", "auto", geotagged)
        elif i < AUTO + USER:
            detect(a["id"], key, "confirmed", "user", geotagged)
        elif i < AUTO + USER + PENDING:
            detect(a["id"], key, "pending", None, geotagged)
            if i % 7 == 0:
                detect(a["id"], SPECIES[7][0], "pending", None, geotagged, (0.02, 0.6, 0.2, 0.3))
        if i < 12:
            store.record_written(db, "tag_asset", f"tag-{key}", a["id"], f"Nature/{taxon(key)['scientific_name']}")
        db.execute("UPDATE asset SET analyzed_at = ?, analyzer = ? WHERE asset_id = ?", (now, ANALYZER_ID, a["id"]))
        db.execute("INSERT INTO image_quality VALUES (?, ?)", (a["id"], 0.5 + i % 10 / 100))
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()


def _record(key: int) -> dict:
    t = taxon(key)
    return {"key": key, "canonicalName": t["scientific_name"], "scientificName": t["scientific_name"], "rank": t["rank"].upper(), **t["lineage"]}


def gbif(url: str) -> dict:
    """Answer of GBIF, Wikidata, Wikipedia or iNaturalist for the species above; nothing known about the others."""
    u = urlsplit(url)
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    keys = {taxon(k)["scientific_name"].lower(): k for k in [*(s[0] for s in SPECIES), *HIGHER]}
    if u.path.endswith("/species/match"):
        key = keys.get(q["name"].lower())
        return {"matchType": "EXACT", "usageKey": key, **_record(key)} if key else {"matchType": "NONE"}
    if u.path.endswith(("/species/search", "/species/suggest")):
        found = [_record(k) for n, k in keys.items() if n.startswith(q.get("q", "").lower())]
        return found if u.path.endswith("/suggest") else {"results": found}
    if m := re.search(r"/species/(\d+)(/\w+)?$", u.path):
        key = int(m[1])
        if key not in keys.values():
            request = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))
        names = taxon(key)["vernacular"]
        return {None: _record(key), "/iucnRedListCategory": {"category": taxon(key)["iucn"]},
                "/vernacularNames": {"results": [{"vernacularName": v, "language": {"fr": "fra", "en": "eng"}[l]} for l, v in names.items()]},
                }.get(m[2], {"results": []})
    return {"results": [], "query": {"search": []}, "entities": {}}


def write_gps_photo(path: Path) -> Path:
    """Photo with real metadata (date, camera, GPS west of Greenwich: negative longitude), drawn by Pillow and filled in
    by ExifTool; without ExifTool, the picture alone."""
    draw_photo(3, 1500, 1000).save(path, "JPEG", quality=80)
    if shutil.which("exiftool"):
        subprocess.run(["exiftool", "-q", "-overwrite_original", "-DateTimeOriginal=2022:10:09 08:15:30", "-Make=Canon", "-Model=EOS R7",
                        "-GPSLatitude=36.0143", "-GPSLatitudeRef=N", "-GPSLongitude=5.0918", "-GPSLongitudeRef=W", str(path)], check=True, timeout=60)
    return path
