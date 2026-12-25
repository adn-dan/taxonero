"""Scan of the sources: new and changed photos, photos that are gone."""

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from .. import store
from .common import DAILY, Interrupted, log

# The marker of a scan is set this long before its start: a photo changed in the source while it was being listed, or
# a clock a little ahead of the source's, would otherwise be missed for good (listing a photo again changes nothing).
SCAN_OVERLAP = 120
# Photos missing at once from a source beyond which they are not hidden without asking; looked at again every hour.
GONE_MIN, GONE_SHARE, GONE_CHECK = 20, 0.2, 3600
SCAN_BATCH = 200   # photos of a scan written together


class ScanPart:
    def mark_missing(self, asset_id: str, db: sqlite3.Connection | None = None) -> None:
        """Photo not found: hidden. Not when its whole folder is gone or empty (not mounted?): left for the daily check,
        which asks if there are many (_too_many_gone), and not tried again in this cycle."""
        db = db or self.db
        try:
            unplugged = getattr(self.client_for(asset_id), "unplugged", lambda aid: False)(asset_id)
        except FileNotFoundError:   # removed source
            unplugged = False
        if unplugged:
            self._refused[asset_id] = self._cycle
            log.info("photo %s not found, nor anything else in its folder (not mounted?): left for the daily check", asset_id)
            return
        log.info("photo %s missing from Immich (deleted or in the trash): hidden", asset_id)
        db.execute("UPDATE asset SET missing_at = ? WHERE asset_id = ?", (time.time(), asset_id))
        db.commit()

    def kinds(self) -> tuple[str, ...]:
        return ("IMAGE", "VIDEO") if self.s.analyze_videos else ("IMAGE",)

    def scan(self) -> int:
        """Fetch the assets new or changed since the last scan, source after source. One marker per type and per
        source: enabling videos later fetches all of them at the next cycle. A source that does not answer is
        skipped (logged, in the cycle report) and the others go on; if every source fails, the error is raised."""
        n, errors = 0, []
        sources = self.all_sources()
        # Progress: files walked out of the total when every source is a file source (known in advance), otherwise a
        # counter of the photos received (Immich gives no total for "changed since").
        walked = all(hasattr(c, "count_files") for _, c in sources)
        if walked:
            total = 0
            for sid, c in sources:
                try:
                    total += c.count_files()
                except Exception:   # unreachable: reported by its scan below
                    pass
            self.progress["total"] = total
        for sid, client in sources:
            try:
                n += self._scan_source(sid, client, walked)
            except Interrupted:
                raise
            except Exception as e:
                self.db.rollback()
                if len(sources) == 1:
                    raise
                log.warning("source %s not read: %s", self.source_label(sid), e)
                errors.append(e)
                self.scan_errors[sid] = str(e)
            else:
                self.scan_errors.pop(sid, None)
        if errors and len(errors) == len(sources):
            raise errors[0]
        return n

    def _scan_source(self, sid: str, client, walked: bool) -> int:
        n = 0
        if walked:
            client.on_file = self._tick
        try:
            for kind in self.kinds():
                key = self._key("last_scan" if kind == "IMAGE" else "last_scan_video", sid)
                since = store.get_state(self.db, key)
                started = (datetime.now(timezone.utc) - timedelta(seconds=SCAN_OVERLAP)).isoformat().replace("+00:00", "Z")
                batch: list[dict] = []
                try:
                    for a in client.iter_assets(updated_after=since or None, kind=kind, with_people=True):
                        batch.append(a)
                        if len(batch) >= SCAN_BATCH:
                            n += self._save_assets(batch, sid)
                        # Stopping point; marker not advanced: the next scan picks these photos up again.
                        self._checkpoint() if walked else self._tick()
                finally:   # stopped or cut: what was received is kept
                    n += self._save_assets(batch, sid)
                store.set_state(self.db, key, started)
        finally:
            if walked:
                client.on_file = None
        return n

    def _save_assets(self, batch: list[dict], sid: str) -> int:
        """Write a batch of scanned photos (emptied), number of new or changed ones. In one go, once received: no write
        transaction left open during the network or ExifTool calls of the source, it would block the dashboard."""
        n = 0
        for a in batch:
            if store.upsert_asset(self.db, a, with_people=True, source=sid):
                n += 1
            if sid:
                self._owner[a["id"]] = sid
        self.db.commit()
        batch.clear()
        return n

    def reconcile(self, force: bool = False) -> dict | None:
        """Once a day: full list of the photos of each source (without EXIF, hence light) to spot those deleted or
        moved to the trash. They are hidden, not erased: a restored photo comes back with its reviews. Also reads
        the people of each photo again: Immich recognises faces after import, without changing the modification
        date that scan() follows. A source that did not answer at this cycle's scan is left for the next one."""
        out: dict | None = None
        for sid, client in self.all_sources():
            if sid in self.scan_errors:
                continue
            r = self._reconcile_source(sid, client, force)
            if r:
                out = {k: (out or {}).get(k, 0) + v for k, v in r.items()}
        return out

    def _too_many_gone(self, sid: str, gone: list[str], of: int, empty: bool) -> bool:
        """A large part of the photos missing at once (sub-folder not mounted, library moved) is not taken for a deletion:
        nothing is hidden, the dashboard says so and asks (accept_gone). So does a source that lists no
        photo at all (empty), however few it had. The answer is for the number of photos shown: more of them since, and it
        asks again. Videos no longer listed since they were disabled do not count."""
        key, ok = self._key("gone", sid), self._key("gone_ok", sid)
        if gone and not self.s.analyze_videos:
            videos = {r[0] for r in self.db.execute("SELECT asset_id FROM asset WHERE source = ? AND kind = 'VIDEO'", (sid,))}
            gone = [a for a in gone if a not in videos]
        many = empty or (len(gone) >= GONE_MIN and len(gone) > of * GONE_SHARE)
        abnormal = bool(gone) and many and len(gone) > int(store.get_state(self.db, ok) or 0)
        store.set_state(self.db, ok, "")
        store.set_state(self.db, key, json.dumps({"n": len(gone), "of": of}) if abnormal else "")
        if abnormal:
            log.warning("%s: %d of %d photos missing at once, none hidden. Folder not mounted? If they were deleted, "
                        "confirm it in Settings", self.source_label(sid), len(gone), of)
        return abnormal

    def gone_waiting(self, db) -> list[dict]:
        """Sources whose missing photos wait for an answer (see _too_many_gone)."""
        return [{"id": sid, "label": self.source_label(sid) or self.s.source, **json.loads(v)}
                for sid, _ in self.all_sources() if (v := store.get_state(db, self._key("gone", sid)))]

    def accept_gone(self, sid: str, db) -> None:
        """The missing photos were deleted: hidden at the next cycle."""
        if sid not in dict(self.all_sources()):
            raise KeyError(sid)
        waiting = json.loads(store.get_state(db, self._key("gone", sid)) or "{}")
        store.set_state(db, self._key("gone_ok", sid), str(waiting.get("n", 0)))
        store.set_state(db, self._key("last_reconcile", sid), "")
        self._wake.set()

    def _reconcile_source(self, sid: str, client, force: bool) -> dict | None:
        key = self._key("last_reconcile", sid)
        last = float(store.get_state(self.db, key) or 0)
        # Database from before people were counted: one pass right away, without waiting for the next day.
        unknown = self.db.execute("SELECT 1 FROM asset WHERE people IS NULL AND missing_at IS NULL AND source = ? "
                                  "AND (? OR kind IS NOT 'VIDEO') LIMIT 1", (sid, self.s.analyze_videos)).fetchone()
        if not force and not unknown and time.time() - last < DAILY:
            return None
        self._step("reconcile")
        # Videos disabled: they are not listed, hence hidden like missing photos.
        listed = {}
        for kind in self.kinds():
            for a in client.iter_assets(with_exif=False, size=1000, kind=kind, with_people=True):
                self._tick()   # counter of the photos listed (no total known in advance)
                listed[a["id"]] = len(a.get("people") or [])
        present = listed.keys()
        local = {r["asset_id"]: r["missing_at"] for r in self.db.execute("SELECT asset_id, missing_at FROM asset WHERE source = ?", (sid,))}
        gone = [a for a, m in local.items() if a not in present and m is None]
        if self._too_many_gone(sid, gone, sum(m is None for m in local.values()), empty=not present):
            store.set_state(self.db, key, str(time.time() - DAILY + GONE_CHECK))
            return None
        back = [a for a, m in local.items() if a in present and m is not None]
        now = time.time()
        self.db.executemany("UPDATE asset SET missing_at = ? WHERE asset_id = ?", [(now, a) for a in gone])
        self.db.executemany("UPDATE asset SET missing_at = NULL WHERE asset_id = ?", [(a,) for a in back])
        self.db.executemany("UPDATE asset SET people = ? WHERE asset_id = ? AND source = ? AND people IS NOT ?",
                            [(n, a, sid, n) for a, n in listed.items()])
        self.db.commit()
        store.set_state(self.db, key, str(now))
        if gone or back:
            log.info("photos missing from %s: %d, back: %d", self.source_label(sid), len(gone), len(back))
        return {"missing": len(gone), "back": len(back)}
