"""Command line front end: `cas list | status | switch`.

For people in a terminal and for agents that hit a usage limit. It must never
import rumps, AppKit or app.py: a terminal call stays fast and headless, and the
menu bar app is not running when an agent calls it.

Exit codes: 0 ok, 1 error, 2 usage / not found / ambiguous, 3 the saved sign-in
ended and the account has to be added again in the menu bar app.
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from code_agent_switcher.auto_switch import account_key, choose_auto_switch_target, headroom
from code_agent_switcher.codex_core import switch_codex_account
from code_agent_switcher.config import (
    DEFAULT_CONFIG_PATH,
    AccountInfo,
    load_accounts,
    sort_accounts,
)
from code_agent_switcher.core import is_expired_session, live_active_ref, switch_account
from code_agent_switcher.sessions import running_sessions
from code_agent_switcher.usage import fetch_account_usage_state

PROVIDER_LABELS = {"claude": "Claude Code", "codex": "Codex CLI"}
SKILL_SOURCE = Path(__file__).parent / "resources" / "skill" / "SKILL.md"

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_EXPIRED = 0, 1, 2, 3


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _emit(args, data, text: str) -> None:
    print(json.dumps(data, indent=2) if args.json else text)


def _providers(args) -> tuple[str, ...]:
    return (args.provider,) if getattr(args, "provider", None) else tuple(PROVIDER_LABELS)


def _active_refs(config_path: Path) -> dict[str, str | None]:
    """The live account per provider, falling back to the recorded one."""
    refs = {}
    for provider in PROVIDER_LABELS:
        live = live_active_ref(provider, config_path)
        recorded = next(
            (a.ref for a in load_accounts(config_path) if a.provider == provider and a.active),
            None,
        )
        refs[provider] = live or recorded
    return refs


def _account_json(account: AccountInfo, active: bool) -> dict:
    return {
        "ref": account.ref,
        "email": account.email,
        "plan": account.subscription_type,
        "org": account.org_name,
        "active": active,
    }


def _account_line(account: AccountInfo, active: bool) -> str:
    detail = ", ".join(x for x in (account.subscription_type, account.org_name) if x)
    return f"{'*' if active else ' '} {account.ref}" + (f" ({detail})" if detail else "")


def cmd_list(args, config_path: Path) -> int:
    accounts = sort_accounts(load_accounts(config_path))
    active = _active_refs(config_path)
    data, lines = {}, []
    for provider in _providers(args):
        rows = [a for a in accounts if a.provider == provider]
        data[provider] = [_account_json(a, a.ref == active[provider]) for a in rows]
        if rows:
            lines.append(PROVIDER_LABELS[provider])
            lines += [_account_line(a, a.ref == active[provider]) for a in rows]
    _emit(args, data, "\n".join(lines) or "No accounts saved yet.")
    return EXIT_OK


def cmd_status(args, config_path: Path) -> int:
    accounts = sort_accounts(load_accounts(config_path))
    active = _active_refs(config_path)
    rows = [a for a in accounts if a.provider in _providers(args)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        states = list(pool.map(lambda a: fetch_account_usage_state(a, a.ref == active[a.provider]), rows))
    usage = {account_key(a): s for a, s in zip(rows, states)}

    data, lines = {}, []
    for provider in _providers(args):
        mine = [(a, s) for a, s in zip(rows, states) if a.provider == provider]
        suggested = choose_auto_switch_target(
            provider, rows, active[provider] or "", usage, has_credentials=lambda a: True
        )
        data[provider] = {
            "active": active[provider],
            "suggested_switch": suggested.ref if suggested else None,
            "accounts": [
                {
                    **_account_json(a, a.ref == active[provider]),
                    "usage": {
                        "available": s.available,
                        "reason": s.reason,
                        "headroom_percent": headroom(s),
                        "windows": [
                            {"label": w.label, "used_percent": w.percent,
                             "resets_in": w.resets_in, "resets_at": w.resets_at}
                            for w in s.windows
                        ],
                    },
                }
                for a, s in mine
            ],
        }
        if mine:
            lines.append(PROVIDER_LABELS[provider])
            for a, s in mine:
                note = s.display if s.available else f"{s.display} ({s.reason})" if s.reason else s.display
                lines.append(f"{_account_line(a, a.ref == active[provider])}  {note}")
            if suggested:
                lines.append(f"  most room: {suggested.ref}")
    _emit(args, data, "\n".join(lines) or "No accounts saved yet.")
    return EXIT_OK


def _resolve(accounts: list[AccountInfo], target: str, provider: str | None) -> list[AccountInfo]:
    """Accounts a target names: a ref, an address, a plan, or part of an org name.

    Several accounts often share one address (team seats and a personal plan),
    so the org name ("Ramp", "Reviews") or plan ("max") is what tells them apart.
    The most exact kind of match wins: ref, then address, org name, plan, and
    only then part of an org name.
    """
    pool = [a for a in accounts if provider in (None, a.provider)]
    t = target.strip().lower()
    for matches in (
        # A bare address is also the first account's ref; it must stay ambiguous.
        [a for a in pool if "#" in t and a.ref.lower() == t],
        [a for a in pool if a.email.lower() == t],
        [a for a in pool if (a.org_name or "").lower() == t],
        [a for a in pool if (a.subscription_type or "").lower() == t],
        [a for a in pool if t and t in (a.org_name or "").lower()],
    ):
        if matches:
            return matches
    return []


def cmd_switch(args, config_path: Path) -> int:
    matches = _resolve(load_accounts(config_path), args.target, args.provider)
    if not matches:
        _err(f"No saved account matches {args.target}. Run `cas list` to see them.")
        return EXIT_USAGE
    if len(matches) > 1:
        _err(f"{args.target} matches {len(matches)} accounts. Name one by part of its "
             "org name, its plan, or add --provider:")
        for a in matches:
            _err(f"  {a.provider}: {', '.join(x for x in (a.org_name, a.subscription_type) if x)}"
                 f"  [{a.ref}]")
        return EXIT_USAGE
    account = matches[0]

    result = {"provider": account.provider, "ref": account.ref, "email": account.email}
    if live_active_ref(account.provider, config_path) == account.ref:
        _emit(args, {**result, "switched": False, "already_active": True},
              f"{account.ref} is already the active {PROVIDER_LABELS[account.provider]} account.")
        return EXIT_OK

    sessions = running_sessions() if account.provider == "claude" else 0
    if sessions and not args.yes:
        _err(f"Warning: {sessions} Claude Code session{'s' if sessions != 1 else ''} running. "
             "They keep their old account until restarted, and one refreshing its token "
             "can switch it back.")
    try:
        if account.provider == "claude":
            switch_account(account.ref, config_path)
        else:
            switch_codex_account(account.email, config_path)
    except Exception as exc:
        if is_expired_session(exc):
            _err(f"The saved sign-in for {account.email} has ended. Open Code Agent "
                 "Switcher and add the account again.")
            return EXIT_EXPIRED
        _err(f"Switch failed: {exc}")
        return EXIT_ERROR
    _emit(args, {**result, "switched": True, "already_active": False, "running_sessions": sessions},
          f"Switched {PROVIDER_LABELS[account.provider]} to {account.ref}. "
          "New sessions use it; restart running ones.")
    return EXIT_OK


def install_shim(bundle: Path, home: Path) -> tuple[Path, Path]:
    """Write ~/.local/bin/cas and the agent skill. Returns both paths.

    A wrapper and not a symlink: py2app finds its bundle from the executable's
    own path, which a symlink would hide.
    """
    shim = home / ".local" / "bin" / "cas"
    shim.parent.mkdir(parents=True, exist_ok=True)
    shim.write_text(f'#!/bin/bash\nexec {shlex.quote(str(bundle / "Contents/MacOS/cas"))} "$@"\n',
                    encoding="utf-8")
    shim.chmod(0o755)
    skill = home / ".claude" / "skills" / "code-agent-switcher" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SKILL_SOURCE, skill)
    return shim, skill


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cas", description="Switch Claude Code and Codex CLI accounts.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, help_text, provider=True):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true", help="machine-readable output")
        if provider:
            p.add_argument("--provider", choices=tuple(PROVIDER_LABELS))
        return p

    add("list", "saved accounts, the active one marked")
    add("status", "active account and usage per account")
    switch = add("switch", "switch to an account by email or ref")
    switch.add_argument(
        "target", help="email, part of the org name, plan (e.g. max), or a ref from `cas list`")
    switch.add_argument("--yes", action="store_true", help="skip the running-sessions warning")
    shim = sub.add_parser("install-shim")  # used by install.sh; not for people
    shim.add_argument("bundle", type=Path)
    return parser


def main(argv: list[str] | None = None, config_path: Path = DEFAULT_CONFIG_PATH) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "install-shim":
        shim, skill = install_shim(args.bundle, Path.home())
        print(f"Wrote {shim}\nWrote {skill}")
        return EXIT_OK
    return {"list": cmd_list, "status": cmd_status, "switch": cmd_switch}[args.command](
        args, config_path)


if __name__ == "__main__":
    sys.exit(main())
