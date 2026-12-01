"""Tests for cli._cprint's bg-thread cooperation with prompt_toolkit.

Background: when a prompt_toolkit Application is running, a bg thread that
calls ``_pt_print`` directly can race with the input-area redraw and the
printed line can end up visually buried behind the prompt.  ``_cprint`` now
routes cross-thread prints through ``run_in_terminal`` via
``loop.call_soon_threadsafe`` so the self-improvement background review's
``💾 Self-improvement review: …`` summary actually surfaces to the user.

These tests verify the routing logic without spinning up a real PT app.
"""

from __future__ import annotations

import io
import sys
import types
from types import SimpleNamespace

import pytest

import cli
from hermes_cli import cli_render


@pytest.fixture(autouse=True)
def reset_output_history():
    cli._configure_output_history(False, 200)
    yield
    cli._configure_output_history(True, 200)


def test_cprint_no_app_direct_print(monkeypatch):
    """No active app → direct _pt_print, no run_in_terminal involvement."""
    calls = []
    monkeypatch.setattr(cli, "_pt_print", lambda x: calls.append(("pt_print", x)))
    monkeypatch.setattr(cli, "_PT_ANSI", lambda t: ("ANSI", t))

    # Patch the prompt_toolkit import the function performs internally.
    fake_pt_app = types.ModuleType("prompt_toolkit.application")
    fake_pt_app.get_app_or_none = lambda: None
    fake_pt_app.run_in_terminal = lambda *a, **kw: calls.append(("run_in_terminal",))
    monkeypatch.setitem(sys.modules, "prompt_toolkit.application", fake_pt_app)

    cli._cprint("hello")

    assert calls == [("pt_print", ("ANSI", "hello"))]


def test_cprint_app_not_running_direct_print(monkeypatch):
    """App exists but not running (e.g. teardown) → direct print."""
    calls = []
    monkeypatch.setattr(cli, "_pt_print", lambda x: calls.append(("pt_print", x)))
    monkeypatch.setattr(cli, "_PT_ANSI", lambda t: t)

    fake_app = SimpleNamespace(_is_running=False, loop=None)
    fake_pt_app = types.ModuleType("prompt_toolkit.application")
    fake_pt_app.get_app_or_none = lambda: fake_app
    fake_pt_app.run_in_terminal = lambda *a, **kw: calls.append(("run_in_terminal",))
    monkeypatch.setitem(sys.modules, "prompt_toolkit.application", fake_pt_app)

    cli._cprint("x")

    assert calls == [("pt_print", "x")]




def test_cprint_same_thread_as_app_loop_direct_print(monkeypatch):
    """App running on same thread → direct print (no scheduling)."""
    direct_prints = []
    monkeypatch.setattr(cli, "_pt_print", lambda x: direct_prints.append(x))
    monkeypatch.setattr(cli, "_PT_ANSI", lambda t: t)

    class FakeLoop:
        def is_running(self):
            return True

        def call_soon_threadsafe(self, cb, *args):
            raise AssertionError(
                "call_soon_threadsafe must not be used on the app's own thread"
            )

    fake_loop = FakeLoop()
    fake_asyncio = types.ModuleType("asyncio")

    class _Policy:
        def get_event_loop(self):
            return fake_loop  # same as app loop

    fake_asyncio.get_event_loop_policy = lambda: _Policy()
    monkeypatch.setitem(sys.modules, "asyncio", fake_asyncio)

    fake_app = SimpleNamespace(_is_running=True, loop=fake_loop)
    fake_pt_app = types.ModuleType("prompt_toolkit.application")
    fake_pt_app.get_app_or_none = lambda: fake_app
    fake_pt_app.run_in_terminal = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, "prompt_toolkit.application", fake_pt_app)

    cli._cprint("x")

    assert direct_prints == ["x"]




def test_cprint_swallows_prompt_toolkit_import_error(monkeypatch):
    """If prompt_toolkit.application itself fails to import, fall back."""
    direct_prints = []
    monkeypatch.setattr(cli, "_pt_print", lambda x: direct_prints.append(x))
    monkeypatch.setattr(cli, "_PT_ANSI", lambda t: t)

    # Drop cached prompt_toolkit.application AND install a meta-path finder
    # that raises ImportError on re-import.
    monkeypatch.delitem(sys.modules, "prompt_toolkit.application", raising=False)

    class _BlockFinder:
        def find_module(self, name, path=None):
            if name == "prompt_toolkit.application":
                return self
            return None

        def load_module(self, name):
            raise ImportError("blocked for test")

        def find_spec(self, name, path=None, target=None):
            if name == "prompt_toolkit.application":
                # Returning a bogus spec that will fail on load works too,
                # but raising here keeps the test simple.
                raise ImportError("blocked for test")

    blocker = _BlockFinder()
    sys.meta_path.insert(0, blocker)
    try:
        cli._cprint("fallback2")
    finally:
        sys.meta_path.remove(blocker)

    assert direct_prints == ["fallback2"]


class _CountingIO(io.StringIO):
    """Stdout stand-in recording every write and flush reaching the terminal."""

    def __init__(self):
        super().__init__()
        self.writes = []
        self.flushes = 0

    def write(self, data):
        self.writes.append(data)
        return super().write(data)

    def flush(self):
        self.flushes += 1
        return super().flush()


class _PlainOutput:
    """An output that is not a Vt100_Output: every call is recorded, none buffered."""

    def __init__(self):
        self.calls = []

    def write(self, data):
        self.calls.append(("text", data))

    def write_raw(self, data):
        self.calls.append(("raw", data))

    def flush(self):
        self.calls.append(("flush", ""))

    def get_size(self):
        return SimpleNamespace(columns=120)


class _FakeRenderer:
    def __init__(self, out):
        self.output = out
        self._last_screen = None
        self._min_available_height = 0

    def erase(self):
        self.output.write_raw("<ERASE>")
        self.output.flush()

    def reset(self):
        self.output.write_raw("<RESET>")
        self.output.flush()


class _FakeLoop:
    def call_soon_threadsafe(self, cb, *args):
        cb()  # run the scheduled paint synchronously


class _FakeApp:
    def __init__(self, output):
        self.output = output
        self.renderer = _FakeRenderer(output)
        self.loop = _FakeLoop()
        self._is_running = True
        self._running_in_terminal = False
        self._running_in_terminal_f = None
        self.floor_at_redraw = None

    def _request_absolute_cursor_position(self):
        self.output.write_raw("<CPR>")

    def _redraw(self):
        self.output.write_raw("<REPAINT>")
        self.floor_at_redraw = cli_render._CHROME_FLOOR


def _paint_through_schedule(monkeypatch, output):
    """Run _cprint's bg-thread path synchronously against a fake app and output."""
    app = _FakeApp(output)
    fake_pt_app = types.SimpleNamespace(
        get_app_or_none=lambda: app,
        run_in_terminal=lambda *a, **kw: None,
    )
    monkeypatch.setitem(sys.modules, "prompt_toolkit.application", fake_pt_app)
    monkeypatch.setattr(cli, "_PT_ANSI", lambda t: t)
    # Only the flush behaviour under test lives in _schedule; pt's renderer itself
    # would need the full Style machinery here.
    from prompt_toolkit.formatted_text import to_formatted_text

    monkeypatch.setattr(
        "prompt_toolkit.renderer.print_formatted_text",
        lambda out, ft, style=None: out.write("".join(frag[1] for frag in to_formatted_text(ft))),
    )
    cli._cprint("hello")
    return app


def test_cprint_paint_cycle_reaches_terminal_as_one_write(monkeypatch):
    """A paint reaches a Vt100 terminal as ONE write: no blank intermediate frame.

    erase, print and chrome repaint each flushed separately before, so the terminal
    displayed the erased chrome as its own frame: the bottom of the screen flickered
    on every printed line, worst while tokens streamed (a full repaint per line).
    """
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    stdout = _CountingIO()
    output = Vt100_Output(stdout, lambda: Size(rows=40, columns=120))
    _paint_through_schedule(monkeypatch, output)

    assert stdout.flushes == 1
    assert len(stdout.writes) == 1
    full = stdout.writes[0]
    assert (
        full.index("<ERASE>")
        < full.index("hello\n")
        < full.index("<RESET>")
        < full.index("<CPR>")
        < full.index("<REPAINT>")
    )
    # The deferred flush must be restored: a bound no-op left on the instance
    # would silently swallow every later render.
    assert "flush" not in vars(output)
    stdout.writes.clear()
    output.write_raw("<AFTER>")
    output.flush()
    assert stdout.writes == ["<AFTER>"]
    assert stdout.flushes == 2


def test_cprint_non_vt100_output_keeps_per_stage_flushes_and_order(monkeypatch):
    """Outputs without Vt100 buffering keep the original per-stage cycle.

    Windows10_Output forwards writes to an inner output and queries the cursor
    through the console API: capturing writes at the wrapper had reordered the
    text behind every cursor and colour command, so the cycle stays untouched
    there until a dedicated Windows fix exists.
    """
    output = _PlainOutput()
    _paint_through_schedule(monkeypatch, output)

    kinds = [kind for kind, _ in output.calls]
    assert kinds == ["raw", "flush", "text", "raw", "flush", "raw", "raw"]
    assert output.calls[2][1] == "hello\n"


def _vt100_output():
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    return Vt100_Output(_CountingIO(), lambda: Size(rows=40, columns=120))


@pytest.mark.parametrize(
    "make_output", [lambda: _PlainOutput(), _vt100_output], ids=["plain", "vt100"]
)
def test_cprint_updates_chrome_floor_before_redraw(monkeypatch, make_output):
    """_redraw must run after the chrome floor covers the rows just printed.

    A redraw that ran before the floor update drew the footer too tall and
    pushed transcript lines into the scrollback.
    """
    output = make_output()
    previous = cli_render._CHROME_FLOOR
    try:
        cli_render._set_chrome_floor(8)
        app = _paint_through_schedule(monkeypatch, output)
        # "hello\n" fills one row at 120 columns: the redraw must see 8 - 1, not 8
        assert app.floor_at_redraw == 7
    finally:
        cli_render._set_chrome_floor(previous)






def test_replay_output_history_rerenders_callable_entries(monkeypatch):
    cli._configure_output_history(True, 10)
    widths_seen = []
    printed = []

    def _render_current_width():
        widths_seen.append("called")
        return ["top border", "body"]

    cli._record_output_history_entry(_render_current_width)
    monkeypatch.setattr(cli, "_pt_print", lambda value: printed.append(value))
    monkeypatch.setattr(cli, "_PT_ANSI", lambda text: text)

    cli._replay_output_history()

    assert widths_seen == ["called"]
    assert printed == ["top border\nbody"]
    assert list(cli._OUTPUT_HISTORY) == [_render_current_width]




def test_chat_console_records_rich_ansi_for_resize_replay(monkeypatch):
    cli._configure_output_history(True, 10)
    monkeypatch.setattr(cli, "_pt_print", lambda *_args, **_kwargs: None)

    cli.ChatConsole().print("[bold red]Hello[/]")

    assert cli._OUTPUT_HISTORY
    assert any("\x1b[" in line for line in cli._OUTPUT_HISTORY)


def test_suspend_output_history_blocks_recording():
    cli._configure_output_history(True, 10)

    with cli._suspend_output_history():
        cli._record_output_history("hidden")
        cli._record_output_history_entry("also hidden")

    assert list(cli._OUTPUT_HISTORY) == []


def test_clear_output_history_removes_replayable_lines():
    cli._configure_output_history(True, 10)
    cli._record_output_history("before clear")

    cli._clear_output_history()

    assert list(cli._OUTPUT_HISTORY) == []
