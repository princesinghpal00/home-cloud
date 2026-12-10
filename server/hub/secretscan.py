"""Secret scan for files that would flow from a live folder back to the synced workspace (spec 4.7).

A file is held (never copied) when its name is in the mandatory secret list of the ignore templates (spec 3.3
section 2) or its content matches one of the patterns below. Results name the rule that matched, never the value,
so they can be logged and shown safely.
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

PATTERNS = [
    ("oanda-style token", re.compile(rb"[0-9a-f]{32}-[0-9a-f]{32}")),
    ("private key block", re.compile(rb"-----BEGIN")),
    ("bearer token", re.compile(rb"Bearer [A-Za-z0-9._~+/=-]{20,}")),
    ("sk- api key", re.compile(rb"sk-[A-Za-z0-9_-]{20,}")),
    ("slack token", re.compile(rb"xox[abpr]-[A-Za-z0-9-]{10,}")),
    ("aws access key", re.compile(rb"AKIA[0-9A-Z]{16}")),
    ("oauth token field", re.compile(rb'"(access|refresh)_token"\s*:\s*"[^"]{16,}"')),
]

# spec 3.3 "2 secrets by name, any depth" (+ the two allowed examples)
SECRET_NAMES = [".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "*.kdbx", "id_rsa*", "id_ed25519*", "secrets",
                "secrets.json", "credentials.json", "token.json", "tokens.json", "hanko.json"]
ALLOWED_NAMES = {".env.example", ".env.sample"}
MAX_SCAN = 8 * 1024 * 1024


def secret_name(rel: str) -> str:
    """The secret-list rule a path matches by name ("" when none). Any path component counts (a folder named
    `secrets` makes everything in it secret)."""
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p]
    for i, part in enumerate(parts):
        low = part.lower()
        if i == len(parts) - 1 and low in ALLOWED_NAMES:
            return ""
        for pat in SECRET_NAMES:
            if fnmatch.fnmatchcase(low, pat):
                return pat
    return ""


def scan_bytes(data: bytes) -> list:
    """Names of the content rules that match."""
    data = data[:MAX_SCAN]
    return [name for name, rx in PATTERNS if rx.search(data)]


def scan_file(path, rel: str | None = None) -> list:
    """Rules that match a file by name or content. A file that cannot be read counts as held ("unreadable")."""
    hits = []
    n = secret_name(rel if rel is not None else Path(path).name)
    if n:
        hits.append(f"secret file name ({n})")
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_SCAN + 1)
    except OSError:
        return hits + ["unreadable"]
    return hits + scan_bytes(data)


def is_clean(path, rel: str | None = None) -> bool:
    return not scan_file(path, rel)
