import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from taxonero import store
from taxonero.immich.contract import check_spec
from taxonero.pipeline import Box, Candidate, _nms, decide, rerank
from taxonero.sync import BLOCK_END, BLOCK_START, merge_description, tag_value
from taxonero.autoconfirm import wilson_lower
from taxonero.worker import in_window

PARUS = {"scientific_name": "Parus major", "rank": "species",
         "lineage": {"class": "Aves", "order": "Passeriformes", "family": "Paridae", "genus": "Parus"},
         "vernacular": {"fr": "Mésange charbonnière"}}


def test_merge_description_keeps_user_text():
    block = f"{BLOCK_START}\nx\n{BLOCK_END}"
    assert merge_description("", block) == block
    assert merge_description("Mon texte", block) == f"Mon texte\n\n{block}"
    once = merge_description("Mon texte", block)
    assert merge_description(once, block) == once                     # idempotent
    assert merge_description(once, None) == "Mon texte"                # retrait exact
    assert merge_description(f"avant\n\n{block}\n\naprès", None) == "avant\n\naprès"


def test_tag_value_species_and_genus():
    assert tag_value(PARUS, "Nature") == "Nature/Aves/Passeriformes/Paridae/Parus/Mésange charbonnière (Parus major)"
    genus = {"scientific_name": "Parus", "rank": "genus", "lineage": PARUS["lineage"], "vernacular": {}}
    assert tag_value(genus, "Nature") == "Nature/Aves/Passeriformes/Paridae/Parus (genus)"


def test_scientific_names_only_in_tags_and_description():
    from taxonero.sync import description_block
    assert tag_value(PARUS, "Nature", None) == "Nature/Aves/Passeriformes/Paridae/Parus/Parus major"
    assert tag_value(PARUS, "Nature", "en") == "Nature/Aves/Passeriformes/Paridae/Parus/Parus major"   # no English name
    taxon = {**PARUS, "wikipedia": {"fr": "https://fr.wikipedia.org/wiki/M"}}
    block = description_block([taxon], "fr", scientific=True)
    assert "Parus major · https://fr.wikipedia.org/wiki/M" in block and "Mésange" not in block
    assert "Mésange charbonnière (Parus major)" in description_block([taxon], "fr")


def test_names_follow_the_interface_only_on_a_new_install(tmp_path, monkeypatch):
    """Following the interface language could rename tags already written: only a new install without NAMES_LANG
    gets it, and the choice made at the first start stays."""
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.worker import Worker
    kw = {"immich_url": "http://x", "immich_api_key": "k"}
    assert Worker(Settings(data_dir=tmp_path / "new", **kw)).s.names_follow_ui is True
    assert Worker(Settings(data_dir=tmp_path / "env", names_lang="en", **kw)).s.names_follow_ui is False
    old = tmp_path / "old"
    old.mkdir()
    db = store.connect(old / "taxonero.sqlite")
    db.execute("INSERT INTO written (kind, immich_id, asset_id, value, written_at) VALUES ('tag_asset', 't', 'a', 'x', 0)")
    db.commit()
    db.close()
    assert Worker(Settings(data_dir=old, **kw)).s.names_follow_ui is False
    new = Worker(Settings(data_dir=tmp_path / "new", **kw))
    new.db.execute("INSERT INTO written (kind, immich_id, asset_id, value, written_at) VALUES ('tag_asset', 't', 'a', 'x', 0)")
    new.db.commit()
    assert Worker(Settings(data_dir=tmp_path / "new", **kw)).s.names_follow_ui is True   # chosen once


def _c(name, score, plaus="green", genus=None, key=None):
    g = genus or name.split()[0]
    return Candidate(name=name, score=score, lineage={"genus": g, "family": "F", "kingdom": "Animalia"},
                     gbif_key=key or hash(name) % 10**6, accepted_name=name, plausibility=plaus)


def test_rerank_geo_demotes_implausible_species():
    cands = [_c("Canis latrans", 0.6, "amber"), _c("Canis lupus", 0.3, "green")]
    cands[0].geo_weight, cands[1].geo_weight = 0.02 * (0 + 0.05 * 1 + 0.5) ** 0.1, (1613 + 0.05 * 61776 + 0.5) ** 0.1
    ranked = rerank(cands, None, None, None)  # tx=None: weights already set, no network
    assert ranked[0].name == "Canis lupus" and ranked[0].posterior > 0.9


def test_decide_falls_back_to_genus():
    cands = [_c("Parus major", 0.4), _c("Parus minor", 0.35), _c("Cyanistes caeruleus", 0.25, genus="Cyanistes")]
    for c in cands:
        c.posterior = c.score
    d = decide(cands, None)
    assert (d.rank, d.name) == ("genus", "Parus")
    cands[0].posterior = 0.8
    assert decide(cands, None).rank == "species"


def test_nms():
    a, b, c = Box(0, 0, .5, .5, .9, "animal"), Box(.02, .02, .5, .5, .8, "animal"), Box(.6, .6, .3, .3, .7, "animal")
    assert _nms([a, b, c]) == [a, c]
    whole, part = Box(0, 0, 1, 1, .6, "animal"), Box(.2, .2, .4, .4, .5, "animal")   # contained in the other one
    assert _nms([whole, part]) == [whole]
    swan1, swan2 = Box(.1, .1, .2, .2, .9, "animal"), Box(.5, .5, .2, .2, .4, "animal")  # deux individus
    assert _nms([swan1, swan2]) == [swan1, swan2]


def test_in_window():
    assert in_window("", datetime(2026, 1, 1, 12))
    assert in_window("01:00-07:00", datetime(2026, 1, 1, 3))
    assert not in_window("01:00-07:00", datetime(2026, 1, 1, 12))
    assert in_window("22:00-06:00", datetime(2026, 1, 1, 23)) and in_window("22:00-06:00", datetime(2026, 1, 1, 2))


def test_wilson_is_conservative():
    assert wilson_lower(20, 20) < 1.0
    assert wilson_lower(98, 100) < 0.98
    assert wilson_lower(0, 0) == 0.0


def test_contract_detects_missing_and_deprecated():
    spec = {"paths": {}, "components": {"schemas": {}}}
    errors, _ = check_spec(spec)
    assert any("/server/version" in e for e in errors)


# -- overlapping detections, detector merging, auto-confirmation, HTML cleanup ---------

from taxonero.pipeline import Analysis, Decision, dedupe, merge_boxes
from taxonero.wiki import sanitize
from taxonero.autoconfirm import should_auto_confirm


def _an(box, key, conf, genus="G", runner_up=0.0, plaus="green", rank="species"):
    cands = [_c(f"{genus} sp{key}", conf, plaus, genus=genus, key=key), _c("Other x", runner_up, key=999)]
    cands[0].posterior, cands[1].posterior = conf, runner_up
    return Analysis(box, Decision(key, f"{genus} sp{key}", rank, conf, conf - runner_up, plaus, cands))


def test_dedupe_same_subject_overlapping():
    big, inner = Box(.1, .1, .6, .6, .9, "animal"), Box(.2, .2, .3, .3, .5, "animal")
    assert len(dedupe([_an(big, 1, .9), _an(inner, 1, .8)])) == 1             # same species, nested
    assert len(dedupe([_an(big, 1, .9), _an(inner, 2, .8, genus="H")])) == 2  # butterfly on a flower
    far = Box(.8, .8, .15, .15, .9, "animal")
    assert len(dedupe([_an(big, 1, .9), _an(far, 1, .9)])) == 2              # deux individus distincts


def test_merge_boxes_prefers_megadetector_and_full_frame():
    md = [Box(.1, .1, .3, .3, .9, "animal", "Animalia", "md")]
    ov = [Box(.12, .12, .28, .28, .6, "animal", "Animalia", "owl"),   # doublon de MD
          Box(.6, .6, .3, .3, .5, "plant", "Plantae", "owl"),
          Box(0, 0, .95, .95, .4, "plant", "Plantae", "owl")]        # covers everything: scene
    out = merge_boxes(md, ov)
    assert [b.source for b in out] == ["md", "owl"]                  # the full frame overlaps MD: dropped
    assert merge_boxes([], [Box(0, 0, .95, .95, .4, "plant", "Plantae", "owl")])[0].area == 1.0


def test_auto_confirm_rule():
    b = Box(.1, .1, .3, .3, .9, "animal", "Animalia", "md")
    assert should_auto_confirm(_an(b, 1, .9), .85, .05)
    assert not should_auto_confirm(_an(b, 1, .9, runner_up=.08), .85, .05)       # other credible candidate
    assert not should_auto_confirm(_an(b, 1, .9, plaus="amber"), .85, .05)       # not observed nearby
    assert not should_auto_confirm(_an(b, 1, .8), .85, .05)                      # below the threshold
    assert not should_auto_confirm(_an(Box(0, 0, 1, 1, 0, "image", None, "image"), 1, .99), .85, .05)
    assert not should_auto_confirm(_an(b, 1, .9, rank="genus"), .85, .05)
    assert not should_auto_confirm(_an(b, 1, .99), None, .05)                    # mode off


def test_sanitize():
    html = ('<p onclick="x()">a<script>alert(1)</script><img src=x onerror=y><a href="javascript:z">l</a></p>'
            '<h2>Références</h2><p>refs</p><h3>Sous</h3><p>refs2</p><h2>Habitat</h2><p>ok</p>')
    assert sanitize(html) == "<p>al</p><h2>Habitat</h2><p>ok</p>"


def test_merge_drops_unsure_md_box_on_flower():
    md = [Box(.2, .2, .4, .4, .55, "animal", None, "md")]
    flower = [Box(.18, .18, .45, .45, .6, "plant", "Plantae", "owl")]
    assert [b.label for b in merge_boxes(md, flower)] == ["plant"]
    md[0].score = .95  # confident animal (e.g. butterfly on the flower): kept
    assert [b.label for b in merge_boxes(md, flower)][0] == "animal"


def test_dedupe_merges_fragments_but_not_neighbours():
    head = Box(.69, .39, .12, .21, .88, "animal", None, "md")
    tail = Box(.70, .62, .11, .26, .43, "animal", "Animalia", "owl")       # same snake, unsure
    out = dedupe([_an(head, 1, .99, genus="Natrix"), _an(tail, 2, .64, genus="Natrix")])
    assert len(out) == 1 and out[0].box.y + out[0].box.h >= .87              # enclosing box
    toad1, toad2 = Box(.65, .28, .33, .25, .91, "animal"), Box(.05, .28, .32, .27, .95, "animal")
    assert len(dedupe([_an(toad1, 1, .85, genus="Bufo"), _an(toad2, 1, .85, genus="Bufo")])) == 2


def test_image_quality_prefers_sharp_colour_over_grey():
    import numpy as np
    from PIL import Image
    from taxonero.pipeline import image_quality
    rng = np.random.default_rng(0)
    colour = Image.fromarray((rng.random((128, 128, 3)) * 255).astype("uint8"))
    grey = colour.convert("L").convert("RGB")                    # same sharpness, without colour (infrared)
    flat = Image.new("RGB", (128, 128), (120, 120, 120))          # neither colour nor detail
    assert image_quality(colour) > image_quality(grey) > image_quality(flat)


def test_range_legacy_entries_are_dropped():
    import sqlite3
    from taxonero import ranges
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE http_cache (url TEXT PRIMARY KEY, body TEXT, fetched REAL)")
    db.execute("INSERT INTO http_cache VALUES ('range:2:123', '{}', 1e12)")
    db.execute("INSERT INTO http_cache VALUES ('https://api.gbif.org/x', '{}', 1e12)")
    assert ranges.migrate_legacy(db) == 1                                   # downloaded again in the new format
    assert db.execute("SELECT url FROM http_cache").fetchall() == [("https://api.gbif.org/x",)]


def test_range_cells_snap_to_exact_gbif_grid():
    """Measured centres (vertices rounded by GBIF: ±0.45 unit) -> exact column and half-row, and vertical
    origin of the tile, even when it falls near a half-row."""
    import random
    from taxonero import ranges
    sx, hy = ranges.grid(400)
    rng = random.Random(1)
    for y0 in (0.0, 3.1, hy - 0.2, 2 * hy - 0.1):
        truth = [(i, h) for i in range(0, 300, 7) for h in range(i % 2, 600, 2 * 3)]
        noisy = [(i * sx + rng.uniform(-.45, .45), y0 + h * hy + rng.uniform(-.45, .45)) for i, h in truth]
        got_y0, idx = ranges.snap(noisy, 400)
        shift = round((got_y0 - y0) / hy)                                    # origin equivalent up to one step
        assert abs(got_y0 - shift * hy - y0) < 0.1
        assert idx == [(i, h - shift) for i, h in truth]


def test_domestic_detection():
    from taxonero.pipeline import is_domestic
    b = Box(.2, .2, .5, .5, .9, "animal", None, "md")
    dog_hint = Box(.22, .2, .5, .52, .6, "domestic", "Canidae", "owl")
    wolf = _an(b, 1, .9, genus="Canis")
    wolf.decision.candidates[0].lineage["family"] = "Canidae"
    assert is_domestic(wolf, [dog_hint])                    # Canis + "a dog" on the subject: dog
    assert not is_domestic(wolf, [])                        # Canis without a hint: wild wolf
    far = Box(.8, .8, .15, .15, .6, "domestic", "Canidae", "owl")
    assert not is_domestic(wolf, [far])                     # hint elsewhere in the image
    cat = _an(b, 2, .9, genus="Felis"); cat.decision.name = "Felis catus"
    assert is_domestic(cat, [])                             # species that is only domestic


def test_no_auto_confirm_for_species_confused_with_domestic():
    b = Box(.1, .1, .3, .3, .9, "animal", None, "md")
    a = _an(b, 1, .97); a.decision.name = "Canis lupus"
    assert not should_auto_confirm(a, .85, .05)
    assert not should_auto_confirm(a, .85, .05, domestic_kept=True)    # a dog would be tagged grey wolf
    duck = _an(b, 1, .97); duck.decision.name = "Anas platyrhynchos"
    assert not should_auto_confirm(duck, .85, .05)                      # domestic animals left out: reviewed
    assert should_auto_confirm(duck, .85, .05, domestic_kept=True)      # kept: domestic duck is a mallard too


def test_settings_overrides_are_validated(monkeypatch):
    import pytest
    from taxonero.config import Settings, apply_overrides, validate_overrides
    s = Settings(immich_url="http://x", immich_api_key="k")
    assert validate_overrides(s, {"auto_confirm_threshold": "0.9", "hide_absent": True}) == {"auto_confirm_threshold": 0.9, "hide_absent": True}
    for bad in ({"auto_confirm_threshold": 0.2}, {"auto_confirm": "always"}, {"dry_run": False},
                {"analysis_window": "1h-7h"}, {"exclude_extinct": "oui"}):
        with pytest.raises(ValueError):
            validate_overrides(s, bad)
    # A saved value that became invalid is ignored, the others apply.
    assert apply_overrides(s, '{"auto_confirm": "always", "interval_minutes": 30}') == {"interval_minutes": 30}
    assert s.interval_minutes == 30 and s.auto_confirm == "rule"


def test_prune_pending_drops_extinct_and_redecides(tmp_path):
    import json
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.curation import prune_pending

    class FakeTx:
        def fossil_only(self, key, lat=None, lon=None):
            return key == 2
        def match(self, *a, **k):
            return None

    db = store.connect(tmp_path / "t.sqlite")
    db.execute("INSERT INTO asset (asset_id) VALUES ('a')")
    lin = {"kingdom": "Animalia", "genus": "Equus"}
    cands = [{"name": "Equus leidyi", "gbif_key": 2, "p": 0.5, "model_score": 0.5, "plausibility": "unknown", "lineage": lin},
             {"name": "Equus caballus", "gbif_key": 1, "p": 0.4, "model_score": 0.4, "plausibility": "unknown", "lineage": lin},
             {"name": "Equus asinus", "gbif_key": 3, "p": 0.1, "model_score": 0.1, "plausibility": "unknown", "lineage": lin}]
    for status in ("pending", "confirmed"):
        db.execute("INSERT INTO detection (asset_id, x, y, w, h, source, status, taxon_key, taxon_rank, score, candidates, created_at) "
                   "VALUES ('a', 0, 0, 1, 1, 'auto', ?, 2, 'species', 0.5, ?, 0)", (status, json.dumps(cands)))
    s = Settings(immich_url="http://x", immich_api_key="k")
    assert prune_pending(db, FakeTx(), s) == 1
    pend, conf = db.execute("SELECT taxon_key, score, candidates FROM detection ORDER BY status DESC").fetchall()
    assert pend["taxon_key"] == 1 and abs(pend["score"] - 0.8) < 1e-6           # 0.4 / (0.4 + 0.1)
    assert [c["name"] for c in json.loads(pend["candidates"])] == ["Equus caballus", "Equus asinus"]
    assert conf["taxon_key"] == 2                                                 # relue : intacte
    assert prune_pending(db, FakeTx(), s) == 0                                    # idempotent


def test_prune_is_reversible(tmp_path):
    """A candidate excluded by a setting comes back when the setting is disabled."""
    import json
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.curation import prune_pending

    class FakeTx:
        def fossil_only(self, key, lat=None, lon=None):
            return False
        def match(self, *a, **k):
            return None

    db = store.connect(tmp_path / "t.sqlite")
    db.execute("INSERT INTO asset (asset_id) VALUES ('a')")
    lin = {"kingdom": "Animalia", "genus": "Lacerta"}
    cands = [{"name": "Lacerta schreiberi", "gbif_key": 7, "p": 0.6, "model_score": 0.6, "plausibility": "red", "lineage": lin},
             {"name": "Lacerta bilineata", "gbif_key": 8, "p": 0.4, "model_score": 0.4, "plausibility": "green", "lineage": lin}]
    db.execute("INSERT INTO detection (asset_id, x, y, w, h, source, status, taxon_key, taxon_rank, score, candidates, created_at) "
               "VALUES ('a', 0, 0, 1, 1, 'auto', 'pending', 7, 'species', 0.6, ?, 0)", (json.dumps(cands),))
    s = Settings(immich_url="http://x", immich_api_key="k", hide_absent=True)
    assert prune_pending(db, FakeTx(), s) == 1
    r = db.execute("SELECT taxon_key, candidates, candidates_out FROM detection").fetchone()
    assert r["taxon_key"] == 8 and [c["gbif_key"] for c in json.loads(r["candidates_out"])] == [7]
    s.hide_absent = False
    assert prune_pending(db, FakeTx(), s) == 1
    r = db.execute("SELECT taxon_key, score, candidates, candidates_out FROM detection").fetchone()
    assert r["taxon_key"] == 7 and abs(r["score"] - 0.6) < 1e-6 and json.loads(r["candidates_out"]) == []


def _down_gbif(status=500):
    """Taxonomy HTTP client that always answers status, and counts the calls."""
    import httpx

    class Http:
        calls = 0
        def get(self, url, params=None):
            Http.calls += 1
            return httpx.Response(status, request=httpx.Request("GET", str(url)))
    return Http()


def test_fail_fast_stops_at_first_error_and_remembers_outage(monkeypatch):
    import httpx
    from taxonero import store
    from taxonero.taxonomy import Taxonomy
    monkeypatch.setattr("time.sleep", lambda s: None)
    tx = Taxonomy(store.connect(":memory:"), fail_fast=True)
    tx.min_interval, tx.http = 0, _down_gbif()
    for _ in range(3):
        with pytest.raises(httpx.HTTPError):
            tx.occurrences_near(1, 45.0, 5.0, 5.0)
    assert tx.http.calls == 1                              # a single request: the outage is remembered
    tx.http = _down_gbif(404)
    with pytest.raises(httpx.HTTPError):
        tx.get("https://api.gbif.org/v1/species/1")        # the other services are still queried
    assert tx.http.calls == 1
    slow = Taxonomy(store.connect(":memory:"))             # automatic analysis: retries unchanged
    slow.min_interval, slow.http = 0, _down_gbif()
    with pytest.raises(httpx.HTTPError):
        slow.occurrences_near(1, 45.0, 5.0, 5.0)
    assert slow.http.calls == 6


def test_rerank_tolerant_keeps_candidates_when_gbif_is_down():
    import httpx
    boom = httpx.HTTPError("panne")

    class Tx:
        def prefetch_candidates(self, *a, **k): pass
        def match(self, name, kingdom=None, enrich=True, rank=None):
            return type("T", (), {"gbif_key": 1, "scientific_name": name, "rank": "species", "lineage": {}})()
        def geo(self, *a): raise boom

    def drop(c): raise boom
    cands = [Candidate("A a", .9, {"genus": "A"})]
    with pytest.raises(httpx.HTTPError):
        rerank(cands, Tx(), 45.0, 5.0)                     # automatic analysis: the error goes up, photo retried
    out = rerank([Candidate("A a", .9, {"genus": "A"})], Tx(), 45.0, 5.0, drop=drop, tolerant=True)
    assert out[0].plausibility == "unverified" and out[0].posterior == 1.0
    assert decide(out, Tx(), tolerant=True).plausibility == "unverified"


def test_rerank_keeps_excluded_candidates_aside():
    excluded = []
    cands = [Candidate("A a", 0.6, {"genus": "A"}), Candidate("B b", 0.4, {"genus": "B"})]
    out = rerank(cands, None, None, None, drop=lambda c: c.name == "A a", excluded=excluded)
    assert [c.name for c in out] == ["B b"] and out[0].posterior == 1.0
    assert [c.name for c in excluded] == ["A a"] and abs(excluded[0].prior - 0.6) < 1e-9


def test_analysis_window_rejects_impossible_hours():
    import pytest
    from taxonero.config import Settings, validate_overrides
    s = Settings(immich_url="http://x", immich_api_key="k")
    for bad in ("25:00-07:00", "01:60-07:00"):
        with pytest.raises(ValueError):
            validate_overrides(s, {"analysis_window": bad})
        with pytest.raises(ValueError):
            Settings(immich_url="http://x", immich_api_key="k", analysis_window=bad)
    assert validate_overrides(s, {"analysis_window": "23:00-06:30"})


class FakeImmich:
    """In-memory Immich, for Syncer: photos, tags, and a deleted photo."""
    dry_run = False

    def __init__(self, ids, gone=()):
        import itertools
        self.assets = {a: {"id": a, "tags": [], "exifInfo": {"description": ""}, "updatedAt": "2000-01-01T00:00:00Z"} for a in ids}
        self.gone, self.tags, self.gets = set(gone), {}, 0
        self._ids = (f"t{i}" for i in itertools.count())

    def get_asset(self, aid, missing_ok=False):
        self.gets += 1
        if aid in self.gone:
            if missing_ok:
                return None
            raise RuntimeError("400")
        return self.assets[aid]

    def list_tags(self):
        return [{"value": v, "id": i} for v, i in self.tags.items()]

    def upsert_tags(self, values):
        for v in values:
            for k in range(v.count("/") + 1):
                self.tags.setdefault(v.rsplit("/", k)[0], next(self._ids))

    def _value(self, tid):
        return next(v for v, i in self.tags.items() if i == tid)

    def bulk_tag(self, tag_ids, asset_ids):
        for a in asset_ids:
            self.assets[a]["tags"] += [{"value": self._value(t), "id": t} for t in tag_ids]

    def untag_assets(self, tid, asset_ids):
        for a in asset_ids:
            self.assets[a]["tags"] = [t for t in self.assets[a]["tags"] if t["id"] != tid]

    def set_description(self, aid, text):
        self.assets[aid]["exifInfo"]["description"] = text

    def count_assets_with_tag(self, tid):
        return sum(any(t["id"] == tid for t in a["tags"]) for a in self.assets.values())

    def delete_tag(self, tid):
        self.tags = {v: i for v, i in self.tags.items() if i != tid}


def _sync_db(tmp_path, ids):
    import json
    from taxonero import store
    db = store.connect(tmp_path / "s.sqlite")
    for key, name in ((1, "Parus major"), (2, "Cyanistes caeruleus")):
        store.save_taxon(db, key, json.dumps({"scientific_name": name, "rank": "species", "vernacular": {},
                                              "lineage": {"class": "Aves", "family": "Paridae", "genus": name.split()[0]}}))
    for aid in ids:
        db.execute("INSERT INTO asset (asset_id) VALUES (?)", (aid,))
        db.execute("INSERT INTO detection (asset_id, source, status, confirmed_by, taxon_key, taxon_rank, score, created_at) "
                   "VALUES (?, 'auto', 'confirmed', 'auto', 1, 'species', 0.9, 0)", (aid,))
    db.commit()
    return db


def test_sync_survives_deleted_photo_and_is_incremental(tmp_path):
    from taxonero.sync import Syncer
    db = _sync_db(tmp_path, ["a", "b", "gone"])
    im = FakeImmich(["a", "b"], gone=["gone"])
    sy = Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0)
    st = sy.sync_all(full=False)
    assert st.assets == 2 and sy.missing == ["gone"]
    assert all(t["value"] == "Nature/Aves/Paridae/Parus/Parus major" for a in ("a", "b") for t in im.assets[a]["tags"])
    # Nothing changed: the next pass reads no photo (except the missing one, which the worker hides).
    db.execute("UPDATE asset SET missing_at = 1 WHERE asset_id = 'gone'")
    im.gets = 0
    assert Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False).assets == 0 and im.gets == 0
    # A correction: only the photo concerned is read again.
    db.execute("UPDATE detection SET taxon_key = 2 WHERE asset_id = 'a'")
    assert Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False).assets == 1 and im.gets == 2   # read + read again before the description


def test_sync_deletes_tags_that_became_useless(tmp_path):
    from taxonero.sync import Syncer
    db = _sync_db(tmp_path, ["a", "b"])
    im = FakeImmich(["a", "b"])
    Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all()
    im.upsert_tags(["Perso/Vacances"])   # tag de l'utilisateur : intouchable
    db.execute("UPDATE detection SET taxon_key = 2")   # wrong species corrected on all photos
    st = Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False)
    assert st.tags_deleted >= 2   # the species and its genus, now empty
    assert not any("Parus" in v for v in im.tags) and "Perso/Vacances" in im.tags
    assert any("Cyanistes" in v for v in im.tags) and "Nature/Aves/Paridae" in im.tags


def test_analysis_queue_gives_up_and_hides_deleted_photos(tmp_path):
    import httpx
    from taxonero.config import Settings
    from taxonero.worker import MAX_FAILURES, Worker

    class BrokenAnalyzer:
        def analyze(self, *a, **k):
            raise ValueError("image illisible")

    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off")
    w = Worker(s, analyzer=BrokenAnalyzer())

    def thumbnail(aid, size):
        if aid == "gone":
            req = httpx.Request("GET", "http://x")
            raise httpx.HTTPStatusError("400", request=req, response=httpx.Response(
                400, json={"message": "Not found or no asset.read access"}, request=req))
        return b""
    w.client.thumbnail = thumbnail
    w.client.get_asset = lambda aid, missing_ok=False: None if aid == "gone" else {"id": aid}
    for aid in ("broken", "gone"):
        w.db.execute("INSERT INTO asset (asset_id) VALUES (?)", (aid,))
    w.db.commit()
    for _ in range(MAX_FAILURES + 2):
        w.analyze()
    r = {x["asset_id"]: x for x in w.db.execute("SELECT * FROM asset")}
    assert r["broken"]["fail_count"] == MAX_FAILURES and "illisible" in r["broken"]["last_error"]
    assert r["gone"]["missing_at"] is not None and w.pending_analysis() == 0
    assert w.requeue("failed") == 1 and w.pending_analysis() == 1


def test_device_falls_back_to_cpu_instead_of_crashing():
    import pytest
    from taxonero import hardware
    from taxonero.config import Settings
    hardware.resolve.cache_clear()
    import torch
    if torch.cuda.is_available():
        pytest.skip("GPU present")
    assert hardware.resolve("auto")[0] == "cpu" and hardware.resolve("cuda")[0] == "cpu"
    assert hardware.onnx_providers("cpu") == ["CPUExecutionProvider"]
    assert Settings(immich_url="http://x", immich_api_key="k").device == "auto"
    with pytest.raises(ValueError):
        Settings(immich_url="http://x", immich_api_key="k", device="gpu")


def test_gpu_that_crashes_on_first_use_falls_back_to_cpu(monkeypatch):
    """A GPU that says it is available but crashes at the first computation (Iris Xe with PyTorch XPU): CPU, and the
    program's process survives (the test computation runs separately)."""
    from taxonero import hardware
    assert hardware._works("cpu")                       # the test computation itself is right
    monkeypatch.setattr(hardware, "PROBE", "import os; os.abort()")   # abrupt crash of the test process
    monkeypatch.setattr(hardware, "_available", lambda d: d == "xpu")
    hardware.resolve.cache_clear()
    try:
        assert hardware.resolve("auto") == ("cpu", "gpu_broken")
        assert hardware.resolve("xpu") == ("cpu", "gpu_broken")
    finally:
        hardware.resolve.cache_clear()


def test_gpu_failure_log_keeps_the_chip_name(monkeypatch, caplog):
    """rocBLAS names the unsupported chip first, then lists dozens of files: the log keeps both ends (issue 8)."""
    from taxonero import hardware
    monkeypatch.setattr(hardware, "PROBE", "import sys; sys.stderr.write('rocBLAS error: Cannot read TensileLibrary.dat for GPU arch : gfx1103\\n'"
                                           " + 'TensileLibrary_lazy_gfx900.dat\\n' * 60 + 'last line'); sys.exit(1)")
    assert hardware._works("cuda") is False
    assert "gfx1103" in caplog.text and "last line" in caplog.text and len(caplog.text) < 1500


def test_full_precision_on_every_device():
    """Same results on GPU and CPU: no TF32, neither on the PyTorch side nor on the ONNX Runtime side."""
    import torch
    from taxonero import hardware
    torch.backends.cudnn.allow_tf32 = True
    hardware.full_precision()
    assert torch.backends.cudnn.allow_tf32 is False and torch.backends.cuda.matmul.allow_tf32 is False
    assert torch.get_float32_matmul_precision() == "highest"
    assert hardware.ONNX_OPTIONS["CUDAExecutionProvider"] == {"use_tf32": "0"}


def test_device_choice_reloads_models(tmp_path, monkeypatch):
    from taxonero import hardware, worker
    from taxonero.config import Settings, validate_overrides

    class Fake:
        def __init__(self, *a, device="cpu", **k):
            self.device = device

        def detect_one(self, image):
            return []
    monkeypatch.setattr(worker, "Classifier", Fake)
    monkeypatch.setattr(worker, "OpenVocabDetector", Fake)
    monkeypatch.setattr(hardware, "OPEN_SECONDS", {})
    from taxonero import megadetector   # no ONNX: MegaDetector in PyTorch, without download here
    monkeypatch.setattr(megadetector, "weights", lambda *a, **k: tmp_path / "w.pt")
    monkeypatch.setattr(megadetector, "TorchDetector", lambda *a, **k: type("D", (), {"providers": ["PyTorch"]})())
    monkeypatch.setattr(hardware, "resolve", lambda wanted: ("cuda", "gpu_found") if wanted == "auto" else ("cpu", "cpu_chosen"))
    monkeypatch.setattr(hardware, "full_precision", lambda: None)
    monkeypatch.setattr(hardware, "release", lambda d: None)
    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, detector_path=tmp_path / "absent.onnx")
    w = worker.Worker(s)
    assert s.device == "auto" and w.analyzer.classifier.device == "cuda"   # GPU by default
    first = w.analyzer
    assert w.analyzer is first                                             # no useless reload
    assert "cuda" in hardware.OPEN_SECONDS and first.open_mode == "always"  # timed at loading
    hardware.OPEN_SECONDS["cuda"] = 4.4
    assert w.analyzer.open_mode == w.models_info()["open_mode"] == "fallback"
    s.device = validate_overrides(s, {"device": "cpu"})["device"]
    assert w.analyzer is not first and w.analyzer.classifier.device == "cpu"


def test_ui_catalogs_match_french():
    """Each language catalogue: same keys as French, same {x} variables, same HTML tags,
    and the plural forms of the language (CLDR)."""
    import json
    import re
    from pathlib import Path
    root = Path(__file__).parent.parent / "src" / "taxonero" / "static" / "i18n"
    fr = json.loads((root / "fr.json").read_text())
    plural = re.compile(r"_(zero|one|two|few|many|other)$")
    base = lambda cat: {plural.sub("", k) for k in cat}
    forms = {"en": {"one", "other"}, "de": {"one", "other"}, "nl": {"one", "other"}, "sv": {"one", "other"},
             "es": {"one", "many", "other"}, "it": {"one", "many", "other"}, "pt": {"one", "many", "other"},
             "ca": {"one", "many", "other"}, "pl": {"one", "few", "many", "other"}, "ja": {"other"}, "zh": {"other"}}
    fr_plural = {plural.sub("", k) for k in fr if plural.search(k)}
    sig = lambda m: (sorted(set(re.findall(r"\{\w+\}", m))), re.findall(r"</?\w+", m))
    for f in sorted(root.glob("*.json")):
        if f.stem == "fr":
            continue
        cat = json.loads(f.read_text())
        assert base(cat) == base(fr), (f.stem, sorted(base(fr) ^ base(cat))[:10])
        for k in fr_plural:
            have = {plural.search(x).group(1) for x in cat if plural.sub("", x) == k and plural.search(x)}
            assert forms.get(f.stem, {"other"}) <= have, (f.stem, k, have)
        for k, v in cat.items():
            ref = fr.get(k) or fr[plural.sub("", k) + "_other"]
            assert sig(v) == sig(ref), (f.stem, k, v)


def test_species_name_of_malformed_model_labels():
    from taxonero.taxonomy import species_name, unglue
    assert species_name("Turdus", "iliacus") == "Turdus iliacus"
    # Current name stored under an older genus, author after the epithet: GBIF matches neither glued.
    assert species_name("Syrichtus", "Muschampia proto") == "Muschampia proto"
    assert species_name("Elachista", "cana Braun, 1920") == "Elachista cana"
    # Candidates saved before the fix can still be confirmed; a subspecies is left alone.
    assert unglue("Syrichtus Muschampia proto") == "Muschampia proto"
    assert unglue("Muschampia proto proto") == "Muschampia proto proto"
    assert unglue("Turdus iliacus") == "Turdus iliacus"


def test_tidy_name_fixes_all_caps():
    from taxonero.taxonomy import tidy_name
    assert tidy_name("DOGS") == "Dogs"                     # GBIF, famille Canidae
    assert tidy_name("ÉCUREUIL ROUX") == "Écureuil roux"
    assert tidy_name("Old World flycatchers") == "Old World flycatchers"
    assert tidy_name("UK") == "UK"                         # short acronym: left as is
    assert tidy_name(" renard roux ") == "Renard roux"


def test_open_mode_auto_depends_on_hardware():
    from taxonero.hardware import open_mode
    assert open_mode("auto", "cpu") == "fallback"
    assert open_mode("auto", "cuda") == "always"
    assert open_mode("always", "cpu") == "always"


def test_open_mode_auto_is_fallback_on_a_slow_gpu(monkeypatch):
    """Radeon 740M (issue 8): OWLv2 on every photo made the GPU twice as slow as the CPU. A choice made by hand is kept."""
    from taxonero import hardware
    clock, passes = [0.0], []

    def detector(*seconds):
        left = list(seconds)

        def once():
            passes.append(1)
            clock[0] += left.pop(0)
        return once
    monkeypatch.setattr(hardware, "OPEN_SECONDS", {})
    monkeypatch.setattr(hardware.time, "perf_counter", lambda: clock[0])
    hardware.measure_open("cpu", detector())                  # never timed on the CPU
    hardware.measure_open("cuda", detector(30, 4.6, 4.4))
    assert hardware.OPEN_SECONDS == {"cuda": pytest.approx(4.4)}
    assert hardware.open_mode("auto", "cuda") == "fallback" and hardware.open_mode("always", "cuda") == "always"
    hardware.measure_open("cuda", detector())                 # once per run, not at every loading
    hardware.measure_open("mps", detector(30, 0.2))           # slow first pass (kernels), fast card
    assert hardware.open_mode("auto", "mps") == "always" and len(passes) == 5


def test_open_detector_fallback_runs_only_without_animal():
    from PIL import Image
    from taxonero.pipeline import Analyzer

    class Fixed:
        def __init__(self, boxes): self.boxes, self.calls = boxes, 0
        def detect(self, image): self.calls += 1; return list(self.boxes)

    class NoClassifier:
        def classify(self, images): return [[] for _ in images]

    image = Image.new("RGB", (64, 48))
    for md_boxes, expected in (([Box(.1, .1, .3, .3, .9, "animal", None, "md")], 0), ([], 1)):
        ov = Fixed([])
        Analyzer(Fixed(md_boxes), NoClassifier(), None, open_detector=ov, open_mode="fallback").analyze(image)
        assert ov.calls == expected
    ov = Fixed([])
    Analyzer(Fixed([Box(.1, .1, .3, .3, .9, "animal", None, "md")]), NoClassifier(), None, open_detector=ov).analyze(image)
    assert ov.calls == 1                                   # 'always' by default


def test_group_reliability_blocks_weak_groups_until_reviewed():
    import json as _json
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.autoconfirm import GROUP_MIN_REVIEWS, auto_blockers, blocked_groups, group_of
    assert group_of({"kingdom": "Animalia", "phylum": "Chordata", "order": "Perciformes"}) == "pisces"
    assert group_of({"kingdom": "Fungi", "class": "Agaricomycetes"}) == "fungi"
    assert group_of({"class": "Arachnida"}) == "arachnida"
    s = Settings(immich_url="", immich_api_key="")
    db = store.connect(":memory:")
    assert blocked_groups(db, s) == {"arachnida", "pisces"}       # by default: measured weak on the dev set
    spider = {"scientific_name": "Araneus diadematus", "lineage": {"class": "Arachnida", "kingdom": "Animalia"}}
    store.save_taxon(db, 1, _json.dumps(spider))
    db.execute("INSERT INTO asset (asset_id) VALUES ('a')")
    for i in range(GROUP_MIN_REVIEWS):                            # all reviews right: the group is unblocked
        db.execute("INSERT INTO detection (asset_id, x, y, w, h, source, status, confirmed_by, taxon_key, taxon_rank, "
                   "model_key, model_rank, model_conf, created_at) VALUES ('a', 0, 0, 1, 1, 'auto', 'confirmed', 'user', "
                   "1, 'species', 1, 'species', 0.95, 0)")
    assert blocked_groups(db, s) == {"pisces"}
    why = auto_blockers("species", "green", 0.99, "x", 0.0, "animal", 0.85, 0.05, "pisces", {"pisces"})
    assert why == [{"code": "group_unreliable", "group": "pisces"}]


def test_batched_analysis_isolates_a_broken_photo(tmp_path, monkeypatch):
    """On GPU, photos go in batches: an unreadable photo makes the batch fail, which is then retried
    photo by photo; only the unreadable ones are counted as failed."""
    from taxonero import hardware
    from taxonero.config import Settings
    from taxonero.worker import Worker

    class Batching:
        calls = 0

        def analyze(self, data, *a, **k):
            if data == b"broken":
                raise ValueError("image illisible")
            return []

        def analyze_many(self, items, fallback=None, groups=None):
            Batching.calls += 1
            return [self.analyze(*it) for it in items]

    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off")
    w = Worker(s, analyzer=Batching())
    monkeypatch.setattr(hardware, "resolve", lambda wanted: ("cuda", "gpu_found"))   # chemin GPU : lots de 8
    w._device = "cuda"
    w.client.thumbnail = lambda aid, size: b"broken" if aid == "p3" else b"ok"
    for i in range(10):
        w.db.execute("INSERT INTO asset (asset_id, file_name) VALUES (?, ?)", (f"p{i}", f"p{i}.jpg"))
    w.db.commit()
    assert w.analyze() == 10 and Batching.calls == 2               # 8 + 2 (GPU_BATCH by default)
    r = {x["asset_id"]: x for x in w.db.execute("SELECT * FROM asset")}
    assert r["p3"]["fail_count"] == 1 and r["p3"]["analyzed_at"] is None
    assert all(r[f"p{i}"]["analyzed_at"] for i in range(10) if i != 3)
    assert w.progress["done"] == 10
    s.gpu_batch = 4                                                  # adjustable in Settings
    w.db.execute("UPDATE asset SET analyzed_at = NULL, fail_count = 0")
    w.db.commit()
    Batching.calls = 0
    assert w.analyze() == 10 and Batching.calls == 3               # lots de 4 + 4 + 2


def test_higher_ranks_take_gbif_plural_names():
    """Cached higher rank: GBIF names (plural: "Oiseaux") replace Wikidata labels
    (article titles in the singular: "Oiseau"); languages without a GBIF name keep theirs."""
    from taxonero.taxonomy import HIGHER, NAMES_VERSION, Taxonomy
    tx = Taxonomy.__new__(Taxonomy)
    tx._vernacular = lambda key: {"fr": "Oiseaux", "en": "Birds"}
    d = tx.plural_names({"gbif_key": 212, "rank": "class", "vernacular": {"fr": "Oiseau", "br": "Evned"}})
    assert d["vernacular"] == {"fr": "Oiseaux", "en": "Birds", "br": "Evned"} and d["nv"] == NAMES_VERSION
    assert HIGHER("class") and HIGHER("genus") and not HIGHER("species")


def test_raw_paired_with_jpg_is_skipped_and_gets_its_tags(tmp_path):
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.sync import Syncer
    from taxonero.worker import Worker
    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off")
    w = Worker(s)
    t = "2024-05-01T10:00:00"
    for aid, name, taken in (("jpg", "IMG_1.JPG", t + ".000Z"), ("raw", "IMG_1.CR3", t + ".500Z"),
                             ("alone", "IMG_2.NEF", t + ".000Z"), ("other", "IMG_1.ARW", "2024-06-01T10:00:00.000Z")):
        w.db.execute("INSERT INTO asset (asset_id, file_name, taken_at, people) VALUES (?, ?, ?, 0)", (aid, name, taken))
    # RAW analysed before the rule: its pending automatic detection is removed, it leaves the queue.
    w.db.execute("INSERT INTO detection (asset_id, source, status, created_at) VALUES ('raw', 'auto', 'pending', 0)")
    w.db.execute("UPDATE asset SET analyzed_at = 1 WHERE asset_id = 'raw'")
    w.db.commit()
    assert w.apply_skips() == 1
    twins = {r["asset_id"]: r["twin_of"] for r in w.db.execute("SELECT asset_id, twin_of FROM asset")}
    assert twins == {"jpg": None, "raw": "jpg", "alone": None, "other": None}   # RAW alone or from another shot: analysed
    queued = {r["asset_id"] for r in w.db.execute(f"SELECT asset_id FROM asset WHERE {w.queue_sql()[0]}", w.queue_sql()[1])}
    assert queued == {"jpg", "alone", "other"} and w.pending_analysis() == 3
    s.skip_raw_twins = False                    # option disabled: the RAW is analysed too
    assert w.pending_analysis() == 4
    s.skip_raw_twins = True
    # The JPG confirmed: the RAW receives the same tags in Immich.
    import json
    store.save_taxon(w.db, 1, json.dumps({"scientific_name": "Parus major", "rank": "species", "vernacular": {},
                                          "lineage": {"class": "Aves", "family": "Paridae", "genus": "Parus"}}))
    w.db.execute("INSERT INTO detection (asset_id, source, status, taxon_key, taxon_rank, score, created_at) "
                 "VALUES ('jpg', 'auto', 'confirmed', 1, 'species', 0.9, 0)")
    w.db.commit()
    im = FakeImmich(["jpg", "raw", "alone", "other"])
    Syncer(w.db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all()
    tags = {a: [t["value"] for t in im.assets[a]["tags"]] for a in im.assets}
    assert tags["raw"] == tags["jpg"] == ["Nature/Aves/Paridae/Parus/Parus major"] and not tags["alone"]


def test_photos_with_people_are_skipped_unless_disabled(tmp_path):
    from taxonero.config import Settings
    from taxonero.worker import Worker

    class Client:
        """Immich: 'family' has one person (recognised after import), 'bird' none."""
        def iter_assets(self, updated_after=None, size=250, with_exif=True, kind="IMAGE", with_people=False):
            for aid, n in (("family", 1), ("bird", 0)):
                yield {"id": aid, "type": "IMAGE", "people": [{"id": "p"}] * n if with_people else []}

    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off", analyze_videos=False)
    w = Worker(s)
    w.client = Client()
    for aid in ("family", "bird"):
        w.db.execute("INSERT INTO asset (asset_id, kind) VALUES (?, 'IMAGE')", (aid,))   # base d'avant : people inconnu
    w.db.commit()
    assert w.reconcile() is not None   # people unknown: read again right away, without waiting for the next day
    assert w.reconcile() is None       # then only once a day
    assert dict(w.db.execute("SELECT asset_id, people FROM asset").fetchall()) == {"family": 1, "bird": 0}
    w.apply_skips()
    assert w.pending_analysis() == 1
    s.skip_people = False
    assert w.pending_analysis() == 2


def test_geo_skips_near_query_when_region_is_empty(tmp_path):
    from taxonero import store
    from taxonero.taxonomy import Taxonomy
    tx = Taxonomy(store.connect(tmp_path / "t.sqlite"))
    calls = []
    tx.occurrences_near = lambda key, lat, lon, r: calls.append(r) or (0 if key == 1 else 50)
    assert tx.geo(1, 45.0, 5.0) == ("red", 0.02 * 0.5 ** 0.1) and calls == [5.0]
    calls.clear()
    assert tx.geo(2, 45.0, 5.0)[0] == "green" and calls == [5.0, 1.0]


def test_whole_image_only_when_asked():
    from PIL import Image
    from taxonero.pipeline import Analyzer

    class Nothing:
        def detect(self, image): return []

    class Clf:
        def __init__(self): self.seen = 0
        def classify(self, images): self.seen += len(images); return [[] for _ in images]

    clf = Clf()
    an = Analyzer(Nothing(), clf, None)
    an.analyze(Image.new("RGB", (64, 48)), fallback=False)
    assert clf.seen == 0                      # automatic analysis: nothing detected, nothing classified
    an.analyze(Image.new("RGB", (64, 48)))
    assert clf.seen == 1                      # Identify page: the whole image


def test_pending_whole_image_detections_are_dropped(tmp_path):
    from taxonero.config import Settings
    from taxonero.worker import Worker
    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off"))
    w.db.execute("INSERT INTO asset (asset_id, people) VALUES ('a', 0)")
    for det, status in (("image", "pending"), ("image", "confirmed"), ("md", "pending")):
        w.db.execute("INSERT INTO detection (asset_id, detector, source, status, created_at) VALUES ('a', ?, 'auto', ?, 0)",
                     (det, status))
    w.db.commit()
    assert w.apply_skips() == 1
    assert sorted(tuple(r) for r in w.db.execute("SELECT detector, status FROM detection")) == [("image", "confirmed"), ("md", "pending")]


def test_gbif_throttling_does_not_count_as_photo_failure(tmp_path):
    import httpx
    from taxonero.config import Settings
    from taxonero.worker import Unavailable, Worker

    class Throttled:
        def analyze(self, *a, **k):
            req = httpx.Request("GET", "https://api.gbif.org/v1/occurrence/search")
            raise httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))

    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off"), analyzer=Throttled())
    w.client.thumbnail = lambda aid, size: b""
    w.db.execute("INSERT INTO asset (asset_id, people) VALUES ('a', 0)")
    w.db.commit()
    import pytest
    with pytest.raises(Unavailable):
        w.analyze()
    assert w.db.execute("SELECT fail_count FROM asset").fetchone()[0] == 0 and w.pending_analysis() == 1


def _http_error(code, url="http://x/api/assets/a/thumbnail", text="refused"):
    import httpx
    req = httpx.Request("GET", url)
    return httpx.HTTPStatusError(f"{code}", request=req, response=httpx.Response(code, text=text, request=req))


def _image_worker(tmp_path, n, errors):
    """Worker with n photos (p0 the most recent); errors: photo -> error of its image. Every other photo is analysed."""
    from taxonero.config import Settings
    from taxonero.worker import Worker

    class Fake:
        def analyze(self, *a, **k):
            return []

    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off"), analyzer=Fake())

    def thumbnail(aid, size):
        if aid in errors:
            raise errors[aid]
        return b""
    w.client.thumbnail = thumbnail
    w.db.executemany("INSERT INTO asset (asset_id, people, taken_at) VALUES (?, 0, ?)",
                     [(f"p{i}", f"2024-01-{28 - i:02d}T00:00:00") for i in range(n)])
    w.db.commit()
    state = lambda: {r[0]: (r[1], r[2] is not None, r[3] is not None)   # (failures, analysed, hidden)
                     for r in w.db.execute("SELECT asset_id, fail_count, analyzed_at, missing_at FROM asset")}
    return w, state


def test_photo_whose_image_answers_5xx_does_not_block_the_others(tmp_path):
    """Immich answers 500 for one broken photo, the most recent: it was first again at every cycle, and nothing was ever
    analysed. It is counted once per cycle, then given up."""
    errors = {"p0": _http_error(500)}
    w, state = _image_worker(tmp_path, 5, errors)
    w.analyze()
    assert state()["p0"] == (1, False, False)
    assert all(state()[f"p{i}"] == (0, True, False) for i in range(1, 5))
    assert w.analyze() == 0 and state()["p0"][0] == 1      # not again in the same cycle: Immich may be restarting
    for k in (2, 3):
        w.new_cycle()
        w.analyze()
        assert state()["p0"][0] == k
    assert w.pending_analysis() == 0                       # given up, visible in the dashboard


def test_image_outage_suspends_the_analysis_without_counting(tmp_path):
    from taxonero.worker import Unavailable
    errors = {f"p{i}": _http_error(503) for i in range(6)}
    w, state = _image_worker(tmp_path, 8, errors)
    with pytest.raises(Unavailable):
        w.analyze()
    assert all(v == (0, False, False) for v in state().values())
    # At the next cycle these photos come last: a few broken ones side by side do not hold the queue for ever.
    w.new_cycle()
    errors.pop("p5")
    try:
        w.analyze()
    except Unavailable:
        pass
    assert all(state()[p] == (0, True, False) for p in ("p5", "p6", "p7"))
    errors.clear()
    w.new_cycle()
    w.analyze()
    assert all(v == (0, True, False) for v in state().values())


@pytest.mark.parametrize("error", ["429", "network"])
def test_throttling_or_network_cut_suspends_at_once(tmp_path, error):
    import httpx
    from taxonero.worker import Unavailable
    w, state = _image_worker(tmp_path, 3, {"p0": _http_error(429) if error == "429" else httpx.ReadTimeout("cut")})
    with pytest.raises(Unavailable):
        w.analyze()
    assert state()["p0"] == (0, False, False)


@pytest.mark.parametrize("make,outage", [
    (lambda: _http_error(503, "https://api.gbif.org/v1/occurrence/search"), True),
    (lambda: _http_error(403, "https://api.gbif.org/v1/occurrence/search"), True),
    (lambda: __import__("httpx").HTTPError("Wikidata: maxlag"), True),                    # raised by Taxonomy._fetch
    (lambda: _http_error(404, "https://api.gbif.org/v1/species/12", "Not Found"), False),   # an answer, not an outage
])
def test_gbif_errors_never_hide_nor_blame_the_photo(tmp_path, make, outage):
    from taxonero.worker import Unavailable
    w, state = _image_worker(tmp_path, 1, {})

    def analyze(*a, **k):
        raise make()
    w._analyzer.analyze = analyze
    if outage:
        with pytest.raises(Unavailable):
            w.analyze()
        assert state()["p0"] == (0, False, False)
    else:
        w.analyze()
        assert state()["p0"] == (1, False, False)          # counted, but never taken for a photo deleted from Immich


def test_rerank_prefetch_covers_sequential_path():
    """rerank prepares in parallel exactly what the normal path asks next (no extra request),
    and ignores the candidates below MIN_CANDIDATE_SCORE (at least MIN_CANDIDATES kept)."""
    import json as _json
    import threading
    import httpx
    from taxonero import store
    from taxonero.pipeline import Candidate, rerank
    from taxonero.taxonomy import Taxonomy

    keys = {"Vulpes vulpes": 1, "Martes foina": 2, "Meles meles": 3, "Lutra lutra": 4, "Felis catus": 5}
    seen, lock = [], threading.Lock()

    def handler(req):
        with lock:
            seen.append(str(req.url))
        p = req.url.params
        if req.url.path.endswith("/match"):
            k = keys.get(p["name"])
            body = {"matchType": "EXACT", "usageKey": k} if k else {"matchType": "NONE"}
        elif "/species/" in req.url.path:
            k = int(req.url.path.rsplit("/", 1)[1])
            name = next(n for n, v in keys.items() if v == k)
            body = {"canonicalName": name, "rank": "SPECIES", "kingdom": "Animalia", "species": name}
        else:
            body = {"count": 0 if "FOSSIL" in str(req.url) else 50}
        return httpx.Response(200, content=_json.dumps(body).encode())

    tx = Taxonomy(store.connect(":memory:"))
    tx.http, tx.min_interval = httpx.Client(transport=httpx.MockTransport(handler)), 0.0
    drop = lambda c, lat=None, lon=None: False   # like curation.candidate_filter
    drop.fossils = True
    scores = [0.6, 0.2, 0.15, 0.03, 0.005]
    cands = [Candidate(n, s, {"kingdom": "Animalia"}) for n, s in zip(keys, scores)]
    after = []
    tx.prefetch_candidates = (lambda f: lambda *a, **k: (f(*a, **k), after.append(len(seen))))(tx.prefetch_candidates)
    out = rerank(cands, tx, 45.2, 5.7, drop=drop)
    assert {c.name for c in out} == set(list(keys)[:4])          # Felis catus (0.5 %) ignored
    assert len(seen) == after[0], seen[after[0]:]                # nothing more after the prefetch
    assert len(seen) == len(set(seen))                           # no duplicate request


def test_local_backbone(tmp_path):
    """Local GBIF taxonomy built from a mini archive in the GBIF format: same responses as the API
    (synonym -> accepted name, kingdom, record), search by common name, and Taxonomy only asks the network for
    what stays with the API (common names, IUCN)."""
    import zipfile
    import httpx
    from taxonero import store
    from taxonero.backbone import Backbone, build
    from taxonero.taxonomy import Taxonomy

    head = "\t".join(["taxonID", "datasetID", "parentNameUsageID", "acceptedNameUsageID", "originalNameUsageID", "scientificName",
                      "scientificNameAuthorship", "canonicalName", "genericName", "specificEpithet", "infraspecificEpithet",
                      "taxonRank", "nameAccordingTo", "namePublishedIn", "taxonomicStatus", "nomenclaturalStatus", "taxonRemarks",
                      "kingdom", "phylum", "class", "order", "family", "genus"])
    def taxon(key, name, rank, status, accepted="", auth="", kingdom="Animalia", genus="Vulpes", family="Canidae"):
        g, _, e = name.partition(" ")
        return "\t".join([str(key), "", "", str(accepted), "", f"{name} {auth}".strip(), auth, name, g, e, "", rank, "", "",
                          status, "", "", kingdom, "Chordata", "Mammalia", "Carnivora", family, genus])
    rows = [head,
            taxon(5219243, "Vulpes vulpes", "species", "accepted", auth="(Linnaeus, 1758)"),
            taxon(9999001, "Canis vulpes", "species", "synonym", accepted=5219243),
            taxon(5219234, "Vulpes", "genus", "accepted"),
            taxon(7000001, "Morus", "genus", "accepted", kingdom="Plantae", genus="Morus", family="Moraceae"),
            taxon(7000002, "Morus", "genus", "accepted", kingdom="Animalia", genus="Morus", family="Sulidae")]
    vern = ["taxonID\tvernacularName\tlanguage\tcountry\tcountryCode\tsex\tlifeStage\tsource",
            "5219243\tRenard roux\tfr\t\t\t\t\tx", "5219243\tRed Fox\ten\t\t\t\t\tx", "5219243\t狐\tzh\t\t\t\t\tx", "5219243\t \tfr\t\t\t\t\tx"]
    archive = tmp_path / "backbone.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for name, lines in (("Taxon.tsv", rows), ("VernacularName.tsv", vern)):
            z.writestr(name, "\n".join(lines) + "\n")
    path = build(archive, tmp_path / "gbif-backbone.sqlite", "2023-08-28")
    bb = Backbone(path)

    assert bb.match("vulpes VULPES")["usageKey"] == 5219243                       # case ignored
    m = bb.match("Canis vulpes", kingdom="Animalia")
    assert m["usageKey"] == 9999001 and m["acceptedUsageKey"] == 5219243 and m["status"] == "SYNONYM"
    assert bb.match("Morus") is None                                              # homonymes : l'API tranche
    assert bb.match("Morus", kingdom="Plantae")["usageKey"] == 7000001
    assert bb.match("Vulpes", rank="species") is None and bb.match("Inconnu inconnu") is None
    sp = bb.species(5219243)
    assert sp["canonicalName"] == "Vulpes vulpes" and sp["authorship"] == "(Linnaeus, 1758)" and sp["species"] == "Vulpes vulpes"
    assert sp["family"] == "Canidae" and sp["rank"] == "SPECIES"
    assert [h["gbif_key"] for h in bb.search("renard")] == [5219243] and bb.search("renard")[0]["common"] == "Renard roux"
    assert [h["gbif_key"] for h in bb.search("狐", "zh")] == [5219243] and bb.search("R") == []   # one character
    assert bb.search("Vulp")[0]["gbif_key"] == 5219243                           # species before genus

    asked = []
    def api(req):
        asked.append(req.url.path)
        body = {"results": [{"vernacularName": "Renard roux", "language": "fra"}]} if "vernacular" in req.url.path else {"category": "LEAST_CONCERN"}
        return httpx.Response(200, json=body)
    tx = Taxonomy(store.connect(":memory:"), backbone=path)
    tx.http = httpx.Client(transport=httpx.MockTransport(api))
    tx._wikidata = lambda t: None
    t = tx.match("Canis vulpes", kingdom="Animalia")
    assert t.gbif_key == 5219243 and t.scientific_name == "Vulpes vulpes" and t.lineage["genus"] == "Vulpes"
    assert t.vernacular["fr"] == "Renard roux" and t.iucn == "LEAST_CONCERN"
    assert sorted(asked) == ["/v1/species/5219243/iucnRedListCategory", "/v1/species/5219243/vernacularNames"]   # ni match ni fiche
    assert tx.match("Vulpes vulpes", enrich=False).gbif_key == 5219243 and len(asked) == 2


def test_detect_groups_filter_boxes_and_results():
    """Searched groups: MegaDetector skipped without animals, OWLv2 boxes of unticked groups ignored,
    subject identified in an unticked group dropped before the GBIF check (taxonomy None here)."""
    from PIL import Image
    from taxonero.pipeline import Analyzer, Candidate

    class Fixed:
        def __init__(self, boxes): self.boxes, self.calls = boxes, 0
        def detect(self, image): self.calls += 1; return list(self.boxes)

    class Clf:   # each crop: a fox, except the plant boxes (a flower)
        def classify(self, images):
            return [[Candidate("Vulpes vulpes", .9, {"kingdom": "Animalia"})] if im.size[0] < 40 else
                    [Candidate("Bellis perennis", .9, {"kingdom": "Plantae"})] for im in images]

    image = Image.new("RGB", (200, 100))
    md = Fixed([Box(.0, .0, .15, .3, .9, "animal", None, "md")])
    ov = Fixed([Box(.5, .5, .4, .4, .8, "plant", "Plantae", "owl"), Box(.3, .0, .1, .2, .7, "animal", "Animalia", "owl")])
    an = Analyzer(md, Clf(), None, open_detector=ov)
    labels = lambda res: sorted(r.decision.candidates[0].name for r in res)
    assert labels(an.analyze(image)) == ["Bellis perennis", "Vulpes vulpes", "Vulpes vulpes"]
    assert labels(an.analyze(image, groups=frozenset({"animal"}))) == ["Vulpes vulpes", "Vulpes vulpes"]
    md.calls = 0
    assert labels(an.analyze(image, groups=frozenset({"plant"}))) == ["Bellis perennis"] and md.calls == 0
    # MegaDetector box recognised as a plant, plants not searched: dropped
    md2 = Fixed([Box(.5, .5, .4, .4, .95, "animal", None, "md")])
    assert Analyzer(md2, Clf(), None).analyze(image, groups=frozenset({"animal"})) == []


def test_microbe_group_same_in_python_and_sql_and_off_by_default(tmp_path):
    """Bacteria and microscopic protists: a separate group, not searched by default; brown algae and slime moulds
    stay with plants. The SQL rule (detections in the database) follows the Python rule (analysis)."""
    import json
    from taxonero.config import Settings
    from taxonero.curation import DETECTION_GROUP, drop_unwanted
    from taxonero.pipeline import group_of_lineage
    from taxonero.worker import Worker
    cases = [({"kingdom": "Bacteria", "phylum": "Spirochaetota"}, "microbe"), ({"kingdom": "Archaea"}, "microbe"),
             ({"kingdom": "Viruses"}, "microbe"), ({"kingdom": "Chromista", "phylum": "Myzozoa"}, "microbe"),
             ({"kingdom": "Chromista", "phylum": "Foraminifera"}, "microbe"), ({"kingdom": "Protozoa"}, "microbe"),
             ({"kingdom": "Chromista", "phylum": "Ochrophyta"}, "plant"), ({"kingdom": "Protozoa", "phylum": "Mycetozoa"}, "plant"),
             ({"kingdom": "Plantae"}, "plant"), ({"kingdom": "Archaeplastida"}, "plant"),
             ({"kingdom": "Fungi"}, "fungus"), ({"kingdom": "Metazoa"}, "animal")]
    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off")
    assert "microbe" not in s.groups
    w = Worker(s)
    w.db.execute("INSERT INTO asset (asset_id, people) VALUES ('a', 0)")
    for lineage, group in cases:
        assert group_of_lineage(lineage) == group
        w.db.execute("INSERT INTO detection (asset_id, source, status, candidates, box_label, created_at) "
                     "VALUES ('a', 'auto', 'pending', ?, 'plant', 0)", (json.dumps([{"lineage": lineage}]),))
    sql = [r[0] for r in w.db.execute(f"SELECT {DETECTION_GROUP} FROM detection ORDER BY id")]
    assert sql == [g for _, g in cases]
    assert drop_unwanted(w.db, s) == sum(g == "microbe" for _, g in cases)
    assert w.db.execute("SELECT count(*) FROM detection").fetchone()[0] == sum(g != "microbe" for _, g in cases)


def test_microbes_not_kept_by_default_analysis():
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.pipeline import Analyzer, Candidate

    class Clf:
        def classify(self, images):
            return [[Candidate("Bacillus subtilis", .9, {"kingdom": "Bacteria", "phylum": "Firmicutes"})] for _ in images]

    image = Image.new("RGB", (200, 100))
    an = Analyzer(None, Clf(), None)
    default = Settings(immich_url="http://x", immich_api_key="k").groups
    assert an.analyze(image, fallback=True, groups=default) == []
    assert len(an.analyze(image, fallback=True, groups=default | {"microbe"})) == 1


def test_detect_groups_setting_and_manual_mode(tmp_path):
    import pytest as _pytest
    from taxonero.config import Settings, validate_overrides
    from taxonero.curation import drop_unwanted
    from taxonero.worker import Worker
    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off")
    assert validate_overrides(s, {"detect_groups": "fungus, animal"}) == {"detect_groups": "animal,fungus"}
    for bad in ("", "animal,bird"):
        with _pytest.raises(ValueError):
            validate_overrides(s, {"detect_groups": bad})
    w = Worker(s)
    w.db.execute("INSERT INTO asset (asset_id, people) VALUES ('a', 0)")
    rows = [("auto", "pending", '[{"lineage": {"kingdom": "Plantae"}}]', "plant"),
            ("auto", "pending", '[{"lineage": {"kingdom": "Animalia"}}]', "animal"),
            ("auto", "pending", None, "fungus"),
            ("auto", "confirmed", '[{"lineage": {"kingdom": "Plantae"}}]', "plant"),
            ("manual", "pending", '[{"lineage": {"kingdom": "Plantae"}}]', "plant")]
    w.db.executemany("INSERT INTO detection (asset_id, source, status, candidates, box_label, created_at) VALUES ('a', ?, ?, ?, ?, 0)", rows)
    left = lambda: sorted((r[0], r[1], r[2]) for r in w.db.execute("SELECT source, status, box_label FROM detection"))
    s.detect_groups = "animal"
    assert drop_unwanted(w.db, s) == 2                                  # plant and fungus awaiting review
    assert left() == [("auto", "confirmed", "plant"), ("auto", "pending", "animal"), ("manual", "pending", "plant")]
    s.detection = "manual"
    assert drop_unwanted(w.db, s) == 1 and w.pending_analysis() == 0    # plus d'analyse automatique
    assert left() == [("auto", "confirmed", "plant"), ("manual", "pending", "plant")]


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_local_folder_source_end_to_end(tmp_path, gps_photo):
    """"Local folder" source: photos read (date, GPS), thumbnails, then tags and description written in an
    XMP file next to the photo, and removed when the detection is rejected. The photo is never modified."""
    import json
    import shutil
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.pipeline import Analysis, Box, Candidate, Decision
    from taxonero.worker import Worker

    src = gps_photo                                        # GPS west of Greenwich: negative longitude
    root = tmp_path / "photos"
    (root / "2024" / "sortie").mkdir(parents=True)
    shutil.copy(src, root / "2024" / "sortie" / "busard.jpg")
    (root / "@eaDir").mkdir()
    shutil.copy(src, root / "@eaDir" / "ignore.jpg")       # Synology technical folder: ignored
    before = (root / "2024" / "sortie" / "busard.jpg").read_bytes()
    import os, time as _time
    old = _time.time() - 3600   # photo changed an hour ago (otherwise left alone for 10 min, as with Immich)
    os.utime(root / "2024" / "sortie" / "busard.jpg", (old, old))

    class Fake:
        def analyze(self, data, lat=None, lon=None, original=None, fallback=None, groups=None):
            c = Candidate("Circus hudsonius", .9, {"kingdom": "Animalia"}, 1, "Circus hudsonius", posterior=.9, prior=.9)
            return [Analysis(Box(.1, .1, .5, .5, .9, "animal"), Decision(1, "Circus hudsonius", "species", .9, .8, "green", [c]))]

    s = Settings(source="local", photos_dir=root, data_dir=tmp_path / "data", dry_run=False, auto_confirm="off", gbif_local=False)
    s.data_dir.mkdir()
    w = Worker(s, analyzer=Fake())
    assert w.configured and w.check()
    assert w.scan() == 1
    a = dict(w.db.execute("SELECT * FROM asset").fetchone())
    assert a["file_name"] == "busard.jpg" and abs(a["lon"] + 5.0918) < 1e-3 and a["taken_at"].startswith("20")
    aid = a["asset_id"]
    assert w.scan() == 0                                   # nothing changed: nothing read again
    thumb = w.client.thumbnail(aid, "thumbnail")
    from PIL import Image
    import io as _io
    assert min(Image.open(_io.BytesIO(thumb)).size) == 250

    store.save_taxon(w.db, 1, json.dumps({"scientific_name": "Circus hudsonius", "rank": "species", "vernacular": {"fr": "Busard d'Amérique"},
                                          "lineage": {"class": "Aves", "family": "Accipitridae", "genus": "Circus"}, "v": 99}))
    w.db.commit()
    assert w.analyze() == 1
    w.db.execute("UPDATE detection SET status = 'confirmed', confirmed_by = 'user'")
    w.db.commit()
    w.sync()
    side = root / "2024" / "sortie" / "busard.jpg.xmp"
    got = w.client.get_asset(aid)
    assert side.exists() and [t["value"] for t in got["tags"]] == ["Nature/Aves/Accipitridae/Circus/Busard d'Amérique (Circus hudsonius)"]
    assert "Busard d'Amérique" in got["exifInfo"]["description"]
    assert (root / "2024" / "sortie" / "busard.jpg").read_bytes() == before   # photo untouched
    w.db.execute("UPDATE detection SET status = 'rejected'")
    w.db.commit()
    w.sync()
    got = w.client.get_asset(aid)
    assert got["tags"] == [] and "Busard" not in got["exifInfo"]["description"]
    shutil.copy(src, root / "autre.jpg")
    (root / "2024" / "sortie" / "busard.jpg").unlink()
    w.reconcile(force=True)
    assert w.db.execute("SELECT missing_at FROM asset WHERE asset_id = ?", (aid,)).fetchone()[0] is not None   # deleted: hidden
    w.client.close()


def _keyword_source(tmp_path, *photos):
    """Folder source with these photos (name of the photo -> keywords already in its XMP file), and its reader."""
    from taxonero.sources.exiftool import ExifTool
    from taxonero.sources.local import LocalFolder
    from PIL import Image
    root = tmp_path / "photos"
    root.mkdir()
    et = ExifTool()
    for name in photos:
        Image.new("RGB", (32, 24)).save(root / name)
    (tmp_path / "data").mkdir()
    src = LocalFolder(root, tmp_path / "data", dry_run=False)
    list(src.iter_assets())

    def keywords(name="a.jpg"):
        got = (et.read([str(root / f"{name}.xmp")], ["XMP-dc:Subject", "XMP-lr:HierarchicalSubject"]) or [{}])[0]
        return [[v] if isinstance(v, str) else v for v in (got.get("Subject") or [], got.get("HierarchicalSubject") or [])]
    return src, et, root, keywords


TIT = "Nature/Aves/Paridae/Parus major"


def test_keywords_of_the_user_survive_tag_and_untag(tmp_path):
    """A keyword already in the XMP file is the user's: setting then removing the tag leaves the file as it was, even
    when Taxonero writes several times (repair, daily check)."""
    src, et, root, keywords = _keyword_source(tmp_path, "a.jpg", "b.jpg")
    side, aid = root / "a.jpg.xmp", src.asset_id("a.jpg")
    et.write(str(side), ["-XMP-dc:Subject=Parus major", "-XMP-dc:Subject=jardin", "-XMP-lr:HierarchicalSubject=Lieux|jardin"])
    before = keywords()
    assert before == [["Parus major", "jardin"], ["Lieux|jardin"]]
    src.bulk_tag([TIT], [aid])
    assert keywords() == [["Parus major", "jardin"], ["Lieux|jardin", "Nature|Aves|Paridae|Parus major"]]
    src.bulk_tag([TIT], [aid])                             # written again: still the user's keyword
    src.untag_assets(TIT, [aid])
    assert keywords() == before
    # no keyword before: Taxonero's own, written twice, does not pass for one of the user
    other = src.asset_id("b.jpg")
    src.bulk_tag([TIT], [other])
    src.bulk_tag([TIT], [other])
    assert keywords("b.jpg") == [["Parus major"], ["Nature|Aves|Paridae|Parus major"]]
    src.untag_assets(TIT, [other])
    assert keywords("b.jpg") == [[], []]
    src.close()
    et.close()


def test_keyword_shared_by_two_tags_stays_until_the_last_one(tmp_path):
    """Tag root changed: the new tag has the same last level as the old one, whose removal must not take it away."""
    src, et, _, keywords = _keyword_source(tmp_path, "a.jpg")
    aid, renamed = src.asset_id("a.jpg"), TIT.replace("Nature", "Animals")
    src.bulk_tag([TIT], [aid])
    src.bulk_tag([renamed], [aid])
    src.untag_assets(TIT, [aid])
    assert keywords() == [["Parus major"], ["Animals|Aves|Paridae|Parus major"]]
    src.untag_assets(renamed, [aid])                       # was Taxonero's from the start
    assert keywords() == [[], []]
    src.close()
    et.close()


def test_slow_keyword_reading_does_not_hold_back_the_other_photos(tmp_path):
    """Drive slow to answer while a tag is set: the dashboard can still look up another photo."""
    import threading
    src, et, root, keywords = _keyword_source(tmp_path, "a.jpg", "b.jpg")
    et.write(str(root / "a.jpg.xmp"), ["-XMP-dc:Subject=jardin"])
    real, reading, go = src.et.read, threading.Event(), threading.Event()

    def slow(*a, **k):
        reading.set()
        go.wait(10)
        return real(*a, **k)
    src.et.read = slow
    tagging = threading.Thread(target=src.bulk_tag, args=([TIT], [src.asset_id("a.jpg")]))
    tagging.start()
    assert reading.wait(10)
    other = threading.Thread(target=src.get_asset, args=(src.asset_id("b.jpg"),))
    other.start()
    other.join(2)
    waited = other.is_alive()
    go.set()
    tagging.join(10), other.join(10)
    assert not waited and keywords() == [["jardin", "Parus major"], ["Nature|Aves|Paridae|Parus major"]]
    src.close()
    et.close()


def test_file_left_by_an_interrupted_write_does_not_block_the_next_ones(tmp_path):
    """ExifTool killed halfway (no answer, power cut) leaves its temporary file, and refuses to write as long as it is
    there. An old one is removed; a recent one may belong to a write in progress."""
    import os
    from taxonero.sources.exiftool import ExifToolError
    src, et, root, keywords = _keyword_source(tmp_path, "a.jpg")
    left = root / "a.jpg.xmp_exiftool_tmp"
    left.write_text("cut")
    et.write(str(root / "a.jpg.xmp"), ["-XMP-dc:Subject=jardin"])   # new file: no temporary file
    with pytest.raises(ExifToolError):
        src.bulk_tag([TIT], [src.asset_id("a.jpg")])
    assert left.exists()
    os.utime(left, (1, 1))
    src.untag_assets(TIT, [src.asset_id("a.jpg")])
    src.bulk_tag([TIT], [src.asset_id("a.jpg")])
    assert keywords() == [["jardin", "Parus major"], ["Nature|Aves|Paridae|Parus major"]] and not left.exists()
    src.close()
    et.close()


def test_keywords_written_before_their_origin_was_recorded(tmp_path):
    """Database of 0.5.6: nothing says whether "Parus major" was there before the tag. It is removed as before, while a
    tag set from now on respects the keywords found."""
    import sqlite3
    src, et, root, keywords = _keyword_source(tmp_path, "a.jpg")
    aid = src.asset_id("a.jpg")
    src.close()
    db = sqlite3.connect(tmp_path / "data" / "local-source.sqlite")
    db.execute("DROP TABLE IF EXISTS user_keyword")        # as 0.5.6 leaves it
    db.execute("INSERT INTO tag_asset VALUES (?, ?)", (TIT, aid))
    db.commit()
    db.close()
    et.write(str(root / "a.jpg.xmp"), ["-XMP-dc:Subject=Parus major", "-XMP-dc:Subject=Turdus merula",
                                       "-XMP-lr:HierarchicalSubject=Nature|Aves|Paridae|Parus major"])
    from taxonero.sources.local import LocalFolder
    src = LocalFolder(root, tmp_path / "data", dry_run=False)
    blackbird = "Nature/Aves/Turdidae/Turdus merula"
    src.bulk_tag([TIT, blackbird], [aid])
    src.untag_assets(TIT, [aid])
    src.untag_assets(blackbird, [aid])
    assert keywords() == [["Turdus merula"], []]
    src.close()
    et.close()


def _darktable_library(path, images):
    """library.db reduced to the tables read (film_rolls, images): [(folder, file, version)]."""
    import sqlite3
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE film_rolls (id INTEGER PRIMARY KEY, access_timestamp INTEGER, folder VARCHAR(1024) NOT NULL);"
                     "CREATE TABLE images (id INTEGER PRIMARY KEY AUTOINCREMENT, film_id INTEGER, filename VARCHAR, version INTEGER);")
    for folder, name, version in images:
        film = (db.execute("SELECT id FROM film_rolls WHERE folder = ?", (str(folder),)).fetchone()
                or [db.execute("INSERT INTO film_rolls (folder) VALUES (?)", (str(folder),)).lastrowid])[0]
        db.execute("INSERT INTO images (film_id, filename, version) VALUES (?, ?, ?)", (film, name, version))
    db.commit()
    db.close()


def _lightroom_catalog(path, images):
    """.lrcat catalog reduced to the tables read: [(root, subfolder, name, extension)], one row per image
    (a virtual copy repeats the same file)."""
    import sqlite3
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE AgLibraryRootFolder (id_local INTEGER PRIMARY KEY, absolutePath UNIQUE NOT NULL DEFAULT '');"
                     "CREATE TABLE AgLibraryFolder (id_local INTEGER PRIMARY KEY, pathFromRoot NOT NULL DEFAULT '', rootFolder INTEGER NOT NULL DEFAULT 0);"
                     "CREATE TABLE AgLibraryFile (id_local INTEGER PRIMARY KEY, baseName NOT NULL DEFAULT '', extension NOT NULL DEFAULT '', folder INTEGER NOT NULL DEFAULT 0);"
                     "CREATE TABLE Adobe_images (id_local INTEGER PRIMARY KEY, rootFile INTEGER NOT NULL DEFAULT 0, masterImage INTEGER);")
    for root, sub, base, ext in images:
        r = db.execute("INSERT OR IGNORE INTO AgLibraryRootFolder (absolutePath) VALUES (?)", (root,)) and \
            db.execute("SELECT id_local FROM AgLibraryRootFolder WHERE absolutePath = ?", (root,)).fetchone()[0]
        f = (db.execute("SELECT id_local FROM AgLibraryFolder WHERE pathFromRoot = ? AND rootFolder = ?", (sub, r)).fetchone()
             or [db.execute("INSERT INTO AgLibraryFolder (pathFromRoot, rootFolder) VALUES (?, ?)", (sub, r)).lastrowid])[0]
        i = (db.execute("SELECT id_local FROM AgLibraryFile WHERE baseName = ? AND extension = ? AND folder = ?", (base, ext, f)).fetchone()
             or [db.execute("INSERT INTO AgLibraryFile (baseName, extension, folder) VALUES (?, ?, ?)", (base, ext, f)).lastrowid])[0]
        db.execute("INSERT INTO Adobe_images (rootFile) VALUES (?)", (i,))
    db.commit()
    db.close()


def _tag_roundtrip(src, file_name):
    """Set then remove a tag on the photo file_name of the source; return the sidecars written."""
    before = {p: p.read_bytes() for _, p in src._files() if p.exists()}
    assets = {a["originalFileName"]: a for a in src.iter_assets()}
    aid = assets[file_name]["id"]
    tag = "Nature/Aves/Accipitridae/Busard Saint-Martin (Circus cyaneus)"
    src.bulk_tag([tag], [aid])
    got = src.get_asset(aid)
    assert [t["value"] for t in got["tags"]] == [tag]
    written = sorted(p for p in src._sidecars(src._path(aid)) if p.exists())
    keywords = src.et.read([str(p) for p in written], ["XMP-dc:Subject"])
    assert all(k["Subject"] in ("Busard Saint-Martin (Circus cyaneus)", ["Busard Saint-Martin (Circus cyaneus)"]) for k in keywords)
    src.untag_assets(tag, [aid])
    assert src.get_asset(aid)["tags"] == []
    assert all(p.read_bytes() == b for p, b in before.items())   # photos untouched
    return [p.name for p in written]


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_darktable_source(tmp_path, gps_photo):
    """darktable: photos of library.db (database never modified), sidecars photo.jpg.xmp and photo_01.jpg.xmp of a
    duplicate, darktablerc settings checked."""
    import shutil
    from taxonero.sources.darktable import Darktable
    src_photo = gps_photo
    photos = tmp_path / "photos"
    photos.mkdir()
    shutil.copy(src_photo, photos / "busard.jpg")
    shutil.copy(src_photo, photos / "autre.jpg")   # in the folder, not in the library: ignored
    conf = tmp_path / "darktable"
    conf.mkdir()
    _darktable_library(conf / "library.db", [(photos, "busard.jpg", 0), (photos, "busard.jpg", 1), (tmp_path / "parti", "x.jpg", 0)])
    library = (conf / "library.db").read_bytes()
    (conf / "darktablerc").write_text("write_sidecar_files=on import\nrun_crawler_on_start=false\n")
    (tmp_path / "data").mkdir()
    src = Darktable(conf / "library.db", tmp_path / "data", dry_run=False)
    assert src.check() and any("look for updated XMP" in w for w in src.warnings)
    (conf / "darktablerc").write_text("write_sidecar_files=on import\nrun_crawler_on_start=true\n")
    assert src.check() and src.warnings == []
    assert [a["originalFileName"] for a in src.iter_assets()] == ["busard.jpg"]   # missing file: ignored
    assert _tag_roundtrip(src, "busard.jpg") == ["busard.jpg.xmp", "busard_01.jpg.xmp"]
    assert (conf / "library.db").read_bytes() == library
    src.close()
    assert not Darktable(tmp_path / "absent.db", tmp_path / "data").check()


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_lightroom_source(tmp_path, gps_photo):
    """Lightroom Classic: photos of the catalog (virtual copy counted once), photo.xmp next to a RAW,
    photo.jpg.xmp for a JPEG (reported: Lightroom does not read it), catalog locked by an open Lightroom."""
    import shutil
    import sqlite3
    from taxonero.sources.lightroom import CatalogLocked, Lightroom
    src_photo = gps_photo
    photos = tmp_path / "Photos"
    (photos / "2024").mkdir(parents=True)
    shutil.copy(src_photo, photos / "2024" / "busard.nef")   # JPEG named .nef: ExifTool reads its content
    shutil.copy(src_photo, photos / "2024" / "busard.jpg")
    catalog = tmp_path / "Lightroom Catalog.lrcat"
    root = photos.as_posix() + "/"
    _lightroom_catalog(catalog, [(root, "2024/", "busard", "nef"), (root, "2024/", "busard", "nef"), (root, "2024/", "busard", "jpg")])
    (tmp_path / "data").mkdir()
    src = Lightroom(catalog, tmp_path / "data", dry_run=False)
    assert src.check() and src.warnings == ["1 JPEG, TIFF, HEIC or DNG photo(s): Lightroom reads their keywords in the "
                                            "file itself, never modified here; only RAW files receive them in Lightroom"]
    assert sorted(a["originalFileName"] for a in src.iter_assets()) == ["busard.jpg", "busard.nef"]
    assert _tag_roundtrip(src, "busard.nef") == ["busard.xmp"]
    assert _tag_roundtrip(src, "busard.jpg") == ["busard.jpg.xmp"]
    lock = sqlite3.connect(catalog)   # Lightroom open: catalog locked for exclusive writing
    lock.execute("PRAGMA locking_mode = EXCLUSIVE")
    lock.execute("BEGIN EXCLUSIVE")
    with pytest.raises(CatalogLocked):
        list(src.iter_assets())
    assert src.check() and "close Lightroom" in src.warnings[0]
    lock.close()
    src.close()


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_rawtherapee_and_rapidraw_sources(tmp_path, gps_photo):
    """RawTherapee: sidecar name and XMP sync read in its options file. RapidRAW: photo.xmp (or
    existing photo.XMP), sync read in settings.json."""
    import json
    import shutil
    from taxonero.sources.rapidraw import RapidRaw
    from taxonero.sources.rawtherapee import RawTherapee
    src_photo = gps_photo
    photos = tmp_path / "photos"
    photos.mkdir()
    shutil.copy(src_photo, photos / "busard.jpg")
    (tmp_path / "data").mkdir()
    options = tmp_path / "options"
    options.write_text("[General]\nVersion=5.13\n\n[Metadata]\nXMPSidecarStyle=ext\nXMPSynchronization=none\n")
    rt = RawTherapee(photos, tmp_path / "data", dry_run=False, options=options)
    assert rt.check() and any("XMP sidecar synchronization" in w for w in rt.warnings)
    assert _tag_roundtrip(rt, "busard.jpg") == ["busard.jpg.xmp"]
    options.write_text("[Metadata]\nXMPSidecarStyle=std\nXMPSynchronization=read\n")
    assert rt.check() and rt.warnings == []
    assert _tag_roundtrip(rt, "busard.jpg") == ["busard.xmp"]
    rt.close()

    for side in photos.glob("*.xmp"):
        side.unlink()
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"enableXmpSync": False}))
    rr = RapidRaw(photos, tmp_path / "data", dry_run=False, settings=settings)
    assert rr.check() and any("XMP sync" in w for w in rr.warnings)
    settings.write_text(json.dumps({"enableXmpSync": True}))
    assert rr.check() and rr.warnings == []
    assert _tag_roundtrip(rr, "busard.jpg") == ["busard.xmp"]
    (photos / "busard.xmp").rename(photos / "busard.XMP")
    assert _tag_roundtrip(rr, "busard.jpg") == ["busard.XMP"]
    rr.close()


def test_sources_by_edition():
    """Photo applications: on the desktop only; Lightroom Classic on Windows and macOS (on Linux: its
    catalog paths could not be opened)."""
    import sys
    from taxonero.sources import available
    srv = {o["id"]: o for o in available("server")}
    assert [k for k, o in srv.items() if o["available"]] == ["immich", "local"]
    desk = {o["id"]: o for o in available("desktop")}
    assert desk["darktable"]["available"] and desk["rawtherapee"]["available"] and desk["rapidraw"]["available"]
    assert desk["lightroom"]["available"] == (sys.platform in ("win32", "darwin"))


def test_manual_location_reranks_pending_and_survives_rescan(tmp_path):
    """Place entered by hand: kept as long as the source has no GPS (a real GPS replaces it), and the detections
    awaiting review are reclassified with this place from the saved model scores."""
    import json
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.curation import relocate
    from taxonero.worker import Worker

    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off", gbif_local=False)
    w = Worker(s)
    store.upsert_asset(w.db, {"id": "a", "checksum": "c", "exifInfo": {}})
    w.db.execute("UPDATE asset SET lat = 45.2, lon = 5.7, geo_user = 1 WHERE asset_id = 'a'")
    store.upsert_asset(w.db, {"id": "a", "checksum": "c", "exifInfo": {"city": "x"}})        # rescan without GPS: kept
    assert tuple(w.db.execute("SELECT lat, lon, geo_user FROM asset").fetchone()) == (45.2, 5.7, 1)
    store.upsert_asset(w.db, {"id": "a", "checksum": "c", "exifInfo": {"latitude": 48.0, "longitude": 2.0}})
    assert tuple(w.db.execute("SELECT lat, lon, geo_user FROM asset").fetchone()) == (48.0, 2.0, None)   # vrai GPS

    # Reclassification: the model hesitates (red fox 0.5, swift fox 0.5); only the red one is present near the point.
    seen = []
    class Tx:
        def match(self, name, kingdom=None, enrich=True, rank=None):
            from taxonero.taxonomy import Taxon
            return Taxon(1 if "vulpes" in name else 2, name, "species", {"kingdom": "Animalia", "genus": "Vulpes"})
        def geo(self, key, lat, lon):
            seen.append((lat, lon))
            return ("green", 1.0) if key == 1 else ("red", 0.02)
        def prefetch_candidates(self, *a, **k): pass
        def fossil_only(self, key, lat=None, lon=None): return False
    cands = [{"name": n, "gbif_key": k, "p": .5, "p0": .5, "model_score": .5, "plausibility": "unknown",
              "lineage": {"kingdom": "Animalia"}} for n, k in (("Vulpes velox", 2), ("Vulpes vulpes", 1))]
    w.db.execute("INSERT INTO detection (asset_id, source, status, candidates, candidates_out, created_at) "
                 "VALUES ('a', 'auto', 'pending', ?, '[]', 0)", (json.dumps(cands),))
    w.db.execute("INSERT INTO detection (asset_id, source, status, taxon_key, candidates, created_at) "
                 "VALUES ('a', 'auto', 'confirmed', 2, ?, 0)", (json.dumps(cands),))
    store.save_taxon(w.db, 1, json.dumps({"scientific_name": "Vulpes vulpes", "rank": "species", "lineage": {}, "v": 99}))
    w.db.commit()
    assert relocate(w.db, Tx(), s, ["a"]) == 1                                  # the confirmed one does not move
    d = w.db.execute("SELECT taxon_key, plausibility FROM detection WHERE status = 'pending'").fetchone()
    assert tuple(d) == (1, "green") and seen and seen[0] == (48.0, 2.0)
    assert w.db.execute("SELECT taxon_key FROM detection WHERE status = 'confirmed'").fetchone()[0] == 2


def test_pipelined_analysis_overlaps_models_and_saving(tmp_path):
    """Pipelined path (infer_many in the "gpu" thread, decide_many and saving in the main thread):
    all photos analysed, an unreadable photo dropped without blocking the others, models never called
    from the main thread, time per stage recorded."""
    import io as _io
    import threading
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.pipeline import Analyzer, Candidate
    from taxonero.worker import Worker

    threads = set()
    class Det:
        providers = ["CPUExecutionProvider"]
        def detect(self, image):
            threads.add(threading.current_thread().name)
            return [Box(.1, .1, .5, .5, .95, "animal", None, "md")]
    class Clf:
        def classify(self, images):
            threads.add(threading.current_thread().name)
            return [[Candidate("Vulpes vulpes", .9, {"kingdom": "Animalia"})] for _ in images]
    def jpeg():
        b = _io.BytesIO(); Image.new("RGB", (300, 200), (90, 120, 60)).save(b, "JPEG"); return b.getvalue()
    class Client:
        def thumbnail(self, aid, size="preview"):
            if aid == "p3":
                raise ValueError("image illisible")
            return jpeg()

    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off", gbif_local=False,
                 open_detector=False)
    w = Worker(s, analyzer=Analyzer(Det(), Clf(), None))
    w.client = Client()
    for i in range(6):
        w.db.execute("INSERT INTO asset (asset_id, file_name, taken_at, kind, people) VALUES (?, ?, ?, 'IMAGE', 0)",
                     (f"p{i}", f"p{i}.jpg", f"2024-01-0{i + 1}"))
    w.db.commit()
    assert w.analyze() == 6
    done = {r[0] for r in w.db.execute("SELECT asset_id FROM asset WHERE analyzed_at IS NOT NULL")}
    assert done == {"p0", "p1", "p2", "p4", "p5"}
    assert w.db.execute("SELECT fail_count FROM asset WHERE asset_id = 'p3'").fetchone()[0] == 1
    assert w.db.execute("SELECT count(*) FROM detection").fetchone()[0] == 5
    assert threads and all(t.startswith("gpu") for t in threads)          # models: "gpu" thread only
    stages = w.models_info()["stages"]
    assert {"download", "decode", "megadetector", "bioclip", "geo", "save"} <= stages.keys()


def test_desktop_edition_session_and_source(tmp_path):
    """Desktop edition: no password, but one token per launch (cookie set by /?t=…), local host
    only; source and writing adjustable from the dashboard, paths checked. Server edition unchanged."""
    from fastapi.testclient import TestClient
    from taxonero.config import Settings
    from taxonero.desktop import prepare
    from taxonero.web import create_app
    from taxonero.worker import Worker

    s = prepare(Settings(data_dir=tmp_path))
    assert s.edition == "desktop" and s.dashboard_host == "127.0.0.1" and s.detector_path.parent == tmp_path / "models"
    app = create_app(s, Worker(s), token="launch-token")
    c = TestClient(app, base_url="http://127.0.0.1:8765")
    assert c.get("/api/status").status_code == 401
    assert c.get("/?t=faux", follow_redirects=False).status_code == 401
    r = c.get("/?t=launch-token", follow_redirects=False)
    assert r.status_code == 303 and "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
    assert c.get("/api/status").status_code == 200                                   # cookie kept by the client
    assert c.get("/api/status", headers={"host": "evil.example"}).status_code == 403  # DNS rebinding
    photos = tmp_path / "photos"
    photos.mkdir()
    r = c.put("/api/source", json={"source": "local", "path": str(photos), "dry_run": False})
    assert r.status_code == 200 and r.json()["current"] == "local" and r.json()["dry_run"] is False
    assert c.put("/api/source", json={"source": "local", "path": "not/absolute"}).status_code == 422
    assert c.put("/api/source", json={"source": "picasa"}).status_code == 422
    assert c.put("/api/source", json={"source": "darktable", "path": str(photos)}).status_code == 422   # not a library.db
    library = tmp_path / "library.db"
    _darktable_library(library, [])
    r = c.put("/api/source", json={"source": "darktable", "path": str(library)})
    assert r.status_code == 200 and r.json()["current"] == "darktable"
    assert next(o for o in r.json()["options"] if o["id"] == "darktable")["path"] == str(library)
    assert c.get("/api/status").json()["source_path"] == str(library)
    assert c.get("/api/immich").json()["kind"] == "catalog"

    srv = Settings(data_dir=tmp_path / "srv", dashboard_password="secret")
    srv.data_dir.mkdir()
    cs = TestClient(create_app(srv, Worker(srv)))
    assert cs.get("/api/status").status_code == 401                                   # password still required
    assert cs.put("/api/source", json={"dry_run": False}, auth=("nature", "secret")).status_code == 422   # DRY_RUN : environnement
    assert cs.put("/api/source", json={"source": "darktable", "path": str(library)}, auth=("nature", "secret")).status_code == 422   # desktop only


def test_desktop_bootstrap_gpu_detection(monkeypatch):
    """Desktop launcher: PyTorch variant chosen according to the GPU (NVIDIA depending on the driver, AMD, Intel Arc,
    Apple Silicon), choice forced by TAXONERO_GPU, CPU otherwise."""
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("bootstrap", Path(__file__).parent.parent / "packaging" / "bootstrap.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)

    def case(platform_, machine, driver=None, names=(), kfd=False, forced=""):
        monkeypatch.setattr(b.sys, "platform", platform_)
        monkeypatch.setattr(b.platform, "machine", lambda: machine)
        monkeypatch.setattr(b, "nvidia_driver", lambda: driver)
        monkeypatch.setattr(b, "gpu_names", lambda: list(names))
        monkeypatch.setattr(b.Path, "exists", lambda self: kfd if str(self) == "/dev/kfd" else False)
        monkeypatch.setenv("TAXONERO_GPU", forced)
        return b.detect()[0]

    assert case("linux", "x86_64", driver=580.95) == "cu130"
    assert case("win32", "AMD64", driver=566.3) == "cu128"
    assert case("linux", "x86_64", names=["AMD (amdgpu)"], kfd=True) == "rocm"
    assert case("linux", "x86_64", names=["AMD (amdgpu)"], kfd=False) == "cpu"     # no ROCm compute possible
    assert case("win32", "AMD64", names=["AMD Radeon RX 7800 XT"]) == "amd-win"
    assert case("win32", "AMD64", names=["Intel(R) Arc(TM) B580 Graphics"]) == "xpu"
    assert case("linux", "x86_64", names=["Intel (xe)"]) == "xpu"
    assert case("linux", "x86_64", names=["Intel (i915)"]) == "cpu"                # old iGPU: no XPU
    assert case("darwin", "arm64") == "mps" and case("darwin", "x86_64") == "cpu"
    assert case("linux", "aarch64", driver=580.0) == "cu130"                       # NVIDIA Grace, DGX Spark
    assert case("linux", "aarch64", driver=550.0) == "cpu"                         # no CUDA 12 for ARM
    assert case("win32", "AMD64", driver=580.0, forced="cpu") == "cpu"
    assert set(b.TORCH) == {"cu130", "cu128", "rocm", "xpu", "cpu", "mps", "amd-win"}


def test_series_assign_and_smoothing(tmp_path):
    """Series: known camera, less than 2 min step by step; MegaDetector-style smoothing on the detections awaiting
    review only: isolated species -> dominant one (>= 4 photos, among its candidates), genus -> dominant species of
    that genus (>= 2), never a kingdom; confirmed ones untouched."""
    import json
    from taxonero import series, store
    db = store.connect(tmp_path / "s.sqlite")
    t = lambda m, s: f"2024-05-01T10:{m:02d}:{s:02d}"
    shots = [("a1", t(0, 0), "X"), ("a2", t(0, 50), "X"), ("a3", t(1, 40), "X"), ("a4", t(2, 30), "X"), ("a5", t(3, 10), "X"),
             ("a6", t(3, 50), "X"), ("b1", t(20, 0), "X"), ("c1", t(0, 10), None), ("c2", t(0, 20), None)]
    for aid, taken, make in shots:
        db.execute("INSERT INTO asset (asset_id, taken_at, make, model) VALUES (?, ?, ?, ?)", (aid, taken, make, make))
    db.commit()
    series.assign(db)
    sid = dict(db.execute("SELECT asset_id, series_id FROM asset").fetchall())
    assert {sid[f"a{i}"] for i in range(1, 7)} == {"a1"} and sid["b1"] is None   # 20 min later: alone
    assert sid["c1"] is None and sid["c2"] is None                                  # unknown camera: never in a series

    TAX = {1: ("Parus major", "species", {"genus": "Parus"}), 2: ("Cyanistes caeruleus", "species", {}),
           3: ("Parus", "genus", {}), 4: ("Animalia", "kingdom", {})}
    for k, (n, rank, lin) in TAX.items():
        store.save_taxon(db, k, json.dumps({"scientific_name": n, "rank": rank, "lineage": {**lin, rank: n}}))
    cands = lambda *keys: json.dumps([{"name": TAX[k][0], "gbif_key": k, "p": .3} for k in keys])
    det = lambda aid, key, rank, status="pending", score=.8, c=(1, 2): db.execute(
        "INSERT INTO detection (asset_id, source, status, taxon_key, taxon_rank, score, candidates, model_key, created_at) "
        "VALUES (?, 'auto', ?, ?, ?, ?, ?, ?, 0)", (aid, status, key, rank, score, cands(*c), key))
    for aid in ("a1", "a2", "a3"):
        det(aid, 1, "species")
    det("a4", 1, "species", status="confirmed")
    det("a5", 2, "species")                  # isolated, the dominant one (Parus major, 4 photos) among its candidates
    det("a6", 3, "genus", c=(3,))            # genus Parus: refined to Parus major
    det("a6", 4, "kingdom", c=(4, 1))        # kingdom: never refined (a hen does not become a cat)
    db.commit()
    assert series.smooth(db, lambda k: store.load_taxon(db, k)) == 2
    got = {(r["asset_id"], r["model_key"]): (r["taxon_key"], r["series_n"]) for r in db.execute("SELECT * FROM detection")}
    assert got[("a5", 2)] == (1, 4) and got[("a6", 3)] == (1, 4) and got[("a6", 4)][0] == 4
    assert {r[0] for r in db.execute("SELECT model_key FROM detection WHERE smoothed = 1")} == {2, 3}   # record of the smoothing
    assert got[("a4", 1)] == (1, 4)          # confirmed: unchanged, its number of photos noted
    # Only 3 photos: not enough to replace an isolated species
    db.execute("UPDATE detection SET taxon_key = model_key, taxon_rank = CASE model_key WHEN 3 THEN 'genus' ELSE taxon_rank END")
    db.execute("UPDATE detection SET status = 'rejected' WHERE asset_id = 'a4'")
    db.commit()
    series.smooth(db, lambda k: store.load_taxon(db, k))
    assert db.execute("SELECT taxon_key FROM detection WHERE asset_id = 'a5'").fetchone()[0] == 2


def test_frame_support_flags_box_beside_subject():
    """Single subject: the kept species almost absent from the crop (seen on the whole photo only) blocks
    auto-confirmation; the signal follows the taxon (cleared if the decision changes species)."""
    import sqlite3
    from taxonero.autoconfirm import auto_blockers
    from taxonero.curation import UPDATE_DECISION
    from taxonero.pipeline import Decision, frame_support
    lin = lambda g, sp: {"genus": g, "species": sp}
    crop = [Candidate("Podarcis muralis", 0.9, lin("Podarcis", "Podarcis muralis")),
            Candidate("Hierophis viridiflavus", 0.02, lin("Hierophis", "Hierophis viridiflavus"))]
    snake = Candidate("Hierophis viridiflavus", 0.5, lin("Hierophis", "Hierophis viridiflavus"))
    d = Decision(1, "Hierophis viridiflavus", "species", 0.9, 0.5, "green", [snake])
    assert frame_support(crop, d) == pytest.approx(0.02)
    assert frame_support(crop, Decision(2, "Podarcis", "genus", 0.9, 0.5, "green", [crop[0]])) == pytest.approx(0.9)
    assert frame_support(crop, Decision(None, None, "none", 0, 0, "unknown")) is None
    args = ("species", "green", 0.99, "x", 0.0, "animal", 0.85, 0.05)
    assert auto_blockers(*args, frame_support=0.02) == [{"code": "frame"}]
    assert auto_blockers(*args, frame_support=0.4) == [] and auto_blockers(*args) == []
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE detection (id, taxon_key, taxon_rank, score, margin, plausibility, candidates, "
               "candidates_out, frame_support, smoothed, presmooth)")
    db.execute("INSERT INTO detection VALUES (1, 10, 'species', 0.5, 0, 'green', '[]', '[]', 0.02, NULL, NULL)")
    db.execute(UPDATE_DECISION, (10, "species", 0.6, 0, "green", "[]", "[]", 1))
    assert db.execute("SELECT frame_support FROM detection").fetchone()[0] == 0.02      # same taxon: kept
    db.execute(UPDATE_DECISION, (11, "species", 0.6, 0, "green", "[]", "[]", 1))
    assert db.execute("SELECT frame_support, taxon_key FROM detection").fetchone() == (None, 11)


# -- corrections de l'audit -----------------------------------------------------

def _local_worker(tmp_path, **kw):
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.worker import Worker
    ph = tmp_path / "ph"
    ph.mkdir()
    for i in range(2):
        Image.new("RGB", (64, 48), (40 * i, 120, 80)).save(ph / f"p{i}.jpg")
    s = Settings(data_dir=tmp_path, gbif_local=False, dashboard_no_auth=True, source="local", photos_dir=ph, **kw)

    class NoAnalyzer:
        def analyze(self, *a, **k):
            return []
    w = Worker(s, analyzer=NoAnalyzer())
    w.check()
    return s, w


def _web(s, w, **kw):
    from fastapi.testclient import TestClient
    from taxonero.web import create_app
    return TestClient(create_app(s, w, **kw), raise_server_exceptions=False)


def test_backbone_one_connection_per_thread(tmp_path):
    import sqlite3
    import threading
    from taxonero.backbone import Backbone
    path = tmp_path / "bb.sqlite"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t (x)")
    db.commit()
    db.close()
    bb, seen = Backbone(path), []
    t = threading.Thread(target=lambda: seen.append(bb.db))
    t.start()
    t.join()
    assert seen[0] is not bb.db and bb.db is bb.db
    with pytest.raises(sqlite3.OperationalError):
        Backbone(tmp_path / "absent.sqlite")


@pytest.mark.parametrize("gps,expected", [
    (((0, 0), (0, 0), (0, 0)), (None, None)),      # 0/0 : NaN
    (((200, 1), (0, 1), (0, 1)), (None, None)),    # out of range
    (((45, 1), (30, 1), (0, 1)), (45.5, 45.5)),
])
def test_exif_latlon_rejects_invalid_gps(gps, expected):
    import io
    from PIL import Image
    from PIL.TiffImagePlugin import IFDRational
    from taxonero.pipeline import exif_latlon
    exif = Image.Exif()
    ifd = exif.get_ifd(0x8825)
    v = tuple(IFDRational(*x) for x in gps)
    ifd.update({1: "N", 2: v, 3: "E", 4: v})
    buf = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buf, "JPEG", exif=exif)
    assert exif_latlon(buf.getvalue()) == expected


def test_sync_one_refused_photo_does_not_stop_the_others(tmp_path):
    import httpx
    from taxonero.sync import Syncer

    def refusal(code, text="refused"):
        req = httpx.Request("PUT", "http://x")
        return httpx.HTTPStatusError(text, request=req, response=httpx.Response(code, text=text, request=req))

    class Refuses(FakeImmich):
        error = refusal(400)

        def get_asset(self, aid, missing_ok=False):
            if aid == "bad":
                raise self.error
            return super().get_asset(aid, missing_ok=missing_ok)

    db = _sync_db(tmp_path, ["a", "bad", "b"])
    im = Refuses(["a", "b"])
    stats = Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False)
    assert stats.failed == 1 and stats.assets == 2
    assert {r[0] for r in db.execute("SELECT asset_id FROM asset_sync")} == {"a", "b"}   # "bad" will be retried
    im.error = refusal(503)   # its answer alone is a 5xx: broken photo, the others go on
    db.execute("DELETE FROM asset_sync")
    stats = Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False)
    assert stats.failed == 1 and {r[0] for r in db.execute("SELECT asset_id FROM asset_sync")} == {"a", "b"}
    for code in (401, 429):   # key refused, throttling: no point insisting on every photo
        im.error = refusal(code)
        db.execute("DELETE FROM asset_sync")
        with pytest.raises(httpx.HTTPStatusError):
            Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False)


def test_sync_stops_when_several_photos_in_a_row_answer_5xx(tmp_path):
    import httpx
    from taxonero.sync import Syncer
    asked = []

    class Down(FakeImmich):
        def get_asset(self, aid, missing_ok=False):
            asked.append(aid)
            raise _http_error(502)

    ids = [f"p{i}" for i in range(8)]
    with pytest.raises(httpx.HTTPStatusError):
        Syncer(_sync_db(tmp_path, ids), Down(ids), write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False)
    assert len(asked) == 3


def test_cycle_continues_after_a_failed_step(tmp_path):
    s, w = _local_worker(tmp_path)
    calls = []
    def down():
        raise OSError("GBIF en panne")
    w.prune = down
    w.sync = lambda: calls.append("sync")
    w.backup = lambda: calls.append("backup")
    report = w.run_once()
    assert calls == ["sync", "backup"] and "GBIF en panne" in report["errors"]["pruned"]
    assert "GBIF en panne" in w.progress["error"]
    assert not w.db.in_transaction
    from taxonero import store
    assert store.get_state(w.db, "last_run")


def test_settings_unchanged_when_source_unreachable(tmp_path, monkeypatch):
    import httpx
    from taxonero import store
    s, w = _local_worker(tmp_path, immich_url="http://127.0.0.1:9", immich_api_key="k")
    client = w.client
    w.env_source = False

    class Down:
        dry_run, closed = True, False
        def check(self):
            raise httpx.ConnectError("injoignable")
        def close(self):
            self.closed = True
    down = Down()
    monkeypatch.setattr("taxonero.work.sources.make_source", lambda _: down)
    r = _web(s, w).put("/api/source", json={"source": "immich"})
    assert r.status_code == 502 and r.json()["detail"]["code"] == "source_unreachable"
    assert s.source == "local" and w.client is client and down.closed and not store.get_state(w.db, "source")
    # Writing: desktop setting, left disabled if the source does not answer.
    s.edition, s.dry_run, client.dry_run = "desktop", True, True
    def boom():
        raise httpx.ConnectError("injoignable")
    w.check = boom
    with pytest.raises(httpx.ConnectError):
        w.set_dry_run(False)
    assert s.dry_run is True and client.dry_run is True


def test_desktop_write_switch_stays_after_use(tmp_path):
    """Desktop: the "write the results" switch stays in Settings once used, and after a restart. Assigning dry_run
    made it look set by the environment, and the switch was gone for good."""
    from fastapi.testclient import TestClient
    from taxonero.config import Settings
    from taxonero.web import create_app
    from taxonero.worker import Worker
    s, w = _local_worker(tmp_path, edition="desktop")

    def web(s, w):
        c = TestClient(create_app(s, w, token="tok"), base_url="http://127.0.0.1")
        c.cookies.set("taxonero_session", "tok")
        return c
    c = web(s, w)
    assert c.get("/api/sources").json()["dry_run_editable"]
    r = c.put("/api/source", json={"dry_run": False}).json()
    assert r["dry_run"] is False and r["dry_run_editable"]
    # Restart: the choice is read back from the database, and can still be changed.
    s2 = Settings(data_dir=tmp_path, gbif_local=False, source="local", photos_dir=s.photos_dir, edition="desktop")
    w2 = Worker(s2)
    w2.check()
    r = web(s2, w2).get("/api/sources").json()
    assert r["dry_run"] is False and r["dry_run_editable"]
    # DRY_RUN given in the environment: locked, and refused if asked anyway.
    s3 = Settings(data_dir=tmp_path, gbif_local=False, source="local", photos_dir=s.photos_dir, edition="desktop", dry_run=True)
    w3 = Worker(s3)
    w3.check()
    c3 = web(s3, w3)
    assert not c3.get("/api/sources").json()["dry_run_editable"]
    assert c3.put("/api/source", json={"dry_run": False}).status_code == 422 and s3.dry_run is True


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_main_source_down_does_not_stop_the_added_ones(tmp_path):
    """Several sources: the main Immich not answering is reported, and the cycle goes on with the added sources (their
    photos listed and analysed, those of the main one waiting). Alone, it still fails the cycle."""
    import httpx
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.worker import Worker
    photos = tmp_path / "photos"
    photos.mkdir()
    Image.new("RGB", (64, 48), (40, 120, 80)).save(photos / "a.jpg")

    class NoAnalyzer:
        def analyze(self, *a, **k):
            return []
    s = Settings(data_dir=tmp_path / "data", gbif_local=False, immich_url="http://127.0.0.1:9", immich_api_key="k" * 20)
    w = Worker(s, analyzer=NoAnalyzer())
    w.db.execute("INSERT INTO asset (asset_id, file_name, kind, taken_at, people) VALUES ('main-1', 'm.jpg', 'IMAGE', '2030-01-01T00:00:00', 0)")
    w.db.commit()
    w.add_source({"type": "local", "path": str(photos)})
    report = w.run_once(manual=True)
    assert report["writable"] is False and report["scanned"] == 1 and report["analyzed"] == 1 and not report.get("paused")
    assert any(k.startswith("scan ") for k in report["errors"]) and w.client.writable is False and w.client.errors
    done = {r["file_name"]: r["analyzed_at"] is not None for r in w.db.execute("SELECT file_name, analyzed_at FROM asset")}
    assert done == {"m.jpg": False, "a.jpg": True}
    w.remove_source(next(iter(w.extras)))
    with pytest.raises(httpx.ConnectError):
        w.run_once(manual=True)


def test_public_identify_page_opens_only_itself(tmp_path, monkeypatch):
    """Public identification page (Settings > General): off by default; on, anyone can send one image and read what is
    recognised, and nothing else opens without the password. Bounded: image size, images per address."""
    import io
    from fastapi.testclient import TestClient
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.web import create_app, identify
    from taxonero.worker import Worker
    photos = tmp_path / "ph"
    photos.mkdir()

    class OneFox:
        def analyze(self, data, lat=None, lon=None, **k):
            from taxonero.pipeline import Analysis, Box, Candidate, Decision
            c = Candidate("Vulpes vulpes", 0.9, {"kingdom": "Animalia", "family": "Canidae"}, None, "Vulpes vulpes", posterior=0.9, prior=0.9)
            return [Analysis(Box(0.1, 0.1, 0.5, 0.5, 0.9, "animal"), Decision(None, "Vulpes vulpes", "species", 0.9, 0.8, "unknown", [c]))]
    s = Settings(data_dir=tmp_path, gbif_local=False, source="local", photos_dir=photos, device="cpu", dashboard_password="secret-word")
    w = Worker(s, analyzer=OneFox())
    web = TestClient(create_app(s, w), raise_server_exceptions=False)
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (40, 120, 80)).save(buf, "PNG")
    image, login = buf.getvalue(), ("nature", "secret-word")
    send = lambda data=image: web.post("/api/public/identify", content=data)

    # Off (default): the page and its requests do not exist, and nothing is served without the password.
    assert web.get("/identify").status_code == 404 and web.get("/api/public/info").status_code == 404
    assert send().status_code == 404 and web.get("/static/app.css").status_code == 401

    assert web.put("/api/settings", json={"public_identify": True}).status_code == 401   # only from the dashboard
    assert web.put("/api/settings", json={"public_identify": True}, auth=login).json()["values"]["public_identify"] is True
    assert web.get("/identify").status_code == 200 and "public.js" in web.get("/identify").text
    for path in ("js/public.js", "app.css", "i18n/fr.json", "vendor/fonts.css", "favicon.svg"):
        assert web.get(f"/static/{path}").status_code == 200, path
    info = web.get("/api/public/info").json()
    assert info["max_mb"] == identify.PUBLIC_MAX_BYTES // 2 ** 20 and info["models_loaded"] is True
    r = send()
    assert r.status_code == 200 and set(r.json()) == {"lat", "lon", "detections"}   # nothing about the collection
    det = r.json()["detections"][0]
    assert det["candidates"][0]["name"] == "Vulpes vulpes" and det["candidates"][0]["vernacular"] == {}
    assert send(b"not an image").status_code == 400 and send(b"").status_code == 400

    # Everything else still asks for the password: the dashboard, its scripts, the photos, the settings.
    for path in ("/", "/static/js/core.js", "/static/index.html", "/static/i18n/%2e%2e/js/core.js", "/api/photos", "/api/status",
                 "/api/settings", "/api/species", "/api/logs", "/api/export.csv", "/api/thumb/x", "/api/sync/status"):
        assert web.get(path).status_code in (401, 404), path
        assert web.get(path).status_code == 401 or path == "/static/index.html", path
    assert web.post("/api/identify", content=image).status_code == 401
    assert web.post("/api/sync").status_code == 401 and web.put("/api/settings", json={"public_identify": False}).status_code == 401

    # Bounds: size of the image, then images per address over the window.
    monkeypatch.setattr(identify, "PUBLIC_MAX_BYTES", 100)
    r = send()
    assert r.status_code == 413 and r.json()["detail"]["code"] == "image_too_big"
    monkeypatch.setattr(identify, "PUBLIC_MAX_BYTES", 25 * 2 ** 20)
    monkeypatch.setattr(identify, "PUBLIC_PER_ADDRESS", 5)   # four sent above, refused ones included
    assert send().status_code == 200
    r = send()
    assert r.status_code == 429 and r.json()["detail"]["code"] == "too_many_requests" and int(r.headers["retry-after"]) > 0

    # Off again: closed at once. Desktop edition: never open (local window), whatever the setting.
    web.put("/api/settings", json={"public_identify": False}, auth=login)
    assert web.get("/identify").status_code == 404 and send().status_code == 404 and web.get("/static/app.css").status_code == 401
    s.public_identify, s.edition = True, "desktop"
    desk = TestClient(create_app(s, w, token="tok"), base_url="http://127.0.0.1")
    assert desk.get("/identify").status_code == 401   # no session token: refused before anything
    desk.cookies.set("taxonero_session", "tok")
    assert desk.get("/identify").status_code == 404 and desk.post("/api/public/identify", content=image).status_code == 404


def test_taxon_facts(tmp_path, monkeypatch):
    """Facts about a taxon (facts.py): season and presence around the photo, status in its country, figures and
    recording from Wikidata. Services simulated; a part whose service fails is left out, the others stay."""
    import httpx
    from taxonero import facts, store
    from taxonero.taxonomy import Taxonomy
    db = store.connect(tmp_path / "t.sqlite")
    tx = Taxonomy(db, fail_fast=True)
    quantity = lambda amount, unit, rank="normal", role=None: {"rank": rank, "mainsnak": {"datavalue": {"type": "quantity", "value": {
        "amount": amount, "unit": unit if unit == "1" else f"http://www.wikidata.org/entity/{unit}"}}},
        **({"qualifiers": {"P3831": [{"datavalue": {"type": "wikibase-entityid", "value": {"id": role}}}]}} if role else {})}
    claims = {"P2067": [quantity("+1.68", "Q41803"), quantity("+18.5", "Q41803")],          # egg, then adult: the largest
              "P2050": [quantity("+0.23", "Q11573")], "P2048": [quantity("+3", "Q11573"), quantity("+9", "Q11573", "deprecated")],
              "P4214": [quantity("+15", "Q577")], "P7725": [quantity("+7.7", "1")],
              "P2043": [quantity("+4", "Q99999")],                                               # unknown unit: left out
              "P51": [{"rank": "normal", "mainsnak": {"datavalue": {"type": "string", "value": "Parus major.ogg"}}}]}
    calls, down = [], set()

    def fetch(self, url, retries=6):
        calls.append(url)
        if any(x in url for x in down):
            raise httpx.ConnectError("down")
        if "/occurrence/" in url and "facet=month" in url:
            return {"count": 30, "facets": [{"field": "MONTH", "counts": [{"name": "5", "count": 20}, {"name": "12", "count": 10}]}]}
        if "/occurrence/" in url:   # presence: ±1° then ±5° squares
            return {"count": 4 if "43.00%2C45.00" in url else 50}
        if "/geocode/reverse" in url:
            return [{"type": "GADM1", "title": "Occitanie", "isoCountryCode2Digit": "FR", "distance": 0.0},
                    {"type": "GADM0", "title": "France", "isoCountryCode2Digit": "FR", "distance": 0.0}]
        if "/distributions" in url:
            return {"results": {
                1: [{"country": "FR", "establishmentMeans": "INTRODUCED", "status": "PRESENT"}],            # whole country
                2: [{"country": "FR", "locality": "Îles Kerguelen", "establishmentMeans": "INTRODUCED"},     # a part only
                    {"country": "FR", "locality": "France", "establishmentMeans": "NATIVE"}],
                3: [{"country": "FR", "establishmentMeans": "NATIVE"}, {"country": "FR", "establishmentMeans": "INTRODUCED"}],  # disagree
                4: [{"country": "FR", "establishmentMeans": "INVASIVE", "locationId": "ISO_3166-2:FR", "locality": "x"},
                    {"country": "FR", "establishmentMeans": "INTRODUCED"}, {"country": "GB", "establishmentMeans": "INTRODUCED", "status": "ABSENT"}],
            }[int(url.split("/species/")[1].split("/")[0])]}
        if "props=claims" in url:
            return {"entities": {"Q25485": {"claims": claims}}}
        raise AssertionError(url)
    monkeypatch.setattr(Taxonomy, "_fetch", fetch)
    bird = {"scientific_name": "Parus major", "rank": "species", "wikidata": "Q25485", "lineage": {"class": "Aves"}}

    f = facts.facts(tx, 1, bird, 44.2, 3.25)
    assert f["months"] == [0, 0, 0, 0, 20, 0, 0, 0, 0, 0, 0, 10] and (f["near"], f["region"], f["presence"]) == (4, 50, "green")
    assert f["country"] == "FR" and f["status"] == "introduced"
    assert f["traits"] == [{"id": "mass", "value": 18.5, "unit": "gram"}, {"id": "height", "value": 3.0, "unit": "meter"},
                           {"id": "wingspan", "value": 23.0, "unit": "centimeter"}, {"id": "max_lifespan", "value": 15.0, "unit": "year"},
                           {"id": "litter", "value": 7.7, "unit": None}]
    assert f["audio"]["src"] == "https://upload.wikimedia.org/wikipedia/commons/d/df/Parus_major.ogg"
    assert f["audio"]["mp3"].endswith("/transcoded/d/df/Parus_major.ogg/Parus_major.ogg.mp3")
    assert f["xeno_canto"] == "https://xeno-canto.org/species/Parus-major"
    # Kept locally in a compact form: asked once.
    n = len(calls)
    assert facts.facts(tx, 1, bird, 44.2, 3.25) == f and len(calls) == n
    # Status: a record about a part of the country says nothing of the country; sources that disagree neither.
    assert facts.facts(tx, 2, bird, 44.2, 3.25)["status"] == "native"
    assert facts.facts(tx, 3, bird, 44.2, 3.25)["status"] is None
    assert facts.facts(tx, 4, bird, 44.2, 3.25)["status"] == "invasive"
    assert facts.statuses(tx, 4).get("GB") is None                      # "absent" is not a presence
    # Without a place: only what does not depend on one. A genus: no status, no xeno-canto page.
    nowhere = facts.facts(tx, 1, bird)
    assert nowhere["months"] is None and nowhere["country"] is None and nowhere["traits"] and nowhere["audio"]
    genus = facts.facts(tx, 1, {"scientific_name": "Parus", "rank": "genus", "lineage": {"class": "Aves"}}, 44.2, 3.25)
    assert genus["status"] is None and genus["xeno_canto"] is None and genus["traits"] == [] and genus["months"]
    # A mass given at birth only (the robin on Wikidata: 2.4 g) is not the mass of the animal; the adult's is kept.
    mass = lambda *c: [x for x in facts.parse_claims({"P2067": list(c)})["traits"] if x["id"] == "mass"]
    assert mass(quantity("+2.4", "Q41803", role="Q4128476")) == []
    assert mass(quantity("+36.5", "Q41803", role="Q4128476"), quantity("+715", "Q41803", role="Q78101716"),
                quantity("+835", "Q41803", role="Q78101716")) == [{"id": "mass", "value": 835.0, "unit": "gram"}]
    # Square of a search: cut at the poles, in two halves across the antimeridian (GBIF refuses anything beyond).
    assert tx.square(44.0, 3.0, 1.0) == {"decimalLatitude": "43.00,45.00", "decimalLongitude": "2.00,4.00"}
    assert tx.square(-18.0, 178.0, 5.0) == {"decimalLatitude": "-23.00,-13.00", "decimalLongitude": ["173.00,180.00", "-180.00,-177.00"]}
    assert tx.square(-44.0, -177.0, 5.0)["decimalLongitude"] == ["178.00,180.00", "-180.00,-172.00"]
    assert tx.square(87.0, 20.0, 5.0)["decimalLatitude"] == "82.00,90.00" and tx.square(-88.0, 0.0, 5.0)["decimalLatitude"] == "-90.00,-83.00"
    # A service down: its part is left out, the others stay, and nothing wrong is kept in the cache.
    down.update({"/geocode/reverse", "props=claims"})
    f = facts.facts(tx, 9, {**bird, "wikidata": "Q1"}, 10.0, 10.0)
    assert f["months"] and f["country"] is None and f["status"] is None and f["traits"] == [] and f["audio"] is None
    down.clear()
    assert facts.facts(tx, 9, {**bird, "wikidata": "Q25485"}, 10.0, 10.0)["country"] == "FR"
    # Fetched ahead by the cycle (Worker.prefetch): each confirmed taxon at the places of its photos (one per 0.1° square)
    # and at the place of its species page; noted as done only when every part was obtained.
    for i, (key, lat, lon) in enumerate([(1, 44.2, 3.25), (1, 44.24, 3.21), (1, 10.0, 10.0), (1, None, None), (5, None, None)]):
        db.execute("INSERT INTO asset (asset_id, lat, lon) VALUES (?, ?, ?)", (f"a{i}", lat, lon))
        db.execute("INSERT INTO detection (asset_id, source, status, taxon_key, created_at) VALUES (?, 'auto', 'confirmed', ?, 0)", (f"a{i}", key))
    db.execute("INSERT INTO detection (asset_id, source, status, taxon_key, created_at) VALUES ('a0', 'auto', 'pending', 8, 0)")
    db.commit()
    # Species page: one region per country of the photos (the simulated geocoder only knows France), on its 1° cell with
    # most photos; a place whose country is unknown (geocoder down) is a region of its own.
    assert facts.regions(tx, db, 1) == [{"country": "FR", "lat": 44.0, "lon": 3.0, "n": 3}] and facts.regions(tx, db, 5) == []
    db.execute("DELETE FROM http_cache WHERE url LIKE 'facts:place:%'")
    down.add("/geocode/reverse")
    assert facts.regions(tx, db, 1) == [{"country": None, "lat": 44.0, "lon": 3.0, "n": 2}, {"country": None, "lat": 10.0, "lon": 10.0, "n": 1}]
    down.clear()
    todo = facts.targets(db)
    assert sorted((k, la is None) for k, la, lo in todo) == [(1, False), (1, False), (1, False), (5, True)]
    assert not any(facts.fetched(tx, *x) for x in todo)
    down.add("/geocode/reverse")
    here = next(x for x in todo if x[0] == 1 and x[1] == 10.0)
    db.execute("DELETE FROM http_cache WHERE url LIKE 'facts:place:%'")
    assert facts.prefetch(tx, here[0], bird, here[1], here[2]) is False and not facts.fetched(tx, *here)
    down.clear()
    assert all(facts.prefetch(tx, k, bird, la, lo) for k, la, lo in todo) and all(facts.fetched(tx, *x) for x in todo)
    n = len(calls)
    assert facts.facts(tx, 1, bird, 44.21, 3.24)["months"] and len(calls) == n   # another photo of the same square: nothing asked


def test_cycle_fetches_the_facts_ahead(tmp_path, monkeypatch):
    """The local data step of a cycle also fetches the facts of the confirmed taxa, a bounded number per cycle, and
    stops asking when the services do not answer."""
    import json
    from taxonero import facts, store, worker as worker_mod
    s, w = _local_worker(tmp_path)
    for k in (1, 2, 3):
        store.save_taxon(w.db, k, json.dumps({"scientific_name": f"Taxon {k}", "rank": "species", "v": 99}))
        w.db.execute("INSERT INTO asset (asset_id, lat, lon) VALUES (?, 44.2, 3.2)", (f"a{k}",))
        w.db.execute("INSERT INTO detection (asset_id, source, status, taxon_key, created_at) VALUES (?, 'auto', 'confirmed', ?, 0)", (f"a{k}", k))
        w.db.execute("INSERT INTO image_quality VALUES (?, 0.5)", (f"a{k}",))
        w.db.execute("INSERT INTO taxon_range VALUES (?, ?, ?)", (k, json.dumps({"v": 4}), 9e12)) if k else None
    w.db.commit()
    asked, answer = [], [True]
    monkeypatch.setattr(facts, "facts", lambda tx, key, taxon, lat=None, lon=None, failed=None:
                        (asked.append((key, taxon["scientific_name"], lat)), failed.append("x") if not answer[0] else None, {})[-1])
    monkeypatch.setattr(worker_mod, "FACTS_PER_CYCLE", 4)
    assert len(facts.targets(w.db)) == 6                    # three taxa, each at its photo and at its species page
    assert w.prefetch() == 4 and len(asked) == 4            # bounded per cycle
    assert w.prefetch() == 2 and len(asked) == 6 and w.prefetch() == 0 and len(asked) == 6   # the rest, then nothing more
    w.db.execute("DELETE FROM http_cache WHERE url LIKE 'facts:done:%'")
    w.db.commit()
    answer[0] = False
    assert w.prefetch() == 0 and len(asked) == 9            # services down: three tries, the rest waits


def test_taxon_facts_route(tmp_path, monkeypatch):
    """/api/facts: around the photo when a place is given, otherwise where most of the confirmed photos of the taxon
    were taken; behind the password like the rest."""
    import json
    from taxonero import facts, store
    s, w = _local_worker(tmp_path)
    web = _web(s, w)
    seen = []
    monkeypatch.setattr(facts, "facts", lambda tx, key, taxon, lat=None, lon=None: seen.append((key, taxon["scientific_name"], lat, lon)) or {"months": None})
    monkeypatch.setattr(facts, "country", lambda tx, lat, lon: {"code": "FR" if lat > 20 else "TD", "name": ""})
    assert web.get("/api/facts/7").status_code == 404   # unknown taxon
    store.save_taxon(w.db, 7, json.dumps({"scientific_name": "Parus major", "rank": "species", "v": 99}))
    for i, (lat, lon) in enumerate([(44.2, 3.3), (44.4, 2.9), (10.0, 10.0), (None, None)]):
        w.db.execute("INSERT INTO asset (asset_id, lat, lon) VALUES (?, ?, ?)", (f"a{i}", lat, lon))
        w.db.execute("INSERT INTO detection (asset_id, source, status, taxon_key, created_at) VALUES (?, 'auto', 'confirmed', 7, 0)", (f"a{i}",))
    w.db.commit()
    at_photo = web.get("/api/facts/7?lat=48.5&lon=2.25").json()
    assert at_photo["place"] == {"lat": 48.5, "lon": 2.25, "source": "photo"} and "regions" not in at_photo
    page = web.get("/api/facts/7").json()
    assert page["place"] == {"lat": 44.0, "lon": 3.0, "source": "photos"}   # the region with most photos (two out of three)
    assert page["regions"] == [{"country": "FR", "lat": 44.0, "lon": 3.0, "n": 2}, {"country": "TD", "lat": 10.0, "lon": 10.0, "n": 1}]
    assert seen == [(7, "Parus major", 48.5, 2.25), (7, "Parus major", 44.0, 3.0)]
    assert web.get("/api/facts/7?lat=95&lon=2").status_code == 400
    # Viewer, photo without GPS: no place at all, not the region of the other photos ("lives here" read as this photo).
    no_gps = web.get("/api/facts/7?place=none").json()
    assert no_gps["place"] is None and "regions" not in no_gps and seen[-1] == (7, "Parus major", None, None)
    w.db.execute("UPDATE asset SET lat = NULL, lon = NULL")
    w.db.commit()
    nowhere = web.get("/api/facts/7").json()
    assert nowhere["place"] is None and nowhere["regions"] == [] and seen[-1] == (7, "Parus major", None, None)
    s.dashboard_no_auth, s.dashboard_password = False, "secret-word"
    assert web.get("/api/facts/7").status_code == 401


def test_added_source_of_every_folder_kind(tmp_path):
    """Every folder source can be added next to the main one (RawTherapee and RapidRAW did not take the source id)."""
    from taxonero.config import Settings
    from taxonero.sources import SOURCES, extra_id, make_extra
    photos = tmp_path / "photos"
    photos.mkdir()
    s = Settings(data_dir=tmp_path, edition="desktop")
    for kind, spec in SOURCES.items():
        if spec["kind"] != "folder":
            continue
        extra = {"type": kind, "path": str(photos), "label": ""}
        extra["id"] = extra_id(extra)
        client, other = make_extra(extra, s), make_extra({**extra, "id": "other"}, s)
        assert client.sid == extra["id"] and client.asset_id("a.jpg") != other.asset_id("a.jpg")
        client.close()
        other.close()


def test_thumbnail_concurrent_requests(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    s, w = _local_worker(tmp_path)
    w.scan()
    aid = w.db.execute("SELECT asset_id FROM asset").fetchone()[0]
    with ThreadPoolExecutor(8) as ex:
        futures = [ex.submit(w.client.thumbnail, aid) for _ in range(40)]
        assert all(f.result() for f in futures)
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.skipif(sys.platform == "win32", reason="droits POSIX")
def test_database_is_private(tmp_path):
    from taxonero import store
    path = tmp_path / "x.sqlite"
    db = store.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS t (x)")
    db.commit()
    for suffix in ("", "-wal", "-shm"):
        assert Path(f"{path}{suffix}").stat().st_mode & 0o777 == 0o600
    db.close()
    path.chmod(0o644)     # database created before this rule
    store.connect(path).close()
    assert path.stat().st_mode & 0o777 == 0o600


def test_security_headers_and_non_ascii_token(tmp_path):
    s, w = _local_worker(tmp_path)
    r = _web(s, w).get("/healthz")
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    s.edition = "desktop"
    c = _web(s, w, token="jeton")
    c.base_url = "http://127.0.0.1"
    assert c.get("/?t=é", follow_redirects=False).status_code == 401
    assert c.get("/api/status", headers={"cookie": "taxonero_session=é".encode("latin-1")}).status_code == 401


def test_location_needs_both_coordinates(tmp_path):
    s, w = _local_worker(tmp_path)
    w.scan()
    aid = w.db.execute("SELECT asset_id FROM asset").fetchone()[0]
    w.db.execute("UPDATE asset SET lat = 1, lon = 2, geo_user = 1 WHERE asset_id = ?", (aid,))
    w.db.commit()
    r = _web(s, w).post("/api/assets/location", json={"asset_ids": [aid], "lat": 3})
    assert r.status_code == 400
    assert tuple(w.db.execute("SELECT lat, lon FROM asset WHERE asset_id = ?", (aid,)).fetchone()) == (1, 2)


def test_failed_relocation_leaves_no_open_transaction(tmp_path, monkeypatch):
    import taxonero.web.review as review
    from taxonero import store
    s, w = _local_worker(tmp_path)
    w.scan()
    aid = w.db.execute("SELECT asset_id FROM asset").fetchone()[0]
    w.db.execute("UPDATE asset SET lat = NULL, lon = NULL WHERE asset_id = ?", (aid,))
    w.db.commit()
    def half_written(db, *a):
        store.save_taxon(db, 1, "{}")   # written without committing, then network outage
        raise OSError("GBIF en panne")
    monkeypatch.setattr(review, "relocate", half_written)
    with _web(s, w) as c:
        r = c.post("/api/assets/location", json={"asset_ids": [aid], "lat": 3, "lon": 4})
    assert r.status_code == 200 and r.json()["reclassified"] == 0
    w.db.execute("INSERT OR REPLACE INTO state VALUES ('x', '1')")   # another writer comes by
    w.db.commit()


def test_series_of_local_dates(tmp_path, monkeypatch):
    import time
    monkeypatch.setenv("TZ", "Europe/Paris")
    time.tzset()
    try:
        s, w = _local_worker(tmp_path)
        w.scan()
        a, b = [r[0] for r in w.db.execute("SELECT asset_id FROM asset ORDER BY file_name")]
        for aid, at in ((a, "2026-07-01T12:00:00"), (b, "2026-07-01T12:00:02")):
            w.db.execute("UPDATE asset SET make = 'X', model = 'Y', taken_at = ? WHERE asset_id = ?", (at, aid))
        w.db.commit()
        r = _web(s, w).get(f"/api/assets/{a}/series")
        assert r.status_code == 200 and a in r.text and b in r.text
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_idle_models_leave_gpu_memory(tmp_path, monkeypatch):
    import time
    import weakref
    from taxonero import hardware
    s, w = _local_worker(tmp_path, models_idle_minutes=5)
    released = []
    monkeypatch.setattr(hardware, "release", released.append)

    class Models:
        timings = {"detection": [1.0, 1]}
    models = Models()
    ref = weakref.ref(models)
    w._analyzer, w._device, w._models_used = models, "cuda", time.monotonic()
    del models
    assert not w.unload_idle() and w.models_loaded                  # used less than 5 min ago
    w._models_used -= 299
    assert not w.unload_idle()
    w._models_used -= 2
    s.models_idle_minutes = 0
    assert not w.unload_idle()                                      # 0: always kept
    s.models_idle_minutes = 5
    w._device = "cpu"
    assert not w.unload_idle()                                      # no GPU memory to give back
    w._device = "cuda"
    assert w.unload_idle() and not w.models_loaded and released == ["cuda"] and ref() is None
    assert w.models_info()["stages"]["detection"] == 1000           # measured times always shown


def test_wikipedia_found_through_name_or_synonym():
    """Wikidata item of the GBIF key without an article: article searched on the synonym (Ardea modesta / Ardea alba
    modesta), without taking the Latin name of the synonym as a common name. An ambiguous name (two items) is ignored."""
    import httpx
    from taxonero import store
    from taxonero.taxonomy import Taxon, Taxonomy
    ents = {"Q1": {"labels": {"en": {"value": "Ardea modesta"}}},
            "Q2": {"labels": {"en": {"value": "Ardea alba modesta"}, "fr": {"value": "Aigrette d'Australasie"}},
                   "sitelinks": {"enwiki": {"url": "https://en.wikipedia.org/wiki/Eastern_great_egret"}}},
            "Q3": {"sitelinks": {"frwiki": {"url": "https://fr.wikipedia.org/wiki/A"}}},
            "Q4": {"sitelinks": {"frwiki": {"url": "https://fr.wikipedia.org/wiki/B"}}}}
    search = {"haswbstatement:P846=1": ["Q1"], 'haswbstatement:"P225=Ardea alba modesta"': ["Q2"],
              'haswbstatement:"P225=Homonyme"': ["Q3", "Q4"]}

    def api(req):
        if req.url.path.endswith("/synonyms"):
            return httpx.Response(200, json={"results": [{"canonicalName": "Ardea alba modesta", "rank": "SUBSPECIES"}] if "/1/" in req.url.path else []})
        if req.url.params.get("action") == "wbgetentities":
            return httpx.Response(200, json={"entities": {req.url.params["ids"]: ents[req.url.params["ids"]]}})
        return httpx.Response(200, json={"query": {"search": [{"title": q} for q in search.get(req.url.params["srsearch"], [])]}})
    tx = Taxonomy(store.connect(":memory:"), langs=("fr", "en"))
    tx.http = httpx.Client(transport=httpx.MockTransport(api))
    tx.min_interval = 0
    t = Taxon(1, "Ardea modesta", "species")
    tx._wikidata(t)
    assert t.wikidata == "Q2" and t.wikipedia == {"en": "https://en.wikipedia.org/wiki/Eastern_great_egret"}
    assert t.vernacular == {"fr": "Aigrette d'Australasie"}
    amb = Taxon(2, "Homonyme", "species")
    tx._wikidata(amb)
    assert amb.wikipedia == {} and amb.wikidata is None


def test_wikidata_overload_is_not_cached(monkeypatch):
    """Wikidata overload (200 and {"error": …}): retry, and never cached like an empty response."""
    import httpx
    from taxonero import store
    from taxonero.taxonomy import WIKIDATA, Taxonomy
    monkeypatch.setattr("taxonero.taxonomy.time.sleep", lambda s: None)
    replies = [{"error": {"code": "too-busy"}}, {"query": {"search": [{"title": "Q1"}]}}]
    tx = Taxonomy(store.connect(":memory:"))
    tx.http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=replies.pop(0))))
    tx.min_interval = 0
    assert tx.get(WIKIDATA, {"action": "query"})["query"]["search"][0]["title"] == "Q1" and not replies
    tx.http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"error": "x"})))
    with pytest.raises(httpx.HTTPError):
        tx.get(WIKIDATA, {"action": "other"})
    assert tx.db.execute("SELECT count(*) FROM http_cache WHERE body LIKE '%error%'").fetchone()[0] == 0


def test_articles_stale_only_for_species_without_article():
    from taxonero.taxonomy import Taxonomy
    assert Taxonomy.articles_stale({"rank": "species", "wikipedia": {}})
    assert not Taxonomy.articles_stale({"rank": "species", "wikipedia": {"fr": "u"}})
    assert not Taxonomy.articles_stale({"rank": "genus", "wikipedia": {}})
    assert not Taxonomy.articles_stale({"rank": "species", "wikipedia": {}, "wv": 1})


def test_log_buffer_keeps_warnings_apart_and_across_restarts(tmp_path):
    import logging
    from types import SimpleNamespace
    from taxonero.logbuffer import FILENAME, LogBuffer
    s = SimpleNamespace(data_dir=tmp_path, immich_api_key="cle-secrete", dashboard_password="")

    def line(buf, level, msg):
        buf.emit(logging.LogRecord("t", level, __file__, 1, msg, None, None))

    buf = LogBuffer(capacity=3, keep=4)
    buf.bind(s)
    line(buf, logging.ERROR, "panne cle-secrete")
    for k in range(10):                                          # information lines do not push out the error
        line(buf, logging.INFO, f"info {k}")
    assert [e["msg"] for e in buf.read()] == ["panne ***", "info 7", "info 8", "info 9"]
    assert "cle-secrete" not in (tmp_path / FILENAME).read_text()
    assert (tmp_path / FILENAME).stat().st_mode & 0o077 == 0

    for k in range(10):                                          # the last 4 warnings, file shrunk along the way
        line(buf, logging.WARNING, f"alerte {k}")
        line(buf, logging.INFO, f"info {k}")
    assert [e["msg"] for e in buf.read() if e["level"] != "INFO"] == [f"alerte {k}" for k in range(6, 10)]
    assert len((tmp_path / FILENAME).read_text().splitlines()) <= 8
    last = buf.kept[-1]["id"]
    with (tmp_path / FILENAME).open("a") as f:
        f.write('{"id": 1, "cut')                                # abrupt stop in the middle of a write

    again = LogBuffer(capacity=3, keep=4)                        # restart: kept, numbering goes on
    again.bind(s)
    assert [e["msg"] for e in again.read()] == [f"alerte {k}" for k in range(6, 10)]
    line(again, logging.ERROR, "nouvelle")
    assert again.read()[-1]["id"] > last

    cleared = again.read()[-1]["id"]                            # "Clear" button: everything, file included
    again.clear()
    assert again.read() == [] and not (tmp_path / FILENAME).exists()
    line(again, logging.WARNING, "after")
    assert [e["msg"] for e in again.read(cleared)] == ["after"]


class _UndoClient:
    """Simulated Immich for the removal: photos in memory, writes lost or refused on demand."""
    dry_run = False

    def __init__(self, assets):
        self.assets, self.lose, self.down, self.writes = assets, 0, False, []

    def get_asset(self, aid, missing_ok=False):
        if self.down:
            import httpx
            raise httpx.ConnectError("panne")
        a = self.assets.get(aid)
        return a and {"id": aid, "tags": [{"id": t} for t in a["tags"]], "exifInfo": {"description": a["desc"]}}

    def untag_assets(self, tid, ids):
        self.writes.append(("untag", ids[0], tid))
        if self.lose:
            self.lose -= 1
            return
        self.assets[ids[0]]["tags"].remove(tid)

    def set_description(self, aid, text):
        self.writes.append(("desc", aid, text))
        self.assets[aid]["desc"] = text

    def list_tags(self):
        return [{"id": "t1", "value": "Nature"}]

    def delete_tag(self, tid):
        self.writes.append(("delete", tid))

    def count_assets_with_tag(self, tid):
        return sum(tid in a["tags"] for a in self.assets.values())


def _undo_db(tmp_path, rows):
    from taxonero import store
    db = store.connect(tmp_path / "u.sqlite")
    db.executemany("INSERT INTO written (kind, immich_id, asset_id, value, written_at) VALUES (?, ?, ?, ?, 1)", rows)
    db.commit()
    return db


def test_uninstall_rereads_lost_writes_and_leaves_user_text_alone(tmp_path):
    from taxonero import store
    from taxonero.sync import BLOCK_END, BLOCK_START, Syncer
    block = f"{BLOCK_START}\nx\n{BLOCK_END}"
    c = _UndoClient({"a": {"tags": ["t1", "perso"], "desc": f"Mon texte\n\n{block}"},
                     "b": {"tags": [], "desc": "  text without block  "}})   # block already removed by hand
    c.lose = 1                                                             # Immich loses the first write
    db = _undo_db(tmp_path, [("tag", "t1", "", "Nature"), ("tag_asset", "t1", "a", "Nature"),
                             ("description", "a", "a", None), ("description", "b", "b", None)])
    s = Syncer(db, c, write_gap=0)
    s.uninstall()
    assert c.assets["a"] == {"tags": ["perso"], "desc": "Mon texte"}
    assert c.assets["b"]["desc"] == "  text without block  "               # not rewritten
    assert not any(w[0] == "desc" and w[1] == "b" for w in c.writes)
    assert s.remaining == 0 and db.execute("SELECT count(*) FROM written").fetchone()[0] == 0
    assert ("delete", "t1") in c.writes
    assert store.get_state(db, store.WRITES_PAUSED) == "1"


def test_uninstall_stops_on_outage_and_keeps_traces(tmp_path):
    from taxonero import store
    from taxonero.sync import MAX_CONSECUTIVE_FAILURES, Syncer
    n = MAX_CONSECUTIVE_FAILURES + 5
    c = _UndoClient({f"p{k}": {"tags": ["t1"], "desc": ""} for k in range(n)})
    c.down = True
    db = _undo_db(tmp_path, [("tag", "t1", "", "Nature")] + [("tag_asset", "t1", f"p{k}", "Nature") for k in range(n)])
    with pytest.raises(RuntimeError, match="failures in a row"):
        Syncer(db, c, write_gap=0).uninstall()
    assert not c.writes                                                    # the tag is not deleted
    assert db.execute("SELECT count(*) FROM written").fetchone()[0] == n + 1
    assert store.get_state(db, store.WRITES_PAUSED) == "1"                 # the cycle sets nothing back in the meantime
    c.down = False
    s = Syncer(db, c, write_gap=0)                                         # relancer reprend
    s.uninstall()
    assert s.remaining == 0 and ("delete", "t1") in c.writes


def test_uninstall_keeps_tag_while_a_photo_resists(tmp_path):
    from taxonero.sync import Syncer
    c = _UndoClient({"a": {"tags": ["t1"], "desc": ""}})
    c.lose = 99
    db = _undo_db(tmp_path, [("tag", "t1", "", "Nature"), ("tag_asset", "t1", "a", "Nature")])
    s = Syncer(db, c, write_gap=0)
    s.uninstall()
    assert s.remaining == 1 and not any(w[0] == "delete" for w in c.writes)
    assert db.execute("SELECT count(*) FROM written").fetchone()[0] == 2


def test_interrupted_sync_keeps_the_photos_already_written(tmp_path):
    """A long first synchronisation cut short (dashboard setting, restart) does not start from scratch:
    each photo is recorded as soon as it is written."""
    from taxonero.sync import Syncer

    class Stop(BaseException):
        pass

    db = _sync_db(tmp_path, ["a", "b", "c"])
    im = FakeImmich(["a", "b", "c"])
    calls = []

    def checkpoint():   # 3 reads, 3 tags, then stop before the description of the 2nd photo
        calls.append(1)
        if len(calls) == 8:
            raise Stop()

    with pytest.raises(Stop):
        Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0, checkpoint=checkpoint).sync_all(full=False)
    assert [r[0] for r in db.execute("SELECT asset_id FROM asset_sync")] == ["a"]
    im.gets = 0
    st = Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False)
    assert st.assets == 2 and {r[0] for r in db.execute("SELECT asset_id FROM asset_sync")} == {"a", "b", "c"}


def test_sync_refused_in_a_later_round_is_retried(tmp_path):
    """Photo marked as synchronised in the first round then refused on re-reading: picked up at the next cycle."""
    import httpx
    from taxonero.sync import Syncer

    class RefusesSecondRead(FakeImmich):
        def get_asset(self, aid, missing_ok=False):
            if aid == "a" and self.gets >= 2:
                req = httpx.Request("GET", "http://x")
                raise httpx.HTTPStatusError("refused", request=req, response=httpx.Response(400, text="refused", request=req))
            return super().get_asset(aid, missing_ok=missing_ok)

    db = _sync_db(tmp_path, ["a"])
    st = Syncer(db, RefusesSecondRead(["a"]), write_gap=0, settle_seconds=0, verify_rounds=1).sync_all(full=False)
    assert st.failed == 1 and not db.execute("SELECT 1 FROM asset_sync").fetchone()


def test_checkpoints_count_as_activity_for_healthz(tmp_path):
    """A long synchronisation goes through stopping points without a "tick": /healthz must not think it frozen."""
    s, w = _local_worker(tmp_path)
    w.loop_started, w.last_activity = True, 0.0
    w._checkpoint()
    assert time.time() - w.last_activity < 5
    assert _web(s, w).get("/healthz").status_code == 200


def test_megadetector_checkpoint_hash_checked_before_loading(tmp_path, monkeypatch):
    """The full checkpoint is read with pickle: a file present but with another checksum is never loaded."""
    import hashlib
    import types
    from taxonero import megadetector, worker

    loaded = []
    fake = types.SimpleNamespace(load=lambda p, **k: loaded.append(p.read_bytes()) or {"model": {}},
                                 save=lambda obj, p: p.write_bytes(b"compact"))
    monkeypatch.setitem(sys.modules, "torch", fake)
    monkeypatch.setattr(megadetector, "SHA256", hashlib.sha256(b"official").hexdigest())
    fetched = []
    monkeypatch.setattr(worker, "fetch_model", lambda url, dest, sha, ua: fetched.append(1) or dest.write_bytes(b"official"))
    models = tmp_path / "models"
    models.mkdir()
    (models / f"{megadetector.VERSION}.pth").write_bytes(b"planted")
    out = megadetector.weights(models)
    assert loaded == [b"official"] and fetched == [1] and out.read_bytes() == b"compact"


def test_a_long_walk_is_not_one_burst(tmp_path):
    """A walk photographed every minute for 3 h is not a single series: 10 min at most per series.
    And even in a real burst, a confident species (92 %) is not replaced by a dominant one it gives at 3 %."""
    import json
    from taxonero import series, store
    db = store.connect(tmp_path / "s.sqlite")
    for i in range(180):   # one photo per minute, ~50 m apart
        db.execute("INSERT INTO asset (asset_id, taken_at, lat, lon, make, model) VALUES (?, ?, ?, ?, 'OM', 'OM-1')",
                   (f"p{i:03d}", f"2026-05-01T{8 + i // 60:02d}:{i % 60:02d}:00", 45 + i * 0.00045, 5.0))
    db.commit()
    series.assign(db)
    spans = db.execute("SELECT series_id, min(taken_at), max(taken_at), count(*) FROM asset GROUP BY series_id").fetchall()
    assert len(spans) == 17 and max(r[3] for r in spans) == 11   # 10 min at most: 11 photos (from 0 to 600 s)

    MERLE, ROUGEGORGE = 1, 2
    det = lambda aid, key, score, cands: db.execute(
        "INSERT INTO detection (asset_id, source, status, taxon_key, taxon_rank, score, candidates, model_key, created_at) "
        "VALUES (?, 'auto', 'pending', ?, 'species', ?, ?, ?, 0)", (aid, key, score, json.dumps(cands), key))
    for aid in ("p000", "p001", "p002", "p003"):
        det(aid, MERLE, 0.9, [{"gbif_key": MERLE, "p": 0.9}])
    det("p170", ROUGEGORGE, 0.92, [{"gbif_key": ROUGEGORGE, "p": 0.92}, {"gbif_key": MERLE, "p": 0.03}])   # 2 h 50 later
    det("p005", ROUGEGORGE, 0.92, [{"gbif_key": ROUGEGORGE, "p": 0.92}, {"gbif_key": MERLE, "p": 0.03}])   # same series
    db.commit()
    assert series.smooth(db, lambda k: {"lineage": {}}) == 0
    assert {r[0] for r in db.execute("SELECT taxon_key FROM detection WHERE asset_id IN ('p005', 'p170')")} == {ROUGEGORGE}
    # Credible candidate (the model hesitated): smoothing still applies.
    db.execute("UPDATE detection SET score = 0.55, candidates = ? WHERE asset_id = 'p005'",
               (json.dumps([{"gbif_key": ROUGEGORGE, "p": 0.55}, {"gbif_key": MERLE, "p": 0.35}]),))
    db.commit()
    assert series.smooth(db, lambda k: {"lineage": {}}) == 1
    assert db.execute("SELECT taxon_key, smoothed FROM detection WHERE asset_id = 'p005'").fetchone()[:] == (MERLE, 1)


def test_wrong_smoothing_from_before_is_undone(tmp_path):
    """Smoothing done by the old rule (3 h walk taken for a burst, without presmooth): the model
    proposal is restored, even if the photo is no longer in any series; a smoothing still justified stays."""
    import json
    from taxonero import series, store
    db = store.connect(tmp_path / "s.sqlite")
    for i in range(180):
        db.execute("INSERT INTO asset (asset_id, taken_at, lat, lon, make, model) VALUES (?, ?, ?, ?, 'OM', 'OM-1')",
                   (f"p{i:03d}", f"2026-05-01T{8 + i // 60:02d}:{i % 60:02d}:00", 45 + i * 0.00045, 5.0))
    MERLE, ROUGEGORGE = 1, 2
    det = lambda aid, key, score, cands, **kw: db.execute(
        "INSERT INTO detection (asset_id, source, status, taxon_key, taxon_rank, score, plausibility, candidates, model_key, "
        "model_rank, model_conf, smoothed, series_n, created_at) VALUES (?, 'auto', 'pending', ?, 'species', ?, ?, ?, ?, "
        "'species', ?, ?, ?, 0)", (aid, key, score, kw.get("plaus", "green"), json.dumps(cands), kw.get("model", key),
                                   kw.get("model_conf", score), kw.get("smoothed"), kw.get("series_n")))
    for aid in ("p000", "p001", "p002", "p003"):
        det(aid, MERLE, 0.9, [{"gbif_key": MERLE, "p": 0.9, "plausibility": "green"}])
    # Wrongly smoothed in the past: 2 h 50 later (p170), and in another burst with a marginal blackbird (p030).
    for aid in ("p170", "p030"):
        det(aid, MERLE, 0.03, [{"gbif_key": ROUGEGORGE, "p": 0.92, "plausibility": "amber"}, {"gbif_key": MERLE, "p": 0.03}],
            model=ROUGEGORGE, model_conf=0.92, smoothed=1, series_n=4, plaus="green")
    # Rightly smoothed (the model hesitated): kept.
    det("p005", MERLE, 0.35, [{"gbif_key": ROUGEGORGE, "p": 0.55}, {"gbif_key": MERLE, "p": 0.35}],
        model=ROUGEGORGE, model_conf=0.55, smoothed=1, series_n=4)
    db.commit()
    series.assign(db)
    assert db.execute("SELECT series_id FROM asset WHERE asset_id = 'p170'").fetchone()[0] != "p000"
    for aid in ("p031", "p032", "p033", "p034"):   # rafale de p030 : quatre merles
        det(aid, MERLE, 0.9, [{"gbif_key": MERLE, "p": 0.9}])
    db.commit()
    assert series.smooth(db, lambda k: {"lineage": {}}) == 3   # 2 restored + p005 recorded with its previous proposal
    got = {r["asset_id"]: dict(r) for r in db.execute("SELECT * FROM detection WHERE asset_id IN ('p005', 'p030', 'p170')")}
    for aid in ("p030", "p170"):
        assert (got[aid]["taxon_key"], got[aid]["score"], got[aid]["plausibility"], got[aid]["smoothed"]) == (ROUGEGORGE, 0.92, "amber", None)
    assert (got["p005"]["taxon_key"], got["p005"]["smoothed"]) == (MERLE, 1)
    assert json.loads(got["p005"]["presmooth"])["taxon_key"] == ROUGEGORGE
    assert series.smooth(db, lambda k: {"lineage": {}}) == 0   # stable from one cycle to the next


def test_analysis_pause_stops_after_current_group_and_survives_restart(tmp_path, monkeypatch):
    """Pause button: the current group finishes, the next ones wait; run_once no longer analyses; the state is kept
    from one launch to the next; resuming starts a cycle."""
    from fastapi.testclient import TestClient
    from taxonero import hardware
    from taxonero.config import Settings
    from taxonero.desktop import prepare
    from taxonero.web import create_app
    from taxonero.worker import Worker

    class Pausing:
        calls = 0

        def analyze(self, data, *a, **k):
            return []

        def analyze_many(self, items, fallback=None, groups=None):
            Pausing.calls += 1
            w.analysis_paused = True                                  # pause requested during the first group
            return [[] for _ in items]

    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off", gpu_batch=4)
    w = Worker(s, analyzer=Pausing())
    monkeypatch.setattr(hardware, "resolve", lambda wanted: ("cuda", "gpu_found"))
    w._device = "cuda"
    w.client.thumbnail = lambda aid, size: b"ok"
    for i in range(10):
        w.db.execute("INSERT INTO asset (asset_id, file_name) VALUES (?, ?)", (f"p{i}", f"p{i}.jpg"))
    w.db.commit()
    w.analyze()
    assert Pausing.calls == 1
    assert w.db.execute("SELECT count(*) FROM asset WHERE analyzed_at IS NOT NULL").fetchone()[0] == 4
    for step in ("check", "scan", "reconcile", "apply_skips", "refresh_taxa", "refresh_places"):
        monkeypatch.setattr(w, step, lambda: 0)
    monkeypatch.setattr(w, "check", lambda: True)
    report = w.run_once(manual=True)                                 # paused: nothing analysed, even by hand
    assert report["analyzed"] == 0 and Pausing.calls == 1

    d = prepare(Settings(data_dir=tmp_path / "bureau"))
    dw = Worker(d)
    started = []
    monkeypatch.setattr(dw, "start_manual", lambda: started.append(1) or True)
    c = TestClient(create_app(d, dw, token="t"), base_url="http://127.0.0.1:8765")
    c.get("/?t=t", follow_redirects=False)
    assert c.post("/api/analysis/pause", json={"paused": True}).json() == {"paused": True}
    assert c.get("/api/sync/status").json()["analysis_paused"] is True
    assert Worker(d).analysis_paused                                 # restart: still paused
    assert c.post("/api/analysis/pause", json={"paused": False}).json() == {"paused": False} and started == [1]
    assert not Worker(d).analysis_paused


def test_pause_and_resume_in_the_running_loop(tmp_path, monkeypatch):
    """Real loop: the pause stops the analysis in the middle of the queue (the rest waits), resuming starts right away a
    cycle that finishes the queue, even outside the time window."""
    import threading
    import time as _time
    from taxonero.config import Settings
    from taxonero.worker import Worker

    class Slow:
        def analyze(self, data, *a, **k):
            _time.sleep(0.02)
            return []

    s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off", batch_size=5,
                 analysis_window="03:00-03:01", gbif_local=False)
    w = Worker(s, analyzer=Slow())
    w.client.thumbnail = lambda aid, size: b"ok"
    for step in ("scan", "reconcile", "apply_skips", "refresh_taxa", "refresh_places", "prune", "sync", "prefetch"):
        monkeypatch.setattr(w, step, lambda *a, **k: 0)
    monkeypatch.setattr(w, "check", lambda: True)
    monkeypatch.setattr(w, "_watch_idle_models", lambda: None)
    for i in range(60):
        w.db.execute("INSERT INTO asset (asset_id, file_name, taken_at) VALUES (?, ?, '2024-01-01')", (f"p{i}", f"p{i}.jpg"))
    w.db.commit()
    done = lambda: w.db.execute("SELECT count(*) FROM asset WHERE analyzed_at IS NOT NULL").fetchone()[0]
    threading.Thread(target=w.loop, daemon=True).start()
    _time.sleep(0.3)
    assert done() == 0                                   # outside the time window: the loop does not analyse
    assert w.start_manual()
    for _ in range(500):
        if done() >= 5:
            break
        _time.sleep(0.02)
    w.pause_analysis(True)
    _time.sleep(0.5)
    paused_at = done()
    _time.sleep(0.5)
    assert 0 < paused_at < 60 and done() == paused_at    # nothing gets analysed any more
    w.pause_analysis(False)                              # cycle perhaps still running: restarted when it ends
    for _ in range(300):
        if done() == 60:
            break
        _time.sleep(0.02)
    assert done() == 60


def test_prefetch_stops_on_network_outage_with_one_line(tmp_path, monkeypatch, caplog):
    """Network down while storing locally: one warning line, without a trace, and the rest at the next cycle
    (before: a full trace per taxon)."""
    import logging
    import httpx
    from taxonero import ranges
    from taxonero.config import Settings
    from taxonero.worker import Worker

    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, gbif_local=False))
    w.db.execute("INSERT INTO asset (asset_id, file_name) VALUES ('a', 'a.jpg')")
    for k in (1, 2, 3):
        w.db.execute("INSERT INTO detection (asset_id, status, taxon_key, taxon_rank, source, created_at) VALUES ('a', 'confirmed', ?, 'species', 'bioclip', '2026-01-01')", (k,))
    w.db.commit()
    calls = []
    monkeypatch.setattr(w.tx, "match", lambda name: None)
    monkeypatch.setattr(ranges, "cached", lambda db, key: None)
    monkeypatch.setattr(ranges, "fetch", lambda tx, key: calls.append(key) or (_ for _ in ()).throw(httpx.ConnectError("Name or service not known")))
    with caplog.at_level(logging.WARNING):
        w.prefetch()
    # Only the lines of this prefetch: a dev server left by the browser tests may log in the meantime.
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING and "local data" in r.getMessage()]
    assert len(calls) == 1 and len(warnings) == 1 and not warnings[0].exc_info
    assert "resumed at the next cycle" in warnings[0].getMessage()


def test_desktop_folder_picker_goes_through_the_server(tmp_path):
    """Desktop: "Browse…" goes through /api/desktop/pick (window.pywebview.api, created with new Function, is refused
    by the CSP); session token required; elsewhere, no button and 404."""
    from fastapi.testclient import TestClient
    from taxonero.config import Settings
    from taxonero.desktop import prepare
    from taxonero.web import create_app
    from taxonero.worker import Worker

    class Picker:
        def pick_folder(self):
            return "/home/moi/Photos"

        def pick_file(self, suffix, start=""):
            return f"{start or '/x'}/library{suffix}"

    d = prepare(Settings(data_dir=tmp_path / "bureau"))
    c = TestClient(create_app(d, Worker(d), token="t", picker=Picker()), base_url="http://127.0.0.1:8765")
    assert c.post("/api/desktop/pick", json={"kind": "folder"}).status_code == 401   # without the token
    c.get("/?t=t", follow_redirects=False)
    assert c.get("/api/status").json()["can_pick"] is True
    assert c.post("/api/desktop/pick", json={"kind": "folder"}).json() == {"path": "/home/moi/Photos"}
    assert c.post("/api/desktop/pick", json={"kind": "file", "suffix": ".db", "start": "/a"}).json() == {"path": "/a/library.db"}
    s = prepare(Settings(data_dir=tmp_path / "sans"))
    c2 = TestClient(create_app(s, Worker(s), token="u"), base_url="http://127.0.0.1:8765")
    c2.get("/?t=u", follow_redirects=False)
    assert c2.get("/api/status").json()["can_pick"] is False
    assert c2.post("/api/desktop/pick", json={"kind": "folder"}).status_code == 404


def test_pause_while_models_load_frees_them(tmp_path, monkeypatch):
    """Pause during model loading (download of several GB): the cycle does not wait for the end of the
    loading, and the models do not stay in memory once loaded (before: kept until resuming)."""
    import time as _time
    from taxonero import worker as wm
    from taxonero.config import Settings
    from taxonero.worker import Worker

    class Slow:
        timings = {}

        def analyze(self, *a, **k):
            return []

    def slow_load(self):
        _time.sleep(3.0)
        with self._analyzer_lock:
            self._analyzer, self._device = Slow(), "cpu"
            return self._analyzer

    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, auto_confirm="off", gbif_local=False))
    for step in ("scan", "reconcile", "apply_skips", "refresh_taxa", "refresh_places", "prune", "sync", "prefetch", "backup"):
        monkeypatch.setattr(w, step, lambda *a, **k: 0)
    monkeypatch.setattr(w, "check", lambda: True)
    monkeypatch.setattr(wm.Worker, "analyzer", property(slow_load))
    monkeypatch.setattr(wm.hardware, "release", lambda d: None)
    w.db.execute("INSERT INTO asset (asset_id, file_name, taken_at) VALUES ('p', 'p.jpg', '2024-01-01')")
    w.db.commit()
    assert w.start_manual()
    _time.sleep(0.3)
    assert w.progress["step"] == "models"
    w.pause_analysis(True)
    _time.sleep(1.5)
    assert not w.progress["running"]          # the cycle finished without waiting for the loading
    _time.sleep(2.0)
    assert not w.models_loaded                # loaded then removed right away


def test_local_folder_metadata_found_with_windows_paths(tmp_path, monkeypatch):
    """On Windows, ExifTool returns SourceFile with / instead of \\: date, camera and GPS must still
    be attached to the photo (otherwise no sorting by date, no series, no geographic check)."""
    from taxonero.sources import files
    from taxonero.sources.local import LocalFolder

    root = tmp_path / "C:\\Photos"          # simulated "Windows" path: \\ in the folder name
    (root / "sortie").mkdir(parents=True)
    (root / "sortie" / "a.jpg").write_bytes(b"x")
    monkeypatch.setattr(files, "WINDOWS", True)

    class FakeExifTool:
        def read(self, paths, tags):
            return [{"SourceFile": p.replace("\\", "/"), "DateTimeOriginal": "2024:05:01 08:30:00", "Make": "OM",
                     "Model": "OM-1", "GPSLatitude": 45.5, "GPSLongitude": 6.1} for p in paths]

        def close(self):
            pass

    data = tmp_path / "data"
    data.mkdir()
    src = LocalFolder(root, data)
    src.et = FakeExifTool()
    src.db.execute("INSERT INTO file VALUES (?, 'sortie/a.jpg', ?, ?, '{}')",   # read before the fix: empty
                   (src.asset_id("sortie/a.jpg"), *(lambda st: (st.st_size, st.st_mtime_ns))((root / "sortie" / "a.jpg").stat())))
    (a,) = list(src.iter_assets(updated_after="2000-01-01"))   # unchanged file, but read again
    assert a["exifInfo"]["dateTimeOriginal"] == "2024-05-01T08:30:00"
    assert (a["exifInfo"]["make"], a["exifInfo"]["latitude"]) == ("OM", 45.5)
    src.close()


def test_progress_of_tag_writing_and_folder_scan(tmp_path):
    """Dashboard progress: tag writing goes from 0 to 3 units per photo (read, tags, description), deleted photos
    included; a folder scan counts every file walked, unchanged ones too, against a total known in advance."""
    from taxonero.sources.local import LocalFolder
    from taxonero.sync import Syncer
    db = _sync_db(tmp_path, ["a", "b", "gone"])
    seen = []
    Syncer(db, FakeImmich(["a", "b"], gone=["gone"]), write_gap=0, settle_seconds=0, verify_rounds=1,
           progress=lambda done, total, phases: seen.append((done, total, phases))).sync_all(full=False)
    assert seen[0] == (0, 9, 3) and seen[-1] == (9, 9, 3)
    assert [d for d, _, _ in seen] == sorted(d for d, _, _ in seen)   # never goes back (second round not counted)

    root = tmp_path / "photos"
    (root / "sub").mkdir(parents=True)
    for name in ("a.jpg", "sub/b.jpg", "sub/notes.txt"):
        (root / name).write_bytes(b"x")
    data = tmp_path / "data"
    data.mkdir()
    src = LocalFolder(root, data)
    ticks = []
    src.on_file = lambda: ticks.append(1)
    assert src.count_files() == 2
    list(src.iter_assets(with_exif=False))
    assert len(ticks) == 2
    src.close()


def _gbif_occurrences(counts, rank=lambda key: "SPECIES", limit=1000, refuse=None):
    """GBIF occurrence searches on counts {(taxon, "5" | "1" | "fossil" | "world"): n}, cut like the real ones: a facet has at
    most limit values, whatever is asked. Returns (Taxonomy, searches received)."""
    from taxonero import store
    from taxonero.taxonomy import FACETS, Taxonomy
    asked = []

    def answer(req):
        p, path = req.url.params, req.url.path
        if path.endswith("/species/match"):
            return httpx.Response(200, json={"usageKey": int(p["name"].split()[1]), "matchType": "EXACT"})
        if "/species/" in path:
            key = int(path.rsplit("/", 1)[1])
            return httpx.Response(200, json={"key": key, "rank": rank(key)})
        asked.append(p)
        if "facet" in p and refuse and refuse[0]:
            return httpx.Response(refuse[0])
        south, north = map(float, p.get("decimalLatitude", "0,0").split(","))
        where = "fossil" if p["basisOfRecord"] == "FOSSIL_SPECIMEN" else {10: "5", 2: "1", 0: "world"}[round(north - south)]
        found = {k: n for (k, w), n in counts.items() if w == where and str(k) in p.get_list("taxonKey")}
        body = {"count": sum(found.values())}
        if "facet" in p:
            top = sorted(found.items(), key=lambda x: -x[1])[:min(limit, int(p["facetLimit"]))]
            body["facets"] = [{"field": FACETS["SPECIES"], "counts": [{"name": str(k), "count": n} for k, n in top]}]
        return httpx.Response(200, json=body)
    tx = Taxonomy(store.connect(":memory:"))
    tx.min_interval, tx.http = 0, httpx.Client(transport=httpx.MockTransport(answer))
    return tx, asked


def test_presence_of_all_the_candidates_in_one_search():
    """One search for the candidates of a photo, never the list of the species of the area (GBIF cuts it at 1,000 without
    saying so: common local species were taken for absent). Absent ones cost no search of their own."""
    tx, asked = _gbif_occurrences({(1, "5"): 4179, (1, "1"): 33, (2, "5"): 12, (3, "5"): 60, (3, "1"): 9},
                                  rank=lambda k: "SUBSPECIES" if k == 3 else "SPECIES")
    names = [(f"Aa {k}", None) for k in (1, 2, 3, 4)]
    tx.prefetch_candidates(names, 46.07, 11.12)
    together = [p.get_list("taxonKey") for p in asked if "facet" in p]
    assert together == [["1", "2", "4"], ["1", "2"]]                        # region, then nearby for those present
    assert [p["taxonKey"] for p in asked if "facet" not in p] == []         # a single one is left to the normal path
    assert [tx.geo(k, 46.07, 11.12)[0] for k in (1, 2, 3, 4)] == ["green", "amber", "green", "red"]
    assert [p["taxonKey"] for p in asked if "facet" not in p] == ["3", "3"] and len(asked) == 4
    tx.prefetch_candidates(names, 45.8, 10.9)                               # same area: nothing more
    assert tx.occurrences_near(4, 45.8, 10.9, 5.0) == 0 and len(asked) == 4


def test_cut_answer_is_never_taken_for_an_absence():
    """The counts do not add up to the total: what is missing from the list is searched on its own."""
    tx, asked = _gbif_occurrences({(1, "5"): 900, (2, "5"): 114, (2, "1"): 114}, limit=1)
    tx.prefetch_candidates([("Aa 1", None), ("Aa 2", None), ("Aa 3", None)], 46.0, 11.0)
    assert [tx.occurrences_near(k, 46.0, 11.0, 5.0) for k in (1, 2, 3)] == [900, 114, 0]
    assert tx.geo(2, 46.0, 11.0)[0] == "green"


def test_lists_kept_by_the_versions_before_are_deleted():
    tx, _ = _gbif_occurrences({})
    old = "https://api.gbif.org/v1/occurrence/search?limit=0&decimalLatitude=45.00%2C47.00&facet=speciesKey&facet=genusKey&facetLimit=500000&facetMincount=1"
    season = "https://api.gbif.org/v1/occurrence/search?taxonKey=1&limit=0&facet=month&facetLimit=12"
    tx.db.executemany("INSERT INTO http_cache VALUES (?, '{}', ?)", [(old, time.time()), (season, time.time())])
    assert tx.forget_old() == 1 and [r[0] for r in tx.db.execute("SELECT url FROM http_cache")] == [season]


def test_two_phase_analysis_frees_the_models_before_the_geographic_check(tmp_path, monkeypatch):
    """run_once: the AI part ("ai" thread, its own connection) and the geographic check run at the same time; when
    the AI part is over the models are released and the check finishes alone. Same detections as the analysis in
    one go, two progress counters, nothing left waiting. An AI result kept across a restart is checked without
    running the models again."""
    import io as _io
    import threading
    import time
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.pipeline import Analyzer, Candidate
    from taxonero.worker import Worker

    class Det:
        providers = ["CPUExecutionProvider"]
        def detect(self, image):
            return [Box(.1, .1, .5, .5, .95, "animal", None, "md")]
    class Clf:
        calls, slow = 0, 0.0
        def classify(self, images):
            Clf.calls += 1
            time.sleep(Clf.slow)
            return [[Candidate("Vulpes vulpes", .7, {"kingdom": "Animalia", "genus": "Vulpes"}),
                     Candidate("Vulpes velox", .2, {"kingdom": "Animalia", "genus": "Vulpes"})] for _ in images]
    def jpeg():
        b = _io.BytesIO(); Image.new("RGB", (300, 200), (90, 120, 60)).save(b, "JPEG"); return b.getvalue()

    def worker(name, n=5):
        s = Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path / name, auto_confirm="off",
                     gbif_local=False, open_detector=False)
        s.data_dir.mkdir()
        w = Worker(s, analyzer=Analyzer(Det(), Clf(), None))
        w.client.thumbnail = lambda aid, size="preview": jpeg()
        w.client.original = lambda aid: None   # no original: the subject is identified on the preview
        for i in range(n):
            w.db.execute("INSERT INTO asset (asset_id, file_name, taken_at, kind, people) VALUES (?, ?, ?, 'IMAGE', 0)",
                         (f"p{i}", f"p{i}.jpg", f"2024-01-{i + 1:02d}"))
        w.db.commit()
        return w
    dets = lambda w: sorted(tuple(r) for r in w.db.execute("SELECT asset_id, taxon_rank, round(score, 6), status FROM detection"))

    one = worker("one", 12)
    assert one.analyze() == 12

    two = worker("two", 12)
    for step in ("check", "scan", "reconcile", "apply_skips", "refresh_taxa", "refresh_places", "prune", "sync", "prefetch", "backup"):
        monkeypatch.setattr(two, step, lambda *a, **k: 0)
    monkeypatch.setattr(two, "check", lambda: True)
    unloads, overlap, threads = [], [], set()
    monkeypatch.setattr(two, "unload_models", lambda: unloads.append(two.progress.get("active")))
    monkeypatch.setattr(type(two), "decider", two.decider)      # the analyser of this test, without GBIF
    two._device = "cpu"
    real_decide, real_analyze = two.decide, two.analyze
    monkeypatch.setattr(two, "analyze", lambda *a, **k: threads.add(threading.current_thread().name) or real_analyze(*a, **k))
    seen = []
    def decide(*a, **k):
        n = real_decide(*a, **k)
        if two.progress.get("phases"):
            seen.append([p[:2] for p in two.progress["phases"].values()])
        if n and two.progress.get("active") == ["analyze", "geo"]:
            overlap.append(n)   # photos checked while the AI part was still running
        return n
    monkeypatch.setattr(two, "decide", decide)
    two.s.batch_size, two.s.gpu_batch, Clf.slow = 2, 1, 0.2   # small batches: both phases have work at once
    report = two.run_once(manual=True)
    assert (report["inferred"], report["analyzed"]) == (12, 12)
    assert threads == {"ai"} and overlap                       # AI in its thread, the check alongside
    assert unloads and unloads[0] == ["geo"]                   # on the CPU, models released once the AI part is over
    assert dets(two) == dets(one) and dets(two)
    assert two.db.execute("SELECT count(*) FROM inferred").fetchone()[0] == 0 and two.pending_analysis() == 0
    assert seen[-1] == [[12, 12], [12, 12]]                     # both counters complete

    # Dashboard setting during the cycle (Interrupted): the AI thread stops too, nothing half done, the next
    # cycle resumes where it was.
    for i in range(20, 30):
        two.db.execute("INSERT INTO asset (asset_id, file_name, taken_at, kind, people) VALUES (?, ?, ?, 'IMAGE', 0)",
                       (f"p{i}", f"p{i}.jpg", f"2024-02-{i - 19:02d}"))
    two.db.commit()
    stop_after = [1]
    def stopping(*a, **k):
        n = real_decide(*a, **k)
        if n:
            stop_after[0] -= 1
            if stop_after[0] == 0:
                two._stop.set()
        return n
    monkeypatch.setattr(two, "decide", stopping)
    report = two.run_once(manual=True)
    assert report.get("interrupted") and not [t for t in threading.enumerate() if t.name == "ai"]
    two._stop.clear()
    monkeypatch.setattr(two, "decide", real_decide)
    report = two.run_once(manual=True)
    assert two.pending_analysis() == 0 and two.db.execute("SELECT count(*) FROM inferred").fetchone()[0] == 0
    assert len({r[0] for r in two.db.execute("SELECT asset_id FROM detection")}) == 22

    # AI result stored, then a restart: only the geographic check is left.
    Clf.slow = 0
    two.db.execute("UPDATE asset SET analyzed_at = NULL WHERE asset_id = 'p0'")
    two.db.execute("INSERT INTO inferred VALUES ('p0', ?, 0)", (Analyzer.pack(two._analyzer.infer_many([(jpeg(), None, None, None)])[0]),))
    two.db.commit()
    calls = Clf.calls
    assert Worker(two.s, analyzer=two._analyzer).pending_geo() == 1
    assert two.decide() == 1 and Clf.calls == calls and two.pending_analysis() == 0


def test_fossil_test_of_all_the_candidates():
    """Extinct species: a living species with a few fossils is settled by its field observations around the photo; only one
    with fossils and almost no observation nearby needs those of the whole world."""
    tx, asked = _gbif_occurrences({(1, "5"): 40, (1, "1"): 4, (2, "5"): 5000, (2, "1"): 50, (2, "fossil"): 917, (3, "fossil"): 28,
                                   (4, "fossil"): 30, (4, "world"): 7000})
    tx.prefetch_candidates([(f"Aa {k}", None) for k in (1, 2, 3, 4)], 45.0, 5.0, fossils=True)
    n = len(asked)
    assert n == 4 and all("facet" in p for p in asked)                       # region, fossils, nearby, world
    assert asked[-1].get_list("taxonKey") == ["3", "4"]
    assert [tx.fossil_only(k, 45.0, 5.0) for k in (1, 2, 3, 4)] == [False, False, True, False]
    assert len(asked) == n
    assert not tx.fossil_only(1) and len(asked) == n                         # without a place: no fossil, nothing more


@pytest.mark.parametrize("code", [400, 429])
def test_search_of_several_taxa_refused_falls_back_to_one_each(monkeypatch, code):
    """Same counts one by one, the analysis goes on. Not tried again: for good when GBIF does not accept it, for
    TOGETHER_COOLDOWN when it is busy."""
    monkeypatch.setattr("time.sleep", lambda s: None)
    refuse = [code]
    tx, asked = _gbif_occurrences({(1, "5"): 30, (1, "1"): 5, (2, "5"): 20}, refuse=refuse)
    together = lambda: sum("facet" in p for p in asked)
    names = [("Aa 1", None), ("Aa 2", None)]
    tx.prefetch_candidates(names, 45.0, 5.0)
    assert [tx.geo(k, 45.0, 5.0)[0] for k in (1, 2)] == ["green", "amber"]
    n, refuse[0] = together(), None
    tx.prefetch_candidates(names, 46.0, 5.0)
    assert together() == n
    if code == 429:
        assert 0 < tx._alone_until - time.monotonic() <= 600
        tx._alone_until = 0.0
        tx.prefetch_candidates(names, 47.0, 5.0)
        assert together() > n
    else:
        assert tx._alone_until == float("inf")


def test_requeue_failed_drops_their_waiting_ai_results(tmp_path):
    from taxonero.config import Settings
    from taxonero.worker import MAX_FAILURES, Worker, requeue
    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, gbif_local=False))
    w.db.execute("INSERT INTO asset (asset_id, file_name, fail_count) VALUES ('a', 'a.jpg', ?), ('b', 'b.jpg', 0)", (MAX_FAILURES,))
    w.db.execute("INSERT INTO inferred VALUES ('a', x'00', 0), ('b', x'00', 0)")
    assert requeue(w.db, "failed") == 1
    assert [r[0] for r in w.db.execute("SELECT asset_id FROM inferred")] == ["b"]


def test_installer_retries_a_step_and_falls_back_to_cpu_only_for_pytorch(tmp_path, monkeypatch):
    """Desktop launcher: a uv step that fails once (Windows: file locked by the antivirus or by a closing
    Taxonero) is tried again; only a PyTorch failure leads to the CPU build; everything goes to install.log."""
    import importlib.util
    import subprocess
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("bootstrap", Path(__file__).parent.parent / "packaging" / "bootstrap.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    monkeypatch.setattr(b, "online", lambda: True)
    monkeypatch.setattr(b, "LOG", tmp_path / "install.log")
    calls, failures = [], {}

    def stream(cmd, env, ui):
        step = "venv" if cmd[1] == "venv" else "torch" if any(c.startswith("torch") for c in cmd) else "app"
        calls.append(step)
        b.log_line(" ".join(cmd))
        if failures.get(step, 0) > 0:
            failures[step] -= 1
            raise subprocess.CalledProcessError(2, cmd[0])
    monkeypatch.setattr(b, "stream", stream)
    ui = type("UI", (), {"step": lambda *a: None, "line": lambda *a: None})()
    install = lambda variant: b.install(tmp_path, variant, tmp_path / "x.whl", ui)

    failures["venv"] = 1
    install("cu130")
    assert calls == ["venv", "venv", "torch", "app"]
    calls.clear(); failures["torch"] = 3
    with pytest.raises(b.TorchFailed):
        install("cu130")
    calls.clear(); failures["app"] = 3
    with pytest.raises(subprocess.CalledProcessError):
        install("cu130")
    assert calls == ["venv", "torch", "app", "app", "app"]
    assert "venv" in (tmp_path / "install.log").read_text()


def _bootstrap():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("bootstrap", Path(__file__).parent.parent / "packaging" / "bootstrap.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    return b


@pytest.mark.parametrize("fr", [True, False])
def test_installer_without_a_connection(tmp_path, monkeypatch, capsys, fr):
    """First launch offline: a simple sentence at once, no CPU attempt; the messages of uv stay in install.log."""
    import subprocess
    b = _bootstrap()
    said = "Connexion Internet nécessaire pour la première installation" if fr else "Internet connection needed for the first installation"
    monkeypatch.setattr(b, "FR", fr)
    monkeypatch.setattr(b, "LOG", tmp_path / "install.log")
    monkeypatch.setattr(b, "online", lambda: False)
    pauses, calls = [], []
    monkeypatch.setattr(b.time, "sleep", pauses.append)

    def stream(cmd, env, ui):
        calls.append(cmd[1])
        b.log_line("error: dns error")
        raise subprocess.CalledProcessError(2, cmd[0])
    monkeypatch.setattr(b, "stream", stream)
    ui = b.ConsoleUI()
    with pytest.raises(SystemExit):
        ui.run(lambda: b.install(tmp_path, "cu130", tmp_path / "x.whl", ui), "intro")
    assert calls == ["venv"] and not pauses
    out = capsys.readouterr().out
    assert said in out and "dns error" not in out and "install.log" in out
    assert "dns error" in (tmp_path / "install.log").read_text()

    # Connection lost later: tried again as before, then said, and not taken for a PyTorch without a CPU build.
    def later(cmd, env, ui):
        if cmd[1] != "venv":
            stream(cmd, env, ui)
    monkeypatch.setattr(b, "stream", later)
    calls.clear()
    with pytest.raises(b.Offline):
        b.install(tmp_path, "cu130", tmp_path / "x.whl", ui)
    assert calls == ["pip"] * 3 and pauses == [5, 15]
    (tmp_path / "installed.json").write_text("{}")   # an update, not a first installation
    with pytest.raises(b.Offline, match="mise à jour" if fr else "update"):
        b.install(tmp_path, "cu130", tmp_path / "x.whl", ui)


def test_update_without_a_connection_keeps_the_installed_version(tmp_path, monkeypatch):
    """Offline, "uv venv --clear" succeeds when its Python is already there: the version in place would be erased, and
    nothing could be installed instead. Checked before touching it; Try again then does the update."""
    b = _bootstrap()
    old = tmp_path / "venv" / "bin" / "python"
    old.parent.mkdir(parents=True)
    old.write_text("0.6.0")
    (tmp_path / "installed.json").write_text('{"wheel": "taxonero-0.6.0"}')
    connected, calls = [False], []
    monkeypatch.setattr(b, "online", lambda: connected[0])
    monkeypatch.setattr(b.time, "sleep", lambda s: None)

    def stream(cmd, env, ui):   # like uv: the environment is made again without a connection, the packages need one
        calls.append(cmd[1])
        if cmd[1] == "venv":
            old.write_text("empty")
        elif not connected[0]:
            raise b.subprocess.CalledProcessError(2, cmd[0])
    monkeypatch.setattr(b, "stream", stream)
    update = lambda: b.install(tmp_path, "cpu", tmp_path / "x.whl", b.ConsoleUI())
    for _ in range(2):   # Try again while still offline: same answer
        with pytest.raises(b.Offline):
            update()
        assert old.read_text() == "0.6.0" and not calls
    connected[0] = True
    update()
    assert calls == ["venv", "pip", "pip"]


def test_installer_tells_offline_from_a_server_that_refuses(monkeypatch):
    import ssl
    import urllib.error
    b = _bootstrap()

    def answer(e):
        def urlopen(*a, **k):
            raise e
        monkeypatch.setattr(b.urllib.request, "urlopen", urlopen)
        return b.online()
    assert not answer(urllib.error.URLError(OSError("Temporary failure in name resolution")))
    assert not answer(TimeoutError())
    assert answer(urllib.error.HTTPError("https://pypi.org/", 403, "Forbidden", {}, None))
    assert answer(urllib.error.URLError(ssl.SSLCertVerificationError("unable to get local issuer certificate")))


def test_installed_programs_do_not_load_the_libraries_of_the_launcher(monkeypatch):
    b = _bootstrap()
    monkeypatch.setattr(b.sys, "platform", "linux")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI1")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    assert b.child_env()["LD_LIBRARY_PATH"] == "/tmp/_MEI1"          # not frozen: untouched
    monkeypatch.setattr(b.sys, "frozen", True, raising=False)
    assert "LD_LIBRARY_PATH" not in b.child_env()
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/lib")
    assert b.child_env()["LD_LIBRARY_PATH"] == "/opt/lib" and "LD_LIBRARY_PATH_ORIG" not in b.child_env()


def test_gpu_batch_adapts_to_memory_and_shrinks_after_out_of_memory(monkeypatch):
    """Photos per GPU pass from its memory (8 for 12 GB, 16 for 24 GB, 1 on the CPU); a batch that runs out of
    memory is done one by one, with the same results, and the automatic size is halved for the rest of the run."""
    from taxonero import hardware
    from taxonero.pipeline import on_gpu_batch
    monkeypatch.setattr(hardware, "OOM_EVENTS", 0)
    assert [hardware.auto_batch("cuda", g) for g in (12, 24, 6, 80)] == [8, 16, 4, 32]
    assert hardware.auto_batch("cpu", 12) == 1 and hardware.auto_batch("mps", None) == 8

    def batch(images):
        if len(images) > 2:
            raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")
        return [i * 10 for i in images]
    assert on_gpu_batch(batch, lambda i: i * 10, [1, 2, 3, 4]) == [10, 20, 30, 40]
    assert hardware.OOM_EVENTS == 1 and hardware.auto_batch("cuda", 12) == 4
    with pytest.raises(RuntimeError, match="other"):
        on_gpu_batch(lambda images: (_ for _ in ()).throw(RuntimeError("other")), lambda i: i, [1, 2])


def test_tags_are_written_while_the_analysis_goes_on(tmp_path):
    """Photos confirmed by the geographic check get their tags from the "tags" thread (its own connection) as they
    come; a photo without a confirmed detection is not sent; the next sync has nothing left to write for them."""
    from taxonero.config import Settings
    from taxonero.sync import Syncer
    from taxonero.worker import Worker, _TagWriter

    _sync_db(tmp_path, ["a", "b"]).close()
    (tmp_path / "s.sqlite").rename(tmp_path / "taxonero.sqlite")   # the worker's database
    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, gbif_local=False))
    w.db.execute("INSERT INTO asset (asset_id) VALUES ('c')")   # analysed, nothing confirmed
    w.db.commit()
    im = FakeImmich(["a", "b", "c"])
    im.write_gap, im.writable, w.client = 0, True, im
    w.progress["phases"] = {"analyze": [0, 0, 0], "geo": [0, 0, 0]}
    tags = _TagWriter(w)
    tags.add(["a", "c"])
    tags.add(["b"])
    tags.finish()
    assert tags.done == 2 and w.progress["phases"]["tags"][:2] == [2, 2]
    assert all(t["value"].endswith("Parus major") for a in ("a", "b") for t in im.assets[a]["tags"])
    assert not im.assets["c"]["tags"]
    im.gets = 0
    assert Syncer(w.db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(full=False).assets == 0


def test_sync_keeps_no_write_transaction_open_while_calling_immich(tmp_path):
    """The tags are written alongside the analysis: a slow Immich must not keep the database locked for the other
    threads (each write to the database is committed before the next call to Immich)."""
    import threading
    import time
    from taxonero import store
    from taxonero.sync import Syncer
    db = _sync_db(tmp_path, ["a"])

    class Slow(FakeImmich):
        def bulk_tag(self, tag_ids, asset_ids):
            time.sleep(1.5)
            return super().bulk_tag(tag_ids, asset_ids)
    im = Slow(["a"])
    t = threading.Thread(target=lambda: Syncer(db, im, write_gap=0, settle_seconds=0, verify_rounds=0).sync_all(asset_ids=["a"], full=False))
    t.start()
    other = store.connect(tmp_path / "s.sqlite")
    other.execute("PRAGMA busy_timeout = 200")   # a write that waits for Immich fails here
    while t.is_alive():
        other.execute("INSERT OR REPLACE INTO inferred VALUES ('x', x'00', 0)")
        other.commit()
        time.sleep(0.05)
    assert [x["value"] for x in im.assets["a"]["tags"]] == ["Nature/Aves/Paridae/Parus/Parus major"]


def test_window_icon_is_an_ico_on_windows():
    """WinForms only reads .ico files: the PNG closed the Windows application at start (ArgumentException in a .NET
    thread, no message). Every platform gets an existing file of the format it reads."""
    from PIL import Image
    from taxonero.desktop import window_icon
    for platform, fmt in (("win32", "ICO"), ("linux", "PNG"), ("darwin", "PNG")):
        path = Path(window_icon(platform))
        assert path.is_file() and Image.open(path).format == fmt
    with Image.open(window_icon("win32")) as ico:
        assert {(16, 16), (32, 32), (256, 256)} <= set(ico.info["sizes"])


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_exiftool_many_errors_do_not_block(tmp_path):
    """A batch with many errors (unreadable or vanished files): ExifTool's error output was read only after its
    standard output, its pipe filled up and both sides waited for ever (the scan of the folder never ended)."""
    import threading
    from taxonero.sources.exiftool import ExifTool
    et, out = ExifTool(), {}
    missing = [str(tmp_path / f"{'x' * 200}-{i:03d}.jpg") for i in range(400)]   # ~130 KB of error lines

    def read():
        out["first"] = et.run("-j", "-n", "-q", "-q", "-ec", "-DateTimeOriginal", *missing)
        et.write(str(tmp_path / "b.xmp"), ["-XMP-dc:Description=after"])
        out["after"] = et.read([str(tmp_path / "b.xmp")], ["XMP-dc:Description"])
    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    worker.join(60)
    try:
        assert not worker.is_alive(), "ExifTool blocked"
        assert out["first"][1].count("File not found") == 400
        assert out["after"][0]["Description"] == "after"   # the next commands are not mixed up with these errors
    finally:
        if worker.is_alive():
            et._proc.kill()
        else:
            et.close()


def test_exiftool_found_in_the_installer_copy_without_the_launcher(tmp_path, monkeypatch):
    """Started by hand (python -m taxonero desktop), without TAXONERO_EXIFTOOL from the launcher: the copy the
    installer keeps in <data>/runtime/exiftool is used before the PATH."""
    from taxonero.sources import exiftool
    monkeypatch.delenv("TAXONERO_EXIFTOOL", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(exiftool.shutil, "which", lambda name: None)
    assert exiftool.command() is None
    exe = tmp_path / "runtime" / "exiftool" / "exiftool.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert exiftool.command() == [str(exe)]
    other = tmp_path / "launcher"
    other.mkdir()
    (other / "exiftool.exe").write_bytes(b"")
    monkeypatch.setenv("TAXONERO_EXIFTOOL", str(other))                      # the launcher's folder comes first
    assert exiftool.command() == [str(other / "exiftool.exe")]


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_two_folders_as_two_sources(tmp_path, gps_photo):
    """Several sources: a folder added next to the main one. Same file name in both (no id clash), each photo read
    and written in its own source, records kept per source, deletions checked per source; removing the source hides
    its photos, adding it again brings them back with their reviews, and a restart reopens it."""
    import json
    import shutil
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.pipeline import Analysis, Box, Candidate, Decision
    from taxonero.worker import Worker

    src = gps_photo
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    for d in (a_dir, b_dir):
        d.mkdir()
        shutil.copy(src, d / "img.jpg")
        old = __import__("time").time() - 3600   # changed an hour ago (otherwise left alone for 10 min)
        __import__("os").utime(d / "img.jpg", (old, old))

    class Fake:
        def analyze(self, data, lat=None, lon=None, original=None, fallback=None, groups=None):
            c = Candidate("Circus hudsonius", .9, {"kingdom": "Animalia"}, 1, "Circus hudsonius", posterior=.9, prior=.9)
            return [Analysis(Box(.1, .1, .5, .5, .9, "animal"), Decision(1, "Circus hudsonius", "species", .9, .8, "green", [c]))]

    s = Settings(source="local", photos_dir=a_dir, data_dir=tmp_path / "data", dry_run=False, auto_confirm="off", gbif_local=False)
    s.data_dir.mkdir()
    w = Worker(s, analyzer=Fake())
    for bad, why in (({"type": "local", "path": str(a_dir)}, "main"), ({"type": "local", "path": str(tmp_path / "x")}, "not found"),
                     ({"type": "nope", "path": str(b_dir)}, "not available"), ({"type": "immich", "url": "http://x"}, "required")):
        with pytest.raises(ValueError, match=why):
            w.add_source(bad)
    added = w.add_source({"type": "local", "path": str(b_dir), "label": "Phone"})
    sid = added["id"]
    assert added["label"] == "Phone" and added["writable"] and sid.startswith("s")
    with pytest.raises(ValueError, match="already"):
        w.add_source({"type": "local", "path": str(b_dir)})
    assert w.check() and w.scan() == 2
    rows = {r["source"]: r["asset_id"] for r in w.db.execute("SELECT asset_id, source FROM asset")}
    assert set(rows) == {"", sid} and rows[""] != rows[sid]                 # same "img.jpg", two photos
    assert w.client_for(rows[sid]) is w.extras[sid] and w.client_for(rows[""]) is w.client
    assert w.client_for(rows[sid]).thumbnail(rows[sid], "thumbnail")

    store.save_taxon(w.db, 1, json.dumps({"scientific_name": "Circus hudsonius", "rank": "species", "vernacular": {"fr": "Busard"},
                                          "lineage": {"class": "Aves", "family": "Accipitridae", "genus": "Circus"}, "v": 99}))
    w.db.commit()
    assert w.analyze() == 2
    w.db.execute("UPDATE detection SET status = 'confirmed', confirmed_by = 'user'")
    w.db.commit()
    assert w.sync().assets == 2
    assert (a_dir / "img.jpg.xmp").exists() and (b_dir / "img.jpg.xmp").exists()
    written = {r["kind"] for r in w.db.execute("SELECT kind FROM written")}
    assert {"tag", f"tag@{sid}", "tag_asset", f"tag_asset@{sid}"} <= written   # same tag value, kept apart
    assert w.extras[sid].get_asset(rows[sid])["tags"]

    shutil.copy(src, b_dir / "other.jpg")   # an empty folder is never taken as "everything deleted"
    (b_dir / "img.jpg").unlink()                                             # deleted from the added folder only
    w.reconcile(force=True)
    hidden = lambda aid: w.db.execute("SELECT missing_at FROM asset WHERE asset_id = ?", (aid,)).fetchone()[0] is not None
    assert hidden(rows[sid]) and not hidden(rows[""])
    shutil.copy(src, b_dir / "img.jpg")
    w.scan()
    assert not hidden(rows[sid])

    w.remove_source(sid)
    assert hidden(rows[sid]) and not hidden(rows[""]) and sid not in w.extras
    with pytest.raises(FileNotFoundError):
        w.client_for(rows[sid])
    assert w.add_source({"type": "local", "path": str(b_dir)})["id"] == sid      # same source: same id
    w.scan()
    assert not hidden(rows[sid])
    assert w.db.execute("SELECT status FROM detection WHERE asset_id = ?", (rows[sid],)).fetchone()[0] == "confirmed"

    w.client.close()
    for c in w.extras.values():
        c.close()
    w2 = Worker(s, analyzer=Fake())                                          # restart: the added source is reopened
    assert list(w2.extras) == [sid] and w2.client_for(rows[sid]) is w2.extras[sid]
    w2.client.close()
    w2.extras[sid].close()


def test_records_stay_readable_by_the_previous_version(tmp_path):
    """Going back to 0.2.x after this version must keep working: the table of what was written keeps its columns
    (0.2.x inserts 5 values), the main source's records are unchanged, and those of an added source have their own kinds,
    which 0.2.x ignores (it only reads 'tag', 'tag_asset' and 'description')."""
    from taxonero import store
    from taxonero.sync import Syncer
    db = store.connect(tmp_path / "db.sqlite")
    assert [r["name"] for r in db.execute("PRAGMA table_info(written)")] == ["kind", "immich_id", "asset_id", "value", "written_at"]
    db.execute("INSERT OR REPLACE INTO written VALUES (?, ?, ?, ?, ?)", ("tag", "t1", "", "Nature", 1.0))   # as 0.2.x does
    Syncer(db, None, source="s1")._record("tag", "t1", "", "Nature")       # same tag value, in an added source
    assert sorted(r[0] for r in db.execute("SELECT kind FROM written")) == ["tag", "tag@s1"]
    assert db.execute("SELECT count(*) FROM written WHERE kind = 'tag'").fetchone()[0] == 1


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_sources_api_and_photo_filter(tmp_path):
    """Settings > Other sources: added, listed (never with the API key), refused with a reason, removed; the Photos
    page filters by source and the viewer says where a photo comes from."""
    from PIL import Image
    s, w = _local_worker(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    Image.new("RGB", (64, 48), (200, 10, 10)).save(other / "x.jpg")
    c = _web(s, w)
    assert c.get("/api/sources").json()["extra"] == [] and c.get("/api/status").json()["sources"] == []
    r = c.post("/api/sources/extra", json={"type": "local", "path": str(tmp_path / "nowhere")})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_source"
    r = c.post("/api/sources/extra", json={"type": "local", "path": str(other), "label": "Garden"})
    assert r.status_code == 200
    extra = r.json()["extra"]
    assert [(x["label"], x["type"], x["writable"]) for x in extra] == [("Garden", "local", True)]
    sid = extra[0]["id"]
    w.scan()
    assert c.get("/api/sources").json()["extra"][0]["photos"] == 1
    status = c.get("/api/status").json()
    assert [x["id"] for x in status["sources"]] == ["main", sid]
    ids = lambda **q: {a["asset_id"] for a in c.get("/api/photos", params={"filter": "all", **q}).json()}
    assert len(ids()) == 3 and len(ids(source="main")) == 2 and len(ids(source=sid)) == 1
    (aid,) = ids(source=sid)
    assert c.get(f"/api/assets/{aid}").json()["source_label"] == "Garden"
    assert c.get(f"/api/thumb/{aid}", params={"size": "thumbnail"}).status_code == 200
    assert c.delete("/api/sources/extra/nope").status_code == 404
    assert c.delete(f"/api/sources/extra/{sid}").json()["extra"] == []
    assert len(ids()) == 2 and c.get(f"/api/thumb/{aid}").status_code == 404   # hidden with its source
    # An Immich account is never sent back with its key.
    w.extra_specs.append({"id": "s0", "type": "immich", "url": "http://imm", "key": "secret-key", "label": ""})
    assert "secret-key" not in c.get("/api/sources").text
    w.client.close()


def _fake_apple_photos(monkeypatch, lib, photos, open_in_photos=True, running=True, loads=None):
    """osxphotos and photoscript replaced by fakes with the same interface (they only run on macOS): photos is
    {uuid: dict of PhotoInfo attributes}; keywords and description are those Photos holds (written by photoscript)."""
    import sys
    import types
    from datetime import datetime, timezone
    from taxonero.sources import applephotos

    class Info:
        def __init__(self, uuid, d):
            self.uuid, self._d = uuid, d

        def __getattr__(self, k):
            return self._d[k]

        @property
        def keywords(self):
            return list(self._d["keywords"])

        @property
        def description(self):
            return self._d["description"]

    class PhotosDB:
        def __init__(self, dbfile=None):
            assert dbfile == str(lib)
            if loads is not None:
                loads.append(1)

        def photos(self, images=True, movies=True):
            return [Info(u, d) for u, d in photos.items()]

    class Photo:
        def __init__(self, uuid):
            assert running, "AppleScript would start Photos"
            if not open_in_photos or uuid not in photos:
                raise ValueError(f"Invalid photo id: {uuid}")
            self._d = photos[uuid]

        keywords = property(lambda self: list(self._d["keywords"]), lambda self, v: self._d.update(keywords=list(v)))
        description = property(lambda self: self._d["description"], lambda self, v: self._d.update(description=v))

    monkeypatch.setitem(sys.modules, "osxphotos", types.SimpleNamespace(PhotosDB=PhotosDB))
    monkeypatch.setitem(sys.modules, "photoscript", types.SimpleNamespace(Photo=Photo))
    monkeypatch.setattr(applephotos, "MACOS", True)
    monkeypatch.setattr(applephotos, "_photos_running", lambda: running)
    return datetime(2026, 5, 1, 9, 30, tzinfo=timezone.utc)


def test_apple_photos_source(tmp_path, monkeypatch):
    """Apple Photos (macOS): photos read from the library (place, date, people), images from the previews Photos keeps,
    keywords and description written through Photos and removed when rejected, a keyword of the user left alone;
    a library that is not the one open in Photos is read only."""
    import json
    import types
    from PIL import Image
    from taxonero import store
    from taxonero.config import Settings
    from taxonero.pipeline import Analysis, Box, Candidate, Decision
    from taxonero.worker import Worker

    lib = tmp_path / "Photos Library.photoslibrary"
    (lib / "resources" / "derivatives").mkdir(parents=True)
    (lib / "database").mkdir()
    (lib / "database" / "Photos.sqlite").write_bytes(b"v1")
    prev = lib / "resources" / "derivatives" / "A_1_105_c.jpeg"
    Image.new("RGB", (1600, 1200), (30, 140, 60)).save(prev)
    place = types.SimpleNamespace(address=types.SimpleNamespace(city="Arles", state_province="PACA", country="France"))
    exif = types.SimpleNamespace(camera_make="Apple", camera_model="iPhone 15", lens_model=None)
    photos = {}
    when = _fake_apple_photos(monkeypatch, lib, photos)
    photos.update({
        "A": dict(exif_info=exif, location=(43.67, 4.63), place=place, width=4032, height=3024, fingerprint="fa",
                  original_filesize=1, original_filename="IMG_1.HEIC", persons=[], date=when, date_modified=when,
                  description="Holiday", keywords=["Vacances"], path=None, path_derivatives=[str(prev)]),
        "B": dict(exif_info=None, location=(None, None), place=None, width=10, height=10, fingerprint=None,
                  original_filesize=2, original_filename="IMG_2.HEIC", persons=["_UNKNOWN_"], date=when, date_modified=None,
                  description="", keywords=[], path=None, path_derivatives=[str(prev)])})

    class Fake:
        def analyze(self, data, lat=None, lon=None, original=None, fallback=None, groups=None):
            c = Candidate("Circus hudsonius", .9, {"kingdom": "Animalia"}, 1, "Circus hudsonius", posterior=.9, prior=.9)
            return [Analysis(Box(.1, .1, .5, .5, .9, "animal"), Decision(1, "Circus hudsonius", "species", .9, .8, "green", [c]))]

    s = Settings(source="applephotos", catalog_path=lib, data_dir=tmp_path / "data", dry_run=False, auto_confirm="off",
                 gbif_local=False, skip_people=True, analysis_window="")
    s.data_dir.mkdir()
    w = Worker(s, analyzer=Fake())
    assert w.check() and w.client.writable and not w.client.warnings
    assert w.scan() == 2
    rows = {r["file_name"]: dict(r) for r in w.db.execute("SELECT * FROM asset")}
    a = rows["IMG_1.HEIC"]
    assert (a["city"], a["country"], a["taken_at"], a["make"], a["people"]) == ("Arles", "France", "2026-05-01T09:30:00", "Apple", 0)
    assert rows["IMG_2.HEIC"]["people"] == 1                                 # a face: skipped like with Immich
    assert min(Image.open(__import__("io").BytesIO(w.client.thumbnail(a["asset_id"], "thumbnail"))).size) == 250
    store.save_taxon(w.db, 1, json.dumps({"scientific_name": "Circus hudsonius", "rank": "species", "vernacular": {"fr": "Busard"},
                                          "lineage": {"class": "Aves", "family": "Accipitridae", "genus": "Circus"}, "v": 99}))
    w.db.commit()
    w.analyze()
    w.db.execute("UPDATE detection SET status = 'confirmed', confirmed_by = 'user'")
    w.db.commit()
    w.sync()
    kw = photos["A"]["keywords"]
    assert kw[0] == "Vacances" and kw[1].startswith("Nature/Aves/") and len(kw) == 2
    assert photos["A"]["description"].startswith("Holiday") and "Busard" in photos["A"]["description"]
    w.db.execute("UPDATE detection SET status = 'rejected'")
    w.db.commit()
    w.sync()
    assert photos["A"]["keywords"] == ["Vacances"] and photos["A"]["description"].strip() == "Holiday"

    _fake_apple_photos(monkeypatch, lib, photos, open_in_photos=False)    # another library open in Photos
    assert not w.check() and not w.client.errors and "not the one open in Photos" in w.client.warnings[0]
    _fake_apple_photos(monkeypatch, lib, photos, running=False)            # Photos closed: never started by Taxonero
    assert not w.check() and "not open" in w.client.warnings[0]
    assert w.client.get_asset(a["asset_id"])["tags"] == [{"id": "Vacances", "value": "Vacances"}]   # still readable

    loads = []                                                               # the library is read again only when changed
    _fake_apple_photos(monkeypatch, lib, photos, loads=loads)
    w.client._photos = {}
    w.check(), w.scan(), w.reconcile(force=True)
    assert len(loads) == 1
    (lib / "database" / "Photos.sqlite").write_bytes(b"v22")
    w.scan()
    assert len(loads) == 2
    w.client.close()


def test_apple_photos_only_on_macos(tmp_path):
    from taxonero.sources import available
    from taxonero.sources.applephotos import ApplePhotos
    import sys
    assert {o["id"]: o["available"] for o in available("desktop")}["applephotos"] == (sys.platform == "darwin")
    lib = tmp_path / "x.photoslibrary"
    lib.mkdir()
    src = ApplePhotos(lib, tmp_path)
    if sys.platform != "darwin":
        assert not src.check() and "macOS only" in src.errors[0]
    src.close()


def test_an_unreachable_source_does_not_stop_the_others(tmp_path):
    """An added Immich account that does not answer: the main source is still read, the failing one is reported and
    its photos are not taken for deleted; if every source fails, the error is raised as before."""
    import httpx
    s, w = _local_worker(tmp_path)

    class Down:
        writable, dry_run, errors, warnings = False, True, [], []

        def iter_assets(self, **k):
            raise httpx.ConnectError("unreachable")
            yield

    w.db.execute("INSERT INTO asset (asset_id, source) VALUES ('far', 'sX')")
    w.db.commit()
    w.extras, w.extra_specs = {"sX": Down()}, [{"id": "sX", "type": "immich", "url": "http://far", "key": "k", "label": ""}]
    assert w.scan() == 2 and "unreachable" in w.scan_errors["sX"]
    w.reconcile(force=True)
    assert w.db.execute("SELECT missing_at FROM asset WHERE asset_id = 'far'").fetchone()[0] is None   # not "deleted"
    w.sync()                                                                 # read-only source: skipped, no error
    w.s.source, w.s.immich_url = "immich", ""                                # only the failing source left
    with pytest.raises(httpx.ConnectError):
        w.scan()
    w.client.close()


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_only_added_sources_and_no_double_source(tmp_path):
    """No main source set (Immich left empty) but a folder added: the cycle runs on it and the dashboard names it;
    a folder or an Immich account cannot be both the main source and an added one."""
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.worker import Worker
    folder = tmp_path / "f"
    folder.mkdir()
    Image.new("RGB", (64, 48), (1, 2, 3)).save(folder / "a.jpg")
    s = Settings(source="immich", immich_url="", immich_api_key="", data_dir=tmp_path, gbif_local=False,
                 dashboard_no_auth=True)

    class NoAnalyzer:
        def analyze(self, *a, **k):
            return []
    w = Worker(s, analyzer=NoAnalyzer())
    assert not w.configured
    sid = w.add_source({"type": "local", "path": str(folder), "label": "Folder"})["id"]
    assert w.configured and not w.main_configured
    report = w.run_once(manual=True)
    assert report["scanned"] == 1 and not report.get("errors")
    st = _web(s, w).get("/api/status").json()
    assert st["writable"] and [x["id"] for x in st["sources"]] == [sid]
    w.env_source = False                                                     # as if chosen in the dashboard
    with pytest.raises(ValueError, match="already an added source"):
        w.set_source("local", str(folder))
    w.extra_specs = [*w.extra_specs, {"id": "s9", "type": "immich", "url": "http://imm", "key": "k", "label": ""}]
    assert w.connect("http://imm", "k")["code"] == "duplicate"
    w.extras[sid].close()


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_a_file_name_with_a_line_break_does_not_stop_the_scan(tmp_path):
    """ExifTool reads its arguments one per line: such a name cannot be given to it. It used to stop the reading of
    its whole batch (200 photos), at every cycle; it is now skipped alone."""
    from PIL import Image
    from taxonero.sources.local import LocalFolder
    ph = tmp_path / "ph"
    ph.mkdir()
    Image.new("RGB", (32, 32)).save(ph / "ok.jpg")
    Image.new("RGB", (32, 32)).save(ph / "bad\nname.jpg", "JPEG")
    src = LocalFolder(ph, tmp_path)
    assert [a["originalFileName"] for a in src.iter_assets()] == ["ok.jpg"] and src.count_files() == 1
    src.close()


def test_backups_keep_no_api_key_of_added_accounts(tmp_path, monkeypatch):
    """Backups leave out every Immich API key, those of the added accounts too; after a restore the account asks for
    its key again, and a new key keeps the same source (its photos and reviews)."""
    import json
    import sqlite3
    from taxonero import store
    s, w = _local_worker(tmp_path, backup_keep=2)

    class Client:
        writable, dry_run, version, errors, warnings = True, True, "3.3.5", [], []

        def __init__(self, key):
            self.key = key

        def check(self):
            self.errors = [] if self.key == "good" else ["HTTP 401"]
            return not self.errors

        def status(self):
            return {"version": self.version, "errors": self.errors, "warnings": []}

        def close(self):
            pass
    monkeypatch.setattr("taxonero.work.sources.make_extra", lambda spec, s: Client(spec["key"]))
    spec = {"id": "s1", "type": "immich", "url": "http://far", "key": "secret-key-123", "label": ""}
    w.extra_specs, w.extras = [spec], {"s1": Client("secret-key-123")}
    store.set_state(w.db, "sources", json.dumps([spec]))
    dest = w.backup(force=True)
    saved = sqlite3.connect(dest).execute("SELECT value FROM state WHERE key = 'sources'").fetchone()[0]
    assert "secret-key-123" not in dest.read_bytes().decode("latin-1") and json.loads(saved)[0]["key"] == ""
    assert json.loads(store.get_state(w.db, "sources"))[0]["key"] == "secret-key-123"   # the live database keeps it
    w.extra_specs = [{**spec, "key": ""}]                                    # as after a restore
    assert w.sources_status(w.db)[0]["key_missing"]
    with pytest.raises(ValueError, match="401"):
        w.set_source_key("s1", "wrong")
    assert w.set_source_key("s1", "good")["id"] == "s1"
    assert w.extra_specs[0]["key"] == "good" and not w.sources_status(w.db)[0]["key_missing"]
    with pytest.raises(KeyError):
        w.set_source_key("nope", "good")
    w.client.close()


def test_migration_adds_a_column_named_in_an_old_comment(tmp_path):
    """A database of 0.2.x: its asset table has no 'source' column, but a comment of its CREATE text says "source"
    (0.3.0 skipped the column and stopped at start)."""
    import sqlite3

    from taxonero import store
    body = store.SCHEMA.split("CREATE TABLE IF NOT EXISTS asset (", 1)[1].split(");", 1)[0]
    lines = [ln for ln in body.splitlines() if not ln.strip().startswith(("source ", "series_id "))]
    old = "CREATE TABLE asset (\n    -- a GPS of the source replaces them" + "\n".join(lines) + "\n    dropped INTEGER\n);"
    path = tmp_path / "taxonero.sqlite"
    raw = sqlite3.connect(path)
    raw.executescript(old)
    raw.execute("INSERT INTO asset (asset_id) VALUES ('a')")
    raw.commit()
    raw.close()
    db = store.connect(path)
    cols = {r["name"] for r in db.execute("PRAGMA table_info(asset)")}
    assert {"source", "series_id"} <= cols
    assert db.execute("SELECT source FROM asset WHERE asset_id = 'a'").fetchone()["source"] == ""
    assert {"asset_source", "asset_series"} <= {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}


def test_exiftool_processes_closed_at_exit(tmp_path):
    """ExifTool kept open never stops by itself: a source never closed, or the desktop window closed, must not leave
    it running after Python exits (hundreds of orphans had piled up, ~20 MB each)."""
    import subprocess
    import textwrap

    from taxonero.sources import exiftool
    if not exiftool.available():
        pytest.skip("ExifTool missing")
    pid_file = tmp_path / "pid"
    code = textwrap.dedent(f"""
        import gc
        from taxonero.sources.exiftool import ExifTool
        a, b = ExifTool(), ExifTool()
        a.run("-ver"); b.run("-ver")
        open({str(pid_file)!r}, "w").write(f"{{a._proc.pid}} {{b._proc.pid}}")
        del b; gc.collect()   # object gone, process never closed
    """)
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
    for pid in map(int, pid_file.read_text().split()):
        try:
            os_kill = __import__("os").kill
            os_kill(pid, 0)
        except ProcessLookupError:
            continue
        raise AssertionError(f"ExifTool {pid} still running")


def test_sex_model_tells_a_visible_difference_only():
    """Per-species model (traits.py): two groups of embeddings that differ are told apart, on photos left out of the
    learning; groups that do not differ give an accuracy near chance, and such a model is never used."""
    import numpy as np
    from taxonero import traits
    rng = np.random.default_rng(1)
    y = np.array([0] * 30 + [1] * 30)
    noise = rng.normal(size=(60, 32))
    apart = noise + np.where(y[:, None] == 1, 1.0, -1.0) * np.r_[3.0, np.zeros(31)]
    assert traits.accuracy(apart, y) >= 0.95 and traits.accuracy(noise, y) < 0.75
    m = traits.fit(apart, y)
    assert m.dtype == np.float32 and len(m) == 33
    sexes = traits.LABELS["sex"]
    assert traits.tell(m, sexes, apart[0])[0] == "female" and traits.tell(m, sexes, apart[-1])[0] == "male"
    assert traits.tell(m, sexes, np.r_[0.0, np.ones(31)])[0] == ""          # on the limit: no answer
    # Three values (life stages): one row each, the same way.
    y3 = np.repeat([0, 1, 2], 20)
    three = noise + 6.0 * np.eye(32)[y3]
    m3 = traits.fit(three, y3, 3)
    assert m3.shape == (3, 33) and traits.accuracy(three, y3, 3) >= 0.95 and traits.accuracy(noise, y3, 3) < 0.6
    assert [traits.tell(m3, ("adult", "juvenile", "larva"), three[i])[0] for i in (0, 20, 40)] == ["adult", "juvenile", "larva"]
    assert 0.95 < traits.confidence(traits.MIN_MARGIN) < traits.confidence(1.0) < 1
    db = store.connect(":memory:")
    db.execute("INSERT INTO trait_model (taxon_key, trait, n, accuracy, model, fetched, labels) VALUES (1, 'sex', 60, 0.97, ?, 0, NULL), (2, 'sex', 60, 0.6, ?, 0, NULL), (3, 'sex', 4, NULL, NULL, 0, NULL), "
               "(1, 'stage', 60, 0.95, ?, 0, '[\"adult\", \"juvenile\", \"larva\"]')", (m.tobytes(), m.tobytes(), m3.tobytes()))
    model = lambda key, trait="sex": traits.model(db, key, trait)
    assert model(1)[1] == sexes and model(2) is None and model(3) is None and model(4) is None
    assert model(1, "stage")[0].shape == (3, 33) and model(1, "stage")[1] == ("adult", "juvenile", "larva") and model(2, "stage") is None
    # Another identification model reads other embeddings: nothing learnt for it yet, and its rows live beside.
    assert traits.model(db, 1, "sex", "bioclip-2.5-huge") is None
    db.execute("INSERT INTO trait_model (taxon_key, trait, n, accuracy, model, fetched, classifier) VALUES (1, 'sex', 60, 0.97, ?, 0, 'bioclip-2.5-huge')",
               (m[:, :9].tobytes() if m.ndim > 1 else m[:9].tobytes(),))
    assert traits.model(db, 1, "sex", "bioclip-2.5-huge")[0].size != model(1)[0].size


def test_cycle_learns_and_tells_the_sex(tmp_path, monkeypatch):
    """Setting sex_detection: the cycle learns the model of each confirmed animal species from annotated iNaturalist
    photos (asked once), then tells the sex of its confirmed detections on the frame of the animal; a species whose
    sexes look alike gets nothing; what the user sets by hand is kept, and can be handed back to the model."""
    import io
    import json
    import numpy as np
    from PIL import Image
    from taxonero import refphotos, store, traits
    from taxonero.taxonomy import Taxonomy
    s, w = _local_worker(tmp_path, sex_detection=True)
    colours = {"male": (200, 40, 40), "female": (40, 40, 200), "unclear": (120, 40, 120), "alike": (40, 200, 40)}
    for name, c in colours.items():
        Image.new("RGB", (64, 48), c).save(s.photos_dir / f"{name}.jpg")
    w.scan()
    ids = {r["file_name"].split(".")[0]: r["asset_id"] for r in w.db.execute("SELECT asset_id, file_name FROM asset")}
    # Taxon 1: sexes of different colours; taxon 2: alike; taxon 3: a plant, never asked.
    for k, kingdom in ((1, "Animalia"), (2, "Animalia"), (3, "Plantae")):
        store.save_taxon(w.db, k, json.dumps({"scientific_name": f"Taxon {k}", "rank": "species", "v": 99, "lineage": {"kingdom": kingdom}}))
    det = {}
    for name, key, label in (("male", 1, "animal"), ("female", 1, "animal"), ("unclear", 1, "animal"), ("alike", 2, "animal"), ("p0", 3, "plant")):
        det[name] = w.db.execute("INSERT INTO detection (asset_id, x, y, w, h, box_label, source, status, taxon_key, taxon_rank, created_at) "
                                 "VALUES (?, 0.1, 0.1, 0.8, 0.8, ?, 'auto', 'confirmed', ?, 'species', 0)", (ids[name], label, key)).lastrowid
    w.db.commit()
    rng = np.random.default_rng(0)

    def jpeg(c):
        out = io.BytesIO()
        Image.new("RGB", (32, 32), tuple(int(v) for v in np.clip(np.array(c) + rng.normal(0, 12, 3), 0, 255))).save(out, "JPEG")
        return out.getvalue()
    asked = []
    monkeypatch.setattr(refphotos, "inat_taxon", lambda tx, names, synonyms=None: {"id": int(names[0].split()[-1])})

    def fetch(self, url, retries=6):
        taxon, value = int(url.split("taxon_id=")[1].split("&")[0]), int(url.split("term_value_id=")[1].split("&")[0])
        asked.append(taxon)
        return {"results": [{"photos": [{"url": f"https://x/{taxon}/{value}/{i}/square.jpg"}]} for i in range(40)]}
    monkeypatch.setattr(Taxonomy, "_fetch", fetch)
    monkeypatch.setattr(Taxonomy, "fetch_bytes", lambda self, url, params=None, retries=6:
                        jpeg(colours["alike"] if "/2/" in url else colours["male" if "/11/" in url else "female"]))

    class Colours:   # embedding: the mean colour of the image
        def embed(self, images):
            return np.stack([np.asarray(im.convert("RGB"), dtype=float).reshape(-1, 3).mean(0) / 255 + 0.01 for im in images])

        def classify(self, images):   # frame moved by hand: no candidate, the confirmed species stays
            return [[] for _ in images]
    w._analyzer.classifier = Colours()
    assert w.tell_trait("sex") == {"learnt": 2, "usable": 1, "told": 3} and sorted(set(asked)) == [1, 2]
    rows = {r["taxon_key"]: r for r in w.db.execute("SELECT * FROM trait_model")}
    assert rows[1]["n"] == 2 * traits.PER_VALUE and rows[1]["accuracy"] >= 0.95 and rows[2]["accuracy"] < traits.MIN_ACCURACY and 3 not in rows
    sex = lambda name: tuple(w.db.execute("SELECT sex, sex_by FROM detection WHERE id = ?", (det[name],)).fetchone())
    assert sex("male") == ("male", "auto") and sex("female") == ("female", "auto") and sex("unclear") == ("", "auto")
    assert sex("alike") == (None, None) and sex("p0") == (None, None)
    # Too unsure to propose: what it leans to is kept with a low score, and shown as such.
    lean = _web(s, w).get(f"/api/assets/{ids['unclear']}").json()["detections"][0]
    assert lean["sex"] == "" and lean["sex_auto"] in ("male", "female") and 0.5 <= lean["sex_confidence"] < traits.confidence(traits.MIN_MARGIN)
    asked.clear()
    assert w.tell_trait("sex") is None and not asked                           # nothing left: neither asked nor loaded again
    # By hand: kept by the cycle, shown, and handed back to the model on request.
    web = _web(s, w)
    assert web.post(f"/api/detections/{det['male']}/trait/sex", json={"value": "robot"}).status_code == 400
    assert web.post("/api/detections/999999/trait/sex", json={"value": "male"}).status_code == 404
    r = web.post(f"/api/detections/{det['alike']}/trait/sex", json={"value": "female"}).json()
    assert (r["sex"], r["sex_by"]) == ("female", "user")
    assert web.post(f"/api/detections/{det['male']}/trait/sex", json={"value": "female"}).json()["sex"] == "female"
    assert w.tell_trait("sex") is None and sex("male") == ("female", "user")
    assert web.post(f"/api/detections/{det['male']}/trait/sex", json={"value": None}).json()["sex"] == "male"   # the model's answer is back
    assert w.tell_trait("sex") is None and sex("male") == ("male", "auto")
    assert web.post(f"/api/detections/{det['alike']}/trait/sex", json={"value": None}).json()["sex"] is None      # it never had one
    assert web.post(f"/api/detections/{det['unclear']}/trait/sex", json={"value": "male"}).json()["sex_by"] == "user"
    r = web.post(f"/api/detections/{det['unclear']}/trait/sex", json={"value": None}).json()
    assert (r["sex"], r["sex_by"]) == ("", "auto")                    # back to "unsure", not to the leaning
    # Species corrected afterwards: the sex told for the other one is no longer shown.
    w.db.execute("UPDATE detection SET taxon_key = 2 WHERE id = ?", (det["female"],))
    w.db.commit()
    shown = {d["id"]: d for d in web.get(f"/api/assets/{ids['female']}").json()["detections"]}
    assert shown[det["female"]]["sex"] is None
    assert web.post(f"/api/detections/{det['male']}/trait/age", json={"value": "adult"}).status_code == 404
    # Life stage, the same way: here the two iNaturalist values with photos that differ are adult (blue) and juvenile
    # (red); larva and nymph have too few photos and stay out of the model.
    stage_colour = {2: "female", 8: "male"}

    def fetch_stage(self, url, retries=6):
        if "term_value_id=" not in url:   # anything else the application asks meanwhile (frame moved: fossils…)
            return {"results": [], "count": 0}
        value = int(url.split("term_value_id=")[1].split("&")[0])
        taxon = int(url.split("taxon_id=")[1].split("&")[0])
        return {"results": [{"photos": [{"url": f"https://x/{taxon}/{value}/{i}/square.jpg"}]} for i in range(40 if value in stage_colour else 3)]}
    monkeypatch.setattr(Taxonomy, "_fetch", fetch_stage)
    monkeypatch.setattr(Taxonomy, "fetch_bytes", lambda self, url, params=None, retries=6:
                        jpeg(colours["alike"] if url.split("/")[3] == "2" else colours[stage_colour[int(url.split("/")[4])]]))
    assert w.tell_trait("stage") == {"learnt": 2, "usable": 1, "told": 2}
    assert json.loads(w.db.execute("SELECT labels FROM trait_model WHERE taxon_key = 1 AND trait = 'stage'").fetchone()[0]) == ["adult", "juvenile"]
    stage = lambda name: tuple(w.db.execute("SELECT stage, stage_by FROM detection WHERE id = ?", (det[name],)).fetchone())
    assert stage("male") == ("juvenile", "auto") and stage("unclear") == ("", "auto") and stage("alike") == (None, None)
    shown = web.get(f"/api/assets/{ids['male']}").json()["detections"][0]
    assert shown["stage"] == "juvenile" and 0.95 < shown["stage_confidence"] < 1 and shown["sex"] == "male"
    r = web.post(f"/api/detections/{det['male']}/trait/stage", json={"value": "nymph"}).json()
    assert (r["stage"], r["stage_by"], r["stage_auto"]) == ("nymph", "user", "juvenile") and r["stage_confidence"] > 0.95   # what the model said stays known
    assert web.post(f"/api/detections/{det['male']}/trait/stage", json={"value": "male"}).status_code == 400
    assert web.post(f"/api/detections/{det['male']}/trait/stage", json={"value": None}).json()["stage"] == "juvenile"
    # Frame moved by hand: what the model said of the old frame is dropped and told again; a value set by hand stays.
    w.db.execute("UPDATE detection SET confirmed_by = 'user' WHERE id IN (?, ?)", (det["male"], det["unclear"]))
    w.db.commit()
    web.post(f"/api/detections/{det['unclear']}/trait/sex", json={"value": "female"})
    for name in ("male", "unclear"):
        r = web.put(f"/api/detections/{det[name]}/box", json={"x": 0.2, "y": 0.2, "w": 0.5, "h": 0.5})
        assert r.status_code == 200, r.text
    moved = lambda name: tuple(w.db.execute("SELECT sex, sex_by, sex_auto, stage, stage_by FROM detection WHERE id = ?", (det[name],)).fetchone())
    assert moved("male") == (None, None, None, None, None) and moved("unclear")[:2] == ("female", "user") and moved("unclear")[2:] == (None, None, None)
    assert w.tell_trait("sex")["told"] == 1 and sex("male") == ("male", "auto") and sex("unclear") == ("female", "user")
    # A photo that cannot be downloaded (connection cut) does not lose the species: the others are enough.
    w.db.execute("DELETE FROM trait_model WHERE trait = 'stage'")
    w.db.commit()
    real_bytes, cut = Taxonomy.fetch_bytes, []

    def flaky(self, url, params=None, retries=6):
        if url.split("/")[5] in ("3", "7"):
            cut.append(url)
            raise httpx.ReadTimeout("cut")
        return real_bytes(self, url, params, retries)
    import httpx
    monkeypatch.setattr(Taxonomy, "fetch_bytes", flaky)
    assert w.tell_trait("stage")["learnt"] == 2 and len(cut) == 2 * 2 * 2
    assert w.db.execute("SELECT n FROM trait_model WHERE taxon_key = 1 AND trait = 'stage'").fetchone()[0] == 2 * traits.PER_VALUE
    # iNaturalist not answering at all: given up after a few photos in a row, nothing stored, tried again next cycle.
    w.db.execute("DELETE FROM trait_model WHERE trait = 'stage'")
    w.db.commit()
    cut.clear()
    monkeypatch.setattr(Taxonomy, "fetch_bytes", lambda self, url, params=None, retries=6: (cut.append(url), (_ for _ in ()).throw(httpx.ConnectError("down")))[1])
    assert w.tell_trait("stage")["learnt"] == 0 and len(cut) == traits.MAX_FAILED_IN_A_ROW and not w.db.execute("SELECT 1 FROM trait_model WHERE trait = 'stage'").fetchone()
    monkeypatch.setattr(Taxonomy, "fetch_bytes", real_bytes)
    # Settings off (the default): the cycle does not go there.
    from taxonero.config import Settings
    assert Settings(data_dir=tmp_path).sex_detection is False and Settings(data_dir=tmp_path).stage_detection is False


def test_gpu_full_is_one_readable_line(tmp_path, monkeypatch, caplog):
    """Models that do not fit in the GPU memory left by other programs: GpuFull, memory given back, and in the
    cycle one warning line instead of a traceback; the next cycle loads them again."""
    import torch
    from taxonero import hardware
    from taxonero.config import Settings
    from taxonero.worker import Worker
    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path, device="cpu"))
    released = []
    monkeypatch.setattr(hardware, "release", lambda device: released.append(device))

    def no_room(device):
        raise torch.OutOfMemoryError("CUDA out of memory. Tried to allocate 20.00 MiB.")
    monkeypatch.setattr(w, "_load_models", no_room)
    with pytest.raises(hardware.GpuFull, match="GPU memory full"):
        w.analyzer
    assert released == ["cpu"] and w._analyzer is None
    report = {}
    with caplog.at_level("WARNING"):
        w._soft(report, "sex", lambda: w.analyzer)
    assert "sex" in report["errors"] and "postponed: GPU memory full" in caplog.text and "Traceback" not in caplog.text
    from types import SimpleNamespace
    models = SimpleNamespace()
    monkeypatch.setattr(w, "_load_models", lambda device: models)
    assert w.analyzer is models                                          # next cycle: loaded


def test_compatibility_warnings_logged_once(tmp_path, monkeypatch, caplog):
    from taxonero.config import Settings
    from taxonero.worker import Worker
    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path))
    warnings = ["version 3.4.1 untested (tested: 3.3.5)"]

    def check():
        w.client.warnings, w.client.errors, w.client.version = list(warnings), [], "3.4.1"
        return True
    monkeypatch.setattr(w.client, "check", check)
    with caplog.at_level("WARNING"):
        for _ in range(3):
            w.check()
        assert caplog.text.count("untested") == 1
        warnings[0] = "version 3.5.0 untested (tested: 3.3.5)"            # a new warning: logged
        w.check()
    assert "3.5.0 untested" in caplog.text


def test_source_down_during_a_cycle_is_one_line(tmp_path, monkeypatch, caplog):
    """Immich restarting (update) during a cycle: a warning, not a traceback; real bugs keep theirs."""
    import httpx
    from taxonero.config import Settings
    from taxonero.worker import Worker
    w = Worker(Settings(immich_url="http://x", immich_api_key="k", data_dir=tmp_path))
    monkeypatch.setattr(w, "install_backbone", lambda: None)            # no GBIF download in a test
    monkeypatch.setattr(w, "_watch_idle_models", lambda: None)
    errors = [httpx.RemoteProtocolError("Server disconnected without sending a response."), KeyError("bug")]
    monkeypatch.setattr(w, "run_once", lambda manual=False: (_ for _ in ()).throw(errors.pop(0)))

    class Stop(Exception):
        pass
    monkeypatch.setattr(w._wake, "wait", lambda timeout=None: None if errors else (_ for _ in ()).throw(Stop()))
    with caplog.at_level("WARNING"), pytest.raises(Stop):
        w.loop()
    lines = [r for r in caplog.records if r.name == "taxonero.worker"]
    assert "retried at the next cycle: RemoteProtocolError" in lines[0].getMessage() and lines[0].exc_info is None
    assert lines[1].getMessage() == "cycle failed" and lines[1].exc_info               # a bug: traceback kept


def test_page_served_in_the_language_displayed():
    """<html lang> of the dashboard and of the public page: the interface's language, not a fixed French or English
    (otherwise the browser offers to translate from it and screen readers read in it)."""
    import re
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from taxonero.web.app import LANG_COOKIE, html_page

    app = FastAPI()

    @app.get("/")
    def index(request: Request):
        return html_page(request, "index.html", "fr")

    @app.get("/identify")
    def public(request: Request):
        return html_page(request, "public.html", "en", chosen=False)

    def lang(path, accept=None, cookie=None):
        c = TestClient(app, cookies={LANG_COOKIE: cookie} if cookie else None)
        r = c.get(path, headers={"Accept-Language": accept} if accept else {})
        assert r.headers["cache-control"] == "no-cache" and "Accept-Language" in r.headers["vary"]
        return re.search(r'<html lang="([^"]*)">', r.text)[1]

    assert lang("/", "en-US,en;q=0.9,fr;q=0.8") == "en"
    assert lang("/", "DE-ch") == "de"
    assert lang("/", "ko,en;q=0.9") == "fr"        # first language only, as navigator.language: untranslated, French
    assert lang("/") == "fr"
    assert lang("/", "en", cookie="ja") == "ja"     # the choice made in the interface wins
    assert lang("/", "en", cookie="ko") == "fr"     # chosen for the species names only: the interface stays French
    assert lang("/", "en", cookie='x"><script>') == "fr"
    assert lang("/identify", "es-ES") == "es"
    assert lang("/identify", "ko") == "en"
    assert lang("/identify", "fr", cookie="ja") == "fr"   # public page: the browser's language only (public.js)


def test_scan_leaves_the_database_free_while_it_waits_for_the_source(tmp_path):
    """The dashboard writes during a long scan (network, ExifTool): no transaction is left open meanwhile. The marker
    only moves at the end, and what was received before a cut is kept."""
    import sqlite3
    from taxonero import store
    s, w = _local_worker(tmp_path)
    other = sqlite3.connect(s.db_path, timeout=0.1)
    n, cut = 1200, [None]

    def assets(updated_after=None, kind="IMAGE", **kw):
        for i in range(n if kind == "IMAGE" else 0):
            if i % 100 == 99:                              # between two pages: a review made in the dashboard
                other.execute("INSERT OR REPLACE INTO state VALUES ('probe', ?)", (i,))
                other.commit()
            if i == cut[0]:
                raise OSError("cut")
            yield {"id": f"p{i}", "checksum": "1", "type": "IMAGE", "originalFileName": f"p{i}.jpg", "exifInfo": {}}
    w.client.iter_assets = assets
    cut[0] = 1100
    with pytest.raises(OSError):
        w.scan()
    w.db.rollback()
    assert store.get_state(w.db, "last_scan") is None
    assert w.db.execute("SELECT count(*) FROM asset").fetchone()[0] >= 1000
    cut[0] = None
    assert w.scan() <= 200 and store.get_state(w.db, "last_scan")
    assert w.db.execute("SELECT count(*) FROM asset").fetchone()[0] == n
    other.close()
    w.client.close()


def test_folder_scan_stopped_halfway_forgets_no_photo(tmp_path):
    """A setting changed during the scan of a folder stops it: the new photos not saved yet come at the next scan."""
    from PIL import Image
    from taxonero.worker import Interrupted
    s, w = _local_worker(tmp_path)
    assert w.scan() == 2
    for i in range(6):
        Image.new("RGB", (32, 24), (i, 0, 0)).save(s.photos_dir / f"new{i}.jpg")
    real, seen = w._checkpoint, []

    def stop():
        seen.append(1)
        if len(seen) == 11:                                # 8 files walked, then the photos read one by one
            raise Interrupted()
    w._checkpoint = stop
    with pytest.raises(Interrupted):
        w.scan()
    w.db.rollback()
    w._checkpoint = real
    w.scan()
    assert w.db.execute("SELECT count(*) FROM asset").fetchone()[0] == 8
    w.client.close()


def test_old_record_is_shown_without_network(tmp_path, monkeypatch):
    """Record saved in an older format while GBIF is down: the pages show it as it is; the cycle updates it."""
    import json
    import httpx
    from taxonero import store
    from taxonero.taxonomy import TAXON_VERSION, Taxon, Taxonomy
    s, w = _local_worker(tmp_path)
    for key, name in ((1, "Parus major"), (2, "Turdus merula"), (3, "Erithacus rubecula")):
        store.save_taxon(w.db, key, json.dumps({"scientific_name": name, "rank": "species", "lineage": {"class": "Aves"}}))
    w.db.execute("INSERT INTO asset (asset_id, people) VALUES ('a', 0)")
    w.db.execute("INSERT INTO detection (asset_id, x, y, w, h, source, status, taxon_key, taxon_rank, score, created_at) "
                 "VALUES ('a', 0, 0, 1, 1, 'auto', 'confirmed', 1, 'species', .9, 0)")
    w.db.commit()

    def down(self, *a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(Taxonomy, "match", down)
    with _web(s, w) as web:
        r = web.get("/api/assets/a")
        assert r.status_code == 200 and r.json()["detections"][0]["taxon"]["scientific_name"] == "Parus major"
        assert web.get("/api/species").status_code == 200

    # Cycle: every old record is updated, even after one GBIF refuses; an outage stops there (next cycle).
    def match(self, name, kingdom=None):
        if name == "Parus major":
            raise _http_error(400, "https://api.gbif.org/v1/species/match")
        return Taxon({"Turdus merula": 2, "Erithacus rubecula": 3}[name], name, "species", v=TAXON_VERSION)
    monkeypatch.setattr(Taxonomy, "match", match)
    monkeypatch.setattr(Taxonomy, "articles_stale", lambda self, data: False)
    assert w.refresh_taxa() == 2
    assert [store.load_taxon(w.db, k).get("v", 0) for k in (1, 2, 3)] == [0, TAXON_VERSION, TAXON_VERSION]
    monkeypatch.setattr(Taxonomy, "match", down)
    with pytest.raises(httpx.ConnectError):
        w.refresh_taxa()
    w.client.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_backups_are_private_from_the_start(tmp_path, monkeypatch):
    """Backup folder 700 and files 600, the temporary file too: it holds the API keys until they are removed. Those of
    earlier versions are fixed, and a temporary file left by a crash is deleted."""
    import sqlite3
    folder = tmp_path / "backups"
    folder.mkdir(mode=0o755)
    old, left = folder / "taxonero-2020-01-01.sqlite", folder / ".taxonero-2020-01-02.tmp"
    for f in (old, left):
        f.write_bytes(b"")
        f.chmod(0o644)
    os.utime(left, (1, 1))
    recent = folder / ".taxonero-2020-01-03.tmp"           # perhaps being written by the service (this is a command)
    recent.write_bytes(b"")
    mode = lambda p: oct(p.stat().st_mode & 0o777)
    before = os.umask(0o022)
    try:
        s, w = _local_worker(tmp_path, backup_keep=3)
        assert mode(folder) == "0o700" and mode(old) == "0o600" and not left.exists() and recent.exists()   # at start, before any backup
        recent.unlink()
        seen, real = [], sqlite3.connect

        def connect(path, *a, **k):
            if str(path).endswith(".tmp"):
                seen.append(mode(path))
            return real(path, *a, **k)
        monkeypatch.setattr("taxonero.work.backup.sqlite3.connect", connect)
        dest = w.backup(force=True)
        assert seen == ["0o600"] and mode(dest) == "0o600"
        # Failure halfway: nothing left behind.
        monkeypatch.setattr("taxonero.work.backup.sqlite3.connect", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            w.backup(force=True)
        assert sorted(p.name for p in folder.iterdir()) == [old.name, dest.name]
    finally:
        os.umask(before)
    w.client.close()


@pytest.mark.parametrize("device,minutes,paused,unloaded", [
    ("cuda", 0, False, False), ("cuda", 5, False, False),   # setting respected: 0 always kept, otherwise _watch_idle_models
    ("cpu", 5, False, True), ("cpu", 0, False, False),      # CPU: memory given back right away, unless 0
    ("cuda", 0, True, True), ("cpu", 0, True, True),        # pause button
])
def test_models_kept_at_the_end_of_the_queue(tmp_path, monkeypatch, device, minutes, paused, unloaded):
    from taxonero import hardware
    s, w = _local_worker(tmp_path, models_idle_minutes=minutes)
    monkeypatch.setattr(hardware, "release", lambda d: None)
    w.scan()

    def analyze(infer_only=False, db=None, **k):           # the only batch: the queue is empty afterwards
        n = db.execute("UPDATE asset SET analyzed_at = 1 WHERE analyzed_at IS NULL").rowcount
        db.commit()
        if paused:
            w.analysis_paused = True
        return n
    monkeypatch.setattr(w, "analyze", analyze)
    w._device = device
    w._both_phases({"analyzed": 0}, lambda: True)
    assert w.models_loaded is not unloaded
    w.client.close()


def test_retry_after_as_seconds_or_date(monkeypatch):
    """RFC 9110: Retry-After is a number of seconds or a date. Never more than a minute, nor a crash."""
    import time
    from email.utils import formatdate
    import httpx
    from taxonero import store
    from taxonero.taxonomy import Taxonomy
    tx = Taxonomy(store.connect(":memory:"))
    tx.min_interval = 0.0
    waits, header = [], []

    def handler(req):
        return httpx.Response(429, headers={"Retry-After": header.pop(0)}) if header else httpx.Response(200, json={"ok": 1})
    tx.http = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(time, "sleep", waits.append)
    now = time.time()
    values = ["7", formatdate(now + 20, usegmt=True), formatdate(now + 9000, usegmt=True), formatdate(now - 50, usegmt=True), "soon"]
    for fetch in (tx._fetch, tx.fetch_bytes):
        waits.clear()
        header[:] = values
        assert fetch("https://api.gbif.org/v1/x")
        assert waits[0] == 7 and 17 <= waits[1] <= 20 and waits[2] == 60 and waits[3] == 0 and waits[4] == 16
        waits.clear()
        header[:] = ["9000", "-3", "nan"]
        fetch("https://api.gbif.org/v1/x")
        assert waits == [60, 0, 4]


def test_thumbnail_not_generated_yet_does_not_hide_the_photo(tmp_path):
    """Immich answers 404 for the thumbnail of a photo it has just received: the photo is there, and comes later. Only
    one that Immich no longer knows is hidden."""
    from taxonero import worker
    errors = {"p0": _http_error(404, text="Asset media not found"), "p1": _http_error(404, text="Asset media not found")}
    w, state = _image_worker(tmp_path, 4, errors)
    w.client.get_asset = lambda aid, missing_ok=False: None if aid == "p1" else {"id": aid}
    w.analyze()
    assert state() == {"p0": (0, False, False), "p1": (0, False, True), "p2": (0, True, False), "p3": (0, True, False)}
    assert w.analyze() == 0                                # not again before the next cycle
    w.new_cycle()
    w.analyze()
    assert state()["p0"] == (0, False, False)
    # Limit: after a day without a thumbnail, counted as a failure, then given up.
    w._no_image["p0"] -= worker.IMAGE_WAIT + 1
    for k in (1, 2, 3):
        w.new_cycle()
        w.analyze()
        assert state()["p0"] == (k, False, False)
    assert w.pending_analysis() == 0
    # Thumbnail there at last.
    w.db.execute("UPDATE asset SET fail_count = 0")
    del errors["p0"]
    w.new_cycle()
    w.analyze()
    assert state()["p0"] == (0, True, False) and not w._no_image


def test_many_thumbnails_not_generated_yet_suspend_the_cycle(tmp_path):
    """Large import in Immich: two requests per photo for the whole queue at every cycle would only slow it down."""
    from taxonero import worker
    n = 27
    errors = {f"p{i}": _http_error(404) for i in range(n)}
    w, state = _image_worker(tmp_path, n, errors)
    asked = []
    w.client.get_asset = lambda aid, missing_ok=False: asked.append(aid) or {"id": aid}
    with pytest.raises(worker.Unavailable):
        w.analyze()
    assert len(asked) == worker.NOT_READY_PHOTOS and all(v == (0, False, False) for v in state().values())


def _raw_folder(tmp_path, monkeypatch, orientation, preview):
    """Folder with one RAW (a TIFF under that name: ExifTool reads its orientation) and its embedded JPEG."""
    from PIL import Image
    from taxonero.sources.local import LocalFolder
    root = tmp_path / "raw"
    root.mkdir()
    exif = Image.Exif()
    exif[0x0112] = orientation
    Image.new("RGB", (600, 400)).save(root / "a.nef", "TIFF", exif=exif)
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(LocalFolder, "_binary", lambda self, p, tag: preview if tag == "PreviewImage" else None)
    src = LocalFolder(root, tmp_path / "data", dry_run=False)
    list(src.iter_assets())
    return src, src.asset_id("a.nef")


def _embedded(size, top, orientation=None):
    """JPEG whose red side is `top`: left, top, right, bottom."""
    import io
    from PIL import Image
    im = Image.new("RGB", size, (0, 0, 255))
    w, h = size
    im.paste((255, 0, 0), {"left": (0, 0, w // 4, h), "right": (w - w // 4, 0, w, h), "top": (0, 0, w, h // 4), "bottom": (0, h - h // 4, w, h)}[top])
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95, exif=exif)
    return buf.getvalue()


@pytest.mark.parametrize("orientation,size,red,own", [
    (6, (600, 400), "left", None),       # camera turned: preview lying down, no orientation of its own
    (8, (600, 400), "right", None),
    (3, (600, 400), "bottom", None),
    (6, (600, 400), "left", 6),          # preview with its own orientation
    (6, (400, 600), "top", None),        # already upright
    (1, (600, 400), "top", None),
])
def test_raw_preview_is_upright(tmp_path, monkeypatch, orientation, size, red, own):
    import io
    from PIL import Image
    src, aid = _raw_folder(tmp_path, monkeypatch, orientation, _embedded(size, red, own))
    a = src.get_asset(aid)["exifInfo"]
    for data in (src.thumbnail(aid, "thumbnail"), src.thumbnail(aid), src.original(aid)):
        im = Image.open(io.BytesIO(data))
        assert im.getexif().get(0x0112, 1) == 1
        assert (im.width < im.height) == (orientation == 6 or orientation == 8) == (a["exifImageWidth"] < a["exifImageHeight"])
        r, _, b = im.convert("RGB").getpixel((im.width // 2, im.height // 10))
        assert r > 200 and b < 60                          # the red side is up
    src.close()


def test_raw_thumbnails_of_earlier_versions_are_made_again(tmp_path, monkeypatch):
    import sqlite3
    from taxonero.sources.local import LocalFolder
    from PIL import Image
    src, aid = _raw_folder(tmp_path, monkeypatch, 6, _embedded((600, 400), "left"))
    Image.new("RGB", (60, 40)).save(src.root / "b.jpg")
    list(src.iter_assets())
    jpg = src.asset_id("b.jpg")
    for i in (aid, jpg):
        src.thumbnail(i)
    raw, other = src.thumbs / f"{aid}-1440.jpg", src.thumbs / f"{jpg}-1440.jpg"
    raw.write_bytes(b"lying down")
    src.close()
    db = sqlite3.connect(tmp_path / "data" / "local-source.sqlite")
    db.execute("PRAGMA user_version = 0")                  # as 0.5.6 leaves it
    db.commit()
    db.close()
    src = LocalFolder(src.root, tmp_path / "data", dry_run=False)
    assert not raw.exists() and other.exists()
    src.thumbnail(aid)
    src.close()
    src = LocalFolder(src.root, tmp_path / "data", dry_run=False)
    assert raw.exists()                                    # once
    src.close()


BOX = (0.1, 0.2, 0.3, 0.4)


def _lying_worker(tmp_path, monkeypatch, orientation=6, preview=None, names=("a.nef",), version=0):
    """Data folder as 0.5.6 leaves it: a confirmed box on each photo, placed on the preview as it is embedded, and an AI
    result waiting for the check."""
    import sqlite3
    from PIL import Image
    from taxonero import store
    from taxonero.config import Settings
    src, _ = _raw_folder(tmp_path, monkeypatch, orientation, preview or _embedded((600, 400), "left"))
    exif = Image.Exif()
    exif[0x0112] = orientation
    for n in names:
        if n.endswith(".jpg"):
            Image.new("RGB", (600, 400)).save(src.root / n, exif=exif)
        elif n != "a.nef":
            (src.root / n).write_bytes((src.root / "a.nef").read_bytes())
    s = Settings(data_dir=tmp_path / "data", gbif_local=False, dashboard_no_auth=True, source="local", photos_dir=src.root)
    db = store.connect(s.db_path)
    for a in list(src.iter_assets()):
        store.upsert_asset(db, a)
        db.execute("INSERT INTO detection (asset_id, x, y, w, h, source, status, confirmed_by, taxon_key, taxon_rank, score, created_at, reviewed_at) "
                   "VALUES (?, ?, ?, ?, ?, 'auto', 'confirmed', 'user', 7, 'species', 0.9, 100, 200)", (a["id"], *BOX))
        db.execute("INSERT INTO inferred VALUES (?, x'00', 100)", (a["id"],))
    db.execute("DELETE FROM state WHERE key = 'raw_upright'")
    db.commit()
    db.close()
    src.close()
    sdb = sqlite3.connect(tmp_path / "data" / "local-source.sqlite")
    sdb.execute(f"PRAGMA user_version = {version}")
    sdb.commit()
    sdb.close()
    return s


def _open_worker(s):
    from taxonero.worker import Worker

    class NoAnalyzer:
        def analyze(self, *a, **k):
            return []
    return Worker(s, analyzer=NoAnalyzer())


def _boxes(w):
    return {r["file_name"]: tuple(round(r[k], 6) for k in "xywh") for r in w.db.execute(
        "SELECT a.file_name, d.x, d.y, d.w, d.h FROM detection d JOIN asset a USING (asset_id) ORDER BY d.id DESC")}


@pytest.mark.parametrize("orientation", range(1, 9))
def test_boxes_of_lying_raws_follow_the_picture(tmp_path, monkeypatch, orientation):
    """The box is still around the same part of the picture: checked against the turn Pillow makes of a drawn box."""
    import io
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (600, 400), (0, 0, 255))
    x, y, bw, bh = BOX
    ImageDraw.Draw(im).rectangle((600 * x, 400 * y, 600 * (x + bw) - 1, 400 * (y + bh) - 1), fill=(255, 0, 0))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95)
    w = _open_worker(_lying_worker(tmp_path, monkeypatch, orientation, buf.getvalue()))
    before = dict(w.db.execute("SELECT * FROM detection").fetchone())
    assert w.turn_raw_boxes() == (1 if orientation > 1 else 0)
    after = dict(w.db.execute("SELECT * FROM detection").fetchone())
    shown = Image.open(io.BytesIO(w.client.thumbnail(before["asset_id"])))
    red = shown.convert("RGB").split()[0].point(lambda v: 255 if v > 128 else 0).getbbox()
    box = [after["x"] * shown.width, after["y"] * shown.height, (after["x"] + after["w"]) * shown.width, (after["y"] + after["h"]) * shown.height]
    assert all(abs(a - b) <= 2 for a, b in zip(box, red)), (box, red)
    assert {k: v for k, v in before.items() if k not in "xywh"} == {k: v for k, v in after.items() if k not in "xywh"}
    w.client.close()


def test_boxes_turned_once_even_after_a_restart(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    s = _lying_worker(tmp_path, monkeypatch)
    w = _open_worker(s)
    assert w.db.execute("SELECT count(*) FROM inferred").fetchone()[0] == 0   # made again on the upright picture
    assert w.run_once() and _boxes(w) == {"a.nef": (0.4, 0.1, 0.4, 0.3)}
    assert "a.nef" in caplog.text
    assert w.turn_raw_boxes() == 0
    w.client.close()
    w = _open_worker(s)
    w.run_once()
    assert w.turn_raw_boxes() == 0 and _boxes(w) == {"a.nef": (0.4, 0.1, 0.4, 0.3)}
    w.client.close()


def test_turning_the_boxes_stopped_halfway_goes_on(tmp_path, monkeypatch):
    """Stopped after a photo, and in the middle of one (nothing half written): the others are turned at the next start."""
    import sqlite3
    from taxonero.worker import Interrupted
    s = _lying_worker(tmp_path, monkeypatch, names=("a.nef", "b.nef", "c.nef"))
    w = _open_worker(s)
    calls, real = [], w._checkpoint

    def stop():
        calls.append(1)
        if len(calls) == 2:
            raise Interrupted()
        real()
    w._checkpoint = stop
    with pytest.raises(Interrupted):
        w.turn_raw_boxes()
    turned = (0.4, 0.1, 0.4, 0.3)
    assert sorted(_boxes(w).values()) == sorted([turned, BOX, BOX])
    w.db.close()
    w = _open_worker(s)
    w.db.execute("CREATE TRIGGER cut BEFORE DELETE ON raw_box BEGIN SELECT RAISE(ABORT, 'power cut'); END")   # box written, not yet noted as done
    w.db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        w.turn_raw_boxes()
    assert sorted(_boxes(w).values()) == sorted([turned, BOX, BOX])
    w.db.close()
    w = _open_worker(s)
    w.db.execute("DROP TRIGGER cut")
    w.db.commit()
    assert w.turn_raw_boxes() == 2 and set(_boxes(w).values()) == {turned}
    w.client.close()


@pytest.mark.parametrize("why,orientation,preview,names,version", [
    ("own orientation", 6, ((600, 400), "left", 6), ("a.nef",), 0),
    ("already upright", 6, ((400, 600), "top", None), ("a.nef",), 0),
    ("camera level", 1, ((600, 400), "top", None), ("a.nef",), 0),
    ("already opened by a version that shows them upright", 6, ((600, 400), "left", None), ("a.nef",), 1),
])
def test_boxes_of_the_other_raws_stay(tmp_path, monkeypatch, why, orientation, preview, names, version):
    w = _open_worker(_lying_worker(tmp_path, monkeypatch, orientation, _embedded(*preview), names, version))
    assert w.turn_raw_boxes() == 0 and _boxes(w) == {"a.nef": BOX}
    assert not w.db.execute("SELECT 1 FROM raw_box").fetchone() and not list((w.s.data_dir / "backups").glob("*"))
    w.client.close()


def test_boxes_of_a_jpeg_stay(tmp_path, monkeypatch):
    w = _open_worker(_lying_worker(tmp_path, monkeypatch, names=("a.nef", "b.jpg")))
    assert w.turn_raw_boxes() == 1 and _boxes(w) == {"a.nef": (0.4, 0.1, 0.4, 0.3), "b.jpg": BOX}
    assert [r[0] for r in w.db.execute("SELECT a.file_name FROM inferred JOIN asset a USING (asset_id)")] == ["b.jpg"]
    w.client.close()


def test_boxes_made_on_the_upright_picture_are_never_turned(tmp_path, monkeypatch):
    """Drawn, or moved by the user, between the start of the new version and the turn (folder not mounted meanwhile); and
    a box that gets the id of a deleted one."""
    s = _lying_worker(tmp_path, monkeypatch, names=("a.nef", "b.nef", "c.nef"))
    w = _open_worker(s)
    aid = lambda n: w.client.asset_id(n)
    away = w.client.root.rename(tmp_path / "away")
    assert w.turn_raw_boxes() == 0 and set(_boxes(w).values()) == {BOX}       # file out of reach: later
    add = ("INSERT INTO detection (id, asset_id, x, y, w, h, source, status, created_at) VALUES (?, ?, 0.1, 0.2, 0.3, 0.4, 'manual', 'confirmed', 300)")
    w.db.execute("UPDATE detection SET x = 0.5 WHERE asset_id = ?", (aid("b.nef"),))
    last = w.db.execute("SELECT max(id) FROM detection").fetchone()[0]
    reused = w.db.execute("SELECT asset_id FROM detection WHERE id = ?", (last,)).fetchone()[0]
    w.db.execute("DELETE FROM detection WHERE id = ?", (last,))
    w.db.execute(add, (last, reused))
    w.db.execute(add, (None, aid("a.nef")))
    w.db.commit()
    away.rename(w.client.root)
    w.turn_raw_boxes()
    rows = [tuple(round(v, 6) for v in r) for r in w.db.execute("SELECT x, y, w, h FROM detection WHERE created_at = 300")]
    assert rows == [BOX, BOX]
    if reused != aid("b.nef"):
        assert w.db.execute("SELECT x FROM detection WHERE asset_id = ?", (aid("b.nef"),)).fetchone()[0] == 0.5
    assert not w.db.execute("SELECT 1 FROM raw_box").fetchone()
    w.client.close()


def test_database_saved_before_turning_the_boxes(tmp_path, monkeypatch):
    """Even with the daily backups off. Restored, it is turned again; if it cannot be written, nothing is turned."""
    import shutil
    s = _lying_worker(tmp_path, monkeypatch)
    s.backup_keep = 0
    w = _open_worker(s)
    real = w._write_backup
    w._write_backup = lambda tmp: (_ for _ in ()).throw(OSError("disk full"))
    with pytest.raises(OSError):
        w.turn_raw_boxes()
    assert _boxes(w) == {"a.nef": BOX}
    w._write_backup = real
    assert w.turn_raw_boxes() == 1
    saved = list((s.data_dir / "backups").iterdir())
    assert len(saved) == 1 and saved[0].name.startswith("before-raw-turn-")
    w.client.close()
    w.db.close()
    for f in s.data_dir.glob("taxonero.sqlite*"):
        f.unlink()
    shutil.copy(saved[0], s.db_path)
    w = _open_worker(s)
    assert _boxes(w) == {"a.nef": BOX} and w.turn_raw_boxes() == 1 and _boxes(w) == {"a.nef": (0.4, 0.1, 0.4, 0.3)}
    w.client.close()


def test_reanalysis_of_a_lying_raw_turns_its_boxes_first(tmp_path, monkeypatch):
    """Asked for before the cycle came to it: otherwise the reviewed box, still lying, would not be recognised."""
    w = _open_worker(_lying_worker(tmp_path, monkeypatch, names=("a.nef", "b.nef")))
    w.reanalyze(w.client.asset_id("a.nef"))
    assert _boxes(w) == {"a.nef": (0.4, 0.1, 0.4, 0.3), "b.nef": BOX}
    w.client.close()


def _identify_web(tmp_path, monkeypatch):
    """Dashboard and public page with an analyser that finds nothing; images really decoded are counted."""
    from taxonero import pipeline
    from taxonero.web import identify
    s, w = _local_worker(tmp_path, public_identify=True)
    decoded, real = [], pipeline.open_image

    def open_image(data, *a):
        im = real(data, *a)
        decoded.append(im.size)
        return im
    monkeypatch.setattr(identify, "open_image", open_image)
    return s, w, decoded


def _image(size, fmt, **kw):
    import io
    from PIL import Image
    b = io.BytesIO()
    Image.new("L", size, 90).save(b, fmt, **kw)
    return b.getvalue()


@pytest.mark.parametrize("path", ["/api/public/identify", "/api/identify"])
def test_identify_refuses_too_many_pixels_before_decoding(tmp_path, monkeypatch, path):
    s, w, decoded = _identify_web(tmp_path, monkeypatch)
    with _web(s, w) as web:
        for data in (_image((9000, 6000), "PNG"), _image((14000, 13500), "PNG"), _image((9000, 6000), "JPEG", progressive=True),
                     _image((14000, 11000), "JPEG")):
            r = web.post(path, content=data)
            assert r.status_code == 413 and r.json()["detail"]["code"] == "too_many_pixels", r.text
        assert not decoded
        assert web.post(path, content=_image((9000, 6000), "JPEG")).status_code == 200   # decoded at a reduced size
        assert web.post(path, content=_image((800, 600), "PNG")).status_code == 200
        assert web.post(path, content=b"not an image").json()["detail"]["code"] == "bad_image"
    assert len(decoded) == 2 and max(decoded[0]) <= 4096


def test_public_identify_busy_costs_nothing_and_slow_upload_ends(tmp_path, monkeypatch):
    import asyncio
    import threading
    from taxonero.web import identify
    s, w, _ = _identify_web(tmp_path, monkeypatch)
    monkeypatch.setattr(identify, "PUBLIC_AT_ONCE", 1)
    monkeypatch.setattr(identify, "PUBLIC_PER_ADDRESS", 2)
    monkeypatch.setattr(identify, "READ_TIMEOUT", 0.5, raising=False)
    started, go = threading.Event(), threading.Event()
    w._analyzer.analyze = lambda *a, **k: (started.set(), go.wait(10), [])[2]
    img = _image((80, 60), "PNG")
    with _web(s, w) as web:
        first = threading.Thread(target=lambda: web.post("/api/public/identify", content=img))
        first.start()
        assert started.wait(10)
        codes = [web.post("/api/public/identify", content=img).json()["detail"]["code"] for _ in range(4)]
        go.set()
        first.join()
        assert codes == ["public_busy"] * 4
        assert web.post("/api/public/identify", content=img).status_code == 200   # second image of the two allowed
        assert web.post("/api/public/identify", content=img).json()["detail"]["code"] == "too_many_requests"
    # Body that never ends: refused after READ_TIMEOUT, and the place is given back.
    monkeypatch.setattr(identify, "PUBLIC_PER_ADDRESS", 20)
    app = _web(s, w).app

    async def slow():
        sent, first = [], [True]

        async def receive():
            if first:
                first.clear()
                return {"type": "http.request", "body": b"x", "more_body": True}
            await asyncio.sleep(30)

        async def send(m):
            sent.append(m)
        scope = {"type": "http", "method": "POST", "path": "/api/public/identify", "raw_path": b"/api/public/identify", "query_string": b"",
                 "headers": [(b"host", b"testserver")], "client": ("9.9.9.9", 1), "server": ("testserver", 80), "scheme": "http",
                 "http_version": "1.1", "asgi": {"version": "3.0"}, "root_path": ""}
        await asyncio.wait_for(app(scope, receive, send), 5)
        return sent[0]["status"]
    assert asyncio.run(slow()) == 408 and asyncio.run(slow()) == 408


HANGING = """import sys, time
args = []
for line in sys.stdin:
    line = line.rstrip("\\n")
    if line != "-execute":
        args.append(line)
        continue
    if any("hang" in a for a in args):
        time.sleep(600)
    print('[{"SourceFile": "ok"}]\\n{done}', flush=True)
    print("{done}", file=sys.stderr, flush=True)
    args = []
"""


def test_exiftool_that_no_longer_answers_is_restarted(tmp_path, monkeypatch):
    """One file ExifTool never comes back from (network drive gone, broken file): no source could be read any more."""
    import sys
    import threading
    import time
    from taxonero.sources import exiftool
    monkeypatch.setattr(exiftool, "TIMEOUT", 1, raising=False)
    monkeypatch.setattr(exiftool, "TIMEOUT_PER_FILE", 0, raising=False)
    fake = tmp_path / "fake.py"
    fake.write_text(HANGING)
    et, out = exiftool.ExifTool([sys.executable, str(fake)]), {}

    def use():
        et.read(["a"], [])
        first = et._proc
        try:
            et.write("hang.xmp", ["-x"])
        except exiftool.ExifToolError as e:
            out["error"] = str(e)
        out["killed"] = first.poll() is not None
        out["read"] = et.read(["a", "hang.jpg", "b"], [])      # the two others are read all the same
    th = threading.Thread(target=use, daemon=True)
    t0 = time.monotonic()
    th.start()
    th.join(20)
    if th.is_alive():
        et._proc.kill()
    assert not th.is_alive() and time.monotonic() - t0 < 15
    assert "no answer" in out["error"] and out["killed"]
    assert len(out["read"]) == 2
    et.close()


def _folder_of(tmp_path, n, gone):
    """Folder source with n photos, `gone` of them in a sub-folder."""
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.worker import Worker
    ph = tmp_path / "ph"
    (ph / "nas").mkdir(parents=True)
    for i in range(n):
        Image.new("RGB", (8, 8)).save(ph / ("nas" if i < gone else ".") / f"{i}.jpg")
    s = Settings(data_dir=tmp_path / "data", gbif_local=False, dashboard_no_auth=True, source="local", photos_dir=ph)
    w = Worker(s, analyzer=object())
    w.check(), w.scan()
    return s, w, ph


def test_folder_unmounted_does_not_hide_its_photos(tmp_path, caplog):
    s, w, ph = _folder_of(tmp_path, 40, 25)
    hidden = lambda: w.db.execute("SELECT count(*) FROM asset WHERE missing_at IS NOT NULL").fetchone()[0]
    (ph / "nas").rename(tmp_path / "unmounted")
    (ph / "nas").mkdir()
    w.reconcile(force=True)
    assert hidden() == 0 and "25 of 40" in caplog.text
    with _web(s, w) as web:
        assert web.get("/api/status").json()["gone"] == [{"id": "", "label": w.source_label("") or "local", "n": 25, "of": 40}]
        # Back again: nothing left to say.
        (ph / "nas").rmdir()
        (tmp_path / "unmounted").rename(ph / "nas")
        w.reconcile(force=True)
        assert web.get("/api/status").json()["gone"] == [] and hidden() == 0
        # Really deleted: hidden once the user says so, at the next cycle.
        (ph / "nas").rename(tmp_path / "unmounted")
        w.reconcile(force=True)
        assert hidden() == 0
        assert web.post("/api/sources/gone", json={"id": ""}).status_code == 200
        w.reconcile()
        assert hidden() == 25 and web.get("/api/status").json()["gone"] == []
        # Agreed for those only: the next ones are held back again.
        (tmp_path / "unmounted").rename(ph / "nas")
        w.reconcile(force=True)
        assert hidden() == 0
        (ph / "nas").rename(tmp_path / "unmounted")
        w.reconcile(force=True)
        assert hidden() == 0


@pytest.mark.parametrize("n", [40, 3])
def test_every_photo_deleted_can_be_confirmed(tmp_path, n):
    """Empty source: nothing is hidden without asking, whatever the number of photos, but the user can say so."""
    s, w, ph = _folder_of(tmp_path, n, 0)
    hidden = lambda: w.db.execute("SELECT count(*) FROM asset WHERE missing_at IS NOT NULL").fetchone()[0]
    for f in ph.glob("*.jpg"):
        f.unlink()
    w.reconcile(force=True)
    with _web(s, w) as web:
        assert hidden() == 0 and [(g["n"], g["of"]) for g in web.get("/api/status").json()["gone"]] == [(n, n)]
        assert web.post("/api/sources/gone", json={"id": ""}).status_code == 200
        w.reconcile()
        assert hidden() == n and web.get("/api/status").json()["gone"] == []
        w.reconcile(force=True)                            # all hidden already: nothing to ask again
        assert web.get("/api/status").json()["gone"] == []


def test_agreement_covers_the_photos_shown_only(tmp_path):
    """More photos disappear between the answer and the next check: asked again."""
    s, w, ph = _folder_of(tmp_path, 60, 25)
    for f in (ph / "nas").iterdir():
        f.unlink()
    w.reconcile(force=True)
    w.accept_gone("", w.db)
    for f in list(ph.glob("*.jpg"))[:30]:
        f.unlink()
    w.reconcile()
    assert w.db.execute("SELECT count(*) FROM asset WHERE missing_at IS NOT NULL").fetchone()[0] == 0
    assert w.gone_waiting(w.db)[0]["n"] == 55


def test_analysis_does_not_hide_the_photos_of_an_unmounted_folder(tmp_path):
    """Photos still to analyse in a folder that is now empty: left for the daily check, which asks."""
    s, w, ph = _folder_of(tmp_path, 40, 25)
    hidden = lambda: w.db.execute("SELECT count(*) FROM asset WHERE missing_at IS NOT NULL").fetchone()[0]

    class Analyzer:
        open_mode = None

        def __getattr__(self, name):
            return lambda *a, **k: []
    w._analyzer = Analyzer()
    (ph / "nas").rename(tmp_path / "unmounted")
    (ph / "nas").mkdir()
    next(ph.glob("*.jpg")).unlink()                        # really deleted, next to others: hidden right away
    w.analyze()
    assert hidden() == 1


def test_a_few_deleted_photos_are_still_hidden(tmp_path):
    s, w, ph = _folder_of(tmp_path, 40, 5)
    for f in (ph / "nas").iterdir():
        f.unlink()
    assert w.reconcile(force=True) == {"missing": 5, "back": 0}


@pytest.mark.parametrize("first", ["taxon", "names", "higher", "identify"])
def test_gbif_request_does_not_hold_back_identification(tmp_path, monkeypatch, first):
    """GBIF slow for one request: the others are not kept waiting behind the lock of the models."""
    import threading
    from taxonero import store
    from taxonero.pipeline import Analyzer, Candidate
    from taxonero.taxonomy import Taxonomy
    s, w = _local_worker(tmp_path)

    class Classifier:
        def classify(self, images):
            name = "Slow slow" if images[0].width == 81 else "Fast fast"
            return [[Candidate(name, 0.9, {"kingdom": "Animalia"}, None, name)] for _ in images]
    w._analyzer = Analyzer(None, Classifier(), None)
    asked, go = threading.Event(), threading.Event()

    def match(self, name, *a, **k):
        if name.startswith("Slow"):
            asked.set()
            go.wait(20)
        return None
    monkeypatch.setattr(Taxonomy, "match", match)
    monkeypatch.setattr(Taxonomy, "prefetch_candidates", lambda *a, **k: None)
    store.save_taxon(w.db, 5, json.dumps({"scientific_name": "Vulpes vulpes", "rank": "species", "lineage": {"genus": "Slow", "kingdom": "Animalia"}}))
    aid = w.db.execute("SELECT asset_id FROM asset").fetchone()
    if aid is None:
        w.scan()
        aid = w.db.execute("SELECT asset_id FROM asset").fetchone()
    w.db.execute("INSERT INTO detection (asset_id, x, y, w, h, source, status, taxon_key, taxon_rank, candidates, created_at) "
                 "VALUES (?, 0, 0, 1, 1, 'manual', 'confirmed', 5, 'species', '[]', 1)", (aid[0],))
    w.db.commit()
    done = threading.Event()
    with _web(s, w) as web:
        call = {"taxon": lambda: web.get("/api/taxon/1?name=Slow slow"),
                "names": lambda: web.post("/api/names", json=[{"key": 1, "name": "Slow slow"}]),
                "higher": lambda: web.get("/api/higher/genus/Slow"),
                "identify": lambda: web.post("/api/identify", content=_image((81, 60), "PNG"))}[first]
        a = threading.Thread(target=call)
        a.start()
        try:
            assert asked.wait(10)
            b = threading.Thread(target=lambda: (web.post("/api/identify", content=_image((80, 60), "PNG")), done.set()))
            b.start()
            assert done.wait(5), "identification kept waiting by a GBIF request"
        finally:
            go.set()
            a.join()
            b.join()


def test_log_masks_the_keys_of_added_sources(tmp_path):
    import logging
    from taxonero import logbuffer, store
    from taxonero.worker import Worker
    s, w = _local_worker(tmp_path)
    spec = {"id": "s1", "type": "immich", "url": "http://127.0.0.1:9", "key": "second-account-key", "label": "B"}
    store.set_state(w.db, "sources", json.dumps([spec]))
    w.db.commit()
    w = Worker(s, analyzer=object())
    buf = logbuffer.LogBuffer()
    buf.bind(s)
    with pytest.raises(Exception):
        w.set_source_key("s1", "key-just-typed")           # refused, but it may be in the error
    for key in ("second-account-key", "key-just-typed"):
        buf.emit(logging.LogRecord("x", logging.ERROR, "", 1, f"refused with {key}", (), None))
    text = (tmp_path / logbuffer.FILENAME).read_text() + json.dumps(buf.read())
    assert "second-account-key" not in text and "key-just-typed" not in text and "refused with ***" in text


def test_article_unreachable_is_not_a_missing_page(tmp_path, monkeypatch):
    import httpx
    from taxonero import store
    from taxonero.taxonomy import Taxonomy
    s, w = _local_worker(tmp_path)

    def down(self, url, *a, **k):
        raise httpx.ConnectError("no network")
    monkeypatch.setattr(Taxonomy, "_fetch", down)
    new = {"scientific_name": "Vulpes vulpes", "rank": "species", "lineage": {}, "vernacular": {}}
    store.save_taxon(w.db, 1, json.dumps({**new, "wikipedia": {"en": "https://en.wikipedia.org/wiki/Red_fox"}, "v": 99}))
    store.save_taxon(w.db, 2, json.dumps({**new, "wikipedia": {}, "v": 99}))
    store.save_taxon(w.db, 3, json.dumps({**new, "wikipedia": {}}))        # articles not looked for yet: nothing known
    w.db.commit()
    monkeypatch.setattr(Taxonomy, "articles_stale", staticmethod(lambda t: t.get("v") != 99))
    with _web(s, w) as web:
        got = {k: web.get(f"/api/wiki/{k}") for k in (1, 2, 3)}
    assert {k: (r.status_code, r.json()["detail"]["code"]) for k, r in got.items()} == {
        1: (502, "wiki_unavailable"), 2: (404, "no_page"), 3: (502, "wiki_unavailable")}


def test_search_by_synonym_leads_to_the_accepted_name(tmp_path, monkeypatch):
    """A synonym finds its accepted taxon, named only once, with the name typed ("matched"). Order: exact accepted name, exact
    synonym, beginnings. Same answer from the GBIF API when there is no local copy; a doubtful name is not offered."""
    import sqlite3
    from taxonero.backbone import SCHEMA, Backbone
    from taxonero.taxonomy import Taxonomy
    rows = [(1, None, "SPECIES", "ACCEPTED", "Parrotus longinomen"), (2, 1, "SPECIES", "SYNONYM", "Parrotus novus"),
            (3, None, "SPECIES", "ACCEPTED", "Parrotus novusculus"), (4, None, "SPECIES", "DOUBTFUL", "Parrotus novusdub"),
            (5, 1, "SPECIES", "HETEROTYPIC_SYNONYM", "Parrotus novusbis"), (6, None, "GENUS", "ACCEPTED", "Parrotus"),
            (7, 1, "SPECIES", "SYNONYM", "Parrotus longinomen")]
    path = tmp_path / "bb.sqlite"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO taxon (key, accepted, rank, status, name) VALUES (?, ?, ?, ?, ?)", rows)
    db.executemany("INSERT INTO taxon (key, rank, status, name) VALUES (?, 'SPECIES', 'ACCEPTED', ?)",
                   [(100 + i, f"Parrotus aaaaaa{i:03d}") for i in range(80)])
    db.execute("INSERT OR REPLACE INTO meta VALUES ('version', 'test')")
    db.commit()
    bb = Backbone(path)
    local = lambda q: [(h["gbif_key"], h.get("matched")) for h in bb.search(q)]
    assert local("parrotus NOVUS") == [(1, "Parrotus novus"), (3, None)]
    assert local("Parrotus longinomen") == [(1, None)] and local("Parrotus novusd") == []
    assert local("Parrotus")[0] == (6, None)   # exact name, not lost behind the 80 species of the genus

    answers = {k: {"key": k, "acceptedKey": a, "rank": r, "status": st, "taxonomicStatus": st, "canonicalName": n, "synonym": a is not None}
               for k, a, r, st, n in rows}

    def get(self, url, params=None, ttl=0):
        if url.endswith("/search"):
            return {"results": []}
        if url.endswith("/suggest"):   # as GBIF answers: no acceptedKey here
            return [{k: v for k, v in answers[i].items() if k != "acceptedKey"} for i in (3, 5, 2, 4) if answers[i]["canonicalName"].lower().startswith(params["q"].lower())]
        return answers[int(url.rsplit("/", 1)[1])]
    monkeypatch.setattr(Taxonomy, "get", get)
    (tmp_path / "app").mkdir()
    s, w = _local_worker(tmp_path / "app")
    with _web(s, w) as web:
        got = [(h["gbif_key"], h.get("matched")) for h in web.get("/api/taxa/search", params={"q": "parrotus novusb"}).json()]
        assert got == [(1, "Parrotus novusbis")] == local("parrotus novusb")
        exact = web.get("/api/taxa/search", params={"q": "Parrotus novus"}).json()
    assert {h["gbif_key"] for h in exact} == {1, 3}


def test_interface_says_trial_mode_not_dry_run():
    import re
    root = Path(__file__).parent.parent / "src" / "taxonero" / "static" / "i18n"
    left = [(p.stem, k) for p in root.glob("*.json") for k, v in json.loads(p.read_text(encoding="utf-8")).items()
            if re.search(r"dry[- ]run", v, re.I)]
    assert not left


def _huge_files(tmp_path, dim=4, names=None):
    """Small files in the format of BioCLIP 2.5: (spec, names, embeddings, complement)."""
    from dataclasses import replace
    import numpy as np
    from taxonero import classifiers
    from taxonero.species_model import LANDMARKS
    spec = classifiers.get("bioclip-2.5-huge")
    row = lambda name: [["Animalia", "Chordata", "Class", "Order", "Family", *name.split()], ""]
    shifted = [["Animalia", "Chordata", "Squamata", "Lacertidae", "Podarcis", "muralis", ""], ""]   # as published: a rank lost
    published = [*(row(n) for n in LANDMARKS[4:]), shifted]
    extra = [row(n) for n in (names or LANDMARKS[:4])]
    rng = np.random.default_rng(0)
    paths = [tmp_path / n for n in ("names.json", "emb.npy", "extra.json", "extra.npy")]
    vectors = {}
    for listed, path in ((published, paths[1]), (extra, paths[3])):
        v = rng.normal(size=(dim, len(listed))).astype(np.float32)
        v /= np.linalg.norm(v, axis=0)
        np.save(path, v)
        vectors[path.name] = v
    paths[0].write_text(json.dumps(published))
    paths[2].write_text(json.dumps({"model": spec.id, "revision": spec.weights.revision, "list": spec.names.revision,
                                    "hidden": [len(published) - 1], "names": extra}))
    return replace(spec, dim=dim, species=len(published), complement_species=len(extra)), *paths, vectors


def test_species_list_of_2_5_refuses_what_does_not_go_together(tmp_path):
    """Names, embeddings and complement of another model, another list or another size: a clear refusal, never species
    named from the wrong rows. A list without lizards, snakes or bony fish is refused too."""
    import numpy as np
    from dataclasses import replace
    from taxonero.classifiers import ModelFiles
    from taxonero.species_model import SpeciesList
    spec, names, emb, extra, extra_emb, _ = _huge_files(tmp_path)
    ok = SpeciesList(spec, names, emb, (extra, extra_emb))
    assert len(ok.lineages) == 9 and list(ok.hidden) == [4]

    def refused(match, *args):
        with pytest.raises(ModelFiles, match=match) as e:
            SpeciesList(*args)
        assert e.value.code == "mismatch"
    refused("expected for BioCLIP 2.5", replace(spec, dim=3), names, emb, (extra, extra_emb))      # embeddings of another model
    refused("expected for BioCLIP 2.5", replace(spec, species=6), names, emb, (extra, extra_emb))  # another list
    refused("no Podarcis muralis, Natrix natrix, Testudo hermanni, Salmo trutta", spec, names, emb)
    np.save(tmp_path / "long.npy", 3 * np.load(extra_emb))
    refused("not normalised", spec, names, emb, (extra, tmp_path / "long.npy"))
    data = json.loads(extra.read_text())
    for k in ("model", "revision", "list"):
        (tmp_path / "other.json").write_text(json.dumps(data | {k: "another"}))
        refused("another model or another list", spec, names, emb, (tmp_path / "other.json", extra_emb))


def test_scores_of_both_lists_share_one_softmax(tmp_path):
    """The published list and its complement: one probability over all the names, the shifted entries at zero, the
    temperature applied, and the same answer in the way a GPU computes (half precision, by pieces)."""
    from types import SimpleNamespace
    import numpy as np
    import torch
    from taxonero import species_model
    spec, names, emb, extra, extra_emb, v = _huge_files(tmp_path, dim=16)
    listed = species_model.SpeciesList(spec, names, emb, (extra, extra_emb))
    m = object.__new__(species_model.SpeciesModel)
    m.spec, m.device, m._torch, m.scale, m.species = SimpleNamespace(temperature=2.0), "cpu", torch, 10.0, listed
    m.texts, m.hidden = [torch.from_numpy(np.array(p)) for p in listed.parts], torch.from_numpy(listed.hidden)
    x = v["extra.npy"][:, 1] + .1 * v["emb.npy"][:, 0]   # close to Natrix natrix, in the complement
    x = torch.from_numpy(x / np.linalg.norm(x))[None]
    m.create_image_features = lambda images: x
    row = m.top([None], 9, 8)[0]
    z = 5.0 * (x.numpy()[0] @ np.concatenate([v["emb.npy"], v["extra.npy"]], 1))
    z[4] = -np.inf
    p = np.exp(z) / np.exp(z).sum()
    assert row[0][0][5:] == ("Natrix", "natrix") and [q for _, q in row] == pytest.approx(sorted(p, reverse=True), abs=1e-6)
    assert row[-1][1] == 0 and sum(q for _, q in row) == pytest.approx(1)
    m.device, m.texts = "gpu", [t.to(torch.float16) for t in m.texts]
    assert [q for _, q in m.top([None], 9, 8)[0]] == pytest.approx([q for _, q in row], abs=2e-3)


def _wait_switch(w):
    for _ in range(200):
        if w.switch["state"] in ("idle", "error"):
            return w.switch
        time.sleep(.02)
    raise AssertionError(w.switch)


def _loadable(w, monkeypatch, fails=None):
    """Worker whose models load at once: analysers that only know their identifier."""
    from types import SimpleNamespace
    from taxonero import classifiers, hardware
    loaded = []

    def load(device):
        loaded.append(w.s.classifier_model)
        if fails and w.s.classifier_model != "bioclip-2":
            raise fails
        return SimpleNamespace(classifier=SimpleNamespace(id=w.s.classifier_model), timings={})
    monkeypatch.setattr(w, "_load_models", load)
    monkeypatch.setattr(hardware, "resolve", lambda *a, **k: ("cpu", "cpu_chosen"))
    monkeypatch.setattr(classifiers, "download", lambda spec, data_dir, progress=None: None)
    w._analyzer, w._device = None, None
    assert w.analyzer.classifier.id == "bioclip-2"
    return loaded


def test_change_of_model_and_back_keeps_everything(tmp_path, monkeypatch):
    """Changing the model analyses nothing again by itself: photos keep their results and become "outdated"; coming back
    makes them up to date again. Waiting results of the other model are dropped; the choice survives a restart."""
    from taxonero import classifiers, store
    from taxonero.worker import Worker, requeue
    s, w = _local_worker(tmp_path)
    w.run_once()
    done = lambda: [tuple(r) for r in w.db.execute("SELECT asset_id, analyzed_at, analyzer FROM asset ORDER BY asset_id")]
    before = done()
    assert len(before) == 2 and {a for *_, a in before} == {classifiers.get("bioclip-2").analyzer_id}
    _loadable(w, monkeypatch)
    w.db.execute("INSERT INTO inferred VALUES (?, ?, 0)", (before[0][0], b"x"))
    w.db.commit()
    with _web(s, w) as web:
        assert web.get("/api/models").json()["outdated"] == 0
        assert web.put("/api/settings", json={"classifier_model": "another"}).status_code == 422
        assert web.put("/api/settings", json={"classifier_model": "bioclip-2.5-huge"}).status_code == 200
        assert _wait_switch(w) == {"state": "idle"}
        m = web.get("/api/models").json()
        assert m["outdated"] == 2 and [c["id"] for c in m["classifiers"] if c["active"]] == ["bioclip-2.5-huge"]
        assert w.analyzer.classifier.id == "bioclip-2.5-huge" and done() == before
        assert w.db.execute("SELECT count(*) FROM inferred").fetchone()[0] == 0
        assert Worker(s.model_copy(update={"classifier_model": "bioclip-2"}), analyzer=object()).s.classifier_model == "bioclip-2.5-huge"
        web.put("/api/settings", json={"classifier_model": "bioclip-2"})
        assert _wait_switch(w) == {"state": "idle"} and w.analyzer.classifier.id == "bioclip-2"
        assert web.get("/api/models").json()["outdated"] == 0
    assert requeue(w.db, "outdated", "bioclip-2") == 0 and requeue(w.db, "outdated", "bioclip-2.5-huge") == 2
    assert json.loads(store.get_state(w.db, "settings"))["classifier_model"] == "bioclip-2"


@pytest.mark.parametrize("where, error, code", [
    ("download", OSError(28, "No space left on device"), "disk"), ("download", ConnectionError("down"), "network"),
    ("load", MemoryError(), "memory"), ("load", RuntimeError("CUDA out of memory"), "memory")])
def test_model_that_cannot_be_installed_leaves_the_other_in_use(tmp_path, monkeypatch, where, error, code):
    """Download cut, disk or memory full: back to the model in use, said in Settings, and the analysis goes on."""
    from taxonero import classifiers, store
    s, w = _local_worker(tmp_path)
    _loadable(w, monkeypatch, fails=error if where == "load" else None)
    if where == "download":
        monkeypatch.setattr(classifiers, "download", lambda *a, **k: (_ for _ in ()).throw(error))
    w.change_classifier("bioclip-2.5-huge")
    got = _wait_switch(w)
    assert (got["state"], got["code"], got["model"]) == ("error", code, "bioclip-2.5-huge")
    assert s.classifier_model == "bioclip-2" and w.analyzer.classifier.id == "bioclip-2"
    assert "classifier_model" not in json.loads(store.get_state(w.db, "settings") or "{}")


def test_not_enough_disk_is_said_before_downloading(tmp_path, monkeypatch):
    from collections import namedtuple
    from taxonero import classifiers
    monkeypatch.setattr(classifiers, "cached", lambda f: None)
    monkeypatch.setattr("huggingface_hub.constants.HF_HUB_CACHE", str(tmp_path / "hf"))   # same disk as the data
    monkeypatch.setattr(classifiers, "fetch", lambda *a, **k: pytest.fail("downloaded"))
    monkeypatch.setattr(classifiers.shutil, "disk_usage", lambda p: namedtuple("U", "total used free")(9e9, 8e9, 1e9))
    spec = classifiers.get("bioclip-2.5-huge")
    with pytest.raises(classifiers.ModelFiles, match="7.6 GB to download, 1.0 GB free") as e:
        classifiers.download(spec, tmp_path)
    assert e.value.code == "disk"


@pytest.fixture
def species_host(tmp_path, monkeypatch):
    """Local server in the place of Hugging Face, with a small complement: (spec, server). server.cuts: number of answers cut in the
    middle; server.status: refusal; server.resumes: False if it ignores Range; server.asked: Range of each request."""
    import hashlib
    import threading
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from huggingface_hub import constants
    from taxonero import classifiers
    files = {"list.json": b'{"names": []}' * 1000, "list.npy": bytes(range(256)) * 20000}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            srv = self.server
            srv.asked.append((self.path, self.headers["Range"]))
            if srv.status:
                return self.send_error(srv.status)
            data = srv.files[self.path.rsplit("/", 1)[1]]
            start = int(self.headers["Range"][6:-1]) if srv.resumes else 0
            self.send_response(206 if srv.resumes else 200)
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            rest = data[start:]
            if srv.cuts:
                srv.cuts -= 1
                rest = rest[:len(rest) // 2]
                self.close_connection = True
            try:
                self.wfile.write(rest)
            except ConnectionError:   # the client gave up (full disk)
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.files, srv.cuts, srv.status, srv.resumes, srv.asked = dict(files), 0, 0, True, []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(constants, "ENDPOINT", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(constants, "HF_HUB_OFFLINE", False)
    monkeypatch.setattr(classifiers, "RETRY_S", 0)
    monkeypatch.setattr(classifiers, "cached", lambda f: "there")   # the other files of the model
    spec = replace(classifiers.get("bioclip-2.5-huge"), complement=tuple(
        classifiers.File("adn-dan/taxonero-species", n, len(d), "dataset", "a" * 40, hashlib.sha256(d).hexdigest()) for n, d in files.items()))
    monkeypatch.setitem(classifiers.SPECS, spec.id, spec)
    yield spec, srv
    srv.shutdown()
    srv.server_close()


def _species_files(tmp_path):
    return {p.name: p.read_bytes() for p in (tmp_path / "models").glob("*")}


@pytest.mark.parametrize("resumes", [True, False])
def test_species_list_cut_then_resumed(tmp_path, species_host, resumes):
    from taxonero import classifiers
    spec, srv = species_host
    srv.cuts, srv.resumes, seen = 1, resumes, []
    classifiers.download(spec, tmp_path, lambda done, total: seen.append((done, total)))
    assert _species_files(tmp_path) == srv.files
    size = len(srv.files["list.json"])
    assert srv.asked[0] == ("/datasets/adn-dan/taxonero-species/resolve/" + "a" * 40 + "/list.json", "bytes=0-")
    assert [r for _, r in srv.asked] == ["bytes=0-", f"bytes={size // 2}-", "bytes=0-"]   # the second one goes on
    total = sum(map(len, srv.files.values()))
    assert seen[-1] == (total, total) and max(d for d, _ in seen) == total
    srv.asked.clear()
    classifiers.download(spec, tmp_path)
    assert not srv.asked   # there and right: nothing asked again


def test_species_list_resumed_after_a_failure(tmp_path, species_host):
    """Connection lost for good: said, what arrived is kept, and the next attempt goes on from there."""
    from taxonero import classifiers
    spec, srv = species_host
    classifiers._part(tmp_path / "models/list.json").parent.mkdir()
    classifiers._part(tmp_path / "models/list.json").write_bytes(srv.files["list.json"][:700])
    srv.status = 503
    with pytest.raises(classifiers.ModelFiles) as e:
        classifiers.download(spec, tmp_path)
    assert e.value.code == "network" and len(srv.asked) == 3 and set(_species_files(tmp_path)) == {"list.json.part"}
    srv.status = 0
    srv.asked.clear()
    classifiers.download(spec, tmp_path)
    assert srv.asked[0][1] == "bytes=700-" and _species_files(tmp_path) == srv.files


def test_species_list_with_a_wrong_checksum_is_never_used(tmp_path, species_host):
    from taxonero import classifiers
    spec, srv = species_host
    good = srv.files["list.npy"]
    srv.files["list.npy"] = b"x" * len(good)
    with pytest.raises(classifiers.ModelFiles) as e:
        classifiers.download(spec, tmp_path)
    assert e.value.code == "checksum" and [p[-8:] for p, _ in srv.asked].count("list.npy") == 2
    assert set(_species_files(tmp_path)) == {"list.json"} and not classifiers.complement_ready(spec, tmp_path)
    # A wrong beginning kept from before: thrown away, then downloaded whole.
    srv.files["list.npy"] = good
    classifiers._part(tmp_path / "models/list.npy").write_bytes(b"x" * 1000)
    classifiers.download(spec, tmp_path)
    assert _species_files(tmp_path) == srv.files
    # Damaged on the disk since: replaced at the next loading.
    (tmp_path / "models/list.npy").write_bytes(b"y" * len(good))
    classifiers.download(spec, tmp_path)
    assert _species_files(tmp_path) == srv.files


@pytest.mark.parametrize("status", [401, 404])
def test_species_list_absent_from_the_server(tmp_path, monkeypatch, species_host, status):
    """Change refused before the large files, BioCLIP 2 kept, and the reason is given."""
    from taxonero import classifiers
    _, srv = species_host
    srv.status, real = status, classifiers.download
    s, w = _local_worker(tmp_path)
    _loadable(w, monkeypatch)
    monkeypatch.setattr(classifiers, "download", real)
    monkeypatch.setattr(classifiers, "cached", lambda f: None)
    monkeypatch.setattr(classifiers, "fetch", lambda *a, **k: pytest.fail("large file downloaded"))
    monkeypatch.setattr(classifiers.shutil, "disk_usage", lambda p: type("U", (), {"free": 1e12}))
    w.change_classifier("bioclip-2.5-huge")
    got = _wait_switch(w)
    assert (got["state"], got["code"]) == ("error", "complement") and str(status) in got["error"]
    assert s.classifier_model == "bioclip-2" and len(srv.asked) == 1


def test_species_list_lost_with_the_model_in_use(tmp_path, monkeypatch, species_host):
    """2.5 already chosen, its list gone and no network: the analysis goes on with BioCLIP 2, and it is said."""
    from types import SimpleNamespace
    from taxonero import classifiers, hardware
    _, srv = species_host
    srv.status = 503
    s, w = _local_worker(tmp_path, classifier_model="bioclip-2.5-huge")
    monkeypatch.setattr(hardware, "resolve", lambda *a, **k: ("cpu", "cpu_chosen"))

    def load(device):
        if w.s.classifier_model != "bioclip-2":
            classifiers.download(classifiers.get(w.s.classifier_model), w.s.data_dir)
        return SimpleNamespace(classifier=SimpleNamespace(id=w.s.classifier_model), timings={})
    monkeypatch.setattr(w, "_load_models", load)
    w._analyzer, w._device = None, None
    assert w.analyzer.classifier.id == "bioclip-2" and (w.switch["state"], w.switch["code"]) == ("error", "network")


def test_species_list_and_a_full_disk(tmp_path, monkeypatch, species_host):
    """Too small: refused before asking for anything. Filled up on the way: said, and nothing half-written stays."""
    import builtins
    from taxonero import classifiers
    spec, srv = species_host
    usage = classifiers.shutil.disk_usage
    monkeypatch.setattr(classifiers.shutil, "disk_usage", lambda p: type("U", (), {"free": 1e8}))
    with pytest.raises(classifiers.ModelFiles) as e:
        classifiers.download(spec, tmp_path)
    assert e.value.code == "disk" and not srv.asked
    monkeypatch.setattr(classifiers.shutil, "disk_usage", usage)
    real = builtins.open

    def full(path, mode="r", *a, **k):
        f = real(path, mode, *a, **k)
        if str(path).endswith("list.npy.part") and mode in ("ab", "wb"):
            class Full:
                __enter__ = lambda self: self
                __exit__ = lambda self, *a: f.close()

                def write(self, data):
                    f.write(data[:10])
                    raise OSError(28, "No space left on device")
            return Full()
        return f
    monkeypatch.setattr(builtins, "open", full)
    with pytest.raises(classifiers.ModelFiles) as e:
        classifiers.download(spec, tmp_path)
    assert e.value.code == "disk" and set(_species_files(tmp_path)) == {"list.json"}


def test_species_list_put_there_by_hand(tmp_path, monkeypatch, species_host):
    """Computer without a connection: the two files copied to data/models are enough. A wrong one is refused, not deleted."""
    from huggingface_hub import constants
    from taxonero import classifiers
    spec, srv = species_host
    monkeypatch.setattr(constants, "HF_HUB_OFFLINE", True)
    with pytest.raises(classifiers.ModelFiles, match="missing: to put in") as e:
        classifiers.download(spec, tmp_path)
    assert e.value.code == "complement"
    (tmp_path / "models").mkdir()
    for n, data in srv.files.items():
        (tmp_path / "models" / n).write_bytes(data)
    classifiers.download(spec, tmp_path)
    wrong = b"z" * len(srv.files["list.npy"])
    (tmp_path / "models/list.npy").write_bytes(wrong)
    with pytest.raises(classifiers.ModelFiles) as e:
        classifiers.download(spec, tmp_path)
    assert e.value.code == "checksum" and _species_files(tmp_path)["list.npy"] == wrong and not srv.asked


@pytest.mark.parametrize("revision, right", [("", False), (None, False), ("main", False), ("0123456789abcdef" * 2 + "01234567", True)])
def test_no_version_is_built_without_the_revision_of_the_species_list(monkeypatch, revision, right):
    from dataclasses import replace
    from taxonero import classifiers
    root = Path(__file__).parent.parent
    monkeypatch.syspath_prepend(str(root / "packaging"))
    import check_release
    spec = classifiers.get("bioclip-2.5-huge")
    monkeypatch.setitem(classifiers.SPECS, spec.id, replace(spec, complement=tuple(replace(f, revision=revision) for f in spec.complement)))
    if right:
        check_release.check()
    else:
        with pytest.raises(SystemExit, match="COMPLEMENT_REVISION"):
            check_release.check()
    for name in ("image", "desktop"):
        assert "packaging/check_release.py" in (root / f".github/workflows/{name}.yml").read_text(encoding="utf-8")
    assert "check_release.check()" in (root / "packaging/prepare.py").read_text(encoding="utf-8")


def test_each_model_has_its_own_calibration(tmp_path):
    """The reviews of the proposals of one model say nothing of the other's confidence. A detection without a model comes
    from BioCLIP 2, the only one before 0.7.0."""
    from taxonero import store
    from taxonero.autoconfirm import calibrate, group_reliability
    from taxonero.config import Settings
    db = store.connect(tmp_path / "t.sqlite")
    db.execute("INSERT INTO taxon (gbif_key, data) VALUES (1, ?)",
               (json.dumps({"lineage": {"kingdom": "Animalia", "class": "Insecta"}}),))
    db.execute("INSERT INTO asset (asset_id) VALUES ('a')")
    for model, right in ((None, 1), ("bioclip-2.5-huge", 0)):
        db.executemany("INSERT INTO detection (asset_id, x, y, w, h, source, status, confirmed_by, taxon_key, model_key, model_rank, model_conf, classifier, created_at) "
                       "VALUES ('a', 0, 0, 1, 1, 'auto', 'confirmed', 'user', ?, 1, 'species', .95, ?, 0)", [(1 if right else 2, model)] * 200)
    old, new = calibrate(db, .98, 100), calibrate(db, .98, 100, "bioclip-2.5-huge")
    assert (old["reviews"], old["threshold"]) == (200, .5) and (new["reviews"], new["threshold"]) == (200, None)
    groups = lambda m: group_reliability(db, Settings(data_dir=tmp_path, classifier_model=m))["insecta"]
    assert groups("bioclip-2")["auto"] and not groups("bioclip-2.5-huge")["auto"]


def test_0_6_1_trait_models_are_kept_as_those_of_bioclip_2(tmp_path):
    import sqlite3
    from taxonero import store, traits
    path = tmp_path / "t.sqlite"
    store.connect(path).close()
    db = sqlite3.connect(path)
    db.executescript("DROP TABLE trait_model; CREATE TABLE trait_model (taxon_key INTEGER NOT NULL, trait TEXT NOT NULL, n INTEGER NOT NULL, "
                     "accuracy REAL, model BLOB, fetched REAL NOT NULL, labels TEXT, PRIMARY KEY (taxon_key, trait));")
    db.execute("INSERT INTO trait_model VALUES (1, 'sex', 60, .97, ?, 5, NULL)", (bytes(4 * 9),))
    db.commit()
    db.close()
    for _ in range(2):   # opened again: nothing changes
        db = store.connect(path)
        assert [tuple(r) for r in db.execute("SELECT taxon_key, trait, n, accuracy, length(model), fetched, classifier FROM trait_model")] == \
            [(1, "sex", 60, .97, 36, 5, "bioclip-2")]
        assert traits.model(db, 1, "sex") and traits.model(db, 1, "sex", "bioclip-2.5-huge") is None
        db.close()


def test_thresholds_of_2_5_are_its_own():
    """Same candidate at 0.6, between the two species thresholds: a species for BioCLIP 2, whose settings have not moved since
    0.6.1, not for 2.5. The temperature divides the logits. Settings of 2.5 frozen on 2026-12-27, before the final photos."""
    from types import SimpleNamespace
    import torch
    from taxonero import classifiers
    from taxonero.config import Settings
    from taxonero.pipeline import Analyzer, Box, Candidate
    from taxonero.species_model import SpeciesModel
    old, huge = classifiers.get("bioclip-2"), classifiers.get("bioclip-2.5-huge")
    assert (old.temperature, old.species_threshold, old.higher_threshold, old.defaults) == (1.0, .5, .7, {})
    assert Settings.model_fields["auto_confirm_threshold"].default == .85 and huge.defaults["auto_confirm_threshold"] > .85
    assert (huge.temperature, huge.species_threshold, huge.higher_threshold, huge.defaults) == (1.7, .65, .7, {"auto_confirm_threshold": .97})
    lineage = {"kingdom": "Animalia", "phylum": "Chordata", "class": "Aves", "order": "Passeriformes", "family": "Paridae"}
    cands = lambda: [Candidate(name=n, score=p, lineage=lineage | {"genus": n.split()[0], "species": n})
                     for n, p in (("Parus major", .6), ("Cyanistes caeruleus", .25), ("Periparus ater", .15))]
    tx = SimpleNamespace(match=lambda *a, **k: None, prefetch_candidates=lambda *a, **k: None, geo=lambda *a, **k: None)
    rank = lambda model: Analyzer(None, None, tx)._decide(
        {"boxes": [Box(0, 0, 1, 1, .9, "animal", "Animalia")], "hints": [], "lat": None, "lon": None, "context": False, "classifier": model},
        [cands()], None)[0].decision.rank
    assert rank(old.id) == rank(None) == "species" and rank(huge.id) == "family"
    m = SpeciesModel.__new__(SpeciesModel)
    m._torch, m.device, m.scale, m.spec = torch, "cpu", 100.0, huge
    m.texts, m.hidden = [torch.eye(3)], torch.tensor([], dtype=torch.long)
    assert m.logits(torch.tensor([[1.0, 0, 0]]))[0, 0].item() == pytest.approx(100 / huge.temperature)


def test_model_defaults_give_way_to_the_choices_of_the_user(tmp_path, monkeypatch):
    """Defaults measured for a model apply only to it, and never over a value chosen in the page or the environment."""
    from taxonero import classifiers
    huge = classifiers.get("bioclip-2.5-huge")
    for i, (given, saved, expected) in enumerate((({}, {}, .97), ({"auto_confirm_threshold": .9}, {}, .9), ({}, {"auto_confirm_threshold": .8}, .8))):
        (tmp_path / str(i)).mkdir()
        s, w = _local_worker(tmp_path / str(i), **given)
        _loadable(w, monkeypatch)
        base = s.auto_confirm_threshold
        with _web(s, w) as web:
            if saved:
                assert web.put("/api/settings", json=saved).status_code == 200
            for model, value in ((huge.id, expected), ("bioclip-2", saved.get("auto_confirm_threshold", base))):
                w.change_classifier(model)
                assert _wait_switch(w) == {"state": "idle"} and s.auto_confirm_threshold == value


def test_interrupted_reanalysis_goes_on_and_leaves_manual_work_alone(tmp_path, monkeypatch):
    """"Reanalyze" puts the photos of the other model back in the queue, in the database: a restart goes on with the rest.
    What was confirmed, rejected or drawn by hand stays; what was only proposed is made again."""
    from taxonero.worker import Worker
    s, w = _local_worker(tmp_path)
    w.run_once()
    ids = [r[0] for r in w.db.execute("SELECT asset_id FROM asset ORDER BY asset_id")]
    add = "INSERT INTO detection (asset_id, x, y, w, h, source, status, confirmed_by, taxon_key, model_conf, created_at) VALUES (?, ?, 0, .1, .1, ?, ?, ?, 1, .9, 0)"
    kinds = [("auto", "confirmed", "user"), ("auto", "rejected", "user"), ("manual", "confirmed", "user"), ("manual", "pending", None), ("auto", "pending", None)]
    for i, k in enumerate(kinds):
        w.db.execute(add, (ids[0], i / 10, *k))
    w.db.commit()
    _loadable(w, monkeypatch)
    monkeypatch.setattr(w, "start_manual", lambda *a, **k: True)
    w.change_classifier("bioclip-2.5-huge")
    assert _wait_switch(w) == {"state": "idle"}
    left = lambda db: [tuple(r) for r in db.execute("SELECT source, status, confirmed_by FROM detection ORDER BY x")]
    with _web(s, w) as web:
        assert left(w.db) == kinds
        assert web.post("/api/models/reanalyze").json() == {"requeued": 2}
    w.db.execute("UPDATE asset SET analyzed_at = 1, analyzer = ? WHERE asset_id = ?", (w.models_info()["analyzer_id"], ids[1]))   # one done, then stopped
    w.db.commit()

    class Nothing:
        id = "bioclip-2.5-huge"
        seen = []

        def analyze(self, *a, **k):
            self.seen.append(1)
            return []
    from types import SimpleNamespace
    an = Nothing()
    an.classifier = SimpleNamespace(id="bioclip-2.5-huge")
    again = Worker(s, analyzer=an)
    again.check()
    again.run_once()
    assert len(an.seen) == 1 and left(again.db) == kinds[:4]
    assert again.db.execute("SELECT count(*) FROM asset WHERE analyzer = ?", (w.models_info()["analyzer_id"],)).fetchone()[0] == 2


def test_frame_drawn_again_takes_the_model_in_use(tmp_path):
    """Frame changed on a detection of the other model: the proposal kept for calibration becomes the one of the model in
    use, with its name; a detection of the same model keeps its first proposal."""
    from types import SimpleNamespace
    from taxonero.pipeline import Candidate
    s, w = _local_worker(tmp_path)
    w.run_once()
    s.classifier_model = "bioclip-2.5-huge"
    clf = SimpleNamespace(id="bioclip-2.5-huge", classify=lambda ims: [[Candidate("Aus novus", .9, {"kingdom": "Animalia"})] for _ in ims])
    w._analyzer = SimpleNamespace(classifier=clf, timings={})
    aid = w.db.execute("SELECT asset_id FROM asset").fetchone()[0]
    for i, model in enumerate((None, "bioclip-2.5-huge")):
        w.db.execute("INSERT INTO detection (id, asset_id, x, y, w, h, source, status, confirmed_by, taxon_key, model_conf, model_rank, classifier, created_at) "
                     "VALUES (?, ?, .1, .1, .2, .2, 'auto', 'confirmed', 'user', 5, .33, 'species', ?, 0)", (i + 1, aid, model))
    w.db.commit()
    w.tx.match = lambda *a, **k: None
    w.tx.prefetch_candidates = lambda *a, **k: None
    with _web(s, w) as web:
        for i in (1, 2):
            r = web.put(f"/api/detections/{i}/box", json={"x": .3, "y": .3, "w": .3, "h": .3})
            assert r.status_code == 200, r.text
    rows = [tuple(r) for r in w.db.execute("SELECT status, taxon_key, model_conf, classifier FROM detection ORDER BY id")]
    assert rows[0][:2] == rows[1][:2] == ("confirmed", 5) and rows[0][3] == rows[1][3] == "bioclip-2.5-huge"
    assert rows[0][2] != .33 and rows[1][2] == .33


def test_desktop_update_downloads_the_chosen_model_only(tmp_path, monkeypatch):
    from taxonero import store, worker
    from taxonero.config import Settings
    s = Settings(data_dir=tmp_path)
    db = store.connect(s.db_path)
    store.set_state(db, "settings", json.dumps({"classifier_model": "bioclip-2.5-huge"}))
    db.close()
    asked = []
    monkeypatch.setattr(worker, "models_on_disk", lambda s: False)
    monkeypatch.setattr("taxonero.megadetector.weights", lambda *a: None)
    monkeypatch.setattr(worker, "OpenVocabDetector", lambda *a, **k: None)
    monkeypatch.setattr(worker, "Classifier", lambda **k: asked.append(k["model"]))
    worker.fetch_models(s)
    assert asked == ["bioclip-2.5-huge"]


# Hardware SIMULATED: no computation runs on a GPU in these tests.
_CARD = {"device": "cuda", "memory_gb": 11.9}


@pytest.mark.parametrize("hw, memory, measured, advised, code", [
    (_CARD, 8.0, True, "bioclip-2.5-huge", "ok"),
    (_CARD, 8.0, False, "bioclip-2", "not_measured"),                                     # provisional threshold: nobody
    (_CARD, 8.0, None, "bioclip-2", "groups"),                                            # measured, but loses species in a group
    ({"device": "cuda", "memory_gb": 8.0}, 32.0, True, "bioclip-2", "gpu_small"),
    ({"device": "mps", "memory_gb": None}, 32.0, True, "bioclip-2", "gpu_unknown"),
    (_CARD, 4.0, True, "bioclip-2", "ram_low"),                                           # container limit
    ({"device": "cpu", "memory_gb": None}, 64.0, True, "bioclip-2", "cpu"),               # no card, or DEVICE=cpu
    ({"device": "cpu", "memory_gb": None}, 4.0, True, "bioclip-2", "cpu")])
def test_model_advised_for_the_hardware(monkeypatch, hw, memory, measured, advised, code):
    from dataclasses import replace
    from taxonero import advice, classifiers
    huge = replace(classifiers.SPECS["bioclip-2.5-huge"], gpu_measured=measured is not False, better_everywhere=measured is not None)
    monkeypatch.setitem(classifiers.SPECS, huge.id, huge)
    got = advice.recommend(hw, memory)
    assert (got["model"], got["reason"]["code"], got["about"]) == (advised, code, huge.id)
    assert ("ram_low" in [r["code"] for r in advice.risks(huge, hw, memory)]) == (memory < 8)
    assert not [r for r in advice.risks(classifiers.get("bioclip-2"), hw, memory) if r["code"] not in ("ram_low", "not_measured")]


def test_device_cpu_counts_as_no_card(monkeypatch):
    """A card is there, DEVICE=cpu: the hardware really used is the processor."""
    from taxonero import advice, hardware
    monkeypatch.setattr(hardware, "_available", lambda d: True)
    hardware.describe.cache_clear()
    try:
        assert advice.recommend(hardware.describe("cpu"), 64.0)["reason"]["code"] == "cpu"
    finally:
        hardware.describe.cache_clear()


def _advised_card(monkeypatch):
    """Simulated 12 GB card, 2.5 measured and its additional list there."""
    from dataclasses import replace
    from taxonero import classifiers, hardware
    monkeypatch.setitem(classifiers.SPECS, "bioclip-2.5-huge", replace(classifiers.SPECS["bioclip-2.5-huge"], gpu_measured=True, better_everywhere=True))
    monkeypatch.setattr(classifiers, "complement_ready", lambda spec, d: True)
    monkeypatch.setattr(hardware, "describe", lambda wanted: dict(_CARD))
    monkeypatch.setattr(hardware, "memory_limit_gb", lambda: 8.0)


def test_only_a_new_installation_takes_the_advised_model(tmp_path, monkeypatch):
    from dataclasses import replace
    from taxonero import classifiers, store
    from taxonero.config import Settings
    from taxonero.worker import Worker
    model = lambda name, **kw: Worker(Settings(_env_file=None, data_dir=tmp_path / name, **kw), analyzer=object()).s.classifier_model
    assert model("before") == "bioclip-2"             # 2.5 not measured on a card: advised to nobody
    _advised_card(monkeypatch)
    measured = classifiers.SPECS["bioclip-2.5-huge"]
    monkeypatch.setitem(classifiers.SPECS, measured.id, replace(measured, better_everywhere=False))
    assert model("rule") == "bioclip-2"               # measured on a card, but the rule of dev/evaluate_models.py is not met
    monkeypatch.setitem(classifiers.SPECS, measured.id, measured)
    assert model("before") == "bioclip-2"             # existing installation: never changed by an update
    db = store.connect(tmp_path / "old/taxonero.sqlite")   # 0.6.1: nothing says which model it uses
    store.set_state(db, "names_follow_ui", "1")
    db.close()
    assert model("old") == model("old") == "bioclip-2"
    assert model("env", classifier_model="bioclip-2") == "bioclip-2"      # CLASSIFIER_MODEL comes before the advice
    assert model("new") == "bioclip-2.5-huge"
    monkeypatch.setattr(classifiers, "obtainable", lambda spec, d: False)
    assert model("new") == "bioclip-2.5-huge" and model("nofile") == "bioclip-2"   # kept once decided; impossible: not chosen


def test_desktop_installation_downloads_the_advised_model(tmp_path, monkeypatch):
    from taxonero import worker
    from taxonero.config import Settings
    _advised_card(monkeypatch)
    asked = []
    monkeypatch.setattr(worker, "models_on_disk", lambda s: False)
    monkeypatch.setattr("taxonero.megadetector.weights", lambda *a: None)
    monkeypatch.setattr(worker, "OpenVocabDetector", lambda *a, **k: None)
    monkeypatch.setattr(worker, "Classifier", lambda **k: asked.append(k["model"]))
    worker.fetch_models(Settings(_env_file=None, data_dir=tmp_path))
    assert asked == ["bioclip-2.5-huge"]


KILLED = """
import os, signal, sys
from pathlib import Path
from taxonero import hardware
from taxonero.config import Settings
from taxonero.worker import Worker
hardware.resolve = lambda *a: ("cpu", "cpu_chosen")
hardware.memory_limit_gb = lambda: float(sys.argv[3])
w = Worker(Settings(_env_file=None, data_dir=Path(sys.argv[1]), **({"classifier_model": sys.argv[2]} if sys.argv[2] else {})))
w.after_a_kill()
def load(device):
    if w.s.classifier_model != "bioclip-2":
        os.kill(os.getpid(), signal.SIGTERM if sys.argv[4] == "stop" else signal.SIGKILL)   # what the memory limit does
    return type("A", (), {})()
if sys.argv[4] == "stop":
    signal.signal(signal.SIGTERM, lambda *a: (w.loading_over(), os._exit(0)))
w._load_models = load
w.analyzer
print(w.s.classifier_model, w.switch.get("code"), w.switch.get("model"))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_killed_while_loading_does_not_start_over_and_over(tmp_path):
    """Real process, really killed in the middle of the loading: the next start uses BioCLIP 2 and says why, also the ones
    after, until there is more memory. A normal stop at the same moment is not taken for a lack of memory."""
    import subprocess
    run = lambda memory="8", how="kill", model="bioclip-2.5-huge": subprocess.run(
        [sys.executable, "-c", KILLED, str(tmp_path), model, memory, how], capture_output=True, text=True, timeout=120)
    assert run(how="stop").returncode == 0 and not (tmp_path / "model-loading.json").exists()
    assert run().returncode == -9 and (tmp_path / "model-loading.json").exists()
    for _ in range(3):
        r = run()
        assert (r.returncode, r.stdout.split()) == (0, ["bioclip-2", "killed", "bioclip-2.5-huge"]), r.stderr
    assert run(memory="16").returncode == -9   # more memory: tried again


def test_killed_while_changing_model_keeps_the_other_and_says_so(tmp_path, monkeypatch):
    from taxonero import store
    from taxonero.worker import Worker
    s, w = _local_worker(tmp_path)
    (s.data_dir / "model-loading.json").write_text('{"model": "bioclip-2.5-huge", "memory_gb": 8.0}')
    w.after_a_kill()
    assert s.classifier_model == "bioclip-2" and (w.switch["code"], w.switch["model"]) == ("killed", "bioclip-2.5-huge")
    # The model of the settings killed the application: set aside, then chosen again by the user, and it loads.
    w.save_settings({"classifier_model": "bioclip-2.5-huge"})
    (s.data_dir / "model-loading.json").write_text('{"model": "bioclip-2.5-huge", "memory_gb": 999.0}')
    w = Worker(s, analyzer=object())
    w.after_a_kill()
    assert s.classifier_model == "bioclip-2" and w.switch["code"] == "killed" and s.auto_confirm_threshold == .85
    _loadable(w, monkeypatch)
    w.change_classifier("bioclip-2.5-huge")
    assert _wait_switch(w) == {"state": "idle"} and json.loads(store.get_state(w.db, "classifier_killed")) == {}
    assert not (s.data_dir / "model-loading.json").exists()


def test_settings_saved_at_the_same_moment_are_all_kept(tmp_path, monkeypatch):
    """The change of model saves from its own thread: a setting saved by the page meanwhile does not erase it."""
    import threading
    from taxonero import store
    s, w = _local_worker(tmp_path)
    real, first = store.get_state, threading.Event()

    def slow(db, key, *a):
        value = real(db, key, *a)
        if key == "settings" and not first.is_set():   # first reader: the other one tries to save before it writes
            first.set()
            time.sleep(.3)
        return value
    monkeypatch.setattr(store, "get_state", slow)
    a = threading.Thread(target=w.save_settings, args=({"hide_absent": True},))
    a.start()
    first.wait()
    w.save_settings({"classifier_model": "bioclip-2.5-huge"})
    a.join()
    assert json.loads(real(w.db, "settings")) == {"hide_absent": True, "classifier_model": "bioclip-2.5-huge"}


def _photo_app(tmp_path, **kw):
    """Worker on two photos already listed, and its dashboard."""
    from fastapi.testclient import TestClient
    from taxonero.web import create_app
    s, w = _local_worker(tmp_path, **kw)
    w.check()
    w.scan()
    return s, w, TestClient(create_app(s, w))


def test_saving_settings_never_commits_the_running_cycle(tmp_path):
    """The dashboard saves with its own connection: what the cycle has half written is neither committed nor lost."""
    import sqlite3
    import threading
    s, w, web = _photo_app(tmp_path)
    failures = lambda: sqlite3.connect(s.db_path).execute("SELECT sum(fail_count) FROM asset").fetchone()[0]
    assert failures() == 0
    w.db.execute("UPDATE asset SET fail_count = 7")   # a cycle in the middle of a write
    codes = []
    put = threading.Thread(target=lambda: codes.append(web.put("/api/settings", json={"interval_minutes": 7}).status_code))
    put.start()
    time.sleep(.3)
    assert failures() == 0
    w.db.rollback()
    put.join()
    assert codes == [200] and failures() == 0
    assert json.loads(sqlite3.connect(s.db_path).execute("SELECT value FROM state WHERE key = 'settings'").fetchone()[0])["interval_minutes"] == 7


def _slow_models(w, monkeypatch):
    """Models whose loading lasts until go is set. Returns (started, go, loaded)."""
    import threading
    from types import SimpleNamespace
    started, go, loaded = threading.Event(), threading.Event(), []

    def load(device):
        started.set()
        assert go.wait(10)
        loaded.append(SimpleNamespace(classifier=SimpleNamespace(id=w.s.classifier_model), timings={}))
        return loaded[-1]
    w._analyzer = None
    monkeypatch.setattr(w, "_load_models", load)
    return started, go, loaded


def test_pause_does_not_wait_for_the_models_being_loaded(tmp_path, monkeypatch):
    import threading
    s, w, web = _photo_app(tmp_path, device="cpu")
    started, go, loaded = _slow_models(w, monkeypatch)
    got = []
    ask = threading.Thread(target=lambda: got.append(w.analyzer))
    ask.start()
    assert started.wait(5)
    t0 = time.monotonic()
    assert web.post("/api/analysis/pause", json={"paused": True}).json() == {"paused": True}
    assert time.monotonic() - t0 < 2 and not loaded
    go.set()
    ask.join()
    assert got == loaded and not w.models_loaded          # whoever asked for them has them, nothing keeps them after
    assert w.analyzer is loaded[1] and w.models_loaded    # asked for again: loaded, and kept
    w.unload_models()
    assert not w.models_loaded


def test_failed_loading_leaves_nothing_behind(tmp_path, monkeypatch):
    s, w, _ = _photo_app(tmp_path, device="cpu")
    w._analyzer = None
    monkeypatch.setattr(w, "_load_models", lambda device: (_ for _ in ()).throw(RuntimeError("damaged")))
    with pytest.raises(RuntimeError):
        w.analyzer
    w.unload_models()
    assert not w._models_loading and not w._analyzer_lock.locked()


def test_public_page_never_downloads_the_models(tmp_path, monkeypatch):
    """Several GB at the request of a stranger: refused until they are there; loading them from the disk is allowed."""
    from taxonero.web import identify
    s, w, web = _photo_app(tmp_path, device="cpu", public_identify=True)
    started, go, loaded = _slow_models(w, monkeypatch)
    monkeypatch.setattr(identify, "models_on_disk", lambda s: False)
    r = web.post("/api/public/identify", content=_image((80, 60), "PNG"))
    assert (r.status_code, r.json()["detail"]["code"]) == (503, "public_not_ready") and not started.is_set()
    monkeypatch.setattr(identify, "models_on_disk", lambda s: True)
    go.set()
    with pytest.raises(AttributeError):   # the made-up models cannot analyse: they were asked for, that is enough
        web.post("/api/public/identify", content=_image((80, 60), "PNG"))
    assert loaded


def _gbif_server(monkeypatch, files: dict, version="2026-12-01"):
    """GBIF giving the version of its taxonomy and the archive. files: archive, cut (bytes sent before each cut), resumes,
    api (status). Returns the Range headers received."""
    from taxonero import backbone
    asked, real = [], httpx.Client

    class Body(httpx.SyncByteStream):
        def __init__(self, data, cut):
            self.data, self.cut = data, cut

        def __iter__(self):
            yield self.data[:self.cut] if self.cut is not None else self.data
            if self.cut is not None:
                raise httpx.ReadError("cut")

    def answer(req):
        if str(req.url) == backbone.DATASET:
            return httpx.Response(files.get("api", 200), json={"pubDate": version + "T00:00:00"})
        data, asked_range = files["archive"], req.headers.get("range")
        asked.append(asked_range)
        start = int(asked_range[6:-1]) if asked_range and files.get("resumes", True) else 0
        if start >= len(data):
            return httpx.Response(416, headers={"content-range": f"bytes */{len(data)}"})
        cut = files["cuts"].pop(0) if files.get("cuts") else None
        head = {"content-range": f"bytes {start}-{len(data) - 1}/{len(data)}"} if start else {"content-length": str(len(data))}
        return httpx.Response(206 if start else 200, headers=head, stream=Body(data[start:], cut))
    monkeypatch.setattr(backbone.httpx, "Client", lambda **k: real(transport=httpx.MockTransport(answer), **k))
    monkeypatch.setattr(backbone, "RETRY_S", 0)
    return asked


def _gbif_archive(names) -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        rows = [[str(i + 1), "", "", "", "", n, "", n, *n.split(), "", "species", "", "", "accepted", "", "", *["x"] * 6] for i, n in enumerate(names)]
        z.writestr("Taxon.tsv", "\n".join("\t".join(r) for r in [["h"] * 23, *rows]) + "\n")
        z.writestr("VernacularName.tsv", "h\n")
    return buf.getvalue()


def test_new_taxonomy_resumes_and_replaces_the_old_one_only_once_built(tmp_path, monkeypatch):
    from taxonero import backbone
    from taxonero.backbone import Backbone, install, local_version
    out, states = tmp_path / "gbif-backbone.sqlite", []
    old = tmp_path / "old.zip"
    old.write_bytes(_gbif_archive(["Parus major"]))
    backbone.build(old, out, "2023-08-28")
    old.unlink()
    (tmp_path / "gbif-backbone.zip").write_bytes(b"left by 0.7.0")
    has = lambda name: Backbone(out).match(name) is not None
    left = lambda: sorted(p.name for p in tmp_path.iterdir())
    run = lambda: install(tmp_path, "test", lambda state, version: states.append((state, version)))
    files = {"archive": _gbif_archive(["Parus major", "Turdus merula"])}
    asked = _gbif_server(monkeypatch, files)

    # Nothing arrives any more: the old one stays, and what was received too.
    files["cuts"] = [100, 50, 0, 0, 0]
    with pytest.raises(httpx.ReadError):
        run()
    assert asked == [None, "bytes=100-", "bytes=150-", "bytes=150-", "bytes=150-"]
    assert left() == ["gbif-backbone-2026-12-01.zip.part", "gbif-backbone.sqlite"] and has("Parus major")
    assert states[-1] == ("downloading", "2023-08-28")   # the one in use

    # Damaged: refused, the old one stays, downloaded again from the start.
    good, asked[:] = files["archive"], []
    files["archive"] = good[:200] + bytes(len(good) - 200)
    with pytest.raises(Exception):
        run()
    assert asked == ["bytes=150-"] and left() == ["gbif-backbone.sqlite"] and local_version(out) == "2023-08-28"

    # Next start, with a cut, on a server that does not resume.
    files.update(archive=good, cuts=[120], resumes=False)
    assert run() == out and states[-1] == ("ready", "2026-12-01")
    assert left() == ["gbif-backbone.sqlite"] and has("Turdus merula")
    asked[:] = []
    run()
    assert asked == []   # up to date


def test_taxonomy_ready_while_gbif_is_down(tmp_path, monkeypatch):
    from taxonero import backbone
    states = []
    run = lambda: backbone.install(tmp_path, "test", lambda *a: states.append(a))
    _gbif_server(monkeypatch, {"api": 503})
    with pytest.raises(httpx.HTTPStatusError):   # none here: nothing to fall back on
        run()
    (tmp_path / "a.zip").write_bytes(_gbif_archive(["Parus major"]))
    backbone.build(tmp_path / "a.zip", tmp_path / "gbif-backbone.sqlite", "2023-08-28")
    run()
    assert states == [("ready", "2023-08-28")]


def test_new_taxonomy_waits_for_the_next_start_when_the_old_one_is_open(tmp_path, monkeypatch):
    """Windows refuses to replace an open file: the new database is kept, then used at the next start."""
    from taxonero import backbone
    out, new = tmp_path / "gbif-backbone.sqlite", tmp_path / backbone.NEW
    (tmp_path / "a.zip").write_bytes(_gbif_archive(["Parus major"]))
    backbone.build(tmp_path / "a.zip", out, "2023-08-28")
    files, real, states = {"archive": _gbif_archive(["Turdus merula"])}, Path.replace, []
    asked = _gbif_server(monkeypatch, files)
    with monkeypatch.context() as m:
        m.setattr(Path, "replace", lambda self, to: (_ for _ in ()).throw(PermissionError(13, "in use")) if self == new else real(self, to))
        for _ in range(2):   # not downloaded a second time
            backbone.install(tmp_path, "test", lambda *a: states.append(a))
    assert len(asked) == 1 and states[-1] == ("ready", "2023-08-28") and backbone.local_version(out) == "2023-08-28"
    _local_worker(tmp_path)
    assert backbone.local_version(out) == "2026-12-01" and not new.exists()


def test_outdated_requeue_keeps_the_results_of_the_other_photos(tmp_path):
    from taxonero import classifiers
    from taxonero.work.analysis import requeue
    s, w, _ = _photo_app(tmp_path)
    old, waiting = [r[0] for r in w.db.execute("SELECT asset_id FROM asset ORDER BY asset_id")]
    w.db.execute("UPDATE asset SET analyzed_at = 1, analyzer = 'older' WHERE asset_id = ?", (old,))
    w.db.executemany("INSERT INTO inferred VALUES (?, x'00', 0)", [(old,), (waiting,)])
    w.db.commit()
    left = lambda: [r[0] for r in w.db.execute("SELECT asset_id FROM inferred")]
    assert requeue(w.db, "outdated", classifiers.DEFAULT) == 1 and left() == [waiting]
    assert requeue(w.db, "all") == 2 and left() == []


def test_addresses_with_wrong_passwords_are_forgotten(tmp_path, monkeypatch):
    from types import SimpleNamespace as N
    from fastapi import HTTPException
    from fastapi.security import HTTPBasicCredentials
    from taxonero.web import context
    s, w = _local_worker(tmp_path)
    s.dashboard_password, s.dashboard_no_auth = "right", False
    monkeypatch.setattr(context, "AUTH_ADDRESSES", 50)
    clock = [1000.0]
    monkeypatch.setattr(context, "time", N(monotonic=lambda: clock[0], time=time.time))
    auth = context.make_context(s, w, False).auth
    failures = next(c.cell_contents for c in auth.__closure__ if isinstance(c.cell_contents, dict))

    def attempt(ip, password="wrong"):
        try:
            return auth(N(client=N(host=ip)), HTTPBasicCredentials(username="nature", password=password))
        except HTTPException as e:
            return e.status_code
    for i in range(300):
        clock[0] += 1
        assert attempt(f"2001:db8::{i:x}") == 401
    assert len(failures) <= 62                                     # those of the last minute
    assert [attempt("192.0.2.1") for _ in range(11)] == [401] * 10 + [429]   # the limit still holds
    assert attempt("192.0.2.1", "right") == 429 and attempt("192.0.2.2", "right") is None


def test_outdated_network_answers_are_deleted_once_a_day(tmp_path):
    from taxonero import ranges
    s, w = _local_worker(tmp_path)
    ranges._ensure_table(w.db)
    now, day = time.time(), 86400
    rows = {"https://api.gbif.org/v1/species/1": 31, "https://api.gbif.org/v1/species/2": 29, "https://api.inaturalist.org/v1/taxa?q=a": 31,
            "https://api.gbif.org/v1/occurrence/search?a": 200, "https://api.gbif.org/v1/occurrence/search?b": 366, "facts:place:1,2": 300}
    w.db.executemany("INSERT INTO http_cache VALUES (?, '{}', ?)", [(u, now - d * day) for u, d in rows.items()])
    w.db.executemany("INSERT INTO taxon_range VALUES (?, '{}', ?)", [(1, now - 31 * day), (2, now - 29 * day)])
    w.db.commit()
    assert w.clean_cache() == 4 and w.clean_cache() is None
    assert {r[0] for r in w.db.execute("SELECT url FROM http_cache")} == {"https://api.gbif.org/v1/species/2", "https://api.gbif.org/v1/occurrence/search?a", "facts:place:1,2"}
    assert [r[0] for r in w.db.execute("SELECT gbif_key FROM taxon_range")] == [2]


def test_located_requeue_takes_back_automatic_confirmations_only(tmp_path):
    """Location check to do again: what was confirmed by itself is decided again, never what was reviewed by hand."""
    from taxonero.work.analysis import requeue
    s, w, _ = _photo_app(tmp_path)
    here, nowhere = [r[0] for r in w.db.execute("SELECT asset_id FROM asset ORDER BY asset_id")]
    w.db.execute("UPDATE asset SET analyzed_at = 1, lat = CASE asset_id WHEN ? THEN 46 END, lon = CASE asset_id WHEN ? THEN 11 END", (here, here))
    w.db.execute("DELETE FROM detection")
    rows = [(1, here, "auto", "confirmed", "auto"), (2, here, "auto", "confirmed", "user"), (3, here, "manual", "confirmed", "user"),
            (4, here, "auto", "rejected", "user"), (5, nowhere, "auto", "confirmed", "auto")]
    w.db.executemany("INSERT INTO detection (id, asset_id, source, status, confirmed_by, x, y, w, h, det_score, detector, created_at) "
                     "VALUES (?, ?, ?, ?, ?, 0, 0, 1, 1, 1, 'md', 1)", rows)
    w.db.commit()
    assert requeue(w.db, "located") == 1
    assert [tuple(r) for r in w.db.execute("SELECT id, status, confirmed_by FROM detection ORDER BY id")] == [
        (1, "pending", None), *((i, st, by) for i, _, _, st, by in rows[1:])]
    assert [r[0] for r in w.db.execute("SELECT asset_id FROM asset WHERE analyzed_at IS NULL")] == [here]
