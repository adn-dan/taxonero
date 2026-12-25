"""What the parts of the Worker share: exceptions, constants, logger."""

import logging

log = logging.getLogger("taxonero.worker")   # one name for the whole loop


class Unavailable(RuntimeError):
    """Network service temporarily unavailable during analysis (Immich, GBIF)."""


class Busy(RuntimeError):
    """A cycle is still running despite the stop request: the setting asked for from the dashboard is not applied."""


class Interrupted(BaseException):
    """Cycle stopped at a safe point to apply a dashboard setting (Worker._idle). BaseException, like
    KeyboardInterrupt: the "except Exception" blocks that protect a photo or a request do not stop it."""


# Full check of the Immich state (missing photos, tags removed by hand): once a day.
DAILY = 86400
ANALYZER_ID = "mdv6-apa-rtdetr-e+owlv2-base+bioclip-2"
# Beyond this, a photo whose analysis fails is no longer retried (otherwise it blocks the queue).
MAX_FAILURES = 3
