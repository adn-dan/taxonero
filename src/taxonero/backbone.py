"""Local copy of the GBIF taxonomy (GBIF Backbone Taxonomy): name matching (synonyms included) and
records (rank, lineage), without network requests or rate limits; these are the requests made for every candidate
of every photo. Same identifiers as the API (same version), hence the same keys for the requests that stay
online (presence around a point, fossils, maps).

Also left to the API, once per taxon: common names (the archive has far fewer: no local French
name for half of the taxa of the dev set) and the IUCN category (the API follows the current Red
List). The local common names are used by the viewer search.

The archive (~0.9 GB, https://hosted-datasets.gbif.org/datasets/backbone/current/) is downloaded once,
converted to an SQLite database (data/gbif-backbone.sqlite), then deleted. As long as the database does not exist, Taxonomy
queries the API. When the API moves to another version, the database stays in use until the new one is built.
"""

import errno
import io
import logging
import re
import sqlite3
import threading
import time
import zipfile
from contextlib import closing
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

CJK = re.compile("[\u3040-\u30ff\u3400-\u9fff]")   # Chinese and Japanese characters
URL = "https://hosted-datasets.gbif.org/datasets/backbone/current/backbone.zip"
DATASET = "https://api.gbif.org/v1/dataset/d7dddbf4-2cf0-4f39-9b2a-bb099caae36c"
NEW = "gbif-backbone.new.sqlite"   # complete, waiting to take the place of the current one (use_new)
RETRY_S = 5.0
SCHEMA = """
CREATE TABLE taxon (
    key        INTEGER PRIMARY KEY,
    accepted   INTEGER,   -- accepted name (synonyms)
    rank       TEXT,      -- SPECIES, GENUS…
    status     TEXT,      -- ACCEPTED, SYNONYM, DOUBTFUL…
    name       TEXT,      -- canonical name, without author
    authorship TEXT,
    kingdom TEXT, phylum TEXT, class TEXT, "order" TEXT, family TEXT, genus TEXT, species TEXT
);
CREATE TABLE vernacular (key INTEGER, name TEXT, lang TEXT, source TEXT);
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
"""
INDEXES = """
CREATE INDEX taxon_name ON taxon(name COLLATE NOCASE);
CREATE INDEX vernacular_key ON vernacular(key);
CREATE INDEX vernacular_name ON vernacular(name COLLATE NOCASE);
"""
BELOW_SPECIES = {"SUBSPECIES", "VARIETY", "FORM", "INFRASPECIFIC_NAME", "INFRASUBSPECIFIC_NAME"}
# Kingdoms in the BioCLIP sense (TreeOfLife) -> GBIF kingdoms.
KINGDOMS = {"Archaeplastida": "Plantae", "Metazoa": "Animalia"}


def _rows(z: zipfile.ZipFile, name: str):
    with z.open(name) as f:
        lines = io.TextIOWrapper(f, encoding="utf-8", newline="\n")
        next(lines)   # header
        for line in lines:
            yield line.rstrip("\n").split("\t")


def build(archive: Path, out: Path, version: str = "") -> Path:
    """Convert the Darwin Core archive to an SQLite database (temporary file renamed at the end: a half-built
    database is never used)."""
    tmp = out.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(tmp)) as db:
            _fill(db, archive, version)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(out)
    log.info("local GBIF taxonomy ready: %s (%.0f MB)", out, out.stat().st_size / 2 ** 20)
    return out


def _fill(db: sqlite3.Connection, archive: Path, version: str) -> None:
    db.executescript("PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF;" + SCHEMA)
    t0 = time.monotonic()
    with zipfile.ZipFile(archive) as z:
        batch = []
        for r in _rows(z, "Taxon.tsv"):
            # 0 taxonID … 3 acceptedNameUsageID, 6 authorship, 7 canonicalName, 8 genericName, 9 specificEpithet,
            # 11 taxonRank, 14 taxonomicStatus, 17-22 kingdom…genus
            rank, name = r[11].upper(), r[7] or r[5]
            species = name if rank == "SPECIES" else f"{r[8]} {r[9]}" if rank in BELOW_SPECIES and r[9] else None
            batch.append((int(r[0]), int(r[3]) if r[3] else None, rank, r[14].upper().replace(" ", "_"), name, r[6] or None,
                          *(v or None for v in r[17:23]), species))
            if len(batch) >= 100_000:
                db.executemany("INSERT INTO taxon VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
                batch.clear()
        db.executemany("INSERT INTO taxon VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
        log.info("GBIF taxonomy: %d taxa (%.0f s)", db.execute("SELECT count(*) FROM taxon").fetchone()[0], time.monotonic() - t0)
        db.executemany("INSERT INTO vernacular VALUES (?,?,?,?)",
                       ((int(r[0]), r[1].strip(), r[2], r[7]) for r in _rows(z, "VernacularName.tsv") if r[1].strip()))
    db.executescript(INDEXES)
    db.execute("INSERT INTO meta VALUES ('version', ?)", (version,))
    db.execute("INSERT INTO meta VALUES ('built', ?)", (str(time.time()),))
    db.commit()
    db.execute("VACUUM")


def api_version(http: httpx.Client) -> str:
    """Version of the taxonomy used by the GBIF API (publication date of the dataset)."""
    return (http.get(DATASET, timeout=30).raise_for_status().json().get("pubDate") or "")[:10]


def _archive(data_dir: Path, version: str) -> Path:
    return data_dir / f"gbif-backbone-{version}.zip.part"


def _download(http: httpx.Client, part: Path) -> None:
    """The archive into part, going on from what is already there, also after a restart. Given up after three attempts in a
    row that bring nothing: the next start goes on."""
    failed = 0
    while True:
        start = have = part.stat().st_size if part.exists() else 0
        try:
            with http.stream("GET", URL, timeout=httpx.Timeout(60, read=300),
                             headers={"Range": f"bytes={have}-"} if have else {}) as r:
                size = r.headers.get("content-range", "").rpartition("/")[2]
                if r.status_code == 416 and size == str(have):   # nothing after what is there: complete
                    return
                if r.status_code == 416:   # not the same file any more
                    part.unlink()
                r.raise_for_status()
                if r.status_code != 206:   # server that does not resume: from the start
                    have, size = 0, r.headers.get("content-length", "")
                with open(part, "ab" if have else "wb") as f:
                    for chunk in r.iter_bytes():   # as received: a fixed size would lose the last ones at a cut
                        f.write(chunk)
                        have += len(chunk)
            if not size.isdigit() or have >= int(size):
                return
            error: Exception = httpx.ReadError(f"{have} bytes received out of {size}")
        except (httpx.HTTPError, httpx.StreamError) as e:
            error = e
        except OSError as e:
            if e.errno == errno.ENOSPC:
                part.unlink(missing_ok=True)   # do not leave the disk full
            raise
        failed = 0 if part.exists() and part.stat().st_size > start else failed + 1
        if failed == 3:
            raise error
        time.sleep(RETRY_S)


def use_new(data_dir: Path) -> bool:
    """Database just built put in the place of the current one. Windows refuses while the current one is open: it then waits
    for the next start (Worker), before anything opens it."""
    new, out = data_dir / NEW, data_dir / "gbif-backbone.sqlite"
    if not new.exists():
        return False
    try:
        new.replace(out)
    except PermissionError:
        log.info("new GBIF taxonomy ready, used at the next start")
        return False
    return True


def install(data_dir: Path, user_agent: str, progress=lambda state, version: None) -> Path:
    """Download and build the database if it is missing or no longer matches the API version. Long (download
    of ~0.9 GB then about ten minutes of conversion): to run in the background. progress(state, version):
    downloading, building, ready. The current database stays in use until the new one is complete, and whatever fails."""
    out, new = data_dir / "gbif-backbone.sqlite", data_dir / NEW
    have = local_version(out)
    with httpx.Client(headers={"User-Agent": user_agent}, follow_redirects=True) as http:
        try:
            version = api_version(http)
        except httpx.HTTPError as e:
            if have is None:
                raise
            log.warning("GBIF does not give the version of its taxonomy, local one kept (%s): %s", have, e)
            version = have
        archive = _archive(data_dir, version)
        for old in {*data_dir.glob("gbif-backbone*.zip*")} - {archive}:   # other version, or left by 0.7.0 and earlier
            old.unlink()
        if have is not None and have == version:
            archive.unlink(missing_ok=True)
            progress("ready", version)
            return out
        if local_version(new) != version:
            progress("downloading", have or version)
            log.info("downloading the GBIF taxonomy (version %s, ~0.9 GB)…", version)
            _download(http, archive)
            try:
                progress("building", have or version)
                build(archive, new, version)
            finally:   # also when it is damaged: downloaded again from the start next time
                archive.unlink(missing_ok=True)
    progress("ready", version if use_new(data_dir) else have)
    return out


def local_version(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            return db.execute("SELECT v FROM meta WHERE k = 'version'").fetchone()[0]
    except Exception:
        return None


SEARCH_RANKS = ("SPECIES", "GENUS", "FAMILY", "SUBSPECIES", "ORDER", "CLASS")


def rank_hits(q: str, hits: list[dict]) -> list[dict]:
    """Order of a name search, the same with the local copy and with the GBIF API: exact accepted name, exact synonym, then
    the rest by rank, accepted names before synonyms (stable: the order given breaks the ties)."""
    q, order = q.strip().lower(), {"species": 0, "genus": 1, "family": 2, "subspecies": 3}
    return sorted(hits, key=lambda h: (0 if (h["name"] or "").lower() == q else 1 if (h.get("matched") or "").lower() == q else 2,
                                       order.get(h["rank"], 4), bool(h.get("matched"))))


class Backbone:
    """Read-only. Responses in the same format as the GBIF API, so that Taxonomy has nothing else to change."""

    def __init__(self, path: Path):
        self._path, self._local = path, threading.local()
        self.db   # missing or unreadable file: the error comes out here, not at the first search

    @property
    def db(self) -> sqlite3.Connection:
        """One connection per thread: shared between simultaneous threads, a single connection mixes up the responses."""
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._local.conn = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
        return c

    def match(self, name: str, kingdom: str | None = None, rank: str | None = None) -> dict | None:
        """Exact match of the canonical name (case ignored), like species/match. None if nothing certain: the caller
        then falls back on the API (fuzzy matching, spelling mistakes)."""
        rows = self.db.execute("SELECT * FROM taxon WHERE name = ? COLLATE NOCASE", (name.strip(),)).fetchall()
        if rank:
            rows = [r for r in rows if r["rank"] == rank.upper()]
        kingdom = KINGDOMS.get(kingdom, kingdom)
        # Kingdom given by the model: it separates homonyms; if none remains, it is ignored (like the API).
        rows = [r for r in rows if r["kingdom"] == kingdom] or rows if kingdom else rows
        rows = [r for r in rows if r["status"] != "DOUBTFUL"]   # the API does not keep a name that is only doubtful
        if not rows:
            return None
        best = min(rows, key=lambda r: (r["status"] != "ACCEPTED", r["key"]))
        if len({r["kingdom"] for r in rows if r["status"] == "ACCEPTED"}) > 1:
            return None   # accepted homonyms in several kingdoms: the API knows better how to decide
        out = {"usageKey": best["key"], "matchType": "EXACT", "rank": best["rank"], "status": best["status"],
               "scientificName": best["name"], "canonicalName": best["name"], "kingdom": best["kingdom"]}
        if best["accepted"]:
            out["acceptedUsageKey"] = best["accepted"]
        return out

    def species(self, key: int) -> dict | None:
        r = self.db.execute("SELECT * FROM taxon WHERE key = ?", (key,)).fetchone()
        if not r:
            return None
        out = {"key": r["key"], "canonicalName": r["name"], "authorship": r["authorship"] or "",
               "scientificName": f"{r['name']} {r['authorship']}" if r["authorship"] else r["name"],
               "rank": r["rank"], "taxonomicStatus": r["status"]}
        out.update({k: r[k] for k in ("kingdom", "phylum", "class", "order", "family", "genus", "species") if r[k]})
        return out


    def search(self, q: str, lang: str = "fr", limit: int = 12) -> list[dict]:
        """Search by the start of a scientific or common name (viewer search field): accepted taxa, common name in the names
        language if there is one. A synonym leads to its accepted taxon ("matched": the name found). Order: rank_hits."""
        q = q.strip().replace("\\", "").replace("%", "").replace("_", "")
        if len(q) < (1 if CJK.search(q) else 2):   # one character is a name in Chinese and Japanese (熊: bear)
            return []
        ranks = SEARCH_RANKS
        marks = ",".join("?" * len(ranks))
        hits: dict[int, dict] = {}
        # The exact name first, then the beginnings: a short name is not lost behind 60 longer ones.
        for test, value in (("name = ? COLLATE NOCASE", q), ("name LIKE ?", q + "%")):
            for r in self.db.execute(f"SELECT key, name, rank FROM taxon WHERE {test} AND status = 'ACCEPTED' AND rank IN ({marks}) LIMIT 60",
                                     (value, *ranks)):
                hits.setdefault(r["key"], {"gbif_key": r["key"], "name": r["name"], "rank": r["rank"].lower(), "common": ""})
        for test, value in (("s.name = ? COLLATE NOCASE", q), ("s.name LIKE ?", q + "%")):
            for r in self.db.execute(f"SELECT t.key, t.name, t.rank, s.name AS matched FROM taxon s JOIN taxon t ON t.key = s.accepted "
                                     f"WHERE {test} AND s.accepted IS NOT NULL AND t.rank IN ({marks}) LIMIT 60", (value, *ranks)):
                if r["matched"] != r["name"]:   # same name by another author: nothing to explain
                    hits.setdefault(r["key"], {"gbif_key": r["key"], "name": r["name"], "rank": r["rank"].lower(), "common": "",
                                               "matched": r["matched"]})
        for r in self.db.execute(
                "SELECT coalesce(t.accepted, t.key) AS key, v.name AS common, v.lang FROM vernacular v JOIN taxon t ON t.key = v.key "
                "WHERE v.name LIKE ? LIMIT 200", (q + "%",)):
            t = self.db.execute("SELECT key, name, rank FROM taxon WHERE key = ?", (r["key"],)).fetchone()
            if not t or t["rank"] not in ranks:
                continue
            h = hits.setdefault(t["key"], {"gbif_key": t["key"], "name": t["name"], "rank": t["rank"].lower(), "common": ""})
            if not h["common"] or r["lang"] == lang:
                h["common"] = r["common"]
        out = rank_hits(q, sorted(hits.values(), key=lambda h: (not h["common"], len(h.get("matched") or h["name"]))))[:limit]
        for h in out:   # found by scientific name: its common name in the names language, if there is one
            if not h["common"]:
                r = self.db.execute("SELECT name FROM vernacular WHERE key = ? AND lang = ? LIMIT 1", (h["gbif_key"], lang)).fetchone()
                h["common"] = r["name"] if r else ""
        return out
