"""Process-wide memory settings applied once at startup (#3834)."""

import ctypes
import logging
import sys

logger = logging.getLogger(__name__)

# linux/prctl.h
PR_SET_THP_DISABLE = 41


def disable_transparent_huge_pages() -> bool:
    """Opt this process out of transparent huge pages.

    With the kernel's THP mode at "always" (the default on WSL2 and many
    distributions), a 2 MB region the allocator has only partly used is
    backed by a whole huge page, and memory Python has freed stays resident.
    A long-running Bambuddy grew by 65-95 MiB a day that way until huge
    pages were switched to "madvise" on the host. PR_SET_THP_DISABLE does
    the same for this process alone, needs no privileges and is inherited
    by child processes. Returns whether the kernel accepted it; failing is
    harmless, the process just keeps the host's setting.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_THP_DISABLE, 1, 0, 0, 0) != 0:
            logger.debug("Could not disable transparent huge pages (errno %d)", ctypes.get_errno())
            return False
    except (OSError, AttributeError) as exc:
        logger.debug("Could not disable transparent huge pages: %s", exc)
        return False
    return True
