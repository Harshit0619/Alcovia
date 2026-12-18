# Access rules. Every tool checks access through these functions and nowhere else.
from dataclasses import dataclass

from .errors import ToolError
from .store import Store, norm_id

ROLES = ("teen", "parent", "coach")


@dataclass(frozen=True)
class Caller:
    id: str
    role: str


def identify(store: Store, caller_id, role) -> Caller:
    # The id has to exist for that role, e.g. C01 can't call as a parent.
    if not isinstance(caller_id, str) or not caller_id.strip():
        raise ToolError("invalid_request", "caller_id is required.")
    if not isinstance(role, str) or role.strip().lower() not in ROLES:
        raise ToolError("invalid_request", "role must be one of: teen, parent, coach.")
    caller = Caller(norm_id(caller_id), role.strip().lower())
    known = {"teen": store.students, "parent": store.parents, "coach": store.coaches}[caller.role]
    if caller.id not in known:
        raise ToolError("forbidden", f"{caller.id} is not a known {caller.role} account.")
    return caller


def can_access(store: Store, caller: Caller, student_id: str) -> bool:
    # teen -> self, parent -> own kids, coach -> assigned students.
    # The link has to be in both files (students.json and parents/coaches.json).
    student = store.students.get(student_id)
    if student is None:
        return False
    if caller.role == "teen":
        return caller.id == student_id
    if caller.role == "parent":
        return caller.id in student["parent_ids"] and student_id in store.parents.get(caller.id, set())
    if caller.role == "coach":
        return caller.id == student["coach_id"] and student_id in store.coaches.get(caller.id, set())
    return False


def accessible_students(store: Store, caller: Caller) -> list[dict]:
    return [s for sid, s in sorted(store.students.items()) if can_access(store, caller, sid)]


def require_student(store: Store, caller: Caller, student_id) -> dict:
    if not isinstance(student_id, str) or not student_id.strip():
        raise ToolError("invalid_request", "student_id is required. Call list_students to find it.")
    sid = norm_id(student_id)
    if sid not in store.students:
        raise ToolError("not_found", f"No student with id {sid}. Call list_students for valid ids.")
    if not can_access(store, caller, sid):
        raise ToolError("forbidden", f"This {caller.role} account is not allowed to see or act for student {sid}. "
                                     "Do not retry with a different id; tell the user you cannot help with this student.")
    return store.students[sid]
