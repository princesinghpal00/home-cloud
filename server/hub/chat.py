"""Chat between the owner, the hub and the Claude doctor (addendum H5, rendered by U6 in the Chat tab).

ctx.chat (class Chat):
  post(sender, kind, text, choices=None, reply_to=None, **meta) -> dict     sender owner|claude|hub,
                                                                            kind info|question|answer|working|fixed|error
  since(seq, limit=200) -> [dict]           messages with seq > seq (oldest first)
  recent(n=20) -> [dict]                    the last n messages
  get(msg_id) -> dict | None
  open_questions() -> int                   questions not answered yet
  answer(msg_id, choice=None, text=None) -> dict   {"question", "answer"}; KeyError unknown id, RuntimeError answered,
                                                    ValueError bad choice/empty
  notifications(now=None) -> [dict]         what the agents pop up (H3 "notify"): every open question, plus claude
                                            "fixed"/"error" messages of the last NOTIFY_RECENT_S seconds

  subscribe(fn)                             fn(msg) for every new message (the owner's answer to a question is a
                                            message with kind "answer" and reply_to = the question id)

Routes: GET /api/chat?since=<seq>, POST /api/chat/send {"text"}, POST /api/chat/answer {"id","choice"|"text"}.
An answer to a question Claude asked starts a follow-up doctor run; an answer to a question the hub posted (a spec
"Needs you" item) does not - the module that posted it acts on the answer through subscribe().
Messages are always plain text (U6 renders them with textContent).

Storage: state\\chat.jsonl, append-only. A message line is the full message; an "answered" update is a line
{"op":"answered","id","at","answer_seq"}. The file is compacted (atomic rewrite of the last KEEP messages, open
questions always kept) when it grows past COMPACT_BYTES.
"""
from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import threading
import time
from pathlib import Path

from . import log as _hublog
from . import state as _state
from .web import HttpError, json_body

SENDERS = ("owner", "claude", "hub")
KINDS = ("info", "question", "answer", "working", "fixed", "error")
TEXT_MAX = 4000
CHOICE_MAX = 60
CHOICES_MAX = 5
KEEP = 1000                       # messages kept in memory / after compaction
COMPACT_BYTES = 2 * 1024 * 1024
SINCE_LIMIT = 200
NOTIFY_RECENT_S = 1800            # claude fixed/error messages are popped up on PCs for 30 min
NOTIFY_TEXT_MAX = 240             # balloon text (Windows shows ~255 chars)
MSG_ID_RE = re.compile(r"^m-[0-9a-f]{6,32}$")

_EXTRA_SECRET_RES = (
    re.compile(r"\b[0-9a-f]{32}-[0-9a-f]{32}\b", re.I),                  # OANDA-style token
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),                                  # API keys (sk-..., sk-ant-...)
)


def clean_text(text, limit: int = TEXT_MAX, scrub: bool = True) -> str:
    """Plain text: control characters (except newline/tab) removed, CRLF -> LF, capped, secrets masked."""
    s = "" if text is None else str(text)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = "".join(ch for ch in s if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127))
    s = s.strip()
    if scrub:
        s = _hublog.mask(s)
        for rx in _EXTRA_SECRET_RES:
            s = rx.sub("[hidden]", s)
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


class Chat:
    def __init__(self, ctx, clock=time.time):
        self.ctx = ctx
        self.clock = clock
        self.log = ctx.logger("chat")
        self.file = Path(ctx.paths.state) / "chat.jsonl"
        self._lock = threading.RLock()
        self._msgs: list = []
        self._by_id: dict = {}
        self._seq = 0
        self._listeners: list = []
        self._load()

    # ---- persistence ----
    def _load(self) -> None:
        msgs, by_id, seq = [], {}, 0
        for rec in _state.read_jsonl(self.file):
            if not isinstance(rec, dict):
                continue
            if rec.get("op") == "answered":
                m = by_id.get(str(rec.get("id")))
                if m is not None:
                    m["answered"] = True
                    m["answered_at"] = rec.get("at")
                    m["answer_seq"] = rec.get("answer_seq")
                continue
            try:
                s = int(rec.get("seq"))
            except (TypeError, ValueError):
                continue
            if not MSG_ID_RE.match(str(rec.get("id") or "")):
                continue
            rec.setdefault("choices", [])
            rec.setdefault("answered", False)
            rec.setdefault("reply_to", None)
            msgs.append(rec)
            by_id[rec["id"]] = rec
            seq = max(seq, s)
        msgs.sort(key=lambda m: m["seq"])
        self._msgs, self._by_id, self._seq = msgs, by_id, seq
        self._trim()

    def _trim(self) -> None:
        if len(self._msgs) <= KEEP:
            return
        cut = len(self._msgs) - KEEP
        keep = [m for m in self._msgs[:cut] if m["kind"] == "question" and not m.get("answered")]
        self._msgs = keep + self._msgs[cut:]
        self._by_id = {m["id"]: m for m in self._msgs}

    def _append(self, rec: dict) -> None:
        try:
            _state.append_jsonl(self.file, rec)
        except OSError as e:
            self.log.warning("could not write %s: %s", self.file, e)
            return
        try:
            if self.file.stat().st_size > COMPACT_BYTES:
                self._compact()
        except OSError:
            pass

    def _compact(self) -> None:
        self._trim()
        text = "".join(json.dumps(m, ensure_ascii=False, separators=(",", ":")) + "\n" for m in self._msgs)
        _state.write_text_atomic(self.file, text)
        self.log.info("chat log compacted to %d messages", len(self._msgs))

    # ---- listeners (the doctor uses this to see that a run posted something) ----
    def subscribe(self, fn) -> None:
        self._listeners.append(fn)

    def _emit(self, msg: dict) -> None:
        for fn in list(self._listeners):
            try:
                fn(msg)
            except Exception:
                self.log.exception("chat listener failed")

    # ---- API ----
    def post(self, sender, kind, text, choices=None, reply_to=None, **meta) -> dict:
        sender = str(sender or "")
        kind = str(kind or "")
        if sender not in SENDERS:
            raise ValueError(f"sender must be one of {', '.join(SENDERS)}")
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        body = clean_text(text, TEXT_MAX, scrub=(sender != "owner"))
        if not body:
            raise ValueError("text is empty")
        ch = []
        if kind == "question":
            for c in (choices or [])[:CHOICES_MAX]:
                c = clean_text(c, CHOICE_MAX)
                if c and c not in ch:
                    ch.append(c)
        elif choices:
            raise ValueError("only a question has choices")
        if reply_to is not None:
            reply_to = str(reply_to)
            if not MSG_ID_RE.match(reply_to):
                raise ValueError("bad reply_to")
        with self._lock:
            self._seq += 1
            msg = {"seq": self._seq, "id": "m-" + _secrets.token_hex(6), "at": round(self.clock(), 3),
                   "from": sender, "kind": kind, "text": body, "choices": ch, "answered": False,
                   "reply_to": reply_to}
            for k in ("issue", "run_id"):
                if meta.get(k):
                    msg[k] = clean_text(meta[k], 200)
            self._msgs.append(msg)
            self._by_id[msg["id"]] = msg
            self._append(msg)
            self._trim()
            out = dict(msg)
        self._emit(out)
        return out

    @staticmethod
    def public(m: dict) -> dict:
        return {"seq": m["seq"], "id": m["id"], "at": m["at"], "from": m["from"], "kind": m["kind"],
                "text": m["text"], "choices": list(m.get("choices") or []), "answered": bool(m.get("answered")),
                "reply_to": m.get("reply_to")}

    def since(self, seq=0, limit: int = SINCE_LIMIT) -> list:
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            seq = 0
        with self._lock:
            out = [self.public(m) for m in self._msgs if m["seq"] > seq]
        return out[-limit:] if limit else out

    def recent(self, n: int = 20) -> list:
        with self._lock:
            return [self.public(m) for m in self._msgs[-n:]]

    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def get(self, msg_id) -> dict | None:
        with self._lock:
            m = self._by_id.get(str(msg_id))
            return dict(m) if m else None

    def open_questions(self) -> int:
        with self._lock:
            return sum(1 for m in self._msgs if m["kind"] == "question" and not m.get("answered"))

    def open_question_list(self) -> list:
        with self._lock:
            return [self.public(m) for m in self._msgs if m["kind"] == "question" and not m.get("answered")]

    def answer(self, msg_id, choice=None, text=None) -> dict:
        with self._lock:
            q = self._by_id.get(str(msg_id or ""))
            if q is None or q["kind"] != "question":
                raise KeyError("no such question")
            if q.get("answered"):
                raise RuntimeError("this question was already answered")
            if choice not in (None, ""):
                choice = clean_text(choice, CHOICE_MAX, scrub=False)
                if q.get("choices") and choice not in q["choices"]:
                    raise ValueError("that is not one of the choices")
                reply = choice
            else:
                reply = clean_text(text, TEXT_MAX, scrub=False)
                if not reply:
                    raise ValueError("choice or text is required")
            a = self.post("owner", "answer", reply, reply_to=q["id"])
            q["answered"] = True
            q["answered_at"] = a["at"]
            q["answer_seq"] = a["seq"]
            self._append({"op": "answered", "id": q["id"], "at": a["at"], "answer_seq": a["seq"]})
            return {"question": self.public(q), "answer": a}

    def resolve_question(self, msg_id, note: str = "") -> bool:
        """Close a question without an owner answer (e.g. the hub's Needs-you item went away)."""
        with self._lock:
            q = self._by_id.get(str(msg_id or ""))
            if q is None or q["kind"] != "question" or q.get("answered"):
                return False
            now = round(self.clock(), 3)
            q["answered"] = True
            q["answered_at"] = now
            self._append({"op": "answered", "id": q["id"], "at": now, "answer_seq": None, "note": note[:200]})
            return True

    # ---- notifications for the agents (H3 reply "notify", H5) ----
    def public_url(self) -> str:
        from .pairing import public_url             # hub.public_url, else http://<asus's MagicDNS name>:8790/
        return public_url(self.ctx) + "#chat"

    def notifications(self, now=None) -> list:
        now = self.clock() if now is None else float(now)
        url = self.public_url()
        out = []
        with self._lock:
            for m in self._msgs:
                if m["kind"] == "question" and not m.get("answered"):
                    title = "Home Cloud needs you"
                elif (((m["from"] == "claude" and m["kind"] in ("fixed", "error"))
                       or (m["from"] == "hub" and m["kind"] == "error"))      # mass delete, blocked/rolled-back update
                      and now - float(m["at"]) <= NOTIFY_RECENT_S):
                    title = "Home Cloud"
                else:
                    continue
                text = m["text"].replace("\n", " ")
                if len(text) > NOTIFY_TEXT_MAX:
                    text = text[: NOTIFY_TEXT_MAX - 1] + "…"
                out.append({"id": m["id"], "title": title, "text": text, "url": url})
        return out

    # ---- routes ----
    def doctor_block(self) -> dict:
        doc = getattr(self.ctx, "doctor", None)
        if doc is None:
            return {"running": False, "issue": "", "since": 0}
        try:
            s = doc.status()
            return {"running": bool(s.get("running")), "issue": str(s.get("issue") or ""),
                    "since": s.get("since") or 0}
        except Exception:
            self.log.exception("doctor.status failed")
            return {"running": False, "issue": "", "since": 0}

    def register(self, web) -> None:
        @web.route("GET", "/api/chat")
        def chat_get(req):
            return 200, {"messages": self.since(req["query"].get("since", 0)), "open_questions": self.open_questions(),
                         "last_seq": self.last_seq(), "doctor": self.doctor_block()}

        @web.route("POST", "/api/chat/send", max_body=64 * 1024)
        def chat_send(req):
            body = json_body(req)
            text = body.get("text")
            if not isinstance(text, str) or not text.strip():
                raise HttpError(400, "text is required")
            if len(text) > TEXT_MAX:
                raise HttpError(413, f"a message can have at most {TEXT_MAX} characters")
            msg = self.post("owner", "info", text)
            started, why = False, "the doctor is not installed"
            doc = getattr(self.ctx, "doctor", None)
            if doc is not None:
                started, why = doc.owner_message(msg)
            return 200, {"ok": True, "seq": msg["seq"], "id": msg["id"], "started": bool(started), "why": why or ""}

        @web.route("POST", "/api/chat/answer", max_body=64 * 1024)
        def chat_answer(req):
            body = json_body(req)
            mid = body.get("id")
            if not isinstance(mid, str) or not mid:
                raise HttpError(400, "id is required")
            choice, text = body.get("choice"), body.get("text")
            if choice is not None and not isinstance(choice, str):
                raise HttpError(400, "choice must be text")
            if text is not None and not isinstance(text, str):
                raise HttpError(400, "text must be text")
            if isinstance(text, str) and len(text) > TEXT_MAX:
                raise HttpError(413, f"an answer can have at most {TEXT_MAX} characters")
            try:
                res = self.answer(mid, choice=choice, text=text)
            except KeyError:
                raise HttpError(404, "no such question")
            except RuntimeError as e:
                raise HttpError(409, str(e))
            started, why = False, "the doctor is not installed"
            doc = getattr(self.ctx, "doctor", None)
            if res["question"]["from"] != "claude":
                # a hub "Needs you" question: the module that asked acts on the answer (chat.subscribe listeners
                # see the owner's answer message with reply_to = the question id); no doctor run is spent on it
                started, why = False, "the hub acts on this answer"
            elif doc is not None:
                started, why = doc.follow_up(res["question"], res["answer"])
            return 200, {"ok": True, "seq": res["answer"]["seq"], "id": res["answer"]["id"],
                         "started": bool(started), "why": why or ""}


def start(ctx):
    ch = Chat(ctx)
    ctx.chat = ch
    if getattr(ctx, "web", None) is not None:
        ch.register(ctx.web)
    return ch
