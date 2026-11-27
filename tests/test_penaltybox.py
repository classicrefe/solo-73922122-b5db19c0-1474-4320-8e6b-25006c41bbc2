"""罚席 API 关键规则测试。"""
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PENALTY_DB", str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def reg(client, player, second):
    r = client.post("/penalties", json={"player": player, "second": second})
    assert r.status_code == 201, r.text
    return r.json()


def goal(client, second):
    r = client.post("/goals", json={"second": second})
    assert r.status_code == 201, r.text
    return r.json()


def clock(client, second):
    r = client.post("/clock", json={"second": second})
    assert r.status_code == 200, r.text
    return r.json()


def confirm(client, iid, second):
    return client.post(f"/releases/{iid}/confirm", json={"second": second})


def pending(client):
    return client.get("/releases/pending").json()["pending"]


def penalties(client):
    return client.get("/penalties").json()["penalties"]


# ------------------------------------------------------------ 基本计时规则

def test_two_active_third_queued(client):
    p1 = reg(client, "A", 0)
    p2 = reg(client, "B", 10)
    p3 = reg(client, "C", 20)
    assert (p1["status"], p1["start_second"], p1["scheduled_end_second"]) == ("active", 0, 120)
    assert (p2["status"], p2["start_second"]) == ("active", 10)
    assert (p3["status"], p3["start_second"]) == ("queued", None)


def test_clock_cannot_go_backwards(client):
    clock(client, 100)
    r = client.post("/clock", json={"second": 99})
    assert r.status_code == 400
    r = client.post("/penalties", json={"player": "A", "second": 50})
    assert r.status_code == 400


def test_second_must_be_non_negative_int(client):
    assert client.post("/clock", json={"second": -1}).status_code == 422
    assert client.post("/clock", json={"second": "abc"}).status_code == 422


def test_expiry_and_queue_fill(client):
    reg(client, "A", 0)
    reg(client, "B", 5)
    reg(client, "C", 10)  # 排队
    clock(client, 120)    # A 到期，C 递补
    st = client.get("/state").json()
    assert [p["player"] for p in st["active"]] == ["B", "C"]
    c = [p for p in penalties(client) if p["player"] == "C"][0]
    assert (c["start_second"], c["scheduled_end_second"]) == (120, 240)
    a = [p for p in penalties(client) if p["player"] == "A"][0]
    assert (a["status"], a["actual_end_second"], a["end_reason"]) == ("ended", 120, "expired")
    # 到期待放名单里有 A
    pl = pending(client)
    assert len(pl) == 1 and pl[0]["player"] == "A" and pl[0]["reason"] == "expired"
    assert pl[0]["early_release"] is False


def test_cascade_expiry_on_clock_jump(client):
    reg(client, "A", 0)
    reg(client, "B", 0)
    reg(client, "C", 1)
    reg(client, "D", 2)
    clock(client, 300)  # A、B 120 到期，C、D 递补 120-240 也到期
    ps = {p["player"]: p for p in penalties(client)}
    assert ps["C"]["start_second"] == 120 and ps["C"]["actual_end_second"] == 240
    assert ps["D"]["start_second"] == 120 and ps["D"]["actual_end_second"] == 240
    assert len(pending(client)) == 4


# ------------------------------------------------------------ 进球规则

def test_goal_ends_earliest_started(client):
    reg(client, "A", 0)
    reg(client, "B", 10)
    reg(client, "C", 20)  # 排队
    r = goal(client, 50)
    assert r["ended_penalty"]["player"] == "A"          # 最早开始计时
    assert r["instruction"]["released_second"] == 50
    assert r["instruction"]["reason"] == "goal"
    st = client.get("/state").json()
    assert [p["player"] for p in st["active"]] == ["B", "C"]  # C 递补
    assert [p["player"] for p in st["pending_releases"]] == ["A"]


def test_goal_tie_break_by_registration(client):
    reg(client, "A", 0)
    reg(client, "B", 0)   # 同秒登记，都立即开始计时
    r = goal(client, 10)
    assert r["ended_penalty"]["player"] == "A"          # 并列取先登记的


def test_same_second_expiry_before_goal(client):
    reg(client, "A", 0)   # 0-120
    reg(client, "B", 10)  # 10-130
    goal(client, 120)     # 同秒先处理 A 到期，进球再结束 B
    ps = {p["player"]: p for p in penalties(client)}
    assert (ps["A"]["end_reason"], ps["A"]["actual_end_second"]) == ("expired", 120)
    assert (ps["B"]["end_reason"], ps["B"]["actual_end_second"]) == ("goal", 120)


def test_goal_with_no_active_penalty(client):
    r = goal(client, 5)
    assert r["ended_penalty"] is None and r["instruction"] is None
    assert pending(client) == []


# ------------------------------------------------------------ 确认离席

def test_confirm_records_second_and_early_flag(client):
    reg(client, "A", 0)
    reg(client, "B", 10)
    goal(client, 50)                       # A 提前结束 -> 指令 1
    r = confirm(client, 1, 55)
    assert r.status_code == 200
    dep = r.json()["departure"]
    assert dep["confirmed_second"] == 55 and dep["early_release"] is True
    clock(client, 130)                     # B 到期 -> 指令 2
    r = confirm(client, 2, 131)
    assert r.json()["departure"]["early_release"] is False  # 服满不算提前


def test_confirm_unknown_instruction_404(client):
    assert confirm(client, 999, 0).status_code == 404


def test_confirm_idempotent(client):
    reg(client, "A", 0)
    clock(client, 120)
    confirm(client, 1, 121)
    r = confirm(client, 1, 122)  # 重复确认：保留首次记录
    assert r.status_code == 200
    assert r.json()["departure"]["confirmed_second"] == 121
    assert len(client.get("/departures").json()["departures"]) == 1


# ------------------------------------------------------------ 改判

def _reversal_scenario(client):
    """A/B 计时，C 排队；G1 结束 A（已确认离场）；G2 误记结束 B；G3 结束 C。"""
    reg(client, "A", 0)
    reg(client, "B", 10)
    reg(client, "C", 20)
    goal(client, 50)                       # G1 -> 指令1(A)
    confirm(client, 1, 55)                 # A 确认离席（提前）
    goal(client, 80)                       # G2(误记) -> 指令2(B)
    goal(client, 90)                       # G3 -> 指令3(C)
    return client


def test_revoke_pending_phase_keeps_original_list(client):
    _reversal_scenario(client)
    r = client.post("/goals/2/revoke", json={"second": 100})
    assert r.status_code == 201
    body = r.json()
    assert body["reversal"]["status"] == "pending"
    # 预览：剔除 G2 后，G3 会落到 B 头上（B 90 秒提前结束）
    assert body["preview_pending_releases"] == [
        {"penalty_id": 2, "player": "B", "released_second": 90,
         "reason": "goal", "goal_id": 3, "early_release": True}]
    # 期间仍可查原待放名单
    assert [i["instruction_id"] for i in pending(client)] == [2, 3]
    # 期间仍可确认离席
    r = confirm(client, 2, 105)
    assert r.status_code == 200
    assert r.json()["departure"]["early_release"] is True


def test_apply_reissues_and_rejects_old_numbers(client):
    _reversal_scenario(client)
    client.post("/goals/2/revoke", json={"second": 100})
    confirm(client, 2, 105)                # 改判生效前 B 已按原指令离场
    r = client.post("/reversals/1/apply", json={"second": 110})
    assert r.status_code == 200
    body = r.json()
    assert body["reversal"]["status"] == "applied"
    assert body["superseded_instruction_ids"] == [3]   # 指令3未确认 -> 作废
    assert body["new_instruction_ids"] == [4]          # 按新名单换发指令4(C)
    assert [i["instruction_id"] for i in body["pending_releases"]] == [4]
    # 旧号确认被退回
    r = confirm(client, 3, 111)
    assert r.status_code == 409
    # 新号可确认
    r = confirm(client, 4, 115)
    assert r.status_code == 200
    assert r.json()["departure"]["early_release"] is True


def test_confirmed_departures_survive_reversal(client):
    _reversal_scenario(client)
    client.post("/goals/2/revoke", json={"second": 100})
    confirm(client, 2, 105)
    client.post("/reversals/1/apply", json={"second": 110})
    confirm(client, 4, 115)
    deps = client.get("/departures").json()["departures"]
    # 三次离席照实保留：A@55、B@105（来自被撤销的进球也保留）、C@115
    assert [(d["player"], d["confirmed_second"]) for d in deps] == [
        ("A", 55), ("B", 105), ("C", 115)]
    assert all(d["early_release"] for d in deps)
    # 已确认离席的罚单不再发新指令：B 只有指令2，A 只有指令1
    instrs = client.get("/instructions").json()["instructions"]
    assert [i["instruction_id"] for i in instrs if i["penalty_id"] == 2] == [2]
    assert [i["instruction_id"] for i in instrs if i["penalty_id"] == 1] == [1]
    # 罚时重算结果：B 按原时刻 80 秒结束（事实保留）
    ps = {p["player"]: p for p in penalties(client)}
    assert ps["B"]["actual_end_second"] == 80 and ps["B"]["end_reason"] == "goal"
    assert ps["C"]["actual_end_second"] == 90


def test_reversal_validation(client):
    reg(client, "A", 0)
    goal(client, 10)
    goal(client, 20)
    assert client.post("/goals/99/revoke", json={}).status_code == 404
    client.post("/goals/1/revoke", json={"second": 30})
    # 已有待生效改判时不能再撤销别的进球
    assert client.post("/goals/2/revoke", json={"second": 31}).status_code == 409
    assert client.post("/reversals/1/apply", json={"second": 32}).status_code == 200
    # 重复生效 / 重复撤销
    assert client.post("/reversals/1/apply", json={}).status_code == 409
    assert client.post("/goals/1/revoke", json={}).status_code == 409
    assert client.post("/reversals/99/apply", json={}).status_code == 404


def test_revoked_goal_effect_fully_undone(client):
    reg(client, "A", 0)
    reg(client, "B", 10)
    goal(client, 50)                       # G1 误记 -> A 提前结束，指令1
    client.post("/goals/1/revoke", json={"second": 60})
    r = client.post("/reversals/1/apply", json={"second": 70})
    assert r.json()["new_instruction_ids"] == []   # A 恢复计时，无新指令
    assert pending(client) == []
    ps = {p["player"]: p for p in penalties(client)}
    assert ps["A"]["status"] == "active" and ps["A"]["scheduled_end_second"] == 120
    clock(client, 120)                     # A 正常到期 -> 新指令
    pl = pending(client)
    assert len(pl) == 1 and pl[0]["player"] == "A" and pl[0]["reason"] == "expired"


# ------------------------------------------------------------ 持久化

def test_frozen_penalty_requeued_then_started_keeps_start(client):
    """确认离席后的重算：罚单先排队、空位递补开始、再按冻结时刻结束。"""
    _reversal_scenario(client)
    client.post("/goals/2/revoke", json={"second": 100})
    confirm(client, 2, 105)
    client.post("/reversals/1/apply", json={"second": 110})
    confirm(client, 4, 115)                # C 确认离席 -> C 冻结（90 秒结束）
    reg(client, "D", 120)                  # 触发重算：C 在重算中先排队、50 秒递补
    ps = {p["player"]: p for p in penalties(client)}
    assert ps["C"]["start_second"] == 50   # 递补开始时刻不能丢
    assert ps["C"]["actual_end_second"] == 90
    assert ps["D"]["status"] == "active" and ps["D"]["scheduled_end_second"] == 240


def test_persistence_across_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("PENALTY_DB", str(tmp_path / "persist.db"))
    with TestClient(app) as c1:
        reg(c1, "A", 0)
        goal(c1, 10)                       # A 提前结束 -> 指令1
        confirm(c1, 1, 12)
    # 模拟重启：全新 TestClient，同一个 SQLite 文件
    with TestClient(app) as c2:
        st = c2.get("/state").json()
        assert st["second"] == 12
        ps = c2.get("/penalties").json()["penalties"]
        assert ps[0]["actual_end_second"] == 10 and ps[0]["end_reason"] == "goal"
        deps = c2.get("/departures").json()["departures"]
        assert deps[0]["confirmed_second"] == 12 and deps[0]["early_release"] is True
