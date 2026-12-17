"""Closing the last window of a local CLI/TUI session stops its work; ``session.stop`` stops it on demand.

Before, the gateway kept a closed session's turn running (#106742): model calls, tools, background
processes and async hooks went on with nobody watching, and an approval it raised hung unseen. The
only way to stop it was a gateway restart, which interrupted every other session too.

Real background processes and real hook processes: whether they are gone is what is under test.
"""
import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.waiting import async_wait_until, wait_until

pytestmark = pytest.mark.platforms("posix")  # sleep and bash hooks, POSIX process groups


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    from agent import shell_hooks
    from hermes_cli import plugins
    from tools import async_delegation
    from tools.process_registry import process_registry
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    plugins._plugin_manager = plugins.PluginManager()
    shell_hooks.reset_for_tests()
    async_delegation._reset_for_tests()
    yield
    shell_hooks.reset_for_tests()
    async_delegation._reset_for_tests()
    process_registry.kill_all(source='test_cleanup')
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


async def _owner(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())

    async def finalize(**kwargs):
        return []

    runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None,
                             _finalize_session_off_loop=finalize)
    return await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='owner')


def _viewer(authority, user='owner'):
    from gateway.session_controls import AuthorityConnection
    return AuthorityConnection(authority, SimpleNamespace(write=lambda frame: None), {'user_id': user})


async def _call(viewer, method, **params):
    reply = await viewer.dispatch({'id': 1, 'method': method, 'params': params})
    assert 'result' in reply, reply
    return reply['result']


def _create(authority, source):
    import uuid
    from gateway.session_local import create_local_session
    ref = create_local_session(authority, _viewer(authority).actor, {
        'request_id': uuid.uuid4().hex, 'source': source, 'cwd': str(Path(authority.db.db_path).parent), 'model': 'm',
        'toolsets': []})
    authority.db.append_message(ref.session_id, 'user', 'earlier turn')
    return ref.session_id


def _capture_timers(monkeypatch):
    """The stop's grace timer (delay, callback), fired by the test instead of after a real wait."""
    import gateway.session_close_stop as close_stop
    armed = []

    def call_later(loop, delay, callback):
        armed.append((delay, callback))
        return loop.call_later(3600, callback)
    monkeypatch.setattr(close_stop, '_call_later', call_later)
    return armed


class _Turn:
    """A running turn that ends when it is stopped (the agent's hard interrupt, here recorded), and a
    second input queued behind it."""

    def __init__(self, authority, monkeypatch, winding_down=None):
        import gateway.session_finite as finite
        self.started, self.release, self.executed, self.stops = asyncio.Event(), asyncio.Event(), [], []
        self.stop_done = asyncio.Event()  # set by the test once the stop itself has finished

        async def execute(authority, ref, row):
            self.executed.append(row['payload']['text'])
            self.started.set()
            await self.release.wait()
            if winding_down is not None:
                await self.stop_done.wait()
                winding_down()  # what the interrupted turn still does after the stop, before it ends
            return 'done'
        monkeypatch.setattr(finite, 'execute_finite_admission', execute)
        stop = authority.interrupt_as_owner

        def interrupt(ref, generation):
            self.stops.append(generation)
            self.release.set()
            return stop(ref, generation)
        authority.interrupt_as_owner = interrupt

    async def start(self, authority, sid):
        from gateway.session_contract import SessionRef
        from hermes_state_runtime import admit_session_input
        user = authority.sessions[sid].source.user_id
        for request_id, text in (('r1', 'long turn'), ('r2', 'queued turn')):
            admit_session_input(authority.db, epoch=authority.epoch, principal_id=user, session_id=sid,
                                request_id=request_id, payload={'text': text})
        authority._schedule(SessionRef(authority.profile_id, sid))
        await asyncio.wait_for(self.started.wait(), 10)


def _outcomes(authority, sid):
    from hermes_state_runtime import list_session_admissions
    return {row['request_id']: (row['status'], row['outcome'])
            for row in list_session_admissions(authority.db, session_id=sid, pending_only=False)}


def _spawn(**owner):
    from tools.process_registry import process_registry
    return process_registry.spawn_local('sleep 60', **owner)


def _running(process):
    from tools.process_registry import process_registry
    return not process_registry.get(process.id).exited


async def _settled(authority):
    from gateway.session_runtime_workers import mutation_tasks
    while tasks := mutation_tasks(authority):
        await asyncio.gather(*tasks)


# --- a) the last window going stops the session's work --------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['tui', 'cli'])
async def test_a_vanished_window_stops_turn_queue_and_processes_after_the_grace(tmp_path, monkeypatch, source):
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, source)
    route = authority.sessions[sid].route
    viewer = _viewer(authority)
    await _call(viewer, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch)
    await turn.start(authority, sid)
    # One the turn started, one kept on purpose past the session's end, one of another session.
    started = _spawn(session_key=route, task_id=sid, owner_task_id=sid)
    persisted = _spawn(session_key=route, task_id=sid, owner_task_id=sid, persist_on_release=True)
    other = _spawn(session_key='another-route', task_id='another-session', owner_task_id='another-session')

    await viewer.close()  # the terminal is killed: no end_reason
    assert [delay for delay, _ in armed] == [15.0]
    assert turn.stops == [] and _running(started) and _running(persisted), 'nothing stops inside the grace'

    armed[0][1]()
    await _settled(authority)
    assert len(turn.stops) == 1, 'the running turn got the Stop'
    await async_wait_until(lambda: _outcomes(authority, sid)['r1'][0] == 'terminal')
    assert _outcomes(authority, sid)['r2'] == ('terminal', 'cancelled')
    assert turn.executed == ['long turn'], 'the queued input never ran'
    wait_until(lambda: not _running(started) and not _running(persisted), what='session processes killed')
    assert _running(other), "another session's process keeps running"


@pytest.mark.asyncio
async def test_a_window_back_within_the_grace_keeps_the_turn_running(tmp_path, monkeypatch):
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, 'tui')
    viewer = _viewer(authority)
    await _call(viewer, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch)
    await turn.start(authority, sid)

    await viewer.close()
    await _call(_viewer(authority), 'session.resume', session_id=sid)  # the TUI reconnected
    assert authority.close_stops == {}
    armed[0][1]()  # a timer that fired anyway finds the viewer back
    await _settled(authority)
    assert turn.stops == [] and _outcomes(authority, sid)['r2'] == ('queued', None)
    turn.release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize('source, reason', [('tui', 'tui_shutdown'), ('cli', 'cli_close')])
async def test_closing_the_window_stops_at_once(tmp_path, monkeypatch, source, reason):
    """A viewer that closes the session (TUI exit; classic CLI /exit, or Ctrl+D mid-turn, which no longer
    leaves the turn to finish) needs no grace."""
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, source)
    viewer = _viewer(authority)
    held = await _call(viewer, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch)
    await turn.start(authority, sid)

    await _call(viewer, 'session.detach', session_id=sid, subscription_id=held['subscription_id'],
                end_reason=reason)
    await _settled(authority)
    assert armed == [] and len(turn.stops) == 1
    assert _outcomes(authority, sid)['r2'] == ('terminal', 'cancelled')
    # With its queue gone the close completes as soon as the stopped turn settles.
    await async_wait_until(lambda: authority.db.get_session(sid)['end_reason'] == reason)


@pytest.mark.asyncio
async def test_only_the_last_of_two_windows_stops_the_session(tmp_path, monkeypatch):
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, 'tui')
    first, second = _viewer(authority), _viewer(authority)
    held = await _call(first, 'session.resume', session_id=sid)
    await _call(second, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch)
    await turn.start(authority, sid)

    await _call(first, 'session.detach', session_id=sid, subscription_id=held['subscription_id'],
                end_reason='tui_shutdown')
    await _settled(authority)
    assert turn.stops == [] and _outcomes(authority, sid)['r2'] == ('queued', None), 'one window still shows it'

    await second.close()
    assert sid in authority.close_stops, 'the last window going arms the stop'
    turn.release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize('source, reason', [('tui', 'tui_hangup'), ('cli', 'cli_hangup')])
async def test_the_window_close_button_stops_at_once(tmp_path, monkeypatch, source, reason):
    """The terminal window's close button sends the client SIGHUP: it hangs up, and a session in
    ``stop_on_close`` stops and closes with no grace, as on exit."""
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, source)
    viewer = _viewer(authority)
    held = await _call(viewer, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch)
    await turn.start(authority, sid)

    await _call(viewer, 'session.detach', session_id=sid, subscription_id=held['subscription_id'], end_reason=reason)
    await _settled(authority)
    assert armed == [] and len(turn.stops) == 1
    assert _outcomes(authority, sid)['r2'] == ('terminal', 'cancelled')
    await async_wait_until(lambda: authority.db.get_session(sid)['end_reason'] == reason)


@pytest.mark.asyncio
@pytest.mark.parametrize('source, config', [('gui', ''), ('tui', 'sessions:\n  stop_on_close: []\n')],
                         ids=['desktop', 'opted-out'])
async def test_a_hangup_outside_stop_on_close_is_only_a_dropped_viewer(tmp_path, monkeypatch, source, config):
    """Without ``stop_on_close`` a lost terminal is what it was (#106742): the turn runs on and the row stays
    open for a viewer to come back; only the orphan close ends it later."""
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    if config:
        (Path(authority.db.db_path).parent / 'config.yaml').write_text(config)
    sid = _create(authority, source)
    viewer = _viewer(authority)
    held = await _call(viewer, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch)
    await turn.start(authority, sid)

    await _call(viewer, 'session.detach', session_id=sid, subscription_id=held['subscription_id'],
                end_reason='tui_hangup')
    await _settled(authority)
    assert armed == [] and turn.stops == [] and _outcomes(authority, sid)['r2'] == ('queued', None)
    assert sid not in authority.pending_closes and sid in authority.orphan_closes
    turn.release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize('source, config', [('gui', ''), ('tui', 'sessions:\n  stop_on_close: []\n')],
                         ids=['desktop', 'opted-out'])
async def test_sources_outside_stop_on_close_keep_their_turn(tmp_path, monkeypatch, source, config):
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    if config:
        (Path(authority.db.db_path).parent / 'config.yaml').write_text(config)
    sid = _create(authority, source)
    viewer = _viewer(authority)
    held = await _call(viewer, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch)
    await turn.start(authority, sid)

    await _call(viewer, 'session.detach', session_id=sid, subscription_id=held['subscription_id'],
                end_reason='tui_shutdown')
    await _settled(authority)
    assert armed == [] and turn.stops == [] and _outcomes(authority, sid)['r2'] == ('queued', None)
    turn.release.set()


@pytest.mark.asyncio
async def test_a_session_the_tui_keeps_in_the_background_stops_only_when_the_tui_goes(tmp_path, monkeypatch):
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    kept, front = _create(authority, 'tui'), _create(authority, 'tui')
    tui = _viewer(authority)
    held = await _call(tui, 'session.resume', session_id=kept)
    await _call(tui, 'session.resume', session_id=front)
    await _call(tui, 'session.detach', session_id=kept, subscription_id=held['subscription_id'])  # the switcher
    assert armed == [] and authority.close_stops == {}

    await tui.close()
    assert sorted(authority.close_stops) == sorted([kept, front])


@pytest.mark.asyncio
async def test_the_grace_follows_its_own_profile_config(tmp_path, monkeypatch):
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    (Path(authority.db.db_path).parent / 'config.yaml').write_text('sessions:\n  stop_on_close_grace_s: 4\n')
    viewer = _viewer(authority)
    await _call(viewer, 'session.resume', session_id=_create(authority, 'cli'))
    await viewer.close()
    assert [delay for delay, _ in armed] == [4.0]


# --- b) async_rewake never wakes a session without a window ---------------------------------------

STUBBORN = "trap 'echo stopped >&2; exit 2' TERM\nwhile :; do sleep 0.1; done"


def _hook(tmp_path, body):
    script = tmp_path / 'hook.sh'
    script.write_text(f"#!/usr/bin/env bash\ncat >/dev/null\necho $$ > {script}.pid\n{body}\n")
    script.chmod(0o755)
    return script


def _register_hook(tmp_path, body):
    """An ``async_rewake`` hook on ``post_llm_call``; returns its script."""
    from agent import shell_hooks
    script = _hook(tmp_path, body)
    cfg = {'hooks': {'post_llm_call': [{'command': str(script), 'async_rewake': True}]}}
    assert len(shell_hooks.register_from_config(cfg, accept_hooks=True)) == 1
    return script


def _invoke_hook(sid, route):
    """Fire the hook event from a turn of *sid*."""
    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_cli import plugins
    tokens = set_session_vars(platform='local', chat_id=sid, chat_type='dm', user_id='owner',
                              session_key=route, session_id=sid)
    try:
        plugins.get_plugin_manager().invoke_hook('post_llm_call', session_id=sid)
    finally:
        clear_session_vars(tokens)


def _hook_pid(script):
    marker = Path(f'{script}.pid')
    return int(wait_until(lambda: marker.exists() and marker.read_text().strip(), what='hook started'))


def _fire_hook(tmp_path, sid, route, body):
    """Register an ``async_rewake`` hook and fire it from a turn of *sid*; returns its pid."""
    script = _register_hook(tmp_path, body)
    _invoke_hook(sid, route)
    return _hook_pid(script)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.asyncio
async def test_closing_the_window_ends_its_waiting_hooks_without_a_wake(tmp_path, monkeypatch):
    from agent.shell_hooks import rewake
    from tools.process_registry import process_registry
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, 'tui')
    viewer = _viewer(authority)
    held = await _call(viewer, 'session.resume', session_id=sid)
    pid = _fire_hook(tmp_path, sid, authority.sessions[sid].route, STUBBORN)

    await _call(viewer, 'session.detach', session_id=sid, subscription_id=held['subscription_id'],
                end_reason='tui_shutdown')
    await _settled(authority)
    wait_until(lambda: not _alive(pid) and rewake.live_run_count() == 0, what='hook stopped')
    # The run thread decides on a wake right after the process went: wait until it is done.
    wait_until(lambda: not any(t.name.startswith('shell-hook-rewake[') and t.is_alive()
                               for t in threading.enumerate()), what='hook run thread done')
    assert process_registry.completion_queue.empty(), 'a stopped hook never wakes the session'


@pytest.mark.asyncio
async def test_a_hook_the_stopped_turn_fires_while_winding_down_never_starts(tmp_path, monkeypatch):
    """The interrupted turn still fires its turn-end events (``on_session_end`` runs at every turn end):
    the stopped session holds its async hooks until a viewer is back, so none outlives the close."""
    from agent.shell_hooks import rewake
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, 'tui')
    route = authority.sessions[sid].route
    script = _register_hook(tmp_path, STUBBORN)
    live_after_firing = []

    def wind_down():
        _invoke_hook(sid, route)
        live_after_firing.append(rewake.live_run_count())
    viewer = _viewer(authority)
    held = await _call(viewer, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch, winding_down=wind_down)
    await turn.start(authority, sid)

    await _call(viewer, 'session.detach', session_id=sid, subscription_id=held['subscription_id'],
                end_reason='tui_shutdown')
    await _settled(authority)
    turn.stop_done.set()
    await async_wait_until(lambda: _outcomes(authority, sid)['r1'][0] == 'terminal')
    assert live_after_firing == [0] and not Path(f'{script}.pid').exists(), 'a stopped session started a hook'

    await _call(_viewer(authority), 'session.resume', session_id=sid)  # its window is back
    _invoke_hook(sid, route)
    assert _alive(_hook_pid(script)), 'a watched session runs its hooks again'


async def _local_with_hook_wake(tmp_path, monkeypatch):
    """A local session over a real ``GatewayRunner``, and a hook wake admitted into it (as the idle
    watcher's ``admit_process_notice`` does), left queued for the drain."""
    import json
    from gateway.config import GatewayConfig
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_authority import SessionAuthority, initialize_session_authority
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_local import create_local_session
    from hermes_state import AsyncSessionDB, SessionDB
    monkeypatch.setattr(SessionAuthority, '_schedule', lambda self, ref: None)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    db = SessionDB(tmp_path / 'state.db')
    runner.session_store._db = db
    runner._session_db = AsyncSessionDB(db)
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='wake', db=db)
    actor = SessionActor('test-owner', 'default', frozenset({'session:create', 'session:submit', 'session:read'}),
                         'fixture')
    ref = create_local_session(authority, actor, dict(request_id='wake', source='tui', model='fixture', toolsets=[]))
    live = authority.sessions[ref.session_id]
    entry = runner.session_store.lookup_by_session_key(live.route)
    event = MessageEvent(text='[hook] HOOK_OUTPUT', source=live.source, internal=True, metadata={
        'gateway_session_key': live.route, 'gateway_session_id': entry.session_id,
        'display_kind': 'internal_notification', 'display_text': 'Shell Hook Wake: probe'})
    identity = json.dumps(['hook_wake', 'hook_0123456789ab', 'e1'], separators=(',', ':'))
    await authority.admit_automation(runner._adapter_for_source(live.source), event, identity)
    return runner, authority, SessionRef(authority.profile_id, ref.session_id), actor, entry.session_id


@pytest.mark.asyncio
async def test_a_hook_wake_into_a_session_nobody_watches_is_a_note_not_a_turn(tmp_path, monkeypatch):
    runner, authority, ref, _actor, target = await _local_with_hook_wake(tmp_path, monkeypatch)
    try:
        async def no_turn(event):
            raise AssertionError('no window: the hook wake must not start a model call')
        runner._handle_message = no_turn
        await authority._drain(ref)
        notes = [m for m in authority.db.get_messages(target) if 'HOOK_OUTPUT' in str(m.get('content'))]
        assert len(notes) == 1, 'the hook output is kept for the next turn to read'
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_a_hook_wake_into_a_watched_session_still_runs_its_turn(tmp_path, monkeypatch):
    runner, authority, ref, actor, _target = await _local_with_hook_wake(tmp_path, monkeypatch)
    try:
        seen = []

        async def handle(event):
            seen.append(event.text)
            return 'ok'
        runner._handle_message = handle
        authority.sessions[ref.session_id].subscribers['watching'] = actor
        await authority._drain(ref)
        assert seen == ['[hook] HOOK_OUTPUT']
    finally:
        authority.db.close()


# --- c) session.stop: one session, on demand, no gateway restart ----------------------------------

@pytest.mark.asyncio
async def test_session_stop_stops_one_session_and_leaves_it_open(tmp_path, monkeypatch):
    authority = await _owner(tmp_path, monkeypatch)
    sid, other_sid = _create(authority, 'tui'), _create(authority, 'cli')
    viewer = _viewer(authority)
    await _call(viewer, 'session.resume', session_id=sid)
    turn = _Turn(authority, monkeypatch)
    await turn.start(authority, sid)
    started = _spawn(session_key=authority.sessions[sid].route, task_id=sid, owner_task_id=sid)
    other = _spawn(session_key=authority.sessions[other_sid].route, task_id=other_sid, owner_task_id=other_sid)

    stopped = await _call(_viewer(authority), 'session.stop', session_id=sid)

    assert stopped == {'interrupted': True, 'cancelled': 1, 'processes': 1, 'hooks': 0, 'failed': []}
    assert len(turn.stops) == 1 and _outcomes(authority, sid)['r2'] == ('terminal', 'cancelled')
    assert not _running(started) and _running(other)
    assert authority.db.get_session(sid)['ended_at'] is None, 'stopped, not closed'


@pytest.mark.asyncio
@pytest.mark.parametrize('fails', [False, True], ids=['ends', 'execution-raises'])
async def test_a_process_the_stopped_turn_starts_while_winding_down_is_killed(tmp_path, monkeypatch, fails):
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, 'tui')
    route = authority.sessions[sid].route
    late = []
    turn = _Turn(authority, monkeypatch,
                 winding_down=lambda: late.append(_spawn(session_key=route, task_id=sid, owner_task_id=sid)))
    if fails:  # the execution itself raises past the turn (a lost managed worker, a cancelled drain)
        execute = authority._execute_claimed

        async def raising(*args):
            await execute(*args)
            raise RuntimeError('the execution ended in an error')
        authority._execute_claimed = raising
    await _call(_viewer(authority), 'session.resume', session_id=sid)
    await turn.start(authority, sid)

    await _call(_viewer(authority), 'session.stop', session_id=sid)
    turn.stop_done.set()
    await async_wait_until(lambda: bool(late))
    wait_until(lambda: not _running(late[0]), what='the late process killed when the stopped turn ended')
    assert authority.stopped_turns == {}


def _queue(authority, sid, *texts):
    from hermes_state_runtime import admit_session_input
    user = authority.sessions[sid].source.user_id
    for number, text in enumerate(texts, 1):
        admit_session_input(authority.db, epoch=authority.epoch, principal_id=user, session_id=sid,
                            request_id=f'r{number}', payload={'text': text})


async def _restart_with_queued_input(tmp_path, monkeypatch):
    """A gateway restart under a TUI session and a Desktop one, each with input queued from before it."""
    from gateway.session_local_recovery import recover_local_sessions
    armed = _capture_timers(monkeypatch)
    authority = await _owner(tmp_path, monkeypatch)
    sid, desktop = _create(authority, 'tui'), _create(authority, 'gui')
    _queue(authority, sid, 'queued before the restart')
    _queue(authority, desktop, 'desktop input')
    turn = _Turn(authority, monkeypatch)
    turn.release.set()
    recover_local_sessions(authority, schedule=True)
    await _settled(authority)
    await async_wait_until(lambda: turn.executed == ['desktop input'])
    return authority, sid, armed, turn


@pytest.mark.asyncio
async def test_input_queued_before_a_restart_waits_for_a_window(tmp_path, monkeypatch):
    """Restored with no window, a session's queued input never runs unwatched: a window coming back runs it,
    Desktop's runs as before."""
    authority, sid, armed, turn = await _restart_with_queued_input(tmp_path, monkeypatch)
    assert list(authority.close_stops) == [sid] and [delay for delay, _ in armed] == [15.0]
    assert _outcomes(authority, sid)['r1'] == ('queued', None)

    await _call(_viewer(authority), 'session.resume', session_id=sid)
    await async_wait_until(lambda: 'queued before the restart' in turn.executed)
    assert authority.close_stops == {}


@pytest.mark.asyncio
async def test_input_queued_before_a_restart_is_cancelled_when_no_window_comes(tmp_path, monkeypatch):
    authority, sid, armed, turn = await _restart_with_queued_input(tmp_path, monkeypatch)
    armed[0][1]()
    await _settled(authority)
    assert _outcomes(authority, sid)['r1'] == ('terminal', 'cancelled')
    assert 'queued before the restart' not in turn.executed and authority.parked_restores == set()


@pytest.mark.asyncio
async def test_session_stop_reaches_local_sessions_only(tmp_path, monkeypatch):
    """A messaging chat's route outlives its conversation: a stop of one must not refuse the next one's
    delegations or reach its processes."""
    from gateway.config import Platform
    from gateway.session import SessionSource
    authority = await _owner(tmp_path, monkeypatch)
    ref = authority.register(SessionSource(platform=Platform.TELEGRAM, chat_id='42', chat_type='dm', user_id='owner'))
    reply = await _viewer(authority).dispatch({'id': 1, 'method': 'session.stop', 'params': {'session_id': ref.session_id}})
    assert reply['error']['message'] == 'unsupported_projection', reply


@pytest.mark.asyncio
async def test_session_stop_is_refused_to_another_user(tmp_path, monkeypatch):
    authority = await _owner(tmp_path, monkeypatch)
    sid = _create(authority, 'tui')
    reply = await _viewer(authority, user='stranger').dispatch(
        {'id': 1, 'method': 'session.stop', 'params': {'session_id': sid}})
    assert reply['error']['message'] == 'permission_denied'


def test_closing_the_window_denies_a_pending_approval(tmp_path):
    """A real turn waits on an approval for a real ``rm -r`` when its CLI window exits: the stop withdraws
    the prompt fail-closed, the command never runs, the model is not called again and the row ends."""
    import json
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[2]
    home, state = tmp_path / 'home', tmp_path / 'state'
    home.mkdir()
    state.mkdir()
    env = {k: os.environ[k] for k in ('PATH', 'LANG', 'TZ') if k in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state), PYTHONPATH=str(repo))
    result = subprocess.run(
        [sys.executable, str(Path(__file__).parent / 'fixtures' / 'session_stop_approval_peer.py')],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=100, check=False)
    assert result.returncode == 0, result.stdout + '\n' + result.stderr
    receipt = json.loads((state / 'receipt.json').read_text())
    assert receipt == {'command_ran': False, 'end_reason': 'cli_close', 'model_requests_after_close': 0}, receipt


@pytest.mark.asyncio
async def test_other_work_arriving_meanwhile_does_not_drain_a_parked_queue(tmp_path, monkeypatch):
    """An automation admitted into a parked session (a process exit, a hook wake) schedules its drain: the
    user's input from before the restart still waits for a window."""
    from gateway.session_contract import SessionRef
    authority, sid, _armed, turn = await _restart_with_queued_input(tmp_path, monkeypatch)
    authority._schedule(SessionRef(authority.profile_id, sid))
    if (drain := authority.sessions[sid].task) is not None:
        await drain
    await _settled(authority)
    assert _outcomes(authority, sid)['r1'] == ('queued', None)
    assert 'queued before the restart' not in turn.executed
