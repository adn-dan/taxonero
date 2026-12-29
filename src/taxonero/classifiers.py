"""Identification models offered: everything that depends on the model is described here, once.

The application uses one at a time (setting classifier_model). An update never changes it by itself, and what one model
proposed is never mixed with what the other did: detections remember their model (detection.classifier), whose
thresholds and calibration are its own. A detection without a model comes from BioCLIP 2, the only one before 0.7.0.
"""

import errno
import hashlib
import json
import logging
import shutil
import time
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
    revision: str | None = None    # None: the current one, as pybioclip asks for it (BioCLIP 2); "": not published yet
    sha256: str = ""               # checked at each loading (files of the complement)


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
    # accepts as species): names, then embeddings, in DATA_DIR/models (see species_model.py). Downloaded, or put there by hand.
    complement: tuple[File, ...] = ()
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
        return round(sum(f.size for f in self.files + self.complement) / 1e9, 1)

    @property
    def analyzer_id(self) -> str:
        """Kept with each analysed photo (asset.analyzer): photos of another one are "outdated"."""
        return f"{DETECTORS_ID}+{self.id}"


_TOL = "imageomics/TreeOfLife-200M"
_HUGE = "imageomics/bioclip-2.5-vith14"
# Revision (40 characters) of the additional species list on Hugging Face. packaging/check_release.py refuses to build a version
# without it.
COMPLEMENT_REVISION = "48720d23349a60e0afe2ad895bfabf676f0aa709"
_COMPLEMENT = "adn-dan/taxonero-species"
_HUGE_REV, _HUGE_TEXTS = "6e3d04e3d6522012c88181085c5ae666e14c45cd", "5f2dc493b3dc0e544438a04038ab15faa646b749"

SPECS = {s.id: s for s in (
    Spec(id=DEFAULT, name="BioCLIP 2", architecture="ViT-L/14", repo="imageomics/bioclip-2",
         weights=File("imageomics/bioclip-2", "open_clip_model.safetensors", 1_710_517_724),
         embeddings=File(_TOL, "embeddings/txt_emb_species.npy", 2_664_821_888, "dataset"),
         names=File(_TOL, "embeddings/txt_emb_species.json", 91_586_174, "dataset"),
         config=None, dim=768, species=867_455, ram_gb=6.3, ram_advised_gb=8, better_everywhere=True, accuracy=(416, 569)),
    Spec(id="bioclip-2.5-huge", name="BioCLIP 2.5 Huge", architecture="ViT-H/14", repo=_HUGE,
         weights=File(_HUGE, "open_clip_model.safetensors", 3_944_517_804, None, _HUGE_REV),
         embeddings=File(_TOL, "embeddings/txt_emb_bioclip-2.5-vith14.npy", 3_255_820_416, "dataset", _HUGE_TEXTS),
         names=File(_TOL, "embeddings/txt_emb_bioclip-2.5-vith14.json", 84_142_188, "dataset", _HUGE_TEXTS),
         config=File(_HUGE, "open_clip_config.json", 560, None, _HUGE_REV),
         dim=1024, species=794_878, slowdown=2.0, gpu_batch=0.5,
         complement=(File(_COMPLEMENT, "bioclip-2.5-huge-species.json", 7_180_574, "dataset", COMPLEMENT_REVISION,
                          "2a183b1e6129823addc985e3d2ab167a8fed602ef277b62dc2c7fb9bc2c44679"),
                     File(_COMPLEMENT, "bioclip-2.5-huge-species.npy", 290_291_840, "dataset", COMPLEMENT_REVISION,
                          "fd9f7df1c1d216c1b1ac6d1ac0d2d89b6c9a42fed5d99eef26f10c585c8800e3")),
         complement_species=70_872,
         # Cross-validated on 569 iNaturalist photos (dev/benchmark_app.py report): the raw confidence of 2.5 is too high; at 0.97
         # it confirms as many right species as BioCLIP 2 at 0.85, with fewer errors. 0.65: strictest species threshold that still
         # proposes at least as many right ones (dev/benchmark_app.py table). Frozen before dev/evaluate_models.py.
         temperature=1.7, species_threshold=0.65, defaults={"auto_confirm_threshold": 0.97},
         # Weights and lists are read at each photo: with 7 GB instead of 8.1, four times slower per photo (dev/measure_app.py).
         # GPU: PROVISIONAL, the card and the memory limit the measure is planned with.
         ram_gb=8.1, ram_advised_gb=10, ram_with_gpu_gb=8, gpu_gb=12, gpu_measured=False,
         # +2.3 points of exact species on the first half of the photos (interval: -0.9 to +5.5), 2 arachnids out of 30 lost. The
         # second half was measured with location checks distorted by the lists GBIF cuts: withdrawn, to be measured again.
         better_everywhere=False, accuracy=(429, 569)),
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


def complement_paths(spec: Spec, data_dir: Path) -> tuple[Path, ...] | None:
    return tuple(data_dir / "models" / f.path for f in spec.complement) or None


def complement_ready(spec: Spec, data_dir: Path) -> bool:
    return all(p.exists() for p in complement_paths(spec, data_dir) or ())


def obtainable(spec: Spec, data_dir: Path) -> bool:
    """Its additional list is there, or published."""
    return complement_ready(spec, data_dir) or all(f.revision for f in spec.complement)


def on_disk(spec: Spec, data_dir: Path) -> bool:
    return complement_ready(spec, data_dir) and all(cached(f) for f in spec.files)


def fetch(f: File, tqdm_class=None) -> str:
    from huggingface_hub import hf_hub_download
    return cached(f) or hf_hub_download(f.repo, f.path, repo_type=f.kind, revision=f.revision, tqdm_class=tqdm_class)


def _sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _intact(f: File, path: Path) -> bool:
    return path.exists() and path.stat().st_size == f.size and _sha256(path) == f.sha256


def _part(path: Path) -> Path:
    return path.with_name(path.name + ".part")


def _size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


RETRY_S = 2.0


def _receive(f: File, part: Path, seen: Callable[[int], None]) -> None:
    """The file into part, going on from what is already there, also after a cut. Given up after three attempts in a row
    that bring nothing."""
    import httpx
    from huggingface_hub import constants
    url = f"{constants.ENDPOINT}/datasets/{f.repo}/resolve/{f.revision}/{f.path}"
    if _size(part) > f.size:
        part.unlink()
    failed = 0
    while (have := _size(part)) < f.size:
        start, why = have, "cut"
        try:
            # identity: a compressed answer could not be resumed in the middle.
            with httpx.stream("GET", url, follow_redirects=True, timeout=httpx.Timeout(30, read=60),
                              headers={"User-Agent": "taxonero", "Accept-Encoding": "identity", "Range": f"bytes={have}-"}) as r:
                if r.status_code in (401, 403, 404, 410):   # 401: what Hugging Face answers for a repository that does not exist
                    raise ModelFiles("complement", f"{f.path} not found on the server ({r.status_code})")
                r.raise_for_status()
                if r.status_code != 206:   # server that does not resume: from the start
                    have = 0
                with open(part, "ab" if have else "wb") as out:
                    for chunk in r.iter_bytes():   # as received: a fixed size would lose the last ones at a cut
                        out.write(chunk)
                        have += len(chunk)
                        seen(min(have, f.size))
                        if have > f.size:   # not the expected file: refused by its checksum
                            return
        except (httpx.HTTPError, httpx.StreamError) as e:
            why = str(e) or type(e).__name__
        except OSError as e:
            if e.errno != errno.ENOSPC:
                raise
            part.unlink(missing_ok=True)   # do not leave the disk full
            raise ModelFiles("disk", f"{f.path}: {e}") from e
        if _size(part) >= f.size:
            return
        failed = 0 if _size(part) > start else failed + 1
        if failed == 3:
            raise ModelFiles("network", f"{f.path}: {why}")
        time.sleep(RETRY_S)


def _fetch_checked(f: File, dest: Path, seen: Callable[[int], None]) -> None:
    """A file of the complement: only takes its place once its checksum is right. Wrong: downloaded a second time, then
    refused. A damaged file already there is replaced, never deleted before that."""
    from huggingface_hub import constants
    if constants.HF_HUB_OFFLINE or not f.revision:
        why = "damaged (unexpected checksum)" if dest.exists() else "missing"
        raise ModelFiles("checksum" if dest.exists() else "complement", f"{dest.name} {why}: to put in {dest.parent}")
    log.info("downloading %s", f.path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = _part(dest)
    for _ in range(2):
        _receive(f, part, seen)
        if _intact(f, part):
            part.replace(dest)
            return
        log.warning("%s: unexpected checksum, deleted", part.name)
        part.unlink()
    raise ModelFiles("checksum", f"{f.path}: unexpected checksum, twice")


def _existing(folder: Path) -> Path:
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return folder


def download(spec: Spec, data_dir: Path, progress: Callable[[int, int], None] = lambda done, total: None) -> None:
    """Every file of a model, with its progress in bytes. Refused beforehand if the disk is too small. The complement first:
    small, and the model is not used without it. Its checksum is verified at each call, also when put there by hand."""
    extra = [(f, p) for f, p in zip(spec.complement, complement_paths(spec, data_dir) or (), strict=True) if not _intact(f, p)]
    todo = [f for f in spec.files if not cached(f)]
    total, state = sum(f.size for f in todo) + sum(f.size for f, _ in extra), {"done": 0}
    if not total:
        return
    from huggingface_hub import constants
    need: dict[int, tuple[Path, int]] = {}   # per disk: the complement and the other files may be on two of them
    for folder, size in [(Path(constants.HF_HUB_CACHE), sum(f.size for f in todo)),
                         (data_dir / "models", sum(max(0, f.size - _size(_part(p))) for f, p in extra))]:
        folder = _existing(folder)
        disk = folder.stat().st_dev
        need[disk] = folder, need.get(disk, (folder, 0))[1] + size
    for folder, size in need.values():
        free = shutil.disk_usage(folder).free
        if size and free < size + 5e8:
            raise ModelFiles("disk", f"{size / 1e9:.1f} GB to download, {free / 1e9:.1f} GB free")
    for f, path in extra:
        before = state["done"]
        _fetch_checked(f, path, lambda have, before=before: progress(before + have, total))
        state["done"] = before + f.size
        progress(state["done"], total)
    if not todo:
        return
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
