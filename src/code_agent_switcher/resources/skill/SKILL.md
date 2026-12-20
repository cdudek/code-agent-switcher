---
name: code-agent-switcher
description: Switch between saved Claude Code and Codex CLI accounts and check how much usage each has left. Use when the user says "switch account", "which account", "rate limit", "usage limit", "out of Claude usage", "out of Codex usage", or asks how much usage is left.
---

# Code Agent Switcher

The `cas` command controls the Code Agent Switcher menu bar app. It needs the app installed (menu bar > Install Command Line Tool).

1. Run `cas status --json`. For each provider (`claude`, `codex`) it lists the accounts with `active`, `usage.windows[].used_percent`, `usage.headroom_percent`, and `suggested_switch`, the account with the most room.
2. Ask the user before switching, unless they already asked for it. Name the account you propose and its headroom.
3. Run `cas switch <target>`. The target is the account's `ref` from `cas status --json` (always unique), or for people: an email, part of the org name, or the plan. Add `--provider claude|codex` if it matches on both.

## The switch applies to new sessions

A running Claude Code session keeps the account it started with, so the current session does not change. Its next token refresh can even switch the account back. After switching, tell the user to restart Claude Code or start a new session.

## Exit codes

- `0` done, or the account was already active
- `1` the switch failed (the message says why)
- `2` unknown account, ambiguous address, or bad arguments
- `3` the saved sign-in ended: ask the user to add the account again in the menu bar app

`cas list --json` shows accounts without usage and is instant.
