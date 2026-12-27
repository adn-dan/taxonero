"""Identification models offered: everything that depends on the model is described here, once.

The application uses one at a time (setting classifier_model). An update never changes it by itself, and what one model
proposed is never mixed with what the other did: detections remember their model (detection.classifier), whose
thresholds and calibration are its own. A detection without a model comes from BioCLIP 2, the only one before 0.7.0.
"""

import json
import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT = "bioclip-2"
DETECTORS_ID = "mdv6-apa-rtdetr-e+owlv2-base"


class ModelFiles(RuntimeError):
    """Files of a model missing, or that do not go together. code: translated by the dashboard (models.error.<code>)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class File:
    repo: str
    path: str
    size: int
    kind: str | None = None        # Hugging Face repository type (None: a model)
    revision: str | None = None    # None: the current one, as pybioclip asks for it (BioCLIP 2)


@dataclass(frozen=True)
class Spec:
    id: str
    name: str
    architecture: str
    repo: str
    weights: File
    embeddings: File
    names: File
    config: File | None
    dim: int                       # size of the embeddings
    species: int                   # names in the published list
    # Names missing from the published list (for 2.5: 52,362 shifted ones and 18,510 left out by its authors that GBIF
    # accepts as species), in DATA_DIR/models/<complement>.json and .npy (see species_model.py).
    complement: str | None = None
    complement_species: int = 0
    slowdown: float = 1.0          # time per image compared with BioCLIP 2 (measured on a CPU)
    ram_gb: float = 0.0            # peak memory of the whole application on the CPU (measured)
    # Hardware advised (advice.py): the only place where these figures are.
    ram_advised_gb: float = 0.0    # memory of the application, on the CPU
    ram_with_gpu_gb: float = 0.0   # memory of the application, when a GPU runs the models
    gpu_gb: float = 0.0            # memory of the GPU (0: not measured)
    # Both are needed for a model to be advised, and to be the default of a new installation (advice.py).
    gpu_measured: bool = False     # False: gpu_gb is provisional, not measured on a real card (dev/measure_app.py)
    better_everywhere: bool = False   # conditions 1 to 3 of dev/evaluate_models.py, on photos that served for no setting
    gpu_batch: float = 1.0         # photos per GPU pass, compared with BioCLIP 2 (hardware.auto_batch)
    temperature: float = 1.0       # divides the logits: above 1, a model too sure of itself is brought back
    species_threshold: float = 0.5
    higher_threshold: float = 0.7
    weak_groups: tuple[str, ...] = ("arachnida", "pisces")   # never auto-confirmed without reviews (autoconfirm.py)
    traits: bool = True            # sex and life stage reliable with its embeddings (traits.py)
    # Defaults of the settings measured with this model; a value set by the user or the environment comes first.
    defaults: dict = field(default_factory=dict)
    accuracy: tuple[int, int] = (0, 0)   # right species, photos: whole application, same photos for every model (dev/evaluate_models.py)

    @property
    def files(self) -> tuple[File, ...]:
        return tuple(f for f in (self.weights, self.embeddings, self.names, self.config) if f)

    @property
    def download_gb(self) -> float:
        return round(sum(f.size for f in self.files) / 1e9, 1)

    @property
    def analyzer_id(self) -> str:
        """Kept with each analysed photo (asset.analyzer): photos of another one are "outdated"."""
        return f"{DETECTORS_ID}+{self.id}"


_TOL = "imageomics/TreeOfLife-200M"
_HUGE = "imageomics/bioclip-2.5-vith14"
_HUGE_REV, _HUGE_TEXTS = "6e3d04e3d6522012c88181085c5ae666e14c45cd", "5f2dc493b3dc0e544438a04038ab15faa646b749"

SPECS = {s.id: s for s in (
    Spec(id=DEFAULT, name="BioCLIP 2", architecture="ViT-L/14", repo="imageomics/bioclip-2",
         weights=File("imageomics/bioclip-2", "open_clip_model.safetensors", 1_710_517_724),
         embeddings=File(_TOL, "embeddings/txt_emb_species.npy", 2_664_821_888, "dataset"),
         names=File(_TOL, "embeddings/txt_emb_species.json", 91_586_174, "dataset"),
         config=None, dim=768, species=867_455, ram_gb=6.3, ram_advised_gb=8, better_everywhere=True, accuracy=(375, 563)),
    Spec(id="bioclip-2.5-huge", name="BioCLIP 2.5 Huge", architecture="ViT-H/14", repo=_HUGE,
         weights=File(_HUGE, "open_clip_model.safetensors", 3_944_517_804, None, _HUGE_REV),
         embeddings=File(_TOL, "embeddings/txt_emb_bioclip-2.5-vith14.npy", 3_255_820_416, "dataset", _HUGE_TEXTS),
         names=File(_TOL, "embeddings/txt_emb_bioclip-2.5-vith14.json", 84_142_188, "dataset", _HUGE_TEXTS),
         config=File(_HUGE, "open_clip_config.json", 560, None, _HUGE_REV),
         dim=1024, species=794_878, complement="bioclip-2.5-huge-species", complement_species=70_872, slowdown=2.0, gpu_batch=0.5,
         # Cross-validated on 569 iNaturalist photos (dev/benchmark_app.py report): the raw confidence of 2.5 is too high; at 0.97
         # it confirms as many right species as BioCLIP 2 at 0.85, with fewer errors. 0.65: strictest species threshold that still
         # proposes at least as many right ones (dev/benchmark_app.py table). Frozen before dev/evaluate_models.py.
         temperature=1.7, species_threshold=0.65, defaults={"auto_confirm_threshold": 0.97},
         # Weights and lists are read at each photo: with 7 GB instead of 8.1, four times slower per photo (dev/measure_app.py).
         # GPU: PROVISIONAL, the card and the memory limit the measure is planned with.
         ram_gb=8.1, ram_advised_gb=10, ram_with_gpu_gb=8, gpu_gb=12, gpu_measured=False,
         # +3.4 points of exact species, fewer wrong confirmations, but 3 turtles out of 32 and 2 fungi out of 34 lost.
         better_everywhere=False, accuracy=(394, 563)),
)}


def get(model_id: str | None) -> Spec:
    """Model of an identifier; empty (older detections) or unknown (later version): BioCLIP 2."""
    return SPECS.get(model_id or DEFAULT) or SPECS[DEFAULT]


def used_by(analyzer) -> str:
    """Identifier of the model of an analyser (one provided from outside does not say: BioCLIP 2)."""
    return getattr(getattr(analyzer, "classifier", None), "id", None) or DEFAULT


def cached(f: File) -> str | None:
    """Path of a file already downloaded."""
    from huggingface_hub import try_to_load_from_cache
    path = try_to_load_from_cache(f.repo, f.path, repo_type=f.kind, revision=f.revision)
    return path if isinstance(path, str) else None


def complement_paths(spec: Spec, data_dir: Path) -> tuple[Path, Path] | None:
    if not spec.complement:
        return None
    base = data_dir / "models" / spec.complement
    return base.with_name(base.name + ".json"), base.with_name(base.name + ".npy")


def complement_ready(spec: Spec, data_dir: Path) -> bool:
    paths = complement_paths(spec, data_dir)
    return paths is None or all(p.exists() for p in paths)


def on_disk(spec: Spec, data_dir: Path) -> bool:
    return complement_ready(spec, data_dir) and all(cached(f) for f in spec.files)


def fetch(f: File, tqdm_class=None) -> str:
    from huggingface_hub import hf_hub_download
    return cached(f) or hf_hub_download(f.repo, f.path, repo_type=f.kind, revision=f.revision, tqdm_class=tqdm_class)


def download(spec: Spec, data_dir: Path, progress: Callable[[int, int], None] = lambda done, total: None) -> None:
    """Every file of a model, with its progress in bytes. Refused beforehand if the disk is too small."""
    if not complement_ready(spec, data_dir):
        # Not published yet: put there by hand (dev/complete_species.py export).
        raise ModelFiles("complement", f"species list of {spec.name} incomplete: {' and '.join(p.name for p in complement_paths(spec, data_dir))} "
                                       f"missing from {data_dir / 'models'}")
    todo = [f for f in spec.files if not cached(f)]
    total, state = sum(f.size for f in todo), {"done": 0}
    if not todo:
        return
    from huggingface_hub import constants
    folder = Path(constants.HF_HUB_CACHE)
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    free = shutil.disk_usage(folder).free
    if free < total + 5e8:
        raise ModelFiles("disk", f"{total / 1e9:.1f} GB to download, {free / 1e9:.1f} GB free")
    from tqdm.auto import tqdm

    for f in todo:
        before = state["done"]

        class Bar(tqdm):
            def __init__(self, *a, **kw):
                kw["disable"] = False
                kw.pop("name", None)
                super().__init__(*a, **{**kw, "file": _Nowhere()})

            def update(self, n=1):
                state["done"] += int(n or 0)
                progress(min(state["done"], total), total)
                return super().update(n)

        fetch(f, Bar)
        state["done"] = before + f.size   # exact, whatever the bars counted (resumed download)
        progress(state["done"], total)


class _Nowhere:
    """Progress bars are shown by the dashboard, not in the log."""

    def write(self, s: str) -> int:
        return len(s)

    def flush(self) -> None:
        pass


def read_names(path: str | Path) -> list:
    with open(path, encoding="utf-8") as f:
        return json.load(f)
