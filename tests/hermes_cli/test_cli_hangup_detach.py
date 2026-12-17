"""A lost terminal hangs up, it is not ``/exit`` (gateway-backed classic CLI).

SIGHUP (the window's close button, a closed tab, a dropped SSH / VS Code remote link) and the
emulator's SIGTERM detach with ``end_reason='cli_hangup'``: the client cannot tell a closed window
from a dropped link, so the owner decides. A session in ``sessions.stop_on_close`` is stopped and
closed at once; any other is left as a dropped socket leaves it (gateway/session_close_stop.py). The
client itself interrupts nothing, stamps no ``cli_close`` and deletes nothing. User exits are unchanged
(tests/hermes_cli/test_gateway_session_end_ownership.py).
"""
import signal
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli.gateway_agent import GatewayAgent
from hermes_cli.gateway_session_store import GatewaySessionStore

pytestmark = pytest.mark.platforms("posix")  # SIGHUP exists only on POSIX hosts


@pytest.fixture
def cli_mod():
    import cli as cli_mod
    cli_mod._cleanup_done = False
    yield cli_mod
    cli_mod._active_agent_ref = None
    cli_mod._cleanup_done = False


def _hang_up(cli_mod, cli, signame):
    signum = getattr(signal, signame)
    with patch.object(cli_mod, "_arm_exit_watchdog_on_shutdown_signal"), \
            patch.object(cli_mod, "_interrupt_agent_for_signal") as interrupt, \
            pytest.raises(KeyboardInterrupt):  # no prompt_toolkit app in a test: the fallback unwind
        cli._tui_signal_handler(signum, None)
    with patch.object(cli_mod, "_run_cleanup"), patch.object(cli, "_print_exit_summary"), \
            patch.object(cli, "_release_active_session"):
        cli._tui_shutdown()
    return interrupt


@pytest.mark.parametrize("signame", ["SIGHUP", "SIGTERM"])
@patch("hermes_cli.lifecycle.invoke_hook")
def test_hangup_mid_turn_hangs_up_and_leaves_the_turn_to_the_owner(_hook, cli_mod, signame):
    cli = cli_mod.HermesCLI()
    cli._session_db = MagicMock(spec=GatewaySessionStore)
    cli.agent = GatewayAgent(connection=MagicMock(), session_id="gw-session")
    cli._agent_running = True
    interrupt = _hang_up(cli_mod, cli, signame)
    interrupt.assert_not_called()
    assert "session.interrupt" not in [c.args[0] for c in cli.agent.connection.call.call_args_list]
    cli._session_db.end_session.assert_called_once_with("gw-session", "cli_hangup")


@patch("hermes_cli.lifecycle.invoke_hook")
def test_hangup_at_an_idle_prompt_hangs_up_and_keeps_the_history(_hook, cli_mod):
    cli = cli_mod.HermesCLI()
    cli._session_db = MagicMock(spec=GatewaySessionStore)
    cli.agent = GatewayAgent(connection=MagicMock(), session_id="gw-session")
    cli._agent_running = False
    _hang_up(cli_mod, cli, "SIGHUP")
    cli._session_db.end_session.assert_called_once_with("gw-session", "cli_hangup")
    cli._session_db.delete_session.assert_not_called()
    cli._session_db.delete_session_if_empty.assert_not_called()


@pytest.mark.parametrize("delete", [False, True])
@patch("hermes_cli.lifecycle.invoke_hook")
def test_a_signal_after_an_explicit_exit_keeps_the_close_and_delete(_hook, cli_mod, delete):
    """/exit (or Ctrl+D) already asked to close; a SIGTERM landing while the app unwinds stays a close."""
    cli = cli_mod.HermesCLI()
    cli._session_db = MagicMock(spec=GatewaySessionStore)
    cli.agent = GatewayAgent(connection=MagicMock(), session_id="gw-session")
    cli._agent_running = False
    cli._should_exit, cli._delete_session_on_exit = True, delete
    _hang_up(cli_mod, cli, "SIGTERM")
    cli._session_db.end_session.assert_called_once_with("gw-session", "cli_close")
    assert cli._session_db.delete_session.called is delete


@patch("hermes_cli.lifecycle.invoke_hook")
def test_hangup_in_cli_local_mode_still_interrupts_and_ends_the_session(_hook, cli_mod):
    """No gateway owns a CLI-local session: a lost terminal still stops and closes it."""
    cli = cli_mod.HermesCLI()
    cli._session_db = MagicMock()
    cli.agent = MagicMock(session_id="local-session")
    cli._agent_running = True
    with patch("hermes_cli.cli_tui_runtime_mixin.request_hard_interrupt"):
        interrupt = _hang_up(cli_mod, cli, "SIGHUP")
    interrupt.assert_called_once_with(cli.agent, signal.SIGHUP)
    cli._session_db.end_session.assert_called_once_with("local-session", "cli_close")
