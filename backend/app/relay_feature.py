"""接力检录：检录资格回执、棒次状态机、发令台棒次表与实跑人核对。

规则要点：
- 接力最多四个有效棒次，同一运动员不能同时占用两个棒次；
- 替补必须来自当前代表队已审核的本赛项名单；
- 只重排仍未交棒的检录席位，已核验的位置保留原运动员可找回；
- 交棒前每棒有一次改报机会，交棒后按起跑时的名单核对实跑人；
- 迟到回执不能把已起跑的棒次换人，所有办理结果留痕可追溯。

棒次状态机：待检录 → 已检录 → 已锁定 → 已起跑 → 已交棒。
回执状态机：候场条 → 已确认 / 已替换 / 已作废 / 被扣留 / 已拒绝。
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app import relay_policy
from app.store import store

router = APIRouter(prefix="/api/relay", tags=["接力检录"])

# 棒次状态
LEG_PENDING = "待检录"
LEG_CHECKED = "已检录"
LEG_LOCKED = "已锁定"
LEG_RUNNING = "已起跑"
LEG_EXCHANGED = "已交棒"

# 回执状态
RC_WAITING = "候场条"
RC_CONFIRMED = "已确认"
RC_REPLACED = "已替换"
RC_VOIDED = "已作废"
RC_HELD = "被扣留"
RC_REJECTED = "已拒绝"

SESSION_OPEN = "开放"
SESSION_CLOSED = "已完结"

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, team TEXT NOT NULL,"
    " match TEXT, status TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,"
    " created REAL NOT NULL, UNIQUE(event, team))",
    "CREATE TABLE IF NOT EXISTS legs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL,"
    " leg_no INTEGER NOT NULL, planned TEXT, athlete TEXT, original TEXT,"
    " state TEXT NOT NULL, changes_left INTEGER NOT NULL DEFAULT 1,"
    " start_snapshot TEXT, verify_actual TEXT, verify_result TEXT,"
    " locked_by TEXT, updated REAL, UNIQUE(session_id, leg_no))",
    "CREATE TABLE IF NOT EXISTS receipts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL,"
    " session_id INTEGER NOT NULL, leg_no INTEGER NOT NULL, athlete TEXT NOT NULL,"
    " kind TEXT NOT NULL, state TEXT NOT NULL, reason TEXT,"
    " created REAL NOT NULL, updated REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS signins ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL,"
    " athlete TEXT NOT NULL, created REAL NOT NULL, UNIQUE(session_id, athlete))",
)


@contextmanager
def database():
    path = Path(os.environ.get("RELAY_DB", "runtime/relay.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            for statement in SCHEMA:
                conn.execute(statement)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)


class SessionCreate(Model):
    event: str = Field(min_length=1, alias="所属赛项")
    team: str = Field(min_length=1, alias="代表队名称")
    match: str | None = Field(default=None, alias="关联场次")
    lineup: dict[int, str] | None = Field(default=None, alias="预报棒次")


class LineupUpdate(Model):
    lineup: dict[int, str] = Field(alias="预报棒次")


class SigninBody(Model):
    athlete: str = Field(min_length=1, alias="运动员")


class ReceiptCreate(Model):
    leg_no: int = Field(alias="棒次")
    athlete: str = Field(min_length=1, alias="运动员")
    kind: str = Field(min_length=1, alias="类别")


class ReasonBody(Model):
    reason: str | None = Field(default=None, alias="原因")


class LockBody(Model):
    requester: str = Field(min_length=1, alias="申请方")
    base_version: int = Field(ge=0, alias="棒次表版本")


class UnlockBody(Model):
    requester: str = Field(min_length=1, alias="申请方")


class ExchangeBody(Model):
    actual_runner: str = Field(min_length=1, alias="实跑人")


class SubstituteSheet(Model):
    substitutes: str = Field(default="", alias="常规替补")
    reserves: str = Field(default="", alias="候补")
    quota: str | None = Field(default=None, alias="人数上限")


# ---------------------------------------------------------------- 查询辅助

def _get_session(conn, session_id: int):
    row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"接力检录场次 {session_id} 不存在")
    return row


def _get_leg(conn, session_id: int, leg_no: int):
    if leg_no < 1 or leg_no > relay_policy.RELAY_LEG_LIMIT:
        raise HTTPException(422, f"接力最多只能有四个有效棒次，不存在第 {leg_no} 棒")
    row = conn.execute(
        "SELECT * FROM legs WHERE session_id=? AND leg_no=?", (session_id, leg_no)
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"检录场次 {session_id} 第 {leg_no} 棒不存在")
    return row


def _get_receipt(conn, code: str):
    row = conn.execute("SELECT * FROM receipts WHERE code=?", (code,)).fetchone()
    if row is None:
        raise HTTPException(404, f"检录资格回执「{code}」不存在")
    return row


def _legs(conn, session_id: int):
    return conn.execute(
        "SELECT * FROM legs WHERE session_id=? ORDER BY leg_no", (session_id,)
    ).fetchall()


def _leg_public(row) -> dict:
    return {
        "棒次": row["leg_no"],
        "状态": row["state"],
        "预报运动员": row["planned"],
        "当前确认人": row["athlete"],
        "原运动员": row["original"],
        "剩余改报机会": row["changes_left"],
        "起跑名单快照": row["start_snapshot"],
        "实跑人": row["verify_actual"],
        "核对结果": row["verify_result"],
        "锁定人": row["locked_by"],
    }


def _receipt_public(row) -> dict:
    return {
        "回执编号": row["code"],
        "检录场次": row["session_id"],
        "棒次": row["leg_no"],
        "运动员": row["athlete"],
        "类别": row["kind"],
        "状态": row["state"],
        "办理结果": row["reason"],
        "开具时间": row["created"],
        "更新时间": row["updated"],
    }


def _session_public(conn, row, with_receipts: bool = False) -> dict:
    data = {
        "id": row["id"],
        "所属赛项": row["event"],
        "代表队名称": row["team"],
        "关联场次": row["match"],
        "状态": row["status"],
        "棒次表版本": row["version"],
        "棒次": [_leg_public(leg) for leg in _legs(conn, row["id"])],
    }
    if with_receipts:
        receipts = conn.execute(
            "SELECT * FROM receipts WHERE session_id=? ORDER BY id", (row["id"],)
        ).fetchall()
        data["回执"] = [_receipt_public(receipt) for receipt in receipts]
    return data


# ---------------------------------------------------------------- 跨模块核验

def _roster_row(team: str):
    return next(
        (r for r in store.cross_read("team_roster")
         if (r.get("代表队名称") or "").strip() == team),
        None,
    )


def _require_reviewed_roster(team: str):
    roster = _roster_row(team)
    if roster is None:
        raise HTTPException(404, f"代表队「{team}」不存在")
    if roster.get("status") != "已确认":
        raise HTTPException(409, f"代表队「{team}」名册尚未审核，不能办理接力检录")
    return roster


def _event_row(event: str):
    return next(
        (e for e in store.cross_read("sport_event")
         if (e.get("项目名称") or "").strip() == event),
        None,
    )


def _team_events(roster) -> list[str]:
    return relay_policy.split_names(roster.get("参赛项目"))


def _roster_lists(roster) -> tuple[list[str], list[str]]:
    return (
        relay_policy.split_names(roster.get("接力替补名单")),
        relay_policy.split_names(roster.get("接力候补名单")),
    )


def _qualified_athlete(team: str, event: str, name: str):
    """本赛项名单：已确认、属于本队且报名项目含本赛项的运动员。"""
    for athlete in store.cross_read("athlete"):
        if (athlete.get("姓名") or "").strip() != name:
            continue
        if (athlete.get("所属队伍") or "").strip() != team:
            continue
        if athlete.get("status") != "已确认":
            continue
        if event in relay_policy.split_names(athlete.get("报名项目")):
            return athlete
    return None


def _require_qualified(team: str, event: str, name: str):
    athlete = _qualified_athlete(team, event, name)
    if athlete is None:
        raise HTTPException(
            422, f"运动员「{name}」必须来自当前代表队已审核的本赛项名单"
        )
    return athlete


def _check_kind_membership(roster, leg, kind: str, name: str, leg_no: int) -> None:
    subs, reserves = _roster_lists(roster)
    if kind == relay_policy.KIND_SUBSTITUTE and name not in subs:
        raise HTTPException(422, f"「{name}」不在代表队接力替补名单中")
    if kind == relay_policy.KIND_RESERVE and name not in reserves:
        raise HTTPException(422, f"「{name}」不在代表队接力候补名单中")
    if kind == relay_policy.KIND_STARTER and (leg["planned"] or "") != name:
        raise HTTPException(422, f"「{name}」不是第 {leg_no} 棒预报的正选运动员")


def _check_not_on_other_leg(conn, session_id: int, leg_no: int, name: str) -> None:
    other = conn.execute(
        "SELECT leg_no FROM legs WHERE session_id=? AND athlete=? AND leg_no<>?",
        (session_id, name, leg_no),
    ).fetchone()
    if other:
        raise HTTPException(
            409, f"同一运动员不能同时占用两个棒次（「{name}」已占用第 {other['leg_no']} 棒）"
        )


def _record_signin(conn, session_id: int, name: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO signins(session_id, athlete, created) VALUES (?,?,?)",
        (session_id, name, time.time()),
    )


def _bump_version(conn, session_id: int) -> int:
    conn.execute(
        "UPDATE sessions SET version=version+1 WHERE id=?", (session_id,)
    )
    return conn.execute(
        "SELECT version FROM sessions WHERE id=?", (session_id,)
    ).fetchone()["version"]


def _set_receipt(conn, code: str, state: str, reason: str | None = None) -> None:
    conn.execute(
        "UPDATE receipts SET state=?, reason=?, updated=? WHERE code=?",
        (state, reason, time.time(), code),
    )


def _reject_and_raise(conn, receipt, reason: str):
    """回执办理失败但结果须留痕：先落库再以 409 返回。"""
    _set_receipt(conn, receipt["code"], RC_REJECTED, reason)
    conn.commit()
    detail = {"message": reason, "receipt": _receipt_public(conn.execute(
        "SELECT * FROM receipts WHERE code=?", (receipt["code"],)
    ).fetchone())}
    raise HTTPException(409, detail=detail)


# ---------------------------------------------------------------- 场次

def ensure_session(event: str, team: str, match: str | None = None) -> dict:
    """为本场接力（赛项×代表队）建立检录场次；已存在则直接返回。"""
    event_row = _event_row(event)
    if event_row is None:
        raise HTTPException(404, f"赛项「{event}」不存在")
    if not relay_policy.is_relay_event(event):
        raise HTTPException(422, f"赛项「{event}」不是接力项目")
    roster = _roster_row(team)
    if roster is None:
        raise HTTPException(404, f"代表队「{team}」不存在")
    if roster.get("status") != "已确认":
        raise HTTPException(409, f"代表队「{team}」名册尚未审核，不能建立接力检录场次")
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE event=? AND team=?", (event, team)
        ).fetchone()
        if row is None:
            cursor = conn.execute(
                "INSERT INTO sessions(event, team, match, status, version, created)"
                " VALUES (?,?,?,?,0,?)",
                (event, team, match, SESSION_OPEN, time.time()),
            )
            session_id = cursor.lastrowid
            for leg_no in range(1, relay_policy.RELAY_LEG_LIMIT + 1):
                conn.execute(
                    "INSERT INTO legs(session_id, leg_no, state, changes_left, updated)"
                    " VALUES (?,?,?,1,?)",
                    (session_id, leg_no, LEG_PENDING, time.time()),
                )
            row = conn.execute(
                "SELECT * FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
        return _session_public(conn, row)


@router.post("/sessions", status_code=201)
def create_session(body: SessionCreate) -> dict:
    """开设接力检录场次；同一赛项同一代表队幂等。"""
    event_row = _event_row(body.event)
    if event_row is None:
        raise HTTPException(404, f"赛项「{body.event}」不存在")
    if event_row.get("status") != "已确认":
        raise HTTPException(409, f"赛项「{body.event}」尚未确认，不能开设检录场次")
    roster = _require_reviewed_roster(body.team)
    if body.event not in _team_events(roster):
        raise HTTPException(
            422, f"赛项「{body.event}」不在代表队「{body.team}」的参赛项目中"
        )
    session = ensure_session(body.event, body.team, body.match)
    if body.lineup:
        session = update_lineup(session["id"], LineupUpdate(lineup=body.lineup))
    return session


@router.get("/sessions")
def list_sessions(event: str | None = None, team: str | None = None) -> dict:
    with database() as conn:
        rows = conn.execute("SELECT * FROM sessions ORDER BY id").fetchall()
        items = []
        for row in rows:
            if event and row["event"] != event:
                continue
            if team and row["team"] != team:
                continue
            items.append(_session_public(conn, row))
        return {"items": items, "total": len(items)}


@router.get("/sessions/{session_id}")
def get_session(session_id: int) -> dict:
    with database() as conn:
        return _session_public(conn, _get_session(conn, session_id), with_receipts=True)


def _validate_lineup(conn, session, lineup: dict[int, str]) -> None:
    legs = {leg["leg_no"]: leg for leg in _legs(conn, session["id"])}
    seen: dict[str, int] = {}
    for leg_no, name in lineup.items():
        if leg_no < 1 or leg_no > relay_policy.RELAY_LEG_LIMIT:
            raise HTTPException(422, f"接力最多只能有四个有效棒次，不存在第 {leg_no} 棒")
        name = (name or "").strip()
        leg = legs[leg_no]
        if leg["state"] in (LEG_RUNNING, LEG_EXCHANGED):
            raise HTTPException(
                409, f"第 {leg_no} 棒已起跑或已交棒，只重排仍未交棒的检录席位"
            )
        if leg["state"] != LEG_PENDING:
            raise HTTPException(
                409, f"第 {leg_no} 棒已检录，请使用检录资格回执改报"
            )
        if name in seen:
            raise HTTPException(
                422, f"同一运动员不能同时占用两个棒次（第 {seen[name]}、{leg_no} 棒）"
            )
        seen[name] = leg_no
        _require_qualified(session["team"], session["event"], name)


@router.put("/sessions/{session_id}/lineup")
def update_lineup(session_id: int, body: LineupUpdate) -> dict:
    """提交/重排四人预报棒次；仅仍未交棒且未检录的席位可重排。"""
    with database() as conn:
        session = _get_session(conn, session_id)
        if session["status"] != SESSION_OPEN:
            raise HTTPException(409, "检录场次已完结，不能重排棒次")
        _require_reviewed_roster(session["team"])
        _validate_lineup(conn, session, body.lineup)
        for leg_no, name in body.lineup.items():
            conn.execute(
                "UPDATE legs SET planned=?, updated=? WHERE session_id=? AND leg_no=?",
                ((name or "").strip(), time.time(), session_id, leg_no),
            )
        _bump_version(conn, session_id)
        return _session_public(conn, _get_session(conn, session_id))


# ---------------------------------------------------------------- 签到与替补查询

@router.post("/sessions/{session_id}/signin", status_code=201)
def signin(session_id: int, body: SigninBody) -> dict:
    """运动员签到：身份核验并记录到场，候补补位前须先签到。"""
    with database() as conn:
        session = _get_session(conn, session_id)
        if session["status"] != SESSION_OPEN:
            raise HTTPException(409, "检录场次已完结，停止签到")
        _require_reviewed_roster(session["team"])
        _require_qualified(session["team"], session["event"], body.athlete)
        _record_signin(conn, session_id, body.athlete)
        row = conn.execute(
            "SELECT * FROM signins WHERE session_id=? AND athlete=?",
            (session_id, body.athlete),
        ).fetchone()
        return {"检录场次": session_id, "运动员": row["athlete"], "签到时间": row["created"]}


@router.get("/sessions/{session_id}/substitutes")
def list_substitutes(session_id: int) -> dict:
    """领队查询：替补/候补是否已签到、是否还可补位。"""
    with database() as conn:
        session = _get_session(conn, session_id)
        roster = _require_reviewed_roster(session["team"])
        subs, reserves = _roster_lists(roster)
        legs = _legs(conn, session_id)
        signed = {
            row["athlete"]
            for row in conn.execute(
                "SELECT athlete FROM signins WHERE session_id=?", (session_id,)
            )
        }
        open_slot = any(
            leg["state"] == LEG_PENDING
            or (leg["state"] == LEG_CHECKED and leg["changes_left"] > 0)
            for leg in legs
        )
        items = []
        for tier, names in (
            (relay_policy.KIND_SUBSTITUTE, subs),
            (relay_policy.KIND_RESERVE, reserves),
        ):
            for name in names:
                qualified = _qualified_athlete(session["team"], session["event"], name) is not None
                can_fill = qualified and open_slot
                reason = None
                if not qualified:
                    reason = "不在代表队已审核的本赛项名单"
                elif not open_slot:
                    reason = "各棒次均已锁定或已起跑，或改报机会已用完，无法补位"
                items.append({
                    "姓名": name,
                    "类别": tier,
                    "已签到": name in signed,
                    "资格有效": qualified,
                    "可补位": can_fill,
                    "说明": reason,
                })
        return {"检录场次": session_id, "替补": items}


# ---------------------------------------------------------------- 检录资格回执

@router.post("/sessions/{session_id}/receipts", status_code=201)
def issue_receipt(session_id: int, body: ReceiptCreate) -> dict:
    """开具检录资格回执（候场条）：身份核验 + 资格核验后进入候场。"""
    kind = body.kind.strip()
    if kind not in relay_policy.KINDS:
        raise HTTPException(422, f"类别「{kind}」无效，应为正选/常规替补/候补")
    with database() as conn:
        session = _get_session(conn, session_id)
        if session["status"] != SESSION_OPEN:
            raise HTTPException(409, "检录场次已完结，停止开具回执")
        roster = _require_reviewed_roster(session["team"])
        leg = _get_leg(conn, session_id, body.leg_no)
        if leg["state"] in (LEG_RUNNING, LEG_EXCHANGED):
            raise HTTPException(409, f"第 {body.leg_no} 棒已起跑，检录已截止")
        if leg["state"] == LEG_LOCKED:
            raise HTTPException(409, f"第 {body.leg_no} 棒已锁定，暂停开具回执")
        _require_qualified(session["team"], session["event"], body.athlete)
        _check_kind_membership(roster, leg, kind, body.athlete, body.leg_no)
        _check_not_on_other_leg(conn, session_id, body.leg_no, body.athlete)
        # 身份核验通过，记录签到（正选可直接到检录席，候补须先签到亦可）
        _record_signin(conn, session_id, body.athlete)
        code = f"RCPT-{session_id}-{body.leg_no}-{uuid4().hex[:8]}"
        now = time.time()
        conn.execute(
            "INSERT INTO receipts(code, session_id, leg_no, athlete, kind, state,"
            " reason, created, updated) VALUES (?,?,?,?,?,?,NULL,?,?)",
            (code, session_id, body.leg_no, body.athlete, kind, RC_WAITING, now, now),
        )
        row = _get_receipt(conn, code)
        return _receipt_public(row)


@router.post("/receipts/{code}/confirm")
def confirm_receipt(code: str) -> dict:
    """检录入口依次确认：回执生效并确定该棒参赛人，同棒后来者按改报处理。"""
    with database() as conn:
        receipt = _get_receipt(conn, code)
        session = _get_session(conn, receipt["session_id"])
        leg = _get_leg(conn, session["id"], receipt["leg_no"])
        if receipt["state"] == RC_CONFIRMED:
            return {
                "回执": _receipt_public(receipt),
                "棒次": _leg_public(leg),
                "棒次表版本": session["version"],
            }
        if receipt["state"] != RC_WAITING:
            raise HTTPException(
                409, f"回执当前状态「{receipt['state']}」，不能到入口确认"
            )
        if session["status"] != SESSION_OPEN:
            _reject_and_raise(conn, receipt, "检录场次已完结，回执失效")
        # 确认时重新核验：名册仍已审核、资格仍有效、名单仍有效
        roster = _require_reviewed_roster(session["team"])
        _require_qualified(session["team"], session["event"], receipt["athlete"])
        _check_kind_membership(
            roster, leg, receipt["kind"], receipt["athlete"], receipt["leg_no"]
        )
        if leg["state"] in (LEG_RUNNING, LEG_EXCHANGED):
            _reject_and_raise(
                conn, receipt,
                f"迟到回执：第 {receipt['leg_no']} 棒已起跑，不能更换已起跑棒次",
            )
        if leg["state"] == LEG_LOCKED:
            raise HTTPException(
                409, f"第 {receipt['leg_no']} 棒已锁定，回执保持候场条待解除锁定"
            )
        _check_not_on_other_leg(conn, session["id"], receipt["leg_no"], receipt["athlete"])
        now = time.time()
        if leg["state"] == LEG_PENDING:
            conn.execute(
                "UPDATE legs SET athlete=?, original=?, state=?, updated=?"
                " WHERE session_id=? AND leg_no=?",
                (receipt["athlete"], receipt["athlete"], LEG_CHECKED, now,
                 session["id"], receipt["leg_no"]),
            )
            _set_receipt(conn, code, RC_CONFIRMED, "入口确认，确定为该棒参赛人")
        elif leg["athlete"] == receipt["athlete"]:
            _set_receipt(conn, code, RC_CONFIRMED, "重复确认，参赛人不变")
        else:
            if leg["changes_left"] <= 0:
                _reject_and_raise(
                    conn, receipt,
                    f"第 {receipt['leg_no']} 棒改报机会已用完，「{receipt['athlete']}」不能补位",
                )
            previous = conn.execute(
                "SELECT * FROM receipts WHERE session_id=? AND leg_no=? AND state=?",
                (session["id"], receipt["leg_no"], RC_CONFIRMED),
            ).fetchone()
            if previous:
                _set_receipt(
                    conn, previous["code"], RC_REPLACED,
                    f"被「{receipt['athlete']}」改报替换",
                )
            conn.execute(
                "UPDATE legs SET athlete=?, changes_left=changes_left-1, updated=?"
                " WHERE session_id=? AND leg_no=?",
                (receipt["athlete"], now, session["id"], receipt["leg_no"]),
            )
            _set_receipt(conn, code, RC_CONFIRMED, "改报确认，替换原参赛人")
        version = _bump_version(conn, session["id"])
        return {
            "回执": _receipt_public(_get_receipt(conn, code)),
            "棒次": _leg_public(_get_leg(conn, session["id"], receipt["leg_no"])),
            "棒次表版本": version,
        }


@router.post("/receipts/{code}/hold")
def hold_receipt(code: str) -> dict:
    """扣留回执：暂缓生效，等待重送。"""
    with database() as conn:
        receipt = _get_receipt(conn, code)
        if receipt["state"] != RC_WAITING:
            raise HTTPException(409, f"回执当前状态「{receipt['state']}」，不能扣留")
        _set_receipt(conn, code, RC_HELD, "回执被检录席扣留，暂缓生效")
        return _receipt_public(_get_receipt(conn, code))


@router.post("/receipts/{code}/resend")
def resend_receipt(code: str) -> dict:
    """重送被扣回执：棒次已起跑则按迟到回执拒绝，不能把已起跑的棒次换人。"""
    with database() as conn:
        receipt = _get_receipt(conn, code)
        if receipt["state"] != RC_HELD:
            raise HTTPException(409, f"回执当前状态「{receipt['state']}」，不能重送")
        leg = _get_leg(conn, receipt["session_id"], receipt["leg_no"])
        if leg["state"] in (LEG_RUNNING, LEG_EXCHANGED):
            _reject_and_raise(
                conn, receipt,
                f"迟到回执：第 {receipt['leg_no']} 棒已起跑，不能更换已起跑棒次",
            )
        if leg["state"] == LEG_LOCKED:
            raise HTTPException(
                409, f"第 {receipt['leg_no']} 棒已锁定，回执继续扣留待解除锁定"
            )
        _set_receipt(conn, code, RC_WAITING, "被扣回执已重送，恢复候场条")
        return _receipt_public(_get_receipt(conn, code))


@router.post("/receipts/{code}/void")
def void_receipt(code: str, body: ReasonBody) -> dict:
    """作废候场/被扣回执，办理结果留痕可追溯。"""
    with database() as conn:
        receipt = _get_receipt(conn, code)
        if receipt["state"] not in (RC_WAITING, RC_HELD):
            raise HTTPException(409, f"回执当前状态「{receipt['state']}」，不能作废")
        _set_receipt(conn, code, RC_VOIDED, body.reason or "检录席作废候场条")
        return _receipt_public(_get_receipt(conn, code))


@router.get("/sessions/{session_id}/receipts")
def list_receipts(session_id: int) -> dict:
    """本场全部回执：无论生效与否均可追溯办理结果。"""
    with database() as conn:
        _get_session(conn, session_id)
        rows = conn.execute(
            "SELECT * FROM receipts WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        return {"items": [_receipt_public(row) for row in rows], "total": len(rows)}


# ---------------------------------------------------------------- 发令台

@router.get("/sessions/{session_id}/starter-sheet")
def starter_sheet(session_id: int) -> dict:
    """发令台棒次表：当前版本的有效棒次安排。"""
    with database() as conn:
        session = _get_session(conn, session_id)
        return {
            "检录场次": session_id,
            "所属赛项": session["event"],
            "代表队名称": session["team"],
            "棒次表版本": session["version"],
            "棒次": [
                {
                    "棒次": leg["leg_no"],
                    "参赛人": leg["athlete"] or leg["planned"],
                    "状态": leg["state"],
                }
                for leg in _legs(conn, session_id)
            ],
        }


@router.get("/sessions/{session_id}/legs/{leg_no}/runner")
def unique_runner(session_id: int, leg_no: int) -> dict:
    """唯一实跑人核对：检录席与发令台共用同一来源。"""
    with database() as conn:
        _get_session(conn, session_id)
        leg = _get_leg(conn, session_id, leg_no)
        started = leg["state"] in (LEG_RUNNING, LEG_EXCHANGED)
        return {
            "检录场次": session_id,
            "棒次": leg_no,
            "状态": leg["state"],
            "实跑人": leg["start_snapshot"] if started else (leg["athlete"] or leg["planned"]),
            "当前确认人": leg["athlete"],
            "预报运动员": leg["planned"],
            "原运动员": leg["original"],
            "起跑名单快照": leg["start_snapshot"],
            "核对结果": leg["verify_result"],
        }


@router.post("/sessions/{session_id}/legs/{leg_no}/lock")
def lock_leg(session_id: int, leg_no: int, body: LockBody) -> dict:
    """发令台申请锁定棒次：须持有最新棒次表版本，过期须重新获取。"""
    with database() as conn:
        session = _get_session(conn, session_id)
        if body.base_version != session["version"]:
            raise HTTPException(
                409,
                f"棒次表版本已过期：发令台持有 v{body.base_version}，"
                f"当前 v{session['version']}，请重新获取棒次表后再申请锁定",
            )
        leg = _get_leg(conn, session_id, leg_no)
        if leg["state"] == LEG_LOCKED:
            return _leg_public(leg)
        if leg["state"] != LEG_CHECKED:
            raise HTTPException(409, f"第 {leg_no} 棒状态「{leg['state']}」，仅已检录棒次可锁定")
        conn.execute(
            "UPDATE legs SET state=?, locked_by=?, updated=? WHERE session_id=? AND leg_no=?",
            (LEG_LOCKED, body.requester, time.time(), session_id, leg_no),
        )
        _bump_version(conn, session_id)
        return _leg_public(_get_leg(conn, session_id, leg_no))


@router.post("/sessions/{session_id}/legs/{leg_no}/unlock")
def unlock_leg(session_id: int, leg_no: int, body: UnlockBody) -> dict:
    """解除锁定：交棒前恢复改报机会。"""
    with database() as conn:
        _get_session(conn, session_id)
        leg = _get_leg(conn, session_id, leg_no)
        if leg["state"] != LEG_LOCKED:
            raise HTTPException(409, f"第 {leg_no} 棒状态「{leg['state']}」，不在锁定中")
        conn.execute(
            "UPDATE legs SET state=?, locked_by=NULL, updated=? WHERE session_id=? AND leg_no=?",
            (LEG_CHECKED, time.time(), session_id, leg_no),
        )
        _bump_version(conn, session_id)
        return _leg_public(_get_leg(conn, session_id, leg_no))


@router.post("/sessions/{session_id}/legs/{leg_no}/start")
def start_leg(session_id: int, leg_no: int) -> dict:
    """棒次起跑：按当前确认人记下起跑名单快照。"""
    with database() as conn:
        session = _get_session(conn, session_id)
        if session["status"] != SESSION_OPEN:
            raise HTTPException(409, "检录场次已完结")
        leg = _get_leg(conn, session_id, leg_no)
        if leg["state"] == LEG_RUNNING:
            return _leg_public(leg)
        if leg["state"] not in (LEG_CHECKED, LEG_LOCKED):
            raise HTTPException(409, f"第 {leg_no} 棒尚未确认参赛人，不能起跑")
        conn.execute(
            "UPDATE legs SET state=?, start_snapshot=athlete, updated=?"
            " WHERE session_id=? AND leg_no=?",
            (LEG_RUNNING, time.time(), session_id, leg_no),
        )
        _bump_version(conn, session_id)
        return _leg_public(_get_leg(conn, session_id, leg_no))


@router.post("/sessions/{session_id}/legs/{leg_no}/exchange")
def exchange_leg(session_id: int, leg_no: int, body: ExchangeBody) -> dict:
    """交棒：按起跑时的名单核对实跑人，并自动带起下一棒。"""
    with database() as conn:
        session = _get_session(conn, session_id)
        leg = _get_leg(conn, session_id, leg_no)
        if leg["state"] != LEG_RUNNING:
            raise HTTPException(409, f"第 {leg_no} 棒尚未起跑，不能交棒")
        snapshot = leg["start_snapshot"]
        verify = "一致" if body.actual_runner == snapshot else "不一致"
        conn.execute(
            "UPDATE legs SET state=?, verify_actual=?, verify_result=?, updated=?"
            " WHERE session_id=? AND leg_no=?",
            (LEG_EXCHANGED, body.actual_runner, verify, time.time(), session_id, leg_no),
        )
        next_leg = None
        if leg_no < relay_policy.RELAY_LEG_LIMIT:
            following = _get_leg(conn, session_id, leg_no + 1)
            if following["state"] in (LEG_CHECKED, LEG_LOCKED):
                conn.execute(
                    "UPDATE legs SET state=?, start_snapshot=athlete, updated=?"
                    " WHERE session_id=? AND leg_no=?",
                    (LEG_RUNNING, time.time(), session_id, leg_no + 1),
                )
                next_leg = _leg_public(_get_leg(conn, session_id, leg_no + 1))
        else:
            conn.execute(
                "UPDATE sessions SET status=? WHERE id=?", (SESSION_CLOSED, session_id)
            )
        _bump_version(conn, session_id)
        return {
            "棒次": _leg_public(_get_leg(conn, session_id, leg_no)),
            "起跑名单": snapshot,
            "实跑人": body.actual_runner,
            "核对结果": verify,
            "下一棒": next_leg,
        }


# ---------------------------------------------------------------- 名册替补名单核定

@router.put("/rosters/{team}/substitutes")
def set_substitutes(team: str, body: SubstituteSheet) -> dict:
    """为代表队名册核定接力替补名单：人数上限与资格规则一并校验。"""
    roster = _require_reviewed_roster(team)
    error = relay_policy.validate_substitute_lists(
        body.substitutes, body.reserves, body.quota
    )
    if error:
        raise HTTPException(422, error)
    relay_events = [name for name in _team_events(roster) if relay_policy.is_relay_event(name)]
    names = relay_policy.split_names(body.substitutes) + relay_policy.split_names(body.reserves)
    for name in names:
        if not any(_qualified_athlete(team, event, name) for event in relay_events):
            raise HTTPException(
                422, f"替补「{name}」必须来自当前代表队已审核的本赛项名单"
            )
    quota, _ = relay_policy.parse_quota(body.quota)
    with store.edit("team_roster"):
        rows = store.rows("team_roster")
        updated = None
        for row in rows:
            if (row.get("代表队名称") or "").strip() == team:
                row["接力替补名单"] = "、".join(relay_policy.split_names(body.substitutes))
                row["接力候补名单"] = "、".join(relay_policy.split_names(body.reserves))
                row["替补人数上限"] = str(
                    quota if quota is not None else relay_policy.DEFAULT_SUBSTITUTE_QUOTA
                )
                updated = row
        return updated
