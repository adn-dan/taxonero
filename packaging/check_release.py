"""Refuses to build a version whose files cannot all be downloaded: the additional species list of BioCLIP 2.5 is published
apart, and its revision (COMPLEMENT_REVISION in src/taxonero/classifiers.py) is only known afterwards.

    python packaging/check_release.py    # run by the image and desktop workflows, and by prepare.py
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from taxonero import classifiers


def check() -> None:
    for spec in classifiers.SPECS.values():
        for f in spec.complement:
            if not re.fullmatch(r"[0-9a-f]{40}", f.revision or ""):
                raise SystemExit(f"no version can be built: {f.path} ({spec.name}) has no revision, "
                                 "fill in COMPLEMENT_REVISION in src/taxonero/classifiers.py")


if __name__ == "__main__":
    check()
    print("files of the models: all published")
