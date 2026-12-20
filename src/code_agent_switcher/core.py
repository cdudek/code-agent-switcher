"""Business logic for account management."""

import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from code_agent_switcher import backups, keychain
from code_agent_switcher.codex_core import CodexCredentialsExpiredError, live_codex_email
from code_agent_switcher.config import (
    find_account,
    ref_email,
    AccountInfo,
    add_account,
    get_active_account,
    load_accounts,
    remove_account,
    set_active_account,
    DEFAULT_CONFIG_PATH,
)

CLAUDE_SERVICE = keychain.CLAUDE_SERVICE
CLAUDE_STATE_FILE = Path.home() / ".claude.json"
CLAUDE_SNAPSHOT_PREFIX = "claude-switcher:"


def snapshot_service(ref: str) -> str:
    """The Keychain item holding one account's saved session.

    Keyed by ref, not by email: one address can hold a team seat and a personal
    plan, and naming both items after the address made the second overwrite the
    first's tokens.
    """
    return f"{CLAUDE_SNAPSHOT_PREFIX}{ref}"

CLAUDE_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_OAUTH_TOKEN_URL = "https://api.anthropic.com/v1/oauth/token"
CLAUDE_SESSION_EXPIRED_MESSAGE = (
    "This saved Claude session ended when the account signed in somewhere else. "
    "Sign in again to restore it."
)


class ClaudeCredentialsExpiredError(RuntimeError):
    """Raised when saved Claude tokens have been revoked or already consumed."""


def is_expired_session(exc: BaseException) -> bool:
    """True when a switch failed because the saved sign-in was revoked.

    Worth its own dialog rather than the generic error alert: nothing is broken,
    the account just needs signing in again, and the user can act on it from here.
    """
    return isinstance(exc, (ClaudeCredentialsExpiredError, CodexCredentialsExpiredError))

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _validate_email(email: str) -> str:
    """Validate email before using it in Keychain service names."""
    if not _EMAIL_RE.match(email) or len(email) > 254:
        raise RuntimeError(f"Invalid email format: {email}")
    return email


def _oauth_section(blob: str | None) -> dict | None:
    """Return the claudeAiOauth object from a credential blob, or None if unreadable.

    Older blobs stored the token fields at the top level, so fall back to the
    whole object when the claudeAiOauth key is absent.
    """
    if not blob:
        return None
    try:
        data = json.loads(blob)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    section = data.get("claudeAiOauth", data)
    return section if isinstance(section, dict) else None


def has_valid_tokens(blob: str | None) -> bool:
    """True if a credential blob carries a usable OAuth token pair.

    Claude Code writes the Keychain entry in stages: for up to a second after
    login the record exists with empty accessToken/refreshToken strings. Saving
    that husk as an account snapshot makes a later switch to it fail with
    "Login expired - Please run /login", because the empty tokens are copied
    verbatim into the live Keychain entry.
    """
    section = _oauth_section(blob)
    if section is None:
        return False
    return bool(section.get("accessToken")) and bool(section.get("refreshToken"))


def _carry_over_mcp_oauth(target_creds: str, live_creds: str | None) -> str:
    """Preserve machine-local MCP OAuth tokens across an account switch.

    The Keychain blob holds two unrelated things: claudeAiOauth (the Claude
    account) and mcpOAuth (tokens for MCP servers such as Vercel or Notion).
    MCP tokens authenticate the machine's user to those third parties and have
    nothing to do with which Claude account is active, so overwriting the blob
    wholesale silently logs every MCP server out. Entries already present in the
    target win, so a snapshot that carries its own MCP tokens keeps them.
    """
    try:
        target = json.loads(target_creds)
        live = json.loads(live_creds) if live_creds else {}
    except (json.JSONDecodeError, TypeError):
        return target_creds
    if not isinstance(target, dict) or not isinstance(live, dict):
        return target_creds
    live_mcp = live.get("mcpOAuth")
    if not isinstance(live_mcp, dict):
        return target_creds
    target_mcp = target.get("mcpOAuth")
    target["mcpOAuth"] = {**live_mcp, **(target_mcp if isinstance(target_mcp, dict) else {})}
    return json.dumps(target)


def _mcp_section(blob: str | None) -> dict:
    """Return the mcpOAuth object from a credential blob, or an empty dict."""
    if not blob:
        return {}
    try:
        data = json.loads(blob)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    mcp = data.get("mcpOAuth")
    return mcp if isinstance(mcp, dict) else {}


def _restore_mcp_oauth(preserved_mcp: dict, ref: str, keychain_account: str) -> None:
    """Put the machine's MCP tokens back after a logout/login cycle wiped them.

    `claude auth logout` plus the Keychain cleanup in add_new_account() delete
    the whole entry, and the blob Claude Code writes on the next login carries
    no mcpOAuth section — so adding an account silently logs every MCP server
    out. Write the preserved tokens into both the live entry and the snapshot
    that was just taken from it.
    """
    if not preserved_mcp:
        return
    live = keychain.read_credentials(CLAUDE_SERVICE)
    if not has_valid_tokens(live):
        return
    merged = _carry_over_mcp_oauth(live, json.dumps({"mcpOAuth": preserved_mcp}))
    keychain.write_credentials(CLAUDE_SERVICE, keychain_account, merged)
    keychain.write_credentials(snapshot_service(ref), keychain_account, merged)


def refresh_claude_credentials(creds: str) -> str | None:
    """Return the blob with a freshly minted token pair, or None on a transient failure.

    Saved credentials rot in a way no local check can see: Anthropic revokes an
    account's token pair when that account authenticates again, so a snapshot can
    carry a shape-valid, not-yet-expired accessToken that the API answers with 401.
    Refreshing at switch time both proves the saved session is still real and keeps
    the snapshot alive, which is the same treatment the Codex path already gets.

    Raises ClaudeCredentialsExpiredError when the server rejects the refresh token
    outright — that snapshot is dead and only a fresh login can replace it.
    """
    section = _oauth_section(creds)
    if not section or not section.get("refreshToken"):
        return None

    body = json.dumps({
        "grant_type": "refresh_token",
        "refresh_token": section["refreshToken"],
        "client_id": CLAUDE_OAUTH_CLIENT_ID,
    }).encode("utf-8")
    req = Request(CLAUDE_OAUTH_TOKEN_URL, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")

    try:
        with urlopen(req, timeout=15) as resp:
            refreshed = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        if exc.code in {400, 401} and (
            "invalid_grant" in text or "not found or invalid" in text
        ):
            raise ClaudeCredentialsExpiredError(CLAUDE_SESSION_EXPIRED_MESSAGE) from exc
        return None
    except (URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None

    if not refreshed.get("access_token"):
        return None

    try:
        blob = json.loads(creds)
    except (json.JSONDecodeError, TypeError):
        return None
    target = blob.get("claudeAiOauth") if isinstance(blob.get("claudeAiOauth"), dict) else blob
    target["accessToken"] = refreshed["access_token"]
    if refreshed.get("refresh_token"):
        target["refreshToken"] = refreshed["refresh_token"]
    if refreshed.get("expires_in"):
        target["expiresAt"] = int(time.time() * 1000) + int(refreshed["expires_in"]) * 1000
    return json.dumps(blob)


def _read_oauth_account() -> dict | None:
    """Read the oauthAccount object from ~/.claude.json."""
    try:
        data = json.loads(CLAUDE_STATE_FILE.read_text(encoding="utf-8"))
        return data.get("oauthAccount")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def live_claude_org() -> str | None:
    """The organisation the live session belongs to, when ~/.claude.json says.

    One address can hold a team seat and a personal plan; the address alone does
    not say which of them is signed in.
    """
    account = _read_oauth_account()
    if not isinstance(account, dict):
        return None
    org = account.get("organizationUuid")
    return org if isinstance(org, str) and org else None


def live_claude_email() -> str | None:
    """The account Claude Code is signed in as right now, per ~/.claude.json.

    The menu used to read `active` out of our own config file. That is a record of
    the last switch we performed, not of who is signed in: a `claude /login` in a
    terminal, or a switch that failed half way, leaves the record pointing at an
    account that is not the one in use. Ask the source instead.
    """
    account = _read_oauth_account()
    if not isinstance(account, dict):
        return None
    email = account.get("emailAddress")
    return email if isinstance(email, str) and email else None


def live_active_ref(provider: str, config_path: Path = DEFAULT_CONFIG_PATH) -> str | None:
    """Which saved account is signed in right now, and repair our record.

    Reading `active` out of the config file made the selected-account marker
    lie whenever anything signed in outside the app, and the click handler
    used the same record to decide "you are already on this one" - so the
    wrong row was marked and the right row did nothing.

    The address alone is not enough to resolve it: a team seat and a
    personal plan can share one, so the organisation decides between them
    when ~/.claude.json records it.
    """
    try:
        if provider == "claude":
            email, org = live_claude_email(), live_claude_org()
        else:
            email, org = live_codex_email(), None
    except Exception:
        return None
    if not email:
        return None

    candidates = [
        a for a in load_accounts(config_path)
        if a.provider == provider and a.email == email
    ]
    match = None
    if org:
        match = next((a for a in candidates if a.org_uuid == org), None)
    if match is None:
        match = next((a for a in candidates if not a.org_uuid), None)
    if match is None and len(candidates) == 1:
        match = candidates[0]
    if match is None:
        return None

    recorded = get_active_account(config_path, provider=provider)
    if (recorded.ref if recorded else None) != match.ref:
        set_active_account(match.ref, config_path, provider=provider)
    return match.ref


def _write_oauth_account(oauth_account: dict) -> None:
    """Write the oauthAccount object into ~/.claude.json (merge, not overwrite)."""
    try:
        data = json.loads(CLAUDE_STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return
    data["oauthAccount"] = oauth_account
    # Claude Code's own state file, not this app's. A copy goes aside first.
    backups.snapshot(CLAUDE_STATE_FILE)
    CLAUDE_STATE_FILE.write_text(json.dumps(data), encoding="utf-8")


_EXTRA_PATHS = [
    Path.home() / ".local" / "bin",
    Path("/usr/local/bin"),
    Path("/opt/homebrew/bin"),
]


def _find_claude() -> str | None:
    """Find the claude binary, checking common install locations beyond PATH."""
    found = shutil.which("claude")
    if found:
        return found
    for d in _EXTRA_PATHS:
        candidate = d / "claude"
        if candidate.is_file():
            return str(candidate)
    return None


def check_claude_cli() -> bool:
    """Check if the claude CLI is available."""
    return _find_claude() is not None


def _claude_cmd() -> str:
    """Return the path to the claude binary, or 'claude' as fallback."""
    return _find_claude() or "claude"


def get_auth_status() -> dict | None:
    """Run `claude auth status --json` and return parsed JSON, or None on failure."""
    result = subprocess.run(
        [_claude_cmd(), "auth", "status", "--json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def run_auth_logout() -> None:
    """Run `claude auth logout`."""
    subprocess.run([_claude_cmd(), "auth", "logout"], capture_output=True, text=True)


def run_auth_login() -> bool:
    """Run `claude auth login`. Returns True if successful (exit code 0)."""
    result = subprocess.run([_claude_cmd(), "auth", "login"])
    return result.returncode == 0


def import_current_account(config_path: Path = DEFAULT_CONFIG_PATH) -> AccountInfo | None:
    """Import the currently logged-in Claude Code account. Returns AccountInfo or None."""
    # Retry keychain read — after login the entry can exist with empty tokens
    creds = None
    for _ in range(5):
        candidate = keychain.read_credentials(CLAUDE_SERVICE)
        if has_valid_tokens(candidate):
            creds = candidate
            break
        time.sleep(1)
    if not creds:
        return None

    acct_attr = keychain.read_account_attribute(CLAUDE_SERVICE) or "unknown"

    status = get_auth_status()
    if status and status.get("email"):
        email = status["email"]
        sub_type = status.get("subscriptionType", "unknown")
        org_name = status.get("orgName", "")
    else:
        try:
            email = json.loads(creds).get("email", "unknown@unknown")
        except (json.JSONDecodeError, AttributeError):
            return None
        sub_type = "unknown"
        org_name = ""

    _validate_email(email)
    oauth_account = _read_oauth_account()

    account = AccountInfo(
        email=email,
        subscription_type=sub_type,
        org_name=org_name,
        active=True,
        keychain_account=acct_attr,
        oauth_account=oauth_account,
        provider="claude",
    )
    # add_account assigns the slot, so the snapshot has to be written after it:
    # a second organisation on the same address gets its own Keychain item
    # rather than writing over the first one's tokens.
    add_account(account, config_path)
    account = find_account(load_accounts(config_path), "claude", account.ref) or account
    keychain.write_credentials(snapshot_service(account.ref), acct_attr, creds)
    set_active_account(account.ref, config_path, provider="claude")
    return account


def switch_account(target_ref: str, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Switch to a different account. Saves current credentials first."""
    active = get_active_account(config_path)

    live_creds = keychain.read_credentials(CLAUDE_SERVICE)

    if active:
        # Never overwrite a good snapshot with a half-written one
        if has_valid_tokens(live_creds):
            keychain.write_credentials(
                snapshot_service(active.ref), active.keychain_account, live_creds
            )
        # Save current oauthAccount state from ~/.claude.json
        current_oauth = _read_oauth_account()
        if current_oauth:
            active.oauth_account = current_oauth
            add_account(active, config_path)

    target_email = ref_email(target_ref)
    _validate_email(target_email)
    target_creds = keychain.read_credentials(snapshot_service(target_ref))
    if not target_creds:
        raise RuntimeError(f"Credentials not found in Keychain for {target_email}")
    if not has_valid_tokens(target_creds):
        raise RuntimeError(
            f"Saved credentials for {target_email} are incomplete — they carry no "
            "access token. Remove the account and add it again."
        )

    accounts = load_accounts(config_path)
    target_account = find_account(accounts, "claude", target_ref)
    if not target_account:
        raise RuntimeError(f"Account {target_email} not found in config")

    # Prove the saved session is still real, and refresh the snapshot while we are
    # here. A transient network failure falls through to the stored tokens.
    refreshed = refresh_claude_credentials(target_creds)
    if refreshed:
        target_creds = refreshed
        keychain.write_credentials(
            snapshot_service(target_ref), target_account.keychain_account, refreshed
        )

    target_creds = _carry_over_mcp_oauth(target_creds, live_creds)
    keychain.write_credentials(CLAUDE_SERVICE, target_account.keychain_account, target_creds)

    # Restore target's oauthAccount into ~/.claude.json
    if target_account.oauth_account:
        _write_oauth_account(target_account.oauth_account)

    set_active_account(target_ref, config_path, provider="claude")


def add_new_account(config_path: Path = DEFAULT_CONFIG_PATH) -> AccountInfo | None:
    """Add a new account via claude auth login. Returns AccountInfo or None if cancelled."""
    active = get_active_account(config_path)
    current_creds = keychain.read_credentials(CLAUDE_SERVICE)
    # The logout + Keychain cleanup below drop the machine's MCP server tokens
    # along with the account; they are not account-specific, so keep them.
    preserved_mcp = _mcp_section(current_creds)
    if active:
        if has_valid_tokens(current_creds):
            keychain.write_credentials(
                snapshot_service(active.ref), active.keychain_account, current_creds
            )

    # Deliberately NOT `claude auth logout`. Logout revokes the outgoing account's
    # tokens server-side, and those are the exact tokens just saved above as that
    # account's snapshot — so adding an account used to kill the previous one's
    # saved session every time. Deleting the Keychain entry achieves the only
    # thing the login actually needs: a clean slate, so that
    # `security find-generic-password -w` returns the freshly-issued token rather
    # than a leftover old one. The account stays signed in on the server, which is
    # the whole point of keeping a snapshot of it.
    while keychain.delete_credentials(CLAUDE_SERVICE):
        pass

    if not run_auth_login():
        if active:
            prev_creds = keychain.read_credentials(snapshot_service(active.ref))
            if has_valid_tokens(prev_creds):
                keychain.write_credentials(CLAUDE_SERVICE, active.keychain_account, prev_creds)
        return None

    try:
        account = import_current_account(config_path)
        if account:
            _restore_mcp_oauth(preserved_mcp, account.ref, account.keychain_account)
        return account
    except Exception:
        # Login succeeded but import failed — restore previous account
        if active:
            prev_creds = keychain.read_credentials(snapshot_service(active.ref))
            if has_valid_tokens(prev_creds):
                keychain.write_credentials(CLAUDE_SERVICE, active.keychain_account, prev_creds)
        return None


def remove_saved_account(ref: str, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Remove a saved account from config and Keychain."""
    keychain.delete_credentials(snapshot_service(ref))
    remove_account(ref, config_path)
