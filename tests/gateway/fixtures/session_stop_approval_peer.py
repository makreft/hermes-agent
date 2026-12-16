"""Owned loopback fixture: closing the last window of a CLI session denies its pending approval.

A real gateway API, a real ``AIAgent`` turn and a real ``rm -r`` the model asks for under
``approvals.mode: manual``. The viewer exits (``cli_close``) while the approval waits: the stop
withdraws the prompt as a fail-closed deny, so the command never runs, and the row ends.
"""
import asyncio
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import sys
import threading
import time
import traceback

from authority_controls_peer import ModelPeer


async def probe(peer, target):
    import websockets
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket

    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id='fixture', instance_id='local')
    api = await start_gateway_api(runner)
    port = api.socket.getsockname()[1]
    web_server.app.state.auth_required = True

    async def rpc(ws, method, **params):
        await ws.send(json.dumps({'jsonrpc': '2.0', 'id': method, 'method': method, 'params': params}))
        async with asyncio.timeout(15):
            while True:
                frame = json.loads(await ws.recv())
                if frame.get('id') == method:
                    return frame

    ticket = mint_ticket(user_id='fixture-creator', provider='local-fixture')
    ws = await websockets.connect(f'ws://127.0.0.1:{port}/api/ws?ticket={ticket}')
    try:
        created = await rpc(ws, 'session.create', request_id='stop-approval', source='cli')
        sid = created['result']['session_id']
        resumed = await rpc(ws, 'session.resume', session_id=sid)
        submitted = await rpc(ws, 'prompt.submit', session_id=sid, input_id='first', text='Remove owned fixture')
        assert submitted.get('result', {}).get('status') == 'queued', submitted
        deadline = time.monotonic() + 25
        while not (await rpc(ws, 'session.resume', session_id=sid))['result'].get('prompts'):
            assert time.monotonic() < deadline, 'no approval prompt reached the viewer'
            await asyncio.sleep(.03)  # health: allow HX013 -- polls the live prompt list of a real turn
        assert target.exists(), 'effect preceded consent'
        requests = len(peer.requests)

        closed = await rpc(ws, 'session.detach', session_id=sid, subscription_id=resumed['result']['subscription_id'],
                           end_reason='cli_close')
        assert 'result' in closed, closed
        await asyncio.wait_for(authority.sessions[sid].task, 30)
        deadline = time.monotonic() + 25
        while authority.db.get_session(sid)['ended_at'] is None:
            assert time.monotonic() < deadline, 'the closed session never ended'
            await asyncio.sleep(.05)  # health: allow HX013 -- the close completes off the loop after the turn
        Path(os.environ['HERMES_HOME'], 'receipt.json').write_text(json.dumps({
            'command_ran': not target.exists(), 'end_reason': authority.db.get_session(sid)['end_reason'],
            'model_requests_after_close': len(peer.requests) - requests}))
    finally:
        await ws.close()
        await stop_gateway_api(api)


def main():
    target = Path(os.environ['HERMES_HOME'], 'owned-removal')
    target.mkdir()
    (target / 'owned.txt').write_text('disposable')
    peer = ThreadingHTTPServer(('127.0.0.1', 0), ModelPeer)
    peer.requests = []
    peer.command = 'rm -r -- ' + shlex.quote(str(target))
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    os.environ.update(OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, TERMINAL_ENV='local')
    Path(os.environ['HERMES_HOME'], 'config.yaml').write_text(
        f'model:\n  default: local-control\n  provider: custom\n  base_url: {url}\n'
        'approvals:\n  mode: manual\n  timeout: 45\n'
        'streaming:\n  enabled: false\n'
        'auxiliary:\n  title_generation:\n    enabled: false\n')
    try:
        asyncio.run(probe(peer, target))
    finally:
        peer.shutdown()
        peer.server_close()


if __name__ == '__main__':
    status = 0
    try:
        main()
    except BaseException:
        traceback.print_exc()
        status = 1
    os._exit(status)
