"""Which identification model suits this computer. The application advises, it never forbids: any model can be used on any
hardware, after a confirmation that says the risk. The figures compared are those of each model (classifiers.Spec), nowhere else.
"""

from . import classifiers, hardware
from .config import Settings

# A graphics card sold as "12 GB" shows 11.6 to 12, a computer with 8 GB of memory shows 7.7.
TOLERANCE = 0.95


def _short(have: float | None, need: float) -> bool:
    return have is not None and have < need * TOLERANCE


def risks(spec: classifiers.Spec, hw: dict, memory_gb: float | None) -> list[dict]:
    """What speaks against this model here, most important first. Codes translated by the dashboard (models.advice.<code>).
    hw: hardware.describe, the hardware really used (DEVICE included); memory_gb: hardware.memory_limit_gb."""
    out = []
    gpu = hw["device"] != "cpu"
    if not gpu and spec.slowdown > 1:
        out.append({"code": "cpu", "x": spec.slowdown})
    if gpu and spec.gpu_gb:
        if hw.get("memory_gb") is None:
            out.append({"code": "gpu_unknown"})
        elif _short(hw["memory_gb"], spec.gpu_gb):
            out.append({"code": "gpu_small", "have": hw["memory_gb"], "need": spec.gpu_gb})
    need = spec.ram_with_gpu_gb if gpu else spec.ram_advised_gb
    if need and _short(memory_gb, need):
        out.append({"code": "ram_low", "have": memory_gb, "need": need})
    if not spec.better_everywhere:
        out.append({"code": "groups"})
    if gpu and not spec.gpu_measured:
        out.append({"code": "not_measured"})
    return out


def recommend(hw: dict, memory_gb: float | None) -> dict:
    """Model advised for this hardware, and why: the most accurate one if nothing speaks against it, otherwise BioCLIP 2,
    with the first reason that rules the other out."""
    best = max(classifiers.SPECS.values(), key=lambda x: x.accuracy[0] / (x.accuracy[1] or 1))
    against = risks(best, hw, memory_gb) if best.id != classifiers.DEFAULT else []
    if against:
        return {"model": classifiers.DEFAULT, "about": best.id, "reason": against[0]}
    return {"model": best.id, "about": best.id, "reason": {"code": "ok", "have": hw.get("memory_gb")}}


def default_model(s: Settings) -> str:
    """Model of a NEW installation: the advised one, once its files can be obtained. Nothing is asked of the hardware (a few
    seconds) as long as no other model than BioCLIP 2 can be advised."""
    if not any(x.gpu_measured and x.better_everywhere for x in classifiers.SPECS.values() if x.id != classifiers.DEFAULT):
        return classifiers.DEFAULT
    model = recommend(hardware.describe(s.device), hardware.memory_limit_gb())["model"]
    return model if classifiers.complement_ready(classifiers.get(model), s.data_dir) else classifiers.DEFAULT
