"""Ctrl+C in the terminal closes the window, the same way File → Quit does.

Qt's event loop is C++ and never hands control back to Python on its own, so Python's default SIGINT
handling only fires the next time some Python slot happens to run — the device poll, say — and raises
``KeyboardInterrupt`` inside it. Qt catches that, prints the traceback and carries on: a chain of errors
and a window that stays open.

Instead, SIGINT gets a handler that asks the window to close, and a short timer keeps the interpreter
ticking so the handler runs promptly. Closing goes through the window's own ``closeEvent``: unsaved work
is asked about, and the device connection is shut down before the port is let go.
"""

from __future__ import annotations

import signal

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QWidget

#: How often the interpreter gets a turn to notice a signal. Fast enough to feel immediate.
TICK_MS = 200


def close_on_interrupt(window: QWidget, parent: QObject | None = None) -> QTimer:
    """Make SIGINT close ``window``. Returns the tick timer; it lives as long as ``parent`` (or the window).

    Each Ctrl+C asks again, so one that lands while the "unsaved changes" question is open does nothing
    harmful — the question stays, and answering it decides.
    """
    signal.signal(signal.SIGINT, lambda _signum, _frame: QTimer.singleShot(0, window.close))
    timer = QTimer(parent or window)
    timer.timeout.connect(lambda: None)  # nothing to do — running at all lets Python check for signals
    timer.start(TICK_MS)
    return timer
