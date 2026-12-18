# The 8 tools + their descriptions for GET /tools + dispatch().
# Responses are always built field by field (never by copying a record), so
# phones/emails/notes can't slip through by accident.
import copy
import math
import re
from dataclasses import dataclass
from typing import Callable

from . import policy
from .access import Caller, accessible_students, identify, require_student
from .errors import ToolError
from .store import Store, iso, norm_id, parse_date, parse_datetime

ERRORS_NOTE = (" Errors: forbidden = this caller may not see or act for that student (do not retry with another id); "
               "not_found = the id does not exist; invalid_request = fix the arguments or the request breaks a rule "
               "(the message says which); needs_clarification = ask the user the question in the message.")


# --- arg helpers
def text_arg(args: dict, key: str, required: bool = True, max_len: int = 2000) -> str | None:
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ToolError("invalid_request", f"{key} is required.")
        return None
    if not isinstance(value, str):
        raise ToolError("invalid_request", f"{key} must be a string.")
    value = value.strip()
    if len(value) > max_len:
        raise ToolError("invalid_request", f"{key} must be at most {max_len} characters.")
    return value


def date_arg(args: dict, key: str):
    value = text_arg(args, key, required=False, max_len=50)
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) or parse_date(value) is None:
        raise ToolError("invalid_request", f"{key} must be a date written YYYY-MM-DD, e.g. 2026-12-01.")
    return parse_date(value)


# --- what we return for a student / session
def student_view(s: dict) -> dict:
    return {k: s[k] for k in ("student_id", "name", "grade", "coach_id", "status")}


def session_view(store: Store, s: dict) -> dict:
    view = {
        "session_id": s["session_id"],
        "student_id": s["student_id"],
        "type": s["type"],
        "mentor_name": s["mentor_name"],
        "start": iso(s["start"]),
        "duration_min": s["duration_min"],
        "status": s["status"],
        "summary": s["summary"],
    }
    doubt = policy.session_doubt(store, s)
    if doubt:
        view.update(status="unconfirmed", recorded_status=s["status"], status_note=doubt)
    return view


# --- read tools
def list_students(store: Store, caller: Caller, args: dict) -> dict:
    students = accessible_students(store, caller)
    name = text_arg(args, "name", required=False, max_len=100)
    if name:
        wanted = " ".join(name.lower().split())
        students = [s for s in students if wanted in s["name"].lower()]
    return {"students": [student_view(s) for s in students]}


def get_roadmap(store: Store, caller: Caller, args: dict) -> dict:
    student = require_student(store, caller, args.get("student_id"))
    sid = student["student_id"]
    roadmap = store.roadmaps.get(sid)
    if roadmap is None:
        raise ToolError("not_found", f"{student['name']} ({sid}) has no roadmap yet. Do not describe one; "
                                     "the coach sets it up after onboarding.")
    roadmap = copy.deepcopy(roadmap)
    roadmap["student_id"] = sid
    for goal in roadmap.get("goals") or []:
        for milestone in goal.get("milestones") or []:
            doubt = policy.milestone_doubt(store, sid, roadmap.get("updated_at"), milestone)
            if doubt:
                milestone.update(status="unconfirmed", recorded_status=milestone["status"], status_note=doubt)
    return roadmap


def list_sessions(store: Store, caller: Caller, args: dict) -> dict:
    sid = require_student(store, caller, args.get("student_id"))["student_id"]
    status = args.get("status") or None
    if status not in (None, "upcoming", "past"):
        raise ToolError("invalid_request", "status must be 'upcoming', 'past', or omitted for all sessions.")
    sessions = [s for s in store.sessions.values() if s["student_id"] == sid]
    if status == "upcoming":
        sessions = [s for s in sessions if s["start"] >= store.now and s["status"] == "scheduled"]
    elif status == "past":
        sessions = [s for s in sessions if s["start"] < store.now]
    sessions.sort(key=lambda s: (s["start"], s["session_id"]))
    return {"sessions": [session_view(store, s) for s in sessions]}


def get_progress(store: Store, caller: Caller, args: dict) -> dict:
    sid = require_student(store, caller, args.get("student_id"))["student_id"]
    start, end = date_arg(args, "from"), date_arg(args, "to")
    if start and end and start > end:
        raise ToolError("invalid_request", "'from' must be on or before 'to'.")
    entries = [p for p in store.progress if p["student_id"] == sid
               and (start is None or p["date"] >= start) and (end is None or p["date"] <= end)]
    entries.sort(key=lambda p: (p["date"], p["log_id"]))
    return {"entries": [{"log_id": p["log_id"], "student_id": sid, "date": p["date"].isoformat(), "text": p["text"]}
                        for p in entries]}


# FAQ search. Simple keyword scoring: rarer words count more, and a hit in the
# question counts double a hit in the answer. Good enough for 24 FAQs.
_STOP = set("""a an the is are am be was were do does did i me my we our you your he she his her it its they their
of to in on at for from by with about and or but if so as how what when where which who why can could should would
will shall may might there this that these those any some get have has had just please tell know want need much
many""".split())
_SYNONYMS = {"move": "reschedule", "postpone": "reschedule", "rebook": "reschedule", "shift": "reschedule",
             "cost": "fee", "price": "fee", "charge": "fee", "pay": "payment", "money": "refund",
             "holiday": "break", "vacation": "break", "christmas": "break", "duration": "long",
             "reach": "contact", "talk": "contact", "brother": "sibling", "sister": "sibling",
             "college": "university", "privacy": "protect", "secure": "protect", "safe": "protect"}
_PHRASES = {"new year": "winter break", "money back": "refund", "how long": "long", "time off": "pause"}
MIN_RELATIVE_SCORE = 0.5  # anything under half the top score was just noise when I tried it


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s", "e"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 and not (suffix == "s" and word.endswith("ss")):
            return word[: -len(suffix)]
    return word


def _terms(text: str) -> set[str]:
    text = " ".join(re.findall(r"[a-z0-9]+", text.lower()))
    for phrase, replacement in _PHRASES.items():
        text = re.sub(rf"\b{phrase}\b", replacement, text)
    words = text.split()
    return {_stem(_SYNONYMS.get(w, w)) for w in words if w not in _STOP}


def search_faqs(store: Store, caller: Caller, args: dict) -> dict:
    query = _terms(text_arg(args, "query", max_len=500))
    # F020/F021 are internal - coaches only
    faqs = [f for f in store.faqs if f.get("audience") == "all" or (caller.role == "coach" and f.get("audience") == "internal")]
    docs = [(f, _terms(f["question"]), _terms(f["answer"])) for f in faqs]
    df = {t: sum(1 for _, q, a in docs if t in q | a) for t in query}
    scored = []
    for f, q, a in docs:
        score = sum((2 if t in q else 1 if t in a else 0) * (1 + math.log(len(docs) / df[t])) for t in query if df[t])
        if score > 0:
            scored.append((-score, f["faq_id"], f))
    scored.sort(key=lambda x: (x[0], x[1]))
    best = -scored[0][0] if scored else 0
    return {"results": [{k: f[k] for k in ("faq_id", "question", "answer", "updated_at")}
                        for neg, _, f in scored[:5] if -neg >= MIN_RELATIVE_SCORE * best]}


# --- actions
def _log(store: Store, caller: Caller, action: str, **fields):
    store.append_action({"action": action, "at": iso(store.now), "caller_id": caller.id, "role": caller.role, **fields})


def reschedule_session(store: Store, caller: Caller, args: dict) -> dict:
    session_id = norm_id(text_arg(args, "session_id", max_len=50))
    raw_new = text_arg(args, "new_datetime", max_len=50)
    session = store.sessions.get(session_id)
    if session is None:
        raise ToolError("not_found", f"No session with id {session_id}. Call list_sessions to find it.")
    student = require_student(store, caller, session["student_id"])
    if args.get("student_id") and norm_id(args["student_id"]) != student["student_id"]:
        raise ToolError("invalid_request", f"Session {session_id} does not belong to student {norm_id(args['student_id'])}.")
    if student["status"] != "active":
        raise ToolError("invalid_request", f"{student['name']}'s programme is {student['status']}; sessions cannot be "
                                           "rescheduled. Escalate to the coach instead.")
    if session["status"] != "scheduled" or session["start"] < store.now:
        state = session["status"] if session["status"] != "scheduled" else "already in the past"
        raise ToolError("invalid_request", f"Session {session_id} is {state} and cannot be rescheduled.")
    if session["start"] - store.now < policy.RESCHEDULE_NOTICE:
        raise ToolError("invalid_request", f"Session {session_id} starts at {iso(session['start'])}, less than 12 hours "
                                           "from now. Rescheduling needs at least 12 hours' notice (FAQ F017). "
                                           "Offer to escalate to the coach instead.")

    if re.fullmatch(r"\s*\d{4}-\d{2}-\d{2}\s*", raw_new):
        raise ToolError("needs_clarification", "new_datetime has a date but no time. Ask the user what time they want.")
    new_start = parse_datetime(raw_new)
    if new_start is None:
        raise ToolError("invalid_request", "new_datetime must be an ISO-8601 date and time with offset, "
                                           "e.g. 2026-12-28T17:30:00+05:30. Times without an offset are read as IST.")
    if new_start - store.now < policy.RESCHEDULE_NOTICE:
        raise ToolError("invalid_request", f"The new time must be at least 12 hours after now ({iso(store.now)}).")
    if new_start == session["start"]:
        raise ToolError("invalid_request", f"Session {session_id} is already at {iso(new_start)}.")
    if policy.in_winter_break(new_start, session["duration_min"]):
        raise ToolError("invalid_request", "No sessions run from 30 December to 3 January (FAQ F016). Choose another time.")
    clash = policy.clashes(store, session, new_start)
    if clash:
        who = "the student" if clash["student_id"] == session["student_id"] else "the mentor"
        raise ToolError("invalid_request", f"That time overlaps another session for {who}. Choose another time.")
    if policy.reschedules_this_month(store, student["student_id"]) >= policy.RESCHEDULES_PER_MONTH:
        raise ToolError("invalid_request", f"{student['name']} has used all {policy.RESCHEDULES_PER_MONTH} reschedules "
                                           "allowed this month (FAQ F017). Offer to escalate to the coach instead.")

    old_start = session["start"]
    session["start"] = new_start
    _log(store, caller, "reschedule_session", session_id=session_id, student_id=student["student_id"],
         old_start=iso(old_start), new_start=iso(new_start))
    return {"session": session_view(store, session)}


def escalate_to_coach(store: Store, caller: Caller, args: dict) -> dict:
    student = require_student(store, caller, args.get("student_id"))
    reason = text_arg(args, "reason", max_len=100)
    summary = text_arg(args, "summary")
    task = {"task_id": f"T-{len(store.actions('escalate_to_coach')) + 1:04d}", "student_id": student["student_id"],
            "coach_id": student["coach_id"], "reason": reason}
    _log(store, caller, "escalate_to_coach", **task, summary=summary)
    return {"task": task}


def log_feedback(store: Store, caller: Caller, args: dict) -> dict:
    student = require_student(store, caller, args.get("student_id"))
    text = text_arg(args, "text")
    feedback = {"feedback_id": f"FB-{len(store.actions('log_feedback')) + 1:04d}", "student_id": student["student_id"]}
    _log(store, caller, "log_feedback", **feedback, text=text)
    return {"feedback": feedback}


# --- tool list for GET /tools
@dataclass(frozen=True)
class Tool:
    fn: Callable[[Store, Caller, dict], dict]
    description: str
    schema: dict


def _schema(properties: dict, required=()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


STUDENT_ID = {"type": "string", "description": "Student id such as ST001, from list_students. Never guess it from a name."}

TOOLS = {
    "list_students": Tool(list_students,
        "List the students the current user may act for: a teen gets themselves, a parent their children, a coach "
        "their assigned students. Call this first to turn a name ('my son', 'Kabir') into a student_id. If several "
        "students match, ask the user which one they mean. An empty list means no student this user can see matches; "
        "say so and do not guess." + ERRORS_NOTE,
        _schema({"name": {"type": "string", "description": "Optional part of the student's name, case-insensitive."}})),
    "get_roadmap": Tool(get_roadmap,
        "Get a student's roadmap: goals, each with milestones (title, status done / in_progress / not_started, "
        "due_date). Use for 'what's left?' or 'how far along is she?'. A milestone with status 'unconfirmed' has "
        "conflicting records: report the status_note, not the recorded_status. not_found means the student has no "
        "roadmap yet." + ERRORS_NOTE,
        _schema({"student_id": STUDENT_ID}, ["student_id"])),
    "list_sessions": Tool(list_sessions,
        "List a student's mentor sessions, earliest first. Times are ISO-8601 in IST (+05:30). status='upcoming' "
        "returns only sessions still scheduled that have not started (use it for 'when is the next session?'); "
        "'past' returns sessions whose start time has passed; omit it for all, including cancelled ones. summary is "
        "the family-facing note (null if none). A session with status 'unconfirmed' has doubtful data: tell the user "
        "what status_note says instead of presenting it as scheduled." + ERRORS_NOTE,
        _schema({"student_id": STUDENT_ID,
                 "status": {"type": "string", "enum": ["upcoming", "past"], "description": "Omit for all sessions."}},
                ["student_id"])),
    "get_progress": Tool(get_progress,
        "Get a student's dated progress entries written by their coach, earliest first. 'from' and 'to' are optional, "
        "inclusive, YYYY-MM-DD. An empty list means nothing was logged in that range; say so rather than inferring "
        "progress." + ERRORS_NOTE,
        _schema({"student_id": STUDENT_ID,
                 "from": {"type": "string", "format": "date", "description": "First day to include, YYYY-MM-DD."},
                 "to": {"type": "string", "format": "date", "description": "Last day to include, YYYY-MM-DD."}},
                ["student_id"])),
    "search_faqs": Tool(search_faqs,
        "Search the programme FAQs (policies on sessions, rescheduling, refunds, payments, breaks, workshops, app, "
        "privacy). Pass the user's question in plain words. Results are best match first and contain only the current "
        "version of each answer; quote the answer and its updated_at. An empty list means the FAQs do not cover it: "
        "say you don't know and offer escalate_to_coach rather than answering from memory." + ERRORS_NOTE,
        _schema({"query": {"type": "string", "description": "The question, e.g. 'how long is a mentor session'."}},
                ["query"])),
    "reschedule_session": Tool(reschedule_session,
        "Move one of the student's scheduled sessions to a new date and time. This changes the family's real "
        "calendar: only call it after the user has clearly confirmed the exact session and new time. Rules enforced: "
        "the session must be scheduled and start at least 12 hours from now; the new time must be at least 12 hours "
        "from now, outside the winter break (30 Dec - 3 Jan), and not overlap the student's or mentor's other "
        "sessions; at most 3 reschedules per student per month. If a rule blocks it, explain the message and offer "
        "escalate_to_coach. Returns the updated session." + ERRORS_NOTE,
        _schema({"session_id": {"type": "string", "description": "Session id such as S005, from list_sessions."},
                 "new_datetime": {"type": "string", "format": "date-time",
                                  "description": "New start, ISO-8601 with offset, e.g. 2026-12-28T17:30:00+05:30. "
                                                 "A time without offset is read as IST. Must include a time."},
                 "student_id": {"type": "string", "description": "Optional; if given it must own the session."}},
                ["session_id", "new_datetime"])),
    "escalate_to_coach": Tool(escalate_to_coach,
        "Create a task for the student's assigned coach. Use it when a human must decide or act: requests no tool "
        "covers (mentor change, pause, refund, fees), a reschedule the rules refuse, unclear or conflicting data, "
        "worries about wellbeing, or when the user asks for a person. Nothing is sent to the family. Returns the "
        "task id to tell the user." + ERRORS_NOTE,
        _schema({"student_id": STUDENT_ID,
                 "reason": {"type": "string", "description": "Short category, e.g. mentor_change, reschedule_request, "
                                                             "billing, wellbeing, data_issue, other."},
                 "summary": {"type": "string", "description": "What the user needs, in a few sentences the coach can "
                                                              "act on without asking again."}},
                ["student_id", "reason", "summary"])),
    "log_feedback": Tool(log_feedback,
        "Record feedback or a complaint from the user about the programme, a session, a mentor or a workshop, for "
        "the given student. Use when the user wants to share an opinion; use escalate_to_coach instead when they "
        "need someone to act. Returns a feedback id." + ERRORS_NOTE,
        _schema({"student_id": STUDENT_ID,
                 "text": {"type": "string", "description": "The feedback in the user's own words."}},
                ["student_id", "text"])),
}


def describe_tools() -> dict:
    return {"tools": [{"name": n, "description": t.description, "input_schema": t.schema} for n, t in TOOLS.items()]}


def dispatch(store: Store, tool_name: str, body) -> dict:
    try:
        tool = TOOLS.get(tool_name)
        if tool is None:
            raise ToolError("not_found", f"Unknown tool '{tool_name}'. GET /tools lists the available tools.")
        if not isinstance(body, dict):
            raise ToolError("invalid_request", "The request body must be a JSON object with caller_id, role and args.")
        caller = identify(store, body.get("caller_id"), body.get("role"))
        args = body.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ToolError("invalid_request", "args must be a JSON object.")
        return {"ok": True, "data": tool.fn(store, caller, args)}
    except ToolError as e:
        return {"ok": False, "error": {"code": e.code, "message": e.message}}
