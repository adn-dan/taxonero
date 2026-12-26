"""BioCLIP 2.5 Huge: text embeddings of the species missing from its published list. A trial, not used by the application.

The list published for 2.5 lost every lineage with an empty intermediate rank (nearly all lizards, snakes, turtles, bony
fish...): https://huggingface.co/datasets/imageomics/TreeOfLife-200M/discussions/24. The text part of the model is run on
the names of the BioCLIP 2 list instead, as the authors do:
https://github.com/Imageomics/TreeOfLife-toolbox/blob/main/processing/scripts/make_txt_embedding.py

    python dev/complete_species.py check      # the method gives back the official embeddings, on a sample
    python dev/complete_species.py catalog    # names and number of images of the authors' catalog (needs polars)
    python dev/complete_species.py missing    # which names are missing, and why
    python dev/complete_species.py complete   # writes the embeddings of the missing names (can be interrupted)
    python dev/complete_species.py export --out data/models    # the two files the application reads (species_model.py)

Files in data/dev/bioclip25 (ignored by git), at the pinned revisions below.
"""

import argparse
import collections
import json
import random
import re
import time
from pathlib import Path

import numpy as np

from taxonero.taxonomy import species_name

DIR = Path(__file__).parent.parent / "data/dev/bioclip25"
MODEL = "imageomics/bioclip-2.5-vith14", "6e3d04e3d6522012c88181085c5ae666e14c45cd"
TEXTS = "imageomics/TreeOfLife-200M", "5f2dc493b3dc0e544438a04038ab15faa646b749"
CATALOG = "97e2340877d3a2ccad78078431fa68f404ed4870"   # revision of the 2.5 catalog in TEXTS
SHA256 = {
    "open_clip_model.safetensors": "ac2e37c2f89ef8e6b889176a9a3f418970ad9db15a218bd29e3321e95c46ae97",
    "txt_emb_bioclip-2.5-vith14.npy": "d1cc734330d17ea26e6f713b289b2138b4adc90d4f524349cd16fab42d5c3358",
    "txt_emb_bioclip-2.5-vith14.json": "af0cb41ffbfb31e6a2e2d5e3a402529ec8245a4268f42ce45ee4e977b7127443",
    "txt_emb_bioclip-2.json": "4648928b006f85d83d28e5a27074ca9363465d82e778d708b369c5eaf54b8ef5",
}
# templates.py of the authors since July 2025: a single sentence. The 80 of OpenAI are those of the first BioCLIP.
SENTENCE = "an image of {}."


def names(file: str) -> list[tuple[tuple[str, ...], str]]:
    return [(tuple(lineage), common) for lineage, common in json.loads((DIR / file).read_text())]


def label(lineage: tuple[str, ...], common: str) -> str:
    """Text of the authors: seven ranks separated by a space (two when a rank is empty), then the common name."""
    return " ".join(lineage) + (f" with common name {common}" if common else "")


class TextTower:
    """Text part of BioCLIP 2.5 alone (1.4 GB instead of 3.9)."""

    def __init__(self, threads: int = 4):
        import open_clip
        import torch
        from open_clip.transformer import TextTransformer
        from safetensors import safe_open
        torch.set_num_threads(threads)
        cfg = json.loads((DIR / "open_clip_config.json").read_text())["model_cfg"]
        with torch.device("meta"):
            self.model = TextTransformer(output_dim=cfg["embed_dim"], **cfg["text_cfg"])
        with safe_open(DIR / "open_clip_model.safetensors", "pt") as f:
            state = {k: f.get_tensor(k) for k in f.keys() if not k.startswith("visual.") and k not in ("logit_scale", "logit_bias")}
        missing, unexpected = self.model.load_state_dict(state, strict=False, assign=True)
        if unexpected or set(missing) - {"attn_mask"}:
            raise SystemExit(f"unexpected weights: {missing} {unexpected}")
        self.model.eval()
        self.mask = self.model.build_causal_mask()
        self.tokenize = open_clip.SimpleTokenizer(context_length=cfg["text_cfg"]["context_length"])

    def embed(self, labels: list[str], sentences: list[str], batch: int = 64) -> np.ndarray:
        """One normalised row per label: mean of the normalised embeddings of the sentences."""
        import torch
        import torch.nn.functional as F
        tokens = self.tokenize([s.format(x) for x in labels for s in sentences])
        length = (tokens != 0).sum(1)
        order = length.argsort(stable=True)
        rows = None
        with torch.inference_mode():
            for i in range(0, len(order), batch):
                part = order[i:i + batch]
                # Each word only looks at the previous ones: the padding after the end changes nothing, dropped.
                n = int(length[part].max())
                self.model.attn_mask = self.mask[:n, :n]
                x = F.normalize(self.model(tokens[part, :n]), dim=1)
                rows = torch.zeros(len(order), x.shape[1]) if rows is None else rows
                rows[part] = x
        return F.normalize(rows.reshape(len(labels), len(sentences), -1).mean(1), dim=1).numpy()


def check(args) -> None:
    """Embeddings computed again for names of the official list, drawn at random in every group."""
    listed = names("txt_emb_bioclip-2.5-vith14.json")
    official = np.load(DIR / "txt_emb_bioclip-2.5-vith14.npy", mmap_mode="r")
    groups = collections.defaultdict(list)
    for i, (lineage, _) in enumerate(listed):
        groups[lineage[0], lineage[2]].append(i)
    rng = random.Random(args.seed)
    picked = {rng.choice(g) for g in groups.values()}   # every class of every kingdom at least once
    picked |= set(rng.sample(range(len(listed)), args.n))
    picked = sorted(picked)
    truth = np.asarray(official[:, picked]).T
    norms = np.linalg.norm(truth, axis=1)
    print(f"{len(picked)} names in {len(groups)} classes; official norm {norms.min():.6f} to {norms.max():.6f}")
    tower, t0 = TextTower(args.threads), time.time()
    mine = tower.embed([label(*listed[i]) for i in picked], [SENTENCE])
    cos = (mine * truth).sum(1) / norms
    print(f"{(time.time() - t0) / len(picked) * 1000:.0f} ms/name; my norm {np.linalg.norm(mine, axis=1).min():.6f} to "
          f"{np.linalg.norm(mine, axis=1).max():.6f}")
    print(f"cosine: min {cos.min():.6f}, 1st percentile {np.quantile(cos, .01):.6f}, median {np.median(cos):.6f}; "
          f">= 0.999 for {100 * (cos >= .999).mean():.2f} % of the names")
    for i in np.argsort(cos)[:5]:
        print(f"  {cos[i]:.6f} {label(*listed[picked[i]])}")


def catalog(args) -> None:
    """Images of each name in the 2.5 catalog. The empty ranks are dropped: a shifted row reads like the right one."""
    import polars as pl
    ranks = "kingdom phylum class order family genus species".split()
    url = f"https://huggingface.co/datasets/{TEXTS[0]}/resolve/{CATALOG}/dataset/catalog.parquet"
    rows = pl.scan_parquet(url).select(ranks).group_by(ranks).len().collect(engine="streaming")
    images = collections.Counter()
    for *lineage, n in rows.iter_rows():
        images[" ".join(x for x in lineage if x)] += n
    (DIR / "catalog-2.5.json").write_text(json.dumps(images, ensure_ascii=False, sort_keys=True))
    print(f"{len(images)} names, {images.total()} images")


KINGDOMS = {"Animalia", "Plantae", "Fungi", "Chromista", "Bacteria", "Protozoa", "Archaeplastida", "Metazoa", "Viruses", "Archaea",
            "Bacillariophyta"}


def shifted(lineage: tuple[str, ...]) -> bool:
    """Entry of the 2.5 list whose ranks are in the wrong columns: "Squamata" as a class, "A." as a genus..."""
    return lineage[0] not in KINGDOMS or lineage[2] == "Squamata" or not re.match(r"[A-Z\u00c0-\u00de\u00d7\"'\[(?]", lineage[5]) or "." in lineage[5]


def well_formed(lineage: tuple[str, ...]) -> bool:
    """Plain genus and epithet. The BioCLIP 2 list also has "Stellaria" + "Alsine phrygia", authors, years, codes."""
    return bool(re.fullmatch(r"[A-Z][a-z\u00df-\u00ff-]+", lineage[5]) and re.fullmatch(r"[a-z\u00df-\u00ff-]{2,}( [a-z\u00df-\u00ff-]{2,}){0,2}", lineage[6]))


def binomial(lineage: tuple[str, ...]) -> str:
    return species_name(lineage[5], lineage[6]).lower()


def missing(args=None) -> list[tuple[tuple[str, ...], str, int]]:
    """Names of the BioCLIP 2 list to add to the 2.5 one, with their number of images in the 2.5 catalog."""
    old, new = names("txt_emb_bioclip-2.json"), names("txt_emb_bioclip-2.5-vith14.json")
    images = json.loads((DIR / "catalog-2.5.json").read_text())
    listed = {lineage for lineage, _ in new}
    known = {binomial(lineage) for lineage in listed if not shifted(lineage)}
    lost = [(x, common, images.get(" ".join(filter(None, x)), 0)) for x, common in old if x not in listed]
    why, best = collections.Counter(), {}
    for row in lost:
        kind = "shifted in the catalog" if row[2] else "removed from the catalog"
        if not well_formed(row[0]):
            why[kind, "malformed"] += 1
        elif binomial(row[0]) in known:
            why[kind, "already listed, other lineage"] += 1
        else:   # same species under two lineages: the one with the most images, then the most complete
            same = best.get(" ".join(row[0][5:]).lower())
            if same:
                why[kind, "twice among the missing"] += 1
            if not same or (row[2], len(list(filter(None, row[0])))) > (same[2], len(list(filter(None, same[0])))):
                best[" ".join(row[0][5:]).lower()] = row
    rows = sorted(best.values())
    if args:
        for row in rows:
            why["shifted in the catalog" if row[2] else "removed from the catalog", "to add"] += 1
        print(f"BioCLIP 2: {len(old)}; 2.5: {len(new)}; lost {len(lost)}, new {len(listed - {x for x, _ in old})}; "
              f"shifted entries of 2.5 to hide: {sum(map(shifted, listed))}")
        for k, n in sorted(why.items()):
            print(f"  {k[0]:26s} {k[1]:32s} {n}")
        for kind, rank in (("shifted", lambda r: r[2] > 0), ("removed", lambda r: not r[2])):
            print(kind, collections.Counter((r[0][0], r[0][1], r[0][2] or "-", r[0][3] or "-") for r in rows if rank(r)).most_common(14))
        print("hidden:", [" ".join(x) for x in sorted(listed) if shifted(x)][:60])
    return rows


def accepted(rows: list[tuple]) -> list[tuple]:
    """Those of missing() that GBIF accepts as species in their kingdom (local taxonomy of the application): neither
    synonyms, nor doubtful or unknown names."""
    from taxonero.backbone import KINGDOMS as GBIF
    from taxonero.backbone import Backbone
    db = Backbone(DIR.parent.parent / "gbif/gbif-backbone.sqlite").db
    sql = "SELECT 1 FROM taxon WHERE name = ? COLLATE NOCASE AND kingdom = ? AND status = 'ACCEPTED' AND rank = 'SPECIES'"
    return [r for r in rows if db.execute(sql, (" ".join(r[0][5:]), GBIF.get(r[0][0], r[0][0]))).fetchone()]


def complete(args) -> None:
    """Same two files as the authors (JSON of the names, embeddings in columns), plus the images of each name."""
    rows, out = missing(), DIR / "txt_emb_complement.npy"
    partial = DIR / "txt_emb_complement.partial.npy"
    if not partial.exists():
        np.lib.format.open_memmap(partial, "w+", np.float32, (len(rows), 1024))[:] = 0
    done = np.load(partial, mmap_mode="r+")
    if done.shape[0] != len(rows):
        raise SystemExit(f"{partial} is about another list: delete it")
    tower, t0, n0 = TextTower(args.threads), time.time(), 0
    for i in range(0, len(rows), 1024):
        if done[i].any():
            continue
        part = rows[i:i + 1024]
        done[i:i + len(part)] = tower.embed([label(x, common) for x, common, _ in part], [SENTENCE])
        done.flush()
        n0 += len(part)
        print(f"{i + len(part)}/{len(rows)}, {(time.time() - t0) / n0 * 1000:.0f} ms/name", flush=True)
    np.save(out, np.ascontiguousarray(done.T))
    (DIR / "txt_emb_complement.json").write_text(json.dumps([[list(x), common] for x, common, _ in rows], ensure_ascii=False))
    (DIR / "txt_emb_complement.images.json").write_text(json.dumps([n for *_, n in rows]))
    partial.unlink()
    print(f"{len(rows)} names, {out.stat().st_size / 1e6:.0f} MB, {time.time() - t0:.0f} s")


def export(args) -> None:
    """Complement of the published list, as the application reads it: names, entries of the published list to hide, and
    embeddings in columns. The names shifted in the catalog; --removed: also those the authors removed, when GBIF
    accepts them."""
    rows, listed = missing(), names("txt_emb_bioclip-2.5-vith14.json")
    keep = {r[0] for r in rows if r[2]} | ({r[0] for r in accepted([r for r in rows if not r[2]])} if args.removed else set())
    done = names("txt_emb_complement.json")
    if [x for x, _ in done] != [r[0] for r in rows]:
        raise SystemExit("complement made for another list: run complete again")
    used = [i for i, (x, _) in enumerate(done) if x in keep]
    args.out.mkdir(parents=True, exist_ok=True)
    base = args.out / "bioclip-2.5-huge-species"
    np.save(base.with_name(base.name + ".npy"), np.ascontiguousarray(np.load(DIR / "txt_emb_complement.npy", mmap_mode="r")[:, used]))
    base.with_name(base.name + ".json").write_text(json.dumps(
        {"model": "bioclip-2.5-huge", "revision": MODEL[1], "list": TEXTS[1],
         "source": "names of the BioCLIP 2 list of TreeOfLife-200M (CC0), embeddings computed with the text part of BioCLIP 2.5 Huge (MIT)",
         "hidden": [i for i, (x, _) in enumerate(listed) if shifted(x)], "names": [[list(done[i][0]), done[i][1]] for i in used]},
        ensure_ascii=False))
    print(f"{len(used)} names, {sum(shifted(x) for x, _ in listed)} hidden, in {args.out}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["check", "catalog", "missing", "complete", "export"])
    ap.add_argument("--n", type=int, default=2500)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--out", type=Path, default=DIR / "models")
    ap.add_argument("--removed", action="store_true")
    args = ap.parse_args()
    {"check": check, "catalog": catalog, "missing": missing, "complete": complete, "export": export}[args.step](args)


if __name__ == "__main__":
    main()
