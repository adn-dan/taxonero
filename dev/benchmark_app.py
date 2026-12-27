"""Decisions of the whole analysis (MegaDetector, OWLv2, crops, whole photo, GBIF) with BioCLIP 2 and 2.5: what the
thresholds of 2.5 are set on. Half "tune" only.

    python dev/benchmark_app.py detect              # boxes of both detectors, kept in boxes.json (long: OWLv2 on every photo)
    python dev/benchmark_app.py embed --model 2     # image embedding of every crop
    python dev/benchmark_app.py embed --model 2.5
    python dev/benchmark_app.py top                 # 20 best names of each crop, for a series of temperatures
    python dev/benchmark_app.py report              # calibration, species threshold, auto-confirmation
    python dev/benchmark_app.py top --half          # same names with the text embeddings in half precision, as on a GPU
    python dev/benchmark_app.py half                # what that changes: first names, decisions, auto-confirmations
    python dev/benchmark_app.py table               # species threshold of 2.5: right, wrong, photos stopped above the species
    python dev/benchmark_app.py check --photos removed --species 0.45 0.6   # errors on species removed from the 2.5 list

--photos removed (detect, embed, top, check): photos of dev/fetch_recent.py removed. Nothing is set on them.
HF_HOME must point to a folder with OWLv2. Results in data/dev/bioclip25/app-<photos>.
"""

import argparse
import copy
import json
import pickle
import time
from collections import Counter
from dataclasses import replace

import numpy as np
from benchmark_models import ROOT, photos, species, truth, vision, write
from complete_species import DIR

from taxonero import classifiers, store
from taxonero.autoconfirm import should_auto_confirm
from taxonero.pipeline import Analyzer, Box, Candidate, Detector, OpenVocabDetector, crop, open_image
from taxonero.taxonomy import RANKS, Taxonomy, species_name

SET = "tune"   # --photos
PHOTOS = photos(SET)
OUT = DIR / f"app-{SET}"
MODES = ("always", "fallback")   # OWLv2 on every photo (GPU), or only where MegaDetector finds nothing (CPU)
TEMPERATURES = [round(.6 + .1 * i, 1) for i in range(15)]
K = 20


def raw(b: Box) -> dict:
    return vars(b)


def detect(args) -> None:
    path = OUT / "boxes.json"
    known = json.loads(path.read_text()) if path.exists() else {}
    md, owl, t0, n = Detector(ROOT / "models/MDV6-apa-rtdetr-e.onnx"), OpenVocabDetector(device="cpu", min_score=.3), time.time(), 0
    for r in truth(SET):
        if r["file"] in known:
            continue
        image = open_image((PHOTOS / r["file"]).read_bytes())
        known[r["file"]] = {"md": [raw(b) for b in md.detect(image)], "owl": [raw(b) for b in owl.detect(image)]}
        n += 1
        if n % 25 == 0:
            write(path, json.dumps(known))
            print(f"{len(known)} photos, {(time.time() - t0) / n:.1f} s/photo", flush=True)
    write(path, json.dumps(known))


def prepared(r: dict, boxes: dict, mode: str) -> dict:
    """The photo as the application prepares it: boxes merged, crops, whole photo for a single subject."""
    image = open_image((PHOTOS / r["file"]).read_bytes())
    b = boxes[r["file"]]
    md, ov = [Box(**x) for x in b["md"]], [Box(**x) for x in b["owl"]]
    if mode == "fallback" and md:
        ov = []
    return Analyzer(None, None, None)._detect(image, md, ov, float(r["lat"]), float(r["lon"]), None, False)


def crops(r: dict, boxes: dict) -> dict:
    """key -> image of everything to classify, in both modes (the same crop once)."""
    out = {}
    for mode in MODES:
        p = prepared(r, boxes, mode)
        for b, im in zip(p["boxes"], p["crops"]):
            out[key(r, b)] = im
        if p["context"]:
            out[key(r, None)] = p["image"]
    k = subject(r, boxes)
    if k not in out:
        image, md = open_image((PHOTOS / r["file"]).read_bytes()), boxes[r["file"]]["md"]
        out[k] = crop(image, Box(**md[0])) if md else image
    return out


def subject(r: dict, boxes: dict) -> str:
    """Key of the main subject as dev/benchmark_models.py cuts it: first box of MegaDetector, otherwise the whole photo."""
    md = boxes[r["file"]]["md"]
    return key(r, Box(**md[0]) if md else None)


def key(r: dict, b: Box | None) -> str:
    return r["file"] + (f"#{b.x:.4f},{b.y:.4f},{b.w:.4f},{b.h:.4f}" if b else "#whole")


def save(path, arrays: dict) -> None:
    tmp = path.with_name(path.stem + ".part.npz")
    np.savez(tmp, **arrays)
    tmp.replace(path)


def embed(args) -> None:
    import torch
    from bioclip.predict import preprocess_img
    boxes = json.loads((OUT / "boxes.json").read_text())
    path = OUT / f"embeddings-{args.model}.npz"
    known = dict(np.load(path)) if path.exists() else {}
    tower, scale = vision(args.model)
    t0, n = time.time(), 0
    for i, r in enumerate(truth(SET)):
        todo = {k: im for k, im in crops(r, boxes).items() if k not in known}
        if todo:
            with torch.inference_mode():
                x = torch.nn.functional.normalize(tower(torch.stack([preprocess_img(im) for im in todo.values()])), dim=1).numpy()
            known.update(zip(todo, x))
            n += len(todo)
        if i % 50 == 49:
            save(path, known)
            print(f"{i + 1} photos, {len(known)} images, {(time.time() - t0) / max(1, n):.2f} s/image", flush=True)
    save(path, known | {"scale": np.array(scale)})


def top(args) -> None:
    """20 best names of each image, their logits, and the log of the sum over the whole list for each temperature: the
    confidence at any temperature without going through the list again. Both lists of 2.5 in one softmax."""
    f = dict(np.load(OUT / f"embeddings-{args.model}.npz"))
    scale = float(f.pop("scale"))
    keys, x = list(f), np.stack(list(f.values()))
    parts, labels = species(args.names if args.model == "2.5" else "2"), []
    for listed, _, used in parts:
        labels += [lineage for (lineage, _), u in zip(listed, used) if u]
    out = {}
    def product(some: np.ndarray, emb: np.ndarray) -> np.ndarray:
        if not args.half:
            return some @ emb
        # Kept in half precision, computed in full precision by pieces (SpeciesModel.logits).
        return np.concatenate([some @ emb[:, a:a + 65536].astype(np.float16).astype(np.float32) for a in range(0, emb.shape[1], 65536)], 1)

    for i in range(0, len(x), 64):
        z = scale * np.concatenate([product(x[i:i + 64], emb)[:, used] for _, emb, used in parts], 1)
        best = np.argpartition(z, -K, 1)[:, -K:]
        for j, row in enumerate(z):
            m, b = float(row.max()), best[j][np.argsort(-row[best[j]])]
            d = (row - m).astype(np.float64)
            out[keys[i + j]] = {"names": [labels[n] for n in b], "logits": [float(v) for v in d[b]],
                                "sum": {str(t): float(np.log(np.exp(d / t).sum())) for t in TEMPERATURES}}
    write(OUT / f"top-{args.model}{'-half' if args.half else ''}.json", json.dumps(out))
    print(len(out), "images,", len(labels), "names")


class Known(Taxonomy):
    """GBIF answers kept in memory: the same photos are decided hundreds of times."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.kept = {}

    def _keep(self, what, *args, **kw):
        k = (what, args, tuple(sorted(kw.items())))
        if k not in self.kept:
            self.kept[k] = getattr(super(), what)(*args, **kw)
        return self.kept[k]

    def match(self, *args, **kw):
        return self._keep("match", *args, **kw)

    def geo(self, *args, **kw):
        return self._keep("geo", *args, **kw)

    def prefetch_candidates(self, *args, **kw):
        k = ("prefetch", repr(args))
        if k not in self.kept:
            self.kept[k] = super().prefetch_candidates(*args, **kw)


class Decisions:
    """Decisions of the application on every photo, for a model, a temperature and a species threshold."""

    def __init__(self):
        self.rows, self.boxes = truth(SET), json.loads((OUT / "boxes.json").read_text())
        self.tx = Known(store.connect(ROOT / "data/bench-cache.sqlite"), user_agent="species-benchmark/0.1",
                        backbone=ROOT / "data/gbif/gbif-backbone.sqlite")
        kingdom = {"Plants": "Plantae", "Fungi": "Fungi"}
        self.truths = [self.tx.match(r["name"], kingdom=kingdom.get(r["group"], "Animalia"), enrich=False) for r in self.rows]
        self.tops = {m: json.loads((OUT / f"top-{m}.json").read_text()) for m in ("2", "2.5", "2.5-half") if (OUT / f"top-{m}.json").exists()}
        self.prep = {mode: [prepared(r, self.boxes, mode) for r in self.rows] for mode in MODES}
        self.analyzer = Analyzer(None, None, self.tx)

    def candidates(self, model: str, k: str, t: float) -> list[Candidate]:
        x, out = self.tops[model][k], []
        for lineage, z in zip(x["names"], x["logits"]):
            name = species_name(lineage[5], lineage[6])
            lin = {r: v for r, v in zip(RANKS[:-1], lineage) if v} | {"species": name, "genus": name.split()[0]}
            out.append(Candidate(name=name, score=float(np.exp(z / t - x["sum"][str(t)])), lineage=lin))
        return out

    def of(self, model: str, mode: str, t: float = 1.0, threshold: float = .5) -> list[list]:
        """One list of analyses per photo known to GBIF as a species."""
        base = classifiers.get("bioclip-2" if model == "2" else "bioclip-2.5-huge")
        # Kept as they come: an interrupted report goes on from there.
        path = OUT / "decisions" / f"{model}-{mode}-{t}-{threshold}.pkl"
        if path.exists() and path.stat().st_mtime > (OUT / f"top-{model}.json").stat().st_mtime:
            return pickle.loads(path.read_bytes())
        out = []
        classifiers.SPECS["bench"] = replace(base, id="bench", temperature=t, species_threshold=threshold)
        try:
            for r, true, p in zip(self.rows, self.truths, self.prep[mode]):
                if not true or true.rank != "species":
                    continue
                # Copied: a decision changes the boxes (kingdom of a false animal), and the next settings would start from them.
                p = copy.deepcopy({k: v for k, v in p.items() if k not in ("image", "crops")})
                done = self.analyzer._decide(p | {"classifier": "bench"}, [self.candidates(model, key(r, b), t) for b in p["boxes"]],
                                             self.candidates(model, key(r, None), t) if p["context"] else None)
                out.append([Found(r, a, true.gbif_key) for a in done])
        finally:
            del classifiers.SPECS["bench"]
        path.parent.mkdir(exist_ok=True)
        path.with_suffix(".part").write_bytes(pickle.dumps(out))
        path.with_suffix(".part").replace(path)
        return out


class Found:
    """One detection: what the thresholds look at."""

    def __init__(self, r: dict, a, true: int):
        c = a.decision.candidates
        self.file, self.group, self.truth = r["file"], r["group"], r["name"]
        self.first = (c[0].accepted_name or c[0].name) if c else None
        self.conf, self.ok = c[0].posterior if c else 0.0, bool(c) and c[0].gbif_key == true
        self.species = a.decision.rank == "species"
        self.taxon, self.rank = a.decision.gbif_key or a.decision.name, a.decision.rank
        # Everything but the confidence: green badge, no runner-up, group, frame.
        self.sure = should_auto_confirm(a, 0.0, .05, set(classifiers.get("bench").weak_groups))


def proposed(photos: list[list[Found]]) -> tuple[int, int]:
    """(species proposed, wrong ones). A second subject of the photo, which the observation does not name, counts as wrong:
    the same rule for both models."""
    d = [f.ok for p in photos for f in p if f.species]
    return len(d), len(d) - sum(d)


def confirmed(photos: list[list[Found]], threshold: float) -> tuple[int, int]:
    """(confirmed without review, wrong ones)."""
    d = [f.ok for p in photos for f in p if f.sure and f.conf >= threshold]
    return len(d), len(d) - sum(d)


def log_loss(photos: list[list[Found]]) -> float:
    """Of the confidence in the first name, on the most certain detection of each photo: lowest when "80 %" is right
    80 times out of 100."""
    best = [p[0] for p in photos if p]
    return float(np.mean([-np.log(min(max(f.conf if f.ok else 1 - f.conf, 1e-3), 1)) for f in best]))


def rate(n: int, wrong: int) -> float:
    return wrong / n if n else 0.0


def text(n: int, wrong: int) -> str:
    return f"{wrong}/{n} wrong ({100 * rate(n, wrong):.1f} %), {n - wrong} right"


THRESHOLDS = [round(.3 + .05 * i, 2) for i in range(13)]
AUTO = [round(.5 + .01 * i, 2) for i in range(50)]


def report(args) -> None:
    """Settings of 2.5 chosen on four fifths of the species, judged on the last fifth, five times. Same settings for both
    ways of running OWLv2: the choice adds them up."""
    d, cache = Decisions(), {}

    def get(model: str, t: float = 1.0, threshold: float = .5) -> dict[str, list]:
        k = (model, t, threshold)
        if k not in cache:
            cache[k] = {mode: d.of(model, mode, t, threshold) for mode in MODES}
        return cache[k]

    ref = get("2")
    names = [r["name"] for r, true in zip(d.rows, d.truths) if true and true.rank == "species"]
    order = list(dict.fromkeys(names))
    np.random.default_rng(1).shuffle(order)
    fold = np.array([order.index(n) % 5 for n in names])   # by species: the photos of one are never on both sides
    part = lambda photos, keep: [p for p, k in zip(photos, keep) if k]
    add = lambda f, x, keep, *a: tuple(map(sum, zip(*(f(part(x[m], keep), *a) for m in MODES))))

    def choose(keep) -> tuple[float, float, float | None]:
        t = min(TEMPERATURES, key=lambda t: sum(log_loss(part(get("2.5", t)[m], keep)) for m in MODES))
        limit = rate(*add(proposed, ref, keep))
        good = [(n - w, -th) for th in THRESHOLDS for n, w in [add(proposed, get("2.5", t, th), keep)] if rate(n, w) <= limit]
        th = -max(good)[1] if good else max(THRESHOLDS)
        # Strictest threshold that confirms as many right species as BioCLIP 2 does, never with a higher error rate: the
        # lowest one allowed would only add errors, "no runner-up above 5 %" being what sorts below 0.9.
        right, wrong = (lambda n, w: (n - w, rate(n, w)))(*add(confirmed, ref, keep, .85))
        tried = [(a, *add(confirmed, get("2.5", t, th), keep, a)) for a in AUTO if a >= th]
        allowed = [(a, n - w) for a, n, w in tried if n and rate(n, w) <= wrong]
        auto = max((a for a, ok in allowed if ok >= right), default=min((a for a, _ in allowed), default=None))
        return t, th, auto

    everything = np.ones(len(names), bool)
    print(f"{len(names)} photos, {len(order)} species")
    for t in TEMPERATURES:
        print(f"  temperature {t}: log loss " + ", ".join(f"{m} {log_loss(get('2.5', t)[m]):.4f}" for m in MODES), flush=True)
    print("  BioCLIP 2 as it is: " + ", ".join(f"{m} {log_loss(ref[m]):.4f}" for m in MODES))
    held = {m: {"species": Counter(), "auto": Counter(), "plain": Counter()} for m in MODES}
    for k in range(5):
        t, th, auto = choose(fold != k)
        print(f"fold {k}: temperature {t}, species {th}, auto-confirmation {auto}", flush=True)
        for m in MODES:
            test = part(get("2.5", t, th)[m], fold == k)
            for name, (n, w) in (("species", proposed(test)), ("auto", confirmed(test, auto) if auto else (0, 0)),
                                 ("plain", confirmed(part(get("2.5", t, th)[m], fold == k), .85))):
                held[m][name].update(n=n, wrong=w)
    t, th, auto = choose(everything)
    write(OUT / "settings.json", json.dumps({"temperature": t, "species": th, "auto": auto}))
    print(f"\nall photos: temperature {t}, species {th}, auto-confirmation {auto}")
    for m in MODES:
        print(f"\nOWLv2 {m}")
        print("  species proposed, BioCLIP 2           ", text(*proposed(ref[m])))
        print("  species proposed, 2.5 as it is (0.5)  ", text(*proposed(get("2.5")[m])))
        print("  species proposed, 2.5 cross-validated ", text(held[m]["species"]["n"], held[m]["species"]["wrong"]))
        print("  species proposed, 2.5 final settings  ", text(*proposed(get("2.5", t, th)[m])))
        print("  auto-confirmed, BioCLIP 2 (0.85)      ", text(*confirmed(ref[m], .85)))
        print("  auto-confirmed, 2.5 as it is (0.85)   ", text(*confirmed(get("2.5")[m], .85)))
        print("  auto-confirmed, 2.5 cross-validated   ", text(held[m]["auto"]["n"], held[m]["auto"]["wrong"]))
        print("  same, 0.85 after the correction       ", text(held[m]["plain"]["n"], held[m]["plain"]["wrong"]))
        if auto:
            print("  auto-confirmed, 2.5 final settings    ", text(*confirmed(get("2.5", t, th)[m], auto)))
        for a in (.85, .9, .95, .97, .98, .99):
            print(f"    2.5, temperature {t}, at {a}: {text(*confirmed(get('2.5', t, th)[m], a))}   BioCLIP 2 at {a}: {text(*confirmed(ref[m], a))}")
        for label, x, a in (("BioCLIP 2", ref, .85), ("2.5", get("2.5", t, th), auto or .85)):
            for f in (f for p in x[m] for f in p if f.sure and f.conf >= a and not f.ok):
                print(f"    wrong, {label}: {f.group}, {f.truth} -> {f.first} ({f.conf:.3f}) {f.file}")


def half(args) -> None:
    """Text embeddings in half precision against full precision, on every image and every photo."""
    d = Decisions()
    full, less = d.tops["2.5"], d.tops["2.5-half"]
    same = lambda n: sum(full[k]["names"][:n] == less[k]["names"][:n] for k in full)
    gap = max(abs(np.exp(full[k]["logits"][0] - full[k]["sum"]["1.0"]) - np.exp(less[k]["logits"][0] - less[k]["sum"]["1.0"])) for k in full)
    print(f"{len(full)} images: same first name {same(1)}, same first five in the same order {same(5)}, largest gap of the first confidence {gap:.1e}")
    chosen = json.loads((OUT / "settings.json").read_text())
    for title, t, th, auto in (("settings of 2.5", chosen["temperature"], chosen["species"], chosen["auto"] or .85), ("as BioCLIP 2", 1.0, .5, .85)):
        for mode in MODES:
            a, b = d.of("2.5", mode, t, th), d.of("2.5-half", mode, t, th)
            n = [0, 0, 0, 0]
            for x, y in zip(a, b):
                n[0] += [(f.taxon, f.rank) for f in x] == [(f.taxon, f.rank) for f in y]
                sure = [[(f.taxon, f.sure and f.conf >= auto) for f in p] for p in (x, y)]
                n[1] += sure[0] == sure[1]
                n[2], n[3] = n[2] + sum(s for _, s in sure[0]), n[3] + sum(s for _, s in sure[1])
                if sure[0] != sure[1] or [(f.taxon, f.rank) for f in x] != [(f.taxon, f.rank) for f in y]:
                    print("    different:", x[0].file if x else y[0].file, [(f.first, f.rank, round(f.conf, 5), f.sure) for f in x], [(f.first, f.rank, round(f.conf, 5), f.sure) for f in y])
            print(f"{title} (temperature {t}, species {th}, auto-confirmation {auto}), OWLv2 {mode}: {len(a)} photos, same decisions {n[0]}, "
                  f"same auto-confirmations {n[1]} ({n[2]} in full precision, {n[3]} in half)")


def kinds(photos: list[list[Found]]) -> tuple[int, int, int]:
    """Photos with a species proposed, stopped at the genus or above, without any name."""
    ranks = [{f.rank for f in p} - {"none"} for p in photos]
    named = sum("species" in r for r in ranks)
    return named, sum(bool(r) for r in ranks) - named, sum(not r for r in ranks)


def table(args) -> None:
    """Species threshold of 2.5 at its temperature. A line has nothing adjusted to the photos; the choice of a line has, so
    it is made on four fifths of the species and judged on the last fifth, five times."""
    d, t = Decisions(), classifiers.get("bioclip-2.5-huge").temperature
    grid = [round(.45 + .05 * i, 2) for i in range(8)]
    ref = {m: d.of("2", m) for m in MODES}
    found = {th: {m: d.of("2.5", m, t, th) for m in MODES} for th in grid}
    names = [r["name"] for r, true in zip(d.rows, d.truths) if true and true.rank == "species"]
    order = list(dict.fromkeys(names))
    np.random.default_rng(1).shuffle(order)
    fold = np.array([order.index(n) % 5 for n in names])   # same folds as report
    part = lambda photos, keep: [p for p, k in zip(photos, keep) if k]
    right = lambda photos: (lambda n, w: n - w)(*proposed(photos))

    def choose(keep) -> float | None:
        """Strictest threshold with at least as many right species as BioCLIP 2 in both modes."""
        return max((th for th in grid if all(right(part(found[th][m], keep)) >= right(part(ref[m], keep)) for m in MODES)), default=None)

    def line(title: str, photos: list) -> None:
        (n, w), (named, above, nothing) = proposed(photos), kinds(photos)
        a = confirmed(photos, .85 if title == "BioCLIP 2" else .97)
        print(f"  {title:18s} right {n - w:4d}   wrong {w:4d} ({100 * rate(n, w):.1f} %)   photos: species {named}, genus or above {above}, "
              f"no name {nothing}   auto-confirmed {a[0]}, wrong {a[1]}")

    chosen = [choose(fold != k) for k in range(5)]
    for m in MODES:
        print(f"OWLv2 {m}, {len(names)} photos")
        line("BioCLIP 2", ref[m])
        for th in grid:
            line(f"2.5 at {th}", found[th][m])
        if None not in chosen:
            line("2.5, held-out", [p for k in range(5) for p in part(found[chosen[k]][m], fold == k)])
        for k in range(5):
            print(f"    fold {k}: chosen {chosen[k]}, right on the held-out fifth: BioCLIP 2 {right(part(ref[m], fold == k))}, "
                  + ", ".join(f"{th}: {right(part(found[th][m], fold == k))}" for th in grid))
    print("chosen on all photos:", choose(np.ones(len(names), bool)))


def check(args) -> None:
    """Wrong species and wrong auto-confirmations with settings already chosen elsewhere."""
    d, t = Decisions(), classifiers.get("bioclip-2.5-huge").temperature
    auto = (.97, .98, .99, .995, .999)
    for m in MODES:
        ref = d.of("2", m)
        print(f"OWLv2 {m}, {len(ref)} photos")
        for title, x, thresholds in [("BioCLIP 2", ref, (.85,))] + [(f"2.5 at {th}", d.of("2.5", m, t, th), auto) for th in args.species]:
            print(f"  {title:12s} species {text(*proposed(x))}, on {sum(any(f.species and not f.ok for f in p) for p in x)} photos; photos: "
                  "species {}, genus or above {}, no name {}".format(*kinds(x)))
            for a in thresholds:
                print(f"    auto-confirmed at {a}: {text(*confirmed(x, a))}")
            for f in (f for p in x for f in p if f.sure and f.conf >= thresholds[0]):
                print(f"      {'right' if f.ok else 'wrong'}: {f.group}, {f.truth} -> {f.first} ({f.conf:.4f}) {f.file}")


def main() -> None:
    global SET, PHOTOS, OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["detect", "embed", "top", "report", "half", "table", "check"])
    ap.add_argument("--model", choices=["2", "2.5"], default="2.5")
    ap.add_argument("--names", choices=["shifted", "removed"], default="removed", help="names added to the 2.5 list (benchmark_models.py)")
    ap.add_argument("--half", action="store_true", help="top: text embeddings in half precision")
    ap.add_argument("--photos", choices=["tune", "removed", "final"], default="tune")
    ap.add_argument("--species", type=float, nargs="+", default=[.45], help="check: species thresholds of 2.5")
    args = ap.parse_args()
    if args.photos != "tune" and args.step in ("report", "half", "table"):
        ap.error("settings are chosen on the first half only")
    if args.photos == "final" and args.step == "check":
        ap.error("the second half is looked at once, by dev/evaluate_models.py")
    SET, PHOTOS, OUT = args.photos, photos(args.photos), DIR / f"app-{args.photos}"
    OUT.mkdir(parents=True, exist_ok=True)
    {"detect": detect, "embed": embed, "top": top, "report": report, "half": half, "table": table, "check": check}[args.step](args)


if __name__ == "__main__":
    main()
