"""README screenshots (docs/screenshots).

From a library of its own, data/dev/captures: photos/ analysed into data/, kept out of git (the photos are not published, only
seen in the screenshots). Works on a copy of the databases. stats.jpg shows no photo and comes from the dev Immich: not retaken here.
Needs Playwright with Firefox.

    PYTHONPATH=src python dev/screenshots.py
"""

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent
OUT = ROOT / "docs" / "screenshots"
OWN = ROOT / "data" / "dev" / "captures"
# Photo awaiting review shown in the viewer, photo with several subjects, photo compared, species whose page is shown
VIEWER, SUBJECTS, COMPARED, SPECIES = "Papilio xuthus", "Cyprinus rubrofuscus", "Erinaceus europaeus", "Vulpes vulpes"


def copy(src: Path, folder: Path) -> Path:
    folder.mkdir()
    for name in ("taxonero.sqlite", "local-source.sqlite"):   # the second one: index of the photo folder
        if (src / name).exists():
            a, b = sqlite3.connect(src / name), sqlite3.connect(folder / name)
            a.backup(b)
            a.close()
            b.close()
    return folder


def has_name(data: Path, name: str, lang: str) -> bool:
    db = sqlite3.connect(data / "taxonero.sqlite")
    taxa = [json.loads(t) for (t,) in db.execute("SELECT data FROM taxon")]
    db.close()
    return any(t["scientific_name"] == name and t["vernacular"].get(lang) for t in taxa)


def only_named(data: Path, lang: str) -> None:
    """Takes away the photos of the species without a common name in this language: the application shows the English one."""
    db = sqlite3.connect(data / "taxonero.sqlite", timeout=30)
    named = {k for k, t in db.execute("SELECT gbif_key, data FROM taxon") if json.loads(t)["vernacular"].get(lang)}
    for asset, key in db.execute("SELECT asset_id, taxon_key FROM detection").fetchall():
        if key not in named:
            db.execute("DELETE FROM detection WHERE asset_id = ?", (asset,))
            db.execute("DELETE FROM asset WHERE asset_id = ?", (asset,))
    db.commit()
    db.close()


def add_places(data: Path, key: int) -> str:
    """Species page only: the photos of this species in the dev database (France) are added for their points on the map. The own
    photo stays the cover; returns its id."""
    db = sqlite3.connect((data / "taxonero.sqlite").as_uri(), uri=True, timeout=30)
    own = db.execute("SELECT asset_id FROM detection WHERE taxon_key = ? AND status = 'confirmed'", (key,)).fetchone()[0]
    db.execute("INSERT OR REPLACE INTO cover_choice VALUES (?, ?)", (key, own))
    db.commit()
    db.execute("ATTACH ? AS dev", (f"file:{ROOT / 'data' / 'dev' / 'taxonero.sqlite'}?mode=ro",))
    ids = [r[0] for r in db.execute("SELECT DISTINCT a.asset_id FROM dev.asset a JOIN dev.detection d USING (asset_id) WHERE d.taxon_key = ? "
                                    "AND d.status = 'confirmed' AND a.lat BETWEEN 41 AND 52 AND a.lon BETWEEN -6 AND 10", (key,))]
    marks = ",".join("?" * len(ids))
    for table, where in (("asset", ""), ("detection", f" AND taxon_key = {int(key)}")):
        cols = ", ".join(c[1] for c in db.execute(f"PRAGMA dev.table_info({table})") if (table, c[1]) != ("detection", "id"))
        db.execute(f"INSERT INTO main.{table} ({cols}) SELECT {cols} FROM dev.{table} WHERE asset_id IN ({marks}){where}", ids)
    db.commit()
    db.close()
    return own


def serve(data: Path, **env):
    import socket

    import uvicorn

    from taxonero.config import Settings
    from taxonero.web import create_app
    from taxonero.worker import Worker
    os.environ.update(DATA_DIR=str(data), DASHBOARD_NO_AUTH="true", DRY_RUN="true", GBIF_LOCAL="false", **env)
    s = Settings()
    w = Worker(s)
    w.check()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(s, w), host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}/", server


def shots(browser, base: str, lang: str):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, locale={"fr": "fr-FR", "en": "en-US"}[lang], bypass_csp=True)
    page = ctx.new_page()

    def hide_path(route) -> None:   # the folder of this computer is not published
        res = route.fetch(timeout=60000)
        route.fulfill(response=res, body=res.text().replace(str(OWN / "photos"), "/photos"))
    page.route("**/api/status*", hide_path)
    (OUT / lang).mkdir(parents=True, exist_ok=True)

    def shot(name: str) -> None:
        page.wait_for_load_state("networkidle")
        page.wait_for_function("""[...document.images].every(i => !i.checkVisibility() || i.loading === 'lazy' && i.getBoundingClientRect().top > innerHeight
          || i.complete && i.naturalWidth)""", timeout=40000)
        page.wait_for_timeout(1500)
        assert str(ROOT) not in page.inner_text("body"), "a path of this computer is visible"
        page.screenshot(path=OUT / lang / f"{name}.jpg", type="jpeg", quality=85)
    page.goto(base)
    return page, shot


def own_photos(browser, base: str, data: Path, lang: str, refs: set) -> None:
    page, shot = shots(browser, base, lang)

    def all_photos() -> None:
        page.goto(base + "#photos")
        page.reload()
        page.click("#pfilters [data-f=all]")
        page.wait_for_selector("#pfilters [data-f=all].on")
        page.wait_for_selector("#pgrid .tile img")

    def open_pending(name: str) -> None:
        i, k = page.evaluate("""name => { const mine = d => d.status === 'pending' && d.candidates?.[0]?.name === name;
          const i = P.assets.findIndex(a => a.detections?.some(mine)); return [i, i < 0 ? -1 : P.assets[i].detections.findIndex(mine)]; }""", name)
        assert i >= 0, f"no photo of {name} awaiting review"
        page.evaluate(f"openViewer(P.assets, {i})")
        page.wait_for_selector("#viewer.on .cand")
        page.evaluate(f"V.sel = {k}; drawBoxes(); drawInfo()")
        page.wait_for_selector("#viewer.on .cand")

    def confirm() -> None:   # for the next pages, on the copy
        page.click("#viewer button:has-text('" + {"fr": "Valider", "en": "Confirm"}[lang] + "')")
        page.wait_for_timeout(1500)
        page.keyboard.press("Escape")
        page.wait_for_selector("#viewer:not(.on)", state="attached")
    all_photos()
    if not has_name(data, VIEWER, lang):   # as with the setting "scientific names only", rather than an English name
        page.evaluate("STATE.status.names = { ...STATE.status.names, scientific: true }")
    open_pending(VIEWER)
    shot("viewer")
    assert has_name(data, VIEWER, lang) or page.evaluate("STATE.status.names.scientific"), "setting lost before the screenshot"
    confirm()
    only_named(data, lang)
    all_photos()
    shot("photos")
    open_pending(SUBJECTS)
    shot("subjects")
    confirm()
    open_pending(COMPARED)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(2000)   # the comparison takes the picture of the viewer: not its blurred first version
    page.click(".cand >> nth=0")
    page.wait_for_selector("#compare.on .cmpimg.on", timeout=30000)
    page.wait_for_function("document.querySelectorAll('#compare .cmpimg').length > 8 && document.querySelector('#cmp-big img')?.naturalWidth", timeout=40000)
    shot("compare")
    refs.update(page.evaluate("""[...document.querySelectorAll('#compare .cmpimg')].filter(b => b.getBoundingClientRect().top < innerHeight)
      .map(b => `${b.title} (${b.querySelector('img').alt})`)"""))
    page.keyboard.press("Escape")
    confirm()
    page.goto(base + "#species")
    page.wait_for_selector("#v-species .frow")
    shot("species")
    page.click("#v-species [data-mode=tree]")
    page.wait_for_selector("#v-species .tnode")
    shot("tree")
    page.click("#v-species [data-mode=grid]")   # view kept by the browser
    key = page.evaluate("name => SP.all.find(s => s.taxon?.scientific_name === name)?.taxon_key", SPECIES)
    assert key, f"{SPECIES} is not among the confirmed species"
    own = add_places(data, key)
    page.goto(base + f"#species/{key}")
    page.reload()
    page.wait_for_selector(".leaflet-container:visible", timeout=20000)
    page.wait_for_load_state("networkidle")
    page.add_style_tag(content=".wbody img, .wbody figure { display: none !important; }")   # pictures of the article: licences of their own
    seen = page.evaluate("""[...document.querySelectorAll('img')].filter(i => i.checkVisibility() && i.src.includes('/api/thumb/')
      && i.getBoundingClientRect().top < innerHeight).map(i => i.src)""")
    assert seen and all(own in u for u in seen), f"photos of other authors visible: {seen}"
    shot("species-page")
    page.unroute_all(behavior="ignoreErrors")
    page.context.close()


def main() -> None:
    from playwright.sync_api import sync_playwright
    tmp = Path(tempfile.mkdtemp())
    try:
        with sync_playwright() as p:
            browser = p.firefox.launch()
            refs: set[str] = set()
            for lang in ("en", "fr"):
                data = copy(OWN / "data", tmp / lang)
                base, server = serve(data, SOURCE="local", PHOTOS_DIR=str(OWN / "photos"))
                own_photos(browser, base, data, lang, refs)
                server.should_exit = True
            credits = OUT / "CREDITS.md"
            head = credits.read_text(encoding="utf-8").split("\n## Reference photos")[0].rstrip()
            credits.write_text(head + "\n\n## Reference photos of the comparison (compare.jpg)\n\nServed by [iNaturalist](https://www.inaturalist.org):\n\n"
                               + "".join(f"- {a}\n" for a in sorted(refs)), encoding="utf-8")
            browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
