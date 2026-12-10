"""Syncthing .stignore matching (spec 3.3, 9/U4 "ignore.Matcher").

Follows Syncthing's own parser (lib/ignore): prefixes "!", "(?i)", "(?d)" in any order; a leading "/" anchors to the
folder root; any other pattern matches at any depth ("p" and "**/p"); every line also matches everything below it
("p/**"), a trailing "/" matches only the contents; "**/" prefix; "//" comments; "#include <file>" relative to the
including file (missing file = error, each file at most once); first match wins; case-insensitive on Windows.
Glob syntax: "*" (no "/"), "**" (anything), "?", "[...]"/"[!...]", "{a,b}". On Windows "\\" is a separator and "|" escapes.

The hub's walker (Matcher.walk) is stricter than Syncthing: it NEVER descends into an ignored directory or a reparse
point (junction/symlink), so it never opens data\\config.json even if a "!" rule could match inside.
"""
from __future__ import annotations

import os
import re
import stat as _stat
from dataclasses import dataclass
from pathlib import Path

WINDOWS = os.name == "nt"
TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
TEMPLATE_FILES = {("apps", "local"): "stignore-apps.txt", ("single", "local"): "stignore-single.txt",
                  ("files", "local"): "stignore-files.txt", ("apps", "shared"): "stglobalignore.txt",
                  ("single", "shared"): "stglobalignore.txt", ("files", "shared"): "stglobalignore.txt"}
INTERNAL_ROOT = (".stfolder", ".stignore", ".stversions")


class IgnoreError(Exception):
    pass


@dataclass(frozen=True)
class MatchResult:
    ignored: bool
    deletable: bool = False
    pattern: str | None = None

    def __bool__(self) -> bool:            # truthy when ignored
        return self.ignored


NOT_IGNORED = MatchResult(False)


@dataclass
class _Pattern:
    text: str                 # the glob as compiled (after prefixes)
    line: str                 # the original line
    regex: re.Pattern
    include: bool             # "!" pattern: the path is NOT ignored
    deletable: bool
    fold: bool


def glob_to_regex(glob: str, escape_char: str = "|" if WINDOWS else "\\") -> str:
    """Translate a Syncthing glob (separator "/") into an anchored regex."""
    out = []
    i, n = 0, len(glob)
    depth = 0                 # inside {...}
    while i < n:
        c = glob[i]
        if c == escape_char and i + 1 < n:
            out.append(re.escape(glob[i + 1]))
            i += 2
            continue
        if c == "*":
            if i + 1 < n and glob[i + 1] == "*":
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
            continue
        if c == "?":
            out.append("[^/]")
            i += 1
            continue
        if c == "[":
            j = i + 1
            neg = False
            if j < n and glob[j] in "!^":
                neg = True
                j += 1
            k = j
            if k < n and glob[k] == "]":
                k += 1
            while k < n and glob[k] != "]":
                k += 1
            if k >= n:                          # no closing bracket: literal "["
                out.append(re.escape(c))
                i += 1
                continue
            body = glob[j:k].replace("\\", "\\\\").replace("^", "\\^")
            out.append(f"[{'^/' if neg else ''}{body}]")
            i = k + 1
            continue
        if c == "{":
            depth += 1
            out.append("(?:")
            i += 1
            continue
        if c == "}" and depth:
            depth -= 1
            out.append(")")
            i += 1
            continue
        if c == "," and depth:
            out.append("|")
            i += 1
            continue
        out.append(re.escape(c))
        i += 1
    out.append(")" * depth)
    return "^" + "".join(out) + "$"


class Matcher:
    """Matcher(path_to_.stignore) or Matcher.from_text(text, base_dir)."""

    def __init__(self, local_path=None, *, text: str | None = None, base_dir=None, case_sensitive: bool | None = None):
        self.case_sensitive = (not WINDOWS) if case_sensitive is None else case_sensitive
        self.patterns: list[_Pattern] = []
        self.files: list[str] = []
        self._seen: set = set()
        if local_path is not None:
            p = Path(local_path)
            self.root_dir = p.parent
            self._load_file(p)
        else:
            self.root_dir = Path(base_dir) if base_dir else None
            self._parse(text or "", Path(base_dir) if base_dir else None)

    @classmethod
    def from_text(cls, text: str, base_dir=None, case_sensitive: bool | None = None) -> "Matcher":
        return cls(text=text, base_dir=base_dir, case_sensitive=case_sensitive)

    # ---- parsing ----------------------------------------------------------------------------------------------
    def _load_file(self, p: Path) -> None:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key in self._seen:
            raise IgnoreError(f"{p} is included more than once")
        self._seen.add(key)
        try:
            data = p.read_bytes()
        except FileNotFoundError:
            raise IgnoreError(f"ignore file {p} does not exist") from None
        except OSError as e:
            raise IgnoreError(f"cannot read {p}: {e}") from None
        self.files.append(str(p))
        self._parse(data.decode("utf-8-sig", "replace"), p.parent)

    def _parse(self, text: str, base: Path | None) -> None:
        escape = "|" if WINDOWS else "\\"
        first = True
        for raw in text.splitlines():
            line = raw.strip()
            if first and line.startswith("#escape="):
                escape = line[len("#escape="):][:1] or escape
                first = False
                continue
            first = False
            if not line or line.startswith("//"):
                continue
            if line.startswith("#include"):
                name = line[len("#include"):].strip()
                if not name:
                    raise IgnoreError("#include without a file name")
                if base is None:
                    raise IgnoreError(f"#include {name}: no base folder to resolve it against")
                self._load_file(base / name)
                continue
            if line.endswith("/**"):
                self._add(line, escape, line)
            elif line.endswith("/"):
                self._add(line + "**", escape, line)
            else:
                self._add(line, escape, line)
                self._add(line + "/**", escape, line)

    def _add(self, line: str, escape: str, source: str) -> None:
        original = source               # MatchResult.pattern = the line as written in the ignore file
        include = deletable = fold = False
        seen = set()
        while True:
            if line.startswith("!") and "!" not in seen:
                seen.add("!")
                include = True
                line = line[1:]
            elif line.startswith("(?i)") and "i" not in seen:
                seen.add("i")
                fold = True
                line = line[4:]
            elif line.startswith("(?d)") and "d" not in seen:
                seen.add("d")
                deletable = True
                line = line[4:]
            else:
                break
        if not line:
            raise IgnoreError(f"missing pattern in {original!r}")
        if WINDOWS and escape != "\\":
            line = line.replace("\\", "/")
        fold = fold or not self.case_sensitive
        if fold:
            line = line.lower()
        if line.startswith("/"):
            globs = [line[1:]]
        elif line.startswith("**/"):
            globs = [line, line[3:]]
        else:
            globs = [line, "**/" + line]
        for g in globs:
            try:
                rx = re.compile(glob_to_regex(g, escape), re.DOTALL)
            except re.error as e:
                raise IgnoreError(f"invalid pattern {original!r}: {e}") from None
            self.patterns.append(_Pattern(g, original, rx, include, deletable, fold))

    # ---- matching ---------------------------------------------------------------------------------------------
    @staticmethod
    def normalize(rel: str) -> str:
        rel = str(rel).replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        return rel.strip("/")

    @staticmethod
    def is_internal(rel: str) -> bool:
        rel = Matcher.normalize(rel)
        low = rel.lower() if WINDOWS else rel
        for name in INTERNAL_ROOT:
            if low == name or low.startswith(name + "/"):
                return True
        base = low.rsplit("/", 1)[-1]
        return (base.startswith("~syncthing~") or base.startswith(".syncthing.")) and base.endswith(".tmp")

    def match(self, rel: str) -> MatchResult:
        rel = self.normalize(rel)
        if not rel:
            return NOT_IGNORED
        if self.is_internal(rel):
            return MatchResult(True, False, "(internal)")
        low = rel.lower()
        for p in self.patterns:
            if p.regex.match(low if p.fold else rel):
                if p.include:
                    return MatchResult(False, False, p.line)
                return MatchResult(True, p.deletable, p.line)
        return NOT_IGNORED

    def ignored(self, rel: str) -> bool:
        return self.match(rel).ignored

    def walk(self, root=None, include_dirs: bool = False):
        """Yield relative paths ("/"-separated) of files under root that are not ignored. Never enters an ignored
        directory or a reparse point (junction, symlink)."""
        root = Path(root) if root is not None else self.root_dir
        if root is None:
            raise IgnoreError("walk() needs a root folder")
        stack = [("", root)]
        while stack:
            rel_dir, abs_dir = stack.pop()
            try:
                entries = sorted(os.scandir(abs_dir), key=lambda e: e.name)
            except OSError:
                continue
            for e in entries:
                rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                reparse = (e.is_symlink()
                           or (hasattr(e, "is_junction") and e.is_junction())
                           or (bool(getattr(st, "st_file_attributes", 0) & 0x400) and _stat.S_ISDIR(st.st_mode)))
                is_dir = _stat.S_ISDIR(st.st_mode) or (reparse and e.is_dir(follow_symlinks=False))
                if self.match(rel).ignored:
                    continue
                if is_dir:
                    if reparse:
                        continue
                    if include_dirs:
                        yield rel + "/"
                    stack.append((rel, Path(e.path)))
                elif not e.is_symlink():
                    yield rel


def read_template(kind: str, part: str) -> bytes:
    """The exact bytes of a template: kind apps|single|files, part local|shared."""
    name = TEMPLATE_FILES.get((kind, part))
    if name is None:
        raise KeyError(f"no ignore template for {kind}/{part}")
    return (TEMPLATES / name).read_bytes()


def write_folder_ignores(folder, kind: str, first_lines=(), write_bytes=None) -> dict:
    """Pre-create a folder's ignore files (spec 3.3): .stignore is always rewritten from the template (plus optional
    first lines, e.g. "/Reverse Trading"); .stglobalignore is written only when missing (it is synced and may hold the
    owner's extras). Returns {"stignore": changed?, "stglobalignore": created?}."""
    from .state import write_bytes_atomic
    w = write_bytes or write_bytes_atomic
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    local = read_template(kind, "local")
    if first_lines:
        local = "".join(f"{x}\n" for x in first_lines).encode("utf-8") + local
    out = {"stignore": False, "stglobalignore": False}
    p = folder / ".stignore"
    try:
        cur = p.read_bytes()
    except OSError:
        cur = None
    if cur != local:
        w(p, local)
        out["stignore"] = True
    g = folder / ".stglobalignore"
    if not g.exists():
        w(g, read_template(kind, "shared"))
        out["stglobalignore"] = True
    return out
