"""BioCLIP 2 against BioCLIP 2.5 Huge, with the published species list and the completed one (dev/complete_species.py).

    python dev/benchmark_models.py embed    # crops of the main subject, then image embeddings of each model
    python dev/benchmark_models.py match    # 20 best names of each variant
    python dev/benchmark_models.py score    # right species, with and without the geographic filter, per group

Photos of dev/fetch_recent.py, half "tune" only: the other one is kept for the published figures (--half final).
--half removed: photos of species the authors removed from the 2.5 list (dev/fetch_recent.py removed).
Results in data/dev/bioclip25/bench-<half>, one file per model and preprocessing.
"""

import argparse
import copy
import csv
import json
import math
import time
from pathlib import Path

import numpy as np
from complete_species import DIR, accepted, missing, names, shifted
from PIL import Image

from taxonero import store
from taxonero.pipeline import Candidate, Detector, crop, decide, open_image, rerank
from taxonero.taxonomy import RANKS, Taxonomy, species_name

ROOT = Path(__file__).parent.parent
MODELS = {"2": ("bioclip-2.open_clip_config.json", "bioclip-2.open_clip_model.safetensors"),
          "2.5": ("open_clip_config.json", "open_clip_model.safetensors")}
# variant: (image embeddings, species list)
VARIANTS = {"BioCLIP 2": ("2-stretch", "2"), "2.5 published": ("2.5-stretch", "published"),
            "2.5 + shifted": ("2.5-stretch", "shifted"), "2.5 + shifted + removed": ("2.5-stretch", "removed"),
            "2.5 + shifted, cut": ("2.5-cut", "shifted")}
K = 20


def photos(half: str) -> Path:
    return Path(__file__).parent / ("photos_removed" if half == "removed" else "photos_recent")


def truth(half: str) -> list[dict]:
    return [r for r in csv.DictReader(open(photos(half) / "truth.csv")) if r["half"] == half]


def crops(rows: list[dict], out: Path) -> list[Image.Image]:
    """Main subject as the application cuts it; the whole photo when the detector finds nothing (plants, fungi)."""
    folder = out / "crops"
    folder.mkdir(parents=True, exist_ok=True)
    det = None
    for r in rows:
        path = folder / f"{Path(r['file']).stem}.png"
        if not path.exists():
            det = det or Detector(ROOT / "models/MDV6-apa-rtdetr-e.onnx")
            image = open_image((photos(r["half"]) / r["file"]).read_bytes())
            boxes = det.detect(image)
            (crop(image, boxes[0]) if boxes else image).save(path)
    return [Image.open(folder / f"{Path(r['file']).stem}.png").convert("RGB") for r in rows]


def vision(model: str):
    """Image part alone of a model, and its scale."""
    import torch
    from open_clip.model import _build_vision_tower
    from safetensors import safe_open
    cfg = json.loads((DIR / MODELS[model][0]).read_text())["model_cfg"]
    with torch.device("meta"):
        tower = _build_vision_tower(cfg["embed_dim"], cfg["vision_cfg"])
    with safe_open(DIR / MODELS[model][1], "pt") as f:
        tower.load_state_dict({k[7:]: f.get_tensor(k) for k in f.keys() if k.startswith("visual.")}, strict=True, assign=True)
        scale = math.exp(f.get_tensor("logit_scale").item())
    return tower.eval(), scale


def embed(args, out: Path) -> None:
    import torch
    from bioclip.predict import preprocess_img
    from torchvision import transforms as T
    # "cut": preprocessing of the model configuration (short side at 224 px, centre), "stretch": the one of pybioclip.
    cut = T.Compose([T.Resize(224, T.InterpolationMode.BICUBIC, antialias=True), T.CenterCrop(224), T.ToTensor(), preprocess_img.transforms[-1]])
    images = crops(truth(args.half), out)
    for name, model, prepare in (("2-stretch", "2", preprocess_img), ("2.5-stretch", "2.5", preprocess_img), ("2.5-cut", "2.5", cut)):
        if (out / f"{name}.npz").exists():
            continue
        tower, scale = vision(model)
        rows, t0 = [], time.time()
        with torch.inference_mode():
            for i in range(0, len(images), 4):
                x = tower(torch.stack([prepare(im) for im in images[i:i + 4]]))
                rows.append(torch.nn.functional.normalize(x, dim=1).numpy())
        np.savez(out / f"{name}.npz", x=np.concatenate(rows), scale=scale)
        print(f"{name}: {(time.time() - t0) / len(images):.2f} s/photo", flush=True)
        del tower


def species(which: str) -> list[tuple[list, np.ndarray, np.ndarray]]:
    """Parts of a list: names, embeddings in columns (mmap), columns to use."""
    if which == "2":
        listed = names("txt_emb_bioclip-2.json")
        return [(listed, np.load(DIR / "txt_emb_bioclip-2.npy", mmap_mode="r"), np.ones(len(listed), bool))]
    listed = names("txt_emb_bioclip-2.5-vith14.json")
    parts = [(listed, np.load(DIR / "txt_emb_bioclip-2.5-vith14.npy", mmap_mode="r"),
              np.array([which == "published" or not shifted(x) for x, _ in listed]))]
    if which != "published":
        added, used = names("txt_emb_complement.json"), np.array(json.loads((DIR / "txt_emb_complement.images.json").read_text())) > 0
        if which == "removed":   # with the names the authors removed, when GBIF accepts them as species
            keep = {r[0] for r in accepted([r for r in missing() if not r[2]])}
            used |= np.array([x in keep for x, _ in added])
        parts.append((added, np.load(DIR / "txt_emb_complement.npy", mmap_mode="r"), used))
    return parts


def write(path: Path, text: str) -> None:
    """Whole file or nothing: a step cut in the middle is not taken for a finished one."""
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text)
    tmp.replace(path)


def match(args, out: Path) -> None:
    for variant, (features, which) in VARIANTS.items():
        path = out / f"top-{variant}.json"
        if path.exists() and path.stat().st_mtime > (out / f"{features}.npz").stat().st_mtime:
            continue   # done before an interruption
        f, parts, labels, added = np.load(out / f"{features}.npz"), species(which), [], []
        for n, (listed, _, used) in enumerate(parts):
            labels += [lineage for (lineage, _), u in zip(listed, used) if u]
            added += [n > 0] * int(used.sum())
        rows = []
        for x in np.array_split(f["x"], math.ceil(len(f["x"]) / 64)):   # 64 photos at a time: 0.25 GB per table
            # One softmax over both lists, otherwise the confidences are wrong.
            p = float(f["scale"]) * np.concatenate([(x @ emb)[:, used] for _, emb, used in parts], 1)
            p = np.exp(p - p.max(1, keepdims=True))
            p /= p.sum(1, keepdims=True)
            for row, best in zip(p, np.argpartition(p, -K, 1)[:, -K:]):
                rows.append([(labels[j], float(row[j]), added[j]) for j in best[np.argsort(-row[best])]])
        write(path, json.dumps(rows))
        print(variant, len(labels), "names", flush=True)


def candidates(row: list) -> list[Candidate]:
    result = []
    for lineage, score, _ in row:
        lin = {r: v for r, v in zip(RANKS[:-1], lineage) if v}
        name = species_name(lineage[5], lineage[6])
        lin["species"], lin["genus"] = name, name.split()[0]
        result.append(Candidate(name=name, score=score, lineage=lin))
    return result


def score(args, out: Path) -> None:
    rows = truth(args.half)
    db = store.connect(ROOT / "data/bench-cache.sqlite")
    tx = Taxonomy(db, user_agent="species-benchmark/0.1", backbone=ROOT / "data/gbif/gbif-backbone.sqlite")
    kingdom = {"Plants": "Plantae", "Fungi": "Fungi"}
    truths = [tx.match(r["name"], kingdom=kingdom.get(r["group"], "Animalia"), enrich=False) for r in rows]
    known = [t and t.rank == "species" for t in truths]
    if not all(known):
        print("not a species for GBIF, left out:", [r["name"] for r, k in zip(rows, known) if not k])
    result = {}
    for variant in VARIANTS:
        top = json.loads((out / f"top-{variant}.json").read_text())
        for geo in (False, True):
            path = out / f"score-{variant}-{'geo' if geo else 'alone'}.json"
            if path.exists() and path.stat().st_mtime > (out / f"top-{variant}.json").stat().st_mtime:
                result[f"{variant}|{'geo' if geo else 'alone'}"] = json.loads(path.read_text())
                continue
            res = []
            for i, r in enumerate(rows):
                if not known[i]:
                    continue
                where = (float(r["lat"]), float(r["lon"])) if geo else (None, None)
                ranked = rerank(copy.deepcopy(candidates(top[i])), tx, *where)
                keys = [c.gbif_key for c in ranked[:5]]
                d = decide(copy.deepcopy(ranked), tx)
                res.append({"file": r["file"], "group": r["group"], "truth": r["name"], "first": ranked[0].name, "class": ranked[0].lineage.get("class", ""),
                            "order": ranked[0].lineage.get("order", ""), "p": ranked[0].posterior,
                            "top1": keys[0] == truths[i].gbif_key, "top5": truths[i].gbif_key in keys,
                            "wrong": d.rank == "species" and d.gbif_key != truths[i].gbif_key, "added": bool(top[i][0][2])})
            result[f"{variant}|{'geo' if geo else 'alone'}"] = res
            write(path, json.dumps(res))
            print(variant, geo, flush=True)
    write(out / "score.json", json.dumps(result))
    report(out)


def interval(a: list[bool], b: list[bool]) -> tuple[float, float, float]:
    """Difference b - a in points on the same photos, with its 95 % interval (bootstrap)."""
    d, rng = np.array(b, float) - np.array(a, float), np.random.default_rng(1)
    m = d[rng.integers(0, len(d), (10000, len(d)))].mean(1) * 100
    return d.mean() * 100, *np.quantile(m, (.025, .975))


def report(out: Path) -> None:
    result = json.loads((out / "score.json").read_text())
    groups = list(dict.fromkeys(r["group"] for r in next(iter(result.values()))))
    for geo in ("geo", "alone"):
        for m in ("top1", "top5"):
            print(f"\n{m}, {'with' if geo == 'geo' else 'without'} the geographic filter")
            print(f"{'':20s}{'n':>4s}" + "".join(f"{v:>20s}" for v in VARIANTS))
            for g in (*groups, "All"):
                cells = [[r[m] for r in result[f"{v}|{geo}"] if g in ("All", r["group"])] for v in VARIANTS]
                print(f"{g:20s}{len(cells[0]):4d}" + "".join(f"{100 * np.mean(c):19.1f}%" for c in cells))
        for a, b in (("BioCLIP 2", "2.5 + shifted"), ("BioCLIP 2", "2.5 + shifted + removed"), ("2.5 published", "2.5 + shifted"), ("2.5 + shifted", "2.5 + shifted, cut")):
            print(f"\ntop1, {b} minus {a}")
            for g in (*groups, "All"):
                x, y = ([r["top1"] for r in result[f"{v}|{geo}"] if g in ("All", r["group"])] for v in (a, b))
                print("  %-20s %+5.1f  [%+.1f, %+.1f]" % (g, *interval(x, y)))
    for b in ("2.5 + shifted", "2.5 + shifted + removed"):
        # Do the added names attract the photos of the other groups?
        print(f"\n{b}: photos whose first name before any filter is an added one, then right answers lost and won against 2.5 published")
        pairs = list(zip(result["2.5 published|geo"], result[f"{b}|geo"]))
        for g in groups:
            rows = [(x, y) for x, y in pairs if x["group"] == g]
            print(f"  {g:20s}{len(rows):4d}{sum(y['added'] for _, y in rows):5d}"
                  f"{sum(x['top1'] and not y['top1'] for x, y in rows):5d}{sum(y['top1'] and not x['top1'] for x, y in rows):5d}")
        for x, y in pairs:
            if x["top1"] and not y["top1"]:
                print(f"    lost: {y['group']}, {y['truth']} -> {y['first']} ({y['class']}, {y['order']})")
    for v in VARIANTS:
        rows = result[f"{v}|geo"]
        print(f"{v}: wrong species decided {sum(r['wrong'] for r in rows)}/{len(rows)} (geographic filter)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["embed", "match", "score", "report"])
    ap.add_argument("--half", choices=["tune", "final", "removed"], default="tune")
    args = ap.parse_args()
    out = DIR / f"bench-{args.half}"
    out.mkdir(parents=True, exist_ok=True)
    report(out) if args.step == "report" else {"embed": embed, "match": match, "score": score}[args.step](args, out)


if __name__ == "__main__":
    main()
