"""Analysis of the photos: queue, AI phase, GBIF phase, failures, detections saved."""

import json
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from .. import classifiers, hardware, store
from ..immich.client import OUTAGE_PHOTOS, is_missing, is_server_error, is_transient
from ..pipeline import _contained, _iou, Analysis, Analyzer, Box, open_image
from ..taxonomy import TAXON_VERSION, from_service, is_outage, to_json
from ..autoconfirm import audit_pick, auto_threshold, blocked_groups, should_auto_confirm
from ..curation import EXCLUDED, cand_json, candidate_filter, drop_unwanted, prune_pending
from .common import Busy, DAILY, Interrupted, MAX_FAILURES, Unavailable, log

# Candidates whose common names are fetched during analysis (shown in the review card).
CANDIDATE_NAMES = 5
# "Whole image" fallback (no animal detected): kept only above this threshold.
FALLBACK_MIN_CONF = 0.6
# Photo kept in the analysis queue (SQL condition on asset; parameters: Settings.skip_args, i.e.
# analyze_videos, skip_raw_twins, skip_people).
SKIPPED_NOT = "(? OR kind IS NOT 'VIDEO') AND (NOT ? OR twin_of IS NULL) AND (NOT ? OR coalesce(people, 0) = 0)"
# Unidentified box kept for review only if the detector is confident
# (score scales specific to each detector).
UNKNOWN_BOX_MIN_SCORE = {"md": 0.7, "owl": 0.5}
# Photo present in Immich, but its preview not generated yet (404): waited for this long (s) without counting a failure.
# A row of them (large import in progress): the rest of the queue waits for the next cycle.
IMAGE_WAIT = DAILY
NOT_READY_PHOTOS = 20


def requeue(db: sqlite3.Connection, scope: str, classifier: str = classifiers.DEFAULT) -> int:
    """Put photos back in the analysis queue. failed: given up after failures; outdated: analysed
    by another model or version than the one in use (classifier); located: with a location, automatic confirmations taken back
    too; all: all of them. Reviewed detections are kept."""
    where, args = {"failed": ("fail_count >= ?", (MAX_FAILURES,)),
                   "outdated": ("analyzed_at IS NOT NULL AND analyzer IS NOT ?", (classifiers.get(classifier).analyzer_id,)),
                   "located": ("lat IS NOT NULL AND analyzed_at IS NOT NULL", ()),
                   "all": ("1", ())}[scope]
    if scope == "located":   # pending again: replaced by the new analysis, which leaves the confirmed ones as they are
        db.execute("UPDATE detection SET status = 'pending', confirmed_by = NULL WHERE source = 'auto' AND status = 'confirmed' "
                   f"AND confirmed_by = 'auto' AND asset_id IN (SELECT asset_id FROM asset WHERE {where})", args)
    # AI results of these photos still waiting for the geographic check: made again too. Those of the other photos stay (made
    # by another model, decide() leaves them out). Before the update, which resets fail_count.
    db.execute(f"DELETE FROM inferred WHERE asset_id IN (SELECT asset_id FROM asset WHERE {where})", args)
    n = db.execute(f"UPDATE asset SET analyzed_at = NULL, fail_count = 0, last_error = NULL WHERE {where}", args).rowcount
    db.commit()
    return n


class AnalysisPart:
    def original(self, asset_id: str, kind: str | None = None) -> bytes | None:
        """Original for small subjects; None without the asset.download permission (noted once), and
        never for a video (heavy file, and Immich's key frame is already at full preview size). Deleted
        photo (is_missing): the exception propagates, so that the caller says so instead of blaming the permission."""
        sid = self._owner.get(asset_id, "")
        if self._original_ok.get(sid) is False:
            return None
        if kind is None:
            row = self.db.execute("SELECT kind FROM asset WHERE asset_id = ?", (asset_id,)).fetchone()
            kind = row["kind"] if row else None
        if kind == "VIDEO":
            return None
        try:
            data = self.client_for(asset_id).original(asset_id)
            self._original_ok[sid] = True
            return data
        except httpx.HTTPStatusError as e:
            if is_missing(e):
                raise
            if e.response.status_code in (401, 403):
                self._original_ok[sid] = False
                log.info("no asset.download permission: small subjects identified on the preview")
            return None
        except (OSError, ValueError) as e:   # local folder: RAW without an embedded preview, unreadable file
            if is_missing(e):   # file gone
                raise
            return None

    def _blocked(self) -> set[str]:
        """Groups excluded from auto-confirmation: recomputed at most once a minute (the computation goes through
        the reviews; for every photo, it cost ~90 ms on a 70,000-photo database and grew with it)."""
        now = time.monotonic()
        if now - self._blocked_at > 60:
            self._blocked_set, self._blocked_at = blocked_groups(self.db, self.s), now
        return self._blocked_set

    def _prepare(self, asset_id: str, results: list[Analysis], threshold: float | None, classifier: str) -> list[tuple]:
        """Rows to insert for an analysis made with this identification model. All network access (taxon records, candidate names) happens
        here, before writing: the write that follows is then a short, atomic transaction."""
        # Detections already reviewed (confirmed, rejected, deleted): a re-analysis does not create them twice.
        reviewed = [Box(r["x"], r["y"], r["w"], r["h"], 1.0, "animal") for r in self.db.execute(
            "SELECT x, y, w, h FROM detection WHERE asset_id = ? AND status != 'pending'", (asset_id,))]
        blocked = self._blocked() if threshold is not None else set()
        # Records and common names to fetch (decisions, top candidates): requested in parallel first.
        stale = lambda k: k and ((t := store.load_taxon(self.db, k)) is None or t.get("v", 0) < TAXON_VERSION)
        self.tx.prefetch_enrich([a.decision.gbif_key for a in results if stale(a.decision.gbif_key)]
                                + [c.gbif_key for a in results for c in a.decision.candidates[:CANDIDATE_NAMES]
                                   if c.gbif_key and not store.load_taxon(self.db, c.gbif_key)])
        rows = []
        for a in results:
            if any(_iou(a.box, b) >= 0.3 or _contained(a.box, b) >= 0.6 for b in reviewed):
                continue
            d = a.decision
            if a.box.label == "image" and (d.rank == "none" or d.confidence < FALLBACK_MIN_CONF):
                continue
            if d.name in EXCLUDED:
                continue
            if a.domestic and self.s.domestic_animals == "skip":
                continue
            # Unidentified box: kept for review only if the detector is confident.
            if d.rank == "none" and a.box.score < UNKNOWN_BOX_MIN_SCORE.get(a.box.source, 1.0):
                continue
            known = store.load_taxon(self.db, d.gbif_key) if d.gbif_key else None
            if d.gbif_key and (not known or known.get("v", 0) < TAXON_VERSION):
                t = self.tx.match(d.name, kingdom=(d.candidates[0].lineage.get("kingdom") if d.candidates else None))
                if t:
                    store.save_taxon(self.db, t.gbif_key, to_json(t))
                    self.db.commit()
            auto = should_auto_confirm(a, threshold, self.s.auto_confirm_max_runner_up, blocked,
                                       self.s.domestic_animals == "keep")
            audit = auto and audit_pick(asset_id, a.box, self.s.auto_confirm_audit)
            auto = auto and not audit
            cands = [cand_json(c) for c in d.candidates[:8] if c.name not in EXCLUDED]
            out = [cand_json(c) for c in d.excluded[:8] if c.name not in EXCLUDED]
            b = a.box
            rows.append((asset_id, b.x, b.y, b.w, b.h, b.score, b.label, b.source,
                         "confirmed" if auto else "pending", "auto" if auto else None,
                         d.gbif_key, d.rank, d.confidence, d.margin, d.plausibility,
                         json.dumps(cands, ensure_ascii=False), json.dumps(out, ensure_ascii=False), int(audit),
                         d.gbif_key, d.rank, d.confidence, classifier, a.frame_support, time.time()))
            if not auto:
                self._enrich_candidates(d.candidates[:CANDIDATE_NAMES])
        return rows

    def _insert(self, rows: list[tuple]) -> int:
        self.db.executemany(
            "INSERT INTO detection (asset_id, x, y, w, h, det_score, box_label, detector, source, status, "
            "confirmed_by, taxon_key, taxon_rank, score, margin, plausibility, candidates, candidates_out, audit, "
            "model_key, model_rank, model_conf, classifier, frame_support, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'auto', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        return len(rows)

    def _enrich_candidates(self, cands) -> None:
        """Common names of the top candidates, for a readable review (cached, non-blocking)."""
        for c in cands:
            if c.gbif_key and not store.load_taxon(self.db, c.gbif_key):
                try:
                    t = self.tx.match(c.accepted_name or c.name, kingdom=c.lineage.get("kingdom"))
                    if t and t.gbif_key == c.gbif_key:
                        store.save_taxon(self.db, t.gbif_key, to_json(t))
                        self.db.commit()
                except Exception:
                    log.debug("names unavailable for %s", c.name, exc_info=True)

    def _analyze_asset(self, asset_id: str, lat: float | None, lon: float | None) -> tuple[list[Analysis], str]:
        """(subjects found, identification model used)."""
        data = self.client_for(asset_id).thumbnail(asset_id, self.s.thumbnail_size)
        analyzer = self.analyzer
        out = analyzer.analyze(data, lat, lon, original=lambda: self.original(asset_id), fallback=self.s.full_image_fallback,
                               groups=self.s.groups)
        return out, classifiers.used_by(analyzer)

    def queue_sql(self, reachable: bool = True) -> tuple[str, tuple]:
        """Photos to analyse (SQL condition on asset, parameters): not missing, not given up, not skipped
        (videos if disabled, RAW paired with a JPG, photos with people if SKIP_PEOPLE). reachable: nor those of a source
        that did not answer at this cycle's scan (several sources): their previews cannot be fetched, and the outage
        would stop the analysis of the photos of the other sources."""
        down = list(self.scan_errors) if reachable else []
        skip = f" AND asset.source NOT IN ({', '.join('?' * len(down))})" if down else ""
        return ("analyzed_at IS NULL AND missing_at IS NULL AND fail_count < ? AND " + SKIPPED_NOT + skip,
                (MAX_FAILURES, *self.s.skip_args, *down))

    def pending_analysis(self) -> int:
        if self.s.detection == "manual":   # boxes drawn by hand only: no automatic analysis
            return 0
        where, args = self.queue_sql()
        return self.db.execute(f"SELECT count(*) FROM asset WHERE {where}", args).fetchone()[0]

    def pending_ai(self) -> int:
        """Photos of the queue still waiting for the AI part (first phase)."""
        return self.pending_analysis() - self.pending_geo()

    def pending_geo(self) -> int:
        """Photos of the queue whose AI result waits for the geographic check (second phase)."""
        if self.s.detection == "manual":
            return 0
        where, args = self.queue_sql()
        return self.db.execute(f"SELECT count(*) FROM inferred i JOIN asset ON asset.asset_id = i.asset_id WHERE {where}",
                               args).fetchone()[0]

    @property
    def decider(self) -> Analyzer:
        """Analyser without models, for the second phase: rerank and decision only (GBIF, settings filters).
        Its time goes with the worker's stages (geo)."""
        # Same taxonomy and filters as the analyser of the first phase (one provided from outside keeps its own).
        outside = isinstance(self._analyzer, Analyzer) and self._device is None
        if self._decider is None:
            self._decider = Analyzer(None, None, self._analyzer.taxonomy if outside else self.tx)
            self._decider.timings = self._timings
        self._decider.drop = self._analyzer.drop if outside else candidate_filter(self.s, self.tx)
        return self._decider

    def analyze(self, limit: int | None = None, infer_only: bool = False, db: sqlite3.Connection | None = None) -> int:
        """A batch of photos to analyse, most recent first. A failed photo is retried at the following
        cycles, then given up after MAX_FAILURES failures (visible in the dashboard, can be restarted).

        Pipelined, so that the GPU waits as little as possible: previews of the next photos are downloaded
        and decoded while the models work, and the models process a group ("gpu" thread) while
        the previous group goes through the geographic check (GBIF) and the database write.
        infer_only: first phase of the two-phase analysis (run_once), the models only: results stored for decide().
        db: connection of the calling thread; given, the AI part runs alongside the check (see _both_phases)."""
        phase, db = db is not None, db or self.db
        where, args = self.queue_sql()
        if infer_only:
            where += " AND NOT EXISTS (SELECT 1 FROM inferred i WHERE i.asset_id = asset.asset_id)"
        now = json.dumps([a for a, c in self._refused.items() if c == self._cycle])
        rows = db.execute(f"SELECT asset_id, file_name, lat, lon, kind FROM asset WHERE {where} "
                               "AND asset_id NOT IN (SELECT value FROM json_each(?)) "
                               "ORDER BY fail_count, asset_id IN (SELECT value FROM json_each(?)), taken_at DESC LIMIT ?",
                          (*args, now, json.dumps(list(self._refused)), limit or self.s.batch_size)).fetchall()
        threshold = None if infer_only else auto_threshold(self.db, self.s)
        if not phase and self.progress["step"] != "analyze":   # run_once counts the whole queue, not only this batch
            self._step("analyze", len(rows))
        if not rows:
            return 0
        analyzer = self.analyzer   # model loading before the timing and the batch choice
        # GPU: several photos per BioCLIP pass. CPU: one at a time (no gain from grouping).
        chunk = hardware.batch_size(self._device, self.s.gpu_batch, classifiers.get(classifiers.used_by(analyzer)).gpu_batch) if hasattr(analyzer, "analyze_many") else 1
        if getattr(analyzer, "open_detector", None) is not None:   # OWLv2: half as many at once (memory)
            analyzer.open_detector.batch = max(1, chunk // 2)
        piped = hasattr(analyzer, "infer_many")
        finish = (lambda *a: self._keep(*a, db=db)) if infer_only and piped else self._finish
        load = lambda r: open_image(self.client_for(r["asset_id"]).thumbnail(r["asset_id"], self.s.thumbnail_size)) if piped else \
            self.client_for(r["asset_id"]).thumbnail(r["asset_id"], self.s.thumbnail_size)
        # Previews downloaded ahead: enough at once to keep a large GPU batch fed, at least 4.
        with ThreadPoolExecutor(max(4, min(16, chunk)), thread_name_prefix="preview") as pool, \
                ThreadPoolExecutor(1, thread_name_prefix="gpu") as gpu:
            fetch = lambda r: pool.submit(load, r)
            pending = [fetch(r) for r in rows[:chunk * 2]]
            previous = None
            not_ready = 0   # photos in a row without an image yet
            refused: dict[str, list] = {}   # source -> its last photos in a row whose image was refused
            try:
                for i in range(0, len(rows), chunk):
                    if self.analysis_paused:   # pause: the current group finishes, the next ones wait
                        break
                    group = rows[i:i + chunk]
                    pending += [fetch(r) for r in rows[i + chunk * 2:i + chunk * 3]]
                    items, t0 = [], time.perf_counter()
                    for r, fut in zip(group, pending[:len(group)]):
                        self._tick_phase("analyze") if phase else self._tick()
                        self.progress["current"] = r["file_name"]
                        try:
                            items.append((r, fut.result()))
                            self._count_refused(refused.pop(self._owner.get(r["asset_id"], ""), []), db)
                            self._refused.pop(r["asset_id"], None)
                            self._no_image.pop(r["asset_id"], None)
                            not_ready = 0
                        except Exception as e:
                            not_ready += self._image_failed(r["asset_id"], e, refused, db)
                            if not_ready >= NOT_READY_PHOTOS:
                                raise Unavailable("previews not generated yet by the source") from e
                    del pending[:len(group)]
                    self._timed("download", t0, len(group))
                    if not piped:
                        self._analyze_group(analyzer, items, threshold)
                        continue
                    job = gpu.submit(analyzer.infer_many, self._args(items), self.s.full_image_fallback, self.s.groups) if items else None
                    if previous:
                        finish(analyzer, *previous, threshold)
                    previous = (items, job)
                for photos in refused.values():
                    self._count_refused(photos, db)
            finally:
                for fut in pending:   # stop (Interrupted): previews not started yet are dropped
                    fut.cancel()
                if previous:
                    finish(analyzer, *previous, threshold)
        return len(rows)

    def _args(self, items: list[tuple]) -> list[tuple]:
        # kind passed as is: _original does not read the database from the model thread.
        return [(data, r["lat"], r["lon"], (lambda aid=r["asset_id"], kind=r["kind"]: self.original(aid, kind))) for r, data in items]

    def _timed(self, stage: str, t0: float, photos: int) -> None:
        acc = self._timings.setdefault(stage, [0.0, 0])
        acc[0] += time.perf_counter() - t0
        acc[1] += photos

    def _finish(self, analyzer, items: list[tuple], job, threshold: float | None) -> None:
        """End of the analysis of a group whose models ran in the "gpu" thread: decision (GBIF) and
        database write. If the group failed, each photo is retried alone."""
        if not items:
            return
        try:
            batch = analyzer.decide_many(job.result(), self.s.groups)
        except Unavailable:
            raise
        except Exception:
            for item in items:
                self._analyze_group(analyzer, [item], threshold)
            return
        self._save(items, batch, threshold, classifiers.used_by(analyzer))

    def _keep(self, analyzer, items: list[tuple], job, threshold: float | None = None,
              db: sqlite3.Connection | None = None) -> None:
        """End of the AI part of a group (first phase): results stored for the geographic check (decide). If
        the group failed, each photo is run again alone, so that an unreadable photo does not hold the others."""
        if not items:
            return
        try:
            out = job.result()
        except Exception:
            out = None
        db = db or self.db
        t0 = time.perf_counter()
        for k, (r, data) in enumerate(items):
            aid = r["asset_id"]
            try:
                res = out[k] if out is not None else \
                    analyzer.infer_many(self._args([(r, data)]), self.s.full_image_fallback, self.s.groups)[0]
                db.execute("INSERT OR REPLACE INTO inferred VALUES (?, ?, ?)", (aid, analyzer.pack(res), time.time()))
                db.commit()
            except Exception as e:
                self._failed(aid, e, db)
        self._timed("save", t0, len(items))
        self._last_done = self._measure(self._speed, self._last_done, len(items))

    def decide(self, limit: int | None = None, saved: list | None = None) -> int:
        """Second phase of the analysis: geographic check (GBIF), decision and saving of the photos whose AI result
        is stored, without the models (the GPU is free). A photo whose check fails is counted as failed (given up
        after MAX_FAILURES); a GBIF outage (Unavailable) stops the phase, the results wait for the next cycle."""
        where, args = self.queue_sql(reachable=False)   # the check needs no image: a source that is down keeps its results
        # AI results of photos that left the queue (deleted, skipped, given up): no longer needed.
        self.db.execute(f"DELETE FROM inferred WHERE asset_id NOT IN (SELECT asset_id FROM asset WHERE {where})", args)
        self.db.commit()
        rows = self.db.execute("SELECT a.asset_id, a.file_name, a.kind, i.data FROM inferred i JOIN asset a ON a.asset_id = i.asset_id "
                               "ORDER BY a.taken_at DESC LIMIT ?", (limit or self.s.batch_size,)).fetchall()
        if self.progress["step"] not in ("geo", "analyze"):   # run_once counts the whole phase, not only this batch
            self._step("geo", len(rows))
        threshold = auto_threshold(self.db, self.s)
        decider = self.decider
        for r in rows:
            self._tick_phase("geo")
            if self.progress["step"] == "geo":   # alongside the AI part, the file shown is the AI one
                self.progress["current"] = r["file_name"]
            try:
                inferred = decider.unpack(r["data"])
                made_by = inferred[0].get("classifier") or classifiers.DEFAULT
                if made_by != self.s.classifier_model:   # model changed since (CLASSIFIER_MODEL): the AI part is made again
                    self.db.execute("DELETE FROM inferred WHERE asset_id = ?", (r["asset_id"],))
                    self.db.commit()
                    continue
                batch = decider.decide_many([inferred], self.s.groups)
            except Exception as e:
                self._failed(r["asset_id"], e)
                continue
            self._save([(r, None)], batch, threshold, made_by, geo=True)
            if saved is not None:
                saved.append(r["asset_id"])
        return len(rows)

    def _measure(self, speed: list[float], last: float, n: int) -> float:
        """Actual throughput (time per photo between two groups, pipelined stages included); returns the new mark."""
        now = time.monotonic()
        if last and now - last < 600:
            speed += [(now - last) / n] * n
            del speed[:-50]
        return now

    def _analyze_group(self, analyzer, items: list[tuple], threshold: float | None) -> None:
        """Analyse and save a batch of already downloaded photos. If the batch fails, each photo is retried
        alone: an unreadable photo does not make the others fail."""
        if not items:
            return
        args = self._args(items)
        try:
            fb = self.s.full_image_fallback
            g = self.s.groups
            batch = analyzer.analyze_many(args, fb, g) if len(items) > 1 else [analyzer.analyze(*args[0], fallback=fb, groups=g)]
        except Exception:
            if len(items) == 1:
                self._failed(items[0][0]["asset_id"], sys.exc_info()[1])
                return
            for item in items:
                self._analyze_group(analyzer, [item], threshold)
            return
        self._save(items, batch, threshold, classifiers.used_by(analyzer))

    def _save(self, items: list[tuple], batch: list, threshold: float | None, classifier: str, geo: bool = False) -> None:
        t0 = time.perf_counter()
        for (r, _), results in zip(items, batch):
            aid = r["asset_id"]
            try:
                new = self._prepare(aid, results, threshold, classifier)
                # Re-analysis: replace the automatic detections still pending, never the reviewed ones.
                self.db.execute("DELETE FROM detection WHERE asset_id = ? AND source = 'auto' AND status = 'pending'", (aid,))
                self._insert(new)
                self.db.execute("UPDATE asset SET analyzed_at = ?, analyzer = ?, fail_count = 0, last_error = NULL "
                                "WHERE asset_id = ?", (time.time(), classifiers.get(classifier).analyzer_id, aid))
                self.db.execute("DELETE FROM inferred WHERE asset_id = ?", (aid,))
                self.db.commit()
            except Exception as e:
                self._failed(aid, e)
        self._timed("save", t0, len(items))
        if geo:   # second phase: its own speed (the AI part is measured by _keep)
            self._last_done_geo = self._measure(self._speed_geo, self._last_done_geo, len(items))
        else:
            self._last_done = self._measure(self._speed, self._last_done, len(items))

    def _image_failed(self, aid: str, e: Exception, refused: dict[str, list], db: sqlite3.Connection) -> bool:
        """Image not received; True if the photo is there without its image yet. A 5xx answer can come from a photo the
        source cannot read as well as from an outage: nothing is counted until the next photos of the same source tell
        (OUTAGE_PHOTOS in a row: outage)."""
        there = False
        if is_missing(e):
            try:
                there = self._still_there(aid)
            except Exception as err:   # the source does not answer that either: judged on this error
                e = err
        if there:
            self._refused[aid] = self._cycle   # at a next cycle
            if time.time() - self._no_image.setdefault(aid, time.time()) > IMAGE_WAIT:
                log.warning("photo %s: still no preview in its source", aid)
                self._count_failure(aid, e, db)
            return True
        if not is_server_error(e):
            self._failed(aid, e, db)
            return False
        self._refused[aid] = self._cycle
        photos = refused.setdefault(self._owner.get(aid, ""), [])
        photos.append((aid, e))
        if len(photos) >= OUTAGE_PHOTOS:
            raise Unavailable(f"{type(e).__name__}: {e}"[:300]) from e
        return False

    def _still_there(self, aid: str) -> bool:
        """Photo whose image answers "not found": True if the source still knows it (Immich has not generated its
        preview yet), False if it is deleted or in the trash."""
        try:
            a = self.client_for(aid).get_asset(aid, missing_ok=True)
        except FileNotFoundError:   # removed source
            return False
        return a is not None and not a.get("isTrashed")

    def _count_refused(self, photos: list[tuple], db: sqlite3.Connection) -> None:
        """Images refused while the source answers for others: these photos are to blame."""
        for aid, e in photos:
            log.warning("image of photo %s refused by the source: %s", aid, e)
            self._count_failure(aid, e, db)

    @staticmethod
    def _count_failure(aid: str, e: BaseException, db: sqlite3.Connection) -> None:
        db.execute("UPDATE asset SET fail_count = fail_count + 1, last_error = ? WHERE asset_id = ?",
                   (f"{type(e).__name__}: {e}"[:500], aid))
        db.commit()

    def new_cycle(self) -> None:
        """The images refused at the previous cycle can be asked for again."""
        self._cycle += 1

    def _failed(self, aid: str, e: BaseException, db: sqlite3.Connection | None = None) -> None:
        """Failed photo: counted (given up after MAX_FAILURES), or hidden if it disappeared from Immich.
        db: connection of the calling thread (AI part in its own thread, see _both_phases)."""
        db = db or self.db
        db.rollback()
        service = from_service(e)
        if is_missing(e) and not service:
            self.mark_missing(aid, db)
            return
        if is_outage(e) if service else is_transient(e):
            # Network, Immich or GBIF temporarily unavailable (429: too many requests): the photo is not
            # to blame, it is not counted as failed. The analysis stops and resumes at the next cycle.
            raise Unavailable(f"{type(e).__name__}: {e}"[:300]) from e
        log.error("analysis failed for %s", aid, exc_info=e)
        self._count_failure(aid, e, db)

    def apply_skips(self) -> int:
        """Link RAW files to their JPG, then remove the automatic detections still pending from skipped
        photos (RAW pair, people if SKIP_PEOPLE), analysed before the rule applied.
        Reviewed detections stay. These photos go back to "to analyse": if the rule is lifted
        (SKIP_PEOPLE disabled, JPG deleted), they are analysed."""
        store.link_raw_twins(self.db)
        skipped = f"SELECT asset_id FROM asset WHERE NOT ({SKIPPED_NOT})"
        args = self.s.skip_args
        n = self.db.execute(f"DELETE FROM detection WHERE source = 'auto' AND status = 'pending' AND asset_id IN ({skipped}) "
                            "AND asset_id IN (SELECT asset_id FROM asset WHERE kind IS NOT 'VIDEO')", args).rowcount
        if not self.s.full_image_fallback:   # whole image classified with nothing detected: removed if the setting excludes it
            n += self.db.execute("DELETE FROM detection WHERE source = 'auto' AND status = 'pending' AND detector = 'image'").rowcount
        n += drop_unwanted(self.db, self.s)
        self.db.execute(f"UPDATE asset SET analyzed_at = NULL WHERE analyzed_at IS NOT NULL AND kind IS NOT 'VIDEO' "
                        f"AND asset_id IN ({skipped}) AND NOT EXISTS (SELECT 1 FROM detection d WHERE d.asset_id = asset.asset_id)", args)
        self.db.commit()
        if n:
            log.info("%d pending detection(s) removed: skipped photos (people, RAW paired with a JPG), whole "
                     "image without a detected subject, group not searched or manual detection", n)
        return n

    def prune(self) -> int:
        """Candidate filters applied to pending detections, if the settings changed."""
        key = json.dumps([self.s.exclude_extinct, self.s.hide_absent])
        if store.get_state(self.db, "pruned_with") == key:
            return 0
        self._step("prune")
        n = prune_pending(self.db, self.tx, self.s, checkpoint=self._checkpoint)
        store.set_state(self.db, "pruned_with", key)
        return n

    def start_prune(self) -> bool:
        """prune() in the background (after a settings change); False if a cycle is already running:
        it will be applied at the end of that cycle or the next one."""
        if not self.cycle_lock.acquire(blocking=False):
            return False
        def run():
            try:
                self._cycle_manual = False   # stopped by a setting: the next cycle runs prune() again
                self.progress.update(running=True, started=time.time(), finished=None, error=None, manual=True)
                log.info("settings applied to %d pending detection(s)", self.prune())
            except Interrupted:
                log.info("applying settings interrupted: resumed at the next cycle")
            except Exception:
                self.db.rollback()   # no transaction left open (see run_once)
                log.exception("applying settings failed")
            finally:
                self.progress.update(running=False, step=None, finished=time.time())
                self.cycle_lock.release()
        threading.Thread(target=run, daemon=True).start()
        return True

    def reanalyze(self, asset_id: str) -> int:
        """Immediate re-analysis of a photo. Like putting it back in the queue: reviewed or drawn detections stay,
        only the proposals awaiting review are replaced. Nothing is erased until the analysis has succeeded."""
        if not self.cycle_lock.acquire(timeout=5):
            raise Busy("a synchronisation cycle is running")
        self._cycle_manual = False
        try:
            r = self.db.execute("SELECT lat, lon FROM asset WHERE asset_id = ?", (asset_id,)).fetchone()
            if not r:
                raise KeyError(asset_id)
            self.turn_raw_boxes(asset_id)   # reviewed boxes are compared with the new ones
            results, classifier = self._analyze_asset(asset_id, r["lat"], r["lon"])
            rows = self._prepare(asset_id, results, auto_threshold(self.db, self.s), classifier)
            try:
                self.db.execute("DELETE FROM detection WHERE asset_id = ? AND status = 'pending' AND source != 'manual'", (asset_id,))
                self.db.execute("DELETE FROM inferred WHERE asset_id = ?", (asset_id,))
                n = self._insert(rows)
                self.db.execute("UPDATE asset SET analyzed_at = ?, analyzer = ?, fail_count = 0, last_error = NULL "
                                "WHERE asset_id = ?", (time.time(), classifiers.get(classifier).analyzer_id, asset_id))
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            return n
        finally:
            self.cycle_lock.release()

    def requeue(self, scope: str) -> int:
        return requeue(self.db, scope, self.s.classifier_model)
