"""Closing the last window of a local session stops its work; ``session.stop`` stops it on demand.

Under the gateway a CLI or TUI window is a viewer: closing it used to leave the running turn, its
tools, its background processes and its async hooks running in the owner with nobody watching
(#106742 kept that on purpose for a viewer that comes back). A user who closes a session expects
nothing to run any more, here or on the model server, and an approval the turn raises is shown
nowhere, so the turn would only hang on it. For the creation sources in ``sessions.stop_on_close``
(default ``cli``, ``tui``, ``oneshot``) the owner therefore stops the session when its last window
goes:

- a viewer that closes it (``session.detach {end_reason}``) stops it at once;
- a window that vanishes without closing (a killed terminal, a dropped socket, a TUI whose
  background sessions go with its connection) stops it after ``sessions.stop_on_close_grace_s``
  (default 15 s), unless a viewer attaches meanwhile. The TUI redials with a 300 ms backoff that
  doubles per attempt (``apps/shared/src/reconnect-backoff.ts``): five attempts fit in 9.3 s, so
  15 s lets a reconnect and its resume land, and bounds what a closed session can still do.

A stop interrupts the running turn (its pending approvals and clarify prompts are withdrawn with
it), cancels every queued input, interrupts the session's async delegations, kills the background
processes the session started (``persist_on_release`` ones too: closing the window is an explicit
stop, like ``/stop``; their output is consumed so no completion wakes the session again) and ends
its waiting ``async_rewake`` hooks. Stopped with no viewer, the session also refuses new async
delegations until one attaches, which makes their late results notes, not turns
(gateway/session_completion_notes, where a hook wake into a session nobody watches is a note too).
Ending the row stays the viewer-close path's (gateway/session_viewer_close).
"""
import asyncio
import logging
import sqlite3
from functools import partial

from gateway.session_contract import SessionRef
from gateway.session_history_mount import is_history_mount
from hermes_state_local import local_receipt
from hermes_state_runtime import RuntimeStoreError, list_session_admissions

logger = logging.getLogger(__name__)

# ``kill_process`` source: an explicit stop, so it reaches ``persist_on_release`` processes too.
_KILL_SOURCE = 'session_stop'


def _watched(authority, session_id):
    live = authority.sessions.get(session_id)
    return live is not None and bool(live.subscribers)


def close_stop_grace(authority, session_id):
    """Blocking: the grace before a vanished last window stops *session_id*, or None when its creation
    source is not in ``sessions.stop_on_close`` (or it is not a local session)."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    from gateway.session_viewer_close import _seconds, _section, profile_config
    try:
        source = local_receipt(authority.db, session_id).get('policy', {}).get('source')
    except (RuntimeStoreError, KeyError, TypeError):
        return None  # not a local session
    defaults = DEFAULT_CONFIG['sessions']
    sessions = _section(profile_config(authority), 'sessions')
    sources = sessions.get('stop_on_close', defaults['stop_on_close'])
    if not isinstance(sources, list) or source not in sources:
        return None
    return _seconds(sessions.get('stop_on_close_grace_s'), defaults['stop_on_close_grace_s'])


def _call_later(loop, delay, callback):
    return loop.call_later(delay, callback)


async def arm_vanished_viewer_stop(authority, session_id):
    """The last window of *session_id* vanished without closing it: stop it after the grace."""
    if _watched(authority, session_id):
        return
    grace = await asyncio.to_thread(close_stop_grace, authority, session_id)
    live = authority.sessions.get(session_id)
    if grace is None or live is None or is_history_mount(live) or _watched(authority, session_id):
        return
    from gateway.session_viewer_close import _stopping
    if _stopping(authority):
        return  # a stopping owner takes the turn down itself
    cancel_close_stop(authority, session_id)
    authority.close_stops[session_id] = _call_later(
        asyncio.get_running_loop(), grace, partial(_fire_close_stop, authority, session_id))


async def stop_on_close(authority, session_id, reason):
    """A viewer closed *session_id* and no window is left: stop it now, in the background (the close
    itself does not wait for the processes to go)."""
    if _watched(authority, session_id):
        return
    if await asyncio.to_thread(close_stop_grace, authority, session_id) is None:
        return
    if _watched(authority, session_id):
        return
    cancel_close_stop(authority, session_id)
    from gateway.session_runtime_workers import track_mutation
    # The close ends the session's async delegations itself (close_viewer_session), mid-turn too.
    track_mutation(authority, _logged_stop(authority, session_id, reason, delegations=False))


def cancel_close_stop(authority, session_id):
    """A viewer attached within the grace: the pending stop never fires."""
    handle = authority.close_stops.pop(session_id, None)
    if handle is not None:
        handle.cancel()


def _fire_close_stop(authority, session_id):
    authority.close_stops.pop(session_id, None)
    from gateway.session_viewer_close import _stopping
    if session_id not in authority.sessions or _watched(authority, session_id) or _stopping(authority):
        return
    from gateway.session_runtime_workers import track_mutation
    track_mutation(authority, _logged_stop(authority, session_id, 'viewer_lost'))


async def _logged_stop(authority, session_id, reason, *, delegations=True):
    if _watched(authority, session_id):
        return  # a viewer attached between the close and this task: it keeps the session's work
    try:
        await stop_session(authority, session_id, reason, delegations=delegations)
    except (RuntimeStoreError, sqlite3.Error, OSError):
        logger.warning('Stopping session %s (%s) failed', session_id, reason, exc_info=True)


async def stop_session(authority, session_id, reason, *, delegations=True):
    """Stop everything *session_id* runs: the running turn, its queue, its async delegations, its
    background processes and its waiting ``async_rewake`` hooks. The session stays open. Returns
    what was stopped."""
    live = authority.sessions.get(session_id)
    stopped = {'interrupted': False, 'cancelled': 0, 'processes': 0, 'hooks': 0}
    if live is None or is_history_mount(live):
        return stopped
    unwatched = not _watched(authority, session_id)
    ref = SessionRef(authority.profile_id, session_id)
    from gateway.session_viewer_close import _physical_target
    parents = tuple(dict.fromkeys((session_id, _physical_target(authority, session_id))))
    # The queue first, so the drain claims nothing after the Stop below settles the running turn.
    stopped['cancelled'] = await _cancel_queued(authority, ref)
    stopped['interrupted'] = _interrupt_running(authority, ref)
    if delegations:
        _stop_delegations(authority, session_id, live.route, parents, reason, unwatched)
    stopped['processes'] = await asyncio.to_thread(_kill_processes, live.route, parents)
    from agent.shell_hooks.rewake import cancel_session
    stopped['hooks'] = cancel_session(parents)
    logger.info('Session %s stopped (%s): turn interrupted=%s, %d queued input(s) cancelled, '
                '%d background process(es) and %d async hook(s) ended', session_id, reason,
                stopped['interrupted'], stopped['cancelled'], stopped['processes'], stopped['hooks'])
    return stopped


def _stop_delegations(authority, session_id, route, parents, reason, unwatched):
    from tools.async_delegation import interrupt_for_session, refuse_for_session
    if unwatched:
        refuse_for_session((authority.profile_id, session_id), session_key=route, parent_session_ids=parents)
    for parent in parents:
        interrupt_for_session(session_key=route, parent_session_id=parent, reason=f'session_stop:{reason}')


async def _cancel_queued(authority, ref):
    rows = await asyncio.to_thread(list_session_admissions, authority.db, session_id=ref.session_id)
    cancelled = 0
    for row in rows:
        if row['status'] != 'queued':
            continue
        try:
            await authority.cancel_queued_as_owner(ref, row['admission_id'], authority._receipt(row))
        except RuntimeStoreError as exc:
            if exc.reason != 'stale_generation':
                raise
            continue  # claimed meanwhile: it is the running turn the Stop reaches
        cancelled += 1
    return cancelled


def _interrupt_running(authority, ref):
    handle = authority._handle(ref)
    if handle.execution_state != 'running':
        return False
    from gateway.session_managed_worker import stop_managed
    if not stop_managed(authority, ref, handle.execution_generation):
        authority.interrupt_as_owner(ref, handle.execution_generation)
    return True


def _kill_processes(route, owners):
    """Blocking: kill the running background processes registered under the session's route or
    spawned by one of its turns (``owner_task_id`` is the session id). Returns how many went."""
    from tools.process_registry import process_registry
    running = {}
    queries = ([{'session_key': route}] if route else []) + [{'task_id': owner} for owner in owners if owner]
    for query in queries:
        for process in process_registry.list_sessions(**query):
            if process['status'] == 'running':
                running[process['session_id']] = process
    results = [process_registry.kill_process(pid, source=_KILL_SOURCE, consume_output=True) for pid in running]
    return sum(result.get('status') in {'killed', 'already_exited'} for result in results)
