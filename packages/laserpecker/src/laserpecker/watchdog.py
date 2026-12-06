"""Stop the engraver if the program driving it dies.

A job keeps burning after the program that started it has gone: the engraver has the file and needs nothing
more. When that program exits cleanly it can send the stop itself, but a crash, a ``kill -9`` or a closed
terminal leaves the laser running with nobody to tell it otherwise.

:class:`Watchdog` covers those. It starts a small separate process that holds one end of a pipe; the program
keeps the other. On a clean exit the program says ``bye`` and the watchdog ends quietly. If the pipe closes
without that — the program died, however it died — the watchdog opens the serial port and sends stop
(``0xFF``), which ends a job, a frame, anything. Sent to an idle engraver it does nothing.

The watchdog runs in a session of its own, so the Ctrl+C or hang-up that takes the program down does not
take it down too. Serial only: a Bluetooth link cannot simply be reopened by another process.

Run as ``python -m laserpecker.watchdog PORT [BAUD]``; :class:`Watchdog` does that.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time

BYE = b"bye\n"
"""What the program sends before a clean exit, so the watchdog stands down instead of stopping the job."""

STOP_REPEATS = 3
"""How often the stop is sent, a little apart: one lost frame must not leave the laser running."""


def send_stop(port: str, baudrate: int) -> None:
    """Open ``port`` and send the stop frame a few times."""
    import serial

    from .protocol import stop

    with serial.Serial(port, baudrate, timeout=1, write_timeout=1) as link:
        for _ in range(STOP_REPEATS):
            link.write(stop())
            link.flush()
            time.sleep(0.1)


def watch(stream, port: str, baudrate: int) -> bool:
    """Wait for ``stream`` to say ``bye`` or end. Sends the stop if it ends first; True if it did."""
    while True:
        line = stream.readline()
        if not line:
            send_stop(port, baudrate)
            return True
        if line == BYE:
            return False


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("usage: python -m laserpecker.watchdog PORT [BAUD]", file=sys.stderr)
        return 2
    from .transport import BAUD_RATE

    port = args[0]
    baudrate = int(args[1]) if len(args) > 1 else BAUD_RATE
    # The Ctrl+C or hang-up that ends the program must not end its watchdog with it.
    for name in ("SIGINT", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    try:
        watch(sys.stdin.buffer, port, baudrate)
    except Exception as error:  # nothing left to report to; say it where a terminal might see it
        print(f"laserpecker watchdog: could not send stop to {port}: {error}", file=sys.stderr)
        return 1
    return 0


class Watchdog:
    """A watchdog process for ``port``, started now. Call :meth:`disarm` before closing cleanly."""

    def __init__(self, port: str, baudrate: int | None = None) -> None:
        from .transport import BAUD_RATE

        self.port = port
        command = [sys.executable, "-m", "laserpecker.watchdog", port, str(baudrate or BAUD_RATE)]
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            start_new_session=True,
        )

    def disarm(self) -> None:
        """Tell the watchdog this is a clean exit, and wait for it to end. Safe to call twice."""
        if self._process.stdin is None or self._process.stdin.closed:
            return
        try:
            self._process.stdin.write(BYE)
            self._process.stdin.close()
        except OSError:
            pass  # it has already gone
        try:
            self._process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._process.kill()


if __name__ == "__main__":
    sys.exit(main())
