"""Check that the GPU gives the same results as the CPU, on the photos of dev/photos.

To run on the machine that has the GPU, for instance in the container with a few photos copied into data/:

    docker cp dev/compare_devices.py taxonero:/tmp/
    docker exec taxonero python /tmp/compare_devices.py --photos /data/test-photos \
        --detector /models/MDV6-apa-rtdetr-e.onnx --db /data/compare-cache.sqlite

For each photo: same subjects, same kept taxon, same rank; maximum gap of the probabilities.
Both passes share the GBIF cache: only the inference differs.
"""

import argparse
import time
from pathlib import Path

from taxonero import classifiers, hardware, store
from taxonero.pipeline import Analyzer, Classifier, Detector, OpenVocabDetector
from taxonero.taxonomy import Taxonomy


def build(device: str, tx: Taxonomy, detector: Path, model: str, data: Path) -> Analyzer:
    hardware.full_precision()
    if detector.exists():
        det = Detector(detector, providers=hardware.onnx_session_providers(device))
    else:   # as the application does (worker.py)
        from taxonero.megadetector import TorchDetector, weights
        det = TorchDetector(weights(data / "models", "taxonero"), device)
    return Analyzer(det, Classifier(device=device, model=model, data_dir=data), tx, open_detector=OpenVocabDetector(device=device))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--photos", default=str(Path(__file__).parent / "photos"))
    ap.add_argument("--detector", default="models/MDV6-apa-rtdetr-e.onnx")
    ap.add_argument("--db", default="data/bench-cache.sqlite")
    ap.add_argument("--model", default=classifiers.DEFAULT, choices=list(classifiers.SPECS))
    ap.add_argument("--data", type=Path, default=Path("data"), help="folder whose models/ holds the additional species list")
    args = ap.parse_args()

    gpu, why = hardware.resolve("auto")
    if gpu == "cpu":
        raise SystemExit(f"no GPU: {why}")
    tx = Taxonomy(store.connect(args.db))
    files = sorted(Path(args.photos).glob("*.jpg"))[:args.limit]
    results = {}
    for device in ("cpu", gpu):
        analyzer, t = build(device, tx, Path(args.detector), args.model, args.data), time.time()
        results[device] = [analyzer.analyze(f.read_bytes()) for f in files]
        print(f"{device}: {(time.time() - t) / len(files):.2f} s per photo (loading included)")
        print("   per stage (s): " + ", ".join(f"{k} {v / max(n, 1):.3f}" for k, (v, n) in analyzer.timings.items()))
        if device == "cuda":
            import torch
            print(f"   peak GPU memory: {torch.cuda.max_memory_allocated() / 2 ** 30:.2f} GB used, {torch.cuda.max_memory_reserved() / 2 ** 30:.2f} GB "
                  "reserved by PyTorch")
        del analyzer
        hardware.release(device)

    same, five, worst = 0, 0, 0.0
    for f, a, b in zip(files, results["cpu"], results[gpu]):
        da = [(r.decision.gbif_key, r.decision.rank) for r in a]
        db = [(r.decision.gbif_key, r.decision.rank) for r in b]
        five += [[c.name for c in r.decision.candidates[:5]] for r in a] == [[c.name for c in r.decision.candidates[:5]] for r in b]
        gap = max((abs(x.decision.confidence - y.decision.confidence) for x, y in zip(a, b)), default=0.0)
        worst = max(worst, gap)
        if da == db:
            same += 1
        else:
            print(f"  different: {f.name} cpu={da} gpu={db}")
    print(f"\n{same}/{len(files)} identical photos (subjects, taxon, rank); same first five names {five}/{len(files)}; "
          f"maximum confidence gap {worst:.2e}")


if __name__ == "__main__":
    main()
