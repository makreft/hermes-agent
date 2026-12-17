"""``hermes sessions stop``: stop everything one session runs, without restarting the gateway.

The owner's ``session.stop`` (gateway/session_close_stop.py) interrupts the running turn (its
pending approvals with it), cancels queued input, interrupts async delegations, kills the
background processes the session started and ends its waiting ``async_rewake`` hooks. Every other
session on the gateway keeps running, and the stopped one stays open: its next message runs again.
The command never attaches to the session (no viewer is left behind to hold it open) and never
starts a gateway: with none running, nothing runs to stop.
"""
from __future__ import annotations

import sys


async def _session_id(client, name):
    """An exact session id first, then a title, resolved by the owner (``session.list title=``)."""
    from hermes_cli.gateway_client import GatewayClientError
    try:
        return name, await client.rpc("session.stop", session_id=name)
    except GatewayClientError as exc:
        if str(exc) != "not_found":
            raise
    rows = (await client.rpc("session.list", title=name)).get("sessions") or []
    if not rows:
        raise GatewayClientError(f"No session found matching '{name}'. Use 'hermes sessions list' to see available sessions.")
    session_id = rows[0]["session_id"]
    return session_id, await client.rpc("session.stop", session_id=session_id)


def _report(session_id, stopped) -> int:
    turn = "interrupted its running turn" if stopped["interrupted"] else "no turn was running"
    print(f"Stopped session {session_id}: {turn}; cancelled {stopped['cancelled']} queued input(s); "
          f"ended {stopped['processes']} background process(es) and {stopped['hooks']} async hook(s).")
    if stopped["failed"]:
        print(f"Not everything stopped: {', '.join(stopped['failed'])} failed (see the gateway log).",
              file=sys.stderr)
        return 1
    return 0


async def _stop(endpoint, name):
    from hermes_cli.gateway_client import connect_gateway
    async with connect_gateway(endpoint) as client:
        session_id, stopped = await _session_id(client, name)
        return _report(session_id, stopped)


def _confirm(name) -> bool:
    print(f"Stop session {name}? Its running turn, queued input, background processes and async hooks "
          "end; other sessions keep running.")
    try:
        return input("Proceed? [y/N] ").strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def add_stop_parser(sessions_subparsers) -> None:
    from hermes_cli.subcommands._shared import add_yes_flag
    parser = sessions_subparsers.add_parser(
        "stop", help="Stop one session's turn, queue, background processes and hooks without a gateway restart",
        description="Interrupts the session's running turn (pending approvals included), cancels its queued "
            "input, interrupts its async delegations, kills the background processes it started and ends "
            "its waiting async_rewake hooks. Other sessions keep running; the session stays open.")
    parser.add_argument("session", help="Session ID or title")
    add_yes_flag(parser, "Do not ask for confirmation (required when stdin is not a TTY)")


def cmd_stop(args) -> int:
    import asyncio
    from websockets.exceptions import WebSocketException
    from hermes_cli.gateway_client import GatewayClientError
    import os
    from hermes_cli.sessions_owner import live_owner
    # An explicit remote gateway (``HERMES_TUI_GATEWAY_URL``) is dialled as every client dials it.
    remote = os.environ.get("HERMES_TUI_GATEWAY_URL", "").strip()
    endpoint = None if remote else live_owner()
    if not remote and endpoint is None:
        print("No gateway is running for this profile, so no session runs anything to stop.")
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("Refusing to stop a session without confirmation on a non-interactive stdin; pass --yes.",
                  file=sys.stderr)
            return 2
        if not _confirm(args.session):
            print("Cancelled; nothing was stopped.")
            return 1
    try:
        return asyncio.run(_stop(endpoint, args.session))
    except (GatewayClientError, OSError, TimeoutError, WebSocketException) as exc:
        message = str(exc) if isinstance(exc, GatewayClientError) else "Gateway connection/read failed"
        print("Error: " + message, file=sys.stderr)
        return 1
