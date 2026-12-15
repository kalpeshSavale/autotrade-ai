"""The Linux server files in deploy/: the sudoers rule, systemd units and scripts.

The sudoers rule is the most important check here: the control panel user may run
ONLY start / stop / restart / status of autotrade-bot.service, with the exact
systemctl path, and nothing else."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from autotrade.ops import bot_control as bc

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
SUDOERS = DEPLOY / "sudoers-autotrade"
UNITS = DEPLOY / "systemd"
EXPECTED_COMMANDS = {
    "/usr/bin/systemctl start --no-block autotrade-bot.service",
    "/usr/bin/systemctl stop --no-block autotrade-bot.service",
    "/usr/bin/systemctl restart --no-block autotrade-bot.service",
    "/usr/bin/systemctl status --no-pager autotrade-bot.service",
}


def sudoers_lines() -> list[str]:
    """Non-comment lines, with "\\" continuation lines joined."""
    text = SUDOERS.read_text(encoding="utf-8").replace("\\\n", " ")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def allowed_commands() -> set[str]:
    lines = sudoers_lines()
    alias = [line for line in lines if line.startswith("Cmnd_Alias")]
    assert len(alias) == 1
    match = re.fullmatch(r"Cmnd_Alias\s+AUTOTRADE_BOT\s*=\s*(.+)", alias[0])
    assert match
    return {re.sub(r"\s+", " ", c.strip()) for c in match.group(1).split(",")}


def test_sudoers_allows_exactly_start_stop_restart_status_of_the_bot() -> None:
    assert allowed_commands() == EXPECTED_COMMANDS


def test_sudoers_has_one_rule_for_the_panel_user_only() -> None:
    lines = sudoers_lines()
    assert len(lines) == 2  # the alias and the one rule; no Defaults, no other users
    assert lines[1] == "autotrade ALL=(root) NOPASSWD: AUTOTRADE_BOT"


def test_sudoers_has_no_wildcards_or_escapes() -> None:
    for command in allowed_commands():
        assert command.startswith("/usr/bin/systemctl ")
        assert not re.search(r"[*?\[\]!]|\bALL\b|sudoedit|\.\.", command), command
        assert command.endswith(" autotrade-bot.service")
    status = [c for c in allowed_commands() if " status " in c]
    assert status and all("--no-pager" in c for c in status)  # a pager could open a root shell


def test_sudoers_matches_what_the_panel_actually_runs(tmp_path) -> None:
    """Every sudo command the bot control sends must be in the rule, word for word."""
    assert {" ".join(c) for c in bc.sudo_commands()} == EXPECTED_COMMANDS
    sent: list[list[str]] = []

    def run(command, **kwargs):
        sent.append(command)
        state = "active" if any(a in command for a in ("stop",)) else "inactive"
        return type("R", (), {"returncode": 0, "stdout": state, "stderr": ""})()

    control = bc.SystemdBotControl(service="autotrade-bot", run=run, log_dir=tmp_path)
    control.start()
    sudo = [c for c in sent if c[:2] == ["sudo", "-n"]]
    assert sudo and all(" ".join(c[2:]) in EXPECTED_COMMANDS for c in sudo)


def unit(name: str) -> str:
    return (UNITS / name).read_text(encoding="utf-8")


def test_units_run_as_autotrade_from_opt_autotrade() -> None:
    for path in UNITS.glob("*.service"):
        text = path.read_text(encoding="utf-8")
        assert "User=autotrade" in text, path.name
        assert "WorkingDirectory=/opt/autotrade\n" in text, path.name
        assert "/opt/autotrade_ai" not in text, path.name


def test_bot_unit_is_paper_trader_with_safe_restarts() -> None:
    text = unit("autotrade-bot.service")
    assert "ExecStart=/opt/autotrade/.venv/bin/python scripts/run_paper_trader.py" in text
    assert "RestartPreventExitStatus=3" in text  # already running / other host active
    assert "NoNewPrivileges=true" in text  # the bot itself can never use sudo
    assert "KillSignal=SIGTERM" in text


def test_timers() -> None:
    assert "OnCalendar=Mon..Fri *-*-* 08:55:00 Asia/Kolkata" in unit("autotrade-bot.timer")
    assert "OnCalendar=*-*-* 08:50:00 Asia/Kolkata" in unit("autotrade-healthcheck.timer")
    assert "scripts/healthcheck.py --telegram" in unit("autotrade-healthcheck.service")


def test_bot_timer_matches_the_laptop_task() -> None:
    task = (ROOT / "scripts" / "register_daily_task.ps1").read_text(encoding="utf-8")
    assert "-At '08:55'" in task and "08:55:00" in unit("autotrade-bot.timer")


def test_panel_listens_on_127_only_behind_tailscale_serve() -> None:
    text = unit("autotrade-panel.service")
    assert "scripts/run_control_panel.py --tailscale-serve" in text
    assert "0.0.0.0" not in text


def test_setup_keeps_chrony_on_ec2() -> None:
    """EC2 images sync time with chrony: installing systemd-timesyncd would remove it and
    'timedatectl set-ntp' fails without timesyncd (which aborted the strict script)."""
    text = script("setup_server.sh")
    chrony = text.index("chrony.service")
    assert chrony < text.index("systemd-timesyncd") and chrony < text.index("timedatectl set-ntp true")


def test_setup_configures_security_updates_without_market_hours_reboots() -> None:
    text = script("setup_server.sh")
    for needed in ("unattended-upgrades", 'Unattended-Upgrade::Automatic-Reboot-Time "20:30"',
                   "apt-daily-upgrade.timer.d", "OnCalendar=*-*-* 19:30", "Persistent=false",
                   "needrestart/conf.d", "override_rc", "qr(^autotrade"):
        assert needed in text, needed


def test_update_tests_run_at_low_priority_and_respect_the_0855_start() -> None:
    text = script("update.sh")
    assert "nice -n 19 ionice -c 3" in text and "10#$HM -ge 850" in text


def script(name: str) -> str:
    return (DEPLOY / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["setup_server.sh", "update.sh"])
def test_shell_scripts_are_strict_and_use_lf(name: str) -> None:
    raw = (DEPLOY / name).read_bytes()
    assert b"\r\n" not in raw, "Linux scripts need LF line endings (.gitattributes)"
    assert "set -euo pipefail" in script(name)


def test_setup_script_steps() -> None:
    text = script("setup_server.sh")
    for needed in ("timedatectl set-timezone Asia/Kolkata", "timedatectl set-ntp true", "WANT_PYTHON=\"3.13\"", "ppa:deadsnakes",
                   "useradd --system", "/opt/autotrade", "-m venv .venv", "requirements.txt",
                   "logs data_cache", "chmod 600", "visudo -cf deploy/sudoers-autotrade",
                   "/etc/sudoers.d/autotrade", "enable --now autotrade-bot.timer autotrade-healthcheck.timer",
                   "enable autotrade-panel.service"):
        assert needed in text, needed
    assert ".env.example .env" not in text  # never creates or fills .env


def test_update_runs_tests_before_switching_and_restarting() -> None:
    text = script("update.sh")
    tests = text.index("-m pytest")
    assert tests < text.index("merge --quiet --ff-only")
    assert tests < text.index('restart "$PANEL"') < text.index('restart "$BOT"')
    assert "The old version keeps running" in text
    # A fresh stop flag would also stop the NEW trader right after the restart.
    assert "touch logs/stop_requested.flag" not in text


def test_no_live_trading_switch_in_deploy_files() -> None:
    for path in DEPLOY.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8").lower()
            assert "execution_mode=live" not in text and "execution_mode: live" not in text, path


def test_readme_covers_the_beginner_steps() -> None:
    text = (DEPLOY / "README.md").read_text(encoding="utf-8")
    for needed in ("ssh ", "scp ", "setup_server.sh", "tailscale up", "Network Access", "SmartAPI",
                   "unregister_daily_task.ps1", "journalctl -u autotrade-bot", "update.sh --to", "static IP"):
        assert needed in text, needed


def test_aws_runbook_matches_the_deploy_files() -> None:
    text = (ROOT / "docs" / "AWS_SETUP.md").read_text(encoding="utf-8")
    for needed in ("icacls", "/inheritance:r", "ssh autotrade-aws", "scp .env autotrade-aws:",
                   "setup_server.sh git@github.com:kalpeshSavale/autotrade-ai.git master",
                   "Deploy keys", "Allow write access", "install -m 600 -o autotrade",
                   "tailscale serve --bg 8501", "com.amazonaws.ap-south-1.ec2-instance-connect",
                   "EC2 Instance Connect", "check_setup.py", "ALL CHECKS PASSED", "healthcheck.py --telegram",
                   "send_alert.py", "Disable-ScheduledTask -TaskName 'AutoTrade AI Paper'",
                   "Enable-ScheduledTask -TaskName 'AutoTrade AI Paper'", "deploy/update.sh",
                   "journalctl -u autotrade-bot", "20:30", "08:50", "08:55"):
        assert needed in text, needed
    assert "--tailscale-serve" in text and "--tailscale-serve" in unit("autotrade-panel.service")
    assert "cat /opt/autotrade/.env" not in text  # never print the secrets


def test_aws_runbook_never_changes_into_the_closed_folder_as_ubuntu() -> None:
    """/opt/autotrade is mode 750: only the autotrade user (or root) can cd into it."""
    text = (ROOT / "docs" / "AWS_SETUP.md").read_text(encoding="utf-8")
    blocks = "\n".join(text.split("```")[1::2])
    for line in blocks.splitlines():
        if "cd /opt/autotrade" in line:
            assert line.startswith("sudo -u autotrade bash -c 'cd /opt/autotrade && "), line
        assert not line.startswith("sudo -u autotrade .venv"), line  # relative path: needs the cd
    assert blocks.count("sudo -u autotrade bash -c 'cd /opt/autotrade && ") == 4
