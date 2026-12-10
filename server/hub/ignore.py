"""Syncthing .stignore matching (spec 3.3, 9/U4 "ignore.Matcher").

Follows Syncthing's own parser (lib/ignore): prefixes "!", "(?i)", "(?d)" in any order; a leading "/" anchors to the
folder root; any other pattern matches at any depth ("p" and "**/p"); every line also matches everything below it
("p/**"), a trailing "/" matches only the contents; "**/" prefix; "//" comments; "#include <file>" relative to the
including file (missing file = error, each file at most once); first match wins; case-insensitive on Windows.
Glob syntax: "*" (no "/"), "**" (anything), "?", "[...]"/"[!...]", "{a,b}". On Windows "\\" is a separator and "|" escapes.

The hub's walker (Matcher.walk) is stricter than Syncthing: it NEVER descends into an ignored directory or a reparse
point (junction/symlink), so it never opens data\\config.json even if a "!" rule could match inside.

Home Cloud v2 (H12.2 cloud drive, proven with the real Syncthing v2.1.7 binary in tests\\u12_st_keep_real.py and
written up in KEEP-MECHANICS.md): each template has a SERVER part and, for "apps" and "files", a PC keep section after
the KEEP_MARKER line:
    <mandatory rules> / #include .stglobalignore / <always-kept "!/" lines> / #include .stkeep / "/*"
read_template(kind, "server") (== "local", the v1 name) is the part above the marker; read_template(kind, "pc") is the
whole file. .stkeep holds one "!/<escaped name>" line per top-level entry the PC keeps (keep_line / parse_keep).
"""
from __future__ import annotations

import os
import re
import stat as _stat
from dataclasses import dataclass
from pathlib import Path

WINDOWS = os.name == "nt"
TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
TEMPLATE_FILES = {"apps": "stignore-apps.txt", "single": "stignore-single.txt", "files": "stignore-files.txt"}
SHARED_TEMPLATE = "stglobalignore.txt"
PARTS = ("local", "server", "pc", "shared")       # "local" = "server" (the v1 name, kept for old join scripts)
KEEP_MARKER = "// ==== Home Cloud keep section"
KEEP_FILE = ".stkeep"
INTERNAL_ROOT = (".stfolder", ".stignore", ".stversions")
# Syncthing/Home Cloud marker files at a folder's top level: never a "keep" candidate, never listed by the cloud API.
MARKERS = (".stfolder", ".stignore", ".stkeep", ".stglobalignore", ".stversions")
# The escape character Syncthing uses in ignore patterns on Windows (verified: tests\\u12_st_keep_real.py).
ESCAPE = "|" if WINDOWS else "\\"
# Characters escaped in a keep line. On Windows only [ ] { } and ! can occur in a file name (and "," is escaped too so
# a name never reads as part of a {a,b} group); escaping a character that needs none is harmless for Syncthing.
_ESCAPE_CHARS = set("[]{}*?!,") | {ESCAPE}
KEEP_NAME_MAX = 255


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
    """The exact bytes of a template: kind apps|single|files; part
    "server" (== "local", the v1 name): the mandatory rules, ending with "#include .stglobalignore" (the server's
                .stignore, and every v1 PC's);
    "pc":       the whole file: the server part plus the keep section (always-kept lines, "#include .stkeep", "/*")
                for "apps" and "files"; "single" folders (one whole app) have no keep section, so pc == server;
    "shared":   the synced .stglobalignore."""
    name = TEMPLATE_FILES.get(kind)
    if name is None or part not in PARTS:
        raise KeyError(f"no ignore template for {kind}/{part}")
    if part == "shared":
        return (TEMPLATES / SHARED_TEMPLATE).read_bytes()
    data = (TEMPLATES / name).read_bytes()
    if part == "pc":
        return data
    i = data.find(b"\n" + KEEP_MARKER.encode("ascii"))
    return data if i < 0 else data[:i + 1]


def has_keep_section(kind: str) -> bool:
    return read_template(kind, "pc") != read_template(kind, "server")


# linked cloud folders with a per-PC keep list and their template kind (H12.1/H12.2)
FOLDER_KINDS = {"apps": "apps", "files": "files"}


def always_kept(kind: str) -> list:
    """Top-level names every PC keeps whatever its .stkeep says: the "!/<name>" lines of the template's keep section
    before "#include .stkeep" (apps: .stglobalignore, SERVER-APPS.md, CLAUDE.md; files: .stglobalignore, .server)."""
    pc = read_template(kind, "pc").decode("utf-8").splitlines()
    out, inside = [], False
    for line in pc:
        s = line.strip()
        if s.startswith(KEEP_MARKER):
            inside = True
            continue
        if not inside:
            continue
        if s.startswith("#include"):
            break
        if s.startswith("!/") and len(s) > 2:
            out.append(unescape_name(s[2:]))
    return out


def mandatory_text(kind: str) -> str:
    """The template's mandatory rules only (no #include, no keep section): what the cloud API applies even when a
    folder's own .stignore is missing or broken."""
    lines = read_template(kind, "server").decode("utf-8").splitlines()
    return "\n".join(x for x in lines if not x.strip().startswith("#include")) + "\n"


def mandatory_matcher(kind: str) -> "Matcher":
    return Matcher.from_text(mandatory_text(kind))


# ---- the keep list (.stkeep) -----------------------------------------------------------------------------------------

def valid_keep_name(name) -> bool:
    """A top-level entry name that may appear in a keep list: one path segment, no control characters, not a marker,
    not "." / "..", no "/" or "\\", at most 255 characters, not only whitespace and not ending in a plain space
    (Windows and Syncthing refuse such names). Review 2026-12-10: a name that starts with a space or ends with another
    space-like character (a no-break space) IS valid: escape_name writes those characters as a one-character class
    ("[ ]"), so Syncthing's trimming of the line cannot change the name (v1 synced such names; they must not stop)."""
    if not isinstance(name, str) or not name or len(name) > KEEP_NAME_MAX:
        return False
    if name in (".", "..") or name.endswith(" ") or not name.strip():
        return False
    if any(ord(c) < 32 or c in "/\\" for c in name):
        return False
    if name.lower() in MARKERS:
        return False
    if WINDOWS and any(c in '<>:"|?*' for c in name):
        return False
    return True


def escape_name(name: str) -> str:
    """A file name as a literal Syncthing pattern (escape character "|" on Windows): "Photos [2024]" ->
    "Photos |[2024|]". Whitespace at the start or the end becomes a one-character class (" x" -> "[ ]x", "x" + NBSP
    -> "x[NBSP]"): Syncthing trims every ignore line, which would otherwise change the name."""
    n = len(name)
    lead = 0
    while lead < n and name[lead].isspace():
        lead += 1
    tail = n
    while tail > lead and name[tail - 1].isspace():
        tail -= 1
    out = []
    for i, c in enumerate(name):
        if i < lead or i >= tail:
            out.append(f"[{c}]")
        else:
            out.append((ESCAPE + c) if c in _ESCAPE_CHARS else c)
    return "".join(out)


def unescape_name(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c == ESCAPE and i + 1 < len(text):
            out.append(text[i + 1])
            i += 2
            continue
        if c == "[" and i + 2 < len(text) and text[i + 2] == "]" and text[i + 1].isspace():
            out.append(text[i + 1])                  # "[ ]": a space-like character written as a class
            i += 3
            continue
        out.append(c)
        i += 1
    return "".join(out)


def keep_line(name: str) -> str:
    """The .stkeep line that keeps top-level entry `name` on a PC: "!/" + escaped name."""
    if not valid_keep_name(name):
        raise ValueError(f"not a valid top-level name for a keep list: {name!r}")
    return "!/" + escape_name(name)


def parse_keep(text: str) -> tuple:
    """(names, other_lines) from the text of a .stkeep file. Names keep their order and are de-duplicated
    case-insensitively (Windows); lines that are not "!/<name>" (comments, blank lines, anything else) are returned in
    `other_lines` so a rewrite can keep them."""
    names, other, seen = [], [], set()
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if line.startswith("!/") and len(line) > 2:
            name = unescape_name(line[2:])
            if valid_keep_name(name):
                key = name.lower() if WINDOWS else name
                if key not in seen:
                    seen.add(key)
                    names.append(name)
                continue
        if line:
            other.append(line)
    return names, other


def render_keep(names, other_lines=()) -> bytes:
    """The bytes of a .stkeep file (UTF-8, no BOM, LF): a header comment, other_lines kept, then one line per name."""
    out = ["// Home Cloud keep list of this computer: what it keeps (downloads and uploads) at the top level of this",
           "// folder. Written by the Home Cloud agent; never synced. Everything not listed stays in the cloud only."]
    out += [x for x in other_lines if not x.startswith("// Home Cloud keep list") and
            not x.startswith("// folder. Written by the Home Cloud agent")]
    seen = set()
    for n in names:
        key = n.lower() if WINDOWS else n
        if key in seen:
            continue
        seen.add(key)
        out.append(keep_line(n))
    return ("\n".join(out) + "\n").encode("utf-8")


def read_keep(folder) -> list | None:
    """The names kept in <folder>\\.stkeep, or None when the file does not exist."""
    p = Path(folder) / KEEP_FILE
    try:
        data = p.read_bytes()
    except FileNotFoundError:
        return None
    return parse_keep(data.decode("utf-8-sig", "replace"))[0]


def write_keep(folder, names, write_bytes=None) -> bool:
    """Rewrite <folder>\\.stkeep with `names` (other lines kept). Returns True when the bytes changed."""
    from .state import write_bytes_atomic
    w = write_bytes or write_bytes_atomic
    p = Path(folder) / KEEP_FILE
    try:
        cur = p.read_bytes()
        other = parse_keep(cur.decode("utf-8-sig", "replace"))[1]
    except FileNotFoundError:
        cur, other = None, []
    data = render_keep(list(names), other)
    if data == cur:
        return False
    w(p, data)
    return True


def keep_candidates(folder, kind: str) -> list:
    """Top-level entries of a PC folder that belong in its keep list when it is first migrated (H12.2) or auto-kept
    (H12.3): every entry except the markers, Syncthing temp files and names the mandatory rules ignore. Sorted."""
    m = mandatory_matcher(kind)
    out = []
    try:
        with os.scandir(folder) as it:
            names = [e.name for e in it]
    except OSError:
        return []
    for n in sorted(names, key=str.lower):
        if not valid_keep_name(n) or Matcher.is_internal(n):
            continue
        if m.match(n).ignored:
            continue
        out.append(n)
    return out


def write_folder_ignores(folder, kind: str, first_lines=(), write_bytes=None, variant: str = "server") -> dict:
    """Pre-create a folder's ignore files (spec 3.3): .stignore is always rewritten from the template (plus optional
    first lines, e.g. "/Reverse Trading"); .stglobalignore is written only when missing (it is synced and may hold the
    owner's extras). variant "server" (default; the hub's own folders) or "pc" (keep section, H12.2): for "pc" a
    missing .stkeep is created FIRST with every top-level entry present now (the migration rule: nothing that is on
    the PC changes), because Syncthing stops a folder whose #include file is missing.
    Returns {"stignore": changed?, "stglobalignore": created?} (+ "stkeep": created? for variant "pc")."""
    from .state import write_bytes_atomic
    if variant not in ("server", "pc"):
        raise ValueError(f"unknown ignore variant {variant!r}")
    w = write_bytes or write_bytes_atomic
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    local = read_template(kind, variant)
    if first_lines:
        local = "".join(f"{x}\n" for x in first_lines).encode("utf-8") + local
    out = {"stignore": False, "stglobalignore": False}
    if variant == "pc":
        out["stkeep"] = False
    g = folder / ".stglobalignore"
    if not g.exists():
        w(g, read_template(kind, "shared"))
        out["stglobalignore"] = True
    if variant == "pc" and has_keep_section(kind) and not (folder / KEEP_FILE).exists():
        w(folder / KEEP_FILE, render_keep(keep_candidates(folder, kind)))
        out["stkeep"] = True
    p = folder / ".stignore"
    try:
        cur = p.read_bytes()
    except OSError:
        cur = None
    if cur != local:
        w(p, local)
        out["stignore"] = True
    return out
