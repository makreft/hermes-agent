"""The terminal window's close button stops a session's turn at once (real processes).

A terminal emulator closes its PTY master when its window's close button is clicked, and the kernel
sends the client SIGHUP. Here a real client, the classic CLI (``python -m hermes_cli.main``,
``display.interface: cli``) or the Ink TUI (``--tui``), runs on a PTY against its own gateway daemon
and a loopback model that never answers. Mid model call the master is closed, as the emulator does.
Within seconds the session must end with ``cli_hangup`` / ``tui_hangup`` while that model call is
still held (only a turn the gateway interrupted settles then; ``stop_on_close_grace_s`` is 120 s, so
the grace path cannot pass it), the gateway must have dropped the held call's connection (what aborts
a generation on a real model server), and the model sees no further request.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import sqlite3
import struct
import subprocess
import termios
import threading
import time
from pathlib import Path

import pytest

from tests.e2e.core.cli_tmux._classic import COLS, ROWS, ClassicHome, last_user
from tests.e2e.core.tui_pty._helpers import REPO_ROOT, private_tui_dir
from tests.fakes.fake_llm_provider import FakeLLMServer, Hang, Text

# Process discovery and cleanup read /proc; the PTY's controlling-terminal hangup is the POSIX one. The
# cleanup stops this run's own gateway daemon, a process the client spawned outside the test's subtree.
pytestmark = [pytest.mark.platforms("linux"), pytest.mark.live_system_guard_bypass]

HOLD = "HANGUP01 hold the model call"
GRACE_S = 120
AT_ONCE_S = 10  # the close button stops "at once": well inside any grace, with slack for a loaded host
ESTABLISHED = "01"


class Terminal:
    """A real PTY holding the CLI as its session leader, like a terminal emulator's window."""

    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
        self.master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
        # setsid --ctty: a new session whose controlling terminal is this PTY, so closing the master
        # hangs it up (SIGHUP), exactly as an emulator's close button does.
        self.proc = subprocess.Popen(["setsid", "--ctty", *argv], cwd=cwd, env=env, stdin=slave,
                                     stdout=slave, stderr=slave, close_fds=True)
        os.close(slave)
        self.output = bytearray()
        self.reader = threading.Thread(target=self._read, name="pty-reader", daemon=True)
        self.reader.start()

    def _read(self) -> None:
        while True:
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                return
            if not chunk:
                return
            self.output.extend(chunk)

    def type(self, text: str) -> None:
        os.write(self.master, text.encode())
        # The CLI reads an Enter within 50 ms of the last buffer change as a pasted newline.
        time.sleep(1.2)  # health: allow HX013 -- the gap IS the behaviour: the CLI's paste detection is time-based
        os.write(self.master, b"\r")

    def close_window(self) -> None:
        os.close(self.master)


def _wait(pred, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(0.1)  # health: allow HX013 -- polls real processes (a PTY, a daemon's state.db)
    raise AssertionError(f"timed out waiting for {what}")


def _server_side_state(port: int, peer_port: int) -> str | None:
    """The TCP state (``/proc/net/tcp`` hex code) of the fake server's end of one client connection."""
    want = (f"0100007F:{port:04X}", f"0100007F:{peer_port:04X}")
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        if (fields[1], fields[2]) == want:
            return fields[3]
    return None


def _sessions(ch: ClassicHome) -> list[tuple]:
    db = ch.hermes_home / "state.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        return conn.execute("SELECT id, end_reason, ended_at FROM sessions").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _client(ch: ClassicHome, kind: str) -> Terminal:
    if kind == "cli":
        return Terminal(ch.argv(), ch.work, ch.env())
    if shutil.which("node") is None or not (REPO_ROOT / "ui-tui" / "dist" / "entry.js").is_file():
        pytest.skip("the TUI needs node and a built ui-tui/dist/entry.js")
    env = {**ch.env(), "PATH": os.environ.get("PATH", ""), "HERMES_TUI_DIR": str(private_tui_dir(ch.root)),
           "HERMES_TUI_INLINE": "0"}
    return Terminal(ch.argv("--tui"), ch.work, env)


@pytest.mark.parametrize("kind", ["cli", "tui"])
def test_the_close_button_stops_the_turn_at_once(tmp_path: Path, kind: str) -> None:
    held = threading.Event()
    peer: list[int] = []

    def model(record):
        if HOLD in last_user(record.get("body") or {}):
            peer.append(record["peer"][1])
            held.set()
            return Hang(seconds=GRACE_S * 2)
        return Text("ok")

    ch = ClassicHome(tmp_path)
    with FakeLLMServer(model) as srv:
        ch.write(srv.base_url, extra_config=f"sessions:\n  stop_on_close_grace_s: {GRACE_S}\n")
        terminal = _client(ch, kind)
        try:
            # The client opens its session on the gateway; the prompt is live once output goes quiet.
            _wait(lambda: _sessions(ch), 120, f"the {kind}'s gateway session\n{ch.diagnostics()}")
            _wait(lambda: _ready(terminal, kind), 60, f"the prompt\n{terminal.output[-3000:].decode(errors='replace')}")
            terminal.type(HOLD)
            _wait(held.is_set, 60, f"the model call\n{terminal.output[-3000:].decode(errors='replace')}")
            calls = len(srv.main_requests())
            assert _server_side_state(srv.port, peer[0]) == ESTABLISHED

            terminal.close_window()
            reason = f"{kind}_hangup"
            ended = _wait(lambda: [row for row in _sessions(ch) if row[1] == reason and row[2]], AT_ONCE_S,
                          f"the session to end with {reason}\n{ch.diagnostics()}")
            assert len(ended) == 1
            # The client end closed the held call (the server's end sits in CLOSE_WAIT, or is gone).
            _wait(lambda: _server_side_state(srv.port, peer[0]) != ESTABLISHED, AT_ONCE_S,
                  "the gateway to drop the held model call's connection")
            assert len(srv.main_requests()) == calls, "the model was called again after the close"
        finally:
            ch.reap()


def _ready(terminal: Terminal, kind: str) -> bool:
    if kind == "tui":  # the Ink status bar reads "ready" once the startup session is live (then only ticks)
        return b"ready" in terminal.output
    return len(terminal.output) > 0 and _quiet(terminal)


def _quiet(terminal: Terminal, quiet: float = 3.0) -> bool:
    size = len(terminal.output)
    time.sleep(quiet)  # health: allow HX013 -- a real client's startup paint, no event to wait on
    return len(terminal.output) == size
