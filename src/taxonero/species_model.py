"""BioCLIP 2.5: image part of the model and its list of species, loaded without pybioclip, which only knows BioCLIP 2.

- Only the image part of the weights is read (2.5 GB instead of 3.9): loading the whole model then dropping its text
  part would need twice as much memory for a moment.
- The list published for 2.5 lost every lineage with an empty rank (lizards, snakes, turtles, bony fish…), see
  https://huggingface.co/datasets/imageomics/TreeOfLife-200M/discussions/24. The missing names are in a complement
  computed with the text part of the model (dev/complete_species.py); the scores of both lists are put together before
  a single softmax, otherwise every confidence would be wrong.
- On the CPU, the embeddings are read with mmap: disk cache that the system can take back.
"""

import json
import logging
import math
import sys
import warnings
from pathlib import Path

import numpy as np

from . import classifiers
from .classifiers import ModelFiles, Spec

log = logging.getLogger(__name__)

# Common species, in the groups the published list lost and in others: a list without one of them is not usable.
LANDMARKS = ("Podarcis muralis", "Natrix natrix", "Testudo hermanni", "Salmo trutta", "Parus major", "Apis mellifera",
             "Quercus robur", "Amanita muscaria")
CHUNK = 65536   # names compared at once on the GPU


class SpeciesList:
    """Names and text embeddings of a model: the published list, its complement, and what is hidden from it."""

    def __init__(self, spec: Spec, names: str | Path, embeddings: str | Path, complement: tuple[Path, Path] | None = None):
        self.lineages: list[tuple[str, ...]] = []
        self.parts: list[np.ndarray] = []   # dim x names, memory-mapped
        self._add(spec, classifiers.read_names(names), embeddings, spec.species)
        hidden: list[int] = []
        if complement:
            data = json.loads(Path(complement[0]).read_text(encoding="utf-8"))
            if data.get("model") != spec.id or data.get("revision") != spec.weights.revision or data.get("list") != spec.names.revision:
                raise ModelFiles("mismatch", f"{complement[0].name} was made for another model or another list")
            hidden = data["hidden"]
            self._add(spec, data["names"], complement[1], spec.complement_species)
        self.hidden = np.array(hidden, dtype=np.int64)
        gone = {tuple(self.lineages[i]) for i in hidden}
        shown = {f"{x[5]} {x[6]}" for x in self.lineages if x not in gone}
        if lost := [n for n in LANDMARKS if n not in shown]:
            raise ModelFiles("mismatch", f"species list of {spec.name} incomplete: no {', '.join(lost)}")

    def _add(self, spec: Spec, names: list, embeddings: str | Path, expected: int) -> None:
        emb = np.load(embeddings, mmap_mode="r")
        if emb.ndim != 2 or emb.shape != (spec.dim, len(names)) or len(names) != expected:
            raise ModelFiles("mismatch", f"{Path(embeddings).name}: {emb.shape} for {len(names)} names, "
                                         f"({spec.dim}, {expected}) expected for {spec.name}")
        # Scores are products with these embeddings as they are: every list must have the same norm.
        some = np.linalg.norm(emb[:, ::max(1, len(names) // 50)], axis=0)
        if not np.allclose(some, 1, atol=1e-3):
            raise ModelFiles("mismatch", f"{Path(embeddings).name}: embeddings not normalised")
        self.parts.append(emb)
        self.lineages += [tuple(map(sys.intern, lineage)) for lineage, _ in names]


class SpeciesModel:
    def __init__(self, spec: Spec, device: str, data_dir: Path):
        import torch
        from bioclip.predict import preprocess_img   # image squeezed into a square, as for BioCLIP 2 (measured: as good as a crop)
        self.spec, self.device, self._torch, self.preprocess = spec, device, torch, preprocess_img
        classifiers.download(spec, data_dir)
        self.species = SpeciesList(spec, classifiers.fetch(spec.names), classifiers.fetch(spec.embeddings),
                                   classifiers.complement_paths(spec, data_dir))
        self.tower, self.scale = self._tower()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)   # read-only arrays: never modified
            texts = [torch.from_numpy(p) for p in self.species.parts]
        # GPU: kept in half precision (half the memory), computed in full precision.
        self.texts = texts if device == "cpu" else [t.to(torch.float16).to(device) for t in texts]
        self.hidden = torch.from_numpy(self.species.hidden).to(device)

    def _tower(self):
        torch = self._torch
        from open_clip.model import _build_vision_tower
        from safetensors import safe_open
        cfg = json.loads(Path(classifiers.fetch(self.spec.config)).read_text())["model_cfg"]
        if cfg["embed_dim"] != self.spec.dim:
            raise ModelFiles("mismatch", f"weights of {self.spec.name}: {cfg['embed_dim']} values, {self.spec.dim} expected")
        with torch.device("meta"):   # no memory taken before the weights are read
            tower = _build_vision_tower(cfg["embed_dim"], cfg["vision_cfg"])
        with safe_open(classifiers.fetch(self.spec.weights), "pt") as f:
            tower.load_state_dict({k[7:]: f.get_tensor(k) for k in f.keys() if k.startswith("visual.")}, strict=True, assign=True)
            scale = math.exp(f.get_tensor("logit_scale").item())
        return tower.eval().to(self.device), scale

    def create_image_features(self, images: list):
        """Normalised embeddings, one row per image."""
        torch = self._torch

        def run(some: list):
            x = torch.stack([self.preprocess(im.convert("RGB")) for im in some]).to(self.device)
            return torch.nn.functional.normalize(self.tower(x), dim=1)
        with torch.no_grad():
            try:
                return run(images)
            except RuntimeError as e:   # GPU full: one by one, same results
                if len(images) < 2 or "out of memory" not in str(e).lower():
                    raise
            log.warning("GPU memory full for %d images at once: one by one", len(images))
            if self.device == "cuda":
                torch.cuda.empty_cache()
            return torch.cat([run([im]) for im in images])

    def logits(self, features):
        """Score of each image for each name, both lists side by side."""
        torch = self._torch
        if self.device == "cpu":
            out = torch.cat([features @ t for t in self.texts], 1)
        else:
            out = torch.cat([features @ t[:, i:i + CHUNK].to(features.dtype) for t in self.texts for i in range(0, t.shape[1], CHUNK)], 1)
        out *= self.scale / self.spec.temperature
        out[:, self.hidden] = -torch.inf
        return out

    def top(self, images: list, k: int, batch: int) -> list[list[tuple[tuple[str, ...], float]]]:
        """The k best names of each image: (seven ranks, probability)."""
        out = []
        with self._torch.no_grad():
            for i in range(0, len(images), batch):
                best = self._torch.softmax(self.logits(self.create_image_features(images[i:i + batch])), 1).topk(k)
                out += [[(self.species.lineages[j], p) for j, p in zip(ids, ps)] for ids, ps in zip(best.indices.tolist(), best.values.tolist())]
        return out
