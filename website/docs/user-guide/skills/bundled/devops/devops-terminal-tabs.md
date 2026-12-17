---
title: "Terminal Tabs — Spawn gnome-terminal tabs from a live session, reliably"
sidebar_label: "Terminal Tabs"
description: "Spawn gnome-terminal tabs from a live session, reliably"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Terminal Tabs

Spawn gnome-terminal tabs from a live session, reliably.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/devops/terminal-tabs` |
| Version | `1.0.0` |
| Author | Marco Reft (@makreft) + Hermes Agent |
| License | MIT |
| Platforms | linux |
| Tags | `terminal`, `gnome`, `tabs`, `automation` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Terminal Tabs Skill

Opens a new gnome-terminal tab from inside a running terminal session, so an agent can
launch another session, a monitor, or a helper process next to itself in the same window.
It works around the "Failed to get screen from object path" failure that silently breaks
`gnome-terminal --tab` whenever the inherited `GNOME_TERMINAL_SCREEN` is stale. It does not
manage tmux/screen, other terminal emulators, or existing tabs, and it never kills or
closes anything it did not open.

## When to Use

- An agent or script should open a *second session* in a new tab of the window the user is
  already looking at (multi-role squads, one tab per role).
- `gnome-terminal --tab` prints `# Error creating terminal: Failed to get screen from
  object path /org/gnome/Terminal/screen/...` and no terminal appears.
- A launcher must also work from processes with a stale terminal environment (agents,
  cron, SSH-launched shells), not only from a fresh interactive shell.
- Do not use it for konsole, tmux, or Windows Terminal; their tab APIs differ entirely.

## Prerequisites

- Linux with an X11 GNOME session and `gnome-terminal` (VTE-based) running as the same user.
- `pgrep`, `ps`, `tr`, `sed` from the standard system toolset; `/proc` readable for your
  own processes (default on stock kernels).
- No extra packages, no D-Bus scripting, no GUI toolkit access needed.

## How to Run

All calls go through `scripts/open-tab.sh` (skill-relative path):

```sh
# New tab in the existing window, runs the command, stays open after it exits
scripts/open-tab.sh --title "worker" --workdir /srv/app -- bash -ic 'exec bash'

# Same, but force a separate window (skips screen discovery entirely)
scripts/open-tab.sh --new-window --title "worker" -- bash -c 'make test'

# Detached long-running tab that closes itself when done
scripts/open-tab.sh --title "probe" -- bash -c 'echo hi; sleep 6'
```

The script prints `mode=tab screen=...` or `mode=window` on success and exits non-zero on
bad arguments. It passes the command to gnome-terminal verbatim; quote it as for a shell.

## Quick Reference

| Goal | Call |
|---|---|
| Tab in the window the user sees | `open-tab.sh -- bash -c '...'` |
| Tab with title and workdir | `open-tab.sh --title T --workdir D -- bash -c '...'` |
| Separate window instead | `open-tab.sh --new-window -- bash -c '...'` |

## Procedure

1. **Find the terminal server.** `pgrep -x 'gnome-terminal-'` (fall back to
   `pgrep -f /usr/libexec/gnome-terminal-server`) gives the single server process that owns
   every window and tab.
2. **Harvest a fresh screen from a live tab.** List the server's children with
   `ps --ppid <server> -o pid=`; each live terminal child carries `GNOME_TERMINAL_SCREEN`
   (and usually `GNOME_TERMINAL_SERVICE`) in `/proc/<pid>/environ`. Read them with
   `tr '\0' '\n'` and `sed`. This is the whole trick: the variable is only stale in *your*
   environment, never in the server's live children.
3. **Call the client with the fresh screen.** Run
   `env GNOME_TERMINAL_SCREEN=<fresh> GNOME_TERMINAL_SERVICE=<fresh> gnome-terminal --tab
   ... -- <command>`. Remove any inherited `GNOME_TERMINAL_*` first so a stale value can
   never win.
4. **Fall back to a new window when nothing is live.** With no child carrying a screen
   (all windows closed) or `--new-window` given, call `gnome-terminal` *without* the
   variables; the server then creates a new window. This is exactly what Claude Code's
   Linux deep-link launcher does.

## Pitfalls

- **The client exits 0 even when the tab was not created.** Never gate a retry on
  `gnome-terminal`'s exit code; verify by process tree (`ps -o ppid= -p <pid>` must name
  the terminal server) or by a marker file the tab's command writes.
- **An inherited `GNOME_TERMINAL_SCREEN` overrides everything.** A session opened inside a
  terminal that was later closed keeps the dead screen path, and every `--tab` call fails
  with the same "Failed to get screen" error until the variable is dropped or replaced.
- **Do not introspect the screen object to validate it.** `gdbus introspect` succeeds for
  screens the client will still refuse; the only reliable test is creating the tab.
- **Watch out for self-matches when checking the result.** A `pgrep -f` whose pattern
  matches your own monitoring command (it contains the same words) reports the probe alive
  forever; verify via a PID file or `ps -p <pid>` instead.
- **Other terminals name their environment differently** (`KONSOLE_DBUS_WINDOW`,
  `KITTY_WINDOW_ID`, `TERMINATOR_UUID`); this recipe is gnome-terminal/VTE specific.

## Verification

1. The command inside the new tab runs: its marker file appears or its process exists.
2. The new process is a child of the gnome-terminal server:
   `ps -o comm= -p "$(ps -o ppid= -p <pid>)"` prints `gnome-terminal-`.
3. The script printed `mode=tab` (tab in an existing window) or `mode=window` (fallback),
   and no `# Error creating terminal` line appeared.
4. Pre-existing tabs and windows are untouched; the script owns nothing it did not open.
