"""No git-tracked file (or new file about to be committed) may contain a secret.

Scans every file `git ls-files` lists (tracked + new, not ignored) for values that
look like real secrets: Telegram bot tokens, MongoDB URIs with a password, private
keys, JWTs, GitHub / AWS tokens, and secret names from .env followed by a
value (an empty value or a placeholder is fine). The real .env is ignored by git and is never opened here.

Test fixtures use obviously fake values (containing "fake", "example", ...) or
are listed in KNOWN_TEST_VALUES below."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SECRET_ENV_NAMES = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET", "MONGODB_URI",
                    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "PANEL_PASSWORD")
PATTERNS = {
    "Telegram bot token": r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",
    "MongoDB URI with password": r"mongodb(?:\+srv)?://[^\s:/@\"'<>]+:[^\s@\"'<>]+@",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "JWT": r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    "GitHub token": r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{40,}",
    "AWS key": r"\bAKIA[0-9A-Z]{16}\b",
    "filled-in secret": r"(?m)^[ \t]*(?:export[ \t]+)?(?:" + "|".join(SECRET_ENV_NAMES) + r")[ \t]*=[ \t]*([^\s#]+)",
}
FAKE_MARKERS = ("fake", "example", "placeholder", "user:password", "user:***", "***", "<", "...", "xxx",
                "changeme", "your_", "your-")
# Exact fake values used by tests (not real credentials).
KNOWN_TEST_VALUES = (
    "mongodb+srv://trader:S3cr3tPass@",
    "mongodb+srv://bot:S3cret%21pw@",
    "eyJhbGciOiJIUzUxMiJ9.eyJzdWIiOiJDMTIzIn0.c2lnbmF0dXJl",  # payload {"sub":"C123"}, signature "signature"
)
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".xlsx", ".parquet", ".pyc"}


def find_secrets(text: str) -> list[tuple[str, str]]:
    hits = []
    for kind, pattern in PATTERNS.items():
        for match in re.finditer(pattern, text):
            value = match.group(0)
            lowered = value.lower()
            if any(marker in lowered for marker in FAKE_MARKERS) or value in KNOWN_TEST_VALUES:
                continue
            hits.append((kind, value[:12] + "..."))  # never print the whole value
    return hits


def repo_files() -> list[Path]:
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [ROOT / name for name in out.split("\0") if name]


def test_scanner_catches_secret_looking_values() -> None:
    # Built at run time, so this file itself contains no secret-looking text.
    samples = [
        "TELEGRAM_BOT_TOKEN=" + "1234567890:" + "A" * 35,
        "url = 'mongodb+srv://" + "alice:Tr0ub4dor" + "@cluster0.abcde.mongodb.net/'",
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        "ANGEL_PIN=" + "4321",
        "  export ANGEL_TOTP_SECRET=" + "K" * 32,
        "token = 'ghp_" + "a1" * 18 + "'",
    ]
    for sample in samples:
        assert find_secrets(sample), sample


def test_scanner_ignores_placeholders() -> None:
    for sample in ("ANGEL_PIN=", "MONGODB_URI=<your Atlas connection string>",
                   "PANEL_PASSWORD=pbkdf2_sha256$...", "mongodb+srv://<user>:<password>@cluster",
                   "ANGEL_API_KEY=   # from smartapi.angelbroking.com"):
        assert not find_secrets(sample), sample


def test_no_tracked_file_contains_a_secret() -> None:
    problems = []
    for path in repo_files():
        if not path.is_file() or path.suffix.lower() in BINARY_SUFFIXES or path.name == ".env":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        problems += [f"{path.relative_to(ROOT)}: {kind} ({start})" for kind, start in find_secrets(text)]
    assert not problems, "Secret-looking values in the repository:\n" + "\n".join(problems)


def test_env_files_are_ignored_by_git() -> None:
    names = {p.relative_to(ROOT).as_posix() for p in repo_files()}
    assert ".env" not in names and "config/settings.json" not in names
    assert "config/panel_login.json" not in names
