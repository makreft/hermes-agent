"""`hermes sessions stop`: one session stops without a gateway restart, and nothing starts a gateway for it."""
import argparse
import asyncio
import json

import pytest


def _parser():
    from hermes_cli import sessions_cmd
    from hermes_cli.subcommands.sessions import build_sessions_parser
    parser = argparse.ArgumentParser()
    build_sessions_parser(parser.add_subparsers(dest="command"), cmd_sessions=sessions_cmd.cmd_sessions)
    return parser


@pytest.mark.asyncio
async def test_sessions_stop_resolves_a_title_and_never_attaches(monkeypatch, capsys):
    """An id first, then the title through ``session.list`` (never ``session.resume``: the command
    must not leave a viewer that keeps the session open). Without --yes on a non-TTY it refuses."""
    from websockets.asyncio.server import serve

    stopped = {"interrupted": True, "cancelled": 2, "processes": 1, "hooks": 1, "failed": []}
    calls = []

    async def peer(ws):
        async for raw in ws:
            request = json.loads(raw)
            calls.append((request["method"], request["params"]))
            if request["method"] == "session.stop" and request["params"]["session_id"] != "local-abc":
                reply = {"error": {"code": 4001, "message": "not_found", "data": {"reason": "not_found"}}}
            elif request["method"] == "session.list":
                reply = {"result": {"sessions": [{"session_id": "local-abc"}], "scope": "stored"}}
            else:
                reply = {"result": stopped}
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}))

    parser = _parser()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    async with serve(peer, "127.0.0.1", 0) as server:
        monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")

        def run(*argv):
            args = parser.parse_args(["sessions", "stop", "my session", *argv])
            return args.func(args)

        assert await asyncio.to_thread(run) == 2
        assert "--yes" in capsys.readouterr().err and calls == []
        assert await asyncio.to_thread(run, "--yes") == 0

    assert calls == [
        ("session.stop", {"session_id": "my session"}),
        ("session.list", {"title": "my session"}),
        ("session.stop", {"session_id": "local-abc"}),
    ]
    out = capsys.readouterr().out
    assert "local-abc" in out and "interrupted its running turn" in out and "2 queued" in out


def test_sessions_stop_without_a_running_gateway_starts_none(monkeypatch, capsys):
    from hermes_cli import gateway_client
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    monkeypatch.setattr("hermes_cli.sessions_owner.live_owner", lambda: None)

    def no_dial(*args, **kwargs):
        raise AssertionError("no gateway may be started or dialled")
    monkeypatch.setattr(gateway_client, "connect_gateway", no_dial)
    args = _parser().parse_args(["sessions", "stop", "local-abc", "--yes"])
    assert args.func(args) == 0
    assert "No gateway is running" in capsys.readouterr().out
