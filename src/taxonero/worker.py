"""Work loop: Immich asset scan, analysis, calibrated auto-confirmation, synchronisation.
Auto-confirmation rules: autoconfirm.py; detections already in the database awaiting review: curation.py."""

import errno
import hashlib
import io
import json
import queue
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import httpx
from PIL import Image

from . import advice, backbone, classifiers, facts, hardware, ranges, series, store, traits, wiki
from .config import EDITABLE, Settings, apply_overrides
from .immich.client import is_transient
from .pipeline import Analyzer, Box, Classifier, crop, Detector, image_quality, open_image, OpenVocabDetector
from .sources import SOURCES, make_extra, make_source
from .sync import WRITE_GAP, Syncer, SyncStats
from .taxonomy import HIGHER, NAMES_VERSION, TAXON_VERSION, Taxonomy, is_outage, tidy_names, to_json
from .curation import candidate_filter
from .work.backup import BackupPart
from .work.sources import SourcesPart
from .work.scan import ScanPart
from .work.upright import UprightPart
from .work.common import Busy, DAILY, Interrupted, MAX_FAILURES, Unavailable, log   # noqa: F401  (also imported from here)
from .work.analysis import AnalysisPart, SKIPPED_NOT, IMAGE_WAIT, NOT_READY_PHOTOS, requeue   # noqa: F401  (also imported from here)

# Facts of the taxa (facts.py) fetched ahead at each cycle, at most: each one is up to four GBIF or Wikidata requests.
FACTS_PER_CYCLE = 150
# Sex of the animals (traits.py), per cycle: species whose model is learnt (about sixty photos downloaded from
# iNaturalist each), and confirmed detections looked at (one preview read back and one BioCLIP pass each).
TRAIT_MODELS_PER_CYCLE = 10
TRAIT_PER_CYCLE = 300
# Setting changed during a cycle: time given to the cycle to reach a stopping point (one photo, one
# network request) before giving up (Busy).
STOP_WAIT = 60


def in_window(window: str, now: datetime | None = None) -> bool:
    """Time window "HH:MM-HH:MM" (may span midnight). Empty = always."""
    if not window:
        return True
    now = now or datetime.now()
    start, end = (datetime.strptime(x.strip(), "%H:%M").time() for x in window.split("-"))
    t = now.time()
    return start <= t < end if start <= end else (t >= start or t < end)


def fetch_model(url: str, dest: Path, sha256: str = "", user_agent: str = "taxonero") -> None:
    """Download a model file (temporary file renamed at the end; checksum verified if given)."""
    log.info("downloading model %s…", dest.name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp, h = dest.with_suffix(".part"), hashlib.sha256()
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=httpx.Timeout(60, read=300),
                          headers={"User-Agent": user_agent}) as r, open(tmp, "wb") as f:
            r.raise_for_status()
            for chunk in r.iter_bytes(2 ** 20):
                f.write(chunk)
                h.update(chunk)
        if sha256 and h.hexdigest() != sha256.lower():
            raise ValueError(f"unexpected checksum for {dest.name}: {h.hexdigest()}")
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def models_on_disk(s: Settings) -> bool:
    """Models already downloaded. Otherwise first use starts with a download of several GB, to be announced."""
    from huggingface_hub import try_to_load_from_cache

    from .megadetector import VERSION
    if not (s.detector_path.exists() or (s.data_dir / "models" / f"{VERSION}.weights.pt").exists()):
        return False
    if s.open_detector and not isinstance(try_to_load_from_cache(s.open_detector_model, "model.safetensors"), str):
        return False
    return classifiers.on_disk(classifiers.get(s.classifier_model), s.data_dir)


def models_gb(s: Settings) -> int:
    """Size of the first download (GB): identification model chosen, OWLv2 and MegaDetector (0.7 GB together)."""
    return round(classifiers.get(s.classifier_model).download_gb + .7)


def fetch_models(s: Settings) -> None:
    """Download the models, loaded on the CPU then released right away (desktop installation: everything is
    ready at first use). Same paths as the analysis, hence exactly the files it will ask for."""
    import gc

    from .megadetector import weights
    if s.db_path.exists():   # model chosen in the dashboard: an update does not download the other one again
        db = store.connect(s.db_path)
        apply_overrides(s, store.get_state(db, "settings"))
        db.close()
    elif "classifier_model" not in s.model_fields_set:   # new installation: the model the first start will use
        s.classifier_model = advice.default_model(s)
    if models_on_disk(s):   # application update: nothing to download
        return
    if not s.detector_path.exists():
        print("MegaDetector", flush=True)
        weights(s.data_dir / "models", s.user_agent)
    if s.open_detector:
        print("OWLv2", flush=True)
        OpenVocabDetector(s.open_detector_model, device="cpu")
        gc.collect()
    print(classifiers.get(s.classifier_model).name, flush=True)
    Classifier(device="cpu", model=s.classifier_model, data_dir=s.data_dir)


# -- service -------------------------------------------------------------------

class _TagWriter:
    """Tags written to the source while the analysis goes on ("tags" thread, its own database connection): each
    photo confirmed by the geographic check gets its tags a few seconds later, instead of at the end of the cycle.
    Only the photos it is given (no pass over the whole library); the sync at the end of the cycle stays as the
    safety net (photos postponed because Immich just changed them, RAW twins, failures)."""

    def __init__(self, w: "Worker"):
        self.w, self.q, self.done, self.queued = w, queue.Queue(), 0, 0
        self.thread = threading.Thread(target=self._run, daemon=True, name="tags")
        self.thread.start()

    def add(self, asset_ids: list[str]) -> None:
        """Photos just saved: those with a confirmed detection go to the writer."""
        ids = [a for a in asset_ids if self.w.db.execute(
            "SELECT 1 FROM detection WHERE asset_id = ? AND status = 'confirmed' LIMIT 1", (a,)).fetchone()]
        for a in ids:
            self.q.put(a)
        self.queued += len(ids)
        self._show()

    def _show(self) -> None:
        if (phases := self.w.progress.get("phases")) is not None:
            phases["tags"] = [self.done, self.queued, phases.get("tags", [0, 0, time.time()])[2]]

    def _run(self) -> None:
        w, s = self.w, self.w.s
        db = store.connect(s.db_path)
        syncers: dict[str, Syncer] = {}   # one per source, made at its first photo
        try:
            end = False
            while not end:
                ids = [self.q.get()]
                while True:   # everything waiting, in one pass
                    try:
                        ids.append(self.q.get_nowait())
                    except queue.Empty:
                        break
                end = None in ids
                ids = [a for a in ids if a]
                by_source: dict[str, list[str]] = {}
                for a in ids:
                    by_source.setdefault(w._owner.get(a, ""), []).append(a)
                for sid, group in by_source.items():
                    client = w.client if not sid else w.extras.get(sid)
                    if client is not None and client.writable:   # read-only source: nothing to write
                        syncer = syncers.get(sid) or syncers.setdefault(sid, w.syncer(sid, client, db, checkpoint=w._checkpoint))
                        syncer.sync_all(asset_ids=group, full=False)
                        for aid in syncer.missing:
                            w.mark_missing(aid, db)
                        syncer.missing.clear()
                    self.done += len(group)
                    self._show()
        except Interrupted:   # setting from the dashboard: stops, the next cycle resumes
            pass
        except Exception:
            log.exception("tags written during the analysis: stopped, the end of the cycle writes them")
        finally:
            db.close()

    def finish(self) -> None:
        self.q.put(None)
        while self.thread.is_alive():
            self.thread.join(1)


class Worker(BackupPart, SourcesPart, ScanPart, AnalysisPart, UprightPart):
    def __init__(self, s: Settings, analyzer: Analyzer | None = None):
        self.s = s
        self.db = store.connect(s.db_path)
        new = not self.db.execute("SELECT 1 FROM state UNION ALL SELECT 1 FROM asset LIMIT 1").fetchone()
        self.undo: dict = {"state": "idle"}   # removal from Immich (start_uninstall)
        self._compat_logged: list[str] | None = None   # compatibility warnings already in the log (check)
        # Names written following the interface language: chosen once, at the first start of this version. Only a
        # new install without NAMES_LANG follows it; elsewhere, tags already written must not be renamed.
        if store.get_state(self.db, "names_follow_ui") is None:
            fresh = "names_lang" not in s.model_fields_set and not self.db.execute("SELECT 1 FROM written LIMIT 1").fetchone()
            store.set_state(self.db, "names_follow_ui", "1" if fresh else "0")
            self.db.commit()
        if "names_follow_ui" not in s.model_fields_set:
            s.names_follow_ui = store.get_state(self.db, "names_follow_ui") == "1"
        # Settings given by the environment: before anything assigns one (an assigned setting reads as given).
        self.env_given = frozenset(s.model_fields_set)
        # Identification model without any choice: decided once, at the very first start, and written down. An existing
        # installation has BioCLIP 2 and keeps it, whatever later versions advise.
        if store.get_state(self.db, "classifier_default") is None:
            chosen = "classifier_model" in self.env_given
            store.set_state(self.db, "classifier_default", advice.default_model(s) if new and not chosen else classifiers.DEFAULT)
        if "classifier_model" not in self.env_given:
            s.classifier_model = classifiers.get(store.get_state(self.db, "classifier_default")).id
        # Environment values (or defaults), then settings made from the dashboard on top.
        self.env_defaults = {k: getattr(s, k) for k in EDITABLE}
        apply_overrides(s, store.get_state(self.db, "settings"))
        self._model_defaults()
        # Change of identification model asked for in the dashboard (change_classifier): downloading, loading, error, or idle.
        self.switch: dict = {"state": "idle"}
        self._avoid_killer()
        self._settings_lock = threading.Lock()
        # Immich connection: environment first, otherwise the one saved from the dashboard.
        self.env_immich = {"url": bool(s.immich_url), "key": bool(s.immich_api_key)}
        saved = json.loads(store.get_state(self.db, "immich") or "{}")
        s.immich_url = s.immich_url or saved.get("url", "")
        s.immich_api_key = s.immich_api_key or saved.get("key", "")
        # Desktop: result writing set in the dashboard (DRY_RUN from the environment otherwise). Noted once, here:
        # assigning a setting adds it to model_fields_set, which would then read as "set by the environment".
        self.env_dry_run = "dry_run" in s.model_fields_set
        if s.edition == "desktop" and not self.env_dry_run and store.get_state(self.db, "dry_run"):
            s.dry_run = store.get_state(self.db, "dry_run") == "1"
        # Photo source: environment first (locked), otherwise the one chosen in the dashboard.
        self.env_source = bool({"source", "photos_dir", "catalog_path"} & s.model_fields_set)
        saved_source = json.loads(store.get_state(self.db, "source") or "{}")
        if not self.env_source and saved_source.get("source") in SOURCES:
            s.source = saved_source["source"]
            s.photos_dir = Path(saved_source.get("photos_dir") or s.photos_dir)
            s.catalog_path = Path(saved_source["catalog_path"]) if saved_source.get("catalog_path") else s.catalog_path
        self.client = make_source(s)
        # Sources added in the dashboard (id -> client), besides the main one (id ''): see add_source.
        self.extra_specs: list[dict] = json.loads(store.get_state(self.db, "sources") or "[]")
        self.extras: dict = {}
        for spec in self.extra_specs:
            try:
                self.extras[spec["id"]] = make_extra(spec, s)
            except Exception:   # Immich client, folder: rebuilt at the next start; its photos wait meanwhile
                log.exception("source %s not opened", spec.get("id"))
        # Source of each photo of an added source (photos of the main one are not listed): image reads and writes go
        # to its client.
        self._owner: dict[str, str] = {r["asset_id"]: r["source"] for r in
                                       self.db.execute("SELECT asset_id, source FROM asset WHERE source != ''")}
        backbone.use_new(s.data_dir)   # before anything opens the current one
        self.tx = Taxonomy(self.db, langs=s.langs, user_agent=s.user_agent, backbone=s.backbone_path if s.gbif_local else None)
        self._analyzer = analyzer
        self._device: str | None = None   # device of the loaded models (None: provided from outside)
        # Health (/healthz): last loop activity; a frozen loop makes the container "unhealthy".
        self.loop_started, self.last_activity = False, time.time()
        # Model loading (several GB): only once, even if the dashboard and the cycle ask for it together.
        self._analyzer_lock = threading.Lock()
        # Loading in progress (it holds the lock above, for minutes when it downloads), and models to drop once loaded:
        # unload_models does not wait for it.
        self._load_state, self._models_loading, self._unload_after = threading.Lock(), False, False
        self._models_used = 0.0   # last request for the models (time.monotonic), to unload them when idle
        self._stages_kept: dict[str, list] = {}   # time per stage of unloaded models (Settings page)
        # Original for small subjects: None until tried, True if obtained, False without the asset.download permission.
        self._original_ok: dict[str, bool] = {}   # per source: Immich key allowed to download originals
        self.scan_errors: dict[str, str] = {}     # sources that did not answer at the last scan (id -> error)
        self.backbone_state = {"state": "waiting" if s.gbif_local else "off"}   # local GBIF taxonomy (Settings)
        self._speed: list[float] = []   # time per photo of the latest photos (s), whole analysis or AI part (two phases)
        self._speed_geo: list[float] = []   # same for the geographic check (second phase)
        self._last_done_geo = 0.0
        self._decider: Analyzer | None = None   # decision without the models (second phase), see decider
        self._timings: dict[str, list] = {}   # worker stages (download, saving) -> [seconds, photos]
        self._last_done = 0.0
        self._blocked_set: set[str] = set()
        self._blocked_at = -1e9
        # One cycle at a time (automatic loop or "Sync" button), same SQLite connection.
        self.cycle_lock = threading.Lock()
        # Stop requested by a dashboard setting (_idle), checked at the cycle's safe points (_checkpoint); wakes
        # the loop to resume right after.
        self._stop, self._wake = threading.Event(), threading.Event()
        # Photos whose image was refused by the source (5xx): cycle in which it happened last. Not asked for again in the
        # same cycle, and last in the queue at the next ones (see _image_failed).
        self._refused: dict[str, int] = {}
        self._no_image: dict[str, float] = {}   # photos present in their source without an image yet: since when
        self._cycle = 0
        self._cycle_manual = False    # is the running cycle manual ("Sync" button)?
        self._resume_manual = False   # manual cycle stopped by a setting: the loop restarts it as manual
        self._resume_pending = False  # cycle stopped by a setting, to be restarted by the loop
        self._loading: threading.Thread | None = None   # model loading, outside the cycle
        # Analysis paused from the dashboard (it takes the whole machine): kept from one launch to the next.
        self.analysis_paused = store.get_state(self.db, "analysis_paused") == "1"
        self._load_error: BaseException | None = None
        self.progress: dict = {"running": False, "step": None, "done": 0, "total": 0, "current": None, "step_started": None,
                               "started": None, "finished": None, "error": None}
        self._private_backups()
        self._note_raw_boxes()
        n = tidy_names(self.db)
        if n:
            log.info("%d common name(s) set back to normal case (e.g. \"DOGS\")", n)
        n = ranges.migrate_legacy(self.db)
        if n:
            log.info("%d range map(s) in an old format deleted, downloaded again later", n)

    def _step(self, step: str, total: int = 0) -> None:
        """Current stage, as a code (check, scan, reconcile, models, analyze, prune, sync, prefetch): the dashboard
        translates it. current: item in progress (file name during analysis). Stopping point (_checkpoint)."""
        self._checkpoint()
        self.progress.update(step=step, done=0, total=total, scale=1, current=None, step_started=time.time())
        if step not in ("analyze", "geo"):
            self.progress["phases"] = None
        self.last_activity = time.time()

    def _tick_phase(self, phase: str) -> None:
        """Next photo of one of the two analysis phases, which may run at the same time: its own counter, and the
        step counter (top bar, remaining time) if it is the step shown. Stopping point (_checkpoint)."""
        self._checkpoint()
        if (phases := self.progress.get("phases")) and phase in phases:
            phases[phase][0] += 1
        if self.progress["step"] == phase:
            self.progress["done"] += 1
        self.last_activity = time.time()

    def _tick(self) -> None:
        """Next item of a stage; stopping point (_checkpoint): call outside any open transaction."""
        self._checkpoint()
        self.progress["done"] += 1
        if (phases := self.progress.get("phases")) and self.progress["step"] in phases:
            phases[self.progress["step"]][0] += 1
        self.last_activity = time.time()

    @property
    def analyzer(self) -> Analyzer:
        with self._analyzer_lock:
            device, why = hardware.resolve(self.s.device)
            drop = False
            if self._analyzer is not None and self._device not in (None, device):
                # GPU / CPU choice changed in Settings: models reloaded on the new device
                # (the running analysis, if any, finishes on the old one).
                log.info("compute: switching from %s to %s, models reloaded", self._device, device)
                old, self._analyzer = self._device, None
                hardware.release(old)
            if self._analyzer is not None and self._device is not None and classifiers.used_by(self._analyzer) != self.s.classifier_model:
                self._analyzer = None   # other identification model chosen
                hardware.release(self._device)
            if self._analyzer is None:
                log.info("compute: %s (%s)", hardware.WHY[why], device)
                hardware.full_precision()
                self._device = device
                with self._load_state:
                    self._models_loading, self._unload_after = True, False
                try:
                    self._load_or_default(device)
                finally:
                    with self._load_state:
                        self._models_loading, drop = False, self._unload_after
            analyzer = self._analyzer
            analyzer.open_mode = hardware.open_mode(self.s.open_detector_mode, device)   # no reload
            self._models_used = time.monotonic()
            if drop:   # unload_models called meanwhile: whoever asked for them finishes with them, nothing keeps them after
                self._analyzer = None
                log.info("models loaded, not kept in memory")
            return analyzer

    def _load_or_default(self, device: str) -> None:
        """The models chosen; BioCLIP 2 if the files of the other identification model are unusable."""
        full = False
        try:
            self._analyzer = self._load_marked(device)
        except classifiers.ModelFiles as e:
            if self.s.classifier_model == classifiers.DEFAULT or self.switch["state"] == "loading":   # change_classifier goes back itself
                raise
            # Files gone or damaged since: the analysis goes on with BioCLIP 2, said in Settings. The choice stays
            # saved, tried again at the next start.
            log.error("%s unusable, BioCLIP 2 used instead: %s", classifiers.get(self.s.classifier_model).name, e)
            self.switch = {"state": "error", "model": self.s.classifier_model, "code": e.code, "error": str(e)}
            self._use_classifier(classifiers.DEFAULT)
            self._analyzer = self._load_models(device)
        except Exception as e:
            if not hardware.out_of_memory(e):
                raise
            full = True
        if full:   # out of the except block: the half-loaded models are no longer referenced, their memory is freed
            hardware.release(device)
            raise hardware.gpu_full(device)

    def _load_models(self, device: str) -> Analyzer:
        """MegaDetector, OWLv2 and BioCLIP on device."""
        det = None
        if self.s.detector_path.exists():   # ONNX (older Docker images, or provided): kept as is
            det = Detector(self.s.detector_path, providers=hardware.onnx_session_providers(device),
                           min_score=self.s.detector_min_score)
            det.providers = det.session.get_providers()
        else:   # PyTorch, official weights downloaded at first use (megadetector.py)
            from .megadetector import TorchDetector, weights
            det = TorchDetector(weights(self.s.data_dir / "models", self.s.user_agent), device,
                                min_score=self.s.detector_min_score)
        log.info("detector: %s", ", ".join(det.providers))
        ov = None
        if self.s.open_detector:
            ov = OpenVocabDetector(self.s.open_detector_model, device=device,
                                   min_score=self.s.open_detector_min_score)
            hardware.measure_open(device, lambda: ov.detect_one(Image.new("RGB", (960, 960))))
        analyzer = Analyzer(det, Classifier(device=device, model=self.s.classifier_model, data_dir=self.s.data_dir), self.tx, open_detector=ov)
        analyzer.drop = candidate_filter(self.s, self.tx)
        if self.s.classifier_model != classifiers.DEFAULT:
            # The memory only fills up at the first image: done here, while a stop is still put down to this model.
            analyzer.classifier.classify([Image.new("RGB", (224, 224))])
        return analyzer

    # -- choice of the identification model -------------------------------------

    @property
    def _loading_mark(self) -> Path:
        """File there while a model larger than BioCLIP 2 is being loaded. Left behind: the application was killed meanwhile,
        most likely by the memory limit, which leaves no error to catch."""
        return self.s.data_dir / "model-loading.json"

    def _load_marked(self, device: str) -> Analyzer:
        if self.s.classifier_model == classifiers.DEFAULT:
            return self._load_models(device)
        self._loading_mark.write_text(json.dumps({"model": self.s.classifier_model, "memory_gb": hardware.memory_limit_gb()}))
        try:
            return self._load_models(device)
        finally:   # loaded, or failed with an error: the process is alive
            self.loading_over()

    def loading_over(self) -> None:
        """Also called when the application is stopped normally, even in the middle of a loading."""
        self._loading_mark.unlink(missing_ok=True)

    def after_a_kill(self) -> None:
        """At the start of the service: was the previous one killed while it loaded a model? The container would start again,
        load it again and be killed again, without end: that model is set aside, BioCLIP 2 used, and Settings says so."""
        try:
            mark = json.loads(self._loading_mark.read_text())
        except (OSError, ValueError):
            return
        self.loading_over()
        if mark.get("model") not in classifiers.SPECS:
            return
        log.error("the application was killed while loading %s, most likely for lack of memory: BioCLIP 2 used instead",
                  classifiers.get(mark["model"]).name)
        if mark["model"] == self.s.classifier_model:
            store.set_state(self.db, "classifier_killed", json.dumps(mark))
            self._avoid_killer()
        else:   # change asked for in Settings: not saved yet, the model in use is still the other one
            self.switch = {"state": "error", "model": mark["model"], "code": "killed", "error": ""}

    def _avoid_killer(self) -> None:
        """Model set aside by after_a_kill: until it is chosen again, or the application gets more memory."""
        mark = json.loads(store.get_state(self.db, "classifier_killed") or "{}")
        if not mark or mark["model"] != self.s.classifier_model:
            return
        have = hardware.memory_limit_gb()
        if have and mark.get("memory_gb") and have > mark["memory_gb"] + .5:
            log.info("more memory than when %s was killed: tried again", classifiers.get(mark["model"]).name)
            store.set_state(self.db, "classifier_killed", "{}")
            return
        self.switch = {"state": "error", "model": mark["model"], "code": "killed", "error": ""}
        self.s.classifier_model = classifiers.DEFAULT
        self._model_defaults()

    def _model_defaults(self) -> None:
        """Defaults measured with the model in use (Spec.defaults: auto-confirmation). What the environment or the user set
        comes first, and is left alone."""
        spec, saved = classifiers.get(self.s.classifier_model), json.loads(store.get_state(self.db, "settings") or "{}")
        for k in {k for x in classifiers.SPECS.values() for k in x.defaults} - self.env_given:
            self.env_defaults[k] = spec.defaults.get(k, type(self.s).model_fields[k].default)
            if k not in saved:
                setattr(self.s, k, self.env_defaults[k])

    def save_settings(self, changes: dict, reset: list[str] = (), db: sqlite3.Connection | None = None) -> None:
        """Settings kept in the database, read and written in one go: the page and the change of model (its own thread)
        can save at the same moment, neither loses what the other wrote. db: connection of the calling thread. The one of
        the worker (default) only with the cycle stopped (_idle): saving commits, also what a cycle has half written."""
        db = db or self.db
        with self._settings_lock:
            saved = json.loads(store.get_state(db, "settings") or "{}") | changes
            store.set_state(db, "settings", json.dumps({k: v for k, v in saved.items() if k not in reset}))

    def _use_classifier(self, model_id: str) -> None:
        self.s.classifier_model = model_id
        self._model_defaults()
        self._speed, self._last_done, self._blocked_at = [], 0.0, -1e9   # speed and reliability of the other model

    def change_classifier(self, model_id: str, db: sqlite3.Connection | None = None) -> None:
        """Change of identification model, in the background. The model in use goes on working during the download, and
        stays if anything fails: files, disk, memory. The photos already analysed do not move (see requeue). db: connection
        of the calling thread (save_settings)."""
        if model_id not in classifiers.SPECS:
            raise ValueError(f"classifier_model: {' | '.join(classifiers.SPECS)}")
        if self.switch["state"] in ("downloading", "loading"):
            raise Busy("a change of model is already running")
        if model_id == self.s.classifier_model:
            self.save_settings({"classifier_model": model_id}, db=db)   # already in use after a fallback: now a choice
            self.switch = {"state": "idle"}
            return
        self.switch = {"state": "downloading", "model": model_id, "done": 0, "total": 0}
        threading.Thread(target=self._change_classifier, args=(model_id,), daemon=True, name="classifier").start()

    def _change_classifier(self, model_id: str) -> None:
        spec, before = classifiers.get(model_id), self.s.classifier_model
        loading = False
        try:
            classifiers.download(spec, self.s.data_dir, lambda done, total: self.switch.update(done=done, total=total))
            loading = True
            with self._idle():
                self.switch = {"state": "loading", "model": model_id}
                outside = self._analyzer is not None and self._device is None   # analyser provided (tests): nothing to load
                self.unload_models(wait=True)   # a loading in progress reads the model chosen: not changed under it
                self._use_classifier(model_id)
                try:
                    if not outside:
                        self.analyzer   # loaded now: a model that does not fit in memory is refused here, not in the middle of a cycle
                    # AI results of the other model still waiting for the geographic check: made again.
                    self.db.execute("DELETE FROM inferred")
                    self.db.commit()   # before the lock of save_settings: a page saving meanwhile would wait for this write
                    self.save_settings({"classifier_model": model_id})
                    store.set_state(self.db, "classifier_killed", "{}")   # chosen again, and it loads
                except BaseException:
                    self.db.rollback()
                    self.unload_models(wait=True)
                    self._use_classifier(before)
                    raise
            self._end_of_queue()
            self.switch = {"state": "idle"}
            log.info("identification model: %s", spec.name)
        except Exception as e:
            code = (e.code if isinstance(e, classifiers.ModelFiles) else "busy" if isinstance(e, Busy)
                    else "memory" if isinstance(e, (hardware.GpuFull, MemoryError)) or hardware.out_of_memory(e)
                    else "disk" if getattr(e, "errno", None) == errno.ENOSPC
                    else "network" if not loading or is_transient(e) else "other")
            self.switch = {"state": "error", "model": model_id, "code": code, "error": str(e)[:300]}
            log.error("change to %s failed, %s kept: %s", spec.name, classifiers.get(before).name, e, exc_info=code in ("other", "network"))

    def classifiers_info(self, hw: dict, memory_gb: float | None) -> list[dict]:
        """Models offered (Settings page), with what speaks against each one here."""
        return [{"id": x.id, "name": x.name, "architecture": x.architecture, "repo": x.repo,
                 "species": x.species + x.complement_species, "download_gb": x.download_gb,
                 "on_disk": classifiers.on_disk(x, self.s.data_dir), "slowdown": x.slowdown,
                 "ram_gb": x.ram_advised_gb, "gpu_gb": x.gpu_gb, "gpu_measured": x.gpu_measured, "risks": advice.risks(x, hw, memory_gb),
                 "ok": x.accuracy[0], "n": x.accuracy[1], "traits": x.traits, "active": x.id == self.s.classifier_model}
                for x in classifiers.SPECS.values()]

    def unload_idle(self) -> bool:
        """Models unused for models_idle_minutes: removed from GPU memory, reloaded on the next request.
        A running analysis keeps its reference to the models: it finishes normally. Nothing on the CPU, where they
        take no GPU memory, nor for an analyser provided from outside (_device None)."""
        minutes = self.s.models_idle_minutes
        with self._analyzer_lock:
            if (self._analyzer is None or self._device in (None, "cpu") or minutes <= 0
                    or time.monotonic() - self._models_used < minutes * 60):
                return False
            device, self._stages_kept = self._device, {**self._stages_kept, **getattr(self._analyzer, "timings", {})}
            self._analyzer = None
        hardware.release(device)
        log.info("models unloaded from %s after %d min without analysis", device, minutes)
        return True

    def _watch_idle_models(self) -> None:
        while True:
            time.sleep(30)
            try:
                self.unload_idle()
            except Exception:
                log.exception("model unloading failed")

    @contextmanager
    def _idle(self):
        """Change made from the dashboard (source, connection, writing): never during a cycle, which uses
        the same SQLite connection and the same source (otherwise a running scan overwrites its "list everything" marker, or
        goes on with a closed client). A running cycle is stopped at the next safe point (_checkpoint), the setting
        applied, then the cycle restarted right away: the user has nothing to redo. Busy if the cycle could not
        stop within STOP_WAIT seconds."""
        running = not self.cycle_lock.acquire(blocking=False)
        if running:
            manual = self._cycle_manual
            self._stop.set()
            got = self.cycle_lock.acquire(timeout=STOP_WAIT)
            self._stop.clear()
            if not got:
                raise Busy("a synchronisation cycle is running")
        try:
            yield
        finally:
            self.cycle_lock.release()
            if running:   # restarted by the loop (loop), in the same mode
                self._resume_manual = self._resume_manual or manual
                self._resume_pending = True
                self._wake.set()

    def check(self) -> bool:
        """State of each source (version, rights, warnings); True if the main one can be written."""
        self._original_ok = {}   # asset.download permission possibly added since a 403
        for sid, c in self.extras.items():
            try:
                c.check()
            except Exception as e:   # unreachable: its photos wait, the other sources go on
                c.errors, c.writable = [f"{type(e).__name__}: {e}"], False
            for e in c.errors:
                log.error("source %s: %s", self.source_label(sid), e)
        if not self.main_configured:
            store.set_state(self.db, "writable", "0")
            return False
        ok = self.client.check()
        # Same warnings as at the previous check: not repeated every cycle (the dashboard keeps showing them).
        if self.client.warnings != self._compat_logged:
            for w in self.client.warnings:
                log.warning("compatibility: %s", w)
            self._compat_logged = list(self.client.warnings)
        for e in self.client.errors:
            log.error("incompatibility: %s", e)
        store.set_state(self.db, "immich_version", self.client.version or "")
        store.set_state(self.db, "writable", "1" if ok else "0")
        return ok

    def _check_for_cycle(self) -> bool:
        """check() at the start of a cycle. The main source not answering stops the cycle only when it is the only
        one: with added sources, it is reported and set read-only, its photos wait, and the others go on (as in scan)."""
        try:
            return self.check()
        except Exception as e:
            if not self.extras:
                raise
            self.client.errors, self.client.writable = [f"{type(e).__name__}: {e}"], False
            store.set_state(self.db, "writable", "0")
            log.error("source %s: %s", self.source_label(""), self.client.errors[0])
            return False

    def refresh_taxa(self, limit: int = 50) -> int:
        """Enrich again the taxa saved in an older format (e.g. before multilingual names)."""
        n = 0
        for r in self.db.execute("SELECT gbif_key, data FROM taxon").fetchall():
            data = json.loads(r["data"])
            if data.get("v", 0) >= TAXON_VERSION or n >= limit:
                continue
            self.db.commit()
            self._checkpoint()
            try:
                t = self.tx.match(data["scientific_name"], kingdom=data.get("lineage", {}).get("kingdom"))
            except httpx.HTTPError as e:
                if is_outage(e):
                    raise
                log.debug("record of %s not updated", data["scientific_name"], exc_info=True)   # the others go on
                continue
            if t and t.gbif_key == r["gbif_key"]:
                store.save_taxon(self.db, t.gbif_key, to_json(t))
                n += 1
        self.db.commit()
        if n:
            log.info("%d taxon(s) enriched again to format %d", n, TAXON_VERSION)
        # Plural names of higher ranks (GBIF) for taxa cached before this rule.
        m = 0
        for r in self.db.execute("SELECT gbif_key, data FROM taxon").fetchall():
            data = json.loads(r["data"])
            if m >= limit or data.get("nv", 0) >= NAMES_VERSION or not HIGHER(data.get("rank", "species")):
                continue
            self.db.commit()
            self._checkpoint()
            try:
                data = self.tx.plural_names({**data, "gbif_key": r["gbif_key"]})
            except Exception:
                log.debug("GBIF names unavailable for %s", data.get("scientific_name"), exc_info=True)
                continue
            store.save_taxon(self.db, r["gbif_key"], json.dumps(data, ensure_ascii=False))
            m += 1
        self.db.commit()
        if m:
            log.info("%d higher rank(s) renamed to plural (GBIF names)", m)
        # Species without an article: search by name and by synonyms (Wikidata often has one item per name).
        a = 0
        for r in self.db.execute("SELECT gbif_key, data FROM taxon").fetchall():
            data = json.loads(r["data"])
            if a >= limit or not self.tx.articles_stale(data):
                continue
            self.db.commit()
            self._checkpoint()
            try:
                data = self.tx.refresh_articles({**data, "gbif_key": r["gbif_key"]})
            except Exception:
                log.debug("articles unavailable for %s", data.get("scientific_name"), exc_info=True)
                continue
            store.save_taxon(self.db, r["gbif_key"], json.dumps(data, ensure_ascii=False))
            a += 1
        self.db.commit()
        if a:
            log.info("articles searched again for %d species", a)
        return n + m + a

    def refresh_places(self, limit: int = 200) -> int:
        """Catch-up: places (city, region, country) of photos saved before they were supported."""
        rows = self.db.execute("SELECT asset_id FROM asset WHERE country IS NULL AND lat IS NOT NULL AND missing_at IS NULL "
                               "AND (city IS NULL OR city != '') LIMIT ?", (limit,)).fetchall()
        for r in rows:
            self.db.commit()
            self._checkpoint()
            try:
                a = self.client_for(r["asset_id"]).get_asset(r["asset_id"], missing_ok=True)
            except FileNotFoundError:   # removed source
                a = None
            if a is None:
                self.mark_missing(r["asset_id"])
                continue
            exif = a.get("exifInfo") or {}
            # Empty string if Immich has no place: avoids asking again at every cycle.
            self.db.execute("UPDATE asset SET city = ?, state = ?, country = ? WHERE asset_id = ?",
                            (exif.get("city") or "", exif.get("state"), exif.get("country"), r["asset_id"]))
        self.db.commit()
        return len(rows)

    def models_info(self) -> dict:
        """Models, hardware actually used and measured speed (Settings page)."""
        hw, memory = hardware.describe(self.s.device), hardware.memory_limit_gb()
        det = getattr(self._analyzer, "detector", None)
        median = lambda v: {"median_s": round((v[(len(v) - 1) // 2] + v[len(v) // 2]) / 2, 1), "n": len(v)} if v else None
        return {
            "hardware": hw,
            "loaded": self._analyzer is not None,
            "detector_file": True,   # ONNX provided, otherwise PyTorch (weights downloaded at first use)
            "detector_onnx": self.s.detector_path.exists(),
            "detector_providers": det.providers if det else None,
            "open_detector": self.s.open_detector, "open_detector_model": self.s.open_detector_model,
            "open_mode": hardware.open_mode(self.s.open_detector_mode, hw["device"]),
            "original": self._original_ok.get(""),
            "analyzer_id": classifiers.get(self.s.classifier_model).analyzer_id,
            "classifiers": self.classifiers_info(hw, memory), "advice": advice.recommend(hw, memory), "switch": dict(self.switch),
            "memory_limit_gb": memory,
            "taxonomy": {**self.backbone_state, "local": self.tx.local is not None},
            # Where the time goes: ms per photo for each stage (stages overlap, see analyze()).
            "stages": {k: round(sec / n * 1000) for k, (sec, n) in {**self._stages_kept, **getattr(self._analyzer, "timings", {}), **self._timings}.items() if n},
            # Photos per GPU pass actually used (automatic from its memory, unless set), None on the CPU.
            "batch": hardware.batch_size(self._device or hw["device"], self.s.gpu_batch,
                                          classifiers.get(self.s.classifier_model).gpu_batch) if hw["device"] != "cpu" else None,
            "speed": median(sorted(self._speed)),           # whole analysis, or its AI part (two phases)
            "speed_geo": median(sorted(self._speed_geo)),   # geographic check, second phase
        }

    def undo_summary(self, db) -> dict:
        """What the removal would touch (traces in the database, without calling Immich) and how far it got."""
        # Only what was written to an Immich account (the removal does not touch folders or photo applications);
        # the records of an added source have their own kinds ("tag@<id>", see Syncer).
        ids = [sid for sid, _ in self.immich_sources()]
        kinds = lambda *ks: [k if not sid else f"{k}@{sid}" for sid in ids for k in ks] or [""]
        q = lambda sql, ks: db.execute(sql.format(", ".join("?" * len(ks))), ks).fetchone()[0]
        return {"photos": q("SELECT count(DISTINCT asset_id) FROM written WHERE kind IN ({})", kinds("tag_asset", "description")),
                "tags": q("SELECT count(*) FROM written WHERE kind IN ({})", kinds("tag")),
                "descriptions": q("SELECT count(*) FROM written WHERE kind IN ({})", kinds("description")),
                "paused": self.writes_paused(db), "dry_run": self.s.dry_run,
                "source": "immich" if ids else self.s.source, **self.undo}

    def writes_paused(self, db=None) -> bool:
        return store.get_state(db or self.db, store.WRITES_PAUSED) == "1"

    def resume_writes(self) -> None:
        with self._idle():
            store.set_state(self.db, store.WRITES_PAUSED, "0")
            self.db.commit()
        log.info("writes resumed: confirmed photos will be written again at the next cycles")

    def start_uninstall(self, total: int) -> None:
        """Removal in the background: the running cycle is stopped first (_idle), one write at a time."""
        self.undo = {"state": "running", "done": 0, "total": total, "stats": None, "error": None, "remaining": 0}

        def tick():
            self._checkpoint()
            self.undo["done"] = min(self.undo["done"] + 1, total)
            self.last_activity = time.time()

        def run():
            log.warning("removal requested: %d photo(s) to clean up in Immich", total)
            try:
                summed, remaining = SyncStats(), 0
                with self._idle():
                    # Every Immich account, the removed ones excepted (their client is gone).
                    for sid, client in self.immich_sources():
                        syncer = self.syncer(sid, client, checkpoint=tick)
                        stats = syncer.uninstall()
                        remaining += syncer.remaining
                        for k, v in asdict(stats).items():
                            setattr(summed, k, getattr(summed, k) + v)
                self.undo.update(state="done", stats=asdict(summed), remaining=remaining)
                log.warning("removal finished: %s, remaining photos: %d", summed, remaining)
            except Interrupted:
                self.undo.update(state="interrupted")
                log.warning("removal interrupted: running it again resumes where it stopped")
            except Exception as e:
                self.undo.update(state="failed", error=str(e)[:300])
                log.exception("removal failed: running it again resumes where it stopped")

        threading.Thread(target=run, daemon=True, name="removal").start()

    def syncer(self, sid: str, client, db=None, **kw) -> Syncer:
        """Writer of the results to one source (its photos and its records only)."""
        return Syncer(db or self.db, client, self.s.tag_root, self.s.names_lang, self.s.write_description,
                      scientific=self.s.scientific_names,
                      write_gap=getattr(client, "write_gap", WRITE_GAP), source=sid, **kw)

    def sync(self):
        """Results written to each writable source; the stats of all of them added up."""
        if self.writes_paused():
            log.info("writes suspended after a removal: nothing is written")
            return None
        last_full = float(store.get_state(self.db, "last_full_sync") or 0)
        full = time.time() - last_full >= DAILY
        total, wrote = SyncStats(), False
        for sid, client in self.all_sources():
            if not client.writable:
                log.warning("%s not validated: synchronisation suspended (read-only)", self.source_label(sid) or "Immich")
                continue
            syncer = self.syncer(sid, client, checkpoint=self._checkpoint, progress=self._sync_progress)
            try:
                stats = syncer.sync_all(full=full)
            finally:   # even after a stop (Interrupted)
                for aid in syncer.missing:
                    self.mark_missing(aid)
            wrote = True
            for k, v in asdict(stats).items():
                setattr(total, k, getattr(total, k) + v)
        if not wrote:
            return None
        if full and not self.s.dry_run:
            store.set_state(self.db, "last_full_sync", str(time.time()))
        return total

    def _sync_progress(self, done: int, total: int, phases: int) -> None:
        """Progress of the tag writing (Syncer): done and total in work units, phases units per photo (read,
        tags, description); the dashboard shows photos and computes the remaining time on the units."""
        self.progress.update(done=done, total=total, scale=phases)

    def ensure_quality(self, asset_id: str) -> float:
        """Image quality (colours, sharpness), computed once on the thumbnail then kept in the database."""
        row = self.db.execute("SELECT quality FROM image_quality WHERE asset_id = ?", (asset_id,)).fetchone()
        if row:
            return row["quality"]
        q = image_quality(Image.open(io.BytesIO(self.client_for(asset_id).thumbnail(asset_id, "thumbnail"))))
        self.db.execute("INSERT OR REPLACE INTO image_quality VALUES (?, ?)", (asset_id, q))
        self.db.commit()
        return q

    def prefetch(self, candidates: int = 3, limit: int = 400) -> int:
        """Store locally everything the dashboard shows: taxon record (names, links), range map
        and Wikipedia article, for confirmed taxa and the top candidates of detections awaiting review,
        and quality of confirmed photos (choice of cover photos).
        This way the viewer, species pages and maps no longer wait for the network."""
        wanted: dict[int, str] = {}
        for r in self.db.execute("SELECT DISTINCT taxon_key FROM detection WHERE status = 'confirmed' AND taxon_key IS NOT NULL"):
            t = store.load_taxon(self.db, r["taxon_key"])
            wanted[r["taxon_key"]] = t["scientific_name"] if t else ""
        for r in self.db.execute("SELECT candidates FROM detection WHERE status = 'pending'"):
            for c in json.loads(r["candidates"] or "[]")[:candidates]:
                if c.get("gbif_key"):
                    wanted.setdefault(c["gbif_key"], c.get("name", ""))
        todo = [(k, n) for k, n in wanted.items()
                if ranges.cached(self.db, k) is None or not (store.load_taxon(self.db, k) or {}).get("v", 0) >= TAXON_VERSION][:limit]
        no_quality = [r["asset_id"] for r in self.db.execute(
            "SELECT DISTINCT d.asset_id FROM detection d JOIN asset a ON a.asset_id = d.asset_id "
            "LEFT JOIN image_quality q ON q.asset_id = d.asset_id "
            "WHERE d.status = 'confirmed' AND q.asset_id IS NULL AND a.missing_at IS NULL LIMIT ?", (limit,))]
        # Facts of the confirmed taxa at the places of their photos (season, presence, status, figures, recording): the
        # species pages and the viewer then show them at once. A bounded number per cycle (GBIF requests).
        no_facts = [x for x in facts.targets(self.db) if not facts.fetched(self.tx, *x)][:FACTS_PER_CYCLE]
        self._step("prefetch", len(todo) + len(no_quality) + len(no_facts))
        for key, name in todo:
            self._tick()
            try:
                t = store.load_taxon(self.db, key)
                if not t or t.get("v", 0) < TAXON_VERSION:
                    m = self.tx.match(name) if name else None
                    if m and m.gbif_key == key:
                        store.save_taxon(self.db, key, to_json(m))
                        self.db.commit()
                        t = store.load_taxon(self.db, key)
                if ranges.cached(self.db, key) is None:
                    ranges.fetch(self.tx, key)
                url = (t or {}).get("wikipedia", {}).get(self.s.names_lang)
                if url:
                    wiki.article(self.tx, url)   # mis en cache (7 jours)
            except httpx.TransportError as e:   # network down: one line, and the rest waits for the next cycle
                log.warning("local data incomplete for %s, resumed at the next cycle: %s", key, str(e) or type(e).__name__)
                break
            except httpx.HTTPError as e:
                log.warning("local data incomplete for %s: %s", key, e)
            except Exception:
                log.warning("local data incomplete for %s", key, exc_info=True)
        for aid in no_quality:
            self._tick()
            try:
                self.ensure_quality(aid)
            except Exception:
                log.debug("quality unavailable for %s", aid, exc_info=True)
        got = missed = 0
        for key, lat, lon in no_facts:
            if missed >= 3:   # GBIF or Wikidata down: the rest waits for the next cycle instead of failing one by one
                break
            self._tick()
            try:
                ok = facts.prefetch(self.tx, key, store.load_taxon(self.db, key), lat, lon)
                got, missed = got + ok, 0 if ok else missed + 1
            except Exception:   # each part already tolerates its own failures: something else, the rest waits
                self.db.rollback()
                log.warning("facts not fetched for %s", key, exc_info=True)
                break
        return len(todo) + got

    def tell_trait(self, trait: str) -> dict | None:
        """Sex or life stage of the confirmed animals (settings sex_detection, stage_detection): learn the model of
        the species that have none yet, then look at the detections of the species in which the trait shows. A
        bounded amount per cycle; the models are loaded only when there is something to do."""
        spec = classifiers.get(self.s.classifier_model)
        if not spec.traits:   # measured: not reliable enough with this model
            return None
        learn = traits.to_learn(self.db, trait, TRAIT_MODELS_PER_CYCLE, spec.id)
        if not learn and not traits.to_tell(self.db, trait, 1, spec.id):
            return None
        analyzer = self.analyzer
        if classifiers.used_by(analyzer) != spec.id:   # fallen back on the other model while loading: at the next cycle
            return None
        embed = getattr(getattr(analyzer, "classifier", None), "embed", None)
        if embed is None:   # analyser without BioCLIP (provided from outside)
            return None
        out = {"learnt": 0, "usable": 0, "told": 0}
        self._step(f"{trait}_learn", len(learn))
        for key in learn:
            self._tick()
            t = store.load_taxon(self.db, key) or {}
            try:
                got = traits.learn(self.tx, key, [t.get("scientific_name")], trait, embed, self._checkpoint, spec.id)
            except httpx.HTTPError as e:   # iNaturalist down or busy: the rest waits for the next cycle
                self.db.rollback()
                log.warning("%s model of %s not learnt, resumed at the next cycle: %s", trait, t.get("scientific_name") or key, str(e) or type(e).__name__)
                break
            out["learnt"] += 1
            out["usable"] += (got["accuracy"] or 0) >= traits.MIN_ACCURACY
            log.info("%s model of %s: %d photos (%s), accuracy %s", trait, t.get("scientific_name") or key, got["n"],
                     ", ".join(got["labels"]) or "none", "none" if got["accuracy"] is None else f"{got['accuracy']:.0%}")
        todo = traits.to_tell(self.db, trait, TRAIT_PER_CYCLE, spec.id)
        self._step(trait, len(todo))
        models: dict = {}
        for i in range(0, len(todo), 16):
            rows, crops = [], []
            for r in todo[i:i + 16]:
                self._tick()
                try:
                    image = open_image(self.client_for(r["asset_id"]).thumbnail(r["asset_id"], self.s.thumbnail_size))
                except Exception as e:   # photo gone, source down: looked at again at a later cycle
                    log.debug("%s of detection %s: photo unavailable: %s", trait, r["id"], e)
                    continue
                whole = r["box_label"] == "image" or r["x"] is None
                crops.append(image if whole else crop(image, Box(r["x"], r["y"], r["w"], r["h"], 1.0, "animal")))
                rows.append(r)
            if not rows:
                continue
            for r, e in zip(rows, embed(crops)):
                if r["taxon_key"] not in models:
                    models[r["taxon_key"]] = traits.model(self.db, r["taxon_key"], trait, spec.id)
                lean, margin = traits.guess(*models[r["taxon_key"]], e)
                value = lean if margin >= traits.MIN_MARGIN else ""   # the leaning is kept all the same, shown as such
                # Not what the user set meanwhile (dashboard), nor a detection reviewed again since the list was read.
                self.db.execute(f"UPDATE detection SET {trait} = ?, {trait}_auto = ?, {trait}_score = ?, {trait}_by = 'auto', {trait}_key = ? "
                                f"WHERE id = ? AND taxon_key = ? AND coalesce({trait}_by, '') != 'user'",
                                (value, lean, margin, r["taxon_key"], r["id"], r["taxon_key"]))
                out["told"] += 1
            self.db.commit()
        return out

    def run_once(self, manual: bool = False) -> dict:
        """A full cycle. Manual ("Sync" button): also analyses outside the time window.
        The analysis runs batch after batch until the queue is empty, within ANALYSIS_MAX_MINUTES; if any
        remain, report['more'] says so and the loop starts another cycle without waiting."""
        if not self.configured:
            return {"configured": False}
        if not self.cycle_lock.acquire(blocking=False):
            return {"busy": True}
        self._cycle_manual = manual
        self.new_cycle()
        self.progress.update(running=True, started=time.time(), finished=None, error=None, manual=manual, phases=None)
        report: dict = {"at": time.time(), "manual": manual, "dry_run": self.s.dry_run}
        try:
            self._step("check")
            report["writable"] = self._check_for_cycle()
            self._soft(report, "raw_turned", self.turn_raw_boxes)   # before anything that places or compares boxes
            self._step("scan")
            report["scanned"] = self.scan()
            for sid, e in self.scan_errors.items():   # a source that did not answer: the others went on
                report.setdefault("errors", {})[f"scan {self.source_label(sid)}"] = e
            report["reconciled"] = self.reconcile()
            report["skipped"] = self.apply_skips()
            self._soft(report, "taxa_refreshed", self.refresh_taxa)
            self._soft(report, "places_refreshed", self.refresh_places)
            report["analyzed"] = report["inferred"] = 0
            allowed = lambda: manual or in_window(self.s.analysis_window)
            if self._analyzer is None or isinstance(self._analyzer, Analyzer):
                # Real analyser: the AI part and the geographic check at the same time (see _both_phases).
                self._both_phases(report, allowed)
            else:
                # Analyser provided from outside (tests): in one go, batch after batch.
                if allowed() and not self.analysis_paused and self.pending_analysis():
                    self._step("analyze", self.pending_analysis())
                deadline = time.monotonic() + self.s.analysis_max_minutes * 60
                while allowed() and not self.analysis_paused and self.pending_analysis():
                    if time.monotonic() >= deadline:
                        report["more"] = True
                        break
                    try:
                        n = self.analyze()
                    except Unavailable as e:
                        log.warning("analysis suspended until the next cycle: %s", e)
                        report["paused"] = str(e)
                        break
                    report["analyzed"] += n
                    if not n:
                        break
            if self.analysis_paused:
                # Pause in the middle of a group: the group held the models, GPU memory is only released here.
                self.unload_models()
            self._soft(report, "pruned", self.prune)
            # Series (bursts) and smoothing of the proposals awaiting review within a series (series.py).
            report["series"] = series.assign(self.db)
            report["smoothed"] = series.smooth(self.db, lambda k: store.load_taxon(self.db, k))
            self._step("sync")
            self._soft(report, "sync", lambda: asdict(stats) if (stats := self.sync()) else None)
            self._soft(report, "prefetched", self.prefetch)
            for trait in traits.TRAITS:
                if getattr(self.s, f"{trait}_detection") and allowed():
                    self._soft(report, trait, lambda trait=trait: self.tell_trait(trait))
            self._soft(report, "cache", self.clean_cache)
            try:
                self.backup()
            except Exception:   # disk full, permissions: reported, without blocking the cycle
                log.exception("database backup failed")
            report["failed"] = self.db.execute("SELECT count(*) FROM asset WHERE fail_count >= ? AND missing_at IS NULL",
                                               (MAX_FAILURES,)).fetchone()[0]
            store.set_state(self.db, "last_run", json.dumps(report))
            if report.get("errors"):
                self.progress["error"] = " ; ".join(f"{k} : {v}" for k, v in report["errors"].items())
            return report
        except Interrupted:
            # Stop requested by a dashboard setting (_idle): nothing half written is kept, the cycle restarts
            # right after the change.
            self.db.rollback()
            report["interrupted"] = True
            log.info("cycle stopped to apply a dashboard setting")
            return report
        except Exception as e:
            # Cycle writes not committed yet (scan cut short by an Immich outage…): rolled back, otherwise the
            # transaction would stay open and block the dashboard writes until the next cycle.
            self.db.rollback()
            self.progress["error"] = str(e)
            raise
        finally:
            self.progress.update(running=False, step=None, finished=time.time(), report=report)
            self.cycle_lock.release()

    def _both_phases(self, report: dict, allowed) -> None:
        """Analysis in two phases running at the same time, each with its bar. The AI part ("ai" thread, its own
        database connection) goes through the queue at full GPU speed and stores its results; this thread checks
        them against GBIF as they arrive and saves the photos. When the AI part has nothing left, the check finishes on
        its own (models: see _end_of_queue). Both stop at ANALYSIS_MAX_MINUTES (the loop starts the next
        cycle right away, models still loaded if the queue is not empty)."""
        ai_n = self.pending_ai() if allowed() and not self.analysis_paused else 0
        geo_n = self.pending_geo() if allowed() else 0
        if not ai_n and not geo_n:
            return
        if ai_n and self._analyzer is None:
            # First launch: models downloaded (several GB) then loaded, possibly several minutes.
            self._step("models")
            self._wait_models()
        deadline = time.monotonic() + self.s.analysis_max_minutes * 60
        self._step("analyze" if ai_n else "geo", ai_n or geo_n)
        now = time.time()   # [done, total, start] per phase: two bars, each with its remaining time
        self.progress["phases"] = {"analyze": [0, ai_n, now], "geo": [0, ai_n + geo_n, now]}
        self.progress["active"] = ["analyze", "geo"] if ai_n else ["geo"]
        ai: dict = {"n": 0, "error": None}

        def run_ai():
            db = store.connect(self.s.db_path)
            try:
                while not self.analysis_paused and allowed() and time.monotonic() < deadline:
                    n = self.analyze(infer_only=True, db=db)
                    ai["n"] += n
                    if not n:
                        break
            except Interrupted:   # setting from the dashboard: this thread stops, run_once handles it
                pass
            except BaseException as e:
                ai["error"] = e
            finally:
                db.close()

        thread = threading.Thread(target=run_ai, daemon=True, name="ai") if ai_n else None
        if thread:
            thread.start()
        # Tags of the photos confirmed by the check, written as they come (not during a removal, nor read-only).
        tags = _TagWriter(self) if not self.writes_paused() and any(c.writable for _, c in self.all_sources()) else None
        try:
            while True:
                if thread and not thread.is_alive():   # AI part over: the check goes on alone
                    thread = None
                    self.progress["active"] = ["geo"]
                    self._end_of_queue()
                    self._step("geo", self.pending_geo())
                if time.monotonic() >= deadline:
                    report["more"] = True
                    break
                if not allowed():   # end of the analysis window: the AI thread stops too
                    break
                saved: list[str] = []
                try:
                    n = self.decide(saved=saved)
                except Unavailable as e:   # GBIF down: the AI part goes on, its results wait for the next cycle
                    log.warning("geographic check suspended until the next cycle: %s", e)
                    report["paused"] = str(e)
                    break
                report["analyzed"] += n
                if tags and saved:
                    tags.add(saved)
                if not n:
                    if thread is None:
                        break
                    self._checkpoint()
                    thread.join(0.5)   # waiting for AI results
            while thread and thread.is_alive():   # check stopped first: the AI part ends on its own
                self._checkpoint()
                thread.join(1)
        finally:
            if thread:   # stop requested (Interrupted): the thread stops at its next photo
                thread.join()
            if tags:   # the tags still waiting are written before the end of the analysis
                tags.finish()
                report["tags_written"] = tags.done
            report["inferred"] = ai["n"]
            self.progress["active"] = None
        self._end_of_queue()
        if isinstance(ai["error"], Unavailable):
            log.warning("analysis suspended until the next cycle: %s", ai["error"])
            report["paused"] = str(ai["error"])
        elif ai["error"] is not None:
            raise ai["error"]

    @property
    def models_loaded(self) -> bool:
        return self._analyzer is not None

    def _soft(self, report: dict, key: str, step) -> None:
        """Cycle stage whose failure (GBIF, Immich) does not deprive the cycle of the following ones: reported in the report,
        retried at the next cycle. Only its own writes are rolled back, the work already done is committed before."""
        self.db.commit()
        try:
            report[key] = step()
        except Exception as e:
            self.db.rollback()
            if isinstance(e, hardware.GpuFull) or is_transient(e):   # expected, retried: one line, no traceback
                log.warning("cycle stage %s postponed: %s", key, e)
            else:
                log.exception("cycle stage %s failed", key)
            report.setdefault("errors", {})[key] = str(e)

    def _wait_models(self) -> None:
        """Model loading (download included) in a separate thread, which the cycle waits for while staying
        interruptible: a dashboard setting does not wait for the end of a multi-GB download. A stop
        does not interrupt the loading, which is picked up as is at the next cycle."""
        if self._loading is None or not self._loading.is_alive():
            self._load_error = None

            def load():
                try:
                    self.analyzer
                    if self.analysis_paused:   # paused during loading: nothing keeps the models in memory
                        self.unload_models()
                except BaseException as e:
                    self._load_error = e

            self._loading = threading.Thread(target=load, daemon=True, name="models")
            self._loading.start()
        while self._loading.is_alive() and not self.analysis_paused:   # pause: the rest of the cycle does not wait
            self._checkpoint()
            self._loading.join(1)
        if self._load_error is not None:
            raise self._load_error

    def pause_analysis(self, paused: bool) -> None:
        """Analysis pause/resume button. Pause: the current group of photos finishes, then the models leave
        memory (GPU as well as CPU). Resume: the analysis restarts right away, even outside the time window,
        as with "Sync". The rest of the cycle (new photos, tags) goes on during the pause."""
        self.analysis_paused = paused
        if paused:
            self.unload_models()
        elif not self.start_manual():   # cycle running: the loop starts a manual one as soon as it ends
            self._resume_manual = self._resume_pending = True
            self._wake.set()

    def _end_of_queue(self) -> None:
        """Nothing left for the models. On a GPU they stay for models_idle_minutes (unload_idle; 0: always), another
        photo or an Identify request may follow. On the CPU that setting frees nothing by itself: their memory is given
        back now, unless they are always kept. A pause removes them in any case."""
        idle = self._device == "cpu" and self.s.models_idle_minutes > 0
        if self.analysis_paused or (idle and not self.pending_ai()):
            self.unload_models()

    def clean_cache(self) -> int | None:
        """Once a day, answers of the network services too old to be read again: without this they stayed for good."""
        if time.time() - float(store.get_state(self.db, "cache_cleaned") or 0) < DAILY:
            return None
        n = self.tx.forget_old() + ranges.forget_old(self.db)
        store.set_state(self.db, "cache_cleaned", str(time.time()))
        if n:
            log.info("%d outdated network answer(s) deleted", n)
        return n

    def unload_models(self, wait: bool = False) -> None:
        """Models removed from memory. While they are being loaded (minutes, when they are downloaded): dropped as soon as
        they are ready, without waiting for them here unless wait (Pause button: its request would hang)."""
        while not self._analyzer_lock.acquire(timeout=-1 if wait else .05):
            with self._load_state:
                if self._models_loading:
                    self._unload_after = True
                    return
        try:
            if self._analyzer is None or self._device is None:   # analyser provided from outside (tests)
                return
            device, self._stages_kept = self._device, {**self._stages_kept, **getattr(self._analyzer, "timings", {})}
            self._analyzer = None
        finally:
            self._analyzer_lock.release()
        hardware.release(device)
        log.info("models removed from memory")

    def start_manual(self) -> bool:
        """Start a full cycle in the background; False if a cycle is already running."""
        if self.cycle_lock.locked():
            return False
        def run():
            try:
                log.info("manual synchronisation: %s", self.run_once(manual=True))
            except Exception:
                log.exception("manual synchronisation failed")
        threading.Thread(target=run, daemon=True, name="manual-sync").start()
        return True

    def install_backbone(self) -> None:
        """Local GBIF taxonomy: downloaded and built if it is missing or no longer matches the API
        version (in the background; meanwhile, the API is used as before)."""
        if not self.s.gbif_local:
            return
        try:
            backbone.install(self.s.data_dir, self.s.user_agent, lambda state, version: self.backbone_state.update(state=state, version=version))
        except Exception as e:
            self.backbone_state.update(state="error", error=str(e)[:200])
            log.exception("local GBIF taxonomy not updated: %s", "the current one stays in use" if self.tx.local else "the GBIF API is still used")

    def loop(self) -> None:
        self.loop_started = True
        threading.Thread(target=self.install_backbone, daemon=True, name="gbif-taxonomy").start()
        threading.Thread(target=self._watch_idle_models, daemon=True, name="idle-models").start()
        while True:
            self.last_activity = time.time()
            more = False
            self._wake.clear()   # before the cycle: a wake-up requested during it starts the next one right away
            try:
                manual, self._resume_manual = self._resume_manual, False
                resume, self._resume_pending = self._resume_pending, False
                report = self.run_once(manual=manual)
                # Resuming after a setting, but another setting still holds the cycle: retry soon,
                # keeping manual mode.
                retry = bool(report.get("busy")) and resume
                if retry:
                    self._resume_manual, self._resume_pending = self._resume_manual or manual, True
                # No Immich connection yet: check again soon, to start as soon as it is entered.
                more = bool(report.get("more")) or report.get("configured") is False or retry
                if report.get("configured") is not False and not report.get("busy"):
                    log.info("cycle: %s", report)
            except hardware.GpuFull as e:
                log.warning("analysis postponed: %s", e)
            except Exception as e:
                if is_transient(e):   # source or network down for a moment: one line, the next cycle resumes
                    log.warning("cycle interrupted, retried at the next cycle: %s: %s", type(e).__name__, e)
                else:
                    log.exception("cycle failed")
            # Wait interrupted by _idle: cycle stopped for a setting, restarted right away.
            self._wake.wait(5 if more else self.s.interval_minutes * 60)
