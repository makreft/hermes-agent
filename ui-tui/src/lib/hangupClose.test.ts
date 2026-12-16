import { afterEach, expect, it, vi } from 'vitest'

import { hangUp, HANGUP_SIGNALS, setHangupClose } from './hangupClose.js'

afterEach(() => {
  setHangupClose(async () => undefined)
  vi.useRealTimers()
})

it('the window close button (SIGHUP) and an emulator SIGTERM hang up; SIGINT does not', () => {
  expect([...HANGUP_SIGNALS].sort()).toEqual(['SIGHUP', 'SIGTERM'])
})

it('hanging up runs the registered close', async () => {
  const close = vi.fn(async () => undefined)
  setHangupClose(close)
  await hangUp()
  expect(close).toHaveBeenCalledOnce()
})

it('a close that never answers does not hold the exit past its bound', async () => {
  vi.useFakeTimers()
  setHangupClose(() => new Promise<void>(() => undefined))
  const done = vi.fn()
  void hangUp(1500).then(done)
  await vi.advanceTimersByTimeAsync(1499)
  expect(done).not.toHaveBeenCalled()
  await vi.advanceTimersByTimeAsync(1)
  expect(done).toHaveBeenCalledOnce()
})

it('a failing close still lets the exit go on', async () => {
  setHangupClose(async () => {
    throw new Error('socket gone')
  })
  await expect(hangUp()).resolves.toBeUndefined()
})
