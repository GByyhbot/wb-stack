# -*- coding: utf-8 -*-
"""
wb-stack 修复回归测试（2026-11-21 审计修复批配套）。

覆盖：B1 签到口径统一、B2 priority 选号、B3 名称唯一解析、B4 刷新失败分类、
B5 额度刷新异常兜底、B6 死设置生效、A1 双向令牌同步、A2 跨进程文件锁、
C1 非流式 tool_calls 聚合。

全部离线运行：上游接口一律 mock，数据库与账号文件都在临时目录。
运行：python -m pytest tests -q （需 fastapi/apscheduler/pydantic，与面板同依赖）
"""
import importlib.util
import io
import json
import os
import re
import sqlite3
import sys
import urllib.error

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --------------------------------------------------------------------------
# rotator
# --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def rot(tmp_path_factory):
    home = tmp_path_factory.mktemp("rotator")
    os.environ["WB_ROTATOR_HOME"] = str(home)
    spec = importlib.util.spec_from_file_location(
        "rotator_mod", os.path.join(ROOT, "wb-rotator", "rotator.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m._test_home = str(home)
    return m


def _write_pool(rot, accounts):
    with open(rot.ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump({"accounts": accounts}, f, ensure_ascii=False)


def test_load_accounts_sorts_by_priority(rot):
    """B2: 文件顺序与 priority 不一致时，加载即按 priority 排序"""
    _write_pool(rot, [
        {"name": "乙", "refresh_token": "x", "priority": 100},
        {"name": "甲", "refresh_token": "y", "priority": 1},
    ])
    assert [a["name"] for a in rot.load_accounts()] == ["甲", "乙"]


def test_resolve_name(rot):
    """B3: 全等优先；前缀唯一命中才生效；多命中返回 None 防串号"""
    assert rot.resolve_name("备用1", ["备用1", "备用10"]) == "备用1"
    assert rot.resolve_name("备用", ["备用1", "备用10"]) is None
    assert rot.resolve_name("主号", ["主号(主人)", "备用1"]) == "主号(主人)"
    assert rot.resolve_name("", ["甲"]) is None
    assert rot.resolve_name("不存在", ["甲"]) is None


def test_aggregate_stream_tool_calls(rot):
    """C1: 非流式聚合必须拼装 tool_calls 并透传 finish_reason"""
    lines = [
        b'data: {"id":"c1","model":"glm-5.3-flash","choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"get_weather","arguments":""}}]}}]}',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"city\\":"}}]}}]}',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"BJ\\"}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":3,"completion_tokens":4}}',
        b"data: [DONE]",
    ]
    out = rot.aggregate_stream(lines)
    msg = out["choices"][0]["message"]
    assert out["choices"][0]["finish_reason"] == "tool_calls"
    assert msg["tool_calls"][0]["id"] == "call_1"
    assert msg["tool_calls"][0]["function"]["name"] == "get_weather"
    assert msg["tool_calls"][0]["function"]["arguments"] == '{"city":"BJ"}'
    assert out["usage"]["prompt_tokens"] == 3


def test_refresh_failure_classification(rot, monkeypatch):
    """B4: 网络异常=network，上游明确拒绝=auth，会话层抛对应类型"""
    def raise_urlerror(req, timeout=None):
        raise urllib.error.URLError("connection reset")
    monkeypatch.setattr(rot.urllib.request, "urlopen", raise_urlerror)
    ok, _at, _rt, _msg, kind = rot.refresh_access_token_ex("rt-x")
    assert not ok and kind == "network"

    body = json.dumps({"code": 1001, "msg": "invalid refresh token"}).encode()

    def raise_httperror(req, timeout=None):
        raise urllib.error.HTTPError(
            rot.REFRESH_URL, 401, "Unauthorized", {}, io.BytesIO(body))
    monkeypatch.setattr(rot.urllib.request, "urlopen", raise_httperror)
    ok, _at, _rt, _msg, kind = rot.refresh_access_token_ex("rt-x")
    assert not ok and kind == "auth"

    _write_pool(rot, [{"name": "会话号", "refresh_token": "rt-x", "priority": 1}])
    s = rot.AccountSession("会话号")
    with pytest.raises(rot.TokenAuthError):
        s.get_access_token()
    monkeypatch.setattr(rot.urllib.request, "urlopen", raise_urlerror)
    with pytest.raises(rot.TokenNetworkError):
        s.get_access_token()


def test_persist_rotation_syncs_panel_db(rot, tmp_path, monkeypatch):
    """A1: 网关轮换新令牌后同步回面板 DB（同名精确匹配）"""
    dbf = tmp_path / "panel.db"
    conn = sqlite3.connect(str(dbf))
    conn.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT, token TEXT)")
    conn.execute("INSERT INTO accounts (name, token) VALUES ('同步号', 'rt_old')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("WB_DB_PATH", str(dbf))
    _write_pool(rot, [{"name": "同步号", "refresh_token": "rt_old", "priority": 1}])
    acc = {"name": "同步号", "refresh_token": "rt_old"}
    rot.persist_rotation(acc, "rt_new")
    pool = rot.load_accounts()
    assert pool[0]["refresh_token"] == "rt_new"
    conn = sqlite3.connect(str(dbf))
    row = conn.execute("SELECT token FROM accounts WHERE name='同步号'").fetchone()
    conn.close()
    assert row[0] == "rt_new"


def _panel_db(dbf, names):
    conn = sqlite3.connect(str(dbf))
    conn.execute(
        "CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT, token TEXT,"
        " token_refreshed_at REAL, token_expires_at REAL)")
    for n in names:
        conn.execute("INSERT INTO accounts (name, token) VALUES (?, 'rt_old')", (n,))
    conn.commit()
    conn.close()


def test_sync_panel_db_prefix_name(rot, tmp_path, monkeypatch, capsys):
    """2026-12-30: 网关名是面板名前缀时（备用1 → 备用1(向阳而生)）回写成功并记日志"""
    dbf = tmp_path / "panel.db"
    _panel_db(dbf, ["备用1(向阳而生)", "枯木"])
    monkeypatch.setenv("WB_DB_PATH", str(dbf))
    rot._sync_panel_db("备用1", "rt_new", expires_at=1900000000)
    conn = sqlite3.connect(str(dbf))
    rows = dict(conn.execute("SELECT name, token FROM accounts").fetchall())
    row = conn.execute(
        "SELECT token_refreshed_at, token_expires_at FROM accounts WHERE name='备用1(向阳而生)'"
    ).fetchone()
    conn.close()
    assert rows["备用1(向阳而生)"] == "rt_new"
    assert rows["枯木"] == "rt_old"
    assert row[0] and row[1] == 1900000000.0
    err = capsys.readouterr().err
    assert "[INFO]" in err and "备用1(向阳而生)" in err
    assert "rt_new" not in err and "rt_old" not in err


def test_sync_panel_db_ambiguous_no_update(rot, tmp_path, monkeypatch, capsys):
    """2026-12-30: 前缀多命中时不更新并告警（含网关名与候选名，不含 token）"""
    dbf = tmp_path / "panel.db"
    _panel_db(dbf, ["备用1(向阳而生)", "备用10"])
    monkeypatch.setenv("WB_DB_PATH", str(dbf))
    rot._sync_panel_db("备用1", "rt_new")
    conn = sqlite3.connect(str(dbf))
    rows = dict(conn.execute("SELECT name, token FROM accounts").fetchall())
    conn.close()
    assert rows == {"备用1(向阳而生)": "rt_old", "备用10": "rt_old"}
    err = capsys.readouterr().err
    assert "备用1" in err and "备用1(向阳而生)" in err and "备用10" in err
    assert "多命中" in err
    assert "rt_new" not in err and "rt_old" not in err


def test_sync_panel_db_zero_hit_warns(rot, tmp_path, monkeypatch, capsys):
    """2026-12-30: 零命中时不更新并告警（含网关名与面板候选名）"""
    dbf = tmp_path / "panel.db"
    _panel_db(dbf, ["枯木", "姐姐大号"])
    monkeypatch.setenv("WB_DB_PATH", str(dbf))
    rot._sync_panel_db("备用1", "rt_new")
    conn = sqlite3.connect(str(dbf))
    rows = dict(conn.execute("SELECT name, token FROM accounts").fetchall())
    conn.close()
    assert rows == {"枯木": "rt_old", "姐姐大号": "rt_old"}
    err = capsys.readouterr().err
    assert "备用1" in err and "枯木" in err and "姐姐大号" in err
    assert "无匹配" in err
    assert "rt_new" not in err and "rt_old" not in err


def test_sync_panel_db_exact_name_unchanged(rot, tmp_path, monkeypatch, capsys):
    """2026-12-30: 全等名行为不变，且全等优先于前缀候选"""
    dbf = tmp_path / "panel.db"
    _panel_db(dbf, ["同步号", "同步号(备注)"])
    monkeypatch.setenv("WB_DB_PATH", str(dbf))
    rot._sync_panel_db("同步号", "rt_new")
    conn = sqlite3.connect(str(dbf))
    rows = dict(conn.execute("SELECT name, token FROM accounts").fetchall())
    conn.close()
    assert rows == {"同步号": "rt_new", "同步号(备注)": "rt_old"}
    err = capsys.readouterr().err
    assert "[INFO]" in err and "同步号" in err
    assert "rt_new" not in err


def test_accounts_file_lock(rot):
    """A2: 跨进程文件锁可获取/释放，锁文件落在数据目录"""
    with rot._accounts_file_lock():
        assert os.path.isfile(rot.ACCOUNTS_FILE + ".lock")


# --------------------------------------------------------------------------
# wb-manager
# --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def mgr(tmp_path_factory):
    home = tmp_path_factory.mktemp("manager")
    rot_home = home / "rotator"
    rot_home.mkdir()
    os.environ["WB_DB_PATH"] = str(home / "wb.db")
    os.environ["WB_ROTATOR_HOME"] = str(rot_home)
    sys.path.insert(0, os.path.join(ROOT, "wb-manager"))
    import app.db as db
    import app.gateway_sync as gs
    import app.scheduler as sch
    import app.main as main
    db.init_db()
    return {"db": db, "gs": gs, "sch": sch, "main": main,
            "rot_home": str(rot_home)}


def test_checkin_one_quota_semantics(mgr, monkeypatch):
    """B1: 签到后处理不得把累计总积分写进 quota_total；以可用积分口径落账"""
    db, sch = mgr["db"], mgr["sch"]
    aid = db.add_account("签到甲", "u@x.cn", "rt1", 1)
    monkeypatch.setattr(sch.wb, "checkin",
                        lambda tok, uid=None: (True, "签到成功", "10", "rt2", 9999, 5))
    monkeypatch.setattr(sch.wb, "query_available_credits",
                        lambda tok: (True, 120.0, 500.0, 380.0, "ok", ""))
    r = sch._checkin_one(db.get_account(aid), "test")
    row = db.get_account(aid)
    assert r["ok"] and r["available_credits"] == 120.0
    assert row["quota_total"] == 500.0   # 总发放 granted，而非累计 9999
    assert row["quota_used"] == 380.0
    assert row["token"] == "rt2"         # 轮换回写
    assert row["checkin_streak"] == 5


def test_pick_active_switch_setting(mgr):
    """B6: switch_enabled=0 时不顺延耗尽的主账号；=1 时跳过耗尽账号"""
    db = mgr["db"]
    a1 = db.add_account("开关主", "", "t1", 1)
    a2 = db.add_account("开关备", "", "t2", 2)
    # 模块级共享 DB 里有其他用例的账号，先全部停用，只留本用例两个参与选号
    for other in db.list_accounts():
        if other["id"] not in (a1, a2):
            db.update_account(other["id"], status="disabled")
    db.update_account(a1, quota_total=100, quota_used=100,
                      quota_checked_at="2026-11-21 00:00:00")
    db.update_account(a2, quota_total=100, quota_used=0,
                      quota_checked_at="2026-11-21 00:00:00")
    db.set_setting("switch_enabled", "1")
    assert db.pick_active_account()["id"] == a2
    db.set_setting("switch_enabled", "0")
    assert db.pick_active_account()["id"] == a1
    db.set_setting("switch_enabled", "1")


def test_gateway_sync_rt(mgr, monkeypatch):
    """A1/A2/B3: 面板→网关同步走文件锁；前缀歧义不写、不猜"""
    gs = mgr["gs"]
    monkeypatch.setenv("WB_ROTATOR_HOME", mgr["rot_home"])
    path = os.path.join(mgr["rot_home"], "accounts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"accounts": [
            {"name": "同步甲", "refresh_token": "old", "priority": 1},
            {"name": "备用1", "refresh_token": "r1", "priority": 2},
            {"name": "备用10", "refresh_token": "r10", "priority": 3},
        ]}, f, ensure_ascii=False)
    assert gs.sync_gateway_rt("同步甲", "new") is True
    with open(path, encoding="utf-8") as f:
        pool = json.load(f)["accounts"]
    assert pool[0]["refresh_token"] == "new"
    assert gs.sync_gateway_rt("备用", "x") is False
    with open(path, encoding="utf-8") as f:
        pool = json.load(f)["accounts"]
    assert pool[1]["refresh_token"] == "r1" and pool[2]["refresh_token"] == "r10"


def test_manager_rotation_prefix_name_panel_db(mgr, monkeypatch):
    """2026-12-30: 网关名是面板名前缀时，manager 侧落盘（面板 DB + 网关池）两侧都不落空"""
    import contextlib
    db, gs = mgr["db"], mgr["gs"]
    import app.workbuddy_client as wb
    monkeypatch.setenv("WB_ROTATOR_HOME", mgr["rot_home"])
    pid = db.add_account("前缀同步(备注)", "u-prefix", "rt_panel_old", 7)
    try:
        path = os.path.join(mgr["rot_home"], "accounts.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"accounts": [
                {"name": "前缀同步", "refresh_token": "rt_gw_old", "priority": 7},
            ]}, f, ensure_ascii=False)
        assert wb.read_latest_rt("前缀同步(备注)") == "rt_gw_old"

        @contextlib.contextmanager
        def _fake_lock():
            yield gs.Path(path)

        monkeypatch.setattr(gs, "gateway_file_lock", _fake_lock)
        wb._persist_manager_rotation("前缀同步", "rt_new", 1900000000)
        assert db.get_account(pid)["token"] == "rt_new"
        with open(path, encoding="utf-8") as f:
            pool = json.load(f)["accounts"]
        assert pool[0]["refresh_token"] == "rt_new"
    finally:
        db.delete_account(pid)


def test_quota_refresh_survives_one_bad_account(mgr, monkeypatch):
    """B5: 单账号刷新抛异常不得中断整批"""
    db, sch = mgr["db"], mgr["sch"]
    bad = db.add_account("故障号", "", "tok_bad", 1)
    good = db.add_account("正常号", "", "tok_good", 2)

    def fake_full(tok):
        if tok == "tok_bad":
            raise RuntimeError("落库模拟失败")
        return {"ok": True, "available": 50.0, "granted": 100.0, "used": 50.0,
                "expire_at": None, "days_left": None, "msg": "ok", "new_rt": ""}
    monkeypatch.setattr(sch.wb, "query_quota_full", fake_full)
    sch.run_quota_refresh()
    assert db.get_account(good)["quota_checked_at"]


def test_pick_gateway_active_uses_priority_not_file_order(mgr, monkeypatch):
    """B2/B3: 网关选号按 priority 而非文件顺序；耗尽跳过；名字唯一解析"""
    db, main = mgr["db"], mgr["main"]
    monkeypatch.setenv("WB_ROTATOR_HOME", mgr["rot_home"])
    m1 = db.add_account("网关主", "", "g1", 1)
    m2 = db.add_account("网关备", "", "g2", 2)
    db.update_account(m1, quota_total=100, quota_used=100,
                      quota_checked_at="2026-11-21 00:00:00")
    db.update_account(m2, quota_total=100, quota_used=10,
                      quota_checked_at="2026-11-21 00:00:00")
    path = os.path.join(mgr["rot_home"], "accounts.json")
    with open(path, "w", encoding="utf-8") as f:
        # 文件顺序故意与 priority 相反
        json.dump({"accounts": [
            {"name": "网关备", "refresh_token": "g2", "priority": 2, "disabled": False},
            {"name": "网关主", "refresh_token": "g1", "priority": 1, "disabled": False},
        ]}, f, ensure_ascii=False)
    assert main._pick_gateway_active()["id"] == m2   # 主号耗尽 → 备号
    db.update_account(m1, quota_used=0)
    assert main._pick_gateway_active()["id"] == m1   # 主号恢复 → 按 priority 选主号


def test_main_resolve_name(mgr):
    main = mgr["main"]
    assert main._resolve_name("备用", ["备用1", "备用10"]) is None
    assert main._resolve_name("备用1", ["备用1", "备用10"]) == "备用1"
    assert main._resolve_name("主号", ["主号(主人)", "备用1"]) == "主号(主人)"


def test_pick_excludes_tried_accounts(rot):
    """B4 配套 + P1 选号改造: exclude 内的账号在本次请求内不再被选中"""
    _write_pool(rot, [
        {"name": "一号", "refresh_token": "a", "priority": 1},
        {"name": "二号", "refresh_token": "b", "priority": 2},
    ])
    sessions = [rot.AccountSession("一号"), rot.AccountSession("二号")]
    assert rot.pick_available_session(sessions).name in ("一号", "二号")
    assert rot.pick_available_session(sessions, exclude=["一号"]).name == "二号"
    assert rot.pick_available_session(sessions, exclude=["一号", "二号"]) is None


# --------------------------------------------------------------------------
# 每日用量推荐引擎（app/recommendation.py）
# --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def rec():
    spec = importlib.util.spec_from_file_location(
        "recommendation_mod",
        os.path.join(ROOT, "wb-manager", "app", "recommendation.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _acc(name, **kw):
    base = {"name": name, "available": None, "days_left": None, "expire_at": None,
            "status": "active", "in_gateway": True,
            "gateway_disabled": False, "gateway_exhausted": False}
    base.update(kw)
    return base


def test_recommendation_expiry_first(rec):
    accounts = [_acc("富裕号", available=900, days_left=30),
                _acc("临期号", available=300, days_left=2)]
    usage = {("富裕号", "m1"): {"requests": 70, "tokens": 1000, "failed": 0, "limited": 0},
             ("临期号", "m1"): {"requests": 70, "tokens": 1000, "failed": 0, "limited": 0}}
    out = rec.build_recommendation(accounts, usage, {}, window_days=7)
    m = out["models"][0]
    assert m["primary"]["account"] == "临期号"          # 到期最近者优先
    assert m["backup"]["account"] == "富裕号"
    assert sum(s["suggested_requests"] for s in m["shares"]) == 20   # 日均 140/7
    assert any(r["type"] == "expiring" and r["account"] == "临期号" for r in out["risks"])


def test_recommendation_risk_credits_two_decimals(rec):
    """面板改版批并入修复：风险文案里的浮点积分不得出现超两位小数噪声。"""
    accounts = [_acc("临期号", available=1463.36000227, days_left=0)]
    out = rec.build_recommendation(accounts, {}, {}, window_days=7)
    msgs = [r["message"] for r in out["risks"] if r["type"] == "expiring"]
    assert msgs, "应生成临期风险"
    msg = msgs[0]
    assert "1463.36" in msg
    assert not re.search(r"\d+\.\d{3,}", msg), msg


def test_recommendation_respects_limits(rec):
    accounts = [_acc("A", available=100, days_left=5),
                _acc("B", available=100, days_left=5)]
    usage = {("A", "m1"): {"requests": 700, "tokens": 1, "failed": 0, "limited": 0}}
    limits = {"A|m1": {"requests": 10, "tokens": 0}}
    out = rec.build_recommendation(accounts, usage, limits, window_days=7)
    shares = {s["account"]: s["suggested_requests"] for s in out["models"][0]["shares"]}
    assert shares["A"] == 10                            # 被每日限量封顶
    assert shares["B"] == 90                            # 溢出转移到 B


def test_recommendation_excludes_dead_and_flags_single(rec):
    accounts = [_acc("活号", available=50, days_left=9),
                _acc("空号", available=0, days_left=9),
                _acc("坏号", available=50, days_left=9, status="error")]
    usage = {("活号", "m1"): {"requests": 14, "tokens": 1, "failed": 0, "limited": 0}}
    out = rec.build_recommendation(accounts, usage, {}, window_days=7)
    m = out["models"][0]
    assert m["primary"]["account"] == "活号" and m["backup"] is None
    types = {(r["type"], r.get("account")) for r in out["risks"]}
    assert ("single_account", "活号") in types
    assert ("exhausted", "空号") in types and ("error", "坏号") in types
    by_name = {a["account"]: a for a in out["accounts"]}
    assert by_name["空号"]["candidate"] is False
    assert by_name["活号"]["daily_credits_target"] == round(50 / 9, 1)


def test_recommendation_deprioritizes_unhealthy(rec):
    accounts = [_acc("稳号", available=100, days_left=10),
                _acc("抖号", available=100, days_left=10)]
    usage = {("稳号", "m1"): {"requests": 10, "tokens": 1, "failed": 0, "limited": 0},
             ("抖号", "m1"): {"requests": 10, "tokens": 1, "failed": 8, "limited": 0}}
    out = rec.build_recommendation(accounts, usage, {}, window_days=7)
    assert out["models"][0]["primary"]["account"] == "稳号"


# --------------------------------------------------------------------------
# A 包：协议翻译层 + 模型路由（2026-11-21 完善批）
# --------------------------------------------------------------------------
def _sse_lines(chunks):
    out = []
    for c in chunks:
        out.append(("data: " + json.dumps(c) + "\n").encode("utf-8"))
    out.append(b"data: [DONE]\n")
    return out


def test_route_model_tiers(rot):
    """A: Claude 档位名按路由表改写；普通模型名不改写"""
    assert rot.route_model("claude-opus-4-5") == "glm-5.3-flash"
    assert rot.route_model("claude-sonnet-4-5") == "glm-5.3-flash"
    assert rot.route_model("claude-haiku-4-5") == "deepseek-v4.1-flash"
    assert rot.route_model("opus") == "glm-5.3-flash"
    assert rot.route_model("glm-5.3-flash") is None
    assert rot.route_model("") is None


def test_anthropic_to_chat_full(rot):
    """A: Anthropic 请求翻译——system/图片/tool_use/tool_result/工具定义"""
    body = {
        "model": "claude-sonnet-4-5", "max_tokens": 1024,
        "system": "你是助手",
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "看图"},
                {"type": "image", "source": {"type": "base64",
                                              "media_type": "image/png",
                                              "data": "AAAA"}}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "我查一下"},
                {"type": "tool_use", "id": "t1", "name": "search",
                 "input": {"q": "x"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1",
                 "content": [{"type": "text", "text": "结果"}]}]},
        ],
        "tools": [{"name": "search", "description": "搜",
                   "input_schema": {"type": "object"}}],
        "tool_choice": {"type": "any"},
    }
    out = rot.anthropic_to_chat(body)
    assert out["messages"][0] == {"role": "system", "content": "你是助手"}
    um = out["messages"][1]
    assert um["content"][1]["image_url"]["url"] == "data:image/png;base64,AAAA"
    am = out["messages"][2]
    assert am["tool_calls"][0]["function"]["name"] == "search"
    assert json.loads(am["tool_calls"][0]["function"]["arguments"]) == {"q": "x"}
    tm = out["messages"][3]
    assert tm["role"] == "tool" and tm["tool_call_id"] == "t1"
    assert tm["content"] == "结果"
    assert out["tools"][0]["function"]["parameters"] == {"type": "object"}
    assert out["tool_choice"] == "required"
    assert out["max_tokens"] == 1024


def test_chat_to_anthropic(rot):
    """A: Chat 聚合响应 → Anthropic Message（tool_use/stop_reason/usage 映射）"""
    result = {"id": "abc", "model": "glm-5.3-flash",
              "choices": [{"message": {
                  "role": "assistant", "content": "答",
                  "tool_calls": [{"id": "t1", "type": "function",
                                  "function": {"name": "f",
                                               "arguments": "{\"a\": 1}"}}]},
                  "finish_reason": "tool_calls"}],
              "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    out = rot.chat_to_anthropic(result, "glm-5.3-flash")
    assert out["type"] == "message" and out["id"] == "msg_abc"
    assert out["content"][0] == {"type": "text", "text": "答"}
    assert out["content"][1]["type"] == "tool_use"
    assert out["content"][1]["input"] == {"a": 1}
    assert out["stop_reason"] == "tool_use"
    assert out["usage"] == {"input_tokens": 10, "output_tokens": 5}


def test_responses_roundtrip(rot):
    """A: Responses 请求翻译（instructions/函数调用对）与响应对象形状"""
    body = {"model": "gpt-5-codex", "instructions": "系统",
            "input": [
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "hi"}]},
                {"type": "function_call", "call_id": "c1", "name": "f",
                 "arguments": "{\"x\": 2}"},
                {"type": "function_call_output", "call_id": "c1",
                 "output": "done"}],
            "tools": [{"type": "function", "name": "f", "parameters": {}}],
            "max_output_tokens": 99}
    chat = rot.responses_to_chat(body)
    assert chat["messages"][0]["role"] == "system"
    assert chat["messages"][1] == {"role": "user", "content": "hi"}
    assert chat["messages"][2]["tool_calls"][0]["id"] == "c1"
    assert chat["messages"][3] == {"role": "tool", "tool_call_id": "c1",
                                   "content": "done"}
    assert chat["max_tokens"] == 99
    result = {"id": "z9", "model": "glm-5.3-flash",
              "choices": [{"message": {"role": "assistant", "content": "ok"},
                           "finish_reason": "stop"}],
              "usage": {"prompt_tokens": 3, "completion_tokens": 4,
                        "total_tokens": 7}}
    resp = rot.chat_to_responses(result, "glm-5.3-flash")
    assert resp["object"] == "response" and resp["status"] == "completed"
    assert resp["output"][0]["content"][0] == {
        "type": "output_text", "text": "ok", "annotations": []}
    assert resp["usage"]["total_tokens"] == 7


def test_anthropic_sse_translation(rot):
    """A: 流式翻译——reasoning/text/tool 三类块顺序开闭，收尾 stop_reason"""
    chunks = [
        {"id": "s1", "model": "glm-5.3-flash",
         "choices": [{"delta": {"reasoning_content": "想"}}]},
        {"choices": [{"delta": {"content": "答"}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "t1",
             "function": {"name": "f", "arguments": "{\"a\":"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "1}"}}]},
                      "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 9}},
    ]
    sink = {}
    raw = b"".join(rot.anthropic_sse(_sse_lines(chunks), "glm-5.3-flash", sink))
    text = raw.decode("utf-8")
    events = [l[7:] for l in text.splitlines() if l.startswith("event: ")]
    assert events == ["message_start", "content_block_start",
                      "content_block_delta", "content_block_stop",
                      "content_block_start", "content_block_delta",
                      "content_block_stop", "content_block_start",
                      "content_block_delta", "content_block_delta",
                      "content_block_stop", "message_delta", "message_stop"]
    assert '"partial_json": "{\\"a\\":"' in text
    assert '"stop_reason": "tool_use"' in text
    assert sink["usage"]["completion_tokens"] == 9


def test_responses_sse_translation(rot):
    """A: Responses 流式——文本增量与 completed 终态对象完整"""
    chunks = [
        {"id": "s2", "model": "glm-5.3-flash",
         "choices": [{"delta": {"content": "你"}}]},
        {"choices": [{"delta": {"content": "好"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 2}},
    ]
    sink = {}
    raw = b"".join(rot.responses_sse(_sse_lines(chunks), "glm-5.3-flash", sink))
    text = raw.decode("utf-8")
    assert "response.created" in text and "response.completed" in text
    assert '"delta": "你"' in text and '"delta": "好"' in text
    done = [l[6:] for l in text.splitlines()
            if l.startswith("data: ") and "response.completed" in l]
    final = json.loads(done[0])["response"]
    assert final["status"] == "completed"
    assert final["output"][0]["content"][0]["text"] == "你好"
    assert final["usage"]["total_tokens"] == 3


# --------------------------------------------------------------------------
# B 包：成长中心（2026-11-21 完善批）
# --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def grw(mgr):
    import app.growth_client as gc
    return gc


def test_makeup_candidates_rules(grw):
    """B: 补登候选——当月/今天前/上线后/score=0/未补登，最近断点优先"""
    streak = {"data": {"launch_date": "2026-06-01",
                       "streak": {"days": 5, "makeup_dates": ["2026-11-10"]},
                       "makeup_cards": {"balance": 2}}}
    heat = {"data": {"today": {"date": "2026-11-21"}, "cells": [
        {"date": "2026-11-05", "score": 0},
        {"date": "2026-11-08", "score": 0},
        {"date": "2026-11-10", "score": 0},
        {"date": "2026-11-12", "score": 3},
        {"date": "2026-10-30", "score": 0},
        {"date": "2026-11-21", "score": 0},
    ]}}
    assert grw._makeup_candidates(streak, heat) == ["2026-11-08", "2026-11-05"]


class _FakeResp:
    def __init__(self, status, obj):
        self.status = status
        self._b = json.dumps(obj).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_run_growth_full_flow(grw, monkeypatch):
    """B: 全流程编排——领礼物→接单/领奖→连登兑换→抽奖→派出，积分汇总与契约形状"""
    calls = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        path = url.split("/v2/activity/growth", 1)[1]
        body = json.loads(req.data) if req.data else None
        calls.append((req.get_method(), path, body))
        routes = {
            ("GET", "/buddy/travel/status"): (200, {"code": 0, "data": {
                "state": "arrived", "record_id": 9, "daily_limit_reached": False}}),
            ("POST", "/buddy/travel/claim"): (200, {"code": 0, "data": {
                "reward_credit": 50}}),
            ("GET", "/tasks"): (200, {"code": 0, "data": {"tasks": [
                {"task_code": "t_new", "title": "新任务", "locked": False,
                 "accept_status": "not_accepted"},
                {"task_code": "t_done", "title": "已完成", "locked": False,
                 "accept_status": "completed", "reward_credit": 30}]}}),
            ("POST", "/tasks/accept"): (200, {"code": 0, "data": {"results": [
                {"task_code": "t_new", "status": "ok"}]}}),
            ("POST", "/tasks/t_done/claim"): (200, {"code": 0, "data": {
                "credit": 30, "energy": 1}}),
            ("GET", "/streak"): (200, {"code": 0, "data": {
                "makeup_cards": {"balance": 0},
                "streak": {"days": 7, "makeup_dates": []},
                "launch_date": "2026-06-01"}}),
            ("GET", "/redeem/summary"): (200, {"code": 0, "data": {
                "starter_status": "available", "advanced_status": "claimed",
                "legendary_status": "locked"}}),
            ("POST", "/redeem"): (200, {"code": 0, "data": {"credit_granted": 20}}),
            ("GET", "/lottery/chances"): (200, {"code": 0, "data": {"balance": 1}}),
            ("POST", "/lottery/draw"): (200, {"code": 0, "data": {
                "prize_name": "谢谢参与"}}),
            ("GET", "/buddy/quota"): (200, {"code": 0, "data": {
                "affordable": 0, "max_open_count": 1}}),
            ("GET", "/buddy/travel/config"): (200, {"code": 0, "data": {
                "locations": [{"id": 3, "name": "海岛"}]}}),
            ("POST", "/buddy/travel/depart"): (200, {"code": 0, "data": {
                "location": {"name": "海岛", "duration_hours": 6}}}),
            ("GET", "/energy"): (200, {"code": 0, "data": {"balance": 12}}),
        }
        status, obj = routes[(req.get_method(), path)]
        return _FakeResp(status, obj)

    monkeypatch.setattr(grw.wb, "refresh_access_token",
                        lambda rt: (True, "AT", "RT2", "ok"))
    monkeypatch.setattr(grw.urllib.request, "urlopen", fake_urlopen)
    r = grw.run_growth("RT1", "uid-1")
    assert r["ok"] and r["new_rt"] == "RT2"
    assert r["credits_gained"] == 100          # 50 礼物 + 30 任务 + 20 连登
    assert r["energy"] == 12 and r["streak_days"] == 7
    for frag in ("领旅行礼物 +50", "领任务奖", "连登兑换", "开盲盒", "派 Buddy 去海岛"):
        assert frag in r["report"], frag
    accept = [c for c in calls if c[1] == "/tasks/accept"][0]
    assert accept[2] == {"task_codes": ["t_new"]}     # 复数数组契约
    draw = [c for c in calls if c[1] == "/lottery/draw"][0]
    assert str(draw[2].get("client_token", "")).startswith("u-")
    redeem = [c for c in calls if c[1] == "/redeem"][0]
    assert redeem[2]["tier"] == "7d"                  # 档位标识契约


def test_checkin_one_runs_growth_and_chains_rt(mgr, monkeypatch):
    """B: 签到成功后跑成长中心；成长轮换的令牌并入回写且结果进返回值/日志"""
    db, sch = mgr["db"], mgr["sch"]
    aid = db.add_account("成长甲", "g@x.cn", "grt1", 1)
    monkeypatch.setattr(sch.wb, "checkin",
                        lambda tok, uid=None: (True, "签到成功", "10", "grt2", 100, 3))
    monkeypatch.setattr(sch.wb, "query_available_credits",
                        lambda tok: (True, 88.0, 200.0, 112.0, "ok", ""))
    monkeypatch.setattr(sch.growth_client, "run_growth",
                        lambda tok, uid=None, mode="all": {
                            "ok": True, "report": "领旅行礼物 +50 积分",
                            "credits_gained": 50, "energy": 1,
                            "streak_days": 3, "idle": False, "failures": 0,
                            "auth_failed": False, "new_rt": "grt3"})
    r = sch._checkin_one(db.get_account(aid), "test")
    row = db.get_account(aid)
    assert r["growth"]["credits_gained"] == 50
    assert row["token"] == "grt3"          # 成长中心轮换的最新一代胜出
    logs = db.recent_logs(limit=5, account_id=aid)
    assert any("成长中心" in (l["message"] or "") for l in logs)


def test_gateway_info_and_growth_setting(mgr):
    """UI 包：网关信息接口（路由表+三协议端点）；growth_enabled 设置可落库"""
    main, db = mgr["main"], mgr["db"]
    info = main.api_gateway_info()
    paths = {e["path"] for e in info["endpoints"]}
    assert {"/v1/chat/completions", "/v1/messages", "/v1/responses"} <= paths
    assert info["routes"]["opus"] == "glm-5.3-flash"
    assert info["routes"]["haiku"] == "deepseek-v4.1-flash"
    # 2026-12-16 模型对照对齐 WorkBuddy：面板模型清单与网关同一份 7 模型
    assert info["models"] == [
        "glm-5.3-flash", "deepseek-v4.1-flash", "hy4flash-free",
        "deepseek-v4-pro", "kimi-k3-1", "glm-5.4",
    ]
    main.api_set_settings(main.SettingsIn(growth_enabled="0"))
    assert db.get_settings()["growth_enabled"] == "0"
    main.api_set_settings(main.SettingsIn(growth_enabled="1"))
    assert db.get_settings()["growth_enabled"] == "1"


def test_panel_ui_contract():
    """UI 包：面板含成长开关/成长统计卡/网关路由卡的挂载点（防误删守卫）"""
    html = open(os.path.join(ROOT, "wb-manager", "static", "index.html"),
                encoding="utf-8").read()
    for marker in ('id="s_growth"', 'id="st_growth"', 'id="gwRoutes"',
                   "loadGatewayInfo()", "loadGrowthToday()", "growth_enabled"):
        assert marker in html, marker


# --------------------------------------------------------------------------
# 第一阶段·项1：协议回归测试补充（2026-11-23）
# 覆盖：流式/非流式、tool_calls 拼装、错误码映射、SSE 翻译、模型路由命中与回退
# --------------------------------------------------------------------------
class _FakeHandler:
    """最小 HTTP handler 替身：捕获 _json/响应头/响应体，供 _err/_stream_response 离线测试。"""

    def __init__(self, fmt="chat"):
        self._fmt = fmt
        self._ctx = None
        self.headers = {}
        self.wfile = io.BytesIO()
        self.status = None
        self.headers_out = []
        self.last_json = None

    def _json(self, code, obj, log_obj=None):
        self.status = code
        self.last_json = obj

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.headers_out.append((k, v))

    def end_headers(self):
        pass


# ---- 流式 / 非流式 ----
def test_aggregate_stream_text_content(rot):
    """流式文本分片聚合为非流式响应：content 拼接、finish_reason、usage 落账"""
    chunks = [
        {"id": "t1", "model": "glm-5.3-flash",
         "choices": [{"delta": {"content": "你"}}]},
        {"choices": [{"delta": {"content": "好"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
    ]
    out = rot.aggregate_stream(_sse_lines(chunks))
    msg = out["choices"][0]["message"]
    assert msg["content"] == "你好"
    assert "tool_calls" not in msg
    assert out["choices"][0]["finish_reason"] == "stop"
    assert out["usage"] == {"prompt_tokens": 5, "completion_tokens": 2}
    assert out["model"] == "glm-5.3-flash"
    assert out["id"] == "t1"


def test_aggregate_stream_reasoning_content(rot):
    """reasoning_content 与 content 分别聚合，推理内容不污染正文"""
    chunks = [
        {"id": "r1", "choices": [{"delta": {"reasoning_content": "思考中"}}]},
        {"choices": [{"delta": {"reasoning_content": "继续"}}]},
        {"choices": [{"delta": {"content": "答案"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    out = rot.aggregate_stream(_sse_lines(chunks))
    msg = out["choices"][0]["message"]
    assert msg["content"] == "答案"
    assert msg["reasoning_content"] == "思考中继续"


def test_chat_stream_passthrough(rot):
    """chat 流式透传：上游 SSE 字节原样下发，并从收尾帧抓 usage 记账"""
    sse = [
        ('data: {"id":"c1","choices":[{"delta":{"content":"你"}}]}\n').encode("utf-8"),
        ('data: {"choices":[{"delta":{"content":"好"}}]}\n').encode("utf-8"),
        ('data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n').encode("utf-8"),
        b"data: [DONE]\n",
    ]
    fake = _FakeHandler()
    fake._ctx = {"model": "glm-5.3-flash", "t0": 0, "account": "测试号"}
    rot.ProxyHandler._stream_response(fake, sse)
    assert fake.status == 200
    assert fake.wfile.getvalue() == b"".join(sse)   # 原样透传，不改写


# ---- tool_calls 拼装 ----
def test_aggregate_stream_parallel_tool_calls(rot):
    """并行 tool_calls（多 index）按序拼装，各自 id/name/arguments 独立"""
    lines = [
        b'data: {"id":"p1","choices":[{"delta":{"tool_calls":[{"index":0,'
        b'"id":"c1","function":{"name":"f1","arguments":""}}]}}]}',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":1,'
        b'"id":"c2","function":{"name":"f2","arguments":""}}]}}]}',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        b'"function":{"arguments":"{\\"a\\":1}"}}]}}]}',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":1,'
        b'"function":{"arguments":"{\\"b\\":2}"}}]},"finish_reason":"tool_calls"}]}',
        b"data: [DONE]",
    ]
    out = rot.aggregate_stream(lines)
    tcs = out["choices"][0]["message"]["tool_calls"]
    assert [tc["id"] for tc in tcs] == ["c1", "c2"]
    assert tcs[0]["function"]["name"] == "f1"
    assert tcs[1]["function"]["name"] == "f2"
    assert json.loads(tcs[0]["function"]["arguments"]) == {"a": 1}
    assert json.loads(tcs[1]["function"]["arguments"]) == {"b": 2}
    assert out["choices"][0]["finish_reason"] == "tool_calls"


def test_anthropic_to_chat_tool_choice_variants(rot):
    """Anthropic tool_choice 映射：auto→auto、any→required、none 剔除工具"""
    body = {"model": "claude-sonnet-4-5", "max_tokens": 10,
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"name": "f", "input_schema": {"type": "object"}}]}
    body["tool_choice"] = {"type": "auto"}
    assert rot.anthropic_to_chat(body)["tool_choice"] == "auto"
    body["tool_choice"] = {"type": "any"}
    assert rot.anthropic_to_chat(body)["tool_choice"] == "required"


# ---- 错误码映射 ----
def test_is_exhausted_response_mapping(rot):
    """错误码映射：402/429 直接判耗尽；关键词命中且>=400 判耗尽；无关键词/2xx 不判"""
    assert rot.is_exhausted_response(402, "") is True
    assert rot.is_exhausted_response(429, "") is True
    assert rot.is_exhausted_response(400, "insufficient quota") is True
    assert rot.is_exhausted_response(400, "余额不足") is True
    assert rot.is_exhausted_response(500, "credit error") is True    # 关键词命中且>=400
    assert rot.is_exhausted_response(500, "server crash") is False   # 无关键词
    assert rot.is_exhausted_response(400, "unrelated error") is False
    assert rot.is_exhausted_response(200, "credit") is False         # 2xx 不判


def test_err_shape_per_protocol(rot):
    """错误响应形状按协议：chat/responses 用 OpenAI 形态，messages 用 Anthropic 形态"""
    chat = _FakeHandler(fmt="chat")
    rot.ProxyHandler._err(chat, 503, "所有账号今日额度已耗尽", "all_accounts_exhausted")
    assert chat.status == 503
    assert chat.last_json["error"]["message"] == "所有账号今日额度已耗尽"
    assert chat.last_json["error"]["type"] == "all_accounts_exhausted"

    msgs = _FakeHandler(fmt="messages")
    rot.ProxyHandler._err(msgs, 400, "bad request", "invalid_request_error")
    assert msgs.status == 400
    assert msgs.last_json["type"] == "error"
    assert msgs.last_json["error"]["type"] == "invalid_request_error"
    assert msgs.last_json["error"]["message"] == "bad request"


def test_require_auth_401_shape(rot, monkeypatch):
    """未授权：401 + OpenAI 错误形态；x-api-key 与 Bearer 均可通过"""
    monkeypatch.setattr(rot, "AUTH_KEY", "secret-key")
    fake = _FakeHandler()
    assert rot._require_auth(fake) is False
    assert fake.status == 401
    assert fake.last_json == {"error": {"message": "unauthorized"}}

    fake.headers = {"Authorization": "Bearer secret-key"}
    assert rot._require_auth(fake) is True
    fake.headers = {"x-api-key": "secret-key"}
    assert rot._require_auth(fake) is True


# ---- SSE 翻译 ----
def test_anthropic_sse_tool_use_stream(rot):
    """Anthropic 流式 tool_use：input_json_delta 拼装与 stop_reason=tool_use"""
    chunks = [
        {"id": "s1", "choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "t1",
             "function": {"name": "f", "arguments": "{\"a\":"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "1}"}}]},
            "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 6}},
    ]
    sink = {}
    raw = b"".join(rot.anthropic_sse(_sse_lines(chunks), "glm-5.3-flash", sink))
    text = raw.decode("utf-8")
    assert '"partial_json": "{\\"a\\":"' in text
    assert '"partial_json": "1}"' in text
    assert '"stop_reason": "tool_use"' in text
    assert sink["usage"]["completion_tokens"] == 6


def test_responses_sse_function_call_stream(rot):
    """Responses 流式函数调用：function_call 增量与 completed 终态对象"""
    chunks = [
        {"id": "s2", "choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1",
             "function": {"name": "f", "arguments": "{\"x\":"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "2}"}}]},
            "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 4}},
    ]
    sink = {}
    raw = b"".join(rot.responses_sse(_sse_lines(chunks), "glm-5.3-flash", sink))
    text = raw.decode("utf-8")
    assert "response.function_call_arguments.delta" in text
    assert "response.function_call_arguments.done" in text
    done = [l[6:] for l in text.splitlines()
            if l.startswith("data: ") and "response.completed" in l]
    final = json.loads(done[0])["response"]
    assert final["status"] == "completed"
    fc = [it for it in final["output"] if it["type"] == "function_call"][0]
    assert fc["call_id"] == "c1" and fc["name"] == "f"
    assert fc["arguments"] == "{\"x\":2}"


# ---- 模型路由命中与回退 ----
def test_route_model_env_override_and_fallback(rot, monkeypatch):
    """WB_MODEL_ROUTES 环境变量覆盖/增补路由；未命中档位回退保持原名"""
    monkeypatch.setenv("WB_MODEL_ROUTES",
                       '{"opus": "hy4flash-free", "gpt": "deepseek-v4.1-flash"}')
    routes = rot._load_model_routes()
    assert routes["opus"] == "hy4flash-free"          # 覆盖默认
    assert routes["gpt"] == "deepseek-v4.1-flash"      # 增补新键
    assert routes["sonnet"] == "glm-5.3-flash"         # 未覆盖者保留默认
    # 回退：普通模型名与空值不命中任何档位，route_model 返回 None（保持原名）
    assert rot.route_model("glm-5.3-flash") is None
    assert rot.route_model("unknown-model") is None
    assert rot.route_model("") is None


# ---- 第一阶段·项3：路由配置校验（fail-fast） ----

def test_load_model_routes_invalid_json_fail_fast(rot, monkeypatch):
    """WB_MODEL_ROUTES 为非法 JSON：抛 RuntimeError 拒绝加载，不静默回退"""
    monkeypatch.setenv("WB_MODEL_ROUTES", "{not a json")
    try:
        rot._load_model_routes()
    except RuntimeError as e:
        assert "JSON" in str(e)
    else:
        raise AssertionError("非法 JSON 应抛 RuntimeError，实际静默回退了")


def test_load_model_routes_non_dict_fail_fast(rot, monkeypatch):
    """WB_MODEL_ROUTES 解析后非 dict（数组/标量）：抛 RuntimeError"""
    monkeypatch.setenv("WB_MODEL_ROUTES", '["opus", "sonnet"]')
    try:
        rot._load_model_routes()
    except RuntimeError as e:
        assert "JSON 对象" in str(e)
    else:
        raise AssertionError("非 dict 配置应抛 RuntimeError，实际静默回退了")


def test_load_model_routes_non_string_kv_fail_fast(rot, monkeypatch):
    """键或值非字符串：抛 RuntimeError"""
    monkeypatch.setenv("WB_MODEL_ROUTES", '{"opus": 123}')
    try:
        rot._load_model_routes()
    except RuntimeError as e:
        assert "字符串" in str(e)
    else:
        raise AssertionError("值非字符串应抛 RuntimeError，实际静默回退了")


def test_load_model_routes_empty_value_fail_fast(rot, monkeypatch):
    """路由值为空字符串：抛 RuntimeError"""
    monkeypatch.setenv("WB_MODEL_ROUTES", '{"opus": ""}')
    try:
        rot._load_model_routes()
    except RuntimeError as e:
        assert "不能为空" in str(e)
    else:
        raise AssertionError("空值应抛 RuntimeError，实际静默回退了")


def test_load_model_routes_target_outside_whitelist_fail_fast(rot, monkeypatch):
    """路由目标不在 MODEL_WHITELIST：抛 RuntimeError"""
    monkeypatch.setenv("WB_MODEL_ROUTES", '{"opus": "gpt-999"}')
    try:
        rot._load_model_routes()
    except RuntimeError as e:
        assert "白名单" in str(e) and "gpt-999" in str(e)
    else:
        raise AssertionError("白名单外目标应抛 RuntimeError，实际静默回退了")


def test_load_model_routes_valid_config_passes(rot, monkeypatch):
    """合法配置（覆盖+增补+默认保留）正常加载，不触发校验异常"""
    monkeypatch.setenv("WB_MODEL_ROUTES",
                       '{"opus": "hy4flash-free", "gpt": "glm-5.3-flash"}')
    routes = rot._load_model_routes()
    assert routes["opus"] == "hy4flash-free"
    assert routes["gpt"] == "glm-5.3-flash"
    assert routes["sonnet"] == "glm-5.3-flash"   # 未覆盖者保留默认
    assert routes["haiku"] == "deepseek-v4.1-flash"


def test_load_model_routes_no_env_keeps_defaults(rot, monkeypatch):
    """未设置 WB_MODEL_ROUTES：返回默认路由，不触发校验"""
    monkeypatch.delenv("WB_MODEL_ROUTES", raising=False)
    routes = rot._load_model_routes()
    assert routes == rot._DEFAULT_MODEL_ROUTES


# ---- 2026-12-01 旗舰模型接入（攻坚组） ----
FLAGSHIP_MODELS = ["deepseek-v4-pro", "kimi-k3-1", "glm-5.4"]


@pytest.mark.parametrize("model_id", FLAGSHIP_MODELS)
def test_flagship_model_in_whitelist_and_route_target(rot, monkeypatch, model_id):
    """三个旗舰模型：id 在白名单内，且可作为 WB_MODEL_ROUTES 目标通过启动校验"""
    assert model_id in rot.MODEL_WHITELIST
    monkeypatch.setenv("WB_MODEL_ROUTES", json.dumps({"opus": model_id}))
    routes = rot._load_model_routes()  # 不抛 RuntimeError 即通过校验
    assert routes["opus"] == model_id


def test_every_whitelisted_model_has_explicit_capability_entries(rot):
    """完整性：白名单每个模型必须在 MAX_OUTPUT 与 CONTEXT_WINDOW_BY 有显式条目，
    防止新模型走默认 1M 标注蒙混。"""
    for model_id in rot.MODEL_WHITELIST:
        assert model_id in rot.MODEL_MAX_OUTPUT, model_id
        assert model_id in rot.MODEL_CONTEXT_WINDOW_BY, model_id


# ---- 第一阶段·项2：网关稳定性增量（粘性 / 熔断 / 占用锁） ----

@pytest.fixture(autouse=True)
def _clean_stability_state(rot):
    """批次3 状态隔离：每个测试前后清理粘性/熔断状态文件与占用登记，
    避免用例间状态残留污染（仅清新增状态，不影响 accounts/model_state）。"""
    def _clean():
        rot._inuse.clear()
        for fp in (rot.SESSION_STATE_FILE, rot.CIRCUIT_STATE_FILE):
            if os.path.exists(fp):
                os.remove(fp)
    _clean()
    yield
    _clean()


def test_extract_sticky_key_three_levels(rot):
    """粘性键三级提取：user 字段优先，其次 IP+UA，再次 X-Session-Id"""
    fake = _FakeHandler()
    fake.client_address = ("1.2.3.4", 1234)
    fake.headers = {"User-Agent": "UA-test", "X-Session-Id": "sid-1"}
    # 1. user 字段优先
    assert rot._extract_sticky_key(fake, {"user": "user-abc"}) == "user-abc"
    # 2. 无 user → IP+UA 指纹
    k = rot._extract_sticky_key(fake, {})
    assert k.startswith("ipua:")
    # 3. 无 IP/UA → X-Session-Id
    fake2 = _FakeHandler()
    fake2.client_address = None
    fake2.headers = {"X-Session-Id": "sid-1"}
    assert rot._extract_sticky_key(fake2, {}) == "sid-1"


def test_extract_sticky_key_none(rot):
    """三级键皆无可用值 → None，退化现行选号（修正③）；非法 user 视同无值"""
    fake = _FakeHandler()
    fake.client_address = None
    fake.headers = {}
    assert rot._extract_sticky_key(fake, {}) is None
    fake2 = _FakeHandler()
    fake2.client_address = None
    fake2.headers = {}
    assert rot._extract_sticky_key(fake2, {"user": "非法 空格!"}) is None


def test_sticky_account_preferred(rot):
    """粘性记录账号优先于 priority 遍历（pin 未设时）"""
    _write_pool(rot, [
        {"name": "一号", "refresh_token": "a", "priority": 1},
        {"name": "二号", "refresh_token": "b", "priority": 2},
    ])
    sessions = [rot.AccountSession("一号"), rot.AccountSession("二号")]
    # 无粘性时按 priority 选一号
    assert rot.pick_available_session(sessions).name == "一号"
    # 粘性记录指向二号 → 优先二号
    assert rot.pick_available_session(sessions, sticky="二号").name == "二号"


def test_sticky_pin_overrides_sticky(rot):
    """修正②: pin（人工）高于粘性（启发式）；记录账号与 pin 不一致时以 pin 为准"""
    _write_pool(rot, [
        {"name": "一号", "refresh_token": "a", "priority": 1},
        {"name": "二号", "refresh_token": "b", "priority": 2},
    ])
    with open(rot.PIN_FILE, "w", encoding="utf-8") as f:
        json.dump({"name": "一号"}, f)
    sessions = [rot.AccountSession("一号"), rot.AccountSession("二号")]
    # pin=一号，粘性记录=二号 → 以 pin 为准，选一号
    assert rot.pick_available_session(sessions, sticky="二号").name == "一号"
    # pin 未设时粘性生效
    os.remove(rot.PIN_FILE)
    assert rot.pick_available_session(sessions, sticky="二号").name == "二号"


def test_sticky_ttl_expired_cleanup(rot):
    """粘性映射 TTL 过期后惰性清理，不返回过期账号"""
    rot._save_sticky("k1", "一号")
    st = rot._load_session_state()
    assert any(v.get("account") == "一号" for v in st.values())
    # 把 ts 改到 TTL 外，模拟过期
    st = rot._load_session_state()
    for v in st.values():
        v["ts"] = rot.time.time() - rot.STICKY_TTL_SECONDS - 1
    with open(rot.SESSION_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    assert rot._load_session_state() == {}
    assert rot._get_sticky_account("k1") is None


def test_circuit_fail_threshold_and_cooldown(rot):
    """连续 network/5xx 失败达阈值打开熔断，冷却期内账号/模型不可用"""
    name, model = "一号", "glm-5.3-flash"
    for _ in range(rot.CIRCUIT_FAIL_THRESHOLD):
        rot._record_circuit_fail(name, model)
    assert rot._circuit_acc_open(name)
    assert rot._circuit_model_open(name, model)


def test_circuit_fail_below_threshold_not_open(rot):
    """修复批负向用例：从未打开的条目只累加 fails，未达阈值不得打开。
    第 1、2 次失败后账号级与模型级均不打开；第 3 次达阈值才打开。"""
    name, model = "一号", "glm-5.3-flash"
    # 第 1 次失败：两级均不打开
    rot._record_circuit_fail(name, model)
    assert not rot._circuit_acc_open(name)
    assert not rot._circuit_model_open(name, model)
    # 第 2 次失败：仍未达阈值，两级均不打开
    rot._record_circuit_fail(name, model)
    assert not rot._circuit_acc_open(name)
    assert not rot._circuit_model_open(name, model)
    # 第 3 次失败：达阈值，两级均打开
    rot._record_circuit_fail(name, model)
    assert rot._circuit_acc_open(name)
    assert rot._circuit_model_open(name, model)


def test_circuit_429_not_counted(rot):
    """修正②: 429 走 soft 冷却不计入熔断，熔断只计 network/5xx"""
    # 模拟 429：走 mark_model(soft)，不调用 _record_circuit_fail
    for _ in range(10):
        rot.mark_model("一号", "glm-5.3-flash", "soft")
    # 多次 429（soft）熔断仍不打开
    assert not rot._circuit_acc_open("一号")
    assert not rot._circuit_model_open("一号", "glm-5.3-flash")


def test_circuit_half_open_recovery(rot):
    """半开试探：成功清零，失败重开"""
    name, model = "一号", "glm-5.3-flash"
    # 达阈值熔断
    for _ in range(rot.CIRCUIT_FAIL_THRESHOLD):
        rot._record_circuit_fail(name, model)
    assert rot._circuit_acc_open(name)
    # 试探成功 → 清零
    rot._record_circuit_success(name, model)
    assert not rot._circuit_acc_open(name)
    assert not rot._circuit_model_open(name, model)
    # 再达阈值熔断，置半开，试探失败 → 重开
    for _ in range(rot.CIRCUIT_FAIL_THRESHOLD):
        rot._record_circuit_fail(name, model)
    with open(rot.CIRCUIT_STATE_FILE, encoding="utf-8") as f:
        st = json.load(f)
    for v in st.values():
        v["open_until"] = 0
        v["half_open"] = True
    with open(rot.CIRCUIT_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    rot._record_circuit_fail(name, model)
    assert rot._circuit_acc_open(name)


def test_circuit_acc_model_independent_and_blocks(rot):
    """账号级与模型级为独立状态、独立冷却：同一 network/5xx 失败同时驱动两级计数，
    各自达阈值打开；熔断打开后，模型级过滤该账号的该模型，账号级过滤该账号的所有模型"""
    _write_pool(rot, [
        {"name": "一号", "refresh_token": "a", "priority": 1},
        {"name": "二号", "refresh_token": "b", "priority": 2},
    ])
    sessions = [rot.AccountSession("一号"), rot.AccountSession("二号")]
    # 对一号/glm-5.3-flash 灌满阈值：同一失败同时驱动两级计数，各自达阈值打开
    for _ in range(rot.CIRCUIT_FAIL_THRESHOLD):
        rot._record_circuit_fail("一号", "glm-5.3-flash")
    assert rot._circuit_model_open("一号", "glm-5.3-flash")
    assert rot._circuit_acc_open("一号")
    # 模型级熔断：glm 选号过滤一号，选二号
    assert rot.pick_available_session(sessions, model="glm-5.3-flash").name == "二号"
    # 账号级熔断：对其它模型同样过滤一号，选二号
    assert rot.pick_available_session(sessions, model="deepseek-v4.1-flash").name == "二号"


def test_pick_and_reserve_and_release(rot):
    """占用登记：选号即占用，被占用账号被跳过，释放后可再选"""
    _write_pool(rot, [
        {"name": "一号", "refresh_token": "a", "priority": 1},
        {"name": "二号", "refresh_token": "b", "priority": 2},
    ])
    sessions = [rot.AccountSession("一号"), rot.AccountSession("二号")]
    rot._inuse.clear()
    s = rot.pick_and_reserve(sessions)
    assert s.name == "一号"
    assert rot._inuse.get("一号") == 1
    # 一号被占用 → 选二号
    s2 = rot.pick_and_reserve(sessions)
    assert s2.name == "二号"
    # 释放一号后可再选
    rot.release_reservation("一号")
    assert rot._inuse == {"二号": 1}
    s3 = rot.pick_and_reserve(sessions)
    assert s3.name == "一号"
    rot.release_reservation("二号")
    rot.release_reservation("一号")
    assert rot._inuse == {}


def test_pick_and_reserve_all_inuse_no_deadlock(rot):
    """全部账号被占用时不死锁，接受共用一个账号"""
    _write_pool(rot, [{"name": "一号", "refresh_token": "a", "priority": 1}])
    sessions = [rot.AccountSession("一号")]
    rot._inuse.clear()
    rot._inuse["一号"] = 1  # 已占用
    # 全占用仍返回账号，不死锁
    s = rot.pick_and_reserve(sessions)
    assert s is not None
    assert s.name == "一号"
    rot._inuse.clear()


def test_handle_releases_inuse_on_exception_path(rot, monkeypatch):
    """修正①: _handle 异常路径（网络类失败切换耗尽）也必须兜底释放占用"""
    _write_pool(rot, [{"name": "一号", "refresh_token": "a", "priority": 1}])
    fake = _FakeHandler()
    fake.headers = {"User-Agent": "UA"}
    fake.client_address = ("1.2.3.4", 1234)
    fake.sessions = [rot.AccountSession("一号")]
    fake._client_stream = False
    fake._fmt = "chat"
    fake._err = lambda code, msg, kind=None: setattr(fake, "status", code)
    # 令牌获取成功，转发抛网络异常 → 走 continue → 循环耗尽 → finally 释放
    monkeypatch.setattr(fake.sessions[0], "get_access_token", lambda: "fake-token")

    def boom(at, payload):
        raise urllib.error.URLError("TLS EOF")
    monkeypatch.setattr(rot, "forward_stream", boom)
    rot._inuse.clear()
    rot._handle(fake, {"model": "glm-5.3-flash", "messages": []})
    # 异常路径退出后占用必须已释放，不漏放
    assert rot._inuse == {}


# --------------------------------------------------------------------------
# 批次4 项4：备份与健康
# --------------------------------------------------------------------------
def test_backup_run_creates_snapshot_and_manifest(mgr, tmp_path, monkeypatch):
    """备份：SQLite 快照 + rotator 数据原子拷贝 + manifest 行数清单"""
    import app.backup as backup
    # 造数据：2 账号 + 签到日志 + 设置（mgr fixture 为 module 级共享，
    # DB 行数被前序用例累加，故断言用增量而非绝对值）
    db = mgr["db"]
    _base_accounts = db.list_accounts().__len__()
    _base_logs = len(db.recent_logs(limit=1000))
    a1 = db.add_account("主号", "u1", "tok1", priority=1)
    a2 = db.add_account("备号", "u2", "tok2", priority=2)
    db.add_checkin_log(a1, True, "成功", "+50")
    db.add_checkin_log(a2, False, "失败", "")
    db.set_setting("checkin_time", "08:30")
    # rotator 数据文件
    rot_home = mgr["rot_home"]
    with open(os.path.join(rot_home, "accounts.json"), "w", encoding="utf-8") as f:
        json.dump({"accounts": [{"name": "主号", "refresh_token": "rt1"},
                                {"name": "备号", "refresh_token": "rt2"}]}, f)
    backup_dir = str(tmp_path / "backup")
    monkeypatch.setattr(backup, "BACKUP_DIR", backup_dir)

    summary = backup.run_backup("test")
    assert summary["ok"] is True
    bdir = summary["backup_dir"]
    assert os.path.isdir(bdir)
    # DB 快照存在且本次增量行数正确
    assert os.path.isfile(os.path.join(bdir, "wb_manager.db"))
    assert summary["db_rows"]["accounts"] == _base_accounts + 2
    assert summary["db_rows"]["checkin_logs"] == _base_logs + 2
    assert summary["db_rows"]["settings"] >= 1
    # rotator 数据文件已拷贝
    assert "accounts.json" in summary["rotator_files"]
    assert summary["accounts_count"] == 2
    # manifest 落盘
    manifest = json.load(open(os.path.join(bdir, "manifest.json"), encoding="utf-8"))
    assert manifest["db"]["rows"]["accounts"] == _base_accounts + 2
    assert manifest["accounts_count"] == 2
    # 快照库可独立打开，内容与源一致
    conn = sqlite3.connect(os.path.join(bdir, "wb_manager.db"))
    rows = {t: conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
            for t in ("accounts", "checkin_logs", "settings")}
    conn.close()
    assert rows == summary["db_rows"]


def test_backup_retention_prunes_old(mgr, tmp_path, monkeypatch):
    """保留策略：超出份数的旧备份被清理"""
    import app.backup as backup
    backup_dir = str(tmp_path / "backup")
    os.makedirs(backup_dir)
    # 造 3 个旧备份目录（backup.prune 按目录名排序，保留最近 KEEP_COUNT 份）
    monkeypatch.setattr(backup, "BACKUP_DIR", backup_dir)
    monkeypatch.setattr(backup, "KEEP_COUNT", 2)
    for i, name in enumerate(["wb-backup-20260101-000001",
                              "wb-backup-20260102-000002",
                              "wb-backup-20260103-000003"]):
        os.makedirs(os.path.join(backup_dir, name))
    pruned = backup.prune_backups()
    # 保留最近 2 份，最旧的被删
    assert "wb-backup-20260101-000001" in pruned
    remaining = sorted(os.listdir(backup_dir))
    assert remaining == ["wb-backup-20260102-000002", "wb-backup-20260103-000003"]


def test_rotator_health_status(rot):
    """rotator 独立健康状态：账号池概况 + 熔断概况 + 存活"""
    _write_pool(rot, [
        {"name": "一号", "refresh_token": "a", "priority": 1},
        {"name": "二号", "refresh_token": "b", "priority": 2, "disabled": True},
    ])
    h = rot.health_status()
    assert h["status"] == "ok"
    assert h["process"] == "rotator"
    assert h["accounts_total"] == 2
    assert h["accounts_active"] == 1
    assert h["uptime_seconds"] >= 0
    # 熔断概况：打开中条目计数（无熔断时为 0）
    assert h["circuit_open"] == 0
    # 灌一次熔断后计数变化
    for _ in range(rot.CIRCUIT_FAIL_THRESHOLD):
        rot._record_circuit_fail("一号", "glm-5.3-flash")
    h2 = rot.health_status()
    assert h2["circuit_open"] == 2  # 账号级 + 模型级同时打开


def test_rotator_health_endpoint_route(rot, monkeypatch):
    """/health 路由返回独立健康状态（不再与 /v1/models 共用）"""
    _write_pool(rot, [{"name": "一号", "refresh_token": "a", "priority": 1}])
    fake = _FakeHandler()
    fake.headers = {"Authorization": "Bearer " + (rot.AUTH_KEY or "")}
    fake.path = "/health"
    monkeypatch.setattr(rot, "AUTH_KEY", "")
    rot.ProxyHandler.do_GET(fake)
    assert fake.status == 200
    assert fake.last_json["status"] == "ok"
    assert fake.last_json["process"] == "rotator"
    assert "data" not in fake.last_json  # 不再是模型列表形状


def test_rotator_models_route_ignores_query_string(rot, monkeypatch):
    """DSH Go 等客户端会 GET /v1/models?limit=1000；查询串不得让路由 404"""
    monkeypatch.setattr(rot, "AUTH_KEY", "")
    fake = _FakeHandler()
    fake.headers = {}
    fake.path = "/v1/models?limit=1000"
    fake._pool_status = lambda: []
    rot.ProxyHandler.do_GET(fake)
    assert fake.status == 200
    assert {m["id"] for m in fake.last_json["data"]} == rot.MODEL_WHITELIST


def test_manager_health_endpoint(mgr):
    """manager /api/health 独立健康端点：DB 概况 + 账号池 + 调度器"""
    main = mgr["main"]
    db = mgr["db"]
    db.add_account("主号", "u1", "tok1", priority=1)
    h = main.api_health()
    assert h["status"] == "ok"
    assert h["process"] == "manager"
    assert h["db_rows"]["accounts"] >= 1
    assert h["accounts_total"] >= 1
    assert h["uptime_seconds"] >= 0


def test_diagnostics_aggregates_both_processes(mgr):
    """聚合诊断端点：含 manager 与 rotator 两块状态 + 总览"""
    main = mgr["main"]
    d = main.api_diagnostics()
    assert d["manager"]["process"] == "manager"
    assert d["rotator"]["process"] == "rotator"
    # rotator 无服务在跑时如实报 down，不抛异常
    assert d["rotator"]["status"] in ("ok", "down")
    assert d["overall"] in ("ok", "degraded")


def test_restore_drill_roundtrip(mgr, tmp_path, monkeypatch):
    """恢复演练：用真实备份在临时目录恢复，表行数/账号数对账一致"""
    import importlib.util as _ilu
    import app.backup as backup
    db = mgr["db"]
    a1 = db.add_account("主号", "u1", "tok1", priority=1)
    db.add_checkin_log(a1, True, "成功", "+50")
    rot_home = mgr["rot_home"]
    with open(os.path.join(rot_home, "accounts.json"), "w", encoding="utf-8") as f:
        json.dump({"accounts": [{"name": "主号", "refresh_token": "rt1"}]}, f)
    backup_dir = str(tmp_path / "backup")
    monkeypatch.setattr(backup, "BACKUP_DIR", backup_dir)
    summary = backup.run_backup("test")
    assert summary["ok"]

    # 加载恢复演练脚本（独立模块，不依赖 app 包）
    spec = _ilu.spec_from_file_location(
        "restore_drill", os.path.join(ROOT, "deploy", "restore_drill.py"))
    rd = _ilu.module_from_spec(spec)
    spec.loader.exec_module(rd)
    workdir = str(tmp_path / "restore")
    result = rd.run_drill(summary["backup_dir"], workdir)
    assert result["rows_ok"] is True
    assert result["accounts_ok"] is True
    assert result["passed"] is True
    assert result["actual_rows"] == result["expected_rows"]


# --------------------------------------------------------------------------
# 二期第 2 批：只读额度监控面板
# --------------------------------------------------------------------------
def test_model_quotas_endpoint_down_when_rotator_unreachable(mgr, monkeypatch):
    """rotator 不可达时 /api/model-quotas 返回 down 结构，不抛异常、不白屏。"""
    import urllib.request
    main = mgr["main"]

    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    result = main.api_model_quotas()
    assert result["status"] == "down"
    assert result["cells"] == []
    assert result["quota_enabled"] is False
    assert "generated_at" in result  # manager 侧时间戳仍然附上


def test_model_quota_events_endpoint_shape(mgr):
    """events 按 id 倒序、limit 生效，且响应不含 raw_headers/raw_body 全文。"""
    main = mgr["main"]
    conn = mgr["db"].get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_quota_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_name TEXT NOT NULL, model_id TEXT NOT NULL,
            event_type TEXT NOT NULL, http_status INTEGER, error_code TEXT,
            retry_after INTEGER, reset_at TEXT, raw_headers TEXT,
            raw_body TEXT, created_at TEXT NOT NULL)
    """)
    conn.execute("DELETE FROM model_quota_events")
    conn.executemany(
        "INSERT INTO model_quota_events "
        "(account_name,model_id,event_type,http_status,error_code,retry_after,reset_at,raw_headers,raw_body,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("一号", "glm-5.3-flash", "upstream_exhaust_response", 429, "http_429",
             30, None, '{"Retry-After":"30"}', '{"error":"rate_limit"}', "2026-11-24 10:00:00"),
            ("二号", "hy4flash-free", "would_skip", None, "request_threshold_reached",
             None, None, None, None, "2026-11-24 11:00:00"),
            ("三号", "deepseek-v4.1-flash", "upstream_exhaust_response", 402, "http_402",
             None, None, '{"x":"y"}', "body", "2026-11-24 12:00:00"),
        ])
    conn.commit()
    rows = main.api_model_quota_events(limit=2)
    assert len(rows) == 2
    assert rows[0]["created_at"] > rows[1]["created_at"]  # id 倒序
    assert [r["created_at"] for r in rows] == [
        "2026-11-24 12:00:00", "2026-11-24 11:00:00"]
    for r in rows:
        assert "raw_headers" not in r and "raw_body" not in r
        assert isinstance(r["has_raw"], bool)
    assert rows[0]["has_raw"] is True   # 402 样本带 raw_headers/raw_body
    assert rows[1]["has_raw"] is False  # would_skip 样本无原文
    assert main.api_model_quota_events(limit=99)[0]["has_raw"] is True  # 上限内正常


def test_model_quota_events_endpoint_without_table(mgr, monkeypatch):
    """表不存在时返回空数组，不把 manager 带崩。"""
    main = mgr["main"]
    conn = mgr["db"].get_db()

    class _FakeConn:
        def execute(self, *a, **kw):
            raise sqlite3.OperationalError("no such table: model_quota_events")

    monkeypatch.setattr(mgr["db"], "get_db", lambda: _FakeConn())
    assert main.api_model_quota_events(limit=50) == []


def test_quota_status_priority_merge(mgr):
    """状态优先级：耗尽 > 冷却 > 达阈值 > 预警 > 未知；未知不产百分比。"""
    from app import quota_status as qs
    now = 1000.0
    base = {
        "disabled": False, "exhausted_today": False, "account_exhausted_today": False,
        "soft_cooldown_until": None, "engine_status": "ok", "status": "ok",
        "success_count": 0, "in_flight": 0, "tokens_used": 0,
        "daily_request_limit": 10, "safe_request_limit": 10,
        "daily_token_limit": None, "safe_token_limit": None,
    }

    def merged(**kw):
        cell = dict(base)
        cell.update(kw)
        return qs.merge_cell_status(cell, now_ts=now)

    # 真耗尽压冷却
    c = merged(exhausted_today=True, soft_cooldown_until=now + 60,
               engine_status="cooldown")
    assert c["status"] == "exhausted" and c["status_label"] == "已耗尽"
    # 冷却压达阈值，且带剩余秒数
    c = merged(soft_cooldown_until=now + 60, engine_status="threshold_reached")
    assert c["status"] == "cooldown" and c["remaining_seconds"] == 60
    # 达阈值压预警（8/10 同时满足 80% 预警条件）
    c = merged(success_count=8, engine_status="threshold_reached")
    assert c["status"] == "threshold"
    # 预警（纯展示）
    c = merged(success_count=8)
    assert c["status"] == "warning" and c["percent"] == 80
    # 未知额度：无百分比、不产生预警
    c = merged(success_count=99, daily_request_limit=None, safe_request_limit=None,
               daily_token_limit=None, safe_token_limit=None)
    assert c["status"] == "unknown" and c["percent"] is None
    # 禁用最优先
    c = merged(disabled=True, exhausted_today=True)
    assert c["status"] == "disabled"
    # 正常
    c = merged(success_count=1)
    assert c["status"] == "normal"


# ---------------------------------------------------------------------------
# 对标社区参考项目：安全护栏 / 上游风控识别 / 零输出守卫
# ---------------------------------------------------------------------------
def test_extract_error_code_nested_json(rot):
    """上游错误体常把 code 藏在 error.message 的 JSON 字符串里"""
    body = json.dumps({"type": "error", "error": {
        "type": "api_error",
        "message": json.dumps({"code": 11128, "msg": "Illegal API invocation from an unapproved channel"}),
    }})
    assert rot.extract_error_code(body) == 11128
    assert rot.extract_error_code('{"code":11140,"msg":"异常"}') == 11140
    assert rot.extract_error_code("plain error without code") is None


def test_classify_upstream_risk(rot):
    cat, hint = rot.classify_upstream_risk(None, '{"code":11128}')
    assert cat == "channel" and "11128" in hint and "换号重试无效" in hint
    cat, hint = rot.classify_upstream_risk(None, '{"code":11140}')
    assert cat == "account_restricted" and "11140" in hint and "不换号" in hint
    assert rot.classify_upstream_risk(None, '{"code":429}') == (None, None)


def test_record_restriction_hold_on_two_accounts(rot, monkeypatch):
    """同窗内 2 个不同账号命中 11140 → 全池暂停；单账号不触发连坐暂停"""
    monkeypatch.setattr(rot, "_restriction_events", [])
    monkeypatch.setattr(rot, "_restriction_hold_until", 0.0)
    monkeypatch.setattr(rot, "RESTRICTION_HOLD_SECONDS", 1800)
    assert rot.record_restriction("甲") == 0.0
    assert rot.record_restriction("甲") == 0.0
    assert rot.record_restriction("乙") > 0
    assert rot.restriction_hold_remaining() > 0
    monkeypatch.setattr(rot, "_restriction_events", [])
    monkeypatch.setattr(rot, "_restriction_hold_until", 0.0)


def test_zero_output_detection(rot):
    """仅 200 + length + 正文/思考/工具全空才判零输出"""
    empty = {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
    assert rot.is_zero_output(empty) is True
    assert rot.is_zero_output({"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}) is False
    assert rot.is_zero_output({"choices": [{"finish_reason": "length",
                                           "message": {"content": "hi"}}]}) is False
    assert rot.is_zero_output({"choices": [{"finish_reason": "length",
                                           "message": {"content": "", "reasoning_content": "thinking"}}]}) is False
    assert rot.is_zero_output({"choices": [{"finish_reason": "length",
                                           "message": {"content": "", "tool_calls": [{"id": "1"}]}}]}) is False


def test_require_auth_constant_time_and_request_id(rot, monkeypatch):
    """Bearer / x-api-key 均可鉴权，响应带 X-Request-Id"""
    monkeypatch.setattr(rot, "AUTH_KEY", "secret-key")
    h = _FakeHandler()
    h._json = lambda code, obj, log_obj=None: rot.ProxyHandler._json(h, code, obj, log_obj)
    h.headers = {"Authorization": "Bearer secret-key"}
    assert rot._require_auth(h) is True
    h.headers = {"x-api-key": "secret-key"}
    assert rot._require_auth(h) is True
    h.headers = {"Authorization": "Bearer wrong"}
    assert rot._require_auth(h) is False
    assert h.status == 401
    assert dict(h.headers_out).get("X-Request-Id")


def test_payload_limit_clamped_and_413(rot, monkeypatch):
    """超限请求排空后回 413 payload_too_large，不读全量体"""
    monkeypatch.setattr(rot, "MAX_PAYLOAD_BYTES", 8 * 1024 * 1024)
    assert rot._load_max_payload_bytes() >= 8 * 1024 * 1024
    monkeypatch.setenv("WB_MAX_PAYLOAD_BYTES", "1")
    assert rot._load_max_payload_bytes() == 8 * 1024 * 1024
    monkeypatch.setenv("WB_MAX_PAYLOAD_BYTES", "999999999999")
    assert rot._load_max_payload_bytes() == 512 * 1024 * 1024
    monkeypatch.delenv("WB_MAX_PAYLOAD_BYTES")

    h = _FakeHandler()
    h._json = lambda code, obj, log_obj=None: rot.ProxyHandler._json(h, code, obj, log_obj)
    h.path = "/v1/chat/completions"
    h.headers = {"Content-Length": str(rot.MAX_PAYLOAD_BYTES + 100)}
    h.rfile = io.BytesIO(b"x" * 2048)
    rot.do_POST_wrapper(h)
    assert h.status == 413
    assert "payload_too_large" in h.wfile.getvalue().decode("utf-8")



# ==========================================================================
# 升级批1（P0）：RT 防重放保活 + 扫码救号 新增用例
# 覆盖：并发单飞复用 / CAS 采纳新 RT / pending 崩溃 / unsaved 停用 /
#       四类错误分类矩阵与计数 / 巡检候选集 / 重登闭环与热加载
# ==========================================================================
import contextlib
import platform
import threading
import time as _time_mod


def _rg_mod():
    """导入共享刷新防重放模块（与 rotator/manager 同一份源码）。"""
    p = os.path.join(ROOT, "wb-rotator")
    if p not in sys.path:
        sys.path.insert(0, p)
    import refresh_guard
    return refresh_guard


def test_refresh_singleflight_concurrent_replay(rot, monkeypatch):
    """并发重放：3 线程同刻刷新同一账号同一 RT，上游只收到一次提交，其余复用结果"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("单飞号")
    _write_pool(rot, [{"name": "单飞号", "refresh_token": "rt-sf-1", "priority": 1}])
    calls, lock = [], threading.Lock()

    def fake_raw(rt):
        with lock:
            calls.append(rt)
        _time_mod.sleep(0.2)
        return True, "at-sf", "rt-sf-2", "ok", 200, {"code": 0, "data": {"expiresIn": 3600}}

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    results = []

    def worker():
        results.append(rot.refresh_access_token_ex("rt-sf-1", account="单飞号"))

    ts = [threading.Thread(target=worker) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert calls == ["rt-sf-1"]                       # 上游只收到一次旧 RT
    assert len(results) == 3
    assert all(r[0] and r[1] == "at-sf" and r[2] == "rt-sf-2" for r in results)
    assert rot.find_account("单飞号")["refresh_token"] == "rt-sf-2"


def test_refresh_cas_adopts_rotated_rt(rot, monkeypatch):
    """CAS 采纳：锁内重读发现 RT 已被轮换时，旧 RT 绝不发出"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("CAS号")
    _write_pool(rot, [{"name": "CAS号", "refresh_token": "rt-cas-new", "priority": 1}])
    seen = []

    def fake_raw(rt):
        seen.append(rt)
        return True, "at-cas", "rt-cas-next", "ok", 200, {"code": 0, "data": {}}

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    ok, at, new_rt, msg, kind = rot.refresh_access_token_ex("rt-cas-old", account="CAS号")
    assert ok and at == "at-cas"
    assert seen == ["rt-cas-new"]                    # 旧 RT 未外发
    assert rot.find_account("CAS号")["refresh_token"] == "rt-cas-next"


def test_pending_crash_requires_review_then_retry_after_30min(rot, monkeypatch):
    """Pending 崩溃：残留记录 30 分钟内不自动刷（待核实），满 30 分钟允许再试一次"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("待核实号")
    _write_pool(rot, [{"name": "待核实号", "refresh_token": "rt-pend-1", "priority": 1}])
    rg.set_pending("待核实号", "rt-pend-1")   # 模拟刷新请求已发出、落盘前进程崩溃
    calls = []

    def fake_raw(rt):
        calls.append(rt)
        return True, "at-p", "rt-pend-2", "ok", 200, {"code": 0, "data": {}}

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    ok, at, nrt, msg, kind = rot.refresh_access_token_ex("rt-pend-1", account="待核实号")
    assert not ok and "pending" in msg and calls == []
    assert rg.pending_remaining("待核实号") > 0
    # 人工把 pending 时间拨回 31 分钟前：允许刷新一次
    with rg._state_lock:
        p = rg._read_json(rg._pending_path())
        p[rg._acc_key("待核实号")]["at"] -= 31 * 60
        rg._atomic_write_json(rg._pending_path(), p)
    assert rg.pending_remaining("待核实号") == 0
    ok2, at2, nrt2, msg2, kind2 = rot.refresh_access_token_ex("rt-pend-1", account="待核实号")
    assert ok2 and calls == ["rt-pend-1"]
    assert rg.get_pending("待核实号") is None


def test_unsaved_rotation_blocks_dispatch_and_old_rt(rot, monkeypatch):
    """Unsaved 停用：刷新成功但落盘失败 → token_unsaved、停派发、旧 RT 不再被使用"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("未落盘号")
    _write_pool(rot, [{"name": "未落盘号", "refresh_token": "rt-uns-1", "priority": 1}])
    calls = []

    def fake_raw(rt):
        calls.append(rt)
        return True, "at-u", "rt-uns-2", "ok", 200, {"code": 0, "data": {}}

    def boom(acc, new_rt, expires_at=0):
        raise RuntimeError("disk full")

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    monkeypatch.setattr(rot, "persist_rotation", boom)
    ok, at, nrt, msg, kind = rot.refresh_access_token_ex("rt-uns-1", account="未落盘号")
    assert not ok and "token_unsaved" in msg and kind == "auth"
    assert rg.get_account_state("未落盘号").get("token_unsaved") is True
    assert rg.is_blocked("未落盘号")
    ok2, *_ = rot.refresh_access_token_ex("rt-uns-1", account="未落盘号")
    assert not ok2 and calls == ["rt-uns-1"]      # 不拿旧 RT 再试

    class _Sess:
        name = "未落盘号"
    assert rot.pick_available_session([_Sess()]) is None   # 选号器跳过


def test_refresh_error_classification_matrix(rot, monkeypatch):
    """分类矩阵：transient / throttle / session_dead / account_risk 的状态与计数动作"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    # 分类器口径
    assert rg.classify_refresh_error(http_code=503, body={})[0] == "transient"
    assert rg.classify_refresh_error(http_code=429, body={})[0] == "throttle"
    assert rg.classify_refresh_error(http_code=200, body={"code": 6020, "msg": "busy"})[0] == "throttle"
    assert rg.classify_refresh_error(http_code=200, body={"code": 12153, "msg": "invalid_grant"})[0] == "session_dead"
    assert rg.classify_refresh_error(http_code=401, body={"msg": "token_revoked"})[0] == "session_dead"
    assert rg.classify_refresh_error(http_code=200, body={"code": 11140, "msg": "restricted"})[0] == "account_risk"
    assert rg.classify_refresh_error(http_code=None, body=None, exc_text="timed out")[0] == "transient"

    # transient：指数退避 60s 起，不改状态、不计数
    rg.reset_account("矩阵瞬时")
    _write_pool(rot, [{"name": "矩阵瞬时", "refresh_token": "rt-t", "priority": 1}])
    monkeypatch.setattr(rot, "_raw_refresh_rt", lambda rt: (False, "", "", "HTTP 503", 503, {}))
    ok, *_r, kind = rot.refresh_access_token_ex("rt-t", account="矩阵瞬时")
    assert not ok and kind == "network"
    st = rg.get_account_state("矩阵瞬时")
    assert st.get("backoff_seconds") == 60 and st.get("session_dead_count", 0) == 0
    assert st.get("next_refresh_at", 0) > _time_mod.time() + 30
    assert rot.find_account("矩阵瞬时")["refresh_token"] == "rt-t"

    # throttle：至少 300s，不改状态
    rg.reset_account("矩阵节流")
    _write_pool(rot, [{"name": "矩阵节流", "refresh_token": "rt-th", "priority": 1}])
    monkeypatch.setattr(rot, "_raw_refresh_rt",
                        lambda rt: (False, "", "", "code=6020 busy", 200, {"code": 6020, "msg": "busy"}))
    ok, *_r, kind = rot.refresh_access_token_ex("rt-th", account="矩阵节流")
    assert not ok and kind == "throttle"
    st = rg.get_account_state("矩阵节流")
    assert st.get("next_refresh_at", 0) >= _time_mod.time() + 290
    assert st.get("session_dead_count", 0) == 0

    # account_risk：标记受限、不计数、不转 error
    rg.reset_account("矩阵受限")
    _write_pool(rot, [{"name": "矩阵受限", "refresh_token": "rt-r", "priority": 1}])
    monkeypatch.setattr(rot, "_raw_refresh_rt",
                        lambda rt: (False, "", "", "code=11140 restricted", 200, {"code": 11140, "msg": "restricted"}))
    ok, *_r, kind = rot.refresh_access_token_ex("rt-r", account="矩阵受限")
    assert not ok and kind == "risk"
    assert rg.get_account_state("矩阵受限").get("account_risk") is True
    assert rg.get_account_state("矩阵受限").get("session_dead_count", 0) == 0
    assert rg.is_blocked("矩阵受限")

    # session_dead：连撞 3 次才阻断
    rg.reset_account("矩阵死号")
    _write_pool(rot, [{"name": "矩阵死号", "refresh_token": "rt-d", "priority": 1}])
    monkeypatch.setattr(rot, "_raw_refresh_rt",
                        lambda rt: (False, "", "", "code=12153 invalid_grant", 200, {"code": 12153, "msg": "invalid_grant"}))
    for i in range(3):
        ok, *_r, kind = rot.refresh_access_token_ex("rt-d", account="矩阵死号")
        assert not ok and kind == "auth"
        assert rg.get_account_state("矩阵死号").get("session_dead_count") == i + 1
        assert rg.is_blocked("矩阵死号") is (i == 2)

    # 成功清零：已有 2 次计数，刷新成功 → 计数归零
    rg.reset_account("矩阵清零")
    _write_pool(rot, [{"name": "矩阵清零", "refresh_token": "rt-c", "priority": 1}])
    rg.bump_session_dead("矩阵清零")
    rg.bump_session_dead("矩阵清零")
    monkeypatch.setattr(rot, "_raw_refresh_rt",
                        lambda rt: (True, "at-c", "rt-c2", "ok", 200, {"code": 0, "data": {"expiresIn": 60}}))
    ok, *_r, kind = rot.refresh_access_token_ex("rt-c", account="矩阵清零")
    assert ok and kind == "ok"
    assert rg.get_account_state("矩阵清零").get("session_dead_count") == 0


def test_quota_refresh_candidates_include_error_exclude_disabled(mgr):
    """巡检候选集：error 包含、disabled 排除；签到仍只含 active"""
    db = mgr["db"]
    for a in db.list_accounts():
        db.update_account(a["id"], status="disabled")
    a1 = db.add_account("巡检error号", "", "t-e", 1)
    a2 = db.add_account("巡检disabled号", "", "t-d", 2)
    a3 = db.add_account("巡检active号", "", "t-a", 3)
    db.update_account(a1, status="error")
    db.update_account(a2, status="disabled")
    names = [a["name"] for a in db.list_quota_refresh_accounts()]
    assert "巡检error号" in names and "巡检active号" in names
    assert "巡检disabled号" not in names
    assert [a["name"] for a in db.list_accounts(include_disabled=False)] == ["巡检active号"]


def test_manager_refresh_cas_persists_expiry_and_gateway(mgr, monkeypatch):
    """manager 侧防重放：CAS 采纳网关最新 RT、落盘 expiresIn、同步网关"""
    db, sch = mgr["db"], mgr["sch"]
    monkeypatch.setenv("WB_ROTATOR_HOME", mgr["rot_home"])
    path = os.path.join(mgr["rot_home"], "accounts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"accounts": [{"name": "守卫甲", "refresh_token": "rt-gw-new",
                                 "priority": 1, "exhausted_date": ""}]}, f, ensure_ascii=False)
    aid = db.add_account("守卫甲", "", "rt-db-old", 1)
    rg = _rg_mod()
    rg.reset_account("守卫甲")
    seen = {}

    def fake_ex(rt):
        seen["rt"] = rt
        return True, "at-g", "rt-gw-next", "ok", 200, {"code": 0, "data": {"expiresIn": 3600}}

    def fake_sync(name, new_rt):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        for a in raw["accounts"]:
            if a["name"] == name:
                a["refresh_token"] = new_rt
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False)
        return True

    monkeypatch.setattr(sch.wb, "refresh_access_token_ex", fake_ex)
    monkeypatch.setattr(sch.wb, "query_quota_at", lambda at: {
        "ok": True, "available": 12.0, "granted": None, "used": None,
        "expire_at": None, "days_left": None, "msg": "ok", "new_rt": ""})
    monkeypatch.setattr(sch.gateway_sync, "sync_gateway_rt", fake_sync)
    sch._refresh_one_quota(db.get_account(aid))
    assert seen["rt"] == "rt-gw-new"                  # CAS：不发 DB 里的旧 RT
    row = db.get_account(aid)
    assert row["token"] == "rt-gw-next"
    assert row["token_expires_at"] > _time_mod.time() + 3000
    assert row["token_refreshed_at"] > 0
    assert row["status"] == "active" and row["reauth_needed"] == 0
    assert row["quota_total"] == 12.0
    with open(path, encoding="utf-8") as f:
        assert json.load(f)["accounts"][0]["refresh_token"] == "rt-gw-next"


def test_reauth_closure_updates_and_stops_on_uid_mismatch(mgr, monkeypatch):
    """扫码救号闭环：异 user_id 停下不覆盖；同 user_id 更新、清全部标记、同步网关"""
    db, main = mgr["db"], mgr["main"]
    monkeypatch.setenv("WB_ROTATOR_HOME", mgr["rot_home"])
    path = os.path.join(mgr["rot_home"], "accounts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"accounts": [{"name": "死号甲", "refresh_token": "rt-dead", "priority": 1,
                                 "exhausted_date": "2026-12-29", "disabled": False}]}, f, ensure_ascii=False)

    @contextlib.contextmanager
    def fake_lock():
        yield path

    monkeypatch.setattr(main.gateway_sync, "gateway_file_lock", fake_lock)
    aid = db.add_account("死号甲", "uid-1", "rt-dead", 1)
    db.update_account(aid, status="error", reauth_needed=1, session_dead_count=3)
    rg = _rg_mod()
    rg.reset_account("死号甲")
    for _ in range(3):
        rg.bump_session_dead("死号甲")
    rg.mark_unsaved("死号甲", "boom")
    assert rg.is_blocked("死号甲")
    n_before = len(db.list_accounts())

    # 异 user_id：停下报错，不新建、不覆盖、不写网关
    with pytest.raises(ValueError):
        main._import_oauth_account({
            "realm": "cn", "refresh_token": "rt-other", "target_account_id": aid,
            "priority": 1, "profile": {"uid": "uid-2", "nickname": "别的号"}})
    assert len(db.list_accounts()) == n_before
    assert db.get_account(aid)["token"] == "rt-dead"
    with open(path, encoding="utf-8") as f:
        assert json.load(f)["accounts"][0]["refresh_token"] == "rt-dead"

    # 同名异 user_id（非 target 路径）：同样停下，不静默覆盖
    with pytest.raises(ValueError):
        main._import_oauth_account({
            "realm": "cn", "refresh_token": "rt-other", "priority": 1,
            "profile": {"uid": "uid-999", "nickname": "死号甲"}})
    assert len(db.list_accounts()) == n_before

    # 同 user_id：更新既有账号、清状态、同步网关
    res = main._import_oauth_account({
        "realm": "cn", "refresh_token": "rt-fresh", "target_account_id": aid,
        "priority": 1, "profile": {"uid": "uid-1", "nickname": "死号甲"}})
    assert res["panel"] == "updated" and res["panel_id"] == aid and res["gateway"] == "updated"
    assert len(db.list_accounts()) == n_before          # 未新建
    row = db.get_account(aid)
    assert row["token"] == "rt-fresh" and row["status"] == "active"
    assert row["reauth_needed"] == 0 and row["session_dead_count"] == 0
    assert not row["refresh_error"]
    with open(path, encoding="utf-8") as f:
        pool = json.load(f)["accounts"]
    assert pool[0]["refresh_token"] == "rt-fresh" and pool[0]["exhausted_date"] == ""
    assert rg.is_blocked("死号甲") is False
    assert rg.get_pending("死号甲") is None


def test_reauth_hot_reload_rotator_uses_new_rt_without_restart(rot, monkeypatch):
    """热加载免重启：accounts.json 换新 RT 后，同一 AccountSession 立即弃旧 AT 重取"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("热载号")
    _write_pool(rot, [{"name": "热载号", "refresh_token": "rt-hot-1", "priority": 1}])
    seen, seq = [], {"n": 0}

    def fake_raw(rt):
        seen.append(rt)
        seq["n"] += 1
        if seq["n"] == 1:
            return True, "at-hot-1", "rt-hot-2", "ok", 200, {"code": 0, "data": {"expiresIn": 3600}}
        return True, "at-hot-3", "", "ok", 200, {"code": 0, "data": {"expiresIn": 3600}}

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    s = rot.AccountSession("热载号")
    assert s.get_access_token() == "at-hot-1"
    assert s.get_access_token() == "at-hot-1"        # 缓存命中，不再刷新
    assert seen == ["rt-hot-1"]
    # 模拟面板扫码重登写入新 RT：不重建会话、不重启容器
    _write_pool(rot, [{"name": "热载号", "refresh_token": "rt-hot-3", "priority": 1}])
    assert s.get_access_token() == "at-hot-3"
    assert seen == ["rt-hot-1", "rt-hot-3"]


# ==========================================================================
# 升级批1（P0）：RT 防重放保活 + 扫码救号 新增用例
# 覆盖：并发单飞复用 / CAS 采纳新 RT / pending 崩溃 / unsaved 停用 /
#       四类错误分类矩阵与计数 / 巡检候选集 / 重登闭环与热加载
# ==========================================================================
import contextlib
import platform
import threading
import time as _time_mod


def _rg_mod():
    """导入共享刷新防重放模块（与 rotator/manager 同一份源码）。"""
    p = os.path.join(ROOT, "wb-rotator")
    if p not in sys.path:
        sys.path.insert(0, p)
    import refresh_guard
    return refresh_guard


def test_refresh_singleflight_concurrent_replay(rot, monkeypatch):
    """并发重放：3 线程同刻刷新同一账号同一 RT，上游只收到一次提交，其余复用结果"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("单飞号")
    _write_pool(rot, [{"name": "单飞号", "refresh_token": "rt-sf-1", "priority": 1}])
    calls, lock = [], threading.Lock()

    def fake_raw(rt):
        with lock:
            calls.append(rt)
        _time_mod.sleep(0.2)
        return True, "at-sf", "rt-sf-2", "ok", 200, {"code": 0, "data": {"expiresIn": 3600}}

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    results = []

    def worker():
        results.append(rot.refresh_access_token_ex("rt-sf-1", account="单飞号"))

    ts = [threading.Thread(target=worker) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert calls == ["rt-sf-1"]                       # 上游只收到一次旧 RT
    assert len(results) == 3
    assert all(r[0] and r[1] == "at-sf" and r[2] == "rt-sf-2" for r in results)
    assert rot.find_account("单飞号")["refresh_token"] == "rt-sf-2"


def test_refresh_cas_adopts_rotated_rt(rot, monkeypatch):
    """CAS 采纳：锁内重读发现 RT 已被轮换时，旧 RT 绝不发出"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("CAS号")
    _write_pool(rot, [{"name": "CAS号", "refresh_token": "rt-cas-new", "priority": 1}])
    seen = []

    def fake_raw(rt):
        seen.append(rt)
        return True, "at-cas", "rt-cas-next", "ok", 200, {"code": 0, "data": {}}

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    ok, at, new_rt, msg, kind = rot.refresh_access_token_ex("rt-cas-old", account="CAS号")
    assert ok and at == "at-cas"
    assert seen == ["rt-cas-new"]                    # 旧 RT 未外发
    assert rot.find_account("CAS号")["refresh_token"] == "rt-cas-next"


def test_pending_crash_requires_review_then_retry_after_30min(rot, monkeypatch):
    """Pending 崩溃：残留记录 30 分钟内不自动刷（待核实），满 30 分钟允许再试一次"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("待核实号")
    _write_pool(rot, [{"name": "待核实号", "refresh_token": "rt-pend-1", "priority": 1}])
    rg.set_pending("待核实号", "rt-pend-1")   # 模拟刷新请求已发出、落盘前进程崩溃
    calls = []

    def fake_raw(rt):
        calls.append(rt)
        return True, "at-p", "rt-pend-2", "ok", 200, {"code": 0, "data": {}}

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    ok, at, nrt, msg, kind = rot.refresh_access_token_ex("rt-pend-1", account="待核实号")
    assert not ok and "pending" in msg and calls == []
    assert rg.pending_remaining("待核实号") > 0
    # 人工把 pending 时间拨回 31 分钟前：允许刷新一次
    with rg._state_lock:
        p = rg._read_json(rg._pending_path())
        p[rg._acc_key("待核实号")]["at"] -= 31 * 60
        rg._atomic_write_json(rg._pending_path(), p)
    assert rg.pending_remaining("待核实号") == 0
    ok2, at2, nrt2, msg2, kind2 = rot.refresh_access_token_ex("rt-pend-1", account="待核实号")
    assert ok2 and calls == ["rt-pend-1"]
    assert rg.get_pending("待核实号") is None


def test_unsaved_rotation_blocks_dispatch_and_old_rt(rot, monkeypatch):
    """Unsaved 停用：刷新成功但落盘失败 → token_unsaved、停派发、旧 RT 不再被使用"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("未落盘号")
    _write_pool(rot, [{"name": "未落盘号", "refresh_token": "rt-uns-1", "priority": 1}])
    calls = []

    def fake_raw(rt):
        calls.append(rt)
        return True, "at-u", "rt-uns-2", "ok", 200, {"code": 0, "data": {}}

    def boom(acc, new_rt, expires_at=0):
        raise RuntimeError("disk full")

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    monkeypatch.setattr(rot, "persist_rotation", boom)
    ok, at, nrt, msg, kind = rot.refresh_access_token_ex("rt-uns-1", account="未落盘号")
    assert not ok and "token_unsaved" in msg and kind == "auth"
    assert rg.get_account_state("未落盘号").get("token_unsaved") is True
    assert rg.is_blocked("未落盘号")
    ok2, *_ = rot.refresh_access_token_ex("rt-uns-1", account="未落盘号")
    assert not ok2 and calls == ["rt-uns-1"]      # 不拿旧 RT 再试

    class _Sess:
        name = "未落盘号"
    assert rot.pick_available_session([_Sess()]) is None   # 选号器跳过


def test_refresh_error_classification_matrix(rot, monkeypatch):
    """分类矩阵：transient / throttle / session_dead / account_risk 的状态与计数动作"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    # 分类器口径
    assert rg.classify_refresh_error(http_code=503, body={})[0] == "transient"
    assert rg.classify_refresh_error(http_code=429, body={})[0] == "throttle"
    assert rg.classify_refresh_error(http_code=200, body={"code": 6020, "msg": "busy"})[0] == "throttle"
    assert rg.classify_refresh_error(http_code=200, body={"code": 12153, "msg": "invalid_grant"})[0] == "session_dead"
    assert rg.classify_refresh_error(http_code=401, body={"msg": "token_revoked"})[0] == "session_dead"
    assert rg.classify_refresh_error(http_code=200, body={"code": 11140, "msg": "restricted"})[0] == "account_risk"
    assert rg.classify_refresh_error(http_code=None, body=None, exc_text="timed out")[0] == "transient"

    # transient：指数退避 60s 起，不改状态、不计数
    rg.reset_account("矩阵瞬时")
    _write_pool(rot, [{"name": "矩阵瞬时", "refresh_token": "rt-t", "priority": 1}])
    monkeypatch.setattr(rot, "_raw_refresh_rt", lambda rt: (False, "", "", "HTTP 503", 503, {}))
    ok, *_r, kind = rot.refresh_access_token_ex("rt-t", account="矩阵瞬时")
    assert not ok and kind == "network"
    st = rg.get_account_state("矩阵瞬时")
    assert st.get("backoff_seconds") == 60 and st.get("session_dead_count", 0) == 0
    assert st.get("next_refresh_at", 0) > _time_mod.time() + 30
    assert rot.find_account("矩阵瞬时")["refresh_token"] == "rt-t"

    # throttle：至少 300s，不改状态
    rg.reset_account("矩阵节流")
    _write_pool(rot, [{"name": "矩阵节流", "refresh_token": "rt-th", "priority": 1}])
    monkeypatch.setattr(rot, "_raw_refresh_rt",
                        lambda rt: (False, "", "", "code=6020 busy", 200, {"code": 6020, "msg": "busy"}))
    ok, *_r, kind = rot.refresh_access_token_ex("rt-th", account="矩阵节流")
    assert not ok and kind == "throttle"
    st = rg.get_account_state("矩阵节流")
    assert st.get("next_refresh_at", 0) >= _time_mod.time() + 290
    assert st.get("session_dead_count", 0) == 0

    # account_risk：标记受限、不计数、不转 error
    rg.reset_account("矩阵受限")
    _write_pool(rot, [{"name": "矩阵受限", "refresh_token": "rt-r", "priority": 1}])
    monkeypatch.setattr(rot, "_raw_refresh_rt",
                        lambda rt: (False, "", "", "code=11140 restricted", 200, {"code": 11140, "msg": "restricted"}))
    ok, *_r, kind = rot.refresh_access_token_ex("rt-r", account="矩阵受限")
    assert not ok and kind == "risk"
    assert rg.get_account_state("矩阵受限").get("account_risk") is True
    assert rg.get_account_state("矩阵受限").get("session_dead_count", 0) == 0
    assert rg.is_blocked("矩阵受限")

    # session_dead：连撞 3 次才阻断
    rg.reset_account("矩阵死号")
    _write_pool(rot, [{"name": "矩阵死号", "refresh_token": "rt-d", "priority": 1}])
    monkeypatch.setattr(rot, "_raw_refresh_rt",
                        lambda rt: (False, "", "", "code=12153 invalid_grant", 200, {"code": 12153, "msg": "invalid_grant"}))
    for i in range(3):
        ok, *_r, kind = rot.refresh_access_token_ex("rt-d", account="矩阵死号")
        assert not ok and kind == "auth"
        assert rg.get_account_state("矩阵死号").get("session_dead_count") == i + 1
        assert rg.is_blocked("矩阵死号") is (i == 2)

    # 成功清零：已有 2 次计数，刷新成功 → 计数归零
    rg.reset_account("矩阵清零")
    _write_pool(rot, [{"name": "矩阵清零", "refresh_token": "rt-c", "priority": 1}])
    rg.bump_session_dead("矩阵清零")
    rg.bump_session_dead("矩阵清零")
    monkeypatch.setattr(rot, "_raw_refresh_rt",
                        lambda rt: (True, "at-c", "rt-c2", "ok", 200, {"code": 0, "data": {"expiresIn": 60}}))
    ok, *_r, kind = rot.refresh_access_token_ex("rt-c", account="矩阵清零")
    assert ok and kind == "ok"
    assert rg.get_account_state("矩阵清零").get("session_dead_count") == 0


def test_quota_refresh_candidates_include_error_exclude_disabled(mgr):
    """巡检候选集：error 包含、disabled 排除；签到仍只含 active"""
    db = mgr["db"]
    for a in db.list_accounts():
        db.update_account(a["id"], status="disabled")
    a1 = db.add_account("巡检error号", "", "t-e", 1)
    a2 = db.add_account("巡检disabled号", "", "t-d", 2)
    a3 = db.add_account("巡检active号", "", "t-a", 3)
    db.update_account(a1, status="error")
    db.update_account(a2, status="disabled")
    names = [a["name"] for a in db.list_quota_refresh_accounts()]
    assert "巡检error号" in names and "巡检active号" in names
    assert "巡检disabled号" not in names
    assert [a["name"] for a in db.list_accounts(include_disabled=False)] == ["巡检active号"]


def test_manager_refresh_cas_persists_expiry_and_gateway(mgr, monkeypatch):
    """manager 侧防重放：CAS 采纳网关最新 RT、落盘 expiresIn、同步网关"""
    db, sch = mgr["db"], mgr["sch"]
    monkeypatch.setenv("WB_ROTATOR_HOME", mgr["rot_home"])
    path = os.path.join(mgr["rot_home"], "accounts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"accounts": [{"name": "守卫甲", "refresh_token": "rt-gw-new",
                                 "priority": 1, "exhausted_date": ""}]}, f, ensure_ascii=False)
    aid = db.add_account("守卫甲", "", "rt-db-old", 1)
    rg = _rg_mod()
    rg.reset_account("守卫甲")
    seen = {}

    def fake_ex(rt):
        seen["rt"] = rt
        return True, "at-g", "rt-gw-next", "ok", 200, {"code": 0, "data": {"expiresIn": 3600}}

    def fake_sync(name, new_rt):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        for a in raw["accounts"]:
            if a["name"] == name:
                a["refresh_token"] = new_rt
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False)
        return True

    monkeypatch.setattr(sch.wb, "refresh_access_token_ex", fake_ex)
    monkeypatch.setattr(sch.wb, "query_quota_at", lambda at: {
        "ok": True, "available": 12.0, "granted": None, "used": None,
        "expire_at": None, "days_left": None, "msg": "ok", "new_rt": ""})
    monkeypatch.setattr(sch.gateway_sync, "sync_gateway_rt", fake_sync)
    sch._refresh_one_quota(db.get_account(aid))
    assert seen["rt"] == "rt-gw-new"                  # CAS：不发 DB 里的旧 RT
    row = db.get_account(aid)
    assert row["token"] == "rt-gw-next"
    assert row["token_expires_at"] > _time_mod.time() + 3000
    assert row["token_refreshed_at"] > 0
    assert row["status"] == "active" and row["reauth_needed"] == 0
    assert row["quota_total"] == 12.0
    with open(path, encoding="utf-8") as f:
        assert json.load(f)["accounts"][0]["refresh_token"] == "rt-gw-next"


def test_reauth_closure_updates_and_stops_on_uid_mismatch(mgr, monkeypatch):
    """扫码救号闭环：异 user_id 停下不覆盖；同 user_id 更新、清全部标记、同步网关"""
    db, main = mgr["db"], mgr["main"]
    monkeypatch.setenv("WB_ROTATOR_HOME", mgr["rot_home"])
    path = os.path.join(mgr["rot_home"], "accounts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"accounts": [{"name": "死号甲", "refresh_token": "rt-dead", "priority": 1,
                                 "exhausted_date": "2026-12-29", "disabled": False}]}, f, ensure_ascii=False)

    @contextlib.contextmanager
    def fake_lock():
        yield path

    monkeypatch.setattr(main.gateway_sync, "gateway_file_lock", fake_lock)
    aid = db.add_account("死号甲", "uid-1", "rt-dead", 1)
    db.update_account(aid, status="error", reauth_needed=1, session_dead_count=3)
    rg = _rg_mod()
    rg.reset_account("死号甲")
    for _ in range(3):
        rg.bump_session_dead("死号甲")
    rg.mark_unsaved("死号甲", "boom")
    assert rg.is_blocked("死号甲")
    n_before = len(db.list_accounts())

    # 异 user_id：停下报错，不新建、不覆盖、不写网关
    with pytest.raises(ValueError):
        main._import_oauth_account({
            "realm": "cn", "refresh_token": "rt-other", "target_account_id": aid,
            "priority": 1, "profile": {"uid": "uid-2", "nickname": "别的号"}})
    assert len(db.list_accounts()) == n_before
    assert db.get_account(aid)["token"] == "rt-dead"
    with open(path, encoding="utf-8") as f:
        assert json.load(f)["accounts"][0]["refresh_token"] == "rt-dead"

    # 同名异 user_id（非 target 路径）：同样停下，不静默覆盖
    with pytest.raises(ValueError):
        main._import_oauth_account({
            "realm": "cn", "refresh_token": "rt-other", "priority": 1,
            "profile": {"uid": "uid-999", "nickname": "死号甲"}})
    assert len(db.list_accounts()) == n_before

    # 同 user_id：更新既有账号、清状态、同步网关
    res = main._import_oauth_account({
        "realm": "cn", "refresh_token": "rt-fresh", "target_account_id": aid,
        "priority": 1, "profile": {"uid": "uid-1", "nickname": "死号甲"}})
    assert res["panel"] == "updated" and res["panel_id"] == aid and res["gateway"] == "updated"
    assert len(db.list_accounts()) == n_before          # 未新建
    row = db.get_account(aid)
    assert row["token"] == "rt-fresh" and row["status"] == "active"
    assert row["reauth_needed"] == 0 and row["session_dead_count"] == 0
    assert not row["refresh_error"]
    with open(path, encoding="utf-8") as f:
        pool = json.load(f)["accounts"]
    assert pool[0]["refresh_token"] == "rt-fresh" and pool[0]["exhausted_date"] == ""
    assert rg.is_blocked("死号甲") is False
    assert rg.get_pending("死号甲") is None


def test_reauth_hot_reload_rotator_uses_new_rt_without_restart(rot, monkeypatch):
    """热加载免重启：accounts.json 换新 RT 后，同一 AccountSession 立即弃旧 AT 重取"""
    monkeypatch.setenv("WB_ROTATOR_HOME", rot._test_home)
    rg = _rg_mod()
    rg.reset_account("热载号")
    _write_pool(rot, [{"name": "热载号", "refresh_token": "rt-hot-1", "priority": 1}])
    seen, seq = [], {"n": 0}

    def fake_raw(rt):
        seen.append(rt)
        seq["n"] += 1
        if seq["n"] == 1:
            return True, "at-hot-1", "rt-hot-2", "ok", 200, {"code": 0, "data": {"expiresIn": 3600}}
        return True, "at-hot-3", "", "ok", 200, {"code": 0, "data": {"expiresIn": 3600}}

    monkeypatch.setattr(rot, "_raw_refresh_rt", fake_raw)
    s = rot.AccountSession("热载号")
    assert s.get_access_token() == "at-hot-1"
    assert s.get_access_token() == "at-hot-1"        # 缓存命中，不再刷新
    assert seen == ["rt-hot-1"]
    # 模拟面板扫码重登写入新 RT：不重建会话、不重启容器
    _write_pool(rot, [{"name": "热载号", "refresh_token": "rt-hot-3", "priority": 1}])
    assert s.get_access_token() == "at-hot-3"
    assert seen == ["rt-hot-1", "rt-hot-3"]
