"""Sources of the photos: main one and added ones, their keys, dry-run."""

import json
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .. import store
from ..immich.client import probe
from ..sources import SOURCES, available, check_path, extra_id, make_extra, make_source, source_path
from .common import Busy, log


def _close_later(close) -> None:
    """Close a replaced client in 30 s: a request of the dashboard may still be using it. Does not hold back the exit of
    Python (the ExifTool processes are then closed by exiftool.close_all)."""
    t = threading.Timer(30, close)
    t.daemon = True
    t.start()


class SourcesPart:
    @property
    def main_configured(self) -> bool:
        return self.s.source != "immich" or bool(self.s.immich_url and self.s.immich_api_key)

    @property
    def configured(self) -> bool:
        return self.main_configured or bool(self.extras)

    def all_sources(self) -> list[tuple[str, object]]:
        """(id, client) of each source to go through: the main one ('') if it is set, then the added ones."""
        return ([("", self.client)] if self.main_configured else []) + list(self.extras.items())

    def client_for(self, asset_id: str):
        """Client of the source of a photo. A photo of a removed source: FileNotFoundError, like a deleted photo."""
        sid = self._owner.get(asset_id, "")
        if not sid:
            return self.client
        if sid not in self.extras:
            raise FileNotFoundError(asset_id)
        return self.extras[sid]

    def source_type(self, sid: str) -> str:
        return self.s.source if not sid else next((x["type"] for x in self.extra_specs if x["id"] == sid), "")

    def immich_sources(self) -> list[tuple[str, object]]:
        """Immich accounts among the sources: those the removal (Settings > Undo) cleans up."""
        return [(sid, c) for sid, c in self.all_sources() if self.source_type(sid) == "immich"]

    @staticmethod
    def _key(name: str, sid: str) -> str:
        """State key (last scan…) of a source: unchanged for the main one."""
        return f"{name}@{sid}" if sid else name

    def source_label(self, sid: str) -> str:
        """Name of a source in the dashboard and the logs: its label, its folder or its server."""
        immich = lambda url: f"Immich ({urlsplit(url).netloc or url})" if url else "Immich"
        if not sid:
            return str(source_path(self.s) or immich(self.s.immich_url))
        spec = next((x for x in self.extra_specs if x["id"] == sid), None)
        if not spec:
            return sid
        return spec.get("label") or spec.get("path") or immich(spec.get("url", ""))

    def sources_status(self, db) -> list[dict]:
        """Added sources, for the dashboard (the main one has its own panel): never the API key. db: the connection
        of the calling thread (the dashboard has its own)."""
        counts = dict(db.execute("SELECT source, count(*) FROM asset WHERE missing_at IS NULL GROUP BY source").fetchall())
        out = []
        for spec in self.extra_specs:
            c = self.extras.get(spec["id"])
            st = c.status() if c else {"errors": ["not opened"], "warnings": []}
            out.append({"id": spec["id"], "type": spec["type"], "label": self.source_label(spec["id"]),
                        "path": spec.get("path"), "url": spec.get("url"), "photos": counts.get(spec["id"], 0),
                        "writable": bool(c and c.writable), "version": st.get("version"),
                        "key_missing": spec["type"] == "immich" and not spec.get("key"),   # backup restored
                        "errors": st.get("errors", []), "warnings": st.get("warnings", [])})
        return out

    def add_source(self, spec: dict) -> dict:
        """Source added from the dashboard: an Immich account ({"type": "immich", "url", "key"}) or a folder or library
        ({"type", "path"}), with an optional label. Opened and checked first: nothing is saved if it does not answer.
        Its photos come in at the next cycle; the same source removed then added again gets its reviews back."""
        kind = spec.get("type", "")
        if not any(o["id"] == kind and o["available"] for o in available(self.s.edition)):
            raise ValueError(f"source not available here: {kind}")
        clean = {"type": kind, "label": str(spec.get("label") or "").strip()[:80]}
        if kind == "immich":
            clean["url"], clean["key"] = str(spec.get("url") or "").strip().rstrip("/"), str(spec.get("key") or "").strip()
            if not clean["url"] or not clean["key"]:
                raise ValueError("Immich address and API key required")
            if clean["url"] == self.s.immich_url and clean["key"] == self.s.immich_api_key and self.s.source == "immich":
                raise ValueError("this Immich account is already the main source")
        else:
            chosen = Path(str(spec.get("path") or "")).expanduser()
            if reason := check_path(kind, chosen):
                raise ValueError(reason)
            clean["path"] = str(chosen)
            if self.s.source == kind and source_path(self.s) == chosen:
                raise ValueError("this folder is already the main source")
        clean["id"] = extra_id(clean)
        if clean["id"] in self.extras:
            raise ValueError("source already added")
        client = make_extra(clean, self.s)
        try:
            client.check()
        except Exception:
            client.close()
            raise
        if client.errors:
            client.close()
            raise ValueError(" ; ".join(client.errors))
        with self._idle():
            # Replaced, not changed in place: the dashboard may be reading them from another thread.
            self.extras = {**self.extras, clean["id"]: client}
            self.extra_specs = [*self.extra_specs, clean]
            store.set_state(self.db, "sources", json.dumps(self.extra_specs))
        log.info("photo source added: %s %s", kind, self.source_label(clean["id"]))
        self._wake.set()   # its photos come in now rather than at the next cycle
        return {"id": clean["id"], "label": self.source_label(clean["id"]), "writable": client.writable}

    def set_source_key(self, sid: str, key: str) -> dict:
        """New API key for an added Immich account (key changed in Immich, or backup restored without the keys): checked
        first, the source keeps its id, hence its photos and their reviews."""
        spec = next((x for x in self.extra_specs if x["id"] == sid), None)
        if spec is None:
            raise KeyError(sid)
        key = key.strip()
        if spec["type"] != "immich" or not key:
            raise ValueError("API key required")
        new = {**spec, "key": key}
        client = make_extra(new, self.s)
        try:
            client.check()
        except Exception:
            client.close()
            raise
        if client.errors:
            client.close()
            raise ValueError(" ; ".join(client.errors))
        with self._idle():
            old = self.extras.get(sid)
            self.extras = {**self.extras, sid: client}
            self.extra_specs = [new if x["id"] == sid else x for x in self.extra_specs]
            store.set_state(self.db, "sources", json.dumps(self.extra_specs))
        if old:
            _close_later(old.close)
        log.info("API key changed for %s", self.source_label(sid))
        return {"id": sid, "label": self.source_label(sid), "writable": client.writable}

    def remove_source(self, sid: str) -> None:
        """Source removed from the dashboard: its photos are hidden (with their reviews, which come back if it is added
        again). What was already written in it stays there: Settings > Undo removes it first."""
        if sid not in self.extras and not any(x["id"] == sid for x in self.extra_specs):
            raise KeyError(sid)
        with self._idle():
            client = self.extras.get(sid)
            self.extras = {k: v for k, v in self.extras.items() if k != sid}
            self.extra_specs = [x for x in self.extra_specs if x["id"] != sid]
            self.scan_errors.pop(sid, None)
            store.set_state(self.db, "sources", json.dumps(self.extra_specs))
            self.db.execute("UPDATE asset SET missing_at = ? WHERE source = ? AND missing_at IS NULL", (time.time(), sid))
            self.db.commit()
            for key in ("last_scan", "last_scan_video", "last_reconcile", "gone"):
                store.set_state(self.db, self._key(key, sid), "")   # added again: everything listed again
        if client:
            _close_later(client.close)
        log.info("photo source removed: %s", sid)

    def credentials(self, url: str, api_key: str) -> tuple[str, str]:
        """(url, key) of a connection entered in the dashboard; environment values take precedence. Empty key:
        the saved key, but only for the server already set (or when the url is first set): sent to
        another url, it would go to that other server. ValueError in that case."""
        url = self.s.immich_url if self.env_immich["url"] else url.strip().rstrip("/")
        given = "" if self.env_immich["key"] else api_key.strip()
        if not given and self.s.immich_url and url != self.s.immich_url:
            raise ValueError("new address: enter the API key as well")
        return url, given or self.s.immich_api_key

    def connect(self, url: str, api_key: str) -> dict:
        """New connection from the dashboard: tested, then saved and used only if Immich answers
        and accepts the key (otherwise nothing changes). Values coming from the environment are not replaced.
        Empty key: the saved key (see credentials)."""
        try:
            url, api_key = self.credentials(url, api_key)
        except ValueError as e:
            return {"code": "key_required", "errors": [str(e)]}
        if any(x["type"] == "immich" and x.get("url") == url and x.get("key") == api_key for x in self.extra_specs):
            return {"code": "duplicate", "errors": ["this Immich account is already an added source: remove it there first"]}
        # Normal timeout (30 s): this client is then used for analysis (heavy originals), not only for the test.
        client, state = probe(url, api_key, dry_run=self.s.dry_run, timeout=30.0)
        if client is None:
            return state
        try:
            with self._idle():
                saved = {k: v for k, v in (("url", url), ("key", api_key)) if not self.env_immich[k]}
                store.set_state(self.db, "immich", json.dumps(saved))
                self.s.immich_url, self.s.immich_api_key = url, api_key
                old, self.client = self.client, client
                self._original_ok = {}
                self.check()
        except Busy:
            client.close()
            raise
        log.info("Immich %s connection saved (%s)", client.version, state["code"])
        _close_later(old.close)
        return state

    def set_dry_run(self, value: bool) -> None:
        """Desktop edition: result writing enabled from the dashboard (no environment to set)."""
        if self.s.edition != "desktop" or self.env_dry_run:
            raise ValueError("DRY_RUN is set in the environment")
        with self._idle():
            before = self.s.dry_run
            for _, c in [("", self.client), *self.extras.items()]:
                c.dry_run = bool(value)
            self.s.dry_run = bool(value)
            try:
                self.check()
            except Exception:   # source unreachable: setting unchanged, especially when enabling writes
                for _, c in [("", self.client), *self.extras.items()]:
                    c.dry_run = before
                self.s.dry_run = before
                raise
            store.set_state(self.db, "dry_run", "1" if value else "0")

    def set_source(self, source: str, path: str | None = None) -> dict:
        """Change source from the dashboard (unless the environment sets it): photo folder or
        application library depending on the source. Photos of the previous source stay in the database with their
        reviews: hidden at the next check, they come back if the user switches back."""
        if self.env_source:
            raise ValueError("source set by the environment (SOURCE, PHOTOS_DIR, CATALOG_PATH)")
        if not any(o["id"] == source and o["available"] for o in available(self.s.edition)):
            raise ValueError(f"source not available here: {source}")
        with self._idle():
            where = SOURCES[source]["kind"]
            before = (self.s.source, self.s.photos_dir, self.s.catalog_path)
            if where != "server":
                chosen = Path(path or "").expanduser()
                if reason := check_path(source, chosen):
                    raise ValueError(reason)
                if any(x["type"] == source and Path(x.get("path", "")) == chosen for x in self.extra_specs):
                    raise ValueError("this folder is already an added source: remove it there first")
                if where == "folder":
                    self.s.photos_dir = chosen
                else:
                    self.s.catalog_path = chosen
            self.s.source = source
            old = self.client
            try:
                self.client = make_source(self.s)
                self.check()
            except Exception:   # source unreachable: stay on the previous one, nothing is saved
                if self.client is not old:
                    self.client.close()
                self.client = old
                self.s.source, self.s.photos_dir, self.s.catalog_path = before
                raise
            store.set_state(self.db, "source", json.dumps({"source": source, "photos_dir": str(self.s.photos_dir),
                                                           "catalog_path": str(self.s.catalog_path or "")}))
            _close_later(old.close)
            for key in ("last_scan", "last_scan_video", "last_reconcile", "gone"):
                store.set_state(self.db, key, "")   # new source: list everything again at the next cycle
        log.info("photo source: %s %s", source, source_path(self.s) or self.s.immich_url)
        return {"source": source, "writable": self.client.writable, **self.client.status()}
