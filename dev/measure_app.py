"""Memory and time per photo of the whole application (its worker, its database, the three AI models) on a folder of photos.

On the CPU, with the memory limit of the container (Linux, cgroup v2; swap refused, so that the limit is a real one):

    systemd-run --user --scope -p MemoryMax=8G -p MemorySwapMax=0 \
        python dev/measure_app.py --photos dev/photos_recent --model bioclip-2.5-huge --models data/models --limit 12

In the container, on the machine that has the GPU:

    docker run --rm --gpus all --memory 8g --memory-swap 8g -v ./data:/data -v ./dev:/tools --entrypoint python \
        taxonero:local /tools/measure_app.py --photos /tools/photos_recent --model bioclip-2.5-huge --models /data/models

Works in a temporary folder: neither the database nor the photos are touched. The photos without a GPS position have no
geographic check, whose time depends on GBIF: the time given is the one of the models.
"""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path


def cgroup() -> Path | None:
    """Folder of the memory limits of this process."""
    try:
        path = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().split("::", 1)[1].strip().lstrip("/")
    except (OSError, IndexError):
        return None
    return next((p for p in (path, Path("/sys/fs/cgroup")) if (p / "memory.current").exists()), None)


class Watch(threading.Thread):
    """Highest memory seen, five times a second: "anon" is what the application really needs, the rest is disk cache that
    the system takes back (text embeddings read with mmap)."""

    def __init__(self):
        super().__init__(daemon=True)
        self.group, self.peak, self.stop = cgroup(), {}, threading.Event()

    def note(self, key: str, value: float) -> None:
        self.peak[key] = max(self.peak.get(key, 0), value)

    def run(self) -> None:
        gpu = shutil.which("nvidia-smi")
        while not self.stop.wait(.2):
            for line in Path("/proc/self/status").read_text().splitlines():
                if line.startswith(("RssAnon", "VmRSS", "VmSwap")):
                    self.note(line.split(":")[0], int(line.split()[1]) / 2 ** 20)
            if self.group:
                self.note("container, disk cache included", int((self.group / "memory.current").read_text()) / 2 ** 30)
                self.note("container, without the cache", next(int(x.split()[1]) for x in (self.group / "memory.stat").read_text().splitlines()
                                                               if x.startswith("anon ")) / 2 ** 30)
            if gpu:
                out = subprocess.run([gpu, "--query-gpu=memory.used", "--format=csv,noheader,nounits"], capture_output=True, text=True).stdout
                if out.strip():
                    self.note("GPU, all programs", int(out.split()[0]) / 1024)


def forget(paths) -> None:
    """Files taken out of the disk cache: Linux counts a cached file against the program that read it first, so one left by an
    earlier run would be missing from this one's memory."""
    for p in paths:
        fd = os.open(p, os.O_RDONLY)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        os.close(fd)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--photos", type=Path, required=True)
    ap.add_argument("--model", default="bioclip-2")
    ap.add_argument("--models", type=Path, default=Path("data/models"), help="folder of MegaDetector and of the additional species list")
    ap.add_argument("--device", default="auto", choices=("auto", "cpu"))
    ap.add_argument("--gbif", type=Path, help="gbif-backbone.sqlite: its pages count in the memory limit, as in the container")
    ap.add_argument("--limit", type=int, default=12)
    args = ap.parse_args()
    from huggingface_hub import constants

    from taxonero.config import Settings
    from taxonero.worker import Worker
    if hasattr(os, "posix_fadvise"):
        forget(Path(d) / f for folder in (constants.HF_HUB_CACHE, args.models) for d, _, files in os.walk(folder, followlinks=True) for f in files)
    watch = Watch()
    watch.start()
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        folder, photos = Path(tmp).resolve(), sorted(args.photos.glob("*.jpg"))
        (folder / "models").symlink_to(args.models.resolve())
        (folder / "photos").mkdir()
        if args.gbif:
            shutil.copy(args.gbif, folder / args.gbif.name)
        for p in photos[::max(1, len(photos) // args.limit)][:args.limit]:
            shutil.copy(p, folder / "photos")
        s = Settings(_env_file=None, data_dir=folder, source="local", photos_dir=folder / "photos", gbif_local=bool(args.gbif), dashboard_no_auth=True,
                     classifier_model=args.model, device=args.device, backup_keep=0)
        w = Worker(s)
        w.check()
        t = time.time()
        analyzer = w.analyzer
        loading, after = time.time() - t, dict(watch.peak)
        t = time.time()
        w.run_once(manual=True)
        whole = time.time() - t
        info = w.models_info()
        done = w.db.execute("SELECT count(*) FROM asset WHERE analyzed_at IS NOT NULL").fetchone()[0]
        found = w.db.execute("SELECT count(*) FROM detection").fetchone()[0]
        stages = {k: round(v / max(n, 1), 3) for k, (v, n) in analyzer.timings.items()}
    watch.stop.set()
    print(json.dumps({"model": args.model, "device": info["hardware"]["device"], "gpu": info["hardware"].get("gpu"), "batch": info["hardware"].get("batch"),
                      "photos": done, "detections": found, "loading_s": round(loading, 1), "whole_run_s": round(whole, 1), "speed": info["speed"], "seconds_per_photo": stages,
                      "peak_gb_loading": {k: round(v, 2) for k, v in after.items()}, "peak_gb": {k: round(v, 2) for k, v in watch.peak.items()}}, indent=1))
    if info["hardware"]["device"] == "cuda":
        import torch
        print(f"PyTorch on the GPU: {torch.cuda.max_memory_allocated() / 2 ** 30:.2f} GB used, {torch.cuda.max_memory_reserved() / 2 ** 30:.2f} GB reserved")
    if watch.group and (watch.group / "memory.events").exists():
        print("container:", (watch.group / "memory.events").read_text().replace("\n", ", "))


if __name__ == "__main__":
    main()
