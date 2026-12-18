# Programme rules (from the FAQs) + checks for data that looks wrong.
import re
from datetime import datetime, timedelta

from .store import IST, Store, parse_date, parse_datetime

# F017 (Sep 2026) is newer than F002 (Aug 2025, said 24h / 2 per month), so use F017.
RESCHEDULE_NOTICE = timedelta(hours=12)
RESCHEDULES_PER_MONTH = 3
# F016: no sessions 30 Dec - 3 Jan
WINTER_BREAK = ((12, 30), (1, 3))


def in_winter_break(start: datetime, duration_min: int = 0) -> bool:
    # checks both start and end, a 23:30 session on the 29th runs into the 30th
    for moment in (start, start + timedelta(minutes=duration_min)):
        d = moment.astimezone(IST).date()
        if (d.month, d.day) >= WINTER_BREAK[0] or (d.month, d.day) <= WINTER_BREAK[1]:
            return True
    return False


def session_end(session: dict) -> datetime:
    return session["start"] + timedelta(minutes=session["duration_min"])


def session_doubt(store: Store, session: dict) -> str | None:
    # Returns a note if we shouldn't trust the stored status (S006, S068), else None.
    if session["status"] != "scheduled":
        return None
    if session["start"] < store.now:
        return ("Start time has passed but the session was never marked completed or cancelled. "
                "Whether it happened is unknown; do not say it is still scheduled. Escalate to the coach if it matters.")
    if in_winter_break(session["start"], session["duration_min"]):
        return ("Falls in the winter break (30 Dec - 3 Jan) when no sessions run (FAQ F016). "
                "Do not confirm this session; escalate to the coach to check it.")
    return None


_STILL_OPEN = re.compile(r"\b(pending|not|yet|incomplete|missed|still)\b", re.IGNORECASE)


def milestone_doubt(store: Store, student_id: str, roadmap_updated, milestone: dict) -> str | None:
    # ST002: roadmap says "Build the first prototype" is done (updated 1 Dec) but
    # log L057 on 18 Dec says it's still pending. Newer log wins -> flag it.
    if milestone.get("status") != "done":
        return None
    updated = parse_date(roadmap_updated)
    title = str(milestone.get("title", "")).lower()
    for log in sorted(store.progress, key=lambda l: l["date"]):
        if (log["student_id"] == student_id and (updated is None or log["date"] > updated)
                and title and title in log["text"].lower() and _STILL_OPEN.search(log["text"])):
            return (f"The roadmap (updated {roadmap_updated}) marks this done, but progress log {log['log_id']} "
                    f"on {log['date'].isoformat()} says: \"{log['text']}\". Status is unconfirmed; ask the coach.")
    return None


def clashes(store: Store, session: dict, new_start: datetime) -> dict | None:
    # overlap with the same student's or the same mentor's other scheduled sessions
    new_end = new_start + timedelta(minutes=session["duration_min"])
    for other in store.sessions.values():
        if other is session or other["status"] != "scheduled":
            continue
        if other["student_id"] != session["student_id"] and other["mentor_id"] != session["mentor_id"]:
            continue
        if other["start"] < new_end and new_start < session_end(other):
            return other
    return None


def reschedules_this_month(store: Store, student_id: str) -> int:
    month = (store.now.year, store.now.month)
    count = 0
    for entry in store.actions("reschedule_session"):
        at = parse_datetime(entry.get("at"))
        if at and entry.get("student_id") == student_id and (at.year, at.month) == month:
            count += 1
    return count
