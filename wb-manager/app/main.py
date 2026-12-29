# -*- coding: utf-8 -*-
"""WorkBuddy 多账号管理平台 - FastAPI 主应用"""
import base64
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel

from . import db
from . import quota_status as qstatus
from . import gateway_sync
from . import scheduler
from . import growth_client
from . import workbuddy_client as wb
from . import oauth_login

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("wb-manager")

# 日志同时落盘：容器重建会清空 stdout，历史故障将无现场可查。
# 仅在设置了 WB_DB_PATH（容器部署）时启用，写在数据库同目录。
_db_path = os.environ.get("WB_DB_PATH", "")
if _db_path:
    try:
        from logging.handlers import RotatingFileHandler
        _log_dir = os.path.dirname(_db_path) or "."
        os.makedirs(_log_dir, exist_ok=True)
        _fh = RotatingFileHandler(os.path.join(_log_dir, "wb-manager.log"),
                                  maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(_fh)
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    scheduler.start_scheduler()
    yield
    scheduler.stop_scheduler()


app = FastAPI(title="WorkBuddy 多账号管理平台", lifespan=lifespan)

# 公网部署鉴权：设置 WB_BASIC_USER / WB_BASIC_PASSWORD 后启用 HTTP Basic。
# 未设置时不启用，保持原有局域网直连行为。
_basic_user = os.environ.get("WB_BASIC_USER", "")
_basic_password = os.environ.get("WB_BASIC_PASSWORD", "")
_basic_expected = ""
if _basic_user and _basic_password:
    _basic_expected = "Basic " + base64.b64encode(
        ("%s:%s" % (_basic_user, _basic_password)).encode("utf-8")
    ).decode("ascii")


@app.middleware("http")
async def basic_auth_guard(request, call_next):
    if _basic_expected and request.headers.get("Authorization") != _basic_expected:
        return Response("Unauthorized", status_code=401,
                        headers={"WWW-Authenticate": 'Basic realm="wb-manager"'})
    return await call_next(request)


# 响应压缩：首页 index.html 未压缩 27KB，gzip 后约 8.6KB（31%）。
# 链路带宽有限（跨网段经 SD-WAN 中转时实测仅 8~40KB/s），压缩能显著缩短首屏等待。
app.add_middleware(GZipMiddleware, minimum_size=1024)


# ---------- 数据模型 ----------

class AccountIn(BaseModel):
    name: str
    user_id: str
    token: str
    priority: int = 100
    quota_total: float = 0
    quota_used: float = 0


class AccountUpdate(BaseModel):
    name: str | None = None
    user_id: str | None = None
    token: str | None = None
    priority: int | None = None
    quota_total: float | None = None
    quota_used: float | None = None
    status: str | None = None
    note: str | None = None              # 用户自定义备注


class SettingsIn(BaseModel):
    checkin_time: str | None = None      # "HH:MM"
    quota_min_percent: float | None = None
    switch_enabled: str | None = None    # "1" / "0"
    growth_enabled: str | None = None    # "1" / "0"（B 包成长中心，签到后执行）
    # B6: 原 api_base 字段已移除——客户端各接口地址是硬编码的不同域名，
    # 这个设置从未被任何逻辑读取，留在 UI 里只会误导。
    wecom_webhook: str | None = None     # 企业微信群机器人 Webhook 地址（异常告警）


class SwitchRequest(BaseModel):
    """额度切换调用请求：模拟业务方通过平台取可用账号"""
    exclude_account_ids: list[int] = []


# ---------- 页面 ----------

@app.get("/")
async def index():
    # 新版 wb-web 构建产物（static/dist/index.html）存在则优先返回；
    # 缺失（纯 Python 环境 / 未构建 / 回滚删除）时自动回退旧版单文件页面。
    # 与 /static 挂载同口径：按文件位置解析，不依赖启动 CWD（相对路径曾让
    # 非 wb-manager 目录启动时首页 500）
    if _STATIC_DIST_INDEX.is_file():
        return FileResponse(str(_STATIC_DIST_INDEX))
    return FileResponse(str(_STATIC_INDEX))


@app.get("/legacy")
async def legacy_index():
    # 固定返回旧版单文件面板（重构前的 static/index.html），零停机应急回退入口
    return FileResponse(str(_STATIC_INDEX))


# ---------- 用量统计（读取 rotator 的请求记账日志） ----------

def _collect_usage(days):
    """解析 rotator 请求日志，返回窗口内聚合（api_usage 与用量推荐共用一份口径）。
    返回 {since, per_day, by_model, by_acc_model, recent(deque)}。"""
    import json, glob, collections, datetime as dt
    log_dir = _rotator_home() / "logs"
    since = (dt.datetime.now() - dt.timedelta(days=max(1, min(days, 90)))).strftime("%F")
    per_day = collections.defaultdict(lambda: {"requests": 0, "tin": 0, "tout": 0})
    by_model = collections.defaultdict(lambda: {"requests": 0, "tin": 0, "tout": 0})
    by_acc_model = collections.defaultdict(
        lambda: {"requests": 0, "tin": 0, "tout": 0, "failed": 0, "limited": 0})
    # C2: recent 只保留最后 50 条（日志按月分文件、文件内按时间追加，
    # 迭代顺序即时间顺序，无需把窗口内全部记录读进内存再排序切片）
    recent = collections.deque(maxlen=50)
    files = sorted(glob.glob(str(log_dir / "requests-*.jsonl")))
    # C2: 先按文件名月份跳过整个窗口外的月文件，避免每次请求全量解析历史日志
    since_month = since[:7]
    def _file_month(fp):
        base = os.path.basename(fp)
        try:
            return base[9:13] + "-" + base[13:15]
        except Exception:
            return ""
    files = [fp for fp in files if _file_month(fp) >= since_month or not _file_month(fp)]
    if not files:
        # 静默返回空数组会让"路径配错"和"真的没有请求"无法区分，这里留一条告警。
        log.warning("用量统计未找到请求日志，log_dir=%s", log_dir)
    if files:
        for fp in files:
            try:
                for line in open(fp, encoding="utf-8"):
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    day = (r.get("ts") or "")[:10]
                    if not day or day < since:
                        continue
                    tin = r.get("prompt_tokens") or 0
                    tout = r.get("completion_tokens") or 0
                    per_day[day]["requests"] += 1
                    per_day[day]["tin"] += tin
                    per_day[day]["tout"] += tout
                    acc = r.get("account") or "?"
                    m = r.get("model") or "?"
                    by_model[m]["requests"] += 1
                    by_model[m]["tin"] += tin
                    by_model[m]["tout"] += tout
                    st = r.get("status")
                    err = (r.get("error") or "")
                    ak = by_acc_model[(acc, m)]
                    ak["requests"] += 1
                    ak["tin"] += tin
                    ak["tout"] += tout
                    if isinstance(st, int) and st >= 400:
                        ak["failed"] += 1
                    # 限流/额度耗尽特征：429 或错误文本含额度类关键词
                    if (st == 429 or any(
                            k in err for k in
                            ("429", "限流", "频率限制", "额度", "耗尽", "用尽",
                             "余额", "insufficient", "quota", "credit"))):
                        ak["limited"] += 1
                    recent.append(r)
            except Exception:
                continue

    return {"since": since, "per_day": per_day, "by_model": by_model,
            "by_acc_model": by_acc_model, "recent": recent}


@app.get("/api/usage")
def api_usage(days: int = 7):
    """聚合 wb-rotator 的 JSONL 请求日志：按日趋势 + 按模型 + 按账号×模型（含每日限额对比）"""
    _col = _collect_usage(days)
    since = _col["since"]
    per_day = _col["per_day"]
    by_model = _col["by_model"]
    by_acc_model = _col["by_acc_model"]
    recent = _col["recent"]
    # 合并每日限额配置，给出使用率（限额未设/0 表示不限，使用率返回 null）
    limits = _load_usage_limits()
    def _pct(used, lim):
        try:
            lim = float(lim)
        except (TypeError, ValueError):
            return None
        if not lim or lim <= 0:
            return None
        return min(100, int(round(used / lim * 100)))
    by_account_model = []
    for (acc, m), v in sorted(by_acc_model.items(),
                              key=lambda kv: (-kv[1]["requests"], kv[0][0])):
        lim = limits.get("%s|%s" % (acc, m)) or {}
        by_account_model.append({
            "account": acc,
            "model": m,
            "requests": v["requests"],
            "tin": v["tin"],
            "tout": v["tout"],
            "failed": v["failed"],
            "limited": v["limited"],
            "limit_requests": lim.get("requests", 0),
            "limit_tokens": lim.get("tokens", 0),
            "req_pct": _pct(v["requests"], lim.get("requests", 0)),
            "tok_pct": _pct(v["tin"] + v["tout"], lim.get("tokens", 0)),
        })
    return {
        "since": since,
        "per_day": [{"date": d, **v} for d, v in sorted(per_day.items())],
        "by_model": [{"model": m, **v} for m, v in
                     sorted(by_model.items(), key=lambda kv: -kv[1]["requests"])],
        "by_account_model": by_account_model,
        "limits": limits,
        "recent": list(recent)[::-1],
    }


@app.get("/api/usage/recommendation")
def api_usage_recommendation():
    """每日用量推荐：每模型主/备账号 + 每账号今日建议量（引擎在 app/recommendation.py）。

    数据来源：近 7 天请求日志聚合（与 /api/usage 同一份口径）、面板账号的
    可用积分与到期时间、网关池的禁用/耗尽状态、每日限量配置。
    """
    import datetime as dt
    from . import recommendation as rec_mod
    col = _collect_usage(7)
    usage = {}
    for (acc, m), v in col["by_acc_model"].items():
        usage[(acc, m)] = {"requests": v["requests"], "tokens": v["tin"] + v["tout"],
                           "failed": v["failed"], "limited": v["limited"]}
    gw = _gateway_accounts()
    today_str = dt.datetime.now().strftime("%F")
    accounts = []
    panel_names = []
    for a in db.list_accounts():
        panel_names.append(a["name"])
        g = gateway_sync.find_pool_entry(gw, a["name"])
        days_left = None
        expire = a.get("quota_expire_at")
        if expire:
            try:
                days_left = (dt.datetime.fromisoformat(str(expire)) - dt.datetime.now()).days
            except Exception:
                days_left = None
        accounts.append({
            "name": a["name"],
            "available": db.account_available_credits(a),
            "days_left": days_left,
            "expire_at": expire,
            "status": a.get("status"),
            "in_gateway": g is not None,
            "gateway_disabled": bool(g and g.get("disabled")),
            "gateway_exhausted": bool(g and g.get("exhausted_date") == today_str),
        })
    for g in gw:
        nm = (g.get("name") or "").strip()
        if nm and _resolve_name(nm, panel_names) is None:
            accounts.append({
                "name": nm, "available": None, "days_left": None, "expire_at": None,
                "status": "gateway", "in_gateway": True,
                "gateway_disabled": bool(g.get("disabled")),
                "gateway_exhausted": g.get("exhausted_date") == today_str,
            })
    out = rec_mod.build_recommendation(accounts, usage, _load_usage_limits(), window_days=7)
    out["date"] = today_str
    return out


@app.get("/api/usage/limits")
def api_get_usage_limits():
    return {"limits": _load_usage_limits()}


@app.post("/api/usage/limits")
def api_save_usage_limits(body: dict):
    """保存每账号×每模型的每日限量：{"limits": {"账号|模型": {"requests":N,"tokens":N}}}
    N=0 或缺省表示不限。"""
    lim = body.get("limits") if isinstance(body, dict) else None
    if not isinstance(lim, dict):
        raise HTTPException(400, "limits 必须是对象")
    clean = {}
    for k, v in lim.items():
        if not isinstance(k, str) or "|" not in k or not isinstance(v, dict):
            continue
        try:
            n_req = int(v.get("requests") or 0)
        except (TypeError, ValueError):
            n_req = 0
        try:
            n_tok = int(v.get("tokens") or 0)
        except (TypeError, ValueError):
            n_tok = 0
        clean[k] = {"requests": max(0, n_req), "tokens": max(0, n_tok)}
    if not _save_usage_limits(clean):
        raise HTTPException(500, "限额保存失败")
    return {"ok": True, "limits": clean}


# ---------- 账号管理 API ----------

@app.get("/api/accounts")
def api_accounts():
    accounts = db.list_accounts()
    for a in accounts:
        a["token"] = a["token"][:8] + "****" if len(a["token"]) > 8 else "****"  # 脱敏
        a["quota_percent"] = db.account_quota_percent(a)
        a["available_credits"] = db.account_available_credits(a)
        a["gateway_only"] = False

    # 合并网关池里尚未纳管的账号。
    # 这些账号只在 rotator 的 accounts.json 里，面板没有它们的独立 refresh token，
    # 因此不参与签到/额度刷新；但必须显示出来，否则"明明加进代理池了，面板却看不见"。
    known = [a["name"] for a in accounts]
    for g in _gateway_accounts():
        nm = (g.get("name") or "").strip()
        # B3: 与面板账号的同一性判定走唯一解析，前缀多命中时按未纳管显示，不误判
        if not nm or _resolve_name(nm, known) is not None:
            continue
        accounts.append({
            "id": None, "name": nm, "user_id": "", "priority": g.get("priority", 100),
            "quota_total": 0, "quota_used": 0, "status": "gateway", "token": "",
            "note": "", "last_checkin_at": None, "last_checkin_result": None,
            "checkin_streak": 0, "quota_checked_at": None, "quota_expire_at": None,
            "quota_percent": None, "available_credits": g.get("last_credits"),
            "gateway_only": True, "gateway_disabled": bool(g.get("disabled")),
        })
    # 升级批1（P0）：暴露刷新防重放状态，供面板显示
    # 状态 / session_dead 计数 / 待核实(pending) / token_unsaved / 待复核(account_risk)
    # / 下次可刷时间 / 需重登。落盘状态以 refresh_guard 的共享文件为准（manager 与 rotator 同源）。
    try:
        _rg_mod = _rg()
        for a in accounts:
            nm = a.get("name") or ""
            st = _rg_mod.get_account_state(nm) if nm else {}
            pend = _rg_mod.pending_remaining(nm) if nm else 0
            a["session_dead_count"] = int(st.get("session_dead_count")
                                          or a.get("session_dead_count") or 0)
            a["token_unsaved"] = bool(st.get("token_unsaved"))
            a["account_risk"] = bool(st.get("account_risk"))
            a["pending_review"] = bool(pend > 0)
            a["pending_remaining"] = int(pend)
            nra = float(st.get("next_refresh_at") or a.get("next_refresh_at") or 0)
            a["next_refresh_at"] = int(nra) if nra else 0
            a["reauth_needed"] = bool(a.get("reauth_needed")) or (
                a.get("status") == "error" and not a.get("gateway_only"))
            a["refresh_error"] = st.get("unsaved_reason") or st.get("risk_reason") \
                or a.get("refresh_error") or ""
            # 升级批2（P1）：6004 限额冷却截止（由网关落盘、跨进程可见）
            cd = float(st.get("cooldown_until") or 0)
            a["cooldown_until"] = int(cd) if cd > time.time() else 0
            a["cooldown_source"] = st.get("cooldown_source") or ""
    except Exception:
        log.exception("附加刷新状态失败")
    return {"accounts": accounts}


@app.post("/api/accounts")
def api_add_account(acc: AccountIn):
    if not acc.name or not acc.token:
        raise HTTPException(400, "name 和 token 不能为空")
    aid = db.add_account(acc.name, acc.user_id, acc.token, acc.priority, acc.quota_total, acc.quota_used)
    return {"id": aid}


@app.put("/api/accounts/{account_id}")
def api_update_account(account_id: int, acc: AccountUpdate):
    if not db.get_account(account_id):
        raise HTTPException(404, "账号不存在")
    fields = {k: v for k, v in acc.model_dump().items() if v is not None}
    db.update_account(account_id, **fields)
    return {"ok": True}


@app.delete("/api/accounts/{account_id}")
def api_delete_account(account_id: int):
    if not db.get_account(account_id):
        raise HTTPException(404, "账号不存在")
    db.delete_account(account_id)
    return {"ok": True}


@app.post("/api/gateway-accounts/delete")
def api_delete_gateway_account(body: dict):
    """删除 rotator 账号池里的「仅代理」账号（按 name 匹配，不在面板数据库中）。"""
    name = (body.get("name") or "").strip() if isinstance(body, dict) else ""
    if not name:
        raise HTTPException(400, "name 不能为空")
    if not _remove_gateway_account(name):
        raise HTTPException(404, "代理池中未找到该账号")
    return {"ok": True}


@app.post("/api/accounts/{account_id}/checkin")
def api_checkin_one(account_id: int):
    """手动对单个账号签到。

    与定时签到共用 scheduler._checkin_one：此前这里另有一份签到后处理，
    与调度器版本逐渐漂移（不置 error 状态、不刷到期时间），且 CLI 还有第三份。
    统一后口径只有一处。
    """
    acc = db.get_account(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    r = scheduler._checkin_one(acc, "manual-one")
    return {"ok": r["ok"], "message": r["message"], "reward": r["reward"],
            "total_credits": r.get("total_credits"), "streak_days": r.get("streak_days"),
            "available_credits": r.get("available_credits")}


@app.post("/api/accounts/{account_id}/refresh-quota")
def api_refresh_quota_one(account_id: int):
    """手动刷新单个账号额度（真实可用积分 + 到期时间）。

    升级批1：走与巡检相同的单飞事务（按账号锁 + CAS + pending + 错误分类），
    不再自己直接调 query_quota_full —— 否则手动刷新与巡检/网关并发时会重放 RT。
    """
    acc = db.get_account(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    try:
        scheduler._refresh_one_quota(acc)
    except Exception as e:
        log.exception("手动刷新额度失败 %s", acc["name"])
        return {"ok": False, "quota_total": None, "granted_total": None,
                "used_total": None, "expire_at": None, "days_left": None,
                "message": "刷新失败: %s" % str(e)[:150]}
    cur = db.get_account(account_id) or acc
    ok = bool(cur.get("quota_checked_at"))
    msg = cur.get("refresh_error") or ("ok" if ok else "未刷新（待核实/阻断/退避中）")
    return {"ok": ok and not cur.get("refresh_error"),
            "quota_total": cur.get("quota_total"),
            "granted_total": cur.get("quota_total"),
            "used_total": cur.get("quota_used"),
            "expire_at": cur.get("quota_expire_at"), "days_left": None,
            "message": msg, "refresh_error": cur.get("refresh_error") or "",
            "session_dead_count": cur.get("session_dead_count") or 0}


@app.post("/api/accounts/{account_id}/resolve-state")
def api_resolve_account_state(account_id: int, body: dict | None = None):
    """手动解除账号的刷新阻断标记（升级批1：待核实 pending / 待复核 risk / 全部）。

    - flag=pending（默认）：清 pending 记录，允许下一次巡检立即重试一次；
    - flag=risk：人工复核无误后解除 account_risk 暂停；
    - flag=all：清 pending + token_unsaved + account_risk + session_dead 计数，
      并把面板状态从 error 复位为 active（仅在已确认令牌有效/已重登后使用）。
    """
    acc = db.get_account(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    flag = ((body or {}).get("flag") or "pending").strip().lower()
    rg = _rg()
    name = acc["name"]
    if flag == "pending":
        rg.clear_pending(name)
        db.update_account(account_id, refresh_error="")
    elif flag == "risk":
        rg.clear_risk(name)
        db.update_account(account_id, refresh_error="", reauth_needed=0)
    elif flag == "all":
        rg.reset_account(name)
        db.update_account(account_id, refresh_error="", reauth_needed=0,
                          session_dead_count=0, next_refresh_at=0,
                          status=("active" if acc.get("status") == "error" else acc.get("status")))
    else:
        raise HTTPException(400, "flag 只能是 pending / risk / all")
    log.info("手动解除刷新标记 account=%s flag=%s", name, flag)
    return {"ok": True, "flag": flag, "state": rg.get_account_state(name)}


@app.get("/api/growth/tasks")
def api_growth_tasks():
    """升级批2（P1）：成长任务分级全表与执行口径（供面板标注）。"""
    return {"scheduled_level": "claim", "manual_levels": ["manual"],
            "tasks": growth_client.growth_task_levels()}


@app.post("/api/accounts/{account_id}/growth")
def api_growth_manual(account_id: int, body: dict | None = None):
    """面板手动触发成长中心（可执行点亮类；定时只跑幂等领奖类）。"""
    acc = db.get_account(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    mode = ((body or {}).get("mode") or "manual").strip().lower()
    if mode not in ("manual", "scheduled"):
        raise HTTPException(400, "mode 只能是 manual / scheduled")
    try:
        r = growth_client.run_growth(acc["token"], acc["user_id"], mode=mode)
    except Exception as e:
        log.exception("手动成长中心异常 %s", acc["name"])
        raise HTTPException(500, "成长中心执行失败: %s" % str(e)[:150])
    if r.get("new_rt") and r["new_rt"] != acc["token"]:
        db.update_account(account_id, token=r["new_rt"])
        try:
            gateway_sync.sync_gateway_rt(acc["name"], r["new_rt"])
        except Exception:
            log.exception("手动成长令牌同步网关失败 %s", acc["name"])
    db.add_checkin_log(account_id, bool(r.get("ok")),
                       "成长中心(%s)：%s" % ("手动" if mode == "manual" else "定时",
                                          (r.get("report") or "")[:400]),
                       str(r.get("credits_gained") or ""))
    return {"ok": bool(r.get("ok")), "mode": r.get("mode"),
            "report": r.get("report"), "credits_gained": r.get("credits_gained"),
            "skipped_manual": r.get("skipped_manual") or []}


# ---------- 手动切换代理账号（置顶） ----------
#
# 置顶必须写网关真正读取的那份文件：rotator 的 PIN_FILE = WB_ROTATOR_HOME/pin.json。
# 早期这里用 __file__ 上溯三层推导，容器内会落到 /wb-rotator/pin.json（镜像根目录），
# 结果面板显示"已切换"、网关却纹丝不动。

def _rotator_home():
    """rotator 数据目录（与 app/gateway_sync.py 同一解析规则）"""
    return gateway_sync.rotator_home()


def _pin_file():
    return _rotator_home() / "pin.json"


def _limits_file():
    return _rotator_home() / "usage_limits.json"


def _load_usage_limits():
    """每账号×每模型的每日限量配置（{"账号|模型": {"requests":N,"tokens":N}}，0=不限）。

    官方产品配置只有积分单价、无每日限额字段，故限量为面板侧可配置项。
    """
    try:
        p = _limits_file()
        if p.is_file():
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("limits"), dict):
                return data["limits"]
    except Exception:
        pass
    return {}


def _save_usage_limits(limits):
    """原子写限额配置，避免并发/中途失败写坏文件"""
    try:
        p = _limits_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = str(p) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"limits": limits}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(p))
        return True
    except Exception:
        return False


def _gateway_accounts():
    """网关账号池（rotator 的 accounts.json）。

    面板的 status 与网关的 disabled 是两套独立状态：账号可能在面板里正常，
    但网关侧被禁用而跳过。必须读出来才能解释"切过去却没用上"。
    B2: 返回前按 (priority, name) 排序——选号顺序以 priority 字段为准，
    不依赖文件物理顺序（OAuth 入库是 append，文件顺序≠优先级顺序）。
    """
    try:
        with open(_rotator_home() / "accounts.json", encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        return []
    accs = d if isinstance(d, list) else (d.get("accounts") or [])
    accs = [a for a in accs if isinstance(a, dict)]
    accs.sort(key=lambda a: (a.get("priority", 100), a.get("name") or ""))
    return accs


def _remove_gateway_account(name: str) -> bool:
    """从 rotator 的 accounts.json 删除指定 name 的「仅代理」账号。

    采用与 rotator 自身 save_accounts 一致的原子写（临时文件 + os.replace），
    且整段读-改-写持有跨进程文件锁（A2：网关进程可能同时在回写轮换令牌）。
    返回 True 表示确有删除；若池中不存在该账号返回 False。
    若被删账号恰是当前 pin（手动置顶）账号，顺手清理 pin.json，
    避免 rotator 在选号时仍指向已删除的账号。
    """
    target = (name or "").strip()
    if not target:
        return False
    with gateway_sync.gateway_file_lock() as path:
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f) or {}
        except Exception:
            return False
        is_list = isinstance(raw, list)
        lst = raw if is_list else (raw.get("accounts") or [])
        new_lst = [a for a in lst if (a.get("name") or "").strip() != target]
        if len(new_lst) == len(lst):
            return False
        out = new_lst if is_list else {"accounts": new_lst}
        tmp = str(path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(path))
    # 清理 pin（若存在且指向被删账号）
    try:
        pf = _pin_file()
        if os.path.isfile(pf):
            with open(pf, encoding="utf-8") as f:
                pin = json.load(f) or {}
            if (pin.get("name") or "").strip() == target:
                os.remove(pf)
    except Exception:
        pass
    return True


def _rotator_pinned_name():
    """网关当前置顶的账号名（读 pin.json，与 rotator 同源）"""
    try:
        with open(_pin_file(), encoding="utf-8") as f:
            return (json.load(f) or {}).get("name") or None
    except Exception:
        return None


def _name_match(a, b):
    """与 rotator 一致的宽容匹配：全等，或一方为另一方的前缀。
    面板名「主号(主人)」/池名「主号」这类差异要视为同一账号。"""
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def _resolve_name(target, candidates):
    """B3: 在候选名集合中把 target 解析为唯一账号名（与 rotator.resolve_name 同规则）。

    _name_match 是成对比较，「备用1」对「备用10」也算命中，多候选时会串号。
    按名找唯一账号的路径必须先经这里：全等优先，前缀仅唯一命中时生效。
    """
    if not target:
        return None
    cands = [c for c in candidates if c]
    if target in cands:
        return target
    hits = [c for c in cands if c.startswith(target) or target.startswith(c)]
    return hits[0] if len(hits) == 1 else None


@app.get("/api/pin-account")
def api_get_pin():
    """当前手动置顶的代理账号（读 rotator 的 pin.json）"""
    return {"name": _rotator_pinned_name()}


@app.post("/api/pin-account")
def api_set_pin(body: dict):
    """手动切换：把指定账号置顶为代理当前使用的账号（写 pin.json，rotator 实时读取）"""
    name = (body or {}).get("name")
    if name:
        # 允许置顶「仅存在于网关池」的账号（面板无独立令牌，但网关能直接用它）
        names = {a["name"] for a in db.list_accounts()}
        if name not in names:
            gw_names = [(g.get("name") or "") for g in _gateway_accounts()]
            if not any(_name_match(name, g) for g in gw_names if g):
                raise HTTPException(404, "账号不存在: %s" % name)
    pin_file = _pin_file()
    if name:
        pin_file.parent.mkdir(parents=True, exist_ok=True)
        # 原子写（tmp + replace），与本文件其他 JSON 写入口径一致：
        # rotator 每次选号都会立刻重新解析该文件，不能让它读到半截内容
        tmp = str(pin_file) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"name": name, "at": scheduler.time_str()}, f, ensure_ascii=False)
        os.replace(tmp, str(pin_file))
    elif pin_file.exists():
        pin_file.unlink()  # 清除置顶，恢复按优先级自动选择
    return {"ok": True, "pinned": name, "path": str(pin_file)}


@app.post("/api/accounts/{account_id}/validate")
def api_validate_token(account_id: int):
    """验证 token 有效性"""
    acc = db.get_account(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    ok, msg = wb.validate_token(acc["token"])
    if ok:
        db.update_account(account_id, status="active")
    return {"ok": ok, "message": msg}


# ---------- 签到 / 日志 / 调度 ----------

@app.post("/api/checkin/all")
def api_checkin_all():
    results = scheduler.run_checkin_all(trigger_source="manual-all")
    return {"results": results}


@app.get("/api/logs")
def api_logs(limit: int = Query(100, le=500), account_id: int | None = None):
    return {"logs": db.recent_logs(limit, account_id)}


# 网关协议与模型路由（A 包）：与 wb-rotator 的 MODEL_ROUTES 同规则——
# 默认档位表 + 环境变量 WB_MODEL_ROUTES(JSON) 覆盖。两进程在 deploy 里
# 共享同一份环境变量；分开部署时以网关侧 env 为准，此处仅作面板展示。
_DEFAULT_MODEL_ROUTES = {
    "opus": "glm-5.3-flash",
    "sonnet": "glm-5.3-flash",
    "haiku": "deepseek-v4.1-flash",
}
# 与 wb-rotator 的 QUOTA_MODELS / MODEL_WHITELIST 同一份 6 模型清单
# （2026-12-16 对齐 WorkBuddy：旗舰三模型已接入；deepseek-v4.1-flash 上游
#  版本标签更新为 V4.1-Flash-1214，参数未变；hy4free 已下线移除）。
_GATEWAY_MODELS = [
    "glm-5.3-flash", "deepseek-v4.1-flash", "hy4flash-free",
    "deepseek-v4-pro", "kimi-k3-1", "glm-5.4",
]


@app.get("/api/gateway-info")
def api_gateway_info():
    routes = dict(_DEFAULT_MODEL_ROUTES)
    raw = os.environ.get("WB_MODEL_ROUTES", "")
    if raw:
        try:
            extra = json.loads(raw)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if isinstance(k, str) and isinstance(v, str):
                        routes[k.strip().lower()] = v.strip()
        except Exception:
            pass
    return {
        "endpoints": [
            {"path": "/v1/chat/completions", "name": "Chat Completions",
             "clients": "OpenAI SDK / 通用客户端"},
            {"path": "/v1/messages", "name": "Anthropic Messages",
             "clients": "Claude Code"},
            {"path": "/v1/responses", "name": "Responses",
             "clients": "Codex"},
            {"path": "/v1/models", "name": "模型列表",
             "clients": "全部"},
        ],
        "routes": routes,
        "models": list(_GATEWAY_MODELS),
    }


@app.get("/api/settings")
def api_get_settings():
    return {"settings": db.get_settings()}


@app.put("/api/settings")
def api_set_settings(s: SettingsIn):
    changed = []
    for k, v in s.model_dump().items():
        if v is not None:
            db.set_setting(k, v)
            changed.append(k)
    if "checkin_time" in changed:
        scheduler.reschedule_checkin()
    return {"ok": True, "changed": changed}


# ---------- 独立健康与聚合诊断（批次4 项4） ----------
_MGR_START_TS = time.time()


def _manager_health():
    """manager 进程独立健康状态：存活、DB 概况、调度器、账号池、最近错误。"""
    try:
        conn = db.get_db()
        rows = {t: conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                for t in ("accounts", "checkin_logs", "settings")}
    except Exception as e:
        rows = None
        db_err = str(e)[:200]
    else:
        db_err = ""
    accounts = db.list_accounts()
    active = [a for a in accounts if a.get("status") == "active"]
    error_accs = [a for a in accounts if a.get("status") == "error"]
    # 调度器任务概况
    jobs = []
    try:
        sched = scheduler._scheduler
        if sched is not None:
            jobs = [{"id": j.id, "name": j.name} for j in sched.get_jobs()]
    except Exception:
        jobs = []
    # 最近错误：签到日志里最近的失败记录
    recent_errors = []
    try:
        for r in db.recent_logs(limit=20):
            if not r.get("ok"):
                recent_errors.append({
                    "ts": r.get("created_at"), "account": r.get("account_name"),
                    "message": (r.get("message") or "")[:200]})
            if len(recent_errors) >= 5:
                break
    except Exception:
        pass
    return {
        "status": "ok" if db_err == "" else "error",
        "process": "manager",
        "uptime_seconds": round(time.time() - _MGR_START_TS, 1),
        "db_rows": rows,
        "db_error": db_err,
        "scheduler_jobs": jobs,
        "accounts_total": len(accounts),
        "accounts_active": len(active),
        "accounts_error": len(error_accs),
        "recent_errors": recent_errors,
    }


@app.get("/api/health")
def api_health():
    """manager 独立健康端点（不再只靠容器二元探活）。"""
    return _manager_health()


def _rotator_health_via_http():
    """通过本地 HTTP 拉取 rotator 的独立健康状态（同容器 127.0.0.1）。

    rotator 不可达时返回 status=down，不抛异常——聚合诊断要能如实反映
    「网关挂了」这一事实，而不是把自己也带崩。
    """
    import urllib.request
    port = os.environ.get("WB_PORT_ROTATOR", "8310")
    key = os.environ.get("WB_ROTATOR_KEY", "")
    headers = {"Authorization": "Bearer " + key} if key else {}
    req = urllib.request.Request("http://127.0.0.1:%s/health" % port, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"status": "down", "process": "rotator",
                "error": str(e)[:200]}


def _rotator_snapshot_via_http():
    """二期第 2 批：从同容器 rotator 拉只读额度快照；不可达返回 down 结构不抛异常。"""
    import urllib.request
    port = os.environ.get("WB_PORT_ROTATOR", "8310")
    key = os.environ.get("WB_ROTATOR_KEY", "")
    headers = {"Authorization": "Bearer " + key} if key else {}
    req = urllib.request.Request("http://127.0.0.1:%s/quota/snapshot" % port,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"status": "down", "process": "rotator", "cells": [],
                "quota_enabled": False, "error": str(e)[:200]}


@app.get("/api/model-quotas")
def api_model_quotas():
    """只读额度快照：透传 rotator 数据，附加展示状态与 manager 侧时间戳。"""
    snap = _rotator_snapshot_via_http()
    snap["generated_at"] = scheduler.time_str()
    cells = snap.get("cells")
    if isinstance(cells, list):
        for cell in cells:
            if isinstance(cell, dict):
                cell.update(qstatus.merge_cell_status(cell))
    return snap


@app.get("/api/model-quotas/events")
def api_model_quota_events(limit: int = Query(50, ge=1, le=200)):
    """只读额度事件：按 id 倒序返回最近 N 条，不返回 raw_headers/raw_body 全文。"""
    import sqlite3
    fields = ("created_at", "account_name", "model_id", "event_type",
              "http_status", "error_code", "retry_after", "reset_at",
              "raw_headers", "raw_body")
    try:
        conn = db.get_db()
        rows = conn.execute(
            "SELECT %s FROM model_quota_events ORDER BY id DESC LIMIT ?" % ",".join(fields),
            (limit,)).fetchall()
    except Exception:
        # 兼容引擎尚未跑过、表不存在的环境
        return []
    out = []
    for r in rows:
        item = {k: r[k] for k in fields if not k.startswith("raw_")}
        item["has_raw"] = bool(r["raw_headers"] or r["raw_body"])
        out.append(item)
    return out


@app.get("/api/diagnostics")
def api_diagnostics():
    """聚合诊断：一条端点看两进程状态、账号池概况、最近错误。"""
    mgr = _manager_health()
    rot = _rotator_health_via_http()
    return {
        "generated_at": scheduler.time_str(),
        "manager": mgr,
        "rotator": rot,
        "overall": "ok" if (mgr.get("status") == "ok" and rot.get("status") == "ok")
                   else "degraded",
    }



# ---------- 额度自动切换 API（核心） ----------

def _gateway_state(name):
    """该账号在网关池里的记录；None 表示网关池中没有该账号（B3: 唯一解析）"""
    return gateway_sync.find_pool_entry(_gateway_accounts(), name)


def _pick_gateway_active():
    """按网关的真实规则选号：accounts.json 已按 priority 排序（_gateway_accounts 保证），
    跳过「网关侧禁用」和「额度耗尽」的账号，取第一个能用的。
    面板自己的 pick_active_account 不知道网关的 disabled，不能拿来替代。
    面板↔网关的名字配对走唯一解析（B3），前缀多命中时跳过该网关条目，不猜。
    """
    panel = db.list_accounts(include_disabled=False)
    panel_names = [a["name"] for a in panel]
    for g in _gateway_accounts():
        if g.get("disabled"):
            continue
        pname = _resolve_name(g.get("name") or "", panel_names)
        if not pname:
            continue
        a = next(x for x in panel if x["name"] == pname)
        avail = db.account_available_credits(a)
        if avail is not None and avail <= 0:
            continue
        return a
    return None


@app.get("/api/active-account")
def api_active_account():
    """返回当前实际在使用的账号。

    口径与网关一致：置顶账号优先，但它若在网关侧被禁用/耗尽，网关会跳过，
    此时必须按网关的选号规则回退，否则面板又会与实际不符。
    """
    pinned = _rotator_pinned_name()
    warning = ""
    acc = None

    if pinned:
        pin_gw = _gateway_state(pinned)
        if pin_gw and pin_gw.get("disabled"):
            warning = "置顶账号「%s」在网关侧已禁用" % pinned
        else:
            # B3: 置顶名先在面板账号里唯一解析，再取该账号（防前缀串号）
            panel = db.list_accounts(include_disabled=False)
            pname = _resolve_name(pinned, [a["name"] for a in panel])
            if pname:
                cand = next(a for a in panel if a["name"] == pname)
                avail = db.account_available_credits(cand)
                if avail is None or avail > 0:
                    acc = cand
            if acc is None and pin_gw:
                # 仅存在于网关池的账号（面板没有独立令牌）：用网关记录合成一条，
                # 否则置顶它之后横幅会错误地回退显示别的账号。
                acc = {
                    "id": None, "name": pin_gw.get("name") or pinned, "user_id": "",
                    "priority": pin_gw.get("priority", 100),
                    "quota_total": 0, "quota_used": 0, "quota_checked_at": None,
                    "status": "gateway", "token": "", "gateway_only": True,
                    "last_credits": pin_gw.get("last_credits"),
                }

    if acc is None:
        acc = _pick_gateway_active() or db.pick_active_account()
        if warning and acc:
            warning += "，请求实际顺延到「%s」" % acc["name"]

    if not acc:
        raise HTTPException(503, "没有可用账号：所有账号额度耗尽或已停用")

    if acc.get("gateway_only"):
        # 仅代理池账号没有独立令牌与周期额度，直接用网关缓存的可用积分展示
        acc["quota_percent"] = None
        acc["available_credits"] = acc.get("last_credits")
        acc["token"] = ""
    else:
        acc["quota_percent"] = db.account_quota_percent(acc)
        acc["available_credits"] = db.account_available_credits(acc)
        acc["token"] = acc["token"][:8] + "****"
    acc["pinned"] = bool(pinned) and _resolve_name(
        pinned, [acc["name"]]) == acc["name"]
    gw = _gateway_state(acc["name"])
    acc["gateway_disabled"] = bool(gw.get("disabled")) if gw else None
    return {"active": acc, "pinned": pinned, "warning": warning}


# ---------- 官方 OAuth 设备授权登录（免手工导出令牌） ----------
#
# 设计要点：
#  - 授权会话只放内存（TTL 600s），status=ok 之前不写任何账号数据；
#    refresh token 只经后端流转，返回前端的只有 8 位掩码。
#  - 一次授权同时写「面板 db」与「网关 accounts.json」：前者负责签到/额度，
#    后者负责代理调用。此前「添加账号」只写 db，需另行手工导入网关。
#  - accounts.json 用临时文件 + os.replace 原子替换，rotator 每次选号重读，
#    不会读到半截文件；配合 rotator 的会话动态同步，新账号无需重启容器。

class LoginStartIn(BaseModel):
    realm: str = "cn"            # cn=国内版 / intl=国际版
    name: str = ""               # 留空则用官方昵称 / 邮箱兜底
    priority: int = 100
    target_account_id: int | None = None   # 扫码重登救号：只更新该账号，禁止新建/覆盖他人


def _rg():
    """共享刷新状态模块（wb-rotator/refresh_guard.py）；容器内 /app 直接可 import。"""
    import sys as _sys
    try:
        import refresh_guard
        return refresh_guard
    except ImportError:
        pass
    _here = os.path.dirname(os.path.abspath(__file__))
    for _cand in (os.path.join(os.path.dirname(os.path.dirname(_here)), "wb-rotator"), "/app"):
        if os.path.isfile(os.path.join(_cand, "refresh_guard.py")) and _cand not in _sys.path:
            _sys.path.insert(0, _cand)
    import refresh_guard
    return refresh_guard


def _write_gateway_account(name, rt, priority=100):
    """把账号写入 rotator 的 accounts.json；同名更新令牌，否则追加。

    整段读-改-写持有跨进程文件锁（A2）；同名判定走 gateway_sync 的
    全等优先/前缀唯一规则（B3），前缀多命中时按新账号追加，不误伤同名前缀的账号。
    """
    with gateway_sync.gateway_file_lock() as path:
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f) or {}
        except Exception:
            raw = {}
        accs = raw if isinstance(raw, list) else (raw.get("accounts") or [])

        target = gateway_sync.find_pool_entry(accs, name)
        if target is None:
            accs.append({"name": name, "refresh_token": rt, "priority": priority,
                         "exhausted_date": "", "disabled": False})
            action = "added"
        else:
            target["refresh_token"] = rt
            target["disabled"] = False
            target["exhausted_date"] = ""
            action = "updated"

        out = accs if isinstance(raw, list) else {"accounts": accs}
        tmp = str(path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(path))
        return action


def _import_oauth_account(cred):
    """授权成功后双写入库（升级批1：扫码重登救号闭环）。

    - 指定 target_account_id（从死号卡片「重新登录」进入）：只允许更新该账号；
      若扫码得到的新 user_id 与目标账号已有 user_id 不一致 → 抛错停下，不新建、不覆盖。
    - 未指定（普通新增/扫码）：先按 user_id 匹配已有账号；没有则按名称匹配。
      名称命中但 user_id 不一致 → 抛错停下，禁止静默覆盖别的号。
    - 命中已有账号：轮换 RT、status 转 active、清 exhausted_date / session_dead /
      待核实(pending) / token_unsaved / account_risk 标记，同步网关 accounts.json；
      rotator 每次取令牌都重读 accounts.json（RT 变化即作废旧 AT 缓存），免重启即生效。
    """
    p = cred.get("profile") or {}
    rt = cred["refresh_token"]
    uid = str(p.get("uid") or p.get("email") or "").strip()
    target_id = cred.get("target_account_id")
    priority = int(cred.get("priority") or 100)
    accounts = db.list_accounts()
    existing = None
    display_name = (cred.get("name") or "").strip()

    if target_id:
        existing = db.get_account(int(target_id))
        if not existing:
            raise ValueError("目标账号不存在(id=%s)，已停止入库" % target_id)
        old_uid = str(existing.get("user_id") or "").strip()
        if uid and old_uid and uid != old_uid:
            raise ValueError(
                "扫码登录的账号(%s)与目标账号「%s」不是同一个(user_id 不一致)，已停止入库，"
                "未改动任何数据；请确认扫的是该账号，或取消后改用「添加账号」。" %
                (uid[:8] + "…" if len(uid) > 8 else uid, existing["name"]))
    else:
        if uid:
            same_uid = [a for a in accounts if str(a.get("user_id") or "").strip() == uid]
            if same_uid:
                existing = same_uid[0]
        if existing is None:
            display_name = (display_name or (p.get("nickname") or "").strip()
                            or (p.get("email") or "").strip()
                            or ("授权账号-" + rt[:8]))
            same_name = [a for a in accounts if a["name"] == display_name]
            if same_name:
                cand = same_name[0]
                old_uid = str(cand.get("user_id") or "").strip()
                if uid and old_uid and uid != old_uid:
                    raise ValueError(
                        "账号名称「%s」已被另一个账号占用(user_id 不一致)，已停止入库，"
                        "请更换名称或放弃本次授权。" % display_name)
                existing = cand

    if existing:
        name = existing["name"]
        rg = _rg()
        rg.reset_account(name)   # 清 pending / token_unsaved / account_risk / session_dead
        db.update_account(
            existing["id"], token=rt, user_id=uid or existing.get("user_id") or "",
            status="active", reauth_needed=0, session_dead_count=0,
            refresh_error="", next_refresh_at=0, token_refreshed_at=time.time(),
            token_expires_at=0,
        )
        panel, pid = "updated", existing["id"]
    else:
        name = display_name or ("授权账号-" + rt[:8])
        pid = db.add_account(name, uid, rt, priority)
        panel = "added"
        db.update_account(pid, token_refreshed_at=time.time(), reauth_needed=0)
    gw = _write_gateway_account(name, rt, priority or 100)
    # 只记名称与动作，绝不把令牌写进日志
    log.info("官方授权账号入库 name=%s realm=%s panel=%s gateway=%s target=%s",
             name, cred.get("realm"), panel, gw, target_id or "-")
    return {"name": name, "uid": uid, "realm": cred.get("realm"),
            "panel": panel, "panel_id": pid, "gateway": gw}


@app.post("/api/login/start")
def api_login_start(body: LoginStartIn):
    name, priority, target = body.name, body.priority, body.target_account_id
    if target:
        acc = db.get_account(target)
        if not acc:
            raise HTTPException(404, "目标账号不存在")
        name = acc["name"]               # 救号只更新目标账号，名称/置顶权重沿用
        priority = acc.get("priority") or 100
    try:
        return oauth_login.start(body.realm, name, priority, target_account_id=target)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("申请官方授权失败")
        raise HTTPException(502, "申请授权失败: %s" % str(e)[:150])


@app.get("/api/login/poll")
def api_login_poll(state: str):
    r = oauth_login.poll(state)
    if r.get("status") == "ok":
        cred = oauth_login.get_credential(state)
        if cred:
            try:
                r["import_result"] = _import_oauth_account(cred)
                oauth_login.finish(state)   # 入库成功后销毁内存里的凭据
                r["message"] = "授权成功，账号已写入面板与代理池"
            except Exception as e:
                log.exception("授权账号入库失败")
                r["status"] = "error"
                r["message"] = "入库失败: %s" % str(e)[:150]
    return r


@app.post("/api/login/cancel")
def api_login_cancel(body: dict):
    return oauth_login.cancel((body or {}).get("state") or "")


@app.post("/api/switch/consume")
def api_switch_consume(req: SwitchRequest):
    """
    业务方调用示例：先取当前可用账号 → 扣减额度 → 若耗尽自动顺延到下一个账号
    返回本次应使用的账号与切换信息
    """
    acc = db.pick_active_account(exclude_ids=req.exclude_account_ids)
    if not acc:
        raise HTTPException(503, "没有可用账号（可能全部额度耗尽或被排除）")
    return {"active": {"id": acc["id"], "name": acc["name"], "user_id": acc["user_id"],
                       "priority": acc["priority"],
                       "quota_percent": db.account_quota_percent(acc)},
            "token_preview": acc["token"][:8] + "****",
            "message": f"当前使用账号: {acc['name']} (priority={acc['priority']})"}


# ---------- 静态资源 ----------

# 静态目录按文件位置解析，不依赖启动时的工作目录（此前相对路径 "static"
# 要求进程必须从 wb-manager/ 启动，换个 CWD 直接 RuntimeError 起不来）
_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_STATIC_INDEX = _STATIC_DIR / "index.html"       # 旧版单文件（/legacy 兜底与回滚基准）
_STATIC_DIST_DIR = _STATIC_DIR / "dist"          # wb-web 前端构建产物（Vite，可缺省）
_STATIC_DIST_INDEX = _STATIC_DIST_DIR / "index.html"
_STATIC_DIST_ASSETS = _STATIC_DIST_DIR / "assets"
app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
# 新版前端带 hash 的静态资源：仅当 dist/assets 目录存在时挂载，
# 纯 Python 单元测试环境 / 未构建产物时不挂载，避免 StaticFiles 初始化报错
if _STATIC_DIST_ASSETS.is_dir():
    app.mount("/assets", StaticFiles(directory=str(_STATIC_DIST_ASSETS)), name="assets")
