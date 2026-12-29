"""Dashboard tests in a real browser (Playwright: Firefox and Chromium), on an Immich in memory and a made-up library, or the dev
ones (see conftest.py), simulated identification. They catch what API tests do not see: a JavaScript error,
a missing script file, a page that no longer shows, an overflow on a phone.

    pip install -e '.[dev]' && playwright install firefox chromium

Every test runs in both; one only: -k firefox or -k chromium. A browser that is not installed is skipped."""

import contextlib
import socket
import threading
import time

import pytest

sync_api = pytest.importorskip("playwright.sync_api")


@contextlib.contextmanager
def _served(s, w):
    """Dashboard served by uvicorn on a free port."""
    import uvicorn
    from taxonero.web import create_app
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(s, w), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}/"
    finally:
        server.should_exit = True
        thread.join(5)


@pytest.fixture
def base_url(dev_app):
    with _served(*dev_app) as url:
        yield url


@pytest.fixture(scope="session", params=["firefox", "chromium"])
def browser(request):
    with sync_api.sync_playwright() as p:
        try:
            b = getattr(p, request.param).launch()
        except Exception as e:   # browser not installed
            pytest.skip(f"{request.param} for Playwright missing: {e}")
        yield b
        b.close()


@pytest.fixture(params=[(1440, 900), (390, 844)], ids=["ordinateur", "telephone"])
def page(request, browser, base_url):
    w, h = request.param
    # bypass_csp: wait_for_function goes through eval(), which the dashboard CSP refuses (test_csp_allows_every_page checks it).
    ctx = browser.new_context(viewport={"width": w, "height": h}, locale="fr-FR", bypass_csp=True)
    pg = ctx.new_page()
    pg.errors = []
    # Firefox reports the requests it cancels when a page is left or reloaded: not an error of the dashboard.
    pg.on("pageerror", lambda e: None if "operation was aborted" in str(e) else pg.errors.append(str(e)))
    pg.goto(base_url)
    pg.wait_for_selector("#syncline, #server", state="attached")
    yield pg
    ctx.close()


def _no_overflow(pg):
    """No horizontal scrolling of the page (phone above all)."""
    assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), "the page overflows in width"


@pytest.mark.parametrize("view", ["photos", "species", "stats", "settings", "identify"])
def test_pages_render_without_errors(page, view):
    page.goto(page.url.split("#")[0] + f"#{view}")
    page.wait_for_selector(f"#v-{view}.on")
    page.wait_for_timeout(1500)   # chargements asynchrones
    assert not page.errors, page.errors
    assert page.inner_text(f"#v-{view}").strip()
    _no_overflow(page)


def test_species_grid_and_tree(page):
    page.goto(page.url.split("#")[0] + "#species")
    page.wait_for_selector(".sptile")
    page.click("[data-mode=tree]")
    page.wait_for_selector(".tnode")
    page.click(".tleaf >> nth=0")
    page.wait_for_selector("#sppage .sphero")                  # still the species page
    assert "#species/" in page.url
    page.goto(page.url.split("#")[0] + "#species")
    page.click("[data-mode=grid]")            # sets back the default view for the next tests
    assert not page.errors, page.errors


def test_family_page_from_species_page(page):
    page.goto(page.url.split("#")[0] + "#species")
    page.wait_for_selector(".sptile")
    page.click(".sptile >> nth=0")
    page.click('#sppage .crumbs a[href^="#family/"]')          # the family, in the classification trail
    page.wait_for_selector("#fapage .sptile")
    page.wait_for_selector("#famap.leaflet-container")
    assert "#family/" in page.url and page.inner_text("#fapage h1")
    assert not page.errors, page.errors
    _no_overflow(page)


def test_identify_shows_result_and_map(page, gps_photo):
    page.goto(page.url.split("#")[0] + "#identify")
    page.set_input_files("#idfile", str(gps_photo))
    page.wait_for_selector(".idcard")
    page.wait_for_selector("#idmore .rmap.leaflet-container", timeout=20000)
    assert "compact" in page.get_attribute("#idzone", "class")
    assert not page.errors, page.errors
    _no_overflow(page)


def test_identify_location_button(page):
    """Image without GPS: button under the photo, identification run again with the place, which stays editable."""
    import io
    from PIL import Image
    buf = io.BytesIO(); Image.new("RGB", (300, 200), "green").save(buf, "JPEG")
    page.goto(page.url.split("#")[0] + "#identify")
    page.set_input_files("#idfile", {"name": "no-gps.jpg", "mimeType": "image/jpeg", "buffer": buf.getvalue()})
    page.wait_for_selector("#id-loc")
    urls = []
    page.on("request", lambda r: urls.append(r.url) if "/api/identify" in r.url else None)
    page.click("#id-loc")
    page.wait_for_selector("#locpick.on #lpmap.leaflet-container")
    bb = page.locator("#lpmap").bounding_box()
    page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
    page.click("#locpick [data-a=save]")
    page.wait_for_function("ID.place && document.querySelector('.idphoto p')?.textContent.includes('📍')")
    assert "lat=" in urls[0] and page.is_visible("#id-loc")
    assert not page.errors, page.errors


def test_settings_immich_connection(page):
    page.goto(page.url.split("#")[0] + "#settings")
    page.wait_for_selector("#immcard")
    assert page.is_disabled("#imm-key")                          # key from .env: not editable here
    from taxonero import __version__
    server = page.locator("#server").text_content()               # sidebar: source and version of Taxonero
    assert "Immich" in server and f"Taxonero {__version__}" in server
    page.click("#imm-test")
    page.wait_for_selector("#imm-state .immst.ok")
    assert page.locator("#imm-perms code.perm.off").count() == 0
    assert not page.errors, page.errors
    _no_overflow(page)


def test_names_written_to_the_photos(page):
    """Settings > General: scientific names only (the app shows no common name), language of the names written."""
    base = page.url.split("#")[0]
    page.on("dialog", lambda d: d.accept())                      # "tags of N photos rewritten": yes
    page.goto(base + "#species")
    page.wait_for_selector(".sptile")
    assert "Renard roux" in page.locator("#species").inner_text()
    page.goto(base + "#settings")
    page.click("#settab-general")
    if page.is_checked("#set-names_follow_ui"):
        page.click("label.switch:has(#set-names_follow_ui)")
    page.wait_for_selector("#set-names_lang")                    # fixed language: its list
    page.select_option("#set-names_lang", "en")
    page.wait_for_function("STATE.status.names.lang === 'en' && !STATE.status.names.follow")
    page.click("label.switch:has(#set-names_follow_ui)")         # back to the interface: French
    page.wait_for_function("STATE.status.names.lang === 'fr' && STATE.status.names.follow")
    page.wait_for_selector("#set-names_lang", state="detached")   # the page redrawn after the save
    page.select_option("#set-lang", "en")                        # interface in English: the names written follow
    page.wait_for_function("STATE.status.names.lang === 'en'")
    page.select_option("#set-lang", "fr")
    page.wait_for_function("STATE.status.names.lang === 'fr' && LANG === 'fr'")
    page.click("label.switch:has(#set-scientific_names)")
    page.wait_for_function("STATE.status.names.scientific")
    page.wait_for_selector("#set-names_follow_ui", state="detached")   # no common name written: no language either
    page.evaluate("$('#species').innerHTML = ''")                # the tiles of the first visit are still in the page
    page.goto(base + "#species")
    page.wait_for_selector(".sptile")
    text = page.locator("#species").inner_text()
    assert "Vulpes vulpes" in text and "Renard roux" not in text
    assert not page.errors, page.errors
    _no_overflow(page)


def test_settings_tabs(page):
    page.goto(page.url.split("#")[0] + "#settings")
    page.wait_for_selector("#settab-source[aria-selected=true]")
    assert page.is_visible("#immcard") and not page.is_visible("#set-detection")
    page.click("#settab-analysis")
    assert page.is_visible("#set-detection") and not page.is_visible("#immcard")
    page.focus("#settab-analysis")
    page.keyboard.press("ArrowRight")                            # next tab with the keyboard
    assert page.get_attribute("#settab-validation", "aria-selected") == "true"
    assert page.is_visible("#set-auto_confirm")
    page.reload()
    page.wait_for_selector("#settab-validation[aria-selected=true]")   # onglet retenu
    page.click("#settab-source")
    assert not page.errors, page.errors
    _no_overflow(page)


@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="ExifTool absent")
def test_other_sources_card_adds_and_removes_a_folder(page, dev_app, tmp_path, gps_photo):
    """Settings > Source: a folder added next to Immich, listed with its state, offered as a chip on the Photos page
    once its photos are in, then removed after confirmation."""
    import shutil
    folder = tmp_path / ("garden" * 12)   # long path: cut on a phone, whatever the browser
    folder.mkdir()
    shutil.copy(gps_photo, folder / "x.jpg")
    base = page.url.split("#")[0]
    page.goto(base + "#settings")
    page.wait_for_selector("#xsrccard")
    page.select_option("#xsrc-kind", "local")
    page.fill("#xsrc-path", str(tmp_path / "nowhere"))
    page.click("#xsrc-add")
    page.wait_for_selector("#toast:has-text('nowhere')", state="attached")       # refused, with the reason
    page.fill("#xsrc-path", str(folder))
    page.fill("#xsrc-label", "Garden")
    page.click("#xsrc-add")
    page.wait_for_selector("#xsrccard [data-xremove]")
    assert "Garden" in page.inner_text("#xsrccard")
    _no_overflow(page)
    s, w = dev_app
    w.scan()
    page.goto(base + "#photos?filter=all")
    page.wait_for_selector("#ptools [data-menu=source]")
    page.click("#ptools [data-menu=source]")
    page.click("#ptools .mi:has-text('Garden')")
    page.wait_for_function("P.scope.source && P.assets.length === 1")
    assert "Garden" in page.inner_text("#ptools [data-menu=source]") and not page.query_selector("#ptools [data-unscope=source]")
    page.goto(base + "#settings")
    page.wait_for_selector("#xsrccard [data-xremove]")
    page.once("dialog", lambda d: d.accept())
    page.click("#xsrccard [data-xremove]")
    page.wait_for_function("!document.querySelector('#xsrccard [data-xremove]')")
    assert not w.extras and not page.errors, page.errors


def test_warning_link_opens_source_tab_with_the_warning(page, dev_app):
    _, w = dev_app
    w.client.warnings = ["test warning"]
    page.goto(page.url.split("#")[0] + "#settings")
    page.wait_for_selector("#settab-source")
    page.reload()
    page.wait_for_selector("#settab-source")
    page.click("#settab-models")
    if not page.is_visible("#server [data-settab]"):             # phone: panel folded
        page.evaluate("document.querySelector('#server [data-settab]').click()")
    else:
        page.click("#server [data-settab]")
    assert page.get_attribute("#settab-source", "aria-selected") == "true"   # already on Settings
    page.wait_for_selector("#immcard")
    page.goto(page.url.split("#")[0] + "#stats")
    page.wait_for_selector("#v-stats.on")
    page.evaluate("localStorage.setItem('settings-tab', 'models')")
    page.evaluate("document.querySelector('#server [data-settab]').click()")  # from another page
    page.wait_for_selector("#settab-source[aria-selected=true]")
    page.wait_for_selector("#immcard:has-text('test warning')")   # the warning text is there
    assert not page.errors, page.errors


def test_undo_requires_the_typed_word(page, dev_app):
    """No write here: test mode refuses, then a fake tag gets refused by the server check."""
    import sqlite3
    s, w = dev_app
    db = sqlite3.connect(s.db_path)
    db.execute("DELETE FROM written")
    db.execute("INSERT INTO written (kind, immich_id, asset_id, value, written_at) VALUES ('tag', '00000000-0000-4000-8000-000000000000', '', 'Nature', 1)")
    db.commit()
    page.goto(page.url.split("#")[0] + "#settings")
    page.wait_for_selector("#settab-source[aria-selected=true]")
    page.wait_for_selector("#undocard")
    assert "DRY_RUN" in page.inner_text("#undocard") and page.locator("#undo-go").count() == 0
    s.dry_run = False                                           # the client stays in dry-run: nothing can be sent
    page.reload()
    page.wait_for_selector("#undo-go")
    assert page.is_disabled("#undo-go")
    page.fill("#undo-word", "non")
    assert page.is_disabled("#undo-go")
    page.fill("#undo-word", "RETIRER")
    assert page.is_enabled("#undo-go")
    page.click("#undo-go")
    page.wait_for_selector("#toast:has-text('autre Immich')")   # French interface: translated in the browser
    assert db.execute("SELECT count(*) FROM written").fetchone()[0] == 1
    assert store_state(db) != "1"
    assert not page.errors, page.errors
    _no_overflow(page)


def store_state(db):
    r = db.execute("SELECT value FROM state WHERE key = 'writes_paused'").fetchone()
    return r and r[0]


def test_settings_logs_tab(page):
    import logging
    logging.getLogger("taxonero.test").warning("<b>line</b> caution")
    logging.getLogger("taxonero.test").error("error line")
    page.goto(page.url.split("#")[0] + "#settings")
    page.click("#settab-logs")
    page.wait_for_selector(".logline.lv-error")
    assert page.locator(".logline b").count() == 0                # escaped text
    assert "<b>line</b> caution" in page.inner_text("#logbox")
    logging.getLogger("taxonero.test").error("next line")
    page.wait_for_function("document.querySelector('#logbox').innerText.includes('next line')")   # picked up
    page.click("#log-level [data-o=err]")
    assert "caution" not in page.inner_text("#logbox") and "error line" in page.inner_text("#logbox")
    page.click("#log-level [data-o=all]")
    page.once("dialog", lambda d: d.accept())
    page.click("#log-clear")                                         # "Clear", after confirmation
    page.wait_for_selector("#logbox .sub")
    assert page.locator(".logline").count() == 0
    logging.getLogger("taxonero.test").error("after clearing")
    page.wait_for_function("document.querySelector('#logbox').innerText.includes('after clearing')")
    assert "error line" not in page.inner_text("#logbox")          # cleared lines do not come back
    assert not page.errors, page.errors
    _no_overflow(page)


def test_tile_opens_with_keyboard(page):
    """Enter on a tile opens the viewer, without immediately confirming a detection (same key)."""
    page.goto(page.url.split("#")[0] + "#photos")
    page.wait_for_selector("#pgrid .tile")
    before = page.evaluate("fetch('/api/review-stats').then(r => r.json())")
    page.focus("#pgrid .tile .open >> nth=0")
    page.keyboard.press("Enter")
    page.wait_for_selector("#viewer.on")
    page.wait_for_timeout(500)
    assert page.evaluate("fetch('/api/review-stats').then(r => r.json())") == before
    page.keyboard.press("Escape")
    assert not page.errors, page.errors


def test_timeline_and_month_selection(page):
    page.goto(page.url.split("#")[0] + "#photos?filter=all")
    page.wait_for_selector("#pgrid .tile")
    months = page.evaluate("P.months")
    if len(months) < 2:
        pytest.skip("dev photos over a single month")
    last = months[-1]["m"]
    # Scroll timeline (all widths): hover, the month shows; click in the middle of the last month, it goes there.
    box = page.locator("#ptimeline").bounding_box()
    r = page.evaluate("P.tl[P.tl.length - 1]")
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] * (r["y0"] + r["h"] / 2))
    assert page.locator("#ptimeline .tlhover span").is_visible()
    assert page.evaluate("monthLabel(P.tl[P.tl.length - 1].m)") in page.inner_text("#ptimeline .tlhover")
    page.mouse.down()
    page.mouse.up()
    page.wait_for_function(f"P.assets.some(a => (a.taken_at ? a.taken_at.slice(0, 7) : null) === {last!r})".replace("None", "null"))
    page.click("#pgrid .month >> nth=0 >> .msel")          # the whole month
    # its tiles may have left the page, far from the screen: drawn again after the scroll
    n = page.wait_for_function("document.querySelector('#pgrid .month').nextElementSibling.querySelectorAll('.tile').length").json_value()
    assert n and page.evaluate("selCount()") >= n
    page.click("#selbar [data-b=none]")
    assert not page.errors, page.errors
    _no_overflow(page)
    if page.viewport_size["width"] < 1100:                 # "Go to" menu on a small screen
        page.select_option("#pgoto", months[0]["m"] or "")
        page.wait_for_function(f"P.assets.some(a => (a.taken_at ? a.taken_at.slice(0, 7) : null) === {months[0]['m']!r})")


def test_compare_with_reference_photos(page, monkeypatch):
    """Image comparison in the viewer: row of reference photos, click: next to the subject;
    Escape closes the comparison without closing the viewer."""
    pixel = "data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw=="
    monkeypatch.setattr("taxonero.refphotos.photos", lambda tx, names, synonyms=None: {
        "taxon": {"id": 1, "name": names[0], "url": "https://www.inaturalist.org/taxa/1"},
        "photos": [{"thumb": pixel, "large": pixel, "attribution": "(c) test", "license": "CC-BY", "url": None}] * 3})
    page.goto(page.url.split("#")[0] + "#photos?filter=pending")
    page.wait_for_selector("#pgrid .tile")
    page.click("#pgrid .tile >> nth=0")
    page.wait_for_selector("#viewer.on .cand")
    page.click(".cand >> nth=0")
    page.wait_for_selector("#compare.on .cmpimg")
    page.wait_for_selector("#cmp-big img")                 # first photo of the first candidate, next to the subject
    page.click("#compare .cmprow >> nth=0 >> .cmpimg >> nth=2")
    assert "(c) test" in page.inner_text("#cmp-big")
    # Zoom: wheel and double click on each photo, independently; back with a double click.
    box = page.locator("#cmp-big .cmpzoom").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.wheel(0, -300)
    page.wait_for_selector("#cmp-big .cmpzoom.zoomed")
    assert not page.locator("#cmp-mine.zoomed").count()
    page.mouse.dblclick(x, y)
    page.wait_for_selector("#cmp-big .cmpzoom:not(.zoomed)")
    box = page.locator("#cmp-mine").bounding_box()
    page.mouse.dblclick(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.wait_for_selector("#cmp-mine.zoomed")
    page.keyboard.press("Escape")
    assert not page.is_visible("#compare") and page.is_visible("#viewer")
    page.keyboard.press("Escape")
    assert not page.errors, page.errors


def test_search_suggestions(page):
    page.goto(page.url.split("#")[0] + "#photos")
    first = page.evaluate("fetch('/api/species').then(r => r.json()).then(l => l[0].taxon)")
    word = (first["vernacular"].get("fr") or first["scientific_name"])[:4]
    page.fill("#gsearch", word)
    page.wait_for_selector("#sugbox .sug")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_function("location.hash.startsWith('#species/') || /^#(kingdom|phylum|class|order|family|genus)\\//.test(location.hash)")
    assert page.input_value("#gsearch") == "" and page.is_hidden("#sugbox")
    assert not page.errors, page.errors


def test_photo_selection_and_zoom(page):
    """Selection (whole filter, drag) and viewer zoom, without reloading the grid on return."""
    page.goto(page.url.split("#")[0] + "#photos")
    page.click("#pfilters [data-f=all]")
    page.wait_for_selector("#pfilters [data-f=all].on")         # filter reloaded (not the previous grid)
    page.wait_for_selector("#pgrid .tile")
    total = page.evaluate("P.counts.all")
    page.locator("#pgrid .tile").nth(0).hover()
    page.locator("#pgrid .tile").nth(0).locator(".tick").click()               # first tick: selection started
    page.click("#selbar [data-b=all]:visible" if page.viewport_size["width"] > 1000 else "#selbar summary")
    if page.viewport_size["width"] <= 1000:
        page.click("#selbar .menu [data-b=all]")
    assert page.evaluate("selCount()") == total
    page.locator("#pgrid .tile").nth(1).click()                  # unticked: excluded from "all"
    assert page.evaluate("selCount()") == total - 1 and page.evaluate("P.excl.size") == 1
    page.click("#selbar [data-b=none]")
    assert page.evaluate("selCount()") == 0 and page.is_hidden("#selbar")
    # viewer on a photo (not a video): wheel, Z, Escape
    page.locator("#pgrid .tile:not(:has(.vid))").first.click()
    page.wait_for_selector("#viewer.on")
    page.evaluate("document.querySelectorAll('#pgrid .tile')[0].dataset.mark = 1")
    bb = page.locator("#frame").bounding_box()
    page.mouse.move(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
    for _ in range(4):
        page.mouse.wheel(0, -100)
    page.wait_for_function("pz.getScale() > 1.3 && pz.getScale() < 1.6 && $('#frame').classList.contains('zoomed')")   # ×1.1 per notch
    page.wait_for_timeout(500)                                   # wheel notches still on their way
    page.keyboard.press("z")                                     # zoomed: Z goes back to the whole photo
    page.wait_for_function("pz.getScale() < 1.001")
    page.keyboard.press("Escape")
    page.wait_for_selector("#viewer:not(.on)", state="attached")
    page.wait_for_timeout(300)
    assert page.evaluate("document.querySelectorAll('#pgrid .tile')[0].dataset.mark") == "1"   # grid kept
    assert not page.errors, page.errors


def test_viewer_click_zooms_and_never_draws(page):
    """Mouse: one click zooms, the next one goes back; a drag draws nothing without draw mode; zoomed on the selected
    subject, a drag moves the photo without touching the box. All actions are visible at once."""
    if page.viewport_size["width"] < 800:
        pytest.skip("mouse: computer only")
    page.goto(page.url.split("#")[0] + "#photos")
    page.click("#pfilters [data-f=all]")
    page.wait_for_selector("#pfilters [data-f=all].on")
    page.wait_for_selector("#pgrid .tile")
    i = page.evaluate("P.assets.findIndex(a => a.kind !== 'VIDEO' && a.detections.length === 1 && a.detections[0].w * a.detections[0].h > .05)")
    if i < 0:
        pytest.skip("no single-subject photo in the dev database")
    page.evaluate(f"openViewer(P.assets, {i})")
    page.wait_for_function("$('#photo').complete && $('#photo').naturalWidth && document.querySelectorAll('.a9s-annotation').length")
    for sel in ("#v-draw", "#v-rescan", "#v-del"):
        assert page.is_visible(sel)
    assert not page.locator("#v-more").count()
    sent = []
    page.on("request", lambda r: sent.append(r.url) if r.method in ("POST", "PUT") and "/box" in r.url else None)
    d = page.evaluate("curDet()")
    pt = lambda: page.evaluate(f"(() => {{ const b = $('#photo').getBoundingClientRect(); return [b.left + {d['x'] + d['w'] / 2} * b.width, b.top + {d['y'] + d['h'] / 2} * b.height] }})()")
    x, y = pt()
    page.mouse.move(x, y); page.mouse.down(); page.mouse.move(x + 60, y + 60, steps=6); page.mouse.up()   # without zoom
    page.wait_for_timeout(400)
    assert not sent and page.evaluate("pz.getScale()") < 1.001
    x, y = pt()
    page.mouse.click(x, y)
    page.wait_for_function("pz.getScale() > 2.9")
    page.wait_for_function("anno.getSelected()[0]?.id === String(curDet().id)")
    before = page.evaluate("$('#photo').getBoundingClientRect().left")
    box = page.evaluate("JSON.stringify(curDet())")
    page.wait_for_timeout(400)
    page.mouse.move(x, y); page.mouse.down(); page.mouse.move(x + 50, y, steps=6); page.mouse.up()         # zoomed: move
    page.wait_for_timeout(600)
    assert not sent and page.evaluate("JSON.stringify(curDet())") == box
    assert abs(page.evaluate("$('#photo').getBoundingClientRect().left") - before) > 20
    page.mouse.click(x + 50, y)
    page.wait_for_function("pz.getScale() < 1.001")
    page.wait_for_timeout(400)
    x, y = pt()
    page.mouse.dblclick(x, y)                              # double click: stays zoomed
    page.wait_for_function("pz.getScale() > 2.9")
    assert not page.errors, page.errors


def test_viewer_boxes_draw_and_edit(page):
    """Boxes (Annotorious): drawing a box with the mouse, resizing the selected box under
    zoom (Panzoom), coordinates sent to the server right in both cases."""
    if page.viewport_size["width"] < 800:
        pytest.skip("mouse: computer only")
    page.goto(page.url.split("#")[0] + "#photos")
    page.click("#pfilters [data-f=all]")
    page.wait_for_selector("#pfilters [data-f=all].on")
    page.wait_for_selector("#pgrid .tile")
    i = page.evaluate("P.assets.findIndex(a => a.kind !== 'VIDEO' && a.detections.length)")
    page.evaluate(f"openViewer(P.assets, {i})")
    # on the preview: replacing the thumbnail in the middle of the gesture redraws the boxes, which cancels it
    page.wait_for_function("$('#photo').complete && $('#photo').naturalWidth && !$('#photo').src.includes('size=thumbnail') && document.querySelectorAll('.a9s-annotation').length")
    page.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r))))")
    sent = []
    page.on("request", lambda r: sent.append((r.method, r.url.split("/api/")[1], r.post_data_json)) if r.method in ("POST", "PUT") and ("/boxes" in r.url or "/box" in r.url) else None)
    r = page.evaluate("(() => { const b = $('#photo').getBoundingClientRect(); return [b.left, b.top, b.width, b.height] })()")
    # drawing without zoom, in a corner free of boxes, over 20 % x 20 % of the photo
    dets = page.evaluate("cur().detections.map(d => [d.x, d.y, d.w, d.h])")
    n0 = len(dets)
    free = lambda x, y: all(not (dx - .01 < x < dx + dw + .01 and dy - .01 < y < dy + dh + .01) for dx, dy, dw, dh in dets)
    x0, y0 = next((x, y) for x, y in ((.05, .05), (.75, .05), (.05, .75), (.75, .75)) if all(free(x + i * .2, y + j * .2) for i in (0, .5, 1) for j in (0, .5, 1)))
    page.click("#v-draw")                                  # a single action, no menu
    page.mouse.move(r[0] + r[2] * x0, r[1] + r[3] * y0); page.mouse.down()
    page.mouse.move(r[0] + r[2] * (x0 + .1), r[1] + r[3] * (y0 + .1), steps=5); page.mouse.move(r[0] + r[2] * (x0 + .2), r[1] + r[3] * (y0 + .2), steps=5); page.mouse.up()
    page.wait_for_function(f"cur().detections.length > {n0} && anno.getSelected()[0]?.id === String(curDet().id)")
    box = [s for s in sent if s[1].endswith("/boxes")][0][2]
    assert abs(box["x"] - x0) < .01 and abs(box["y"] - y0) < .01 and abs(box["w"] - .2) < .01 and abs(box["h"] - .2) < .01, box
    # ×2 zoom on the bottom-right corner of the selected box (it stays in place), then that corner dragged by 40 px
    d = page.evaluate("curDet()")
    with page.expect_response("**/api/full/**") as full:
        page.evaluate(f"(() => {{ const b = $('#photo').getBoundingClientRect(); zoomAt(b.left + {d['x'] + d['w']} * b.width, b.top + {d['y'] + d['h']} * b.height, 2) }})()")
    # the original, if there is one, has replaced the preview (boxes redrawn) and the corner handle is where it will be grabbed
    page.wait_for_function("full => pz.getScale() > 1.9 && (!full || $('#photo').dataset.full === cur().asset_id) && $('#photo').complete", arg=full.value.ok)
    corner = page.wait_for_function("""([x, y]) => { const b = $('#photo').getBoundingClientRect(), c = [b.left + x * b.width, b.top + y * b.height, b.width];
        return document.elementFromPoint(c[0] - 1, c[1] - 1)?.closest('.a9s-corner-handle-bottomright') && c; }""", arg=[d["x"] + d["w"], d["y"] + d["h"]]).json_value()
    page.mouse.move(corner[0] - 1, corner[1] - 1)
    page.wait_for_timeout(200)
    with page.expect_response(lambda r: r.request.method == "PUT"):
        page.mouse.down(); page.mouse.move(corner[0] + 40, corner[1] + 40, steps=8); page.mouse.up()
    put = [s for s in sent if s[0] == "PUT"]
    assert put, sent
    b = put[0][2]
    assert abs(b["x"] - d["x"]) < .01 and abs(b["y"] - d["y"]) < .01
    assert abs(b["w"] - min(1 - d["x"], d["w"] + 41 / corner[2])) < .015, (b, d, corner)
    assert not page.errors, page.errors


HANDLES = """() => $$('#frame .a9s-corner-handle-bottomright .a9s-handle-buffer, #frame .a9s-corner-handle-topleft .a9s-handle-buffer')
    .map(c => Math.round(c.getBoundingClientRect().width / 2))"""


@pytest.mark.parametrize("slow", [False, True], ids=["fast", "slow preview"])
def test_corner_handles_keep_their_size(page, slow):
    """10 px around each corner, on the first photo opened after the page, the next one, and zoomed: Annotorious only
    computes their size when its layer is resized, which can be before the photo is there, or on the thumbnail."""
    go_on = threading.Event()
    held = []
    if slow:
        page.route(lambda u: "/api/thumb/" in u and "size=thumbnail" not in u, lambda r: r.continue_() if go_on.is_set() else held.append(r))
    page.goto(page.url.split("#")[0] + "#photos")
    page.click("#pfilters [data-f=all]")
    page.wait_for_selector("#pfilters [data-f=all].on")
    page.wait_for_selector("#pgrid .tile")
    first, second = page.evaluate("P.assets.flatMap((a, i) => a.kind !== 'VIDEO' && a.detections.length ? [i] : []).slice(0, 2)")
    ready = f"() => {{ const r = ({HANDLES})(); return r.length === 2 && r.every(v => Math.abs(v - 10) <= 1); }}"
    shown = "small => $('#photo').complete && $('#photo').naturalWidth && $('#photo').src.includes('size=thumbnail') === small && !$('#frame').classList.contains('swap')"

    def check(what):
        page.wait_for_timeout(300)
        assert page.evaluate(ready), (what, page.evaluate(HANDLES))
        assert not page.locator("#frame [class*=a9s-rotation-handle]:visible").count(), what   # boxes are never rotated
    page.evaluate(f"openViewer(P.assets, {first})")
    if slow:
        page.wait_for_function(shown, arg=True)
        check("thumbnail")
        go_on.set()
        for r in held:
            r.continue_()
    page.wait_for_function(shown, arg=False)
    check("first photo")
    with page.expect_response("**/api/full/**"):
        page.evaluate("zoomToSubject()")
    page.wait_for_function("pz.getScale() > 1.4")
    check("zoomed")
    page.evaluate("resetZoom()")
    page.wait_for_function("!zoomed()")
    check("zoom left")
    page.evaluate(f"V.i = {second}; V.sel = 0; drawViewer()")
    page.wait_for_function("id => $('#photo').dataset.id === id", arg=page.evaluate(f"P.assets[{second}].asset_id"))
    page.wait_for_function(shown, arg=False)
    check("next photo")
    page.set_viewport_size({"width": 1000, "height": 700})
    check("window resized")
    assert not page.errors, page.errors


def test_compare_keyboard_click_zoom_and_plausibility(page, monkeypatch):
    """Comparison: 1-5 candidate, arrows photo, Enter chooses; click: zoom; region shown if the place is known."""
    pixel = "data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw=="
    monkeypatch.setattr("taxonero.refphotos.photos", lambda tx, names, synonyms=None: {
        "taxon": None, "photos": [{"thumb": pixel, "large": pixel, "attribution": f"(c) {k}", "license": "CC-BY", "url": None} for k in range(3)]})
    page.goto(page.url.split("#")[0] + "#photos")
    page.click("#pfilters [data-f=all]")
    page.wait_for_selector("#pfilters [data-f=all].on")
    page.wait_for_selector("#pgrid .tile")
    i = page.evaluate("P.assets.findIndex(a => a.lat != null && a.kind !== 'VIDEO' && a.detections?.some(d => d.status === 'pending' && d.candidates?.filter(c => c.gbif_key).length > 1))")
    if i < 0:
        pytest.skip("no geotagged photo awaiting review with several candidates")
    page.evaluate(f"openViewer(P.assets, {i})")
    page.wait_for_selector("#viewer.on .cand")
    page.evaluate("V.sel = cur().detections.findIndex(d => d.status === 'pending' && d.candidates?.filter(c => c.gbif_key).length > 1); drawBoxes(); drawInfo()")
    page.wait_for_selector("#viewer.on .cand")
    page.click(".cand >> nth=0")
    page.wait_for_selector("#compare.on .cmpimg.on")
    assert page.locator("#compare .cmprow >> nth=0 >> .plaus").count() == 1
    assert "(c) 0" in page.inner_text("#cmp-big")
    page.keyboard.press("ArrowRight")
    page.wait_for_function("document.querySelector('#cmp-big').innerText.includes('(c) 1')")
    page.keyboard.press("ArrowLeft"); page.keyboard.press("ArrowLeft")
    page.wait_for_function("document.querySelector('#cmp-big').innerText.includes('(c) 2')")
    page.keyboard.press("2")
    page.wait_for_selector("#compare .cmprow.cur >> nth=0")
    key2 = page.evaluate("CMP.cands[1].gbif_key")
    assert page.evaluate("CMP.current") == key2
    page.wait_for_function("document.querySelector('#cmp-big').innerText.includes('(c) 0')")
    if page.viewport_size["width"] >= 800:
        bb = page.locator("#cmp-mine").bounding_box()
        page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
        page.wait_for_selector("#cmp-mine.zoomed")
        page.wait_for_timeout(400)
        page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
        page.wait_for_selector("#cmp-mine:not(.zoomed)")
    page.keyboard.press("Enter")                           # chooses candidate 2, and closes
    page.wait_for_selector("#compare:not(.on)", state="attached")
    assert not page.errors, page.errors


def test_groups_menu_kinds_and_groups_add_up(page):
    """Groups menu: the kinds (Animals, Plants…) with their groups below, choices that add up and stay in the address,
    a kind standing for all its groups; the button says what is chosen."""
    base = page.url.split("#")[0]
    page.goto(base + "#photos?filter=all")
    page.wait_for_selector("#ptools [data-menu=groups]")
    kinds = page.evaluate("P.kindCounts")
    assert {"animal", "plant"} <= set(kinds)
    assert page.is_hidden("#ptools .pmenu[data-for=groups]")
    page.click("#ptools [data-menu=groups]")
    page.click("#ptools label:has(input[data-kind=plant])")
    page.wait_for_function("P.kinds === 'plant' && P.counts.all === P.kindCounts.plant && P.done === P.seq")
    assert "kinds=plant" in page.url
    assert page.is_visible("#ptools .pmenu[data-for=groups]")                  # stays open while choosing
    assert "Plantes" in page.inner_text("#ptools [data-menu=groups]")
    gid = page.evaluate("groupTree().find(k => k.id === 'animal').kids[0].g.id")
    page.click(f"#ptools label:has(input[data-g={gid}])")                      # a group of animals, with the plants
    page.wait_for_function(f"P.group === '{gid}' && P.kinds === 'plant' && P.counts.all > P.kindCounts.plant && P.done === P.seq")
    page.click("#ptools label:has(input[data-kind=animal])")                   # all the animals: the kind replaces its groups
    page.wait_for_function("P.kinds === 'animal,plant' && P.group === '' && P.done === P.seq")
    assert page.is_checked(f"#ptools input[data-g={gid}]")
    page.click(f"#ptools label:has(input[data-g={gid}])")                      # all animals but this group
    page.wait_for_function(f"P.kinds === 'plant' && P.group !== '' && !P.group.split(',').includes('{gid}') && P.done === P.seq")
    page.wait_for_function("document.querySelector('#ptools input[data-kind=animal]').indeterminate")
    page.keyboard.press("Escape")
    assert page.is_hidden("#ptools .pmenu[data-for=groups]")
    page.goto(base + "#photos?filter=all&kinds=animal,plant")                 # from the address
    page.wait_for_function("P.kinds === 'animal,plant' && P.done === P.seq")   # this list shown, not the previous one
    page.click("#ptools [data-menu=groups]")
    page.click("#ptools [data-clear]")
    page.wait_for_function("P.kinds === '' && P.group === '' && !location.hash.includes('kinds')")
    page.click("h1:visible")                                                   # a click elsewhere closes it
    assert page.is_hidden("#ptools .pmenu[data-for=groups]")
    _no_overflow(page)
    assert not page.errors, page.errors


def test_compare_browses_the_series(page, monkeypatch, dev_app):
    """Comparison: the other photos of the series can be browsed, and the choice stays for the starting detection."""
    import sqlite3
    pixel = "data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw=="
    monkeypatch.setattr("taxonero.refphotos.photos", lambda tx, names, synonyms=None: {
        "taxon": None, "photos": [{"thumb": pixel, "large": pixel, "attribution": "(c)", "license": "CC-BY", "url": None}]})
    db = sqlite3.connect(dev_app[0].db_path)
    rows = db.execute("SELECT d.id, d.asset_id FROM detection d JOIN asset a USING (asset_id) WHERE d.status = 'pending' "
                      "AND a.kind IS NOT 'VIDEO' AND a.missing_at IS NULL GROUP BY d.asset_id LIMIT 2").fetchall()
    if len(rows) < 2:
        pytest.skip("two photos awaiting review are needed")
    db.execute("UPDATE detection SET x = 0, y = 0, w = 1, h = 1 WHERE id = ?", (rows[1][0],))   # autre cadrage
    for k, (_, aid) in enumerate(rows):
        db.execute("UPDATE asset SET make = 'T', model = 'T', lat = NULL, lon = NULL, taken_at = ? WHERE asset_id = ?",
                   (f"2031-01-01T10:00:{k:02d}.000Z", aid))
    db.commit()
    page.goto(page.url.split("#")[0] + "#photos?filter=all")
    page.wait_for_selector("#pgrid .tile")
    i = page.evaluate(f"P.assets.findIndex(a => a.asset_id === {rows[0][1]!r})")
    assert i >= 0
    page.evaluate(f"openViewer(P.assets, {i})")
    page.wait_for_selector("#viewer.on .cand")
    page.wait_for_function("!$('#photo').src.includes('size=thumbnail') && $('#photo').complete && $('#photo').naturalWidth")   # crop of the preview
    page.click(".cand >> nth=0")
    page.wait_for_selector("#cmp-sn")
    assert page.inner_text("#cmp-sn") == "1/2"
    src = page.get_attribute("#cmp-mine img", "src")
    page.keyboard.press("ArrowDown")
    page.wait_for_function("s => document.querySelector('#cmp-mine img').src !== s", arg=src)
    assert page.inner_text("#cmp-sn") == "2/2"
    other = page.get_attribute("#cmp-mine img", "src")
    box = page.locator("#cmp-mine").bounding_box()              # zoom works on the new photo
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, -300)
    page.wait_for_selector("#cmp-mine.zoomed")
    page.click("#cmp-snext")                                     # back to the first one: starting photo
    page.wait_for_function("s => document.querySelector('#cmp-mine img').src !== s", arg=other)
    assert page.inner_text("#cmp-sn") == "1/2" and page.get_attribute("#cmp-mine img", "src") == src
    page.keyboard.press("ArrowDown")
    page.wait_for_function("document.querySelector('#cmp-sn').textContent === '2/2'")
    page.click("#compare [data-pick] >> nth=0")
    db2 = sqlite3.connect(dev_app[0].db_path)
    for _ in range(50):
        if db2.execute("SELECT status FROM detection WHERE id = ?", (rows[0][0],)).fetchone()[0] == "confirmed":
            break
        page.wait_for_timeout(100)
    assert db2.execute("SELECT status FROM detection WHERE id = ?", (rows[0][0],)).fetchone()[0] == "confirmed"
    assert db2.execute("SELECT status FROM detection WHERE id = ?", (rows[1][0],)).fetchone()[0] == "pending"
    assert not page.errors, page.errors


def test_compare_shows_location_and_sets_it(page, monkeypatch):
    """Comparison: place of the photo shown; without GPS, a button to enter it, then the comparison reopened up to date."""
    monkeypatch.setattr("taxonero.refphotos.photos", lambda tx, names, synonyms=None: {"taxon": None, "photos": []})
    page.goto(page.url.split("#")[0] + "#photos")
    page.click("#pfilters [data-f=all]")
    page.wait_for_selector("#pfilters [data-f=all].on")
    page.wait_for_selector("#pgrid .tile")
    find = "P.assets.findIndex(a => {} && a.kind !== 'VIDEO' && a.detections?.some(d => d.candidates?.some(c => c.gbif_key)))"
    gps = page.evaluate(find.format("a.lat != null && !a.geo_user"))
    if gps >= 0:
        page.evaluate(f"openViewer(P.assets, {gps})")
        page.wait_for_selector("#viewer.on .cand")
        page.click(".cand >> nth=0")
        page.wait_for_selector("#compare.on")
        assert "📍" in page.inner_text("#compare .cmploc") and not page.locator("#cmp-loc").count()
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        page.wait_for_selector("#viewer:not(.on)", state="attached")
    none = page.evaluate(find.format("a.lat == null"))
    if none < 0:
        pytest.skip("no photo without GPS with candidates in the dev database")
    page.evaluate(f"openViewer(P.assets, {none})")
    page.wait_for_selector("#viewer.on .cand")
    page.click(".cand >> nth=0")
    page.wait_for_selector("#compare.on #cmp-loc")
    page.click("#cmp-loc")
    page.wait_for_selector("#locpick.on #lpmap.leaflet-container")
    page.keyboard.press("Escape")                          # cancelling the map does not close the comparison
    page.wait_for_selector("#locpick:not(.on)", state="attached")
    assert page.is_visible("#compare")
    page.click("#cmp-loc")
    page.wait_for_selector("#locpick.on #lpmap.leaflet-container")
    bb = page.locator("#lpmap").bounding_box()
    page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
    page.click("#locpick [data-a=save]")
    page.wait_for_function("cur().geo_user === 1 && document.querySelector('#compare .cmploc')?.textContent.includes(',')")
    assert page.is_visible("#compare") and page.is_visible("#cmp-mine img")


def test_photo_without_gps_has_no_local_facts(page, monkeypatch):
    """Viewer, photo without GPS: no season, presence or status of a region (that of the other photos of the species
    read as where this one was taken), a note instead."""
    from taxonero import facts
    asked = []
    monkeypatch.setattr(facts, "facts", lambda tx, key, taxon, lat=None, lon=None: asked.append((lat, lon)) or (
        {"months": [1] * 12, "near": 19, "region": 18743, "presence": "green", "status": "introduced", "country": "FR"}
        if lat is not None else {"traits": [{"id": "length", "value": 1.3, "unit": "meter"}]}))   # no GBIF in a test
    # Other photos of the species taken in France: what the viewer used to show for this one.
    monkeypatch.setattr(facts, "regions", lambda tx, db, key, limit=60: [{"country": "FR", "lat": 44.0, "lon": 3.0, "n": 2}])
    page.goto(page.url.split("#")[0] + "#photos?filter=user")          # validated: a species, so its facts
    page.wait_for_selector("#pfilters [data-f=user].on")
    page.wait_for_function("P.done === P.seq")
    i = page.evaluate("P.assets.findIndex(a => a.lat == null && a.kind !== 'VIDEO')")
    if i < 0:
        pytest.skip("no confirmed photo without GPS in the dev database")
    page.evaluate(f"openViewer(P.assets, {i})")
    page.wait_for_selector("#vi-facts .ftraits")
    assert page.locator("#vi-facts .fnote").count() == 1
    assert page.locator("#vi-facts .fline, #vi-facts .fseason").count() == 0
    assert asked and all(x == (None, None) for x in asked)
    assert not page.errors, page.errors


def test_manual_location(page):
    """Photo without GPS: place entered on the map in the viewer, then the same place in bulk on a selection."""
    page.goto(page.url.split("#")[0] + "#photos")
    page.click("#pfilters [data-f=all]")
    page.wait_for_selector("#pfilters [data-f=all].on")
    page.wait_for_selector("#pgrid .tile")
    i = page.evaluate("P.assets.findIndex(a => a.lat == null && a.kind !== 'VIDEO')")
    if i < 0:
        pytest.skip("no photo without GPS in the dev database")
    page.evaluate(f"openViewer(P.assets, {i})")
    page.wait_for_selector("#b-loc")
    page.click("#b-loc")
    page.wait_for_selector("#locpick.on #lpmap.leaflet-container")
    bb = page.locator("#lpmap").bounding_box()
    page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
    page.click("#locpick [data-a=save]")
    page.wait_for_function("cur().geo_user === 1 && cur().lat != null")
    assert "📍" in page.locator("#vi-body .locline").inner_text()
    page.keyboard.press("Escape")
    page.wait_for_selector("#viewer:not(.on)", state="attached")
    # in bulk: two photos without GPS, "same place as last time"
    page.click("#pfilters [data-f=all]")
    page.wait_for_function("P.done === P.seq")   # tiles of the reloaded list, not the old ones
    nogps = page.evaluate("P.assets.map((a, k) => a.lat == null && a.kind !== 'VIDEO' ? k : -1).filter(k => k >= 0).slice(0, 2)")
    for n, k in enumerate(nogps):
        tile = page.locator(f"#pgrid .tile[data-i='{k}']")
        tile.hover()
        tile.locator(".tick").click() if not n else tile.click()
    page.click("#selbar .selmore summary")                 # menu « Plus »
    page.click("#selbar [data-b=loc]")
    page.click("#locpick [data-a=last]")
    page.wait_for_function("document.querySelector('#toast').textContent.includes('📍') || document.querySelector('#toast').textContent.length > 0")
    n = page.evaluate("fetch('/api/photos?filter=all&limit=500').then(r => r.json()).then(l => l.filter(a => a.geo_user === 1).length)")
    assert n >= len(nogps)
    assert not page.errors, page.errors


# -- corrections de l'audit -----------------------------------------------------

def _photo_viewer(page):
    """Viewer opened on a photo awaiting review."""
    page.goto(page.url.split("#")[0] + "#photos?filter=all")
    page.wait_for_function("STATE.view === 'photos' && !P.embedded && P.filter === 'all' && P.done === P.seq")
    page.wait_for_selector("#pgrid .tile")
    i = page.evaluate("P.assets.findIndex(a => a.kind !== 'VIDEO' && a.detections.some(d => d.status === 'pending'))")
    if i < 0:
        pytest.skip("no detection awaiting review in the dev database")
    page.evaluate(f"openViewer(P.assets, {i})")
    page.wait_for_selector("#viewer.on #b-ok")
    return i


def test_csp_allows_every_page(browser, base_url):
    """Without bypass_csp: no page triggers a violation of the security policy."""
    ctx = browser.new_context(locale="fr-FR")
    pg = ctx.new_page()
    pg.add_init_script("window.__csp = []; document.addEventListener('securitypolicyviolation', e => window.__csp.push([e.violatedDirective, e.blockedURI]))")
    for view in ("photos", "species", "stats", "settings", "identify"):
        pg.goto(f"{base_url}#{view}")
        pg.wait_for_timeout(800)
        assert pg.evaluate("window.__csp") == [], view
    ctx.close()


def test_enter_on_focused_button_only_activates_it(page):
    _photo_viewer(page)
    det = page.evaluate("curDet().id")
    before = page.evaluate("V.info")
    page.focus("#v-info")
    page.keyboard.press("Enter")
    page.wait_for_timeout(400)
    assert page.evaluate("V.info") != before
    assert page.evaluate(f"cur().detections.find(d => d.id === {det}).status") == "pending"


def test_mouse_click_keeps_enter_for_review(page):
    """After a mouse click on a toolbar button, Enter still confirms the detection."""
    _photo_viewer(page)
    page.click("#v-info")
    assert page.evaluate("document.activeElement.id") != "v-info"


def test_tab_stays_in_viewer_and_reaches_controls(page):
    _photo_viewer(page)
    assert page.get_attribute("#viewer", "role") == "dialog"
    seen = set()
    for _ in range(60):
        page.keyboard.press("Tab")
        assert page.evaluate("!!document.activeElement.closest('#viewer')")
        seen.add(page.evaluate("document.activeElement.id || document.activeElement.tagName"))
    assert "v-close" in seen and "v-info" in seen and "b-ok" in seen


def test_undo_survives_closing_the_viewer(page):
    """A single undo history for the session: U still undoes after the viewer is closed."""
    _photo_viewer(page)
    aid, det = page.evaluate("[cur().asset_id, curDet().id]")
    page.click("#b-no")
    page.wait_for_function(f"cur().detections.find(d => d.id === {det}).status === 'rejected' || P.assets.some(a => a.detections.find(d => d.id === {det})?.status === 'rejected')")
    page.keyboard.press("Escape")
    page.wait_for_selector("#viewer:not(.on)", state="attached")
    page.wait_for_selector("#b-undo:not([hidden])")
    page.click("#b-undo")
    page.wait_for_function(f"fetch('/api/assets/{aid}').then(r => r.json()).then(a => a.detections.find(d => d.id === {det}).status === 'pending')")
    assert not page.errors, page.errors


def test_taxon_picker_available_without_candidates(page):
    i = _photo_viewer(page)
    page.evaluate(f"(() => {{ P.assets[{i}].detections.forEach(d => d.candidates = []); drawInfo(); }})()")
    page.click("#b-taxon")
    assert page.is_visible("#taxpick #tp-q")
    page.click("#taxpick .actions .btn")


def test_taxon_picker_below_the_candidates(page):
    """None of the candidates fits: the search is offered right under them, as well as by the button."""
    _photo_viewer(page)
    page.wait_for_selector("#vinfo .cand")
    page.locator("#b-taxon2").scroll_into_view_if_needed()
    page.click("#b-taxon2")
    assert page.is_visible("#taxpick #tp-q")
    page.click("#taxpick .actions .btn")
    assert not page.errors, page.errors


# -- navigation ------------------------------------------------------------------

def _back_label(page):
    return page.locator("#b-back-l").inner_text() if page.viewport_size["width"] > 850 else None


def test_back_button_follows_the_route(page):
    """The Back button goes back to where you came from (not to a fixed page) and names its destination."""
    root = page.url.split("#")[0]
    page.goto(root + "#stats")
    page.wait_for_selector('#stats .hbar[data-href^="species/"]')
    assert page.is_visible("#b-back")
    page.click('#stats .hbar[data-href^="species/"]')
    page.wait_for_selector("#sppage .sphero")
    assert _back_label(page) in (None, "Statistiques")
    page.click("#b-back")
    page.wait_for_function("location.hash === '#stats'")
    page.goto(root + "#family/Canidae")
    page.wait_for_selector("#fapage .sptile")
    page.click("#fapage .sptile")
    page.wait_for_selector("#sppage .sphero")
    page.click("#b-back")
    page.wait_for_function("location.hash === '#family/Canidae'")
    assert not page.errors, page.errors


def test_back_without_history_goes_to_parent(browser, base_url):
    ctx = browser.new_context(locale="fr-FR", bypass_csp=True)
    pg = ctx.new_page()
    pg.goto(base_url + "#family/Canidae")
    pg.wait_for_selector("#fapage .sptile")
    pg.click("#b-back")
    pg.wait_for_function("location.hash.startsWith('#order/')")
    ctx.close()


def test_viewer_is_in_the_address(page):
    root = page.url.split("#")[0]
    page.goto(root + "#stats")
    page.wait_for_selector("#stats .kpi")
    page.goto(root + "#photos?filter=all")
    page.wait_for_selector("#pgrid .tile")
    page.click("#pgrid .tile >> nth=3")
    page.wait_for_selector("#viewer.on")
    page.wait_for_function("location.hash.includes('photo=')")
    photo = page.evaluate("cur().asset_id")
    page.keyboard.press("ArrowRight")
    page.wait_for_function(f"!location.hash.includes('{photo}')")
    after = page.evaluate("cur().asset_id")
    page.reload()                                        # F5: same photo reopened
    page.wait_for_selector("#viewer.on")
    assert page.evaluate("cur().asset_id") == after
    page.go_back()                                       # back closes the viewer, without leaving the page
    page.wait_for_selector("#viewer:not(.on)", state="attached")
    assert "#photos" in page.url
    assert not page.errors, page.errors


def test_viewer_closes_just_after_the_page_is_loaded(page):
    """During the first 250 ms of a page, Annotorious merges a change into an undo history still empty, and fails: the
    viewer stayed open. The clock of the page is held there."""
    page.add_init_script("performance.now = () => 200;")
    page.goto(page.url.split("#")[0] + "#photos?filter=all")
    page.reload()                                        # the script above only runs on a new document
    page.wait_for_selector("#pgrid .tile")
    first, second = page.evaluate("P.assets.map((a, i) => a.kind !== 'VIDEO' && a.detections.length ? i : -1).filter(i => i >= 0).slice(0, 2)")
    boxes = "[...document.querySelectorAll('.a9s-annotation')].length"
    drawn = f"$('#photo').complete && $('#photo').naturalWidth && {boxes} === cur().detections.length"
    page.evaluate(f"openViewer(P.assets, {first})")
    page.wait_for_function(drawn)
    page.wait_for_function("location.hash.includes('photo=')")
    page.go_back()
    page.wait_for_selector("#viewer:not(.on)", state="attached")
    assert not page.evaluate("V.open")
    assert page.evaluate(boxes) == 0 and page.evaluate("anno.getAnnotations().length") == 0
    page.evaluate(f"openViewer(P.assets, {second})")
    page.wait_for_function(drawn)
    assert page.evaluate("anno.getAnnotations().map(a => a.id).sort().join() === cur().detections.map(d => String(d.id)).sort().join()")
    assert not page.errors, page.errors


def test_filter_and_scroll_restored_on_return(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1440, "height": 500}, locale="fr-FR", bypass_csp=True)
    pg = ctx.new_page()
    pg.goto(base_url + "#photos?filter=all")
    pg.wait_for_selector("#pgrid .tile")
    pg.click("#pfilters [data-f=auto]")
    pg.wait_for_function("location.hash.includes('filter=auto')")
    pg.wait_for_selector("#pgrid .tile")
    pg.evaluate("window.scrollTo(0, 400)")
    pg.wait_for_timeout(200)
    y = pg.evaluate("scrollY")
    pg.click(".nav a[data-v=species]")
    pg.wait_for_selector(".sptile")
    pg.click("#b-back")
    pg.wait_for_function(f"location.hash.includes('filter=auto') && P.filter === 'auto' && Math.abs(scrollY - {y}) < 5")
    ctx.close()


SLOW_REVIEW = """() => { const real = window.fetch; window.saved = 0;
    window.fetch = async (u, o) => { if (!/^\\/api\\/detections\\/\\d+\\/reject$/.test(u)) return real(u, o);
      await new Promise(ok => setTimeout(ok, 1500)); const r = await real(u, o); window.saved++; return r; }; }"""


@pytest.mark.parametrize("reopened", [False, True], ids=["closed", "reopened"])
def test_species_page_refreshed_when_the_viewer_closes_before_the_answer(page, reopened):
    """Photo rejected, viewer closed at once, answer 1.5 s later: the grid and the total follow, also when another photo
    has been opened in the meantime."""
    page.goto(page.url.split("#")[0] + "#species/5219243")
    page.wait_for_selector("#sppage #pgrid .tile")
    total, first = page.evaluate("[P.counts.all, P.assets[0].asset_id]")
    page.evaluate(SLOW_REVIEW)
    page.locator("#sppage #pgrid .tile").nth(0).click()
    page.click("#viewer.on #b-no")
    page.click("#v-close")
    page.wait_for_selector("#viewer:not(.on)", state="attached")
    assert page.evaluate("saved") == 0                       # closed before the answer
    if reopened:
        page.locator("#sppage #pgrid .tile").nth(1).click()
        page.wait_for_selector("#viewer.on")
        page.wait_for_function("saved && !reviewing")
        assert page.evaluate("V.open")                       # not closed by the end of the save
        page.click("#v-close")
    page.wait_for_function(f"P.counts.all === {total - 1}")
    assert not page.evaluate("id => P.assets.some(a => a.asset_id === id)", first)
    assert not page.errors, page.errors


def test_species_page_has_common_grid_and_refreshes(page):
    """Species page: same grid (selection); a rejected photo leaves it and the figures follow."""
    page.goto(page.url.split("#")[0] + "#species/5219243")
    page.wait_for_selector("#sppage #pgrid .tile")
    n = page.locator("#sppage #pgrid .tile").count()
    total = page.evaluate("P.counts.all")
    page.locator("#sppage #pgrid .tile").nth(0).click(modifiers=["Control"])
    assert page.evaluate("selCount()") >= 1 and page.is_visible("#selbar")
    page.click("#selbar [data-b=none]")
    page.locator("#sppage #pgrid .tile").nth(0).click()
    page.wait_for_selector("#viewer.on #b-no")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/reject")):
        page.click("#b-no")
    page.click("#v-close")
    page.wait_for_function(f"P.counts.all === {total - 1}")
    assert page.evaluate("P.scope.taxon") == 5219243 and n >= 1
    assert not page.errors, page.errors


@pytest.mark.parametrize("hash_", ["family/Nexistepas", "species/999999999", "species/abc"])
def test_bad_addresses_show_a_message(page, hash_):
    page.goto(page.url.split("#")[0] + "#" + hash_)
    page.wait_for_function("!/Chargement/.test(document.querySelector('.view.on').innerText)")
    text = page.inner_text(".view.on")
    assert "Aucun" in text or "Aucune" in text, text
    assert not page.is_disabled("#b-back")


def test_bad_iucn_filter_is_ignored(page):
    page.goto(page.url.split("#")[0] + "#species?iucn=bogus")
    page.wait_for_selector(".sptile")
    assert not page.errors, page.errors


def test_backspace_does_not_delete(page):
    _photo_viewer(page)
    before = page.evaluate("cur().detections.length")
    page.keyboard.press("Backspace")
    page.wait_for_timeout(300)
    assert page.evaluate("cur().detections.length") == before


def test_end_of_queue_says_so(page):
    page.goto(page.url.split("#")[0] + "#photos?filter=pending")
    page.wait_for_selector("#pgrid .tile")
    page.click("#pgrid .tile >> nth=-1")
    page.wait_for_selector("#viewer.on #b-ok")
    page.evaluate("V.i = V.list.length - 1; P.more = false; V.sel = firstPending(cur()); cur().detections.forEach(d => d.status = 'confirmed'); queueEnd()")
    assert page.is_visible("#vdone")


def test_stats_kpi_matches_the_list_it_opens(page):
    page.goto(page.url.split("#")[0] + "#stats")
    page.wait_for_selector(".kpis .kpi")
    kpi = int(page.inner_text(".kpis .kpi:nth-child(2) b"))
    page.click(".kpis .kpi:nth-child(2)")
    page.wait_for_function("P.filter === 'identified' && P.counts.identified !== undefined")
    assert page.evaluate("P.counts.identified") == kpi


def test_map_tiles_send_a_referer(page):
    """Without a Referer header, OpenStreetMap answers with an "Access blocked" tile."""
    seen = []
    page.route("**/*.tile.openstreetmap.org/**", lambda r: (seen.append(r.request.headers.get("referer")), r.abort()))
    page.goto(page.url.split("#")[0] + "#species/5219243")
    page.wait_for_selector("#spmap.leaflet-container")
    page.wait_for_timeout(800)
    assert seen and all(seen), seen


def test_failed_cycle_is_not_announced_as_success(page):
    page.route("**/api/sync/status", lambda r: r.fulfill(status=200, content_type="application/json",
        body='{"running": false, "error": "Immich injoignable", "last_run": {"at": 1, "scanned": 7, "analyzed": 3}}'))
    page.evaluate("pollSync(true)")
    page.wait_for_selector("#toast.on")
    text = page.inner_text("#toast")
    assert "Immich injoignable" in text and "7" not in text


@pytest.mark.parametrize("route,view", [("**/api/photos?*", "photos"), ("**/api/species", "species"),
                                        ("**/api/observations", "stats"), ("**/api/settings", "settings")])
def test_server_error_shows_message_and_retry(page, route, view):
    page.goto(page.url.split("#")[0] + "#identify")
    page.route(route, lambda r: r.fulfill(status=500, body="boom"))
    page.goto(page.url.split("#")[0] + f"#{view}")
    page.wait_for_selector(f"#v-{view} > .loaderr button")
    assert "boom" in page.inner_text(f"#v-{view} > .loaderr")
    page.unroute(route)
    page.click(f"#v-{view} > .loaderr button")
    page.wait_for_function(f"!document.querySelector('#v-{view} > .loaderr')")


def test_two_phase_progress_bars(page, dev_app):
    """Analysis in two phases at the same time: one bar for the AI part and one for the GBIF check, both active with
    their remaining time; once the AI part is over, only the check stays highlighted."""
    import os
    s, w = dev_app
    now = time.time()
    w.progress.update(running=True, step="analyze", done=40, total=100, scale=1, current="IMG_0001.jpg",
                      step_started=now - 60, active=["analyze", "geo"],
                      phases={"analyze": [40, 100, now - 60], "geo": [25, 130, now - 60]})
    try:
        page.evaluate("pollSync(false)")
        page.wait_for_selector("#syncline .phase.on", state="attached")   # phone: sidebar folded
        assert page.locator("#syncline .phase").count() == 2 and page.locator("#syncline .phase.on").count() == 2
        text = page.locator("#syncline").text_content()
        assert "Analyse IA 40/100" in text and "Vérification GBIF 25/130" in text and text.count("reste environ") == 2
        if os.environ.get("SHOT") and page.is_visible("#syncline"):
            page.locator("#syncline").screenshot(path=os.environ["SHOT"] + f"-{page.viewport_size['width']}.png")
        w.progress.update(step="geo", done=10, total=105, active=["geo"],
                          phases={"analyze": [100, 100, now - 60], "geo": [35, 130, now - 60]})
        page.evaluate("pollSync(false)")
        page.wait_for_function("document.querySelectorAll('#syncline .phase.on').length === 1 && "
                               "document.querySelector('#syncline .phase.on').textContent.includes('GBIF')")
        assert not page.errors, page.errors
        _no_overflow(page)
    finally:
        w.progress.update(running=False, step=None, phases=None, active=None, done=0, total=0)

def test_logo_and_tab_icon_load(page):
    """Logo in the top bar and browser tab icon (dev/make_icons.py): served, and drawn by the browser."""
    page.wait_for_function("document.querySelector('.logo img').complete")
    assert page.evaluate("document.querySelector('.logo img').naturalWidth") > 0
    for href in page.evaluate("[...document.querySelectorAll('link[rel~=icon], link[rel=apple-touch-icon]')].map(l => l.href)"):
        assert page.request.get(href).ok, href
    assert not page.errors, page.errors


def test_viewer_sex_and_stage_shown_and_set_by_hand(page, dev_app):
    """Viewer, confirmed animal: the sex and the life stage told by the models of its species are shown as
    suggestions, one click sets them by hand, and a second click on the same value hands it back to the model."""
    import sqlite3
    db = sqlite3.connect(dev_app[0].db_path)
    row = db.execute("SELECT d.id, d.asset_id FROM detection d JOIN asset a USING (asset_id) JOIN taxon t ON t.gbif_key = d.taxon_key "
                     "WHERE d.status = 'confirmed' AND a.missing_at IS NULL AND json_extract(t.data, '$.lineage.kingdom') = 'Animalia' "
                     "AND (SELECT count(*) FROM detection x WHERE x.asset_id = d.asset_id AND x.status != 'deleted') = 1 LIMIT 1").fetchone()
    if not row:
        pytest.skip("a confirmed animal alone on its photo is needed")
    db.execute("UPDATE detection SET sex = 'male', sex_auto = 'male', sex_score = 1.0, sex_by = 'auto', sex_key = taxon_key, "
               "stage = 'juvenile', stage_auto = 'juvenile', stage_score = 0.5, stage_by = 'auto', stage_key = taxon_key WHERE id = ?", (row[0],))
    db.commit()
    page.goto(page.url.split("#")[0] + f"#photos?filter=all&photo={row[1]}")
    page.wait_for_selector("#viewer.on .sexline")
    state = lambda: page.evaluate("[...document.querySelectorAll('#vinfo [data-trait=sex]')].filter(b => b.classList.contains('on')).map(b => b.dataset.value).join()")
    assert state() == "male" and page.locator(".sexline .sub").count() == 2          # suggestions of the models
    assert "99" in page.locator(".sexline .sub").first.inner_text() and "♂" in page.inner_text("#labels .vlbl.sel")   # how sure, and on the frame
    page.click("#vinfo [data-trait=sex][data-value=female]")
    page.wait_for_function("document.querySelector('#vinfo [data-trait=sex][data-value=female]')?.classList.contains('on')")
    assert state() == "female" and page.locator(".sexline .sub:not(.said)").count() == 1   # set by hand
    said = page.inner_text(".sexline .sub.said")                                     # what the model said stays shown, with how sure
    assert "♂" in said and "99" in said
    assert "♀" in page.inner_text("#labels .vlbl.sel")
    assert db.execute("SELECT sex, sex_by FROM detection WHERE id = ?", (row[0],)).fetchone() == ("female", "user")
    page.click("#vinfo [data-trait=sex][data-value=female]")
    page.wait_for_function("document.querySelector('#vinfo [data-trait=sex][data-value=male]')?.classList.contains('on')")
    assert page.locator(".sexline .sub:not(.said)").count() == 2 and page.locator(".sexline .said").count() == 0   # back to the model
    # Life stage: same line below, its own confidence, and the word on the frame.
    stage = lambda: page.evaluate("[...document.querySelectorAll('#vinfo [data-trait=stage].on')].map(b => b.dataset.value + ':' + b.textContent.trim()).join()")
    value, word = stage().split(":")
    assert value == "juvenile" and word in page.inner_text("#labels .vlbl.sel") and "96" in page.inner_text(".sexline:has([data-trait=stage]) .sub")
    page.click("#vinfo [data-trait=stage][data-value=adult]")
    page.wait_for_function("document.querySelector('#vinfo [data-trait=stage][data-value=adult]')?.classList.contains('on')")
    assert db.execute("SELECT stage, stage_by FROM detection WHERE id = ?", (row[0],)).fetchone() == ("adult", "user")
    assert stage().split(":")[1] in page.inner_text("#labels .vlbl.sel")
    # Model too unsure to propose: no value set, its leaning shown with how sure it is, nothing on the frame.
    db.execute("UPDATE detection SET sex = '', sex_auto = 'female', sex_score = 0.2, sex_by = 'auto' WHERE id = ?", (row[0],))
    db.commit()
    assert not page.errors, page.errors
    page.reload()
    page.wait_for_selector("#viewer.on .sexline .said")
    page.errors[:] = [e for e in page.errors if "NetworkError" not in e]   # request of the previous page cut by the reload
    said = page.locator(".sexline .said").first.inner_text()
    assert state() == "" and "♀" in said and "79" in said and "♀" not in page.inner_text("#labels .vlbl.sel")
    assert not page.errors, page.errors


def test_html_lang_follows_the_interface(browser, base_url):
    """<html lang> is the language displayed from the first byte (browser translation offer, screen readers):
    the browser's, then the one chosen in the interface, kept across a reload; a language with species names
    but no translated interface announces French, the language displayed."""
    ctx = browser.new_context(locale="en-US", bypass_csp=True)
    pg = ctx.new_page()
    served = []
    pg.on("response", lambda r: served.append(r.text()) if r.url == base_url else None)
    pg.goto(base_url)
    pg.wait_for_selector("#syncline, #server", state="attached")
    assert '<html lang="en">' in served[-1]
    assert pg.evaluate("document.documentElement.lang") == "en"
    pg.evaluate("saveNames({ names_follow_ui: false })")       # the names written to the photos stay out of it
    pg.evaluate("setLang('de')")                                # awaited: texts loaded, cookie written
    assert pg.evaluate("document.documentElement.lang") == "de"
    pg.reload()
    pg.wait_for_selector("#syncline, #server", state="attached")
    assert '<html lang="de">' in served[-1]                     # the choice, sent by cookie
    pg.evaluate("setLang('br')")                                # species names only in Breton
    assert pg.evaluate("[LANG, document.documentElement.lang]") == ["br", "fr"]
    pg.reload()
    pg.wait_for_selector("#syncline, #server", state="attached")
    assert '<html lang="fr">' in served[-1]
    ctx.close()


def _open_pending(page, i=0):
    """Viewer on the i-th photo to review; every answer of the server to /api/... can be held back (hold, release)."""
    page.goto(page.url.split("#")[0] + "#photos?filter=pending")
    page.wait_for_function("P.filter === 'pending' && P.done === P.seq && P.assets.length > 4")
    page.evaluate("""() => { const real = window.fetch; window.held = null; window.sent = [];
        window.fetch = async (u, o) => {
            if (o?.method && o.method !== 'GET') sent.push(`${o.method} ${u}`);
            const r = await real(u, o);
            if (window.hold && String(u).includes(window.hold)) { window.hold = null; await new Promise(ok => { window.held = ok; }); }
            return r; }; }""")
    page.evaluate(f"openViewer(P.assets, {i})")
    page.wait_for_function("$('#vi-body .cand, #vi-body #b-ok') && document.querySelectorAll('.a9s-annotation').length")


@pytest.mark.parametrize("key", ["Enter", "x", "Delete", "1"])
def test_held_key_reviews_one_photo_only(page, key):
    _open_pending(page)
    for _ in range(12):                                    # the system repeats the key while it is held
        page.keyboard.down(key)
        page.wait_for_timeout(60)
    page.keyboard.up(key)
    page.wait_for_timeout(600)
    writes = page.evaluate("sent.filter(x => x.includes('/api/detections/'))")
    assert len(writes) == 1, writes
    assert not page.errors, page.errors


def test_held_enter_on_a_button_and_held_undo(page):
    _open_pending(page)
    page.focus("#b-ok")
    for _ in range(12):
        page.keyboard.down("Enter")
        page.wait_for_timeout(60)
    page.keyboard.up("Enter")
    page.wait_for_timeout(600)
    assert len(page.evaluate("sent.filter(x => x.includes('/confirm'))")) == 1
    page.evaluate("(async () => { V.i = 2; V.sel = firstPending(cur()); drawViewer(); await act('confirm'); V.i = 3; V.sel = firstPending(cur()); await act('confirm'); })()")
    n = page.evaluate("UNDO.length")
    for _ in range(6):
        page.keyboard.down("u")
        page.wait_for_timeout(60)
    page.keyboard.up("u")
    page.wait_for_timeout(400)
    assert n >= 3 and page.evaluate("UNDO.length") == n - 1
    # Arrows go on repeating: browsing with the key held.
    page.evaluate("V.i = 0; V.sel = 0; drawViewer()")
    for _ in range(3):
        page.keyboard.down("ArrowRight")
    page.keyboard.up("ArrowRight")
    assert page.evaluate("V.i") == 3
    assert not page.errors, page.errors


def test_second_review_waits_for_the_first(page):
    """Two confirmations or a deletion while the first request is on its way: only one is sent."""
    _open_pending(page)
    page.evaluate("window.hold = '/confirm'; act('confirm'); act('confirm'); act('reject'); deleteDet()")
    page.wait_for_function("!!window.held")
    assert page.evaluate("sent.filter(x => x.includes('/api/detections/')).length") == 1
    page.evaluate("held()")
    page.wait_for_function("cur().detections[0].status === 'confirmed' || V.i === 1")
    assert page.evaluate("sent.filter(x => x.includes('/api/detections/')).length") == 1
    assert not page.errors, page.errors


def test_two_quick_clicks_on_confirm(page):
    """Slow answer: the second click sends nothing, and there is a single thing to undo."""
    _open_pending(page)
    undo = page.evaluate("UNDO.length")
    page.evaluate("window.hold = '/confirm'")
    page.dblclick("#b-ok")
    page.wait_for_function("!!window.held")
    page.wait_for_timeout(300)
    writes = "sent.filter(x => x.includes('/api/detections/')).length"
    assert page.evaluate(writes) == 1 and page.evaluate("UNDO.length") == undo   # nothing to undo before the answer
    page.evaluate("held()")
    page.wait_for_function(f"UNDO.length > {undo}")
    page.wait_for_timeout(300)
    assert page.evaluate(writes) == 1 and page.evaluate("UNDO.length") == undo + 1
    assert not page.errors, page.errors


def test_two_quick_clicks_on_the_series_button(page):
    """Same thing for the button that confirms the whole series."""
    _open_pending(page)
    page.route("**/series?*", lambda r: r.fulfill(json={"assets": ["a", "b"], "matches": ["b"]}))
    page.route("**/series/confirm", lambda r: r.fulfill(json={"changed": []}))
    page.evaluate("""() => { if (!$('#series')) $('#vi-body').insertAdjacentHTML('beforeend', '<div id="series"></div>');
        SERIES.clear(); return loadSeries(curDet()); }""")
    page.wait_for_selector("#b-series")
    undo = page.evaluate("UNDO.length")
    page.evaluate("window.hold = '/series/confirm'")
    page.dblclick("#b-series")
    page.wait_for_function("!!window.held")
    page.wait_for_timeout(300)
    assert page.evaluate("sent.filter(x => x.includes('/series/confirm')).length") == 1
    page.evaluate("held()")
    page.wait_for_function(f"UNDO.length > {undo}")
    page.wait_for_timeout(300)
    assert page.evaluate("UNDO.length") == undo + 1 and not page.errors, page.errors


# (what is started on photo A, request held back)
LATE = {
    "refresh": ("act('confirm')", "/api/assets/"),
    "confirm": ("act('confirm')", "/confirm"),
    "delete": ("deleteDet()", "/api/detections/"),
    "rescan": ("rescan()", "/api/assets/"),
    "trait": ("setTrait(curDet(), 'sex', 'male')", "/trait/"),
    "box": ("commitEdit({ id: curDet().id, before: { x: 0, y: 0, w: .01, h: .01 } })", "/box"),
    "create": ("createBox({ target: { selector: { geometry: "
               "{ x: 10, y: 10, w: natural()[0] * .2, h: natural()[1] * .2 } } } })", "/boxes"),
}


@pytest.mark.parametrize("what", LATE)
def test_late_answer_of_a_photo_does_not_replace_the_next_one(page, what):
    """Photo A acted upon, B shown before the answer: B stays B, A is updated in the list, and undo targets A."""
    action, held = LATE[what]
    _open_pending(page)
    if what == "refresh":   # the review itself has gone through, the photo is being read again
        page.evaluate("P.filter = 'all'")
    a, b = page.evaluate("[V.list[0].asset_id, V.list[1].asset_id]")
    page.evaluate(f"window.hold = {held!r}; window.running = Promise.resolve((() => {{ return {action} }})()); null")
    page.wait_for_function("!!window.held")
    page.evaluate("go(1)")
    page.wait_for_function("V.i === 1")
    last = page.evaluate("cur().detections.length - 1")
    page.evaluate(f"V.sel = {last}; drawBoxes(); drawInfo()")
    page.evaluate("held(); running.then(() => new Promise(r => setTimeout(r, 700)))")
    ids = page.evaluate("V.list.map(x => x.asset_id)")
    assert ids[0] == a and ids[1] == b and len(set(ids)) == len(ids)
    assert page.evaluate("[V.i, V.sel]") == [1, last]      # not moved on to another photo or subject
    dets = page.evaluate("fetch(`/api/assets/${V.list[1].asset_id}`).then(r => r.json()).then(x => x.detections.map(d => d.id))")
    assert page.evaluate("cur().detections.map(d => d.id)") == dets
    fresh = page.evaluate("fetch(`/api/assets/${V.list[0].asset_id}`).then(r => r.json()).then(x => x.detections.map(d => [d.id, d.status, d.sex]))")
    assert page.evaluate("V.list[0].detections.map(d => [d.id, d.status, d.sex])") == fresh
    if what not in ("rescan", "trait"):
        assert page.evaluate("UNDO.at(-1).asset") == a
    assert not page.errors, page.errors


SEARCH = """() => { window.asked = []; window.gates = {}; const real = window.fetch;
    const hit = (k, n) => ({ gbif_key: k, name: n, rank: 'species', common: '' });
    const found = { par: [hit(1, 'Parus major'), hit(2, 'Parus minor'), hit(3, 'Parus ater')], paru: [hit(9, 'Late one')], '熊': [hit(5, 'Ursus')], zzz: [] };
    window.fetch = async (u, o) => { const q = String(u).startsWith('/api/taxa/search') && new URLSearchParams(u.split('?')[1]).get('q');
      if (!q) return real(u, o);
      asked.push(q); if (gates[q]) await gates[q];
      return q === 'boom' ? new Response(JSON.stringify({ detail: 'GBIF down' }), { status: 502 }) : new Response(JSON.stringify(found[q] || [hit(7, q)])); };
    window.picked = undefined; pickTaxon('Title').then(x => { window.picked = x; }); }"""


def test_taxon_picker_keyboard(page):
    page.evaluate(SEARCH)
    # Answer held back: on a slow machine, the results could be there before Enter, which would then choose the first one.
    page.evaluate("gates.par = new Promise(ok => { window.open_par = ok; }); null")
    page.fill("#tp-q", "par")
    page.keyboard.press("Enter")                           # nothing shown yet: searched, neither closed nor chosen blindly
    page.wait_for_function("asked.includes('par')")
    page.evaluate("open_par()")
    page.wait_for_selector("#tp-res [data-key='1']")
    assert page.evaluate("$('#taxpick').open && picked === undefined")
    page.keyboard.press("ArrowDown"); page.keyboard.press("ArrowDown"); page.keyboard.press("ArrowDown"); page.keyboard.press("ArrowUp")
    page.keyboard.press("Enter")
    page.wait_for_function("window.picked")
    assert page.evaluate("picked.gbif_key") == 2
    page.evaluate(SEARCH)
    page.fill("#tp-q", "par")
    page.wait_for_selector("#tp-res [data-key='1']")
    page.keyboard.press("Enter")                           # no choice made: the first one
    page.wait_for_function("window.picked && picked.gbif_key === 1 && !$('#taxpick').open")
    assert not page.errors, page.errors


def test_taxon_picker_messages_order_and_one_character(page):
    page.evaluate(SEARCH)
    page.fill("#tp-q", "熊")
    page.wait_for_selector("#tp-res [data-key='5']")
    page.fill("#tp-q", "zz")
    page.wait_for_function("!$('#tp-res').textContent.trim()")
    page.fill("#tp-q", "zzz")
    page.wait_for_function("$('#tp-res').textContent.includes(t('search.none'))")
    page.fill("#tp-q", "boom")
    page.wait_for_selector("#tp-res [role=alert]")
    assert "GBIF down" in page.inner_text("#tp-res")
    # Answer of an older text arriving last: ignored.
    page.evaluate("gates.paru = new Promise(ok => { window.open_paru = ok; }); null")
    page.fill("#tp-q", "paru")
    page.wait_for_function("asked.includes('paru')")
    page.fill("#tp-q", "par")
    page.wait_for_selector("#tp-res [data-key='1']")
    page.evaluate("open_paru()")
    page.wait_for_timeout(300)
    assert page.locator("#tp-res [data-key='9']").count() == 0 and page.locator("#tp-res [data-key='1']").count() == 1
    page.click("#taxpick .actions button")
    page.wait_for_function("window.picked === null")
    assert not page.errors, page.errors


def _settings(page, tab="source"):
    page.goto(page.url.split("#")[0] + "#settings")
    page.wait_for_selector("#settab-general")
    page.click(f"#settab-{tab}")


def test_photos_gone_at_once_shown_in_the_settings(page):
    _settings(page)
    assert page.locator(".gonecard").count() == 0
    sent = []
    page.route("**/api/sources/gone", lambda r: (sent.append(r.request.post_data_json), r.fulfill(json={"ok": True})))
    page.evaluate("STATE.status.gone = [{ id: 's1', label: 'NAS <b>', n: 25, of: 40 }]; renderSettings()")
    text = page.inner_text(".gonecard")
    assert "NAS <b>" in text and "25" in text and "40" in text
    page.click(".gonecard [data-gone]")
    page.wait_for_function("$('.gonecard button').disabled")
    assert sent == [{"id": "s1"}] and not page.errors, page.errors


@pytest.mark.parametrize("deleted", [30, 40], ids=["most", "all"])
def test_mass_deletion_confirmed_by_the_user(browser, tmp_path, deleted):
    """Real folder, files really deleted: nothing is hidden, the settings ask, and the answer hides them."""
    from PIL import Image
    from taxonero.config import Settings
    from taxonero.worker import Worker
    photos = tmp_path / "photos"
    photos.mkdir()
    for i in range(40):
        Image.new("RGB", (32, 24)).save(photos / f"{i:02}.jpg")
    s = Settings(data_dir=tmp_path / "data", gbif_local=False, dashboard_no_auth=True, source="local", photos_dir=photos)
    w = Worker(s, analyzer=object())
    w.check(), w.scan()
    for i in range(deleted):
        (photos / f"{i:02}.jpg").unlink()
    w.reconcile(force=True)
    with _served(s, w) as url:
        ctx = browser.new_context(locale="fr-FR", bypass_csp=True)
        page = ctx.new_page()
        shown = """() => fetch('/api/photos?filter=all').then(r => r.json()).then(d => (d.assets || d.photos || d).length)"""
        page.goto(url + "#settings")
        page.wait_for_selector("#settab-source")
        page.click("#settab-source")
        page.wait_for_selector(".gonecard")
        assert f"{deleted} photos sur 40" in page.inner_text(".gonecard") and page.evaluate(shown) == 40
        page.click(".gonecard [data-gone]")
        page.wait_for_function("$('.gonecard button').disabled")
        page.wait_for_timeout(300)
        w.reconcile()                                      # next cycle, without forcing it
        assert page.evaluate(shown) == 40 - deleted
        page.reload()
        page.wait_for_selector("#settab-source")
        page.click("#settab-source")
        assert page.locator(".gonecard").count() == 0
        ctx.close()
    w.client.close()


def test_removing_an_immich_account_advises_to_change_its_key(page):
    _settings(page)
    page.evaluate("""() => { window.asked = []; window.confirm = m => { asked.push(m); return false; };
        const x = { label: 'B', photos: 1, errors: [], warnings: [], writable: true };
        SRC.extra = [{ ...x, id: 's1', type: 'immich', url: 'http://b' }, { ...x, id: 's2', type: 'local', path: '/p' }]; renderSettings(); }""")
    page.click("[data-xremove=s1]")
    page.click("[data-xremove=s2]")
    asked = page.evaluate("asked")
    assert page.evaluate("t('xsrc.key_btn')") in asked[0] and len(asked[0]) > len(asked[1]) and not page.errors, page.errors


# -- readability and accessibility -------------------------------------------------

def _go(page, hash_):
    page.goto(page.url.split("#")[0] + hash_)


COARSE = """() => { let n = 0; for (const s of document.styleSheets) for (const r of [...s.cssRules])
    if (r.conditionText?.includes('pointer: coarse') && !matchMedia(r.conditionText).matches) {
      const el = document.createElement('style'); el.textContent = [...r.cssRules].map(x => x.cssText).join(' '); document.head.append(el); n++; }
    return n; }"""


FIGURES = """() => $$('.spkpis > div').map(d => { const text = document.createRange(); text.selectNode(d.querySelector('span').firstChild);
    return { top: d.getBoundingClientRect().top, figure: d.querySelector('b').getBoundingClientRect().bottom, label: text.getBoundingClientRect().top }; })"""


@pytest.mark.parametrize("dated", [True, False], ids=["dated", "undated"])
def test_species_figures_and_ranks_on_a_touch_screen(page, dated):
    if not dated:   # first observation: a dash, without a link
        def undated(route):
            r = route.fetch()
            body = r.json()
            for a in body["assets"]:
                a["taken_at"] = None
            route.fulfill(response=r, json=body)
        page.route("**/api/species/5219243*", undated)
    _go(page, "#species/5219243")
    page.wait_for_selector(".spkpis b")
    assert ("—" in page.inner_text(".spkpis")) is not dated
    page.evaluate(COARSE)
    figures = page.evaluate(FIGURES)
    # the text of the label: Chromium counts the touch area of its links in the size of the label itself
    assert all(f["figure"] <= f["label"] + 1 for f in figures), figures            # figure above its label
    for row in {f["top"] for f in figures}:                                        # and level with the others of its row
        level = [f["figure"] for f in figures if f["top"] == row]
        assert max(level) - min(level) < 1, figures
    got = page.evaluate("""() => ({
        crumbs: $$('.crumbs .sep').map(s => { const m = r => (r.top + r.bottom) / 2, a = s.previousElementSibling.getBoundingClientRect(), b = s.getBoundingClientRect();
          return b.left >= a.right - 1 && b.top < a.bottom ? Math.abs(m(a) - m(b)) : 0; }),
        heights: $$('.crumbs a, .spkpis a').map(a => a.getBoundingClientRect().height) })""")
    assert max(got["crumbs"]) < 3, got["crumbs"]
    assert min(got["heights"]) >= 40, got["heights"]


CONTRAST = """el => { const cv = document.createElement('canvas'); cv.width = cv.height = 1; const cx = cv.getContext('2d', { willReadFrequently: true });
    const chain = []; for (let e = el; e; e = e.parentElement) chain.unshift(getComputedStyle(e).backgroundColor);
    cx.fillStyle = '#fff'; cx.fillRect(0, 0, 1, 1); chain.forEach(c => { cx.fillStyle = c; cx.fillRect(0, 0, 1, 1); });
    const px = () => [...cx.getImageData(0, 0, 1, 1).data].slice(0, 3).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
    const L = c => .2126 * c[0] + .7152 * c[1] + .0722 * c[2], b = L(px());
    cx.fillStyle = getComputedStyle(el).color; cx.fillRect(0, 0, 1, 1); const f = L(px());
    return (Math.max(b, f) + .05) / (Math.min(b, f) + .05); }"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_badges_are_readable(page, scheme):
    page.emulate_media(color_scheme=scheme)
    low = {}
    for cls in ("iucn VULNERABLE", "iucn ENDANGERED", "iucn CRITICALLY_ENDANGERED", "iucn NEAR_THREATENED", "badge2 pending", "badge2 ok", "badge2"):
        page.evaluate("c => { const b = document.createElement('span'); b.id = 'probe'; b.className = c; b.textContent = 'x'; const d = document.createElement('div'); d.className = 'card'; d.append(b); $('main').prepend(d); }", cls)
        ratio = page.eval_on_selector("#probe", CONTRAST)
        page.evaluate("$('#probe').parentElement.remove()")
        if ratio < 4.5:
            low[cls] = round(ratio, 2)
    assert not low


def test_article_missing_or_unreachable(page):
    """No page on Wikipedia, or no answer: two different messages, and the second one can be tried again."""
    answer = {"status": 502, "json": {"detail": {"code": "wiki_unavailable", "message": "Wikipedia unreachable"}}}
    page.route("**/api/wiki/**", lambda r: r.fulfill(**answer))
    page.route("**/api/range/**", lambda r: r.fulfill(status=502, json={"detail": {"code": "range_unavailable", "message": "GBIF unreachable"}}))
    _go(page, "#species/5219243")
    page.wait_for_selector("#spwbody [data-retry]")
    no_page = page.evaluate("t('wiki.no_page', { site: t('wiki.wikipedia') })")
    assert no_page not in page.inner_text("#spwbody")
    page.wait_for_selector("#splegend [data-retry]")
    answer.update(status=404, json={"detail": {"code": "no_page", "message": "no page"}})
    page.click("#spwbody [data-retry]")
    page.wait_for_function("m => $('#spwbody').textContent.includes(m)", arg=no_page)
    assert page.locator("#spwbody [data-retry]").count() == 0
    # Side panel of the viewer: same rule.
    answer.update(status=502, json={"detail": {"code": "wiki_unavailable", "message": "x"}})
    page.evaluate("openWiki(5219243, 'wikipedia')")
    page.wait_for_selector("#wikibody [data-retry]")
    # Map: tried again, and drawn.
    page.unroute("**/api/range/**")
    page.route("**/api/range/**", lambda r: r.fulfill(json={"z": 0, "tile": 4096, "hex": 10, "tiles": {"0": 0}, "cells": []}))
    page.evaluate("closeWiki()")
    page.click("#splegend [data-retry]")
    page.wait_for_function("$('#splegend').textContent.includes(t('map.no_obs'))")
    assert not page.errors, page.errors


def test_viewer_counts_the_photos_of_the_filter(page):
    _photo_viewer(page)
    page.evaluate("P.counts[P.filter] = 1234; P.base = 100; drawViewer()")
    i = page.evaluate("V.i")
    title = page.text_content("#v-title")
    assert title.startswith(page.evaluate(f"`${{fmtN({101 + i})}} / ${{fmtN(1234)}} ·`")), title
    page.evaluate("P.base = 0; openViewer([P.assets[0]], 0)")       # another list: its own length
    assert page.text_content("#v-title").startswith("1 / 1 ·")


def test_location_map_opens_on_the_world_or_the_last_place(page):
    page.evaluate("localStorage.removeItem('last-location'); pickLocation(); null")
    page.wait_for_selector("#lpmap.leaflet-container")
    assert page.evaluate("LOC.map.getZoom()") <= 2
    page.click("#locpick [data-a=cancel] >> nth=0")
    page.evaluate("saveLastLoc({ lat: -33.9, lon: 18.4 }); pickLocation(); null")
    page.wait_for_selector("#lpmap.leaflet-container")
    c = page.evaluate("LOC.map.getCenter()")
    assert abs(c["lat"] + 33.9) < 1 and abs(c["lng"] - 18.4) < 1 and page.evaluate("LOC.map.getZoom()") >= 6


def test_dark_theme_maps(page):
    """Dark background, and a scale going the other way: the most observed cells stand out from it."""
    page.emulate_media(color_scheme="dark")
    _go(page, "#species/5219243")
    page.wait_for_selector("#spmap .basemap", state="attached")
    assert "invert" in page.eval_on_selector("#spmap .basemap", "e => getComputedStyle(e).filter")
    lum = """() => RANGE_COLORS.map((_, i) => { const c = rangeColor(i); const n = parseInt(c.slice(1), 16);
        return .2126 * (n >> 16) + .7152 * ((n >> 8) & 255) + .0722 * (n & 255); })"""
    dark = page.evaluate(lum)
    assert dark == sorted(dark) and dark[-1] > 180
    page.emulate_media(color_scheme="light")
    page.wait_for_function("!darkTheme.matches")
    light = page.evaluate(lum)
    assert light == sorted(light, reverse=True)
    assert "invert" not in page.eval_on_selector("#spmap .basemap", "e => getComputedStyle(e).filter")


def test_settings_keep_what_is_typed_and_the_focus(page):
    """A setting saved redraws the page: the text being typed elsewhere stays, and the focus too."""
    _settings(page)
    page.evaluate("() => { SRC.extra = [{ id: 's1', type: 'immich', url: 'http://b', label: 'B', photos: 1, errors: [], warnings: [], writable: true }]; renderSettings(); }")
    page.fill("[data-xkeyin=s1]", "half-typed")
    page.fill("#xsrc-label", "My other folder")
    page.select_option("#xsrc-kind", "local")
    page.wait_for_selector("#xsrc-path")
    assert page.input_value("#xsrc-label") == "My other folder" and page.input_value("[data-xkeyin=s1]") == "half-typed"
    assert page.evaluate("document.activeElement.id") == "xsrc-kind" or page.evaluate("document.activeElement === document.body") is False
    page.fill("#xsrc-path", "/a/folder")
    page.evaluate("$('#xsrc-path').setSelectionRange(2, 2)")
    page.evaluate("saveSetting('write_description', SETS.values.write_description)")
    page.wait_for_function("$('#toast')?.textContent.includes(t('set.saved'))")
    assert page.input_value("#xsrc-path") == "/a/folder"
    assert page.evaluate("[document.activeElement.id, document.activeElement.selectionStart]") == ["xsrc-path", 2]
    # Keyboard on a button: it keeps the focus once pressed.
    page.click("#settab-analysis")
    b = page.locator("#set-domestic_animals button:not(.on)").first
    o = b.get_attribute("data-o")
    b.focus()
    page.keyboard.press("Enter")
    page.wait_for_selector(f"#set-domestic_animals button.on[data-o={o}]")
    page.wait_for_function("o => document.activeElement.dataset.o === o && !!document.activeElement.closest('#set-domestic_animals')", arg=o)
    # A value refused is not kept: the page shows the one in use.
    page.click("#settab-source")
    was = page.input_value("#set-interval_minutes")
    page.fill("#set-interval_minutes", "999999")
    page.keyboard.press("Tab")
    page.wait_for_function("v => $('#set-interval_minutes').value === v", arg=was)
    assert not page.errors, page.errors


def test_settings_cards_are_spaced(page):
    _settings(page)
    gaps = page.evaluate("""() => { const c = $$('#setpanel-source > .card').map(x => x.getBoundingClientRect());
        return c.slice(1).map((r, i) => r.top - c[i].bottom); }""")
    assert gaps and min(gaps) >= 12, gaps


NAMELESS = """root => [...document.querySelectorAll(`${root} :is(button, select, input:not([type=hidden]), [role=button], [role=separator], [role=application], [role=slider])`)]
    .filter(e => e.getClientRects().length && !(e.getAttribute('aria-label') || e.title || e.textContent.trim() || e.labels?.length || e.placeholder))
    .map(e => e.outerHTML.slice(0, 120))"""
NESTED = """() => { const I = 'a[href], button, select, input, [role=button], [tabindex="0"]';
    return $$('a[href], button, [role=button]').filter(e => e.querySelector(I)).map(e => e.outerHTML.slice(0, 120)); }"""


def test_controls_have_a_name_and_are_not_nested(page):
    _go(page, "#species/5219243")
    page.wait_for_selector("#pgrid .tile .star", state="attached")
    page.wait_for_function("!$('#spwbody').textContent.includes(t('common.loading'))")
    assert page.get_attribute("#spwlang", "aria-label")
    assert page.evaluate(NAMELESS, "main") == [] and page.evaluate(NESTED) == []
    for cls, now, lo, hi in ((".vsplit", "LAYOUT.split", 20, 75), (".hsplit", "Math.round($('.spmid').getBoundingClientRect().height)", 480, 1600)):
        el = page.locator(cls)
        if not el.is_visible():
            continue                                       # telephone: no dividers
        val = lambda k, el=el: float(el.get_attribute(f"aria-value{k}"))
        assert (val("min"), val("max")) == (lo, hi) and abs(val("now") - page.evaluate(now)) <= 1
        before = val("now")
        el.focus()
        page.keyboard.press("ArrowLeft" if cls == ".vsplit" else "ArrowUp")
        page.wait_for_function("([c, v]) => +$(c).getAttribute('aria-valuenow') < v", arg=[cls, before])
    _photo_viewer(page)
    page.wait_for_selector("#frame .a9s-handle-buffer, #frame .a9s-corner-handle", state="attached")
    page.wait_for_function("$$('#frame [role=button]').every(e => e.getAttribute('aria-label'))")
    assert page.evaluate(NAMELESS, "#viewer") == [] and page.evaluate(NESTED) == []
    assert not page.errors, page.errors


def test_candidate_and_star_with_the_keyboard(page):
    _photo_viewer(page)
    page.wait_for_selector("#vinfo .cand")
    page.focus("#vinfo .cand button >> nth=0")
    page.keyboard.press("Enter")
    page.wait_for_function("CMP.open")
    assert page.evaluate("curDet().status") == "pending"   # compared, not confirmed
    page.keyboard.press("Escape")
    _go(page, "#species/5219243")
    page.wait_for_selector("#pgrid .tile .star", state="attached")
    asked = []
    page.route("**/api/species/*/cover", lambda r: (asked.append(r.request.post_data_json), r.fulfill(json={"cover": None})))
    page.focus("#pgrid .tile .star >> nth=0")
    page.keyboard.press("Enter")
    page.wait_for_function("$('#toast')?.textContent")
    assert len(asked) == 1 and not page.evaluate("V.open") and not page.errors, page.errors


def test_keyboard_shortcuts_help(page):
    page.wait_for_function("LANG === 'fr' && t('keys.title') !== 'keys.title'")
    page.keyboard.press("?")
    page.wait_for_selector("#keyshelp[open]")
    text = page.inner_text("#keyshelp")
    assert "valider" in text and "?" in text and page.locator("#keyshelp dt").count() >= 13
    page.keyboard.press("Escape")
    page.wait_for_function("!$('#keyshelp').open")
    _photo_viewer(page)
    page.keyboard.press("?")
    page.wait_for_selector("#keyshelp[open]")
    page.keyboard.press("x")                               # the keys do nothing behind it
    page.keyboard.press("Enter")
    assert page.evaluate("V.open && curDet().status") == "pending"
    page.wait_for_function("!$('#keyshelp').open")          # Enter: its Close button
    page.keyboard.press("Escape")
    page.wait_for_function("!V.open")
    page.fill("#gsearch", "")
    page.type("#gsearch", "?")
    assert not page.evaluate("$('#keyshelp').open") and not page.errors, page.errors


def test_small_groups_share_a_row(page):
    _go(page, "#species")
    page.wait_for_selector("#species .group")
    page.evaluate("""() => { const mk = (k, c, n) => Array.from({ length: n }, (_, i) => ({ taxon_key: 1e6 * k + i, n: 3, cover: SP.all[0].cover,
          taxon: { scientific_name: `Sp ${k} ${i}`, rank: 'species', vernacular: {}, lineage: { kingdom: 'Animalia', phylum: 'Chordata', class: c } } }));
        SP.all = [...mk(1, 'Mammalia', 1), ...mk(2, 'Aves', 9), ...mk(3, 'Reptilia', 1), ...mk(4, 'Insecta', 1)]; SP.kinds = SP.group = ''; SP.mode = 'grid'; renderSpecies(); }""")
    tops = page.evaluate("$$('#species .group').map(g => [g.querySelectorAll('.sptile').length, Math.round(g.getBoundingClientRect().top), g.getBoundingClientRect().width])")
    assert len(tops) == 4 and tops[0][0] == 9
    small = [x for x in tops if x[0] == 1]
    assert len({t for _, t, _ in small}) < len(small)      # several on the same row
    _no_overflow(page)


def test_statistics_map_draws_on_a_canvas(page):
    """One canvas whatever the number of photos, and the popup of the clicked photo only."""
    _go(page, "#stats")
    page.wait_for_selector("#statsmap canvas")
    assert page.locator("#statsmap path.leaflet-interactive").count() == 0
    o = page.evaluate("""() => { const o = STF.data.observations.find(o => o.lat != null); statsMap.setView([o.lat, o.lon], 17, { animate: false });
        return { ...o, name: shortName(STF.data.taxa[o.taxon_key]) }; }""")
    page.locator("#statsmap").scroll_into_view_if_needed()
    page.wait_for_timeout(200)
    r = page.locator("#statsmap").bounding_box()
    page.mouse.click(r["x"] + r["width"] / 2, r["y"] + r["height"] / 2)
    page.wait_for_selector("#statsmap .leaflet-popup-content img")
    assert o["name"] in page.inner_text("#statsmap .leaflet-popup-content")
    assert page.locator(f"#statsmap .leaflet-popup-content a[href*='{o['asset_id']}']").count() == 1
    assert page.evaluate("STF.data.observations.some(o => o.make && o.model)") and not page.errors, page.errors


def test_far_tiles_leave_the_page(page):
    """Thousands of photos: only the tiles near the screen stay in the page, and nothing else changes (height, selection,
    keyboard, timeline, back to a photo)."""
    page.route("**/api/thumb/**", lambda r: r.fulfill(status=204, body=""))
    _go(page, "#photos?filter=all")
    page.wait_for_selector("#pgrid .tile")
    page.evaluate("""() => { const a = P.assets; P.assets = Array.from({ length: 1800 }, (_, i) => ({ ...a[i % a.length], asset_id: `x${i}`, series_id: null, width: 700 + i * 37 % 1500, height: 1000,
          taken_at: `${2025 - Math.floor(i / 720)}-${String(12 - Math.floor(i / 60) % 12).padStart(2, '0')}-10T10:00:00.000Z` })); P.more = false; P.counts.all = 1800;
        renderGrid(); }""")
    count = lambda: page.evaluate("$$('#pgrid .tile').length")
    whole = page.evaluate("""() => { fillGaps($$('#pgrid .tgap')); const y = $$('#pgrid .month').map(m => Math.round(m.offsetTop)), n = $$('#pgrid .tile').length;
        trimGrid(true); return { n, y, h: $('#pgrid').offsetHeight }; }""")
    assert whole["n"] == 1800 and count() < 700
    after = page.evaluate("() => ({ y: $$('#pgrid .month').map(m => Math.round(m.offsetTop)), h: $('#pgrid').offsetHeight })")
    moved = [(a, b) for a, b in zip([*after["y"], after["h"]], [*whole["y"], whole["h"]]) if a != b]
    assert not moved and len(after["y"]) == len(whole["y"]), moved         # nothing moved
    # Anywhere on the page, tiles are there.
    seen = "() => { const e = document.elementFromPoint(innerWidth / 2 - 40, innerHeight / 2); return !!e.closest('.tile, .month, .justified') && !e.closest('.tgap'); }"
    for part in (0.5, 0.95, 0.3, 0):
        page.evaluate("f => scrollTo(0, document.documentElement.scrollHeight * f)", part)
        page.wait_for_function(seen)
        assert count() < 700
        assert page.evaluate("$('#pgrid').offsetHeight") == whole["h"]
    # Range from the first photo to one far below, month heading, then all of it again after scrolling.
    page.evaluate("() => { toggleSel(0, false); toggleSel(1500, true); }")
    assert page.evaluate("selCount()") == 1501
    page.evaluate("tileAt(1500).scrollIntoView()")
    page.wait_for_function("$('#pgrid .tile[data-i=\"1500\"]')?.classList.contains('sel') && !$('#pgrid .tile[data-i=\"1501\"]').classList.contains('sel')")
    page.evaluate("setSelecting(false)")
    page.evaluate("$$('#pgrid .msel')[0].click()")                        # its tiles are far above
    assert page.evaluate("selCount()") == 60
    page.evaluate("setSelecting(false)")
    # Keyboard: the focused tile stays, its neighbours come back.
    page.evaluate("() => { const t = tileAt(700); t.scrollIntoView({ block: 'center' }); t.querySelector('.open').focus(); scrollTo(0, 0); }")
    page.wait_for_function("!$('#pgrid .tile[data-i=\"640\"]')")
    page.keyboard.press("ArrowRight")
    assert page.evaluate("+document.activeElement.closest('.tile').dataset.i") == 701
    page.keyboard.press("ArrowDown")
    assert 701 < page.evaluate("+document.activeElement.closest('.tile').dataset.i") < 712
    # Viewer closed on a photo far away; another width.
    page.evaluate("() => { scrollTo(0, 0); openViewer(P.assets, 1200); closeViewer(); }")
    page.wait_for_function("() => { const r = $('#pgrid .tile[data-i=\"1200\"]')?.getBoundingClientRect(); return r && r.top >= 0 && r.bottom <= innerHeight; }")
    size = page.viewport_size
    page.set_viewport_size({"width": max(360, size["width"] - 300), "height": size["height"]})
    page.wait_for_timeout(300)
    low = page.evaluate("$('#pgrid').offsetHeight")
    real = page.evaluate("() => { fillGaps($$('#pgrid .tgap')); return $('#pgrid').offsetHeight; }")
    assert abs(low - real) < 0.03 * real, (low, real)
    assert not page.errors, page.errors


def test_long_folder_path_stays_in_the_side_panel(page):
    """Main source = a folder with a long path: whole in the side panel, on several lines, never past its edge."""
    path = "/srv/photos/" + "holidays2026" * 8 + "/raw"

    def status(route):
        s = route.fetch().json()
        s.update(immich_configured=True, main_configured=True, source="local", source_path=path)
        route.fulfill(json=s)
    page.route("**/api/status", status)
    page.reload()
    page.wait_for_selector("#server code", state="attached")
    assert page.text_content("#server code") == path
    if page.viewport_size["width"] > 850:   # no side panel on a phone
        inside = page.evaluate("""() => { const r = document.createRange(); r.selectNodeContents(document.querySelector('#server'));
            const p = document.querySelector('.server').getBoundingClientRect();
            return [...r.getClientRects()].every(x => x.left >= p.left && x.right <= p.right); }""")
        assert inside, "the path goes past the edge of the side panel"
    _no_overflow(page)
    assert not page.errors, page.errors


HUGE = "bioclip-2.5-huge"


def test_choice_of_the_identification_model(page):
    """Settings > AI models: both models with what they cost; a change asks first, with the warnings of a computer without a
    GPU, shows the download, then the model in use; the photos of the other one are offered for a new analysis. In two
    languages, on a computer and on a phone."""
    from taxonero import advice, classifiers
    state = {"switch": {"state": "idle"}, "active": "bioclip-2", "outdated": 0, "on_disk": False}
    cpu = {"device": "cpu", "memory_gb": None}
    asked, sent = [], []

    def models(route):
        m = route.fetch().json()
        for c in m["classifiers"]:
            c["active"] = c["id"] == state["active"]
            c["on_disk"] = c["id"] == "bioclip-2" or state["on_disk"]
            if c["id"] == HUGE:
                c.update(ok=394, n=563)
            c["risks"] = advice.risks(classifiers.get(c["id"]), cpu, 4.0)
        m.update(advice=advice.recommend(cpu, 4.0), switch=state["switch"], outdated=state["outdated"], memory_limit_gb=4.0, speed={"median_s": 6.0})
        m["hardware"]["device"] = "cpu"
        route.fulfill(json=m)

    def settings(route):
        if route.request.method == "PUT" and "classifier_model" in route.request.post_data:
            sent.append(route.request.post_data_json)
            state["switch"] = {"state": "downloading", "model": HUGE, "done": 2e9, "total": 7.6e9}
            return route.fulfill(json=page.evaluate("SETS"))
        route.continue_()
    page.route("**/api/models", models)
    page.route("**/api/settings", settings)
    page.route("**/api/models/reanalyze", lambda r: (sent.append("reanalyze"), r.fulfill(json={"requeued": 120})))
    page.on("dialog", lambda d: (asked.append(d.message), d.accept()))
    _settings(page)
    page.click("#settab-models")
    card = page.locator("#classifiercard")
    assert card.locator("[data-active=bioclip-2]").is_visible() and card.locator("[data-classifier]").count() == 1
    text = card.inner_text()
    assert "394" in text and "10 Go" in text and f"{classifiers.get(HUGE).download_gb:.1f}".replace(".", ",") in text
    assert card.locator(".advbadge").count() == 1 and "Recommandé pour ton matériel" in card.locator(".setrow", has_text="BioCLIP 2 ").first.inner_text()
    _no_overflow(page)
    page.click(f"[data-classifier='{HUGE}']")
    page.wait_for_selector("#classifiercard .syncbar")
    # Advised against (slower without a GPU, not enough memory): said, then respected.
    assert sent == [{"classifier_model": HUGE}] and asked[0].count("⚠️") == 3 and "tortues" in asked[0] and "4 Go" in asked[0] and "10" in asked[0]
    assert card.locator("[data-classifier]").is_disabled()
    _no_overflow(page)
    # Refused by the disk: the other model stays, and the page says why.
    state["switch"] = {"state": "error", "model": HUGE, "code": "disk", "error": "7.6 GB to download, 1.0 GB free"}
    page.wait_for_selector("#classifiercard .warnline")
    assert "1.0 GB free" in card.inner_text() and "models.error" not in card.inner_text()
    assert card.locator("[data-active=bioclip-2]").is_visible()
    # Then it works.
    page.click(f"[data-classifier='{HUGE}']")
    page.wait_for_selector("#classifiercard .syncbar")
    state.update(switch={"state": "idle"}, active=HUGE, outdated=120, on_disk=True)
    page.wait_for_selector(f"[data-active='{HUGE}']")
    assert "ViT-H/14" in page.inner_text("#settings")
    page.click("#models-reanalyze")
    page.wait_for_function("n => $('#toast')?.textContent.includes(n)", arg="120")
    assert sent[-1] == "reanalyze" and "120" in asked[-1] and "12" in asked[-1]
    # Longest words of the twelve languages.
    page.click("#settab-general")
    page.select_option("#set-lang", "de")
    page.wait_for_function("$('#classifiercard h2')?.textContent === 'Bestimmungsmodell'", timeout=10000)
    page.click("#settab-models")
    assert "in Verwendung" in card.inner_text()
    _no_overflow(page)
    assert not page.errors, page.errors


@pytest.mark.parametrize("card_gb, measured, better, killed", [
    (11.9, True, True, False), (11.9, False, True, False), (11.9, True, False, False), (6.0, True, True, False), (6.0, True, True, True)])
def test_model_advised_for_the_hardware(page, monkeypatch, card_gb, measured, better, killed):
    """SIMULATED card: badge on one model with its reason, warnings of the other one, model that killed the application."""
    from dataclasses import replace
    from taxonero import advice, classifiers
    monkeypatch.setitem(classifiers.SPECS, HUGE, replace(classifiers.SPECS[HUGE], gpu_measured=measured, better_everywhere=better))
    hw = {"device": "cuda", "memory_gb": card_gb, "vendor": "nvidia", "gpu": "Simulated card"}
    asked = []

    def models(route):
        m = route.fetch().json()
        m["hardware"].update(hw)
        for c in m["classifiers"]:
            c.update(gpu_measured=classifiers.get(c["id"]).gpu_measured, risks=advice.risks(classifiers.get(c["id"]), hw, 8.0))
        m["advice"] = advice.recommend(hw, 8.0)
        if killed:
            m["switch"] = {"state": "error", "model": HUGE, "code": "killed", "error": ""}
        route.fulfill(json=m)
    page.route("**/api/models", models)
    page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    _settings(page)
    page.click("#settab-models")
    row = lambda i: page.locator("#classifiercard .setrow").nth(i)
    advised = int(card_gb > 10 and measured and better)
    reason = "assez pour ce modèle" if advised else "12 sont conseillés" if card_gb < 10 else "tortues" if not better else "pas encore été mesuré"
    assert page.locator("#classifiercard .advbadge").count() == 1 and reason in row(advised).locator(".advised").inner_text()
    assert ("(provisoire)" in row(1).inner_text()) == (not measured) and "pas encore mesurée" in row(0).inner_text()
    assert ("arrêtée brutalement" in page.inner_text("#classifiercard .modelstate")) == killed
    page.click(f"[data-classifier='{HUGE}']")
    assert len(asked) == 1 and asked[0].count("⚠️") == (0 if advised else 1) and ("faute de mémoire" in asked[0]) == (not advised and better)
    _no_overflow(page)
    assert not page.errors, page.errors


def test_synonym_shown_with_its_accepted_name(page):
    page.route("**/api/taxa/search*", lambda r: r.fulfill(json=[{"gbif_key": 6170530, "name": "Trichoglossus haematodus moluccanus", "rank": "subspecies",
                                                                "common": "", "matched": "Trichoglossus moluccanus"}]))
    page.evaluate("() => { window._t = pickTaxon(); }")
    page.fill("#tp-q", "Trichoglossus moluccanus")
    page.wait_for_selector("#tp-res [data-key]")
    assert page.inner_text("#tp-res [data-key]").startswith("Trichoglossus moluccanus → Trichoglossus haematodus moluccanus")
    _no_overflow(page)


def test_failed_sync_says_so_and_messages_reach_screen_readers(page):
    page.route("**/api/sync", lambda r: r.fulfill(status=500, body="boom"))
    page.evaluate("$('#b-sync').onclick()")
    page.wait_for_selector("#toast.on:has-text('boom')", state="attached")
    assert "boom" in page.get_by_role("status").first.text_content()
    assert page.errors == []


def test_search_waits_for_a_pause_in_the_typing(page):
    """One request once the typing pauses, not one per letter; a field with a name; and no list opening again after Enter."""
    asked = []
    page.on("request", lambda r: asked.append(r.url) if "/api/search" in r.url else None)
    page.get_by_role("textbox", name=page.evaluate("t('top.search')")).click()
    page.keyboard.type("renard", delay=40)
    page.wait_for_selector("#sugbox:not([hidden])")
    assert len(asked) == 1 and "renard" in asked[0]
    page.keyboard.type("s", delay=0)
    page.keyboard.press("Enter")
    page.wait_for_timeout(500)
    assert page.is_hidden("#sugbox") and len(asked) == 1
