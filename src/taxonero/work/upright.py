"""Boxes of the RAW photos that 0.5.6 and earlier showed lying down, turned with the picture. Once per box."""

import os
from datetime import datetime

from .. import store
from ..sources.files import turned_box
from ..store import RAW_EXT
from .common import log

IS_RAW = " OR ".join(f"a.file_name LIKE '%.{x}'" for x in sorted(RAW_EXT))


class UprightPart:
    def _note_raw_boxes(self) -> None:
        """First start of this version on this database: the boxes of the RAW photos as they are (raw_box). Which photos
        were lying is only known by reading the files, perhaps out of reach for now: see turn_raw_boxes. AI results
        waiting for the check hold boxes too: deleted, made again."""
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")   # the service and a command may start together
        if store.get_state(self.db, "raw_upright") is None:
            self.db.execute("INSERT OR REPLACE INTO raw_box SELECT d.id, d.asset_id, d.created_at, d.x, d.y, d.w, d.h FROM detection d "
                            f"JOIN asset a ON a.asset_id = d.asset_id WHERE d.x IS NOT NULL AND ({IS_RAW})")
            for sid in ["", *(x["id"] for x in self.extra_specs)]:
                if self.source_type(sid) != "immich":   # Immich makes its previews itself
                    self.db.execute(f"DELETE FROM inferred WHERE asset_id IN (SELECT asset_id FROM asset a WHERE source = ? AND ({IS_RAW}))", (sid,))
            self.db.execute("INSERT INTO state VALUES ('raw_upright', '1')")
        self.db.commit()

    def turn_raw_boxes(self, asset_id: str | None = None) -> int:
        """Boxes noted by _note_raw_boxes turned, for the photos (or this one) whose file can be read; the others wait.
        Number of boxes turned. Photo by photo, the box and its note in the same transaction: stopped anywhere, it goes
        on where it was. The database is saved before the first one."""
        ids = [r[0] for r in self.db.execute("SELECT DISTINCT asset_id FROM raw_box WHERE ? IS NULL OR asset_id = ?", (asset_id, asset_id))]
        n, files = 0, []
        for aid in ids:
            self.db.commit()
            if asset_id is None:   # one photo: asked for by the user, outside the cycle
                self._checkpoint()
            try:
                lying = getattr(self.client_for(aid), "was_lying", None)
                turn = lying(aid) if lying else None
            except FileNotFoundError:   # removed source
                continue
            except Exception as e:
                log.info("photo %s not read, its boxes wait: %s", aid, e)
                continue
            if turn is None:
                continue
            if turn and store.get_state(self.db, "raw_backup") is None:
                self._backup_before_turn()
            done = self._turn_photo(aid, turn)
            if done:
                n += done
                files.append(self.db.execute("SELECT file_name FROM asset WHERE asset_id = ?", (aid,)).fetchone()[0])
        if n:
            log.warning("%d box(es) turned with their picture, on %d RAW photo(s) that earlier versions showed lying down. Species "
                        "and reviews unchanged; if a species is wrong, select the photo in Photos, then More > Re-analyse. Files: %s%s",
                        n, len(files), ", ".join(files[:50]), "…" if len(files) > 50 else "")
        return n

    def _turn_photo(self, aid: str, turn: int) -> int:
        n = 0
        try:
            self.db.execute("BEGIN IMMEDIATE")
            if turn:
                # Same box as noted: neither moved since, nor a new one with the id of a deleted one.
                for r in self.db.execute("SELECT d.id, d.x, d.y, d.w, d.h FROM detection d JOIN raw_box b ON b.id = d.id AND b.asset_id = d.asset_id "
                                         "AND b.created_at IS d.created_at AND b.x = d.x AND b.y = d.y AND b.w = d.w AND b.h = d.h "
                                         "WHERE b.asset_id = ?", (aid,)).fetchall():
                    self.db.execute("UPDATE detection SET x = ?, y = ?, w = ?, h = ? WHERE id = ?", (*turned_box(turn, *r[1:]), r["id"]))
                    n += 1
            self.db.execute("DELETE FROM raw_box WHERE asset_id = ?", (aid,))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        return n

    def _backup_before_turn(self) -> None:
        """Copy of the database, even with the daily backups off, and not removed with the old ones. An error (disk full)
        is raised: nothing is turned without it."""
        folder = self.s.data_dir / "backups"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest = folder / f"before-raw-turn-{datetime.now():%Y-%m-%d-%H%M%S}.sqlite"
        tmp = folder / f".taxonero-before-raw-turn-{os.getpid()}.tmp"
        tmp.unlink(missing_ok=True)
        try:
            self._write_backup(tmp)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        store.set_state(self.db, "raw_backup", dest.name)
        log.info("database saved before turning the boxes of RAW photos: %s", dest.name)
