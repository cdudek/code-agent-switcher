"""The `cas` command: output shapes, exit codes and the install helper."""

import json
import stat

import pytest

from code_agent_switcher import cli
from code_agent_switcher.config import AccountInfo, save_accounts
from code_agent_switcher.core import ClaudeCredentialsExpiredError
from code_agent_switcher.usage_state import UsageState, UsageWindow


def _acct(email, provider="claude", slot="", plan="max", org=""):
    return AccountInfo(
        email=email, subscription_type=plan, org_name=org, active=False,
        keychain_account=email, provider=provider, slot=slot,
    )


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "accounts.json"
    save_accounts([
        _acct("a@x.com"),
        _acct("b@x.com", plan="pro"),
        _acct("dual@x.com", plan="team", org="Acme"),
        _acct("dual@x.com", slot="ORG2", plan="max", org="Me"),
        _acct("c@x.com", provider="codex", plan="plus"),
        _acct("a@x.com", provider="codex", plan="plus"),
    ], path)
    return path


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    calls = {"claude": [], "codex": []}
    live = {"claude": "a@x.com", "codex": "c@x.com"}
    monkeypatch.setattr(cli, "live_active_ref", lambda provider, path: live[provider])
    monkeypatch.setattr(cli, "switch_account", lambda ref, path: calls["claude"].append(ref))
    monkeypatch.setattr(cli, "switch_codex_account", lambda email, path: calls["codex"].append(email))
    monkeypatch.setattr(cli, "running_sessions", lambda: 0)
    monkeypatch.setattr(
        cli, "fetch_account_usage_state",
        lambda account, is_live: UsageState(
            available=True, display="5h 40%",
            windows=(UsageWindow("5h", 40.0, "2h 0m", "2030-01-01T00:00:00Z"),),
        ),
    )
    return calls


def _run(config, capsys, *argv):
    code = cli.main(list(argv), config_path=config)
    out = capsys.readouterr()
    return code, out.out, out.err


class TestList:
    def test_json_shape_and_live_marker(self, config, capsys):
        code, out, _ = _run(config, capsys, "list", "--json")
        data = json.loads(out)
        assert code == 0
        assert set(data) == {"claude", "codex"}
        assert {"ref", "email", "plan", "org", "active"} <= set(data["claude"][0])
        assert [a["ref"] for a in data["claude"] if a["active"]] == ["a@x.com"]
        assert [a["ref"] for a in data["codex"] if a["active"]] == ["c@x.com"]

    def test_second_account_on_an_address_shows_its_ref(self, config, capsys):
        _, out, _ = _run(config, capsys, "list", "--json")
        refs = [a["ref"] for a in json.loads(out)["claude"]]
        assert "dual@x.com#ORG2" in refs and "dual@x.com" in refs

    def test_human_output_marks_active(self, config, capsys):
        _, out, _ = _run(config, capsys, "list")
        assert "* a@x.com" in out and "Codex CLI" in out


class TestStatus:
    def test_json_has_usage_per_account(self, config, capsys):
        code, out, _ = _run(config, capsys, "status", "--json")
        data = json.loads(out)
        assert code == 0
        assert data["claude"]["active"] == "a@x.com"
        usage = data["claude"]["accounts"][0]["usage"]
        assert usage["available"] is True
        assert usage["windows"][0]["used_percent"] == 40.0
        assert usage["headroom_percent"] == 60.0
        assert data["claude"]["suggested_switch"] != "a@x.com"

    def test_provider_filter(self, config, capsys):
        _, out, _ = _run(config, capsys, "status", "--json", "--provider", "codex")
        assert list(json.loads(out)) == ["codex"]

    def test_live_account_is_read_through_the_live_session(self, config, capsys, monkeypatch):
        seen = {}

        def fake(account, is_live):
            seen[account.ref] = is_live
            return UsageState(available=False, display="x")

        monkeypatch.setattr(cli, "fetch_account_usage_state", fake)
        _run(config, capsys, "status", "--provider", "claude")
        assert seen["a@x.com"] is True and seen["b@x.com"] is False


class TestSwitch:
    def test_by_email(self, config, capsys, fakes):
        code, out, _ = _run(config, capsys, "switch", "b@x.com", "--json")
        assert code == 0
        assert fakes["claude"] == ["b@x.com"]
        assert json.loads(out)["switched"] is True

    def test_by_ref(self, config, capsys, fakes):
        code, _, _ = _run(config, capsys, "switch", "dual@x.com#ORG2")
        assert code == 0 and fakes["claude"] == ["dual@x.com#ORG2"]

    def test_ambiguous_email_lists_org_names(self, config, capsys, fakes):
        code, _, err = _run(config, capsys, "switch", "dual@x.com")
        assert code == 2 and fakes["claude"] == []
        assert "Acme" in err and "Me" in err

    def test_by_part_of_org_name(self, config, capsys, fakes):
        code, _, _ = _run(config, capsys, "switch", "acm")
        assert code == 0 and fakes["claude"] == ["dual@x.com"]

    def test_exact_org_name_beats_a_longer_one_containing_it(self, tmp_path, capsys, fakes):
        # "OMR I" is inside "OMR II ..." too; typing it in full must still pick OMR I.
        path = tmp_path / "accounts.json"
        save_accounts([
            _acct("me@x.com", org="OMR I"),
            _acct("me@x.com", slot="O2", org="OMR II - Ramp"),
        ], path)
        code, _, _ = _run(path, capsys, "switch", "omr i")
        assert code == 0 and fakes["claude"] == ["me@x.com"]

    def test_by_plan(self, config, capsys, fakes):
        code, _, _ = _run(config, capsys, "switch", "pro")
        assert code == 0 and fakes["claude"] == ["b@x.com"]

    def test_address_on_both_providers_is_ambiguous_until_provider_given(self, config, capsys, fakes):
        # a@x.com is live on claude, so pick the codex one through --provider.
        code, _, err = _run(config, capsys, "switch", "a@x.com")
        assert code == 2 and "codex" in err and "claude" in err
        code, _, _ = _run(config, capsys, "switch", "a@x.com", "--provider", "codex")
        assert code == 0 and fakes["codex"] == ["a@x.com"]

    def test_unknown_account(self, config, capsys, fakes):
        code, _, err = _run(config, capsys, "switch", "nobody@x.com")
        assert code == 2 and "nobody@x.com" in err

    def test_already_active_is_ok_and_does_nothing(self, config, capsys, fakes):
        code, out, _ = _run(config, capsys, "switch", "c@x.com", "--json")
        assert code == 0 and fakes["codex"] == []
        assert json.loads(out)["already_active"] is True

    def test_expired_session_exits_3(self, config, capsys, monkeypatch):
        def boom(ref, path):
            raise ClaudeCredentialsExpiredError("revoked")
        monkeypatch.setattr(cli, "switch_account", boom)
        code, _, err = _run(config, capsys, "switch", "b@x.com")
        assert code == 3 and "add the account again" in err

    def test_other_failure_exits_1(self, config, capsys, monkeypatch):
        def boom(ref, path):
            raise RuntimeError("Credentials not found")
        monkeypatch.setattr(cli, "switch_account", boom)
        code, _, err = _run(config, capsys, "switch", "b@x.com")
        assert code == 1 and "Credentials not found" in err

    def test_running_sessions_warn_on_stderr_without_prompting(self, config, capsys, monkeypatch, fakes):
        monkeypatch.setattr(cli, "running_sessions", lambda: 2)
        monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("must not read stdin"))
        code, out, err = _run(config, capsys, "switch", "b@x.com", "--json")
        assert code == 0 and fakes["claude"] == ["b@x.com"]
        assert "2 Claude Code sessions" in err
        json.loads(out)  # the warning never pollutes the JSON on stdout

    def test_yes_silences_the_warning(self, config, capsys, monkeypatch):
        monkeypatch.setattr(cli, "running_sessions", lambda: 2)
        _, _, err = _run(config, capsys, "switch", "b@x.com", "--yes")
        assert err == ""


class TestInstallShim:
    def test_writes_wrapper_and_skill(self, tmp_path):
        bundle = tmp_path / "Code Agent Switcher.app"
        shim, skill = cli.install_shim(bundle, tmp_path / "home")
        assert shim == tmp_path / "home" / ".local" / "bin" / "cas"
        assert shim.stat().st_mode & stat.S_IXUSR and oct(shim.stat().st_mode)[-3:] == "755"
        text = shim.read_text()
        assert text.startswith("#!/bin/bash\n")
        assert f"'{bundle}/Contents/MacOS/cas' \"$@\"" in text
        assert skill == tmp_path / "home" / ".claude" / "skills" / "code-agent-switcher" / "SKILL.md"
        assert skill.read_text().startswith("---\nname: code-agent-switcher\n")

    def test_install_is_repeatable(self, tmp_path):
        cli.install_shim(tmp_path / "A.app", tmp_path)
        shim, _ = cli.install_shim(tmp_path / "B.app", tmp_path)
        assert "B.app" in shim.read_text()

    def test_cli_does_not_pull_in_the_gui(self):
        import subprocess
        import sys
        code = ("import code_agent_switcher.cli, sys; "
                "assert 'rumps' not in sys.modules and 'AppKit' not in sys.modules")
        assert subprocess.run([sys.executable, "-c", code]).returncode == 0
