"""Windows sleep prevention using SetThreadExecutionState."""

from __future__ import annotations

import ctypes
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

logger = logging.getLogger(__name__)


@contextmanager
def prevent_windows_sleep() -> Iterator[None]:
    """Keep Windows awake (and USB active) while a print queue is running."""
    if sys.platform != "win32":
        yield
        return

    kernel32 = ctypes.windll.kernel32
    prev = kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    if prev == 0:
        logger.warning("SetThreadExecutionState failed to enable sleep prevention.")
    else:
        logger.info(
            "Windows sleep prevention enabled (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)."
        )

    try:
        yield
    finally:
        res = kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        if res == 0:
            logger.warning(
                "SetThreadExecutionState failed to restore normal sleep state."
            )
        else:
            logger.info("Windows sleep prevention cleared.")
