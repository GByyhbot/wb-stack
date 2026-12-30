# -*- coding: utf-8 -*-
"""
WorkBuddy 多账号管理平台 - WorkBuddy 客户端适配层（真实接口版）

已实测验证的官方接口（2026-11-06）：

1. 令牌刷新（refreshToken 会轮换，必须回写保存！）：
   POST https://copilot.tencent.com/v2/plugin/auth/token/refresh
   头: X-Refresh-Token: <rt> | X-Auth-Refresh-Source: plugin | X-Domain: copilot.tencent.com
   返回: {code:0, data:{accessToken, refreshToken}}

2. 签到状态（返回签到活动的累计总积分，不是可用余额！）：
   POST https://www.codebuddy.cn/v2/billing/meter/checkin-activity-status
   头: Authorization: Bearer <accessToken>
   返回 data: {today_checked_in, streak_days, total_credits, daily_credit, ...}
   ⚠️ total_credits 是签到活动累计发放的总积分，客户端"可用积分"另查接口 4。

3. 签到领取：
   POST https://www.codebuddy.cn/v2/billing/meter/daily-checkin
   返回 data.credit 为本次领取积分

4. 资源余额汇总（真实【可用积分】，2026-11-06 与客户端展示核对一致）：
   POST https://www.codebuddy.cn/billing/meter/get-user-resource-summary  （无 /v2 前缀！）
   头: Authorization: Bearer <accessToken> + 浏览器形态 User-Agent
   ⚠️ WAF 会拦截 python/Node 默认 UA（403 code=10085），UA 必须伪装。
   返回 data: {TotalCredits(可用), Packages[{CycleTotalCapacity,CycleUsedCapacity,
   CycleRemainCapacity}...], CreditGroups[...]}
   TotalCredits = 各套餐 CycleRemainCapacity 之和。

账号存储：每个账号保存自己的 refresh_token；access_token 短效，每次操作前现换现用。
"""
import json
import datetime as dt
import urllib.request
import urllib.error

REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"
BILLING_BASE = "https://www.codebuddy.cn/v2"
STATUS_PATH = "/billing/meter/checkin-activity-status"
CHECKIN_PATH = "/billing/meter/daily-checkin"
SUMMARY_URL = "https://www.codebuddy.cn/billing/meter/get-user-resource-summary"
EXPIRY_PATH = "/billing/meter/get-user-resource-free-packages"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) WorkBuddy/5.9.3 Chrome/136.0.0.0 Safari/537.36")
DEFAULT_TIMEOUT = 15


def _post(url, token=None, headers=None, payload=None, timeout=DEFAULT_TIMEOUT):
    data = json.dumps(payload if payload is not None else {}).encode("utf-8")
    h = {"Content-Type": "application/json", "Accept": "application/json",
         "User-Agent": "wb-manager/1.0"}
    if token:
        h["Authorization"] = "Bearer " + token
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(body)
            except json.JSONDecodeError:
                return resp.status, {"raw": body[:300]}
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(body)
            except json.JSONDecodeError:
                return e.code, {"raw": body[:300]}
        except Exception:
            return e.code, {}
    except Exception as e:
        return -1, {"error": str(e)}


def _rg():
    """惰性导入共享刷新防重放模块（wb-rotator/refresh_guard.py）。

    容器内 /app 直接可 import；仓库内回退到 ../wb-rotator。
    """
    import os as _os
    import sys as _sys
    try:
        import refresh_guard
        return refresh_guard
    except ImportError:
        pass
    here = _os.path.dirname(_os.path.abspath(__file__))
    for cand in (_os.path.join(_os.path.dirname(_os.path.dirname(here)), "wb-rotator"), "/app"):
        if _os.path.isfile(_os.path.join(cand, "refresh_guard.py")) and cand not in _sys.path:
            _sys.path.insert(0, cand)
    import refresh_guard  # noqa: F401
    return refresh_guard


def refresh_access_token(refresh_token, account=None):
    """
    用长效令牌换取接口令牌。
    返回 (ok, access_token, new_refresh_token, message)
    注意：refreshToken 官方会轮换，调用方必须保存返回的 new_refresh_token。

    升级批1（P0 防重放）：能定位到账号名时，刷新走与 rotator 共用的单飞事务
    （按账号锁 → CAS 采纳最新 RT → pending → 刷新 → 双存储落盘 → 清 pending）；
    定位不到（离线测试/未知令牌）保持裸刷新兼容。
    """
    if account is None:
        account = _resolve_account_by_rt(refresh_token)
    if account:
        ok, at, new_rt, msg, _kind = _guarded_refresh_manager(account, refresh_token)
        return ok, at, new_rt, msg
    headers = {
        "X-Refresh-Token": refresh_token,
        "X-Auth-Refresh-Source": "plugin",
        "X-Domain": "copilot.tencent.com",
    }
    status, body = _post(REFRESH_URL, headers=headers)
    if status == -1:
        return False, "", "", "网络错误: %s" % body.get("error", "unknown")
    if body.get("code") == 0 and isinstance(body.get("data"), dict):
        data = body["data"]
        at = data.get("accessToken") or ""
        new_rt = data.get("refreshToken") or ""
        if at:
            return True, at, new_rt, "ok"
        return False, "", "", "刷新应答缺少 accessToken"
    code = body.get("code")
    msg = body.get("msg") or str(body)[:150]
    return False, "", "", "刷新失败 code=%s %s" % (code, msg)


def _resolve_account_by_rt(refresh_token):
    """按 RT 反查账号名（先网关池后面板 DB）；查不到返回 None。"""
    if not refresh_token:
        return None
    try:
        from . import gateway_sync
        import json as _json
        path = gateway_sync.rotator_home() / "accounts.json"
        with open(path, encoding="utf-8") as f:
            raw = _json.load(f) or {}
        accs = raw if isinstance(raw, list) else (raw.get("accounts") or [])
        for a in accs:
            if isinstance(a, dict) and a.get("refresh_token") == refresh_token and a.get("name"):
                return a["name"]
    except Exception:
        pass
    try:
        from . import db
        for a in db.list_accounts():
            if a.get("token") == refresh_token and a.get("name"):
                return a["name"]
    except Exception:
        pass
    return None


def _persist_manager_rotation(name, new_rt, expires_at=0):
    """守卫事务内落盘：面板 DB + 网关 accounts.json；任一侧失败抛异常 → token_unsaved。"""
    if not new_rt:
        return
    import os as _os
    import time as _time
    from . import db, gateway_sync
    # 2026-12-30: 面板名可能带备注（备用1(向阳而生)）而网关名是裸名（备用1），
    # name 来自 _resolve_account_by_rt（先网关后面板），按全等优先/前缀唯一命中
    # 定位面板账号，避免精确名匹配落空导致面板 DB 未回写。
    acc = gateway_sync.find_pool_entry(db.list_accounts(), name)
    if acc:
        try:
            db.update_account(acc["id"], token=new_rt,
                              token_refreshed_at=_time.time(),
                              token_expires_at=float(expires_at or 0))
        except Exception as e:
            raise RuntimeError("面板 DB 落盘失败: %s" % str(e)[:80])
    try:
        with gateway_sync.gateway_file_lock() as path:
            if not path.is_file():
                return
            with open(path, encoding="utf-8") as f:
                raw = json.load(f) or {}
            accs = raw if isinstance(raw, list) else (raw.get("accounts") or [])
            target = gateway_sync.find_pool_entry(accs, name)
            if target is None:
                accs.append({"name": name, "refresh_token": new_rt,
                             "priority": (acc or {}).get("priority") or 100,
                             "exhausted_date": "", "disabled": False})
            else:
                target["refresh_token"] = new_rt
            out = accs if isinstance(raw, list) else {"accounts": accs}
            tmp = str(path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=2)
            _os.replace(tmp, str(path))
    except Exception as e:
        raise RuntimeError("网关 accounts.json 同步失败: %s" % str(e)[:80])


def _db_note_refresh_result(name, kind, detail="", count=0):
    """守卫事务的失败结果同步到面板 DB（session_dead 计数达标转 error）。"""
    try:
        from . import db, gateway_sync
        acc = gateway_sync.find_pool_entry(db.list_accounts(), name)
        if not acc:
            return
        if kind == "session_dead":
            rg = _rg()
            fields = {"session_dead_count": count, "refresh_error": "session_dead"}
            if count >= rg.SESSION_DEAD_THRESHOLD:
                fields.update(status="error", reauth_needed=1)
            db.update_account(acc["id"], **fields)
        elif kind == "account_risk":
            db.update_account(acc["id"], refresh_error="account_risk", reauth_needed=1)
        elif kind in ("throttle", "transient"):
            db.update_account(acc["id"], refresh_error=kind)
    except Exception:
        pass


def _guarded_refresh_manager(account, rt):
    """manager 侧按账号单飞刷新事务（与 rotator 共用 refresh_guard 的锁与状态文件）。

    返回 (ok, at, new_rt, msg, kind)，kind ∈ {ok, auth, network, throttle, risk}。
    流程：同进程单飞 → 按账号跨进程锁 → 锁内重读最新 RT(CAS) → 阻断/待核实/退避检查
    → 写 pending → 刷新 → 双存储落盘 → 清 pending。落盘任一侧失败标 token_unsaved。
    """
    import logging
    import time as _time
    rg = _rg()
    log = logging.getLogger("wb-manager.workbuddy_client")

    def _do():
        name = account
        try:
            with rg.account_refresh_lock(name):
                latest = read_latest_rt(name, fallback="")
                db_rt = ""
                try:
                    from . import db, gateway_sync
                    acc = gateway_sync.find_pool_entry(db.list_accounts(), name)
                    db_rt = (acc or {}).get("token") or ""
                except Exception:
                    pass
                cur_rt = latest or db_rt
                if rt and cur_rt and cur_rt != rt:
                    # CAS：传入 RT 已被别的路径轮换——绝不把旧 RT 发出去
                    log.info("[manager] %s 刷新 CAS：传入 RT 已被轮换，采纳最新 RT", name)
                    use_rt = cur_rt
                else:
                    use_rt = rt or cur_rt
                st = rg.get_account_state(name)
                if rg.is_blocked(name):
                    if st.get("token_unsaved"):
                        return False, "", "", "token_unsaved: 轮换未落盘，旧 RT 停用，请扫码重登", "auth"
                    if st.get("account_risk"):
                        return False, "", "", "account_risk: 账号受限，待人工复核", "risk"
                    return False, "", "", "session_dead: 连续失效已停用，请扫码重登", "auth"
                rem = rg.pending_remaining(name)
                if rem > 0:
                    return False, "", "", "pending: 上次刷新未落盘，%ds 后允许复核" % int(rem), "network"
                if rg.next_refresh_remaining(name) > 0:
                    return False, "", "", "backoff: 退避中，未到下次可刷时间", "throttle"
                rg.set_pending(name, use_rt)
                ok, at, new_rt, msg, status, body = refresh_access_token_ex(use_rt)
                if ok:
                    try:
                        _persist_manager_rotation(name, new_rt or use_rt,
                                                  rg.expires_at_from_body(body))
                    except Exception as e:
                        rg.mark_unsaved(name, str(e))
                        log.error("账号 %s 刷新成功但落盘失败，标记 token_unsaved: %s", name, str(e)[:100])
                        return False, "", "", "token_unsaved: %s" % str(e)[:80], "auth"
                    rg.clear_pending(name)
                    rg.reset_session_dead(name)
                    return True, at, new_rt, "ok", "ok"
                kind, detail = rg.classify_refresh_error(http_code=status, body=body, exc_text=msg)
                rg.clear_pending(name)
                if kind == "session_dead":
                    cnt = rg.bump_session_dead(name)
                    _db_note_refresh_result(name, kind, detail, cnt)
                    return False, "", "", "session_dead(count=%d): %s" % (cnt, detail), "auth"
                if kind == "throttle":
                    b = rg.backoff_seconds(st.get("backoff_seconds", 0), "throttle")
                    rg.update_account_state(name, backoff_seconds=b, next_refresh_at=_time.time() + b)
                    _db_note_refresh_result(name, kind, detail)
                    return False, "", "", "throttle: %s" % detail, "throttle"
                if kind == "account_risk":
                    rg.mark_risk(name, detail)
                    _db_note_refresh_result(name, kind, detail)
                    return False, "", "", "account_risk: %s" % detail, "risk"
                b = rg.backoff_seconds(st.get("backoff_seconds", 0), "transient")
                rg.update_account_state(name, backoff_seconds=b, next_refresh_at=_time.time() + b)
                _db_note_refresh_result(name, kind, detail)
                return False, "", "", "transient: %s" % detail, "network"
        except rg.LockTimeout as e:
            return False, "", "", "transient: %s" % e, "network"

    res = rg.run_singleflight(account, rt, _do)
    return res or (False, "", "", "transient: 并发刷新等待超时", "network")


def refresh_access_token_ex(refresh_token):
    """带错误分类的刷新（升级批1 P0）：返回 (ok, access_token, new_rt, msg, http_code, body)。

    错误分类统一走 refresh_guard.classify_refresh_error，映射见施工令第四节第 5 项：
    transient / throttle / session_dead / account_risk。
    """
    headers = {
        "X-Refresh-Token": refresh_token,
        "X-Auth-Refresh-Source": "plugin",
        "X-Domain": "copilot.tencent.com",
    }
    status, body = _post(REFRESH_URL, headers=headers)
    if status == -1:
        return False, "", "", "网络错误: %s" % body.get("error", "unknown"), None, body
    if body.get("code") == 0 and isinstance(body.get("data"), dict):
        data = body["data"]
        at = data.get("accessToken") or ""
        new_rt = data.get("refreshToken") or ""
        if at:
            return True, at, new_rt, "ok", status, body
        return False, "", "", "刷新应答缺少 accessToken", status, body
    code = body.get("code")
    msg = body.get("msg") or str(body)[:150]
    return False, "", "", "刷新失败 code=%s %s" % (code, msg), status, body


def classify_refresh_failure(status, body):
    """统一分类：返回 (kind, detail)。kind ∈ transient/throttle/session_dead/account_risk。"""
    rg = _rg()
    return rg.classify_refresh_error(http_code=status, body=body)


def read_latest_rt(name, fallback=""):
    """锁内重读网关 accounts.json 该账号最新 RT（manager 侧 CAS 探测）。"""
    try:
        from . import gateway_sync
        path = gateway_sync.rotator_home() / "accounts.json"
        import json as _json
        with open(path, encoding="utf-8") as f:
            raw = _json.load(f) or {}
        accs = raw if isinstance(raw, list) else (raw.get("accounts") or [])
        entry = gateway_sync.find_pool_entry(accs, name)
        if entry and entry.get("refresh_token"):
            return entry["refresh_token"]
    except Exception:
        pass
    return fallback


def checkin(refresh_token, user_id=None):
    """
    执行签到（查询状态 → 未签则领取）。
    传入账号的 refresh_token，内部自动换 access_token。
    返回 (ok, message, reward, new_refresh_token, total_credits, streak_days)
      - new_refresh_token 轮换后非空，调用方必须回写
      - total_credits 为签到活动【累计总积分】（非可用余额，仅参考）
      - streak_days 为接口返回的真实连签天数（可能为 None）
    """
    ok, at, new_rt, msg = refresh_access_token(refresh_token)
    if not ok:
        return False, msg, "", "", None, None

    # 1) 查询状态
    status, body = _post(BILLING_BASE + STATUS_PATH, token=at)
    if status == -1:
        return False, "网络错误: %s" % body.get("error", ""), "", new_rt, None, None
    if body.get("code") == 0 and body.get("data"):
        d = body["data"]
        total = d.get("total_credits")
        streak = d.get("streak_days")
        if d.get("today_checked_in"):
            return True, "今日已签到（连续 %s 天）" % (streak if streak is not None else "?"), \
                   "0", new_rt, total, streak
    elif status != 200:
        return False, "HTTP %s: %s" % (status, str(body)[:150]), "", new_rt, None, None

    # 2) 领取签到
    status, body = _post(BILLING_BASE + CHECKIN_PATH, token=at)
    if status == -1:
        return False, "网络错误: %s" % body.get("error", ""), "", new_rt, None, None
    if body.get("code") == 0 and body.get("data"):
        d = body["data"]
        credit = d.get("credit") or d.get("daily_credit") or d.get("today_credit") or ""
        total = d.get("total_credits")
        # 领取接口可能不返回连签天数，再查一次状态
        streak = d.get("streak_days")
        if streak is None:
            _s, st_body = _post(BILLING_BASE + STATUS_PATH, token=at)
            if _s == 200 and st_body.get("code") == 0 and st_body.get("data"):
                streak = st_body["data"].get("streak_days")
                if total is None:
                    total = st_body["data"].get("total_credits")
        return True, "签到成功，+%s 积分" % credit, str(credit), new_rt, total, streak
    # code=10001 或已签提示
    msg2 = body.get("msg") or ""
    if "10001" in str(body.get("code")) or "已签" in msg2:
        return True, "今日已签到", "0", new_rt, None, None
    return False, "HTTP %s: %s" % (status, msg2 or str(body)[:150]), "", new_rt, None, None


def _billing_get_summary(at):
    """带浏览器 UA 请求余额汇总（WAF 拦截默认 UA）。返回解析后的 dict 或 None"""
    req = urllib.request.Request(SUMMARY_URL, data=b"{}", method="POST")
    req.add_header("Authorization", "Bearer " + at)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", BROWSER_UA)  # 缺失会被 WAF 403
    try:
        with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None
    if body.get("code") == 0 and isinstance(body.get("data"), dict):
        return body["data"]
    return None


def query_quota_full(refresh_token):
    """
    一次刷新同时拿【可用积分 + 总发放/已用 + 积分到期时间】。
    到期实现：summary 拿套餐 PackageCodes → free-packages 查各包 CycleEndTime，取最早。
    返回 dict: {ok, available, granted, used, expire_at, days_left, msg, new_rt}
    """
    ok, at, new_rt, msg = refresh_access_token(refresh_token)
    if not ok:
        return {"ok": False, "available": None, "granted": None, "used": None,
                "expire_at": None, "days_left": None, "msg": msg, "new_rt": ""}
    r = query_quota_at(at)
    r["new_rt"] = new_rt
    return r


def query_quota_at(at):
    """用已有 access token 查询额度（不再刷新；避免二次轮换丢新 RT / 重放）。"""
    if not at:
        return {"ok": False, "available": None, "granted": None, "used": None,
                "expire_at": None, "days_left": None, "msg": "缺少 access token", "new_rt": ""}

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    d = _billing_get_summary(at)
    if not d:
        return {"ok": False, "available": None, "granted": None, "used": None,
                "expire_at": None, "days_left": None, "msg": "余额查询失败", "new_rt": ""}
    available = _f(d.get("TotalCredits"))
    pkgs = d.get("Packages") or []
    granted = sum(_f(p.get("CycleTotalCapacity")) or 0 for p in pkgs)
    used = sum(_f(p.get("CycleUsedCapacity")) or 0 for p in pkgs)

    # 积分到期：用套餐 code 查 free-packages 的 CycleEndTime
    expire_at, days_left = None, None
    codes = [p.get("PackageCode") for p in pkgs if p.get("PackageCode")]
    if codes:
        try:
            body = {"PageNumber": 1, "PageSize": 50, "Status": [0, 3], "PackageCodes": codes}
            req = urllib.request.Request("https://www.codebuddy.cn" + EXPIRY_PATH,
                                         data=json.dumps(body).encode(), method="POST")
            req.add_header("Authorization", "Bearer " + at)
            req.add_header("Content-Type", "application/json")
            req.add_header("Accept", "application/json")
            req.add_header("User-Agent", BROWSER_UA)
            with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
                ed = json.loads(resp.read().decode("utf-8", "replace"))
            times = []
            for a in ((ed.get("data") or {}).get("Accounts")) or []:
                cet = a.get("CycleEndTime")
                if cet:
                    times.append(cet)
            if times:
                earliest = min(times)  # 'YYYY-MM-DD HH:MM:SS' 字符串可直接比较
                expire_at = earliest
                days_left = (dt.datetime.strptime(earliest, "%Y-%m-%d %H:%M:%S")
                             - dt.datetime.now()).days
        except Exception:
            pass
    return {"ok": True, "available": available, "granted": granted or None,
            "used": used or None, "expire_at": expire_at, "days_left": days_left,
            "msg": "ok", "new_rt": ""}


def query_available_credits(refresh_token):
    """兼容包装：只取可用积分。返回 (ok, available, granted, used, msg, new_rt)"""
    r = query_quota_full(refresh_token)
    return (r["ok"], r["available"], r["granted"], r["used"], r["msg"], r["new_rt"])


def query_quota(refresh_token):
    """
    查询可用积分（真实剩余额度）。
    返回 (ok, credits, message, new_refresh_token)
    注意：旧版走签到接口 total_credits，那其实是累计总积分，已废弃。
    """
    ok, available, _g, _u, msg, new_rt = query_available_credits(refresh_token)
    return ok, available, msg, new_rt


def validate_token(refresh_token):
    """验证长效令牌有效性：尝试刷新"""
    ok, _at, _new, msg = refresh_access_token(refresh_token)
    return ok, msg
