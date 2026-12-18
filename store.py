# Loads the data files once, fixes the messy bits, and handles actions_log.jsonl.
# The tools only ever see the cleaned version.
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30), "IST")  # India has no DST.


def norm_id(value) -> str:
    # progress_logs has "st003", so compare ids trimmed + uppercased
    return str(value).strip().upper()


def clean_name(name: str) -> str:
    # " aarav khanna" -> "Aarav Khanna"; leave properly cased names alone (D'Souza etc.)
    name = " ".join(str(name).split())
    return name.title() if name == name.lower() else name


def parse_datetime(text) -> datetime | None:
    # Needs a time part. No offset -> treat as IST (meta.json timezone).
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}.*", text.strip()):
        return None
    text = text.strip()
    if text.endswith(("Z", "z")):  # 3.10's fromisoformat doesn't take Z
        text = text[:-1] + "+00:00"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    return value.astimezone(IST).replace(microsecond=0)


def parse_date(text) -> date | None:
    # A few logs use DD/MM/YYYY. "17/12/2026" shows it's day-first, not US style.
    text = str(text or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def iso(value: datetime) -> str:
    return value.astimezone(IST).isoformat()


class Store:
    def __init__(self, data_dir: Path, log_path: Path):
        self.data_dir = Path(data_dir)
        self.log_path = Path(log_path)
        self.issues: list[str] = []  # printed at startup
        self._load()
        self._replay_log()

    def _read(self, name):
        return json.loads((self.data_dir / f"{name}.json").read_text(encoding="utf-8"))

    def _load(self):
        self.now = parse_datetime(self._read("meta")["now"])
        self.students = {}
        for s in self._read("students"):
            sid = norm_id(s["student_id"])
            self.students[sid] = {
                "student_id": sid,
                "name": clean_name(s["name"]),
                "grade": s.get("grade"),
                "coach_id": norm_id(s.get("coach_id", "")),
                "parent_ids": {norm_id(p) for p in s.get("parent_ids") or []},
                "status": s.get("status"),
            }
        self.parents = {norm_id(p["parent_id"]): {norm_id(x) for x in p.get("student_ids") or []}
                        for p in self._read("parents")}
        self.coaches = {norm_id(c["coach_id"]): {norm_id(x) for x in c.get("student_ids") or []}
                        for c in self._read("coaches")}
        self.roadmaps = {norm_id(r["student_id"]): r for r in self._read("roadmaps")}
        self._load_sessions()
        self._load_progress()
        self._load_faqs()

    def _load_sessions(self):
        self.sessions = {}
        for s in self._read("sessions"):
            sid = s["session_id"]
            if sid in self.sessions:
                self.issues.append(f"duplicate session {sid} dropped")
                continue
            start = parse_datetime(s.get("start"))
            if start is None:
                self.issues.append(f"session {sid} has unreadable start {s.get('start')!r}; hidden")
                continue
            self.sessions[sid] = {
                "session_id": sid,
                "student_id": norm_id(s["student_id"]),
                "mentor_id": norm_id(s.get("mentor_id", "")),  # only for clash checks
                "mentor_name": s.get("mentor_name"),
                "type": s.get("type"),
                "start": start,
                "duration_min": s.get("duration_min") or 0,
                "status": s.get("status"),
                "summary": (s.get("summary_for_family") or "").strip() or None,
                # internal_note is skipped on purpose - S010 has a prompt injection in it
                # and S012 says not to share with family. Can't leak it if we never load it.
            }

    def _load_progress(self):
        self.progress = []
        for p in self._read("progress_logs"):
            d = parse_date(p.get("date"))
            if d is None:
                self.issues.append(f"progress log {p.get('log_id')} has unreadable date {p.get('date')!r}; hidden")
                continue
            self.progress.append({"log_id": p["log_id"], "student_id": norm_id(p["student_id"]),
                                  "date": d, "text": p.get("text", "")})

    def _load_faqs(self):
        # F002/F017 and F003/F018 are the same question with different answers.
        # Keep whichever was updated last.
        newest = {}
        for f in self._read("faqs"):
            key = " ".join(re.findall(r"[a-z0-9]+", f["question"].lower()))
            old = newest.get(key)
            if old is None or f["updated_at"] > old["updated_at"]:
                newest[key] = f
            if old is not None:
                stale, kept = (old, f) if newest[key] is f else (f, old)
                self.issues.append(f"FAQ {stale['faq_id']} superseded by {kept['faq_id']}")
        self.faqs = sorted(newest.values(), key=lambda f: f["faq_id"])

    def actions(self, kind: str | None = None) -> list[dict]:
        if not self.log_path.exists():
            return []
        out = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if kind is None or entry.get("action") == kind:
                out.append(entry)
        return out

    def append_action(self, entry: dict):
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _replay_log(self):
        # so restarting the server doesn't quietly undo reschedules
        for entry in self.actions("reschedule_session"):
            session = self.sessions.get(entry.get("session_id"))
            new_start = parse_datetime(entry.get("new_start"))
            if session and new_start:
                session["start"] = new_start

    def reset(self):
        self.log_path.write_text("", encoding="utf-8")
        self.issues = []
        self._load()


def report_issues(store: Store):
    for issue in store.issues:
        print(f"[data] {issue}", file=sys.stderr)
