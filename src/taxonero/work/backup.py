"""Daily copy of the database, without the network cache or the keys."""

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .. import store
from .common import Interrupted, log


class BackupPart:
    def backup(self, force: bool = False) -> Path | None:
        """Copy of today's database in DATA_DIR/backups (one per day, the BACKUP_KEEP most recent kept).
        Consistent copy even during analysis (VACUUM INTO), stripped of the network caches that can be downloaded
        again: GBIF/Wikidata responses and range maps. Without the Immich API key either (to be entered again in the
        dashboard after a restore). Restore: stop the service, copy the chosen file over
        DATA_DIR/taxonero.sqlite, restart."""
        keep = self.s.backup_keep
        today = datetime.now().strftime("%Y-%m-%d")
        if keep <= 0 or (not force and store.get_state(self.db, "last_backup") == today):
            return None
        folder = self.s.data_dir / "backups"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._private_backups()
        dest, tmp = folder / f"taxonero-{today}.sqlite", folder / f".taxonero-{today}.tmp"
        tmp.unlink(missing_ok=True)   # left by a crash today: too recent for _private_backups
        try:
            self._write_backup(tmp)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        for old in sorted(folder.glob("taxonero-*.sqlite"))[:-keep]:
            old.unlink()
        store.set_state(self.db, "last_backup", today)
        log.info("backup: %s (%d KB)", dest.name, dest.stat().st_size // 1024)
        return dest

    def _private_backups(self) -> None:
        """Backups readable by their owner only, those of earlier versions included; temporary files of a backup cut
        short deleted (they hold the API keys), unless recent: the service may be writing it while a command (taxonero
        scan…) starts. A folder that belongs to someone else is left as it is."""
        folder = self.s.data_dir / "backups"
        if not folder.is_dir():
            return
        def unlink_old(f: Path) -> None:
            if time.time() - f.stat().st_mtime > 3600:
                f.unlink()
        for f, fix in [*((f, unlink_old) for f in folder.glob(".taxonero-*.tmp*")), (folder, lambda p: p.chmod(0o700)),
                       *((f, lambda p: p.chmod(0o600)) for f in folder.glob("taxonero-*.sqlite"))]:
            try:
                fix(f)
            except OSError as e:
                log.warning("backups readable by others, permissions not changed: %s", e)

    def _write_backup(self, tmp: Path) -> None:
        """Copy of the database in tmp, without the API keys nor the caches."""
        os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))   # before SQLite, which would follow the umask
        self.db.commit()
        self.db.execute("VACUUM INTO ?", (str(tmp),))
        with closing(sqlite3.connect(tmp)) as copy:
            for table in ("http_cache", "taxon_range"):
                if copy.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
                    copy.execute(f"DELETE FROM {table}")
            copy.execute("DELETE FROM state WHERE key = 'immich'")   # the API key does not travel with backups
            # Nor those of the added Immich accounts: kept without their key, to be entered again (Settings > Other sources).
            row = copy.execute("SELECT value FROM state WHERE key = 'sources'").fetchone()
            specs = json.loads(row[0] or "[]") if row else []
            if any(x.get("key") for x in specs):
                copy.execute("UPDATE state SET value = ? WHERE key = 'sources'",
                             (json.dumps([{**x, "key": ""} if x.get("key") else x for x in specs]),))
            copy.execute("DELETE FROM inferred")   # AI results waiting for the check: made again after a restore
            copy.commit()
            copy.execute("VACUUM")

    def _checkpoint(self) -> None:
        """Safe stopping point of the cycle (nothing half written): Interrupted if a setting is waiting (_idle). Reaching a
        stopping point proves the cycle is progressing: /healthz counts it as activity (long synchronisation,
        daily check), without which the container would turn "unhealthy" in the middle of the work."""
        self.last_activity = time.time()
        if self._stop.is_set():
            raise Interrupted()
