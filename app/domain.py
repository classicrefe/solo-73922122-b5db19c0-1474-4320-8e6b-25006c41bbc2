"""罚席领域核心：从事件（罚单登记、进球、比赛钟）重算时间线。

规则：
- 计时员按不倒退的整数比赛秒报时；
- 两分钟罚单 = 120 秒，最多两张同时计时，有空位按登记顺序递补；
- 同秒先处理到期和递补，再按登记顺序处理罚单和进球；
- 对方进球提前结束"最早开始计时"的一张，并列时取先登记的；
- 已确认离席是事实，不参与重算（罚单按原结束时刻冻结，同张罚单不再发指令）；
- 造成已确认离场的进球视为"已消耗"，重算时不再重复生效；
- 撤销进球 = 把该进球从事件中剔除后按原时刻重算。
"""
from __future__ import annotations

DURATION = 120   # 两分钟罚单
MAX_ACTIVE = 2   # 最多两张罚单同时计时


# ---------------------------------------------------------------- 纯函数重算

def replay(penalties, goals, frozen, clock):
    """根据事件重算整条时间线（纯函数，便于改判预览）。

    penalties: [{id, seq, registered_second, ...}]  全部罚单
    goals:     [{id, seq, second}]                  参与重算的进球
               （已撤销的、以及已造成确认离席的进球都不在列表里）
    frozen:    {penalty_id: {"end": int, "reason": str}}
               已确认离席的罚单：结束时刻是事实，不再改变
    clock:     当前比赛秒

    返回 (state, ended)：
      state[penalty_id] = {status, start, sched_end, end, reason, goal_id}
      ended = [(penalty_id, end_second, reason, goal_id), ...]
              仅未冻结罚单的结束（按发生先后），用于生成放人指令
    """
    seq_of = {p["id"]: p["seq"] for p in penalties}
    state = {
        p["id"]: {"status": "queued", "start": None, "sched_end": None,
                  "end": None, "reason": None, "goal_id": None}
        for p in penalties
    }
    active = []  # 正在计时的罚单 id，最多 MAX_ACTIVE 张
    queue = []   # 排队中的罚单 id（按登记顺序）
    ended = []

    def eff_end(pid):
        """有效结束时刻：冻结罚单用确认的结束时刻，其余用计划结束时刻。"""
        if pid in frozen:
            start = state[pid]["start"]
            fend = frozen[pid]["end"]
            # 极端情形（重算后冻结罚单更晚才开始）：夹取到开始时刻，保证不倒置
            return fend if start is None else max(fend, start)
        return state[pid]["sched_end"]

    def start(pid, sec):
        state[pid].update(status="active", start=sec, sched_end=sec + DURATION)
        active.append(pid)

    def finish(pid, sec, reason=None, goal_id=None):
        if pid in frozen:
            reason = frozen[pid]["reason"]
            goal_id = None
        state[pid].update(status="ended", end=sec, reason=reason, goal_id=goal_id)
        if pid in active:
            active.remove(pid)
        if pid not in frozen:
            ended.append((pid, sec, reason, goal_id))

    def fill(sec):
        """有空位时按登记顺序递补。"""
        while queue and len(active) < MAX_ACTIVE:
            start(queue.pop(0), sec)

    def process_expirations(sec):
        """处理 sec 之前（含）的到期与递补。"""
        while True:
            due = [pid for pid in active if eff_end(pid) <= sec]
            if not due:
                break
            # 先结束到期的（结束时刻早的优先，并列取先登记的）
            pid = min(due, key=lambda x: (eff_end(x), seq_of[x]))
            end_sec = eff_end(pid)
            if pid in frozen:
                finish(pid, end_sec)
            else:
                finish(pid, end_sec, "expired")
            fill(end_sec)
        # 极端情形：已确认离席的罚单在重算时间线里一直没排到空位，
        # 且确认的结束时刻已过 -> 按事实结束（必须在到期递补之后判断，
        # 否则会把本可先递补开始的冻结罚单错误地留在队列里结束掉）
        for pid in list(queue):
            if pid in frozen and frozen[pid]["end"] <= sec:
                queue.remove(pid)
                state[pid].update(status="ended", end=frozen[pid]["end"],
                                  reason=frozen[pid]["reason"])

    def process_goal(goal_id, sec):
        """进球提前结束最早开始计时的一张（并列取先登记的）；冻结的跳过。"""
        candidates = [pid for pid in active if pid not in frozen]
        if not candidates:
            return
        pid = min(candidates, key=lambda x: (state[x]["start"], seq_of[x]))
        finish(pid, sec, "goal", goal_id)
        fill(sec)

    # 同一秒：先处理到期和递补，再按登记顺序处理罚单和进球
    events = [(p["registered_second"], p["seq"], "P", p["id"]) for p in penalties]
    events += [(g["second"], g["seq"], "G", g["id"]) for g in goals]
    events.sort(key=lambda e: (e[0], e[1]))

    for sec, _seq, kind, oid in events:
        process_expirations(sec)
        if kind == "P":
            if len(active) < MAX_ACTIVE:
                start(oid, sec)
            else:
                queue.append(oid)
        else:
            process_goal(oid, sec)
    process_expirations(clock)
    return state, ended


# ---------------------------------------------------------------- 数据库读写

def get_clock(conn):
    return conn.execute("SELECT value FROM settings WHERE key='clock_second'").fetchone()["value"]


def set_clock(conn, second):
    conn.execute("UPDATE settings SET value=? WHERE key='clock_second'", (second,))


def next_seq(conn):
    """全局登记顺序：罚单和进球共用一个序列，保证同秒按登记先后处理。"""
    conn.execute("UPDATE settings SET value=value+1 WHERE key='seq'")
    return conn.execute("SELECT value FROM settings WHERE key='seq'").fetchone()["value"]


def fetch_replay_inputs(conn, exclude_goal_ids=()):
    penalties = [dict(r) for r in conn.execute("SELECT * FROM penalties ORDER BY seq")]
    # 已造成确认离席的进球：效果已冻结在离场记录里，重算时不再重复生效
    consumed = {r["goal_id"] for r in conn.execute(
        "SELECT DISTINCT goal_id FROM instructions "
        "WHERE status='confirmed' AND goal_id IS NOT NULL")}
    excluded = set(exclude_goal_ids) | consumed
    goals = [dict(r) for r in conn.execute(
        "SELECT * FROM goals WHERE status='active' ORDER BY seq")
        if r["id"] not in excluded]
    frozen = {}
    for r in conn.execute(
            "SELECT penalty_id, released_second, reason FROM instructions "
            "WHERE status='confirmed'"):
        frozen[r["penalty_id"]] = {"end": r["released_second"], "reason": r["reason"]}
    return penalties, goals, frozen, get_clock(conn)


def write_back(conn, state):
    for pid, s in state.items():
        conn.execute(
            """UPDATE penalties
               SET status=?, start_second=?, scheduled_end_second=?,
                   actual_end_second=?, end_reason=?
               WHERE id=?""",
            (s["status"], s["start"], s["sched_end"], s["end"], s["reason"], pid))


def reconcile_instructions(conn, ended, reversal_id=None):
    """把重算出的"已结束未确认"罚单落实为放人指令。

    正常流程：已存在的待确认指令与重算结果一致则保留（指令号稳定）。
    改判生效：调用前已把所有待确认指令作废，这里按新名单全部换发新号。
    已确认离席（冻结）的罚单不会出现在 ended 里 => 同张罚单不再发指令。
    返回新创建的指令号列表。
    """
    created = []
    for pid, sec, reason, goal_id in ended:
        row = conn.execute(
            "SELECT * FROM instructions WHERE penalty_id=? AND status='pending'",
            (pid,)).fetchone()
        if (row and row["released_second"] == sec and row["reason"] == reason
                and row["goal_id"] == goal_id):
            continue  # 与现状一致，保留原指令号
        if row:  # 防御：正常流程不会走到，数据不一致时先作废再换发
            conn.execute("UPDATE instructions SET status='superseded' WHERE id=?",
                         (row["id"],))
        cur = conn.execute(
            """INSERT INTO instructions
               (penalty_id, released_second, reason, goal_id, status, created_reversal_id)
               VALUES (?,?,?,?, 'pending', ?)""",
            (pid, sec, reason, goal_id, reversal_id))
        created.append(cur.lastrowid)
    return created


def run_mutation(conn, reversal_id=None):
    """任何事件落库后调用：重算时间线并落实放人指令。"""
    penalties, goals, frozen, clock = fetch_replay_inputs(conn)
    state, ended = replay(penalties, goals, frozen, clock)
    write_back(conn, state)
    return reconcile_instructions(conn, ended, reversal_id)
