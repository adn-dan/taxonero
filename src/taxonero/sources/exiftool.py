"""ExifTool (Phil Harvey, the reference for photo metadata) kept open (-stay_open): a single process
for all reads and writes, instead of starting Perl (~0.2 s) per photo.

A process kept open never stops by itself, not even when the program that started it is gone (it keeps waiting
for its next command): every one still open is closed when Python exits."""

import atexit
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

# Without an answer (s): network drive gone, file ExifTool never comes back from. Killed, and started again.
TIMEOUT = 60
TIMEOUT_PER_FILE = 1   # added for each file of a batch (slow drive)
# Age (s) from which the temporary file of a write is a leftover (ExifTool killed, power cut), not a write in progress.
LEFTOVER = 600

# Windows: no console window at every ExifTool launch (desktop application).
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
# Installation, if ExifTool is missing (message shown in the dashboard).
INSTALL_HINT = {"win32": "https://exiftool.org (exiftool.exe in the PATH)", "darwin": "brew install exiftool, or the package from https://exiftool.org"}.get(
    sys.platform, "package libimage-exiftool-perl (Debian, Ubuntu) or perl-Image-ExifTool (Fedora)")


class ExifToolError(RuntimeError):
    pass


class ExifToolTimeout(ExifToolError):
    pass


def command() -> list[str] | None:
    """ExifTool command: the one shipped with the desktop application ("exiftool" folder of the launcher, or next to the program:
    standalone exiftool.exe on Windows, Perl script elsewhere), otherwise the system one."""
    for base in _bundled():
        if (base / "exiftool.exe").exists():
            return [str(base / "exiftool.exe")]
        if (base / "exiftool").is_file() and shutil.which("perl"):
            return [shutil.which("perl"), str(base / "exiftool")]
    found = shutil.which("exiftool")
    return [found] if found else None


def _bundled() -> list[Path]:
    """Folders that may hold the ExifTool of the desktop application: the one given by the launcher, the frozen
    executable, then the copy the installer keeps in the data folder (runtime/exiftool), found even when the application
    is started by hand (python -m taxonero desktop) without the launcher."""
    from ..config import user_data_dir
    found = [Path(os.environ["TAXONERO_EXIFTOOL"])] if os.environ.get("TAXONERO_EXIFTOOL") else []
    if getattr(sys, "frozen", False):
        found.append(Path(getattr(sys, "_MEIPASS", "")) / "exiftool")
    data = Path(os.environ["DATA_DIR"]) if os.environ.get("DATA_DIR") else user_data_dir()   # same rule as the launcher
    return found + [data / "runtime" / "exiftool"]


def available() -> bool:
    return command() is not None


_OPEN: set[subprocess.Popen] = set()   # processes started and not closed yet (even if their ExifTool object is gone)


def _stop(p: subprocess.Popen) -> None:
    """Ask the process to stop (after the command in progress, if any), kill it if it does not."""
    _OPEN.discard(p)
    if p.poll() is not None:
        return
    try:
        p.stdin.write("-stay_open\nFalse\n")
        p.stdin.flush()
        p.wait(5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        _kill(p)


def _kill(p: subprocess.Popen) -> None:
    _OPEN.discard(p)
    if sys.platform == "win32":   # exiftool.exe starts a Perl of its own, which would go on without it
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, **NO_WINDOW)
    p.kill()
    try:
        p.wait(5)
    except subprocess.TimeoutExpired:   # stuck in the system (network drive): it ends when that lets it go
        log.warning("ExifTool process %d does not stop", p.pid)


@atexit.register
def close_all() -> None:
    """Exit of Python: the processes still open are closed (a source never closed, the desktop window closed)."""
    for p in list(_OPEN):
        _stop(p)


class ExifTool:
    def __init__(self, cmd: list[str] | None = None):
        self.cmd = cmd or command() or ["exiftool"]
        self._proc: subprocess.Popen | None = None
        self._out: queue.Queue = queue.Queue()      # lines of the process (None: output closed)
        self._errors: queue.Queue = queue.Queue()   # and those of its error output
        self._lock = threading.Lock()

    def _start(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            _OPEN.discard(self._proc)   # stopped on its own (crash): started again
            self._proc = subprocess.Popen([*self.cmd, "-stay_open", "True", "-@", "-"], stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", bufsize=1,
                                          **NO_WINDOW)
            _OPEN.add(self._proc)
            # Error output read as it comes, in its own thread: read only after the standard output, a batch with many
            # errors (unreadable files) filled its pipe (a few KB) and ExifTool waited there for ever, as did the scan.
            # The standard output too: a blocked read cannot be given up on any other way, on Windows in particular.
            self._out, self._errors = queue.Queue(), queue.Queue()
            for pipe, lines in ((self._proc.stdout, self._out), (self._proc.stderr, self._errors)):
                threading.Thread(target=self._drain, args=(pipe, lines), daemon=True, name="exiftool-output").start()
        return self._proc

    @staticmethod
    def _drain(pipe, lines: queue.Queue) -> None:
        try:
            for line in pipe:
                lines.put(line)
        except (OSError, ValueError):   # process stopped, pipe closed
            pass
        finally:
            lines.put(None)

    def run(self, *args: str, timeout: float | None = None) -> tuple[str, str]:
        """One command (one argument per item, as on the command line); return (output, errors). Values
        are passed with -ec: line breaks written \\n, backslash \\\\. ExifToolTimeout after `timeout` seconds
        without the end of the answer (TIMEOUT by default): the process is killed, the next command starts another."""
        if any("\n" in a for a in args):
            raise ValueError("argument on several lines: escape it (\\n) with -ec")
        with self._lock:
            p = self._start()
            # End markers of our own, on both outputs (-echo3, -echo4): ExifTool's "{ready}" disappears
            # with -q, and one from a previous command sometimes remains, ignored.
            p.stdin.write("\n".join([*args, "-echo3", "{done}", "-echo4", "{done}", "-execute"]) + "\n")
            p.stdin.flush()
            end = time.monotonic() + (timeout or TIMEOUT)
            answer = []
            for lines in (self._out, self._errors):   # None: process gone, the next command starts another one
                got = []
                try:
                    while (line := lines.get(timeout=max(0.0, end - time.monotonic()))) is not None and line.rstrip("\n") != "{done}":
                        got.append(line)
                except queue.Empty:
                    self._proc = None
                    _kill(p)
                    raise ExifToolTimeout(f"no answer from ExifTool after {timeout or TIMEOUT:.0f} s: {args[-1] if args else ''}") from None
                answer.append("".join(x for x in got if x.rstrip("\n") != "{ready}"))
        return answer[0], answer[1]

    def read(self, paths: list[str], tags: list[str]) -> list[dict]:
        """Metadata of several files (numeric values, -n), one entry per readable file."""
        if not paths:
            return []
        try:
            out, _ = self.run("-j", "-n", "-q", "-q", "-ec", "-charset", "filename=utf8", *(f"-{t}" for t in tags), *paths,
                              timeout=TIMEOUT + TIMEOUT_PER_FILE * len(paths))
        except ExifToolTimeout as e:
            if len(paths) == 1:
                raise
            # One file blocks the batch: the others are read all the same.
            log.warning("%s; batch of %d files read again one by one", e, len(paths))
            return self._read_one_by_one(paths, tags)
        return json.loads(out) if out.strip() else []

    def _read_one_by_one(self, paths: list[str], tags: list[str]) -> list[dict]:
        """Batch that got no answer: each file on its own; given up after 3 blocked ones (the drive, not a file)."""
        found, blocked = [], 0
        for p in paths:
            try:
                found += self.read([p], tags)
            except ExifToolTimeout as e:
                log.warning("file not read: %s", e)
                blocked += 1
                if blocked >= 3:
                    raise
        return found

    def write(self, path: str, assignments: list[str]) -> None:
        """Write values (e.g. -XMP-dc:Subject+=Tit); create the file if it is a missing .xmp."""
        args = ("-ec", "-overwrite_original", "-charset", "filename=utf8", *assignments, path)
        out, err = self.run(*args)
        if "Temporary file already exists" in err and _remove_leftover(Path(f"{path}_exiftool_tmp")):
            out, err = self.run(*args)
        if "1 image files updated" not in out and "1 image files created" not in out and "unchanged" not in out:
            raise ExifToolError((err or out).strip() or f"write refused: {path}")

    def close(self) -> None:
        with self._lock:
            p, self._proc = self._proc, None
            if p is not None:
                _stop(p)


def _remove_leftover(tmp: Path) -> bool:
    """Temporary file of an interrupted write removed: as long as it is there, ExifTool refuses to write."""
    try:
        if time.time() - tmp.stat().st_mtime < LEFTOVER:
            return False
        tmp.unlink()
    except OSError:
        return False
    log.warning("temporary file of an interrupted write removed: %s", tmp.name)
    return True


def escape(value: str) -> str:
    """Value for -ec: backslashes and line breaks escaped."""
    return value.replace("\\", "\\\\").replace("\n", "\\n")
