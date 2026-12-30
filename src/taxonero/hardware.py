"""Choice of the compute hardware: GPU if a usable one exists, otherwise CPU.

Two engines run the models:
- PyTorch (OWLv2, BioCLIP 2): 'cuda' covers NVIDIA (CUDA) and AMD (ROCm, which also presents itself as 'cuda'),
  'xpu' Intel GPUs (Arc, Data Center, recent iGPUs), 'mps' Apple;
- ONNX Runtime (MegaDetector): one "provider" per GPU family, present only if the installed onnxruntime
  package contains it (onnxruntime-gpu for NVIDIA, onnxruntime-rocm / -migraphx for AMD,
  onnxruntime-openvino for Intel).
"""

import logging
import subprocess
import sys
import time
from functools import cache
from importlib import metadata

log = logging.getLogger(__name__)

DEVICES = ("auto", "cpu", "cuda", "xpu", "mps")
# ONNX Runtime providers per family, in order of preference (TensorRT left out: it compiles at the first
# launch and needs its own libraries).
ONNX_PROVIDERS = {
    "nvidia": ["CUDAExecutionProvider"],
    "amd": ["MIGraphXExecutionProvider", "ROCMExecutionProvider"],
    "intel": ["OpenVINOExecutionProvider"],
    "apple": ["CoreMLExecutionProvider"],
    "cpu": [],
}


def _torch():
    import torch
    return torch


def _vendor(device: str) -> str:
    if device == "cuda":
        return "amd" if getattr(_torch().version, "hip", None) else "nvidia"
    return {"xpu": "intel", "mps": "apple"}.get(device, "cpu")


def _available(device: str) -> bool:
    torch = _torch()
    if device == "cuda":
        return torch.cuda.is_available()
    if device == "xpu":
        return hasattr(torch, "xpu") and torch.xpu.is_available()
    if device == "mps":
        return hasattr(torch.backends, "mps") and torch.backends.mps.is_available()
    return device == "cpu"


# Test computation on the GPU, in a separate process: some GPUs report themselves available then crash the
# process at the first computation (Intel Iris Xe with PyTorch XPU: segmentation fault, observed). A crash here
# only costs the test process; the analysis then falls back to the CPU.
PROBE = "import sys, torch; x = torch.ones(64, 64, device=sys.argv[1]); print(float((x @ x).sum()))"
PROBE_TIMEOUT = 300   # first launch: loading of the GPU libraries, sometimes kernel compilation


def _both_ends(text: str, side: int = 400) -> str:
    """Start and end of a long error: Python puts the reason last, rocBLAS (AMD) names the unsupported chip first."""
    return text if len(text) <= 2 * side else f"{text[:side]} [...] {text[-side:]}"


def _works(device: str) -> bool:
    """True if a small computation on this GPU gives the right result (64 × 64 × 64)."""
    try:
        r = subprocess.run([sys.executable, "-c", PROBE, device], capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("GPU %s: test computation impossible (%s), analysis on the CPU", device, e)
        return False
    if r.returncode == 0 and r.stdout.strip().endswith("262144.0"):
        return True
    log.warning("GPU %s detected but unusable (test computation: code %s), analysis on the CPU. %s",
                device, r.returncode, _both_ends(r.stderr.strip()))
    return False


# Reason for the choice (code translated by the dashboard; text for the log).
WHY = {"cpu_chosen": "CPU chosen", "gpu_found": "GPU detected", "gpu_requested": "GPU requested",
       "no_gpu": "no GPU usable by PyTorch: CPU", "fallback": "requested GPU unavailable: falling back to the CPU",
       "gpu_broken": "GPU detected but unusable (test computation failed): CPU"}


@cache
def resolve(wanted: str) -> tuple[str, str]:
    """(PyTorch device kept, reason code, see WHY). 'auto': the first usable GPU, otherwise the
    CPU. A GPU requested but absent: falls back to the CPU (reported) rather than stopping the analysis."""
    wanted = (wanted or "auto").lower()
    if wanted == "cpu":
        return "cpu", "cpu_chosen"
    candidates = ("cuda", "xpu", "mps") if wanted == "auto" else (wanted,)
    broken = False
    for d in candidates:
        try:
            if not _available(d):
                continue
        except Exception as e:   # missing driver or library
            log.debug("device %s unavailable: %s", d, e)
            continue
        if _works(d):
            return d, "gpu_found" if wanted == "auto" else "gpu_requested"
        broken = True
    if broken:
        return "cpu", "gpu_broken"
    if wanted == "auto":
        return "cpu", "no_gpu"
    log.warning("DEVICE=%s requested but unavailable: analysis on the CPU", wanted)
    return "cpu", "fallback"


# ONNX provider options: full float32 computation (ONNX Runtime's CUDA enables TF32 by default).
ONNX_OPTIONS = {"CUDAExecutionProvider": {"use_tf32": "0"}}


def onnx_providers(device: str) -> list[str]:
    """ONNX Runtime providers to use for this device, limited to those of the installed package."""
    import onnxruntime as ort
    have = ort.get_available_providers()
    return [p for p in ONNX_PROVIDERS[_vendor(device)] if p in have] + ["CPUExecutionProvider"]


def onnx_session_providers(device: str) -> list:
    """Same list, with the precision options: to pass to InferenceSession."""
    return [(p, ONNX_OPTIONS[p]) if p in ONNX_OPTIONS else p for p in onnx_providers(device)]


def full_precision() -> None:
    """Same results on GPU as on CPU: full float32 everywhere. On recent NVIDIA GPUs
    (Ampere and later), cuDNN computes convolutions in TF32 by default (10-bit mantissa instead of
    23); it is disabled, as for matrix products. Cost: a bit of speed, no precision."""
    torch = _torch()
    torch.set_float32_matmul_precision("highest")
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False


def release(device: str) -> None:
    """Give the GPU memory back once the models are dropped (device change, inactivity)."""
    import gc
    gc.collect()
    torch = _torch()
    if device == "cuda" and torch.cuda.is_available():
        torch.cuda.empty_cache()
    elif device == "xpu" and hasattr(torch, "xpu") and torch.xpu.is_available():
        torch.xpu.empty_cache()
    elif device == "mps" and torch.backends.mps.is_available():
        torch.mps.empty_cache()


class GpuFull(RuntimeError):
    """The models do not fit in the free GPU memory, often taken by other programs on the same card (Immich
    machine learning, a video transcoder): they are loaded again at the next cycle."""


def out_of_memory(e: BaseException) -> bool:
    """GPU allocation failure (PyTorch, or ONNX Runtime which only says it in its message)."""
    oom = getattr(_torch(), "OutOfMemoryError", None)
    return (oom is not None and isinstance(e, oom)) or "out of memory" in str(e).lower()


def gpu_full(device: str) -> GpuFull:
    """Readable error with the memory left on the card, rather than a traceback at every cycle."""
    free = ""
    try:
        torch = _torch()
        if device == "cuda" and torch.cuda.is_available():
            left, total = torch.cuda.mem_get_info()
            free = f" ({left / 2**30:.1f} of {total / 2**30:.1f} GB free)"
    except Exception:
        pass
    return GpuFull(f"GPU memory full{free}: other programs use the card; models loaded again at the next cycle")


# OWLv2 in auto mode: on every photo with a GPU; on the CPU, only when MegaDetector finds
# no animal (3 times faster for 1 photo fewer out of 73 in the benchmark: docs/en/installation.md, Graphics cards).
AUTO_OPEN_MODE = {"gpu": "always", "cpu": "fallback"}


# A slow GPU (chip built into the processor) is treated as the CPU: on a Radeon 740M, OWLv2 on every photo took 7.9 s per
# photo instead of 3.5 s, the time of its CPU (issue 8). Seconds of OWLv2 per photo, measured once per device and run.
OPEN_SLOW = 1.5
OPEN_SECONDS: dict[str, float] = {}


def measure_open(device: str, detect_once) -> None:
    """Times OWLv2 on this GPU. The first pass loads the kernels and does not count; the best of the next two does."""
    if device == "cpu" or device in OPEN_SECONDS:
        return
    detect_once()
    best = float("inf")
    for _ in range(2):
        start = time.perf_counter()
        detect_once()
        best = min(best, time.perf_counter() - start)
        if best <= OPEN_SLOW:
            break
    OPEN_SECONDS[device] = best
    log.info("OWLv2 on this GPU: %.2f s per photo%s", best, ", in auto mode used only as fallback" if best > OPEN_SLOW else "")


def open_mode(wanted: str, device: str) -> str:
    """OWLv2 mode actually applied: always | fallback. Until the models are loaded once, a GPU is taken for a fast one."""
    if wanted != "auto":
        return wanted
    return AUTO_OPEN_MODE["cpu" if device == "cpu" or OPEN_SECONDS.get(device, 0) > OPEN_SLOW else "gpu"]


# GPU out of memory during this run (pipeline.on_gpu_batch): each event halves the automatic batch size.
OOM_EVENTS = 0


def auto_batch(device: str, memory_gb: float | None, share: float = 1.0) -> int:
    """Photos per GPU pass, from its memory: about 2/3 of a photo per GB (8 for 12 GB, 16 for 24 GB, 4 for
    6 GB), within 2..32; Apple GPU (memory shared with the system): 8; CPU: 1. share: for a larger identification
    model (Spec.gpu_batch). Halved after each out-of-memory event of the run."""
    if device == "cpu":
        return 1
    n = 8 if not memory_gb else max(2, min(32, int(memory_gb * 2 / 3)))
    return max(1, int(n * share) >> OOM_EVENTS)


@cache
def gpu_memory_gb(device: str) -> float | None:
    """Memory of the GPU of this PyTorch device (GB), None if unknown (Apple, no driver)."""
    try:
        props = {"cuda": lambda t: t.cuda.get_device_properties(0), "xpu": lambda t: t.xpu.get_device_properties(0)}[device]
        return props(_torch()).total_memory / 2 ** 30
    except Exception:
        return None


def batch_size(device: str | None, setting: int, share: float = 1.0) -> int:
    """Photos per pass on the device actually used: 1 on the CPU, otherwise the setting if given (>= 1), otherwise
    automatic from the memory of the GPU (auto_batch)."""
    if device in (None, "cpu"):
        return 1
    return setting if setting > 0 else auto_batch(device, gpu_memory_gb(device), share)


def memory_limit_gb() -> float | None:
    """Memory this process may use: that of the container (cgroup), otherwise of the machine. None if unknown."""
    found = []
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            found.append(int(open(path).read()))
        except (OSError, ValueError):   # no container, or "max"
            pass
    try:
        import os
        found.append(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, OSError, ValueError):   # Windows
        try:
            import psutil
            found.append(psutil.virtual_memory().total)
        except ImportError:
            pass
    return round(min(found) / 2 ** 30, 1) if found else None


@cache
def describe(wanted: str) -> dict:
    """What is actually used: shown in the Settings page."""
    device, why = resolve(wanted)
    info = {"wanted": wanted, "device": device, "why": why, "vendor": _vendor(device), "gpu": None, "memory_gb": None}
    torch = _torch()
    try:
        if device == "cuda":
            p = torch.cuda.get_device_properties(0)
            info.update(gpu=p.name, memory_gb=round(p.total_memory / 2 ** 30, 1),
                        runtime=f"ROCm {torch.version.hip}" if torch.version.hip else f"CUDA {torch.version.cuda}")
        elif device == "xpu":
            p = torch.xpu.get_device_properties(0)
            info.update(gpu=p.name, memory_gb=round(p.total_memory / 2 ** 30, 1), runtime="Intel XPU")
        elif device == "mps":
            info.update(gpu="Apple", runtime="Metal (MPS)")
    except Exception as e:
        log.debug("GPU description impossible: %s", e)
    import onnxruntime as ort
    info["onnx_available"] = ort.get_available_providers()
    info["onnx_wanted"] = onnx_providers(device)
    info["versions"] = {name: _version(name) for name in ("torch", "onnxruntime", "onnxruntime-gpu", "pybioclip", "transformers")}
    info["versions"] = {k: v for k, v in info["versions"].items() if v}
    return info


def _version(dist: str) -> str | None:
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return None
