"""The watchdog: stop the engraver when the program driving it dies, not when it exits cleanly."""

import os
import select
import sys
import time

import pytest

from laserpecker.protocol import stop
from laserpecker.watchdog import Watchdog

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")


@pytest.fixture
def port():
    """A pseudo-terminal standing in for the engraver's serial port: what the watchdog writes, we read."""
    import tty

    controller, device = os.openpty()
    tty.setraw(controller)
    tty.setraw(device)
    yield controller, os.ttyname(device)
    os.close(controller)
    os.close(device)


def _read(fd, timeout: float) -> bytes:
    data = b""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ready, _, _ = select.select([fd], [], [], 0.1)
        if ready:
            data += os.read(fd, 1024)
    return data


def test_a_program_that_dies_gets_the_job_stopped(port):
    controller, name = port
    dog = Watchdog(name)
    dog._process.stdin.close()  # what the OS does when the program dies, however it died
    assert dog._process.wait(timeout=10) == 0
    assert _read(controller, 1.0).startswith(stop())


def test_a_clean_exit_stops_nothing(port):
    controller, name = port
    dog = Watchdog(name)
    dog.disarm()
    assert dog._process.returncode == 0
    assert _read(controller, 0.5) == b""
    dog.disarm()  # twice is harmless


def test_a_program_killed_outright_still_gets_the_job_stopped(port):
    """kill -9 runs no cleanup at all in the program; the watchdog must notice on its own."""
    import signal
    import subprocess

    controller, name = port
    program = subprocess.Popen(
        [sys.executable, "-c", f"import os, signal, time\nfrom laserpecker.watchdog import Watchdog\n"
         f"dog = Watchdog({name!r})\ntime.sleep(0.5)\nos.kill(os.getpid(), signal.SIGKILL)"],
    )
    program.wait(timeout=10)
    assert program.returncode == -signal.SIGKILL
    assert _read(controller, 3.0).startswith(stop())
