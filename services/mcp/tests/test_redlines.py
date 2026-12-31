from __future__ import annotations

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
_SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache"}
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_URL_RE = re.compile(r"https?://([A-Za-z0-9.\-\[\]:@]+)", re.IGNORECASE)


def _iter_repo_text_files():
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.suffix in (".pyc", ".sqlite3", ".xlsx", ".png", ".jpg", ".jpeg", ".gif", ".webp"):
            continue
        try:
            yield path, path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue


def test_repository_contains_no_callable_phone_literals():
    hits = []
    for path, text in _iter_repo_text_files():
        for match in _PHONE_RE.finditer(text):
            hits.append(f"{path.relative_to(ROOT)}:{match.group(0)}")
    assert hits == []


def test_repository_contains_no_public_domains():
    allowed_hosts = {"localhost", "127.0.0.1", "::1"}
    hits = []
    for path, text in _iter_repo_text_files():
        for host in _URL_RE.findall(text):
            host_only = host.split("@")[-1]
            if host_only.startswith("["):
                if host_only.startswith("[::1]"):
                    continue
                host_only = host_only.strip("[]")
            else:
                host_only = host_only.split(":")[0].lower()
            if "<" in host or ">" in host or "${" in host:
                continue
            if host_only in allowed_hosts or host_only.startswith("127."):
                continue
            if host_only.endswith(".invalid"):
                continue
            hits.append(f"{path.relative_to(ROOT)}:{host}")
    assert hits == []


_CREDENTIAL_RE = re.compile(
    r"BEGIN (?:RSA |EC )?PRIVATE KEY|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|"
    r"sk-[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"
)


def test_repository_contains_no_credential_literals():
    hits = []
    for path, text in _iter_repo_text_files():
        for match in _CREDENTIAL_RE.finditer(text):
            hits.append(f"{path.relative_to(ROOT)}:{match.group(0)[:20]}")
    assert hits == []
