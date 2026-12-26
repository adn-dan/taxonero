"""Dashboard: keyboard review, boxes clickable to Wikipedia, species, tree of life,
map, statistics and CSV export. Images are relayed from Immich with the tool's key.

create_app sets up security (desktop session, anti-CSRF), the page and the state; the routes are split by
domain (settings, review, species, identify), over a shared context (context.make_context).
"""

import json
import re
import secrets
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasicCredentials
from pydantic import BaseModel

from .. import __version__, hardware, logbuffer, store
from ..autoconfirm import auto_threshold, calibrate, group_reliability
from ..config import Settings
from ..sources import source_path
from ..worker import MAX_FAILURES, SKIPPED_NOT, Worker, models_gb, models_on_disk
from . import identify, review, settings, species
from .context import fail, make_context

STATIC = Path(__file__).parent.parent / "static"
SESSION_COOKIE = "taxonero_session"
LANG_COOKIE = "taxonero_lang"   # language chosen in the interface (core.js setLang), so that the page is served in it
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
# Files of the public identification page (Settings > General), served without a password while it is on: its script,
# the style sheet, the texts, the fonts and the icons. Nothing of the dashboard itself.
PUBLIC_STATIC = ("js/public.js", "app.css", "favicon.svg", "logo.svg", "apple-touch-icon.png", "vendor/fonts.css")
PUBLIC_STATIC_DIRS = ("i18n/", "vendor/fonts/")
# img-src https: Wikipedia images and map background. style-src 'unsafe-inline': style attributes of the interface.
# media-src: recordings of a species, played from Wikimedia Commons (facts.py).
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data: blob: https:; media-src https://upload.wikimedia.org; "
                               "object-src 'none'; base-uri 'none'; "
                               "form-action 'self'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def ui_langs() -> list[str]:
    """Languages whose interface is translated (static/i18n catalogues); the others: species names only."""
    return sorted(f.stem for f in (STATIC / "i18n").glob("*.json"))


def page_lang(request: Request, default: str, chosen: bool = True) -> str:
    """Language the page is displayed in, for <html lang> (screen readers, the browser's translation offer).
    Same rule as the scripts: the choice made in the interface (cookie) if `chosen`, otherwise the browser's first
    language; if the interface is not translated into it, the page's fallback language."""
    langs = ui_langs()
    pick = request.cookies.get(LANG_COOKIE) if chosen else None
    if not pick:   # "de-CH,de;q=0.9,en;q=0.8": first one, primary subtag (navigator.language on the script side)
        pick = re.split(r"[,;-]", request.headers.get("accept-language", ""), maxsplit=1)[0].strip().lower()
    return pick if pick == default or pick in langs else default


def html_page(request: Request, name: str, default: str, chosen: bool = True) -> HTMLResponse:
    """index.html or public.html with the negotiated <html lang>. Always revalidated: otherwise the browser may keep an
    old version of the interface, or the page of another language."""
    page = (STATIC / name).read_text(encoding="utf-8")
    page = re.sub(r'<html lang="[^"]*">', f'<html lang="{page_lang(request, default, chosen)}">', page, count=1)
    return HTMLResponse(page, headers={"Cache-Control": "no-cache", "Vary": "Accept-Language, Cookie"})


def create_app(s: Settings, worker: Worker | None = None, token: str | None = None, picker=None) -> FastAPI:
    """token: session token of the desktop edition (random, one per launch), instead of a login and
    password. The application opens it in the address /?t=…; the server then keeps it in a cookie.
    picker: native dialogs of the desktop window (pick_folder, pick_file), otherwise none."""
    logbuffer.install(s)
    app = FastAPI(title="Taxonero", docs_url=None, redoc_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=2048)  # range maps: ~1 MB of GeoJSON
    desktop = s.edition == "desktop"
    token = token or (secrets.token_urlsafe(32) if desktop else None)
    app.state.token = token

    @app.exception_handler(hardware.GpuFull)
    async def gpu_full(request: Request, e: hardware.GpuFull):
        """Models that do not fit in the free GPU memory (identification in the viewer, Identify page): a readable
        message rather than an error 500."""
        return JSONResponse({"detail": {"code": "gpu_full", "message": str(e)}}, status_code=503)

    @app.middleware("http")
    async def desktop_session(request: Request, call_next):
        """Desktop edition: no account, but no free access either. Only what presents the token of the
        launch (cookie set by /?t=…) is served: a web page opened in the browser or another account of
        the machine cannot drive the tool. The Host header must be local (against "DNS rebinding")."""
        if not desktop:
            return await call_next(request)
        if request.headers.get("host", "").rsplit(":", 1)[0] not in LOCAL_HOSTS:
            return JSONResponse({"detail": "non-local host refused"}, status_code=403)
        given = request.query_params.get("t")
        if request.url.path == "/" and given is not None and secrets.compare_digest(given.encode(), token.encode()):
            r = RedirectResponse("/", status_code=303)
            r.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict")
            return r
        if request.url.path != "/healthz" and not secrets.compare_digest(request.cookies.get(SESSION_COOKIE, "").encode(), token.encode()):
            return HTMLResponse("<p>Session expired: open Taxonero from the application.</p>", status_code=401)
        return await call_next(request)

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        """Anti-CSRF: with HTTP Basic authentication, the browser sends the password back on its own,
        even for a form posted from another site. Any request that changes something must
        therefore come from the dashboard itself (Sec-Fetch-Site / Origin headers set by the browser)."""
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            # Sec-Fetch-Site (all recent browsers) first: it stays right behind a proxy that
            # rewrites the Host header. Origin only for browsers that do not send it.
            site = request.headers.get("sec-fetch-site")
            origin = request.headers.get("origin")
            host = request.headers.get("host", "")
            if (site not in ("same-origin", "none") if site else origin and origin.split("://", 1)[-1] != host):
                return JSONResponse({"detail": {"code": "cross_origin", "message": "request from another origin refused"}},
                                    status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        """Declared last, hence the outermost: also on the refusals of the checks above."""
        r = await call_next(request)
        r.headers.update(SECURITY_HEADERS)
        return r

    w = worker or Worker(s)
    c = make_context(s, w, desktop)
    db, auth, public_immich = c.db, c.auth, c.public_immich

    # -- page ----------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        """Container health: the server answers and the work loop progresses. Tolerated delay: one interval,
        a full analysis cycle and 30 min of margin (first model download)."""
        idle = time.time() - w.last_activity
        limit = (s.interval_minutes + s.analysis_max_minutes) * 60 + 1800
        if w.loop_started and idle > limit:
            return JSONResponse({"ok": False, "stalled_s": int(idle)}, status_code=503)
        return {"ok": True}

    @app.get("/", dependencies=[Depends(auth)])
    def index(request: Request):
        return html_page(request, "index.html", "fr")

    def static_auth(path: str, request: Request, creds: HTTPBasicCredentials | None = Depends(c.security)) -> None:
        """Password, except for the few files of the public identification page while it is on."""
        try:   # the file actually asked for ("i18n/../js/core.js" is not one of the public ones)
            rel = (STATIC / path).resolve().relative_to(STATIC.resolve()).as_posix()
        except ValueError:
            rel = ""
        if not (c.public_on() and (rel in PUBLIC_STATIC or rel.startswith(PUBLIC_STATIC_DIRS))):
            auth(request, creds)

    @app.get("/identify")
    def public_page(request: Request):
        """Public identification page (no password), only while the setting is on: one image in, what is recognised
        out. Its requests: /api/public/* (web/identify.py)."""
        if not c.public_on():
            raise HTTPException(404)
        return html_page(request, "public.html", "en", chosen=False)   # public.js: the browser's language only

    @app.get("/static/{path:path}", dependencies=[Depends(static_auth)])
    def static(path: str):
        """Fonts and Leaflet served locally: the dashboard depends neither on Google Fonts nor on a CDN."""
        f = (STATIC / path).resolve()
        if not f.is_relative_to(STATIC.resolve()) or not f.is_file() or f.name in ("index.html", "public.html"):
            raise HTTPException(404)
        # Interface code and texts (js/, app.css, i18n/): revalidated at every load, like index.html,
        # otherwise an update mixes old and new versions. Fonts and Leaflet (vendor/): one week.
        vendor = f.is_relative_to((STATIC / "vendor").resolve())
        cache = "private, max-age=604800" if vendor else "no-cache"
        return FileResponse(f, headers={"Cache-Control": cache})

    @app.get("/api/logs", dependencies=[Depends(auth)])
    def logs(after: int = 0):
        """Log lines kept in memory, after line number `after`."""
        return {"entries": logbuffer.BUFFER.read(after), "capacity": logbuffer.CAPACITY + logbuffer.KEEP}

    @app.delete("/api/logs", dependencies=[Depends(auth)])
    def logs_clear():
        """"Clear" button of the Log: lines in memory and warnings kept in data/."""
        logbuffer.BUFFER.clear()
        return {"last_id": logbuffer.BUFFER.last_id}

    @app.get("/api/status", dependencies=[Depends(auth)])
    def status():
        counts = {r["status"]: r["n"] for r in db.execute("SELECT status, count(*) AS n FROM detection GROUP BY status")}
        keep = s.skip_args
        extra = w.sources_status(db)
        return {
            "immich_version": store.get_state(db, "immich_version"),
            # Main source not set (only added sources): their state instead.
            "writable": store.get_state(db, "writable") == "1" if w.main_configured else any(x["writable"] for x in extra),
            "main_configured": w.main_configured,
            "dry_run": s.dry_run,
            "writes_paused": store.get_state(db, store.WRITES_PAUSED) == "1",
            # Those of the added sources too, named (a second account refused, a folder gone).
            "warnings": w.client.warnings + [f"{x['label']}: {m}" for x in extra for m in x["warnings"]],
            "errors": w.client.errors + [f"{x['label']}: {m}" for x in extra for m in x["errors"]],
            "gone": w.gone_waiting(db),   # many photos missing at once: not hidden, to confirm
            "sources": ([{"id": "main", "label": w.source_label("") or s.source}] if w.main_configured else [])
            + [{"id": x["id"], "label": x["label"]} for x in extra] if extra else [],
            # Photos to analyse (except skipped photos: people, RAW paired with a JPG, videos if disabled).
            "assets": db.execute(f"SELECT count(*) FROM asset WHERE missing_at IS NULL AND {SKIPPED_NOT}", keep).fetchone()[0],
            "analyzed": db.execute(f"SELECT count(*) FROM asset WHERE analyzed_at IS NOT NULL AND missing_at IS NULL AND {SKIPPED_NOT}",
                                   keep).fetchone()[0],
            "skipped": db.execute(f"SELECT count(*) FROM asset WHERE missing_at IS NULL AND kind IS NOT 'VIDEO' AND NOT ({SKIPPED_NOT})",
                                  keep).fetchone()[0],
            "failed": db.execute("SELECT count(*) FROM asset WHERE fail_count >= ? AND missing_at IS NULL",
                                 (MAX_FAILURES,)).fetchone()[0],
            "max_failures": MAX_FAILURES,
            # Videos disabled: no longer listed, but not gone either (see Worker.reconcile).
            "missing": db.execute("SELECT count(*) FROM asset WHERE missing_at IS NOT NULL AND (? OR kind IS NOT 'VIDEO')",
                                  (s.analyze_videos,)).fetchone()[0],
            "detections": counts,
            "auto_confirm": s.auto_confirm,
            "threshold": auto_threshold(db, s),
            "calibration": calibrate(db, s.auto_confirm_target_precision, s.auto_confirm_min_reviews, s.classifier_model),
            "groups": group_reliability(db, s),
            "last_run": json.loads(store.get_state(db, "last_run") or "null"),
            "immich_url": public_immich(),
            "immich_configured": w.configured,
            "source": s.source, "source_path": str(path) if (path := source_path(s)) else None,
            "manual": s.detection == "manual",   # manual detection: nothing is "queued"
            "can_pick": picker is not None,      # desktop: "Browse…" button
            "version": __version__,              # of Taxonero, shown next to the source
            "edition": s.edition,                # server or desktop (some settings exist in one only)
            "models_on_disk": models_on_disk(s),  # otherwise models_gb to download at first use, announced
            "models_gb": models_gb(s),
            "langs": list(s.langs),
            # Names written to the photos (Settings > General); tagged: photos whose tags or description a change rewrites.
            "names": {"lang": s.names_lang, "follow": s.names_follow_ui, "scientific": s.scientific_names,
                      "tagged": db.execute("SELECT count(DISTINCT asset_id) FROM written WHERE kind LIKE 'tag_asset%' "
                                           "OR kind LIKE 'description%'").fetchone()[0]},
            "ui_langs": ui_langs(),
        }

    class PickIn(BaseModel):
        kind: str = "folder"
        suffix: str = ""
        start: str = ""

    @app.post("/api/desktop/pick", dependencies=[Depends(auth)])
    def desktop_pick(body: PickIn):
        """Desktop: choice of a folder, or of the library of a photo application, in a native dialog.
        Through the server and not window.pywebview.api, which pywebview creates with new Function, refused by the CSP."""
        if picker is None:
            fail(404, "no_picker", "dialog available only in the desktop application")
        return {"path": picker.pick_folder() if body.kind == "folder" else picker.pick_file(body.suffix, body.start)}

    for module in (settings, review, species, identify):
        module.register(app, c)
    return app
