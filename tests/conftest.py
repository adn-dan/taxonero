"""Dashboard application plugged into an Immich and a database, with a simulated identification (no model loaded): shared
by test_api.py, test_ui.py and test_live_sync.py.

By default, an Immich in memory (fake_immich.py) and a small made-up library (synthetic.py): nothing to install, no network.
TAXONERO_TEST_DEV=1: the real dev Immich (dev/docker-compose.yml, dev/bootstrap.sh) and a copy of the dev database; to
run before a release, or when Immich changes. Never a production Immich."""

import os
import sqlite3
from pathlib import Path

import pytest

import synthetic
from fake_immich import FakeImmich

ROOT = Path(__file__).parent.parent
ENV, DB = ROOT / "dev" / ".env.dev", ROOT / "data" / "dev" / "taxonero.sqlite"
DEV = os.environ.get("TAXONERO_TEST_DEV") == "1"


@pytest.fixture
def fake_immich():
    """The Immich in memory (None with the real dev one)."""
    if DEV:
        yield None
        return
    fake = FakeImmich(synthetic.assets())
    yield fake
    fake.close()


@pytest.fixture
def immich_env(fake_immich) -> dict:
    """IMMICH_URL and IMMICH_API_KEY of the Immich under test."""
    if fake_immich:
        return {"IMMICH_URL": fake_immich.url, "IMMICH_API_KEY": fake_immich.key}
    if not (ENV.exists() and DB.exists()):
        pytest.skip("dev Immich not initialised")
    return dict(line.split("=", 1) for line in ENV.read_text().splitlines() if "=" in line and not line.startswith("#"))


@pytest.fixture(scope="session")
def gps_photo(tmp_path_factory) -> Path:
    """JPEG with a date and a GPS position (made here: no photo in the repository)."""
    return synthetic.write_gps_photo(tmp_path_factory.mktemp("photo") / "gps.jpg")


@pytest.fixture(scope="session")
def _library(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("library") / "taxonero.sqlite"
    synthetic.make_db(path)
    return path


@pytest.fixture
def dev_app(tmp_path, monkeypatch, immich_env, _library):
    """(Settings, Worker) on a copy of the test library."""
    from taxonero.config import Settings
    from taxonero.pipeline import Candidate
    from taxonero.taxonomy import Taxonomy
    from taxonero.worker import Worker

    class FakeClf:
        def classify(self, images):
            return [[Candidate("Vulpes vulpes", 0.9, {"kingdom": "Animalia", "family": "Canidae", "genus": "Vulpes"}),
                     Candidate("Martes foina", 0.1, {"kingdom": "Animalia", "family": "Mustelidae", "genus": "Martes"})]]

    class FakeAnalyzer:
        classifier = FakeClf()

        def analyze(self, data, lat=None, lon=None, original=None, fallback=None, groups=None):
            from taxonero.pipeline import Analysis, Box, Decision
            c = Candidate("Vulpes vulpes", 0.9, {"kingdom": "Animalia", "family": "Canidae"}, 5219243, "Vulpes vulpes",
                          posterior=0.9, prior=0.9)
            return [Analysis(Box(0.1, 0.1, 0.5, 0.5, 0.9, "animal"), Decision(5219243, "Vulpes vulpes", "species", 0.9, 0.8, "unknown", [c]))]

    # Simulated GBIF observation service: its state must not decide the test results. GBIF_LIVE=1: the real one.
    if not os.environ.get("GBIF_LIVE"):
        real = Taxonomy._fetch if DEV else lambda self, url, retries=6: synthetic.gbif(url)

        def fetch(self, url, retries=6):
            if "/occurrence/" in url or "/distributions" in url:
                return {"count": 500, "results": [], "endOfRecords": True}
            if "/geocode/reverse" in url:   # facts of a taxon (facts.py): country of the photo
                return [{"type": "GADM0", "title": "France", "isoCountryCode2Digit": "FR", "distance": 0.0}]
            if "action=wbgetentities" in url and "props=claims" in url:   # facts: figures and recording
                return {"entities": {}}
            return real(self, url, retries)
        monkeypatch.setattr(Taxonomy, "_fetch", fetch)
        if not DEV:
            monkeypatch.setattr("taxonero.worker.WRITE_GAP", 0.0)   # the write race is Immich's (see sync.py)
            monkeypatch.setattr(Taxonomy, "fetch_bytes", lambda self, url, params=None, retries=6: b"")   # empty map tiles
    # Light copy (without the network cache or the range maps): /tmp is often in RAM.
    src, dst = sqlite3.connect(DB if DEV else _library), sqlite3.connect(tmp_path / "taxonero.sqlite")
    src.backup(dst)
    if DEV:
        dst.execute("DELETE FROM http_cache")
        dst.execute("DROP TABLE IF EXISTS taxon_range")
        dst.commit()
        dst.execute("VACUUM")
    src.close()
    dst.close()
    for k, v in immich_env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DASHBOARD_NO_AUTH", "true")
    s = Settings()
    w = Worker(s, analyzer=FakeAnalyzer())
    w.check()
    return s, w
