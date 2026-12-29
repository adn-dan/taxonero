"""Final comparison of BioCLIP 2 and BioCLIP 2.5 Huge in the whole analysis, with settings frozen beforehand.

    python dev/evaluate_models.py --photos tune     # trial on the first half: known figures must come back
    python dev/evaluate_models.py --photos final    # second half, ONCE

Everything below was written before any result of the second half was seen. No setting changes after it.

DECISION RULE. Huge becomes the default of NEW installations with a GPU if, on the second half, the four conditions hold:
  1. exact species: at least +2 points, and the 95 % confidence interval of the difference excludes zero;
  2. precision of the automatic confirmations not lower: its error rate, wrong / confirmed, is not above that of BioCLIP 2.
     The rates measured decide; the numbers and the uncertainty are given next to them;
  3. no group of at least 30 photos loses more than 5 points of exact species;
  4. the whole analysis fits in the memory of the advised graphics card: measured elsewhere (dev/measure_app.py).
Otherwise Huge stays an option and the default does not change.

WHAT DECIDES. OWLv2 on every photo ("always"), the default with a GPU. "fallback" is given for information only.

EXACT SPECIES. First name of the most certain detection of the photo (the one the application lists first), whatever its
confidence, after the geographic filter. A photo without any detection counts as a failure for both models. Photos whose
species GBIF does not accept as a species are left out for both models, and listed. The size of a group (condition 3) counts all
its photos, those left out included; its points are computed on the others.

UNCERTAINTY. Bootstrap by observer: the observers are drawn with replacement, 10,000 times, each with all their photos, and
always the same ones for both models. 95 % interval: 2.5 % and 97.5 % quantiles. Fixed seed.

CONFIRMATIONS. BioCLIP 2 at 0.85, 2.5 at 0.97. A second subject of the photo, which the observation does not name, counts as
wrong for both models.

Results in data/dev/bioclip25/app-<photos>/evaluation.txt and .json. Each run on the second half is noted in runs.log; a second one
is refused without --again "reason".
"""

import argparse
import copy
import hashlib
import json
import math
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import benchmark_app as app
import numpy as np
from benchmark_models import DIR, ROOT, photos, truth, write

from taxonero import classifiers
from taxonero.autoconfirm import should_auto_confirm
from taxonero.config import Settings
from taxonero.pipeline import rerank

FROZEN = {"2": ("bioclip-2", 1.0, .5, .7, .85), "2.5": ("bioclip-2.5-huge", 1.7, .65, .7, .97)}
TITLES = {"2": "BioCLIP 2", "2.5": "2.5 Huge"}
GAIN, LOSS, GROUP, DRAWS = 2.0, 5.0, 30, 10_000
# First half, already known (dev/benchmark_app.py table, dev/benchmark_models.py score).
KNOWN = {("always", "2"): ((560, 109), (273, 19)), ("always", "2.5"): ((521, 62), (271, 15)),
         ("fallback", "2"): ((526, 81), (260, 14)), ("fallback", "2.5"): ((494, 41), (260, 11))}
KNOWN_SUBJECT = {("2", "geo"): 444, ("2", "alone"): 350, ("2.5", "geo"): 454, ("2.5", "alone"): 412}   # temperature 1


def check_settings() -> None:
    """The application itself carries the frozen settings."""
    for model_id, temperature, species, higher, auto in FROZEN.values():
        s = classifiers.SPECS[model_id]
        found = (s.temperature, s.species_threshold, s.higher_threshold,
                 s.defaults.get("auto_confirm_threshold", Settings.model_fields["auto_confirm_threshold"].default))
        assert found == (temperature, species, higher, auto), (model_id, found)


def outcome(a, true) -> str:
    """What the decision says of the photo: species right or wrong, higher rank right or wrong, no name."""
    d = a.decision if a else None
    if d is None:
        return "no detection"
    if d.rank == "none":
        return "no name"
    if d.rank == "species":
        return "species right" if d.gbif_key == true.gbif_key else "species wrong"
    return "above right" if true.lineage.get(d.rank) == d.name else "above wrong"


def exact(a, true) -> bool:
    return bool(a.decision.candidates) and a.decision.candidates[0].gbif_key == true.gbif_key


def first(a) -> str | None:
    c = a.decision.candidates
    return (c[0].accepted_name or c[0].name) if c else None


def analyse(d: app.Decisions, model: str, mode: str, geo: bool = True) -> list[dict]:
    """One line per photo, with the application's own functions."""
    model_id, t, _, _, auto = FROZEN[model]
    weak, out = set(classifiers.get(model_id).weak_groups), []
    for r, true, p in zip(d.rows, d.truths, d.prep[mode]):
        if not true or true.rank != "species":
            continue
        p = copy.deepcopy({k: v for k, v in p.items() if k not in ("image", "crops")}) | {"classifier": model_id}
        if not geo:
            p |= {"lat": None, "lon": None}
        done = d.analyzer._decide(p, [d.candidates(model, app.key(r, b), t) for b in p["boxes"]],
                                  d.candidates(model, app.key(r, None), t) if p["context"] else None)
        sure = [a for a in done if should_auto_confirm(a, auto, .05, weak)]
        out.append({"file": r["file"], "group": r["group"], "observer": r["observer"], "truth": r["name"],
                    "exact": bool(done) and exact(done[0], true), "outcome": outcome(done[0] if done else None, true),
                    "species": [exact(a, true) for a in done if a.decision.rank == "species"], "confirmed": [exact(a, true) for a in sure],
                    "wrong_names": [[first(a), round(a.decision.candidates[0].posterior, 3)] for a in sure if not exact(a, true)]})
    return out


def subject_alone(d: app.Decisions, model: str, t: float, geo: bool) -> int:
    """Main subject alone, neither OWLv2 nor whole photo averaged (measure of dev/benchmark_models.py)."""
    n = 0
    for r, true in zip(d.rows, d.truths):
        if true and true.rank == "species":
            ranked = rerank(d.candidates(model, app.subject(r, d.boxes), t), d.tx, *((float(r["lat"]), float(r["lon"])) if geo else (None, None)))
            n += ranked[0].gbif_key == true.gbif_key
    return n


def draws(rows: list[dict]) -> np.ndarray:
    """Number of times each photo is drawn, one line per draw: whole observers, drawn with replacement."""
    who = {o: i for i, o in enumerate(dict.fromkeys(r["observer"] for r in rows))}
    of = np.array([who[r["observer"]] for r in rows])
    rng = np.random.default_rng(1)
    return np.stack([np.bincount(rng.integers(0, len(who), len(who)), minlength=len(who))[of] for _ in range(DRAWS)])


def ratio_gap(w: np.ndarray, a: tuple, b: tuple) -> tuple[float, float, float]:
    """Difference b - a in points of two ratios (numerator, denominator: one value per photo), with its 95 % interval."""
    rate = lambda x, w: (w @ x[0]) / np.maximum(w @ x[1], 1)
    one = np.ones(w.shape[1])
    return (100 * float(rate(b, one) - rate(a, one)), *(float(q) for q in np.quantile(100 * (rate(b, w) - rate(a, w)), (.025, .975))))


def wilson(k: int, n: int) -> str:
    if not n:
        return "-"
    p, z = k / n, 1.96
    mid, half = (p + z * z / (2 * n)) / (1 + z * z / n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return f"{100 * (mid - half):.1f} to {100 * (mid + half):.1f} %"


def counts(rows: list[dict], what: str) -> tuple[int, int]:
    """(number, wrong ones) of the species proposed or of the confirmations."""
    x = [ok for r in rows for ok in r[what]]
    return len(x), len(x) - sum(x)


def errors(rows: list[dict], what: str) -> tuple[np.ndarray, np.ndarray]:
    """(wrong ones, number) per photo."""
    return np.array([len(r[what]) - sum(r[what]) for r in rows], float), np.array([len(r[what]) for r in rows], float)


def evaluate(which: str) -> tuple[str, dict]:
    d = app.Decisions()
    lines, result, say = [], {}, lambda s="": lines.append(s)
    res = {(mode, m): analyse(d, m, mode) for mode in app.MODES for m in FROZEN}
    alone = {(mode, m): analyse(d, m, mode, geo=False) for mode in app.MODES for m in FROZEN}
    kept = res["always", "2"]
    size = Counter(r["group"] for r in d.rows)
    say(f"Photos {which}: {len(d.rows)}, of which {len(kept)} compared, {len({r['observer'] for r in kept})} observers")
    say("left out (not a species for GBIF): " + ", ".join(r["name"] for r, t in zip(d.rows, d.truths) if not t or t.rank != "species"))
    w = draws(kept)
    column = lambda rows, f: np.array([f(r) for r in rows], float)
    ones = np.ones(len(kept))
    for mode in app.MODES:
        a, b = res[mode, "2"], res[mode, "2.5"]
        say(f"\n===== OWLv2 {mode}: {'DECIDES' if mode == 'always' else 'for information'} =====")
        for title, x, y in (("with the geographic filter", a, b), ("without", alone[mode, "2"], alone[mode, "2.5"])):
            gap = ratio_gap(w, (column(x, lambda r: r["exact"]), ones), (column(y, lambda r: r["exact"]), ones))
            na, nb = sum(r["exact"] for r in x), sum(r["exact"] for r in y)
            say(f"exact species, {title}: BioCLIP 2 {na} ({100 * na / len(x):.1f} %), 2.5 {nb} ({100 * nb / len(y):.1f} %), "
                f"difference {gap[0]:+.1f} points [{gap[1]:+.1f}, {gap[2]:+.1f}]")
            if title.startswith("with the"):
                result[mode, "exact"] = gap
                say(f"    won {sum(q['exact'] and not p['exact'] for p, q in zip(x, y))} photos, lost {sum(p['exact'] and not q['exact'] for p, q in zip(x, y))}")
        say("final decision on the most certain detection of each photo:")
        for m in FROZEN:
            c = Counter(r["outcome"] for r in res[mode, m])
            say(f"    {TITLES[m]:10s} " + ", ".join(f"{k} {c[k]}" for k in ("species right", "species wrong", "above right", "above wrong", "no name", "no detection")))
        for what, title in (("species", "species proposed, all detections"), ("confirmed", "automatic confirmations")):
            na, nb = counts(a, what), counts(b, what)
            gap = ratio_gap(w, errors(a, what), errors(b, what))
            say(f"{title}:")
            for m, (n, k) in (("2", na), ("2.5", nb)):
                say(f"    {TITLES[m]:10s} {n}, {k} wrong ({100 * k / max(n, 1):.1f} %, 95 % interval {wilson(k, n)}), {n - k} right")
            say(f"    difference of the error rates {gap[0]:+.1f} points [{gap[1]:+.1f}, {gap[2]:+.1f}] (by observer)")
            result[mode, what] = (na, nb, gap)
        for m in FROZEN:
            for r in res[mode, m]:
                for name, p in r["wrong_names"]:
                    say(f"    wrong confirmation, {TITLES[m]}: {r['group']}, {r['truth']} -> {name} ({p}) {r['file']}")
        say("by group: exact species, then species proposed (wrong), then confirmations (wrong)")
        lost = []
        for g in size:
            i = [n for n, r in enumerate(a) if r["group"] == g]
            x, y = [a[n] for n in i], [b[n] for n in i]
            ea, eb = sum(r["exact"] for r in x), sum(r["exact"] for r in y)
            points = 100 * (eb - ea) / max(len(i), 1)
            gap = ratio_gap(w[:, i], (column(x, lambda r: r["exact"]), np.ones(len(i))), (column(y, lambda r: r["exact"]), np.ones(len(i))))
            f = lambda rows, what: "{} ({})".format(*counts(rows, what))
            say(f"    {g:20s} {size[g]:3d} photos, {len(i):3d} compared: {ea:3d} -> {eb:3d}, {points:+5.1f} points [{gap[1]:+.1f}, {gap[2]:+.1f}]   "
                f"proposed {f(x, 'species')} -> {f(y, 'species')}   confirmed {f(x, 'confirmed')} -> {f(y, 'confirmed')}")
            if size[g] >= GROUP and points < -LOSS:
                lost.append(f"{g} {points:+.1f} points, {ea - eb} photos fewer out of {len(i)}")
        result[mode, "lost"] = lost
    say("\nmain subject alone, without OWLv2 nor the whole photo (measure of dev/benchmark_models.py), for information:")
    single = {(m, t, geo): subject_alone(d, m, t, geo) for m in FROZEN for t in {1.0, FROZEN[m][1]} for geo in (True, False)}
    for (m, t, geo), n in single.items():
        say(f"    {TITLES[m]:10s} temperature {t}, {'with' if geo else 'without'} the geographic filter: {n} ({100 * n / len(kept):.1f} %)")
    if which == "tune":
        wrong = [f"{k}: {got} instead of {v}" for k, v in KNOWN.items()
                 if (got := (counts(res[k], "species"), counts(res[k], "confirmed"))) != v]
        wrong += [f"{k}: {got} instead of {v}" for k, v in KNOWN_SUBJECT.items() if (got := single[k[0], 1.0, k[1] == "geo"]) != v]
        say("\nknown figures: " + ("ALL FOUND AGAIN" if not wrong else "DIFFERENT, " + "; ".join(wrong)))
    gain, (na, nb, gap) = result["always", "exact"], result["always", "confirmed"]
    c = {1: gain[0] >= GAIN and gain[1] > 0, 2: nb[1] / max(nb[0], 1) <= na[1] / max(na[0], 1), 3: not result["always", "lost"]}
    say(f"\n===== CONDITIONS, OWLv2 on every photo{'' if which == 'final' else ' (TRIAL: the first half decides nothing)'} =====")
    word = lambda ok: "MET" if ok else "NOT MET"
    say(f"1. at least +{GAIN:.0f} points of exact species, interval above zero: {word(c[1])} ({gain[0]:+.1f} [{gain[1]:+.1f}, {gain[2]:+.1f}])")
    say(f"2. error rate of the confirmations not higher: {word(c[2])} ({na[1]}/{na[0]} -> {nb[1]}/{nb[0]}, {gap[0]:+.1f} points [{gap[1]:+.1f}, {gap[2]:+.1f}])")
    say(f"3. no group of {GROUP} photos or more loses more than {LOSS:.0f} points: {word(c[3])}" + "".join(f"\n     {x}" for x in result["always", "lost"]))
    say("4. memory of the graphics card: PENDING")
    say("=> " + ("default to be decided by condition 4" if all(c.values()) else "Huge stays an option, the default does not change"))
    return "\n".join(lines), {f"{mode} {m}": rows for (mode, m), rows in res.items()} | {f"{mode} {m} no geo": rows for (mode, m), rows in alone.items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--photos", choices=["tune", "final"], required=True)
    ap.add_argument("--again", help="second run on the final photos: why")
    args = ap.parse_args()
    check_settings()
    app.SET, app.PHOTOS, app.OUT = args.photos, photos(args.photos), DIR / f"app-{args.photos}"
    app.OUT.mkdir(parents=True, exist_ok=True)
    text = app.OUT / "evaluation.txt"
    if args.photos == "final":
        if text.exists() and not args.again:
            sys.exit("already run once: --again with the reason")
        # What ran, to be compared with the commit made before.
        codes = " ".join(f"{p.name}:{hashlib.sha256(p.read_bytes()).hexdigest()[:12]}" for p in
                         (Path(__file__), Path(app.__file__), ROOT / "src/taxonero/classifiers.py", ROOT / "src/taxonero/pipeline.py", photos("final") / "truth.csv"))
        with (app.OUT / "runs.log").open("a") as f:
            f.write(f"{time.strftime('%F %T')} {codes} {args.again or 'first run'}\n")
    # Each step in its own process (memory of the models given back); each goes on from what an interruption left.
    for step in (["detect"], ["embed", "--model", "2"], ["embed", "--model", "2.5"], ["top", "--model", "2"], ["top", "--model", "2.5"]):
        print(*step, flush=True)
        subprocess.run([sys.executable, app.__file__, *step, "--photos", args.photos], check=True)
    assert all(r["half"] == args.photos for r in truth(args.photos))
    print("decisions (GBIF)", flush=True)
    out, rows = evaluate(args.photos)
    write(app.OUT / "evaluation.json", json.dumps(rows))
    write(text, out + "\n")
    print(out)


if __name__ == "__main__":
    main()
