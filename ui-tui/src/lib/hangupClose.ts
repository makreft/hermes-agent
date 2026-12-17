/** A lost terminal (its window's close button sends SIGHUP, an emulator SIGTERM) hangs up this view's
 *  sessions before the gateway client goes: each is detached with `tui_hangup`, and the owner stops and
 *  closes a session in `sessions.stop_on_close` at once and treats any other as a dropped socket
 *  (gateway/session_close_stop.py). Bounded, so a dead socket never holds the exit. */

export const HANGUP_SIGNALS: ReadonlySet<NodeJS.Signals> = new Set(['SIGHUP', 'SIGTERM'])

let close: () => Promise<void> = async () => undefined

/** The session lifecycle registers how this view hangs up the sessions it holds. */
export const setHangupClose = (next: () => Promise<void>) => {
  close = next
}

export const hangUp = (timeoutMs = 1500): Promise<void> =>
  Promise.race([
    close().catch(() => undefined),
    new Promise<void>(resolve => {
      setTimeout(resolve, timeoutMs).unref?.()
    })
  ])
