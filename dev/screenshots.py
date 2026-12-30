"""README screenshots (docs/screenshots).

From a library of its own, data/dev/captures: photos/ analysed into data/, kept out of git (the photos are not published, only
seen in the screenshots). Works on a copy of the databases. stats.jpg shows no photo and comes from the dev Immich: not retaken here.
Needs Playwright with Firefox.

    PYTHONPATH=src python dev/screenshots.py
"""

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
VIEWER, SPECIES = "Capra ibex", "Psittacula krameri"   # photo awaiting review shown in the viewer, species whose page is shown


def copy(src: Path, folder: Path) -> Path:
    folder.mkdir()
    for name in ("taxonero.sqlite", "local-source.sqlite"):   # the second one: index of the photo folder
        if (src / name).exists():
            a, b = sqlite3.connect(src / name), sqlite3.connect(folder / name)
            a.backup(b)
            a.close()
            b.close()
    return folder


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


def own_photos(browser, base: str, lang: str) -> None:
    page, shot = shots(browser, base, lang)
    page.goto(base + "#photos")
    page.click("#pfilters [data-f=all]")
    page.wait_for_selector("#pfilters [data-f=all].on")
    page.wait_for_selector("#pgrid .tile img")
    shot("photos")
    i = page.evaluate("name => P.assets.findIndex(a => a.detections?.some(d => d.candidates?.[0]?.accepted_name === name || d.candidates?.[0]?.name === name))", VIEWER)
    assert i >= 0, f"no photo of {VIEWER}"
    page.evaluate(f"openViewer(P.assets, {i})")
    page.wait_for_selector("#viewer.on .cand")
    shot("viewer")
    page.keyboard.press("Escape")
    page.goto(base + "#species")
    page.wait_for_selector("#v-species .frow")
    shot("species")
    page.click("#v-species [data-mode=tree]")
    page.wait_for_selector("#v-species .tnode")
    shot("tree")
    page.click("#v-species [data-mode=grid]")   # view kept by the browser
    key = page.evaluate("name => SP.all.find(s => s.taxon?.scientific_name === name)?.taxon_key", SPECIES)
    assert key, f"{SPECIES} is not among the confirmed species"
    page.goto(base + f"#species/{key}")
    page.wait_for_selector(".leaflet-container:visible", timeout=20000)
    page.wait_for_load_state("networkidle")
    page.add_style_tag(content=".wbody img, .wbody figure { display: none !important; }")   # pictures of the article: licences of their own
    shot("species-page")
    page.unroute_all(behavior="ignoreErrors")
    page.context.close()


def main() -> None:
    from playwright.sync_api import sync_playwright
    tmp = Path(tempfile.mkdtemp())
    try:
        with sync_playwright() as p:
            browser = p.firefox.launch()
            base, server = serve(copy(OWN / "data", tmp / "data"), SOURCE="local", PHOTOS_DIR=str(OWN / "photos"))
            for lang in ("en", "fr"):
                own_photos(browser, base, lang)
            server.should_exit = True
            browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
