# -*- coding: utf-8 -*-
"""升级批2（P1）网关治理回归测试（全部离线，上游一律 mock）。

覆盖施工令第五节：
- 请求级错误 11128/6021/参数错不罚号、不换号、原样回调用方；未知码 transient + 日志；
- 6004 冷却对齐上游重置墙钟 + 抖动，解析不到回退固定冷却，冷却中不被选号、到期恢复；
- 选号权重（快过期优先、短名单加权随机、pin 优先、额度缺失中性不踢号）；
- 成长任务分级（定时仅幂等领奖、跳过点亮类并留痕、手动入口可执行点亮类）。
"""
import importlib.util
import io
import json
import logging
import os
import random
import sys
import time
import urllib.error

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def p1rot(tmp_path_factory):
    home = tmp_path_factory.mktemp("p1_rotator")
    os.environ["WB_ROTATOR_HOME"] = str(home)
    spec = importlib.util.spec_from_file_location(
        "p1_rotator_mod", os.path.join(ROOT, "wb-rotator", "rotator.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture(scope="module")
def p1grw():
    mgr_dir = os.path.join(ROOT, "wb-manager")
    if mgr_dir not in sys.path:
        sys.path.insert(0, mgr_dir)
    return importlib.import_module("app.growth_client")


def _write_pool(rot, accounts):
    with open(rot.ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump({"accounts": accounts}, f, ensure_ascii=False)


class _StubHandler:
    """最小 handler 替身：捕获 _err/_json 并复用 rotator._handle 真逻辑。"""

    def __init__(self, rot, sessions):
        self.sessions = sessions
        self._fmt = "chat"
        self._client_stream = False
        self._extra_headers = {}
        self.client_address = ("127.0.0.1", 12345)
        self.headers = {}
        self._ctx = {}
        self._captured = []
        self._json = self._capture_json

    def _capture_json(self, code, obj, log_obj=None):
        self._captured.append((code, obj))

    def _err(self, code, message, etype=None, hint=None):
        obj = {"error": {"message": message}}
        if etype:
            obj["error"]["type"] = etype
        if hint:
            obj["gateway_hint"] = hint
        self._captured.append((code, obj))


def _http_error(code, body_text):
    return urllib.error.HTTPError(
        "https://copilot.tencent.com/v2/chat/completions",
        code, "Upstream Error", {},
        io.BytesIO(body_text.encode("utf-8")))


@pytest.mark.parametrize("code,http_code,body", [
    (11128, 400, '{"code":11128,"msg":"Illegal API invocation from an unapproved channel"}'),
    (6021, 400, '{"code":6021,"msg":"channel quota full"}'),
    (None, 400, '{"error":{"message":"invalid parameter: max_tokens"}}'),
    (None, 422, '{"detail":"Unprocessable Entity"}'),
])
def test_p1_request_error_no_penalty_no_switch(p1rot, monkeypatch, code, http_code, body):
    """请求级错误：直接回调用方，不罚号、不换号、错误体原样透传。"""
    _write_pool(p1rot, [
        {"name": "P1甲", "refresh_token": "rt_a", "priority": 1},
        {"name": "P1乙", "refresh_token": "rt_b", "priority": 2},
    ])
    sessions = [p1rot.AccountSession("P1甲"), p1rot.AccountSession("P1乙")]
    h = _StubHandler(p1rot, sessions)
    calls = []

    def fake_forward(session, at, payload):
        calls.append(session.name)
        raise _http_error(http_code, body)

    monkeypatch.setattr(p1rot, "_sync_sessions", lambda: None)
    monkeypatch.setattr(p1rot, "_forward_with_auth_retry", fake_forward)
    monkeypatch.setattr(p1rot, "_get_sticky_account", lambda key: None)
    monkeypatch.setattr(p1rot, "get_pinned", lambda: None)
    monkeypatch.setattr(p1rot.AccountSession, "get_access_token", lambda self: "AT")
    # 任何罚号/计数动作都置为失败信号
    monkeypatch.setattr(p1rot, "mark_exhausted", lambda name: pytest.fail("不应标记耗尽"))
    monkeypatch.setattr(p1rot, "mark_model", lambda *a, **kw: pytest.fail("不应冷却模型"))
    monkeypatch.setattr(p1rot, "_record_circuit_fail", lambda *a, **kw: pytest.fail("不应熔断计数"))
    monkeypatch.setattr(p1rot, "_quota_record_upstream", lambda *a, **kw: pytest.fail("不应记上游错误事件"))

    p1rot._handle(h, {"model": "glm-5.3-flash", "messages": [{"role": "user", "content": "hi"}]})
    assert len(calls) == 1                      # 不换号轮转
    assert len(h._captured) == 1
    status, obj = h._captured[0]
    assert status == http_code
    assert body[:40] in obj["error"]["message"]
    assert obj.get("gateway_hint")


def test_p1_unknown_code_defaults_transient_with_log(p1rot, caplog):
    rg = p1rot._rg()
    with caplog.at_level(logging.WARNING, logger="rotator.upstream_classify"):
        cat, kind, _ = rg.classify_request_error(
            code=99999, http_code=400, body_text='{"code":99999,"msg":"weird"}', account="P1未知")
    assert (cat, kind) == ("transient", "unknown_code")
    assert any("99999" in r.message and "P1未知" in r.message for r in caplog.records)
    assert rg.classify_request_error(code=11128, http_code=400) == (
        "request", "channel", rg.UPSTREAM_REQUEST_ERRORS[11128][2])
    assert rg.classify_request_error(code=6021, http_code=400)[:2] == ("request", "channel_full")


def test_p1_6004_cooldown_aligned_and_fallback(p1rot, monkeypatch):
    """6004：对齐上游墙钟 + 抖动；无墙钟回退固定冷却；冷却中不被选号、到期恢复。"""
    rg = p1rot._rg()
    reset = time.time() + 3600
    wall = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(reset + 8 * 3600))
    body = '{"code":6004,"msg":"您的使用量已超出频率限制，将在 %s UTC+8 重置"}' % wall
    parsed = rg.parse_reset_wall_epoch(body)
    assert parsed is not None and abs(parsed - reset) < 3
    assert rg.parse_reset_wall_epoch('{"code":6004,"msg":"限流"}') is None

    _write_pool(p1rot, [
        {"name": "P1限号", "refresh_token": "rt_x", "priority": 1},
        {"name": "P1备号", "refresh_token": "rt_y", "priority": 2},
    ])
    sessions = [p1rot.AccountSession("P1限号"), p1rot.AccountSession("P1备号")]
    h = _StubHandler(p1rot, sessions)
    monkeypatch.setattr(p1rot, "_sync_sessions", lambda: None)
    monkeypatch.setattr(p1rot, "_forward_with_auth_retry",
                        lambda s, at, payload: (_ for _ in ()).throw(_http_error(429, body)))
    monkeypatch.setattr(p1rot, "_get_sticky_account", lambda key: None)
    monkeypatch.setattr(p1rot, "get_pinned", lambda: None)
    monkeypatch.setattr(p1rot.AccountSession, "get_access_token", lambda self: "AT")

    before = time.time()
    p1rot._handle(h, {"model": "glm-5.3-flash", "messages": [{"role": "user", "content": "hi"}]})
    hit = h._ctx["account"]
    other = "P1备号" if hit == "P1限号" else "P1限号"
    until = p1rot.model_cooldown_until(hit, "glm-5.3-flash")
    assert abs(until - (parsed + rg.COOLDOWN_JITTER_SECONDS)) < 3
    assert rg.get_account_state(hit)["cooldown_until"] == until
    assert p1rot.model_blocked(hit, "glm-5.3-flash")
    assert p1rot.pick_available_session(sessions, model="glm-5.3-flash").name == other

    # 无重置时刻 → 回退固定冷却 SOFT_COOLDOWN_SECONDS（不猜时刻）
    p1rot.mark_model(other, "glm-5.3-flash", "reset", cooldown_until=before + p1rot.SOFT_COOLDOWN_SECONDS)
    assert p1rot.model_blocked(other, "glm-5.3-flash")
    assert p1rot.pick_available_session(sessions, model="glm-5.3-flash") is None

    # 到期恢复：把冷却截止改到过去（等价时间推进）
    for nm in ("P1限号", "P1备号"):
        p1rot.mark_model(nm, "glm-5.3-flash", "reset", cooldown_until=time.time() - 1)
    assert not p1rot.model_blocked(hit, "glm-5.3-flash")
    assert p1rot.pick_available_session(sessions, model="glm-5.3-flash") is not None


def test_p1_selection_weights_shortlist_pin_and_missing_data(p1rot, monkeypatch, tmp_path):
    """快过期权重高；短名单加权随机不全压一号；pin 优先；额度缺失中性不踢号。"""
    rg = p1rot._rg()
    now = time.time()
    empty = {}
    w_near, f_near = p1rot._selection_weight("快过期", {}, {"快过期": {"days_left": 2}}, empty, 0)
    w_far, f_far = p1rot._selection_weight("远期", {}, {"远期": {"days_left": 30}}, empty, 0)
    w_miss, f_miss = p1rot._selection_weight("缺失", {}, empty, empty, 0)
    assert w_near > w_far and f_near["exp"] > 1.0
    assert (w_miss, f_miss) == (1.0, {"exp": 1.0, "credit": 1.0, "load": 1.0, "req_today": 0})
    assert p1rot.SHORTLIST_SIZE == 3

    _write_pool(p1rot, [
        {"name": "快过期", "refresh_token": "a", "priority": 1},
        {"name": "中", "refresh_token": "b", "priority": 2},
        {"name": "远期", "refresh_token": "c", "priority": 3},
        {"name": "第四", "refresh_token": "d", "priority": 4},
    ])
    sessions = [p1rot.AccountSession(n) for n in ("快过期", "中", "远期", "第四")]
    weights = {"快过期": 5.0, "中": 3.0, "远期": 2.0, "第四": 0.5}
    monkeypatch.setattr(p1rot, "_selection_weight",
                        lambda name, acc, q, l, lm: (weights[name], {}))
    monkeypatch.setattr(p1rot, "get_pinned", lambda: None)
    monkeypatch.setattr(p1rot, "_get_sticky_account", lambda key: None)
    monkeypatch.setattr(p1rot, "_log_selection", lambda *a, **kw: None)
    random.seed(20261229)
    hits = {}
    for _ in range(240):
        got = p1rot.pick_available_session(sessions).name
        hits[got] = hits.get(got, 0) + 1
    assert "第四" not in hits                     # 只在前 3 名短名单内加权随机
    assert all(hits.get(n, 0) > 0 for n in ("快过期", "中", "远期"))
    assert hits["快过期"] == max(hits.values())

    # pin 优先于权重（不改 pin.json 内容，仅测试期 monkeypatch 返回值）
    monkeypatch.setattr(p1rot, "get_pinned", lambda: "第四")
    p1rot.PIN_FILE = str(tmp_path / "pin_test.json")
    assert p1rot.pick_available_session(sessions).name == "第四"


def test_p1_growth_levels_scheduled_vs_manual(p1grw, monkeypatch):
    """定时只跑幂等领奖类并留「待手动」，手动入口执行点亮类。"""
    levels = {x["task"]: x["level"] for x in p1grw.growth_task_levels()}
    assert levels == {
        "旅行礼物领取": "claim", "任务接单": "manual", "任务领奖": "claim",
        "断登补登": "manual", "连登奖励兑换": "claim", "盲盒抽奖": "manual",
        "能量开 Buddy": "manual", "派出 Buddy 旅行": "manual",
    }

    class FakeResp:
        def __init__(self, status, body):
            self.status, self._body = status, body

        def read(self):
            return json.dumps(self._body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    routes = {
        ("GET", "/buddy/travel/status"): (200, {"code": 0, "data": {
            "state": "arrived", "record_id": 9, "daily_limit_reached": False}}),
        ("POST", "/buddy/travel/claim"): (200, {"code": 0, "data": {"reward_credit": 50}}),
        ("GET", "/tasks"): (200, {"code": 0, "data": {"tasks": [
            {"task_code": "t_new", "title": "新任务", "locked": False,
             "accept_status": "not_accepted"},
            {"task_code": "t_done", "title": "已完成", "locked": False,
             "accept_status": "completed", "reward_credit": 30}]}}),
        ("POST", "/tasks/accept"): (200, {"code": 0, "data": {"results": [
            {"task_code": "t_new", "status": "ok"}]}}),
        ("POST", "/tasks/t_done/claim"): (200, {"code": 0, "data": {"credit": 30}}),
        ("GET", "/streak"): (200, {"code": 0, "data": {
            "makeup_cards": {"balance": 1}, "streak": {"days": 7, "makeup_dates": []},
            "launch_date": "2026-06-01"}}),
        ("GET", "/heatmap"): (200, {"code": 0, "data": {
            "today": {"date": "2026-12-29"}, "cells": []}}),
        ("POST", "/makeup-cards/use"): (200, {"code": 0, "data": {}}),
        ("GET", "/redeem/summary"): (200, {"code": 0, "data": {
            "starter_status": "available", "advanced_status": "claimed",
            "legendary_status": "locked"}}),
        ("POST", "/redeem"): (200, {"code": 0, "data": {"credit_granted": 20}}),
        ("GET", "/lottery/chances"): (200, {"code": 0, "data": {"balance": 1}}),
        ("POST", "/lottery/draw"): (200, {"code": 0, "data": {"prize_name": "积分"}}),
        ("GET", "/buddy/quota"): (200, {"code": 0, "data": {"affordable": 1, "max_open_count": 1}}),
        ("POST", "/buddy/open"): (200, {"code": 0, "data": {"name": "Buddy"}}),
        ("GET", "/buddy/travel/config"): (200, {"code": 0, "data": {
            "locations": [{"id": 3, "name": "海岛"}]}}),
        ("POST", "/buddy/travel/depart"): (200, {"code": 0, "data": {
            "location": {"name": "海岛", "duration_hours": 6}}}),
        ("GET", "/energy"): (200, {"code": 0, "data": {"balance": 12}}),
    }
    calls = []

    def fake_urlopen(req, timeout=None):
        path = req.full_url.split("/v2/activity/growth", 1)[1]
        calls.append((req.get_method(), path))
        st, body = routes[(req.get_method(), path)]
        return FakeResp(st, body)

    monkeypatch.setattr(p1grw.wb, "refresh_access_token",
                        lambda rt: (True, "AT", "RT2", "ok"))
    monkeypatch.setattr(p1grw.urllib.request, "urlopen", fake_urlopen)

    r = p1grw.run_growth("RT1", "uid-1", mode="scheduled")
    scheduled_posts = {p for m, p in calls if m == "POST"}
    assert {"/buddy/travel/claim", "/tasks/t_done/claim", "/redeem"} <= scheduled_posts
    assert ("POST", "/tasks/accept") not in calls
    for forbidden in ("/tasks/accept", "/makeup-cards/use", "/lottery/draw",
                      "/buddy/open", "/buddy/travel/depart"):
        assert ("POST", forbidden) not in calls
    assert "待手动" in r["report"]
    assert len(r["skipped_manual"]) >= 5
    assert r["credits_gained"] == 100

    calls.clear()
    r2 = p1grw.run_growth("RT1", "uid-1", mode="manual")
    assert ("POST", "/tasks/accept") in calls
    assert ("POST", "/lottery/draw") in calls
    assert ("POST", "/buddy/travel/depart") in calls
    assert r2["mode"] == "manual" and r2["skipped_manual"] == []
