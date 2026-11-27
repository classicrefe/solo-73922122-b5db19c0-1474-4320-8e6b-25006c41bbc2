"""罚席 API（FastAPI）。

计时员按不倒退的整数比赛秒报时；罚席凭放人指令号确认离席；
支持登记两分钟罚单、对方进球、撤销误记进球（两阶段改判）。
"""
from __future__ import annotations

import threading
from contextlib import asynccontextmanager, contextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import domain
from .db import connect, init_db

_lock = threading.Lock()  # 串行化所有写操作（重算是全局性的）


@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(title="罚席 API", version="1.0.0", lifespan=lifespan)


@contextmanager
def transaction():
    with _lock:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


# ---------------------------------------------------------------- 入参模型

class ClockIn(BaseModel):
    second: int = Field(ge=0)


class PenaltyIn(BaseModel):
    player: str = Field(min_length=1, max_length=64)
    second: int = Field(ge=0)


class GoalIn(BaseModel):
    second: int = Field(ge=0)
    note: str | None = Field(default=None, max_length=200)


class ConfirmIn(BaseModel):
    second: int = Field(ge=0)


class RevokeIn(BaseModel):
    second: int | None = Field(default=None, ge=0)


class ApplyIn(BaseModel):
    second: int | None = Field(default=None, ge=0)


# ---------------------------------------------------------------- 序列化

def penalty_out(r):
    return {
        "id": r["id"],
        "player": r["player"],
        "registered_second": r["registered_second"],
        "status": r["status"],
        "start_second": r["start_second"],
        "scheduled_end_second": r["scheduled_end_second"],
        "actual_end_second": r["actual_end_second"],
        "end_reason": r["end_reason"],
    }


def goal_out(r):
    return {"id": r["id"], "second": r["second"], "status": r["status"],
            "note": r["note"]}


def instruction_out(conn, r):
    p = conn.execute("SELECT * FROM penalties WHERE id=?",
                     (r["penalty_id"],)).fetchone()
    early = (p is not None and p["start_second"] is not None
             and r["released_second"] < p["start_second"] + domain.DURATION)
    return {
        "instruction_id": r["id"],
        "penalty_id": r["penalty_id"],
        "player": p["player"] if p else None,
        "released_second": r["released_second"],
        "reason": r["reason"],
        "goal_id": r["goal_id"],
        "status": r["status"],
        "early_release": bool(early),
        "superseded_by_reversal_id": r["superseded_by_reversal_id"],
        "created_reversal_id": r["created_reversal_id"],
    }


def departure_out(conn, d):
    p = conn.execute("SELECT * FROM penalties WHERE id=?",
                     (d["penalty_id"],)).fetchone()
    return {
        "departure_id": d["id"],
        "instruction_id": d["instruction_id"],
        "penalty_id": d["penalty_id"],
        "player": p["player"] if p else None,
        "confirmed_second": d["confirmed_second"],
        "early_release": bool(d["early_release"]),
    }


def reversal_out(r):
    return {"id": r["id"], "goal_id": r["goal_id"],
            "requested_second": r["requested_second"],
            "status": r["status"], "applied_second": r["applied_second"]}


def _pending_list(conn):
    rows = conn.execute(
        "SELECT * FROM instructions WHERE status='pending' "
        "ORDER BY released_second, id").fetchall()
    return [instruction_out(conn, r) for r in rows]


def _state(conn):
    active = conn.execute(
        "SELECT * FROM penalties WHERE status='active' "
        "ORDER BY start_second, seq").fetchall()
    queued = conn.execute(
        "SELECT * FROM penalties WHERE status='queued' ORDER BY seq").fetchall()
    return {
        "second": domain.get_clock(conn),
        "active": [penalty_out(r) for r in active],
        "queued": [penalty_out(r) for r in queued],
        "pending_releases": _pending_list(conn),
    }


def _advance_clock(conn, second):
    """计时员报时：比赛秒只能前进，不能倒退。"""
    clock = domain.get_clock(conn)
    if second < clock:
        raise HTTPException(
            400, f"比赛钟不能倒退：当前 {clock} 秒，收到 {second} 秒")
    if second > clock:
        domain.set_clock(conn, second)


def _preview_pending(conn, exclude_goal_ids):
    """改判预览：剔除指定进球后按原时刻重算，给出生效后的待放名单。"""
    penalties, goals, frozen, clock = domain.fetch_replay_inputs(
        conn, exclude_goal_ids)
    state, ended = domain.replay(penalties, goals, frozen, clock)
    out = []
    for pid, sec, reason, goal_id in ended:
        p = next(p for p in penalties if p["id"] == pid)
        out.append({
            "penalty_id": pid,
            "player": p["player"],
            "released_second": sec,
            "reason": reason,
            "goal_id": goal_id,
            "early_release": sec < state[pid]["start"] + domain.DURATION,
        })
    return out


# ---------------------------------------------------------------- 基础

@app.get("/")
def root():
    return {"service": "penalty-box", "docs": "/docs"}


@app.get("/state")
def get_state():
    """当前比赛秒、正在计时/排队的罚单、待放名单。"""
    conn = connect()
    try:
        return _state(conn)
    finally:
        conn.close()


@app.post("/clock")
def report_clock(body: ClockIn):
    """计时员报时（不倒退的整数比赛秒）；推进时钟会处理到期和递补。"""
    with transaction() as conn:
        _advance_clock(conn, body.second)
        domain.run_mutation(conn)
        return _state(conn)


# ---------------------------------------------------------------- 罚单

@app.post("/penalties", status_code=201)
def register_penalty(body: PenaltyIn):
    """登记本队两分钟罚单。最多两张同时计时，多出的按登记顺序排队。"""
    player = body.player.strip()
    if not player:
        raise HTTPException(422, "player 不能为空")
    with transaction() as conn:
        _advance_clock(conn, body.second)
        seq = domain.next_seq(conn)
        cur = conn.execute(
            "INSERT INTO penalties (player, registered_second, seq, status) "
            "VALUES (?,?,?, 'queued')", (player, body.second, seq))
        domain.run_mutation(conn)
        row = conn.execute("SELECT * FROM penalties WHERE id=?",
                           (cur.lastrowid,)).fetchone()
        return penalty_out(row)


@app.get("/penalties")
def list_penalties():
    """查罚时：每张罚单的登记/开始/计划结束/实际结束时刻与结束原因。"""
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM penalties ORDER BY seq").fetchall()
        return {"penalties": [penalty_out(r) for r in rows]}
    finally:
        conn.close()


# ---------------------------------------------------------------- 进球与改判

@app.post("/goals", status_code=201)
def register_goal(body: GoalIn):
    """登记对方进球：提前结束最早开始计时的一张（并列取先登记的）。"""
    with transaction() as conn:
        _advance_clock(conn, body.second)
        seq = domain.next_seq(conn)
        cur = conn.execute(
            "INSERT INTO goals (second, seq, status, note) VALUES (?,?, 'active', ?)",
            (body.second, seq, body.note))
        goal_id = cur.lastrowid
        domain.run_mutation(conn)
        goal = conn.execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
        instr = conn.execute(
            "SELECT * FROM instructions WHERE goal_id=? AND status='pending'",
            (goal_id,)).fetchone()
        ended = None
        if instr:
            ended = penalty_out(conn.execute(
                "SELECT * FROM penalties WHERE id=?",
                (instr["penalty_id"],)).fetchone())
        return {
            "goal": goal_out(goal),
            "ended_penalty": ended,
            "instruction": instruction_out(conn, instr) if instr else None,
        }


@app.get("/goals")
def list_goals():
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM goals ORDER BY seq").fetchall()
        return {"goals": [goal_out(r) for r in rows]}
    finally:
        conn.close()


@app.post("/goals/{goal_id}/revoke", status_code=201)
def revoke_goal(goal_id: int, body: RevokeIn):
    """撤销误记进球（登记改判，尚未生效）。

    生效前：原待放名单照常可查、可凭原指令号确认离席。
    返回按原时刻重算后的待放名单预览。
    """
    with transaction() as conn:
        goal = conn.execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
        if not goal:
            raise HTTPException(404, f"进球 {goal_id} 不存在")
        if goal["status"] != "active":
            raise HTTPException(409, f"进球 {goal_id} 已被撤销")
        pending = conn.execute(
            "SELECT * FROM reversals WHERE status='pending'").fetchone()
        if pending:
            raise HTTPException(
                409, f"改判 {pending['id']} 尚未生效，一次只能处理一个改判")
        second = body.second if body.second is not None else domain.get_clock(conn)
        _advance_clock(conn, second)
        cur = conn.execute(
            "INSERT INTO reversals (goal_id, requested_second, status) "
            "VALUES (?,?, 'pending')", (goal_id, domain.get_clock(conn)))
        rev = conn.execute("SELECT * FROM reversals WHERE id=?",
                           (cur.lastrowid,)).fetchone()
        return {
            "reversal": reversal_out(rev),
            "preview_pending_releases": _preview_pending(conn, {goal_id}),
            "detail": "改判已登记但未生效；生效前仍按原待放名单执行",
        }


@app.post("/reversals/{reversal_id}/apply")
def apply_reversal(reversal_id: int, body: ApplyIn):
    """改判生效：按原时刻重算，未确认的指令按新名单换发，旧号作废。"""
    with transaction() as conn:
        rev = conn.execute("SELECT * FROM reversals WHERE id=?",
                           (reversal_id,)).fetchone()
        if not rev:
            raise HTTPException(404, f"改判 {reversal_id} 不存在")
        if rev["status"] != "pending":
            raise HTTPException(409, f"改判 {reversal_id} 已生效")
        second = body.second if body.second is not None else domain.get_clock(conn)
        _advance_clock(conn, second)
        conn.execute("UPDATE goals SET status='revoked' WHERE id=?",
                     (rev["goal_id"],))
        superseded = [r["id"] for r in conn.execute(
            "SELECT id FROM instructions WHERE status='pending' ORDER BY id")]
        conn.execute(
            "UPDATE instructions SET status='superseded', "
            "superseded_by_reversal_id=? WHERE status='pending'", (reversal_id,))
        new_ids = domain.run_mutation(conn, reversal_id=reversal_id)
        conn.execute(
            "UPDATE reversals SET status='applied', applied_second=? WHERE id=?",
            (domain.get_clock(conn), reversal_id))
        rev = conn.execute("SELECT * FROM reversals WHERE id=?",
                           (reversal_id,)).fetchone()
        return {
            "reversal": reversal_out(rev),
            "superseded_instruction_ids": superseded,
            "new_instruction_ids": new_ids,
            "pending_releases": _pending_list(conn),
        }


@app.get("/reversals")
def list_reversals():
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM reversals ORDER BY id").fetchall()
        return {"reversals": [reversal_out(r) for r in rows]}
    finally:
        conn.close()


# ---------------------------------------------------------------- 放人与离席

@app.get("/releases/pending")
def pending_releases():
    """待放名单：尚未确认的放人指令。"""
    conn = connect()
    try:
        return {"pending": _pending_list(conn)}
    finally:
        conn.close()


@app.post("/releases/{instruction_id}/confirm")
def confirm_release(instruction_id: int, body: ConfirmIn):
    """罚席凭放人指令号确认离席，并记下当时的比赛秒。

    改判生效后用旧指令号确认会被退回（409）。
    """
    with transaction() as conn:
        instr = conn.execute("SELECT * FROM instructions WHERE id=?",
                             (instruction_id,)).fetchone()
        if not instr:
            raise HTTPException(404, f"放人指令 {instruction_id} 不存在")
        if instr["status"] == "superseded":
            raise HTTPException(
                409, f"放人指令 {instruction_id} 已因改判作废，请使用换发的新指令号")
        _advance_clock(conn, body.second)
        domain.run_mutation(conn)
        if instr["status"] == "confirmed":
            dep = conn.execute(
                "SELECT * FROM departures WHERE instruction_id=?",
                (instruction_id,)).fetchone()
            return {"departure": departure_out(conn, dep),
                    "detail": "该指令此前已确认，离席记录保持不变"}
        p = conn.execute("SELECT * FROM penalties WHERE id=?",
                         (instr["penalty_id"],)).fetchone()
        early = instr["released_second"] < p["start_second"] + domain.DURATION
        conn.execute(
            "INSERT INTO departures "
            "(instruction_id, penalty_id, confirmed_second, early_release) "
            "VALUES (?,?,?,?)",
            (instruction_id, instr["penalty_id"], body.second, int(early)))
        conn.execute("UPDATE instructions SET status='confirmed' WHERE id=?",
                     (instruction_id,))
        dep = conn.execute("SELECT * FROM departures WHERE instruction_id=?",
                           (instruction_id,)).fetchone()
        return {"departure": departure_out(conn, dep)}


@app.get("/departures")
def list_departures():
    """离席记录：已确认离席照实保留，提前放人的记录有标记。"""
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM departures ORDER BY id").fetchall()
        return {"departures": [departure_out(conn, r) for r in rows]}
    finally:
        conn.close()


@app.get("/instructions")
def list_instructions():
    """全部放人指令（含已确认、已作废的），用于审计。"""
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM instructions ORDER BY id").fetchall()
        return {"instructions": [instruction_out(conn, r) for r in rows]}
    finally:
        conn.close()
