"""Small in-memory Immich for the tests: the endpoints of the contract (immich/contract.py) plus the few the tests use
to act as the user (login, job queues), over real HTTP on a free local port. Behaviour copied from Immich 3.3.5: 400
"Not found" for an unknown asset, parent tags created with their children and deleted with them, a photo tagged below a
tag counted under it. Its OpenAPI spec is made from the contract itself: only the real dev Immich (conftest.py) checks
the contract against Immich."""

import io
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageDraw

from taxonero.immich.contract import CONTRACT, OPTIONAL_PERMISSIONS, REQUIRED_PERMISSIONS, TESTED_VERSIONS

NOT_FOUND = "Not found or no asset.read access"


def _spec() -> dict:
    paths: dict = {}
    for ep in CONTRACT:
        op = {"x-immich-state": "Stable", "x-immich-permission": ep.permission}
        if ep.body_fields:
            schema = {"properties": {f: {} for f in ep.body_fields}}
            op["requestBody"] = {"content": {"application/json": {"schema": schema}}}
        paths.setdefault(ep.path, {})[ep.method.split("|")[-1]] = op
    return {"paths": paths}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def draw_photo(seed: int, width: int, height: int) -> Image.Image:
    """A photo recognisable by eye and different for each seed: plain background, a disc for the subject."""
    hue = seed * 47 % 360
    im = Image.new("RGB", (width, height), f"hsl({hue}, 35%, 45%)")
    d, r = ImageDraw.Draw(im), min(width, height) // 4
    d.ellipse((width // 2 - r, height // 2 - r, width // 2 + r, height // 2 + r), fill=f"hsl({(hue + 150) % 360}, 60%, 60%)")
    d.text((20, 20), f"#{seed}", fill="white")
    return im


class FakeImmich:
    """assets: Immich assets (id, checksum, originalFileName, type, updatedAt, exifInfo…). fail: {asset id: HTTP status}
    answered by its image requests; image_errors: statuses answered by the next image requests, whatever the photo."""

    def __init__(self, assets: list[dict], key: str = "fake-immich-key-0123456789"):
        self.key, self.token = key, "fake-admin-token"
        self.assets = {a["id"]: {"tags": [], "people": [], **a} for a in assets}
        self.tags: dict[str, str] = {}   # id -> value
        self.fail: dict[str, int] = {}
        self.image_errors: list[int] = []
        self.requests: list[tuple[str, str]] = []
        self._images: dict[tuple, bytes] = {}
        self._lock = threading.RLock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _any(self):
                fake._handle(self)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _any

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # -- HTTP ----------------------------------------------------------------

    def _handle(self, h: BaseHTTPRequestHandler) -> None:
        body = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        url = urlsplit(h.path)
        path = url.path.removeprefix("/api")
        self.requests.append((h.command, path))
        try:
            status, out = self._route(h.command, path, parse_qs(url.query), json.loads(body) if body else {}, h.headers)
        except KeyError:
            status, out = 400, {"message": NOT_FOUND}
        data = out if isinstance(out, bytes) else b"" if out is None else json.dumps(out).encode()
        h.send_response(status)
        h.send_header("Content-Type", "image/jpeg" if isinstance(out, bytes) else "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def _route(self, method: str, path: str, query: dict, body: dict, headers) -> tuple[int, object]:
        parts = path.strip("/").split("/")
        if path == "/server/ping":
            return 200, {"res": "pong"}
        if path == "/server/version":
            major, minor, patch = TESTED_VERSIONS[-1].split(".")
            return 200, {"major": int(major), "minor": int(minor), "patch": int(patch)}
        if path == "/spec.json":
            return 200, _spec()
        if path == "/auth/login":
            return 201, {"accessToken": self.token}
        if headers.get("x-api-key") != self.key and headers.get("Authorization") != f"Bearer {self.token}":
            return 401, {"message": "Invalid API key"}
        with self._lock:
            if path == "/server/about":
                return 200, {"version": TESTED_VERSIONS[-1]}
            if path == "/api-keys/me":
                return 200, {"permissions": [*REQUIRED_PERMISSIONS, *OPTIONAL_PERMISSIONS]}
            if path == "/queues":
                return 200, []
            if path == "/search/metadata":
                return 200, self._search(body)
            if parts[0] == "assets":
                return self._asset(method, parts[1:], query, body)
            if parts[0] == "tags":
                return self._tag(method, parts[1:], body)
        return 404, {"message": f"Cannot {method} {path}"}

    def _search(self, q: dict) -> dict:
        items = [a for a in self.assets.values() if q.get("type") in (None, a["type"])
                 and a["updatedAt"] > (q.get("updatedAfter") or "")]
        for tid in q.get("tagIds") or []:
            top = self.tags.get(tid, "\0")
            below = {i for i, v in self.tags.items() if v == top or v.startswith(top + "/")}
            items = [a for a in items if below & set(a["tags"])]
        size, page = q.get("size", 250), int(q.get("page", 1))
        some = [self._out(a, q.get("withExif", False), q.get("withPeople", False)) for a in items[(page - 1) * size:page * size]]
        return {"assets": {"items": some, "total": len(items), "nextPage": str(page + 1) if len(items) > page * size else None}}

    def _out(self, a: dict, exif: bool = True, people: bool = True) -> dict:
        out = {**a, "tags": [{"id": i, "value": self.tags[i], "name": self.tags[i].rsplit("/", 1)[-1]} for i in a["tags"]]}
        if not exif:
            out.pop("exifInfo", None)
        return out if people else {**out, "people": []}

    def _asset(self, method: str, parts: list[str], query: dict, body: dict) -> tuple[int, object]:
        a = self.assets[parts[0]]
        if len(parts) == 1:
            if method == "PUT":
                a["exifInfo"] = {**a["exifInfo"], "description": body["description"]}
                a["updatedAt"] = _now()
            return 200, self._out(a)
        if parts[1] in ("thumbnail", "original"):
            if self.image_errors:
                return self.image_errors.pop(0), {"message": "simulated"}
            if status := self.fail.get(a["id"]):
                return status, {"message": "simulated"}
            return 200, self._image(a, "original" if parts[1] == "original" else (query.get("size") or ["thumbnail"])[0])
        return 404, None

    def _image(self, a: dict, size: str) -> bytes:
        if (a["id"], size) not in self._images:
            w, h = a["exifInfo"]["exifImageWidth"], a["exifInfo"]["exifImageHeight"]
            k = 1 if size == "original" else {"thumbnail": 250, "preview": 1440}[size] / min(w, h)
            buf = io.BytesIO()
            draw_photo(list(self.assets).index(a["id"]), round(w * min(k, 1)), round(h * min(k, 1))).save(buf, "JPEG", quality=70)
            self._images[a["id"], size] = buf.getvalue()
        return self._images[a["id"], size]

    def _tag(self, method: str, parts: list[str], body: dict) -> tuple[int, object]:
        ids = {v: i for i, v in self.tags.items()}
        out = lambda values: [{"id": ids[v], "value": v, "name": v.rsplit("/", 1)[-1]} for v in values]
        if not parts:
            if method == "PUT":
                for value in body["tags"]:
                    for i in range(value.count("/"), -1, -1):   # parents first
                        if (v := value.rsplit("/", i)[0]) not in ids:
                            ids[v] = str(uuid.uuid4())
                            self.tags[ids[v]] = v
                return 200, out(body["tags"])
            return 200, out(ids)
        if parts == ["assets"]:
            return 200, {"count": sum(self._set(tid, aid, True) for tid in body["tagIds"] for aid in body["assetIds"])}
        tid = parts[0]
        value = self.tags[tid]
        if len(parts) == 2:   # /tags/{id}/assets
            for aid in body["ids"]:
                self._set(tid, aid, method == "PUT")
            return 200, [{"id": aid, "success": True} for aid in body["ids"]]
        if method == "DELETE":
            for i in [i for i, v in self.tags.items() if v == value or v.startswith(value + "/")]:
                for a in self.assets.values():
                    a["tags"] = [t for t in a["tags"] if t != i]
                del self.tags[i]
            return 204, None
        return 200, out([value])[0]

    def _set(self, tid: str, aid: str, on: bool) -> bool:
        if tid not in self.tags:
            raise KeyError(tid)
        a = self.assets[aid]
        if on == (tid in a["tags"]):
            return False
        a["tags"] = [*a["tags"], tid] if on else [t for t in a["tags"] if t != tid]
        a["updatedAt"] = _now()
        return True

    def wait(self, condition, timeout: float = 5.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition(self):
                return True
            time.sleep(0.02)
        return False
