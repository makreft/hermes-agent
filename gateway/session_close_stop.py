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
its waiting ``async_rewake`` hooks. The interrupted turn still fires its turn-end events while it winds
down, so the session holds its hooks (none starts until a viewer attaches, it retires or its user starts a
turn), and what that turn started is swept once more when it ends (``after_stopped_turn``). Each step runs
even when an earlier one failed. A gateway restart arms the grace for the restored sessions that have no
window yet. Stopped with no viewer, the session also refuses new async
delegations until one attaches, which makes their late results notes, not turns
(gateway/session_completion_notes, where a hook wake into a session nobody watches is a note too).
Ending the row stays the viewer-close path's (gateway/session_viewer_close).
"""
import asyncio
import contextlib
import inspect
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


# A client whose terminal went (its window's close button, SIGHUP, the emulator's SIGTERM) detaches with one
# of these: it cannot tell a closed window from a dropped SSH link, the owner's config decides.
HANGUP_REASONS = frozenset({'cli_hangup', 'tui_hangup'})


async def hangup_detach(authority, session_id, end_reason, orphaned):
    """``(end_reason, orphaned)`` a detach goes on with. A hangup closes a session in
    ``sessions.stop_on_close`` (so it stops at once, as on exit); any other it only leaves, as a dropped
    socket does (#106742: a lost terminal is a disconnect)."""
    if end_reason not in HANGUP_REASONS:
        return end_reason, orphaned
    if await asyncio.to_thread(close_stop_grace, authority, session_id) is not None:
        return end_reason, orphaned
    return None, True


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


async def arm_startup_close_stops(authority, session_ids):
    """Boot: the restored local sessions have no window yet. Each in ``sessions.stop_on_close`` stops
    after the grace, as after a vanished window, unless a viewer attaches first."""
    for session_id in session_ids:
        await arm_vanished_viewer_stop(authority, session_id)


def schedule_restored(authority, ref):
    """Boot: a restored session has queued input. One in ``sessions.stop_on_close`` has no window yet, so
    its input waits for one (``drain_parked_restore``) instead of running unwatched; the grace stop
    (``arm_startup_close_stops``) cancels it if none comes. Blocking (profile config)."""
    if close_stop_grace(authority, ref.session_id) is None:
        authority._schedule(ref)
        return
    authority.parked_restores.add(ref.session_id)


def drain_parked_restore(authority, ref):
    """A viewer attached: input parked at boot runs now."""
    if ref.session_id in authority.parked_restores:
        authority.parked_restores.discard(ref.session_id)
        authority._schedule(ref)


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
    background processes and its waiting ``async_rewake`` hooks. The session stays open. Every step
    runs even when an earlier one failed; ``failed`` names the steps that did not complete."""
    live = authority.sessions.get(session_id)
    stopped = {'interrupted': False, 'cancelled': 0, 'processes': 0, 'hooks': 0, 'failed': []}
    if live is None or is_history_mount(live):
        return stopped
    ref = SessionRef(authority.profile_id, session_id)
    authority.parked_restores.discard(session_id)  # its queue is cancelled below, nothing to drain later
    from gateway.session_viewer_close import _physical_target
    parents = tuple(dict.fromkeys((session_id, _physical_target(authority, session_id))))
    # The hooks first: from here on, none the winding-down turn fires starts.
    stopped['hooks'] = _end_hooks(parents)
    # The queue next, so the drain claims nothing after the Stop below settles the running turn.
    stopped['cancelled'] = await _step(stopped, 'queue', partial(_cancel_queued, authority, ref), 0)
    stopped['interrupted'] = await _step(stopped, 'turn', partial(_interrupt_running, authority, ref), False)
    if delegations:
        await _step(stopped, 'delegations', partial(_stop_delegations, authority, session_id, parents, reason), 0)
    stopped['processes'] = await _step(stopped, 'processes', partial(_kill_processes, authority, ref), 0)
    logger.info('Session %s stopped (%s): turn interrupted=%s, %d queued input(s) cancelled, '
                '%d background process(es) and %d async hook(s) ended, failed steps: %s', session_id, reason,
                stopped['interrupted'], stopped['cancelled'], stopped['processes'], stopped['hooks'],
                ', '.join(stopped['failed']) or 'none')
    return stopped


async def _step(stopped, name, call, default):
    try:
        result = call()
        return await result if inspect.isawaitable(result) else result
    except (RuntimeStoreError, sqlite3.Error, OSError):
        logger.warning('Stopping a session: step %s failed', name, exc_info=True)
        stopped['failed'].append(name)
        return default


@contextlib.asynccontextmanager
async def sweep_after_stopped_turn(authority, ref, row):
    """Around one turn of the drain: when it is the turn a stop interrupted, end what it still started
    between the stop and its end (a background process, an ``async_rewake`` hook its turn-end event
    fired) once it ends, also when it raised, before the next input runs."""
    try:
        yield
    finally:
        await _after_stopped_turn(authority, ref, row)


async def _after_stopped_turn(authority, ref, row):
    if authority.stopped_turns.get(ref.session_id) != row.get('generation'):
        return
    del authority.stopped_turns[ref.session_id]
    from gateway.session_viewer_close import _physical_target
    stopped = {'failed': []}
    killed = await _step(stopped, 'processes', partial(_kill_processes, authority, ref), 0)
    hooks = _end_hooks(tuple(dict.fromkeys((ref.session_id, _physical_target(authority, ref.session_id)))))
    if killed or hooks or stopped['failed']:
        logger.info('Session %s: the stopped turn left %d background process(es) and %d async hook(s), '
                    'ended now', ref.session_id, killed, hooks)


def _end_hooks(parents):
    """End the session's waiting hooks and hold it: none starts again (its interrupted turn still fires
    its turn-end events) until a viewer attaches, it retires, or its user starts a turn."""
    from agent.shell_hooks.rewake import cancel_session
    return cancel_session(parents, hold=True)


def release_stop_holds(authority, session_id):
    """A viewer attached or the session retired: its hooks may start again."""
    from agent.shell_hooks.rewake import release_session
    from gateway.session_viewer_close import _physical_target
    release_session((session_id, _physical_target(authority, session_id)))


def _stop_delegations(authority, session_id, parents, reason):
    from tools.async_delegation import interrupt_for_session, refuse_for_session
    route = authority.sessions[session_id].route
    if not _watched(authority, session_id):  # read here, with no await before the refusal
        refuse_for_session((authority.profile_id, session_id), session_key=route, parent_session_ids=parents)
    return sum(interrupt_for_session(session_key=route, parent_session_id=parent, reason=f'session_stop:{reason}')
               for parent in parents)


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
    authority.stopped_turns[ref.session_id] = handle.execution_generation
    return True


async def _kill_processes(authority, ref):
    """Kill the background processes the session owns, by the ``/stop`` rule (its route AND an owner
    among the session, its agent and its subagents: a reused route lends nothing), the ones whose scope
    still has to be stopped included. Raises ``OSError`` when one survived."""
    from gateway.session_ancillary import owned_process_targets
    try:
        registry, targets = owned_process_targets(authority, ref,
                                                  select=lambda p: not p.exited or p._scope_stop_pending)
    except RuntimeStoreError as exc:
        if exc.reason != 'stale_generation':
            raise
        return 0  # the route serves a newer conversation now: none of its processes are this session's
    if not targets:
        return 0

    def kill():
        results = [registry.kill_process(pid, source=_KILL_SOURCE, consume_output=True) for pid in targets]
        return [r.get('status') in {'killed', 'already_exited'} and 'scope_stop_failed' not in r for r in results]
    outcomes = await asyncio.to_thread(kill)
    if not all(outcomes):
        raise OSError(f'{outcomes.count(False)} of {len(outcomes)} background process(es) survived the stop')
    return len(outcomes)
