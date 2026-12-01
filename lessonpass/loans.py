from __future__ import annotations

from sqlite3 import Row

from . import audit, crypto, desk
from .protocol import conflict, missing
from .sessions import StaffActor
from .storage import Transaction

VIEW = (
    "loan_id", "username", "site", "kind", "starts_at", "ends_at",
    "created_by", "created_at", "ended_at", "end_reason",
)


def view(row: Row) -> dict:
    data = {key: row[key] for key in VIEW}
    data["active"] = row["ended_at"] is None
    return data


def fetch(tx: Transaction, loan_id: str) -> Row:
    row = tx.one("SELECT * FROM staff_loan WHERE loan_id=?", (loan_id,))
    if row is None:
        raise missing("借调资格")
    return row


def create_loan(
    tx: Transaction,
    actor: StaffActor,
    *,
    username: str,
    site: str,
    kind: str,
    starts_at: int,
    ends_at: int,
) -> dict:
    actor.require_owner()
    user = tx.one("SELECT username, enabled FROM staff WHERE username=?", (username,))
    if user is None:
        raise missing("工作人员")
    if not user["enabled"]:
        raise conflict("staff_disabled", "工作人员账号已停用")
    target = tx.one("SELECT code, enabled FROM site WHERE code=?", (site,))
    if target is None:
        raise missing("教学点")
    if not target["enabled"]:
        raise conflict("site_disabled", "教学点暂不可用")
    if starts_at < tx.now:
        raise conflict("loan_window_invalid", "借调开始时间不能早于当前时间")
    if ends_at <= starts_at:
        raise conflict("loan_window_invalid", "借调结束时间必须晚于开始时间")
    overlap = tx.one(
        "SELECT 1 FROM staff_loan WHERE username=? AND site=? AND kind=? AND ended_at IS NULL",
        (username, site, kind),
    )
    if overlap is not None:
        raise conflict("loan_already_active", "该站点与事项已有生效中的借调资格")
    loan_id = crypto.random_id()
    tx.execute(
        "INSERT INTO staff_loan(loan_id, username, site, kind, starts_at, ends_at, "
        "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (loan_id, username, site, kind, starts_at, ends_at, actor.username, tx.now),
    )
    audit.record(
        tx, "staff_loan_created", actor=actor.username, subject=username, site=site,
        detail={"loan_id": loan_id, "kind": kind, "starts_at": starts_at, "ends_at": ends_at},
    )
    return view(fetch(tx, loan_id))


def revoke_permits(tx: Transaction, loan_id: str) -> int:
    """仅立即停止该借调形成且尚未领用的许可，已领用与独立授权不受影响。"""
    rows = tx.rows(
        "SELECT * FROM permit WHERE review_loan_id=? AND state='approved' ORDER BY created_at, permit_id",
        (loan_id,),
    )
    for row in rows:
        desk.transition(tx, row, "cancelled", actor="system", cause="staff_loan_ended")
    return len(rows)


def end_loan(
    tx: Transaction,
    actor: StaffActor,
    *,
    loan_id: str,
    reason: str,
) -> dict:
    actor.require_owner()
    loan = fetch(tx, loan_id)
    if loan["ended_at"] is not None:
        return view(loan)
    tx.execute(
        "UPDATE staff_loan SET ended_at=?, end_reason=? WHERE loan_id=?",
        (tx.now, reason, loan_id),
    )
    cancelled = revoke_permits(tx, loan_id)
    audit.record(
        tx, "staff_loan_ended", actor=actor.username, subject=loan["username"], site=loan["site"],
        detail={"loan_id": loan_id, "kind": loan["kind"], "reason": reason,
                "cancelled_permits": cancelled},
    )
    return view(fetch(tx, loan_id))


def list_loans(
    tx: Transaction,
    actor: StaffActor,
    *,
    after: str,
    limit: int,
    site: str | None,
    username: str | None,
    active: bool | None,
) -> dict:
    actor.require_owner()
    conditions = ["loan_id > ?"]
    parameters: list = [after]
    if site is not None:
        conditions.append("site = ?")
        parameters.append(site)
    if username is not None:
        conditions.append("username = ?")
        parameters.append(username)
    if active is not None:
        if active:
            conditions.append("ended_at IS NULL AND starts_at<=? AND ends_at>?")
            parameters.extend((tx.now, tx.now))
        else:
            conditions.append("(ended_at IS NOT NULL OR starts_at>? OR ends_at<=?)")
            parameters.extend((tx.now, tx.now))
    parameters.append(limit + 1)
    rows = tx.rows(
        "SELECT * FROM staff_loan WHERE " + " AND ".join(conditions)
        + " ORDER BY loan_id LIMIT ?",
        tuple(parameters),
    )
    items = [view(row) for row in rows[:limit]]
    return {"loans": items, "next_after": items[-1]["loan_id"] if len(rows) > limit else None}
