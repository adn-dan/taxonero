"""Routes of the Species, species, higher ranks and Statistics pages: records, Wikipedia, range maps,
taxon search, main photos, statistics and CSV export."""

import csv
import io
import json
import logging
import threading

import httpx
from fastapi import Depends, HTTPException
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from .. import facts, ranges, refphotos, store, wiki
from ..autoconfirm import auto_threshold
from ..backbone import SEARCH_RANKS, rank_hits
from ..taxonomy import ISO3, to_json
from .context import fail

log = logging.getLogger(__name__)

GBIF_BACKBONE = "d7dddbf4-2cf0-4f39-9b2a-bb099caae36c"


def register(app, c) -> None:
    s, db, tx, auth = c.s, c.db, c.tx, c.auth
    taxon, ensure_taxon, asset_json = c.taxon, c.ensure_taxon, c.asset_json
    range_lock, source_link = c.range_lock, c.source_link

    @app.get("/api/taxon/{key}", dependencies=[Depends(auth)])
    def taxon_card(key: int, name: str = ""):
        """Record of a taxon (names, links), fetched if needed: comparison card of a candidate."""
        if not ensure_taxon(key, name or None):
            raise HTTPException(404)
        return taxon(key)

    @app.get("/api/wiki/{key}", dependencies=[Depends(auth)])
    def wiki_panel(key: int, src: str = "wikipedia", lang: str = ""):
        """Wikipedia article (in the requested language, otherwise the first available) or Wikispecies."""
        t = taxon(key)
        if not t:
            raise HTTPException(404)
        if tx.articles_stale(t):   # record from before the synonym search, not yet picked up in the background
            try:
                t = tx.refresh_articles({**t, "gbif_key": key})
                store.save_taxon(db, key, json.dumps(t, ensure_ascii=False))
                db.commit()
            except Exception as e:
                log.debug("articles unavailable for %s", key, exc_info=True)
                if not t.get("wikipedia") and not t.get("wikispecies"):   # not known, rather than none
                    fail(502, "wiki_unavailable", f"Wikidata unreachable: {type(e).__name__}")
        if src == "wikispecies":
            url = t.get("wikispecies")
        else:
            links = t.get("wikipedia", {})
            url = links.get(lang) or links.get(s.names_lang) or next(iter(links.values()), None)
        if not url:
            fail(404, "no_page", "no page for this taxon")
        try:
            a = wiki.article(tx, url)
        except (httpx.HTTPError, ValueError) as e:
            fail(502, "wiki_unavailable", f"article unreachable: {type(e).__name__}")
        a["languages"] = sorted(t.get("wikipedia", {}))
        # Language actually served (fallback if the article does not exist in the requested language): the menu shows it.
        a["lang"] = next((k for k, v in t.get("wikipedia", {}).items() if v == url), None)
        return a

    @app.get("/api/facts/{key}", dependencies=[Depends(auth)])
    def taxon_facts(key: int, lat: float | None = None, lon: float | None = None, place: str = ""):
        """Facts about a taxon (facts.py): season and presence around a place, status in its country, figures and
        recording. The place: that of the photo (lat, lon). Without it (species page): the region with most of your
        confirmed photos of this taxon, and the list of all its regions (one per country), which the page then asks
        for one by one with lat and lon; no located photo: only what does not depend on a place.
        place=none (viewer, photo without GPS): no place at all; the region of your other photos would read as where
        this one was taken."""
        t = taxon(key)
        if not t:
            raise HTTPException(404)
        source, found = "photo", None
        if place == "none":
            lat = lon = None
        elif lat is None or lon is None:
            source, found = "photos", facts.regions(tx, db, key)
            lat, lon = (found[0]["lat"], found[0]["lon"]) if found else (None, None)
        elif not (-90 <= lat <= 90 and -180 <= lon <= 180):
            fail(400, "bad_location", "latitude or longitude out of range")
        out = facts.facts(tx, key, t, lat, lon)
        out["place"] = {"lat": lat, "lon": lon, "source": source} if lat is not None else None
        if found is not None:
            out["regions"] = found
        return out

    @app.get("/api/refphotos/{key}", dependencies=[Depends(auth)])
    def ref_photos(key: int, name: str = ""):
        """Reference photos of the taxon (iNaturalist, Creative Commons licences): comparison during review."""
        t = taxon(key)
        try:
            # iNaturalist and GBIF do not always classify alike: as a last resort, GBIF synonyms with the same epithet
            # (the others may name a broader or neighbouring taxon: better no photo than another animal).
            accepted = (t or {}).get("scientific_name") or name
            return refphotos.photos(tx, [accepted, name], lambda: tx.synonym_names(key, accepted, same_epithet=True))
        except Exception:
            fail(502, "refphotos_unavailable", "iNaturalist unreachable")

    @app.get("/api/range/{key}", dependencies=[Depends(auth)])
    def range_map(key: int):
        """Range map in compact format (hexagon shape + [x, y, n] per cell, Mercator 0..1).
        Normally already local (prefetched by the synchronisation); otherwise downloaded once."""
        data = ranges.cached(db, key)
        if data is None:
            with range_lock:
                data = ranges.get(tx, key)
        return Response(json.dumps(data, separators=(",", ":")), media_type="application/json",
                        headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/range/{key}/{z}/{x}/{y}", dependencies=[Depends(auth)])
    def range_tile(key: int, z: int, x: int, y: int):
        """High zoom: cells of the GBIF tile z/x/y, at a constant size on screen (see ranges.zoom_tile)."""
        if not (0 <= z <= 18 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
            raise HTTPException(404)
        try:
            data = ranges.zoom_tile(tx, key, z, x, y)
        except Exception:
            fail(502, "range_unavailable", "GBIF unreachable")
        return Response(json.dumps(data, separators=(",", ":")), media_type="application/json",
                        headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/taxa/search", dependencies=[Depends(auth)])
    def taxa_search(q: str):
        if tx.local:
            return tx.local.search(q, s.names_lang)
        out: dict[int, dict] = {}

        def add(r: dict, common: str = "", matched: bool = False) -> None:
            """Accepted taxon of an answer; a synonym leads to it, as in the local copy (Backbone.search)."""
            name = None
            if r.get("synonym"):
                accepted = r.get("acceptedKey") or tx.get(f"https://api.gbif.org/v1/species/{r['key']}").get("acceptedKey")
                if not accepted:
                    return
                name, r = r.get("canonicalName"), tx.get(f"https://api.gbif.org/v1/species/{accepted}")
            status = r.get("status") or r.get("taxonomicStatus") or "ACCEPTED"
            if status != "ACCEPTED" or r.get("rank") not in SEARCH_RANKS or r["key"] in out:
                return
            hit = {"gbif_key": r["key"], "name": r.get("canonicalName"), "rank": r["rank"].lower(), "common": common}
            out[r["key"]] = hit | ({"matched": name} if matched and name and name != hit["name"] else {})

        for r in tx.get("https://api.gbif.org/v1/species/search",
                        {"q": q, "qField": "VERNACULAR", "datasetKey": GBIF_BACKBONE, "limit": 8}).get("results", []):
            add(r, next((v["vernacularName"] for v in r.get("vernacularNames", []) if v.get("language") == ISO3.get(s.names_lang)), ""))
        for r in tx.get("https://api.gbif.org/v1/species/suggest", {"q": q, "limit": 12}):
            add(r, matched=True)
        return rank_hits(q, list(out.values()))[:12]

    # -- species, tree, map, stats ----------------------------------------

    def quality(asset_id: str) -> float:
        """Computed by the synchronisation; failing that (photo confirmed since), a neutral value: the page does not
        download thumbnails to choose its covers."""
        row = db.execute("SELECT quality FROM image_quality WHERE asset_id = ?", (asset_id,)).fetchone()
        return row["quality"] if row else 0.5

    covers_cache: dict = {}

    def best_covers() -> dict[int, dict]:
        """Main photo of each taxon: the one chosen by hand if it is still confirmed for this taxon,
        otherwise the automatic choice (kept as long as no detection or image quality has changed)."""
        sig = tuple(db.execute("SELECT count(*), max(id), total(reviewed_at), total(x + y + w + h), "
                               "(SELECT count(*) FROM image_quality), (SELECT total(missing_at) FROM asset) "
                               "FROM detection WHERE status = 'confirmed'").fetchone())
        if covers_cache.get("sig") != sig:
            covers_cache.update(sig=sig, value=compute_covers())
        out = dict(covers_cache["value"])
        for r in db.execute(
                "SELECT c.taxon_key, d.asset_id, d.x, d.y, d.w, d.h FROM cover_choice c "
                "JOIN detection d ON d.asset_id = c.asset_id AND d.taxon_key = c.taxon_key AND d.status = 'confirmed' "
                "JOIN asset a ON a.asset_id = d.asset_id AND a.missing_at IS NULL GROUP BY c.taxon_key"):
            out[r["taxon_key"]] = {"asset_id": r["asset_id"], "box": [r["x"], r["y"], r["w"], r["h"]], "chosen": True}
        return out

    def compute_covers() -> dict[int, dict]:
        """For each taxon, the photo where the subject is best visible: box size × confidence
        × image quality (colours, sharpness). The "whole image" fallback (no detector located
        the subject) counts as an average box; a real close-up detected full frame keeps its whole weight.
        Quality is only computed (then cached) for the candidates close to the best one."""
        cands: dict[int, list] = {}
        for r in db.execute(
                "SELECT taxon_key, asset_id, x, y, w, h, confirmed_by, "
                "(CASE WHEN detector = 'image' OR (detector IS NULL AND w * h > 0.98) THEN 0.3 ELSE w * h END) "
                "* COALESCE(score, 0.5) AS base FROM detection WHERE status = 'confirmed' AND taxon_key IS NOT NULL "
                "AND asset_id NOT IN (SELECT asset_id FROM asset WHERE missing_at IS NOT NULL)"):
            cands.setdefault(r["taxon_key"], []).append(dict(r))
        out: dict[int, dict] = {}
        for key, lst in cands.items():
            top = max(c["base"] for c in lst)
            close = [c for c in lst if c["base"] >= 0.6 * top] or lst
            if len(close) > 1:
                for c in close:
                    c["base"] *= 0.4 + 0.6 * quality(c["asset_id"])
            best = max(close, key=lambda c: (c["base"], c["confirmed_by"] == "user"))
            out[key] = {"asset_id": best["asset_id"], "box": [best["x"], best["y"], best["w"], best["h"]]}
        return out

    @app.get("/api/species", dependencies=[Depends(auth)])
    def species():
        # Month (1-12, in UTC like the Statistics page), country and cameras of the observations: the Species page
        # filters with them when a statistics chart is clicked.
        rows = db.execute(
            "SELECT d.taxon_key, count(DISTINCT d.asset_id) AS n, max(a.taken_at) AS last, min(a.taken_at) AS first, "
            "json_group_array(DISTINCT CAST(strftime('%m', a.taken_at) AS INTEGER)) AS months, "
            "json_group_array(DISTINCT a.country) AS countries, "
            "json_group_array(DISTINCT trim(coalesce(a.make, '') || ' ' || coalesce(a.model, ''))) AS cameras "
            "FROM detection d JOIN asset a ON a.asset_id = d.asset_id "
            "WHERE d.status = 'confirmed' AND d.taxon_key IS NOT NULL AND a.missing_at IS NULL "
            "GROUP BY d.taxon_key ORDER BY n DESC").fetchall()
        covers = best_covers()
        clean = lambda v: [x for x in json.loads(v) if x is not None]
        return [{**dict(r), "months": clean(r["months"]), "countries": clean(r["countries"]), "cameras": clean(r["cameras"]),
                 "cover": covers.get(r["taxon_key"], {}).get("asset_id"), "cover_box": covers.get(r["taxon_key"], {}).get("box"),
                 "taxon": taxon(r["taxon_key"])} for r in rows]

    @app.get("/api/species/{key}", dependencies=[Depends(auth)])
    def species_assets(key: int):
        ids = [r["asset_id"] for r in db.execute(
            "SELECT DISTINCT d.asset_id FROM detection d JOIN asset a ON a.asset_id = d.asset_id "
            "WHERE d.taxon_key = ? AND d.status = 'confirmed' AND a.missing_at IS NULL ORDER BY a.taken_at DESC", (key,))]
        threshold = auto_threshold(db, s)
        return {"taxon": taxon(key), "assets": [asset_json(i, None, threshold) for i in ids], "cover": best_covers().get(key)}

    HIGHER_RANKS = ("kingdom", "phylum", "class", "order", "family", "genus")

    @app.get("/api/higher/{rank}/{name}", dependencies=[Depends(auth)])
    def higher_page(rank: str, name: str):
        """Page of a higher rank (kingdom… genus): its record (fetched if needed), its confirmed species and the
        places of their photos."""
        if rank not in HIGHER_RANKS:
            raise HTTPException(404)
        members = [x for x in species() if ((x["taxon"] or {}).get("lineage") or {}).get(rank) == name]
        if not members:
            raise HTTPException(404)
        known = next((r["gbif_key"] for r in db.execute("SELECT gbif_key, data FROM taxon")
                      if json.loads(r["data"]).get("scientific_name") == name), None)
        kingdom = (members[0]["taxon"].get("lineage") or {}).get("kingdom")
        key = known or ensure_taxon(None, name, kingdom)
        keys = [x["taxon_key"] for x in members]
        points = [dict(r) for r in db.execute(
            "SELECT DISTINCT a.asset_id, a.lat, a.lon, a.city, a.country FROM detection d JOIN asset a ON a.asset_id = d.asset_id "
            f"WHERE d.status = 'confirmed' AND a.missing_at IS NULL AND a.lat IS NOT NULL AND d.taxon_key IN ({','.join('?' * len(keys))})",
            keys)]
        return {"rank": rank, "name": name, "key": key, "taxon": taxon(key), "species": members, "points": points}

    class CoverIn(BaseModel):
        asset_id: str | None = None   # None: back to the automatic choice

    @app.put("/api/species/{key}/cover", dependencies=[Depends(auth)])
    def set_cover(key: int, body: CoverIn):
        """Main photo of the taxon (thumbnails, tree, record), chosen among its confirmed photos."""
        if body.asset_id is None:
            db.execute("DELETE FROM cover_choice WHERE taxon_key = ?", (key,))
        else:
            if not db.execute("SELECT 1 FROM detection WHERE taxon_key = ? AND asset_id = ? AND status = 'confirmed'",
                              (key, body.asset_id)).fetchone():
                fail(422, "not_this_species", "this photo is not confirmed for this taxon")
            db.execute("INSERT OR REPLACE INTO cover_choice VALUES (?, ?)", (key, body.asset_id))
        db.commit()
        return {"cover": best_covers().get(key)}

    higher_pending: set[str] = set()

    def _enrich_higher(names: list[str]) -> None:
        # Rank and kingdom of each name, from the classification of the species: GBIF has homonyms.
        where = {}
        for r in db.execute("SELECT data FROM taxon"):
            lin = json.loads(r["data"]).get("lineage") or {}
            for rk in ("kingdom", "phylum", "class", "order", "family", "genus"):
                if lin.get(rk) and lin[rk] not in where:
                    where[lin[rk]] = (rk, lin.get("kingdom") if rk != "kingdom" else None)
        for name in names:
            try:
                rk, kingdom = where.get(name, (None, None))
                t = tx.match(name, kingdom=kingdom, rank=rk)
                if t:
                    store.save_taxon(db, t.gbif_key, to_json(t))
                    db.commit()
            except Exception as e:
                log.info("record of %s not fetched: %s", name, e)
            finally:
                higher_pending.discard(name)

    class NamesIn(BaseModel):
        names: list[str]

    @app.post("/api/higher-taxa", dependencies=[Depends(auth)])
    def higher_taxa(body: NamesIn):
        """Common names and links of the orders, families, genera of the tree. Missing ones are
        fetched in the background (GBIF + Wikidata) and will appear at the next load."""
        known = {}
        for r in db.execute("SELECT gbif_key, data FROM taxon"):
            d = json.loads(r["data"])
            known[d["scientific_name"]] = {"gbif_key": r["gbif_key"], "rank": d.get("rank"),
                                           "vernacular": d.get("vernacular", {}), "has_wiki": bool(d.get("wikipedia"))}
        missing = [n for n in dict.fromkeys(body.names) if n and n not in known and n not in higher_pending]
        if missing:
            higher_pending.update(missing)
            threading.Thread(target=_enrich_higher, args=(missing,), daemon=True).start()
        return {n: known[n] for n in body.names if n in known}

    @app.get("/api/stats", dependencies=[Depends(auth)])
    def stats():
        sp = species()
        by_class: dict[str, int] = {}
        iucn: dict[str, int] = {}
        for r in sp:
            t = r["taxon"] or {}
            c = t.get("lineage", {}).get("class") or t.get("lineage", {}).get("kingdom") or "?"
            by_class[c] = by_class.get(c, 0) + 1
            if t.get("iucn"):
                iucn[t["iucn"]] = iucn.get(t["iucn"], 0) + 1
        gear = [dict(r) for r in db.execute(
            "SELECT a.make, a.model, a.lens, count(DISTINCT a.asset_id) AS n FROM asset a JOIN detection d "
            "ON d.asset_id = a.asset_id WHERE d.status = 'confirmed' AND a.missing_at IS NULL GROUP BY 1, 2, 3 ORDER BY n DESC")]
        points = [dict(r) for r in db.execute(
            "SELECT a.asset_id, a.lat, a.lon, a.taken_at, d.taxon_key FROM asset a JOIN detection d "
            "ON d.asset_id = a.asset_id WHERE d.status = 'confirmed' AND a.lat IS NOT NULL AND a.missing_at IS NULL")]
        return {"species": len(sp), "by_class": by_class, "iucn": iucn, "gear": gear, "points": points}

    @app.get("/api/observations", dependencies=[Depends(auth)])
    def observations():
        """Confirmed observations (one per photo and per taxon) with date, place and equipment: the Statistics page
        computes its charts from this list. Short form, for tens of thousands of photos: each row gives the values of
        "fields", place and gear being positions in the lists of the same name; of the taxa, only what the page shows."""
        rows = db.execute(
            "SELECT DISTINCT d.taxon_key, a.asset_id, a.taken_at, round(a.lat, 5), round(a.lon, 5), a.city, a.country, "
            "a.make, a.model, a.lens FROM detection d JOIN asset a ON a.asset_id = d.asset_id "
            "WHERE d.status = 'confirmed' AND d.taxon_key IS NOT NULL AND a.missing_at IS NULL ORDER BY a.taken_at").fetchall()
        keys = {r["taxon_key"] for r in rows}
        places, gears = {}, {}
        obs = [[*r[:5], places.setdefault(tuple(r[5:7]), len(places)), gears.setdefault(tuple(r[7:]), len(gears))] for r in rows]
        taxa = {k: {f: v for f, v in (taxon(k) or {}).items() if f in ("gbif_key", "scientific_name", "rank", "lineage", "vernacular", "iucn")} or None
                for k in keys}
        return {"fields": ["taxon_key", "asset_id", "taken_at", "lat", "lon", "place", "gear"], "observations": obs,
                "places": list(places), "gears": list(gears), "taxa": taxa}

    @app.get("/api/review-stats", dependencies=[Depends(auth)])
    def review_stats():
        """Summary of the review and of the auto-confirmation."""
        q = lambda sql: db.execute(sql).fetchone()[0]
        return {
            "auto": q("SELECT count(*) FROM detection WHERE status = 'confirmed' AND confirmed_by = 'auto'"),
            "user": q("SELECT count(*) FROM detection WHERE status = 'confirmed' AND confirmed_by = 'user'"),
            "pending": q("SELECT count(*) FROM detection WHERE status = 'pending'"),
            "rejected": q("SELECT count(*) FROM detection WHERE status = 'rejected'"),
            # Reviews where you kept the model proposal / chose another species.
            "kept": q("SELECT count(*) FROM detection WHERE status = 'confirmed' AND confirmed_by = 'user' AND taxon_key = model_key"),
            "corrected": q("SELECT count(*) FROM detection WHERE status = 'confirmed' AND confirmed_by = 'user' AND taxon_key IS NOT model_key"),
            "deleted": q("SELECT count(*) FROM detection WHERE status = 'deleted'"),
            "manual_boxes": q("SELECT count(*) FROM detection WHERE source = 'manual'"),
            # Checks: detections that would have been auto-confirmed, reviewed by you, and how many were right.
            "audits": q("SELECT count(*) FROM detection WHERE audit = 1 AND confirmed_by = 'user' AND status != 'deleted'"),
            "audits_ok": q("SELECT count(*) FROM detection WHERE audit = 1 AND status = 'confirmed' AND confirmed_by = 'user' "
                           "AND taxon_key = model_key"),
            "by_rank": {r[0] or "none": r[1] for r in db.execute(
                "SELECT taxon_rank, count(*) FROM detection WHERE status = 'confirmed' GROUP BY 1")},
        }

    CSV_COLUMNS = {
        "fr": ["asset_id", "fichier", "date", "lat", "lon", "nom_scientifique", "nom_commun", "rang", "classe", "ordre",
               "famille", "uicn", "confiance", "validé_par", "wikipedia", "lien_immich"],
        "en": ["asset_id", "file", "date", "lat", "lon", "scientific_name", "common_name", "rank", "class", "order",
               "family", "iucn", "confidence", "confirmed_by", "wikipedia", "immich_link"],
    }

    def cell(v):
        """Text a spreadsheet would take for a formula (=, +, -, @ at the start: names from GBIF/Wikidata, file
        names): prefixed with an apostrophe. Numbers stay numbers."""
        return f"'{v}" if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v

    def csv_export(lang: str = "", only: list[str] | None = None):
        """Confirmed observations. lang: language of the common name and of the articles (columns in French for fr,
        in English otherwise). only: only these photos."""
        keep = set(only) if only is not None else None
        lang = lang if lang in s.langs else s.names_lang
        buf = io.StringIO()
        out = csv.writer(buf)
        out.writerow(CSV_COLUMNS["fr" if lang == "fr" else "en"])
        for r in db.execute("SELECT d.*, a.file_name, a.taken_at, a.lat, a.lon FROM detection d JOIN asset a "
                            "ON a.asset_id = d.asset_id WHERE d.status = 'confirmed' AND a.missing_at IS NULL ORDER BY a.taken_at"):
            if keep is not None and r["asset_id"] not in keep:
                continue
            t = taxon(r["taxon_key"]) or {}
            lin = t.get("lineage", {})
            out.writerow([cell(v) for v in [r["asset_id"], r["file_name"], r["taken_at"], r["lat"], r["lon"], t.get("scientific_name"),
                          t.get("vernacular", {}).get(lang), r["taxon_rank"], lin.get("class"), lin.get("order"),
                          lin.get("family"), t.get("iucn"), round(r["score"] or 0, 3), r["confirmed_by"],
                          t.get("wikipedia", {}).get(lang, ""), source_link(r["asset_id"]) or ""]])
        return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=taxonero.csv"})

    class ExportIn(BaseModel):
        asset_ids: list[str]

    @app.get("/api/export.csv", dependencies=[Depends(auth)])
    def export(lang: str = ""):
        return csv_export(lang)

    @app.post("/api/export.csv", dependencies=[Depends(auth)])
    def export_selection(body: ExportIn, lang: str = ""):
        """Same file, limited to the selected photos."""
        return csv_export(lang, body.asset_ids)
