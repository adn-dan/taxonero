"""Base of the "file" sources: photos on disk, results in an XMP file next to each one ("sidecar").

Reading: files and metadata (date, GPS, camera) through ExifTool. Writing, without ever touching the photos:
- hierarchical keywords (XMP-lr:HierarchicalSubject, "Nature|Aves|Paridae|Great tit") and the
  last level as a plain keyword (XMP-dc:Subject) for applications without hierarchy;
- description (XMP-dc:Description), with the same delimited block as with Immich.

Each source specifies where the files come from (a folder, the library of an application) and the name of the sidecars
its application reads: _files, _resolve, _sidecars, and _check_source for the state. Same interface as ImmichClient
(see sources/__init__.py): "tags" are identified by their value ("Nature/Aves/…") and assets by a
stable identifier derived from the file key (path relative to the folder, or absolute for a library). Videos
are not supported.
"""

import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps

from ..store import RAW_EXT
from .exiftool import INSTALL_HINT, NO_WINDOW, ExifTool, available, command, escape

log = logging.getLogger(__name__)

IMAGE_EXT = {"jpg", "jpeg", "png", "webp", "tif", "tiff", "heic", "heif"} | RAW_EXT
READ_TAGS = ["DateTimeOriginal", "CreateDate", "GPSLatitude", "GPSLongitude", "Make", "Model", "LensModel",
             "ImageWidth", "ImageHeight", "Orientation"]
ORIENTATION = 0x0112   # EXIF tag, and what each of its values asks for (same as ImageOps.exif_transpose)
_T = Image.Transpose
TRANSPOSE = {2: _T.FLIP_LEFT_RIGHT, 3: _T.ROTATE_180, 4: _T.FLIP_TOP_BOTTOM, 5: _T.TRANSPOSE, 6: _T.ROTATE_270,
             7: _T.TRANSVERSE, 8: _T.ROTATE_90}
SIZES = {"thumbnail": 250, "preview": 1440}   # short side, like Immich thumbnails and previews
KEYWORD_FIELDS = ("lr:HierarchicalSubject", "dc:Subject")   # XMP fields of a tag: the whole of it, its last level
NAMESPACE = uuid.UUID("6f1c2b8e-6a7d-4a43-9d8e-4f3e5c2a1b90")

try:   # HEIC (iPhone): optional plugin
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _taken(meta: dict) -> str | None:
    """Capture date, camera time (without time zone), in ISO format."""
    for k in ("DateTimeOriginal", "CreateDate"):
        v = str(meta.get(k) or "")
        if len(v) >= 19 and v[:4].isdigit() and not v.startswith("0000"):
            return f"{v[:4]}-{v[5:7]}-{v[8:10]}T{v[11:19]}"
    return None


WINDOWS = sys.platform == "win32"


def same_file(path: str) -> str:
    """Path comparable with ExifTool's SourceFile, which on Windows replaces \\ with /."""
    return path.replace("\\", "/") if WINDOWS else path


def is_image(name: str) -> bool:
    return name.rpartition(".")[2].lower() in IMAGE_EXT and not name.startswith(".")


def is_raw(p: Path) -> bool:
    return p.suffix.lower().lstrip(".") in RAW_EXT


def _raw_turn(im: Image.Image, meta: dict) -> int:
    """Orientation of the RAW its embedded preview has to be given, 0 if none: a preview with an orientation of its own
    follows it, and the camera may have turned it already (portrait preview of a sensor read in landscape). 0.5.6 and
    earlier did not make this turn."""
    turned = meta.get("Orientation")
    w, h = meta.get("ImageWidth") or 3, meta.get("ImageHeight") or 2
    if turned not in TRANSPOSE or im.getexif().get(ORIENTATION) or (turned >= 5 and (im.width - im.height) * (w - h) < 0):
        return 0
    return turned


def _upright(im: Image.Image, meta: dict) -> Image.Image:
    """Preview embedded in a RAW, turned as the camera was."""
    turn = _raw_turn(im, meta)
    return im.transpose(TRANSPOSE[turn]) if turn else ImageOps.exif_transpose(im)


def turned_box(turn: int, x: float, y: float, w: float, h: float) -> tuple[float, float, float, float]:
    """Normalised box of a picture, on the same picture after TRANSPOSE[turn]."""
    right, below = max(0.0, 1 - x - w), max(0.0, 1 - y - h)   # margins on the other two sides
    return {2: (right, y, w, h), 3: (right, below, w, h), 4: (x, below, w, h), 5: (y, x, h, w), 6: (below, x, h, w),
            7: (below, right, h, w), 8: (y, right, h, w)}[turn]


def ext_sidecar(p: Path) -> Path:
    """photo.nef.xmp (darktable, digiKam)."""
    return p.with_name(p.name + ".xmp")


def std_sidecar(p: Path) -> Path:
    """photo.xmp (Lightroom Classic, Capture One, Bridge, RapidRAW); photo.XMP if it already exists under that name."""
    upper = p.with_suffix(".XMP")
    return upper if upper.exists() and not p.with_suffix(".xmp").exists() else p.with_suffix(".xmp")


def first_existing(paths: Iterable[Path]) -> Path | None:
    return next((p for p in paths if p.is_file()), None)


def open_readonly(path: Path) -> sqlite3.Connection:
    """Database of another application, read-only (never modified)."""
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


class FileSource:
    name = ""
    label = ""          # name shown as the "version" of the source
    write_gap = 0.0     # no write race as with Immich

    def __init__(self, root: Path, data_dir: Path, dry_run: bool = True, sid: str = ""):
        self.root = Path(root)   # photo folder, or library file of the application
        self.dry_run = dry_run
        # Added source (sid: its id, '' for the main one): its own file list, and photo ids of its own, otherwise two
        # folders that both hold a "IMG_0001.jpg" would give it the same id.
        self.sid = sid
        self.version: str | None = None
        self.writable = False
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.thumbs = Path(data_dir) / "local-thumbs"
        self.db = sqlite3.connect(Path(data_dir) / f"{self.name}-source{'-' + sid if sid else ''}.sqlite", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS file (asset_id TEXT PRIMARY KEY, path TEXT UNIQUE, size INTEGER, mtime INTEGER, meta TEXT);
            CREATE TABLE IF NOT EXISTS tag (value TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS tag_asset (value TEXT, asset_id TEXT, PRIMARY KEY (value, asset_id));
            -- Keywords found in an XMP file (its name) when a tag was first set on the photo: the user's, never removed.
            -- Tags set by 0.5.6 and earlier have none: whose keyword it was is unknown, it is removed with the tag.
            CREATE TABLE IF NOT EXISTS user_keyword (asset_id TEXT, sidecar TEXT, field TEXT, value TEXT,
                                                     PRIMARY KEY (asset_id, sidecar, field, value));
        """)
        self._forget_lying_raws()
        self._lock = threading.Lock()
        self.et = ExifTool()
        self.on_file = None   # called for each file walked (scan progress)
        self._odd_names: set[str] = set()

    def _forget_lying_raws(self) -> None:
        """Once: 0.5.6 and earlier ignored the orientation of the RAW files, their thumbnails are made again. The boxes are
        turned by the worker (work/upright.py). user_version: 0 as these versions leave it, 2 once done; 1 comes from a
        development version, which showed the photos upright without turning the boxes: which ones were placed since is
        unknown, they are left alone."""
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        self._boxes_unsure = version == 1
        if version:
            return
        for r in self.db.execute("SELECT asset_id, path FROM file").fetchall():
            if is_raw(Path(r["path"])):
                for side in SIZES.values():
                    (self.thumbs / f"{r['asset_id']}-{side}.jpg").unlink(missing_ok=True)
        self.db.execute("PRAGMA user_version = 2")
        self.db.commit()

    # -- to be specified by each source --------------------------------------------------------------------------

    def _files(self) -> Iterable[tuple[str, Path]]:
        """(key, path) of each photo."""
        raise NotImplementedError

    def _resolve(self, key: str) -> Path:
        raise NotImplementedError

    def _sidecars(self, p: Path) -> list[Path]:
        """XMP files of the photo, to write (created if missing); the first existing one is read back."""
        raise NotImplementedError

    def _check_source(self) -> bool:
        """Folder or library usable (otherwise self.errors); application settings in self.warnings.
        Return True if the XMP files can be written."""
        raise NotImplementedError

    # -- state ------------------------------------------------------------------------------------------------

    def check(self) -> bool:
        self.errors, self.warnings = [], []
        if not available():
            self.errors.append(f"ExifTool not found: {INSTALL_HINT}")
        can_write = self._check_source()
        self.version = self.label
        self.writable = not self.errors and can_write
        return self.writable

    def status(self) -> dict:
        return {"version": self.version, "errors": self.errors, "warnings": self.warnings, "path": str(self.root)}

    def close(self) -> None:
        self.et.close()
        self.db.close()

    def link(self, asset_id: str) -> str | None:
        return None

    # -- files ------------------------------------------------------------------------------------------------

    def _usable(self):
        """Photos of the source, without those whose name holds a line break: ExifTool takes its arguments one per
        line, so such a name cannot be passed to it (and would stop the whole batch). Reported once each."""
        for key, p in self._files():
            if "\n" in key or "\r" in key or "\n" in str(p) or "\r" in str(p):
                if key not in self._odd_names:
                    self._odd_names.add(key)
                    log.warning("photo skipped, line break in its name: %r", str(p))
                continue
            yield key, p

    def unplugged(self, asset_id: str) -> bool:
        """Folder of the photo gone or empty: not mounted, perhaps, rather than a deleted photo."""
        p = self._path(asset_id)
        try:
            return p is not None and next(p.parent.iterdir(), None) is None
        except OSError:
            return True

    def count_files(self) -> int:
        """Number of photos of the source (scan progress), without reading their metadata."""
        return sum(1 for _ in self._usable())

    def _walk(self):
        for key, p in self._usable():
            if self.on_file:   # scan progress (Worker.scan), also for unchanged files
                self.on_file()
            try:
                st = p.stat()
            except OSError:
                continue
            yield key, st.st_size, st.st_mtime_ns

    def asset_id(self, key: str) -> str:
        return str(uuid.uuid5(NAMESPACE, f"{self.sid}:{key}" if self.sid else key))

    def _path(self, asset_id: str) -> Path | None:
        with self._lock:
            r = self.db.execute("SELECT path FROM file WHERE asset_id = ?", (asset_id,)).fetchone()
        return self._resolve(r["path"]) if r else None

    def _asset(self, key: str, size: int, mtime: int, meta: dict) -> dict:
        w, h = meta.get("ImageWidth"), meta.get("ImageHeight")
        if meta.get("Orientation") in (5, 6, 7, 8):
            w, h = h, w
        return {"id": self.asset_id(key), "checksum": f"{size}:{mtime}", "originalFileName": key.rpartition("/")[2],
                "type": "IMAGE", "people": [], "updatedAt": _iso(mtime / 1e9),
                "exifInfo": {"dateTimeOriginal": _taken(meta), "latitude": meta.get("GPSLatitude"),
                             "longitude": meta.get("GPSLongitude"), "make": meta.get("Make"), "model": meta.get("Model"),
                             "lensModel": meta.get("LensModel"), "exifImageWidth": w, "exifImageHeight": h}}

    def iter_assets(self, updated_after: str | None = None, size: int = 250, with_exif: bool = True,
                    kind: str = "IMAGE", with_people: bool = False):
        """Photos of the source. updated_after: only those whose file changed since the last pass
        (everything otherwise). with_exif=False: fast list without reading the metadata (deletion check)."""
        if kind != "IMAGE":
            return
        with self._lock:
            # Empty metadata: never read (ExifTool always returns at least SourceFile), for instance on Windows
            # before 0.1.2: read again at the next pass.
            known = {r["path"]: (r["size"], r["mtime"])
                     for r in self.db.execute("SELECT path, size, mtime FROM file WHERE meta IS NOT NULL AND meta != '{}'")}
        batch = []
        for key, sz, mt in self._walk():
            if not with_exif:
                yield {"id": self.asset_id(key), "people": []}
                continue
            if updated_after is not None and known.get(key) == (sz, mt):
                continue
            batch.append((key, sz, mt))
            if len(batch) >= 200:
                yield from self._read(batch)
                batch = []
        yield from self._read(batch)

    def _read(self, batch: list[tuple]):
        paths = {key: str(self._resolve(key)) for key, _, _ in batch}
        found = {same_file(m.get("SourceFile") or ""): m for m in self.et.read(list(paths.values()), READ_TAGS)}
        metas = {p: found[same_file(p)] for p in paths.values() if same_file(p) in found}
        rows = [(self.asset_id(key), key, sz, mt, json.dumps(metas.get(paths[key], {}))) for key, sz, mt in batch]
        self._save_files([(*r[:4], None) for r in rows])   # path known, but not read yet for iter_assets
        for key, sz, mt in batch:
            yield self._asset(key, sz, mt, metas.get(paths[key], {}))
        self._save_files(rows)   # once received: a scan stopped in between reads them again

    def _save_files(self, rows: list[tuple]) -> None:
        with self._lock:
            self.db.executemany("INSERT OR REPLACE INTO file VALUES (?, ?, ?, ?, ?)", rows)
            self.db.commit()

    def get_asset(self, asset_id: str, missing_ok: bool = False) -> dict | None:
        """Photo with its current keywords and description (XMP file)."""
        p = self._path(asset_id)
        if p is None or not p.exists():
            if missing_ok:
                return None
            raise FileNotFoundError(asset_id)
        st = p.stat()
        with self._lock:
            r = self.db.execute("SELECT path, meta FROM file WHERE asset_id = ?", (asset_id,)).fetchone()
        a = self._asset(r["path"], st.st_size, st.st_mtime_ns, json.loads(r["meta"] or "{}"))
        side = first_existing(self._sidecars(p))
        tags, desc, updated = [], "", st.st_mtime
        if side:
            x = (self.et.read([str(side)], ["XMP-lr:HierarchicalSubject", "XMP-dc:Description"]) or [{}])[0]
            hs = x.get("HierarchicalSubject") or []
            tags = [{"id": v, "value": v} for v in ([hs] if isinstance(hs, str) else hs) for v in [v.replace("|", "/")]]
            desc = str(x.get("Description") or "")
            updated = max(updated, side.stat().st_mtime)
        a["tags"], a["exifInfo"]["description"], a["updatedAt"] = tags, desc, _iso(updated)
        return a

    # -- images ----------------------------------------------------------------------------------------------

    def _embedded(self, p: Path) -> Image.Image:
        """The largest JPEG embedded in a RAW by the camera, as it is."""
        for tag in ("JpgFromRaw", "PreviewImage", "OtherImage"):
            if out := self._binary(p, tag):
                return Image.open(io.BytesIO(out))
        raise ValueError(f"RAW without an embedded preview: {p.name}")

    def _image(self, p: Path, meta: dict | None = None) -> Image.Image:
        """Image of the file; of a RAW, upright. meta: metadata already read, if any (READ_TAGS)."""
        if not is_raw(p):
            return Image.open(p)
        im = self._embedded(p)
        return _upright(im, meta or (self.et.read([str(p)], READ_TAGS) or [{}])[0])

    def was_lying(self, asset_id: str) -> int | None:
        """Turn (see turned_box) between the picture 0.5.6 and earlier showed and the one shown now, 0 if it is the same.
        None: photo not known here, or file out of reach."""
        p = self._path(asset_id)
        if p is None or not p.is_file():
            return None
        if not is_raw(p) or self._boxes_unsure:
            return 0
        meta = self._meta(asset_id) or (self.et.read([str(p)], READ_TAGS) or [{}])[0]
        return _raw_turn(self._embedded(p), meta) if meta.get("Orientation") in TRANSPOSE else 0

    def _meta(self, asset_id: str) -> dict:
        with self._lock:
            r = self.db.execute("SELECT meta FROM file WHERE asset_id = ?", (asset_id,)).fetchone()
        return json.loads((r and r["meta"]) or "{}")

    def _binary(self, p: Path, tag: str) -> bytes | None:
        r = subprocess.run([*(command() or ["exiftool"]), "-b", f"-{tag}", str(p)], capture_output=True, timeout=60, **NO_WINDOW)
        return r.stdout or None

    def thumbnail(self, asset_id: str, size: str = "preview") -> bytes:
        """Thumbnail (250 px) or preview (1440 px on the short side), as JPEG, cached as long as the file does not
        change."""
        p = self._path(asset_id)
        if p is None or not p.exists():
            raise FileNotFoundError(asset_id)
        side = SIZES.get(size, SIZES["preview"])
        cache = self.thumbs / f"{asset_id}-{side}.jpg"
        if cache.exists() and cache.stat().st_mtime >= p.stat().st_mtime:
            return cache.read_bytes()
        im = ImageOps.exif_transpose(self._image(p, self._meta(asset_id))).convert("RGB")
        if min(im.size) > side:
            k = side / min(im.size)
            im = im.resize((round(im.width * k), round(im.height * k)), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
        self.thumbs.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(f"{cache.name}.{uuid.uuid4().hex}.tmp")   # unique: several requests for the same thumbnail
        tmp.write_bytes(buf.getvalue())
        tmp.replace(cache)
        return buf.getvalue()

    def original(self, asset_id: str) -> bytes:
        p = self._path(asset_id)
        if p is None or not p.exists():
            raise FileNotFoundError(asset_id)
        if is_raw(p):
            buf = io.BytesIO()
            self._image(p, self._meta(asset_id)).convert("RGB").save(buf, "JPEG", quality=95)
            return buf.getvalue()
        return p.read_bytes()

    # -- writing (XMP files) ------------------------------------------------------------------------------

    def _write(self, asset_id: str, assignments: list[str]) -> None:
        if self.dry_run:
            return
        p = self._path(asset_id)
        if p is None:
            raise FileNotFoundError(asset_id)
        for side in self._sidecars(p):
            self.et.write(str(side), assignments)

    @staticmethod
    def _xmp(value: str) -> tuple[str, str]:
        """Tag "Nature/Aves/…" -> (XMP hierarchy "Nature|Aves|…", last level)."""
        parts = [x.replace("|", "-") for x in value.split("/")]
        return "|".join(parts), parts[-1]

    def list_tags(self) -> list[dict]:
        with self._lock:
            return [{"id": r["value"], "value": r["value"]} for r in self.db.execute("SELECT value FROM tag")]

    def upsert_tags(self, values: list[str]) -> list[dict]:
        if not self.dry_run:
            with self._lock:
                # Like Immich, also creates the parent levels.
                self.db.executemany("INSERT OR IGNORE INTO tag VALUES (?)",
                                    [(v.rsplit("/", i)[0],) for v in values for i in range(v.count("/") + 1)])
                self.db.commit()
        return [{"id": v, "value": v} for v in values]

    def _keywords(self, side: Path) -> dict[str, list[str]]:
        """Keywords of an XMP file, per field written here."""
        x = (self.et.read([str(side)], [f"XMP-{f}" for f in KEYWORD_FIELDS]) or [{}])[0] if side.is_file() else {}
        found = {f: x.get(f.partition(":")[2]) or [] for f in KEYWORD_FIELDS}
        return {f: [str(v) for v in (vs if isinstance(vs, list) else [vs])] for f, vs in found.items()}

    def _tags_of(self, asset_id: str) -> set[str]:
        """Tags set here on the photo."""
        with self._lock:
            return {r["value"] for r in self.db.execute("SELECT value FROM tag_asset WHERE asset_id = ?", (asset_id,))}

    def _written_as(self, values: Iterable[str]) -> set[tuple[str, str]]:
        """(field, keyword) of each of these tags."""
        return {pair for v in values for pair in zip(KEYWORD_FIELDS, self._xmp(v))}

    def bulk_tag(self, tag_ids: list[str], asset_ids: list[str]) -> None:
        """Only the missing keywords are written. One already there while no tag of ours put it is the user's."""
        if self.dry_run:
            return
        for aid in asset_ids:
            if (p := self._path(aid)) is None:
                raise FileNotFoundError(aid)
            ours, todo = self._written_as(self._tags_of(aid)), []
            wanted = sorted(self._written_as(tag_ids))
            found = [(side, self._keywords(side)) for side in self._sidecars(p)]   # before the lock: a slow drive would hold back the dashboard
            with self._lock:
                for side, there in found:
                    missing = [(f, k) for f, k in wanted if k not in there[f]]
                    todo.append((side, missing))
                    self.db.executemany("INSERT OR IGNORE INTO user_keyword VALUES (?, ?, ?, ?)",
                                        [(aid, side.name, f, k) for f, k in wanted if k in there[f] and (f, k) not in ours])
                    # Removed by the user since: written again here, it is ours.
                    self.db.executemany("DELETE FROM user_keyword WHERE asset_id = ? AND sidecar = ? AND field = ? AND value = ?",
                                        [(aid, side.name, f, k) for f, k in missing])
                # Before the files: interrupted in between, our own keywords must not pass for the user's at the next attempt.
                self.db.executemany("INSERT OR IGNORE INTO tag_asset VALUES (?, ?)", [(v, aid) for v in tag_ids])
                self.db.commit()
            for side, missing in todo:
                if missing:
                    self.et.write(str(side), [f"-XMP-{f}+={escape(k)}" for f, k in missing])

    def untag_assets(self, tag_id: str, asset_ids: list[str]) -> None:
        if self.dry_run:
            return
        for aid in asset_ids:
            if (p := self._path(aid)) is None:
                raise FileNotFoundError(aid)
            # The last level can be shared with another tag of the photo (tag root changed): it stays for that one.
            remove = sorted(self._written_as([tag_id]) - self._written_as(self._tags_of(aid) - {tag_id}))
            for side in self._sidecars(p):
                with self._lock:
                    kept = {(r["field"], r["value"]) for r in self.db.execute(
                        "SELECT field, value FROM user_keyword WHERE asset_id = ? AND sidecar = ?", (aid, side.name))}
                if args := [f"-XMP-{f}-={escape(k)}" for f, k in remove if (f, k) not in kept]:
                    self.et.write(str(side), args)
            with self._lock:
                self.db.execute("DELETE FROM tag_asset WHERE value = ? AND asset_id = ?", (tag_id, aid))
                self.db.executemany("DELETE FROM user_keyword WHERE asset_id = ? AND field = ? AND value = ?",
                                    [(aid, f, k) for f, k in remove])
                self.db.commit()

    def count_assets_with_tag(self, tag_id: str) -> int:
        with self._lock:
            return self.db.execute("SELECT count(*) FROM tag_asset WHERE value = ?", (tag_id,)).fetchone()[0]

    def delete_tag(self, tag_id: str) -> None:
        if not self.dry_run:
            with self._lock:
                self.db.execute("DELETE FROM tag WHERE value = ?", (tag_id,))
                self.db.commit()

    def set_description(self, asset_id: str, description: str) -> None:
        self._write(asset_id, [f"-XMP-dc:Description={escape(description)}"])


def check_folder(src: FileSource) -> bool:
    """Photo folder: present, and writable for the XMP files."""
    if not src.root.is_dir():
        src.errors.append(f"photo folder not found: {src.root}")
        return False
    if not os.access(src.root, os.W_OK):
        src.warnings.append(f"read-only folder: {src.root} (XMP files not written)")
        return False
    return True
