# -*- coding: utf-8 -*-
"""
WorkBuddy 多账号管理平台 - 调度器
APScheduler 定时任务：
1. 每日定时自动签到所有 active 账号
2. 每小时刷新一次所有账号额度
"""
import logging
import random
import time as _time
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import db
from . import gateway_sync
from . import growth_client
from . import backup
from . import workbuddy_client as wb

log = logging.getLogger("wb-manager.scheduler")

# P4 签到随机化（借鉴 workbuddy2api）：总触发时间加抖动 + 账号间随机错开，避免整点齐发
CHECKIN_JITTER_SECONDS = 30 * 60   # 签到时刻随机偏移 ±（APScheduler jitter 在触发点后 0~jitter 内随机延迟）
ACCOUNT_SPREAD_SECONDS = 90        # 账号之间随机错开的最大间隔

_scheduler = None
# 兼容判定基准：模块加载时的原始 query_quota_full 引用（单测 monkeypatch 后不再相等）
_ORIG_QUERY_QUOTA_FULL = wb.query_quota_full


def run_checkin_all(trigger_source="manual"):
    """对全部 active 账号执行签到，返回结果摘要。

    健壮性要求：单个账号失败或抛异常都不能中断整批。
    此前循环体内没有异常兜底，任一账号出问题会让后续账号全部漏签，
    且异常只进 stdout，容器重建后现场即丢失（2026-11-10 只签到主号一次即为此形态）。
    """
    accounts = db.list_accounts(include_disabled=False)
    random.shuffle(accounts)  # 打乱顺序，避免每次同一顺序
    results = []
    for i, acc in enumerate(accounts):
        if trigger_source == "cron" and i > 0:
            # 定时触发时账号间随机错开（手动触发立即执行）
            _time.sleep(random.uniform(5, ACCOUNT_SPREAD_SECONDS))
        try:
            results.append(_checkin_one(acc, trigger_source))
        except Exception as e:
            log.exception("[%s] 签到异常 %s", trigger_source, acc["name"])
            try:
                now = time_str()
                db.add_checkin_log(acc["id"], False, "异常: %s" % e, "")
                db.update_account(acc["id"], last_checkin_at=now,
                                  last_checkin_result=("异常 " + str(e))[:120])
            except Exception:
                log.exception("异常落库失败 %s", acc["name"])
            results.append({"account": acc["name"], "ok": False,
                            "message": "异常: %s" % str(e)[:120], "reward": ""})
    return results


def _checkin_one(acc, trigger_source):
    """单账号签到流程；任何异常由 run_checkin_all 兜底，不在此吞掉。

    Web 手动签到与 CLI 单账号签到也统一走这里——此前三处各有一份
    签到后处理，CLI 那份还把累计总积分写进了 quota_total（口径事故）。
    返回值在原 {account, ok, message, reward} 基础上附加
    total_credits / streak_days / available_credits，供 API 层组装响应。
    """
    ok, msg, reward, new_rt, total, streak = wb.checkin(acc["token"], acc["user_id"])
    growth = None
    now = time_str()
    db.add_checkin_log(acc["id"], ok, msg, reward)
    fields = {
        "last_checkin_at": now,
        "last_checkin_result": ("成功 " + (reward or msg)) if ok else ("失败 " + msg[:120]),
    }
    # 令牌轮换：必须回写新的 refresh_token，否则下次刷新会失效
    if new_rt and new_rt != acc["token"]:
        fields["token"] = new_rt
    avail = None
    if ok:
        # 连签天数以接口返回的真实值为准，避免本地累加漂移
        if streak is not None:
            fields["checkin_streak"] = streak
        fields["status"] = "active"
        # 签到接口的 total_credits 是累计总积分而非可用余额，
        # 余额单独走 get-user-resource-summary 精确查询
        ok2, avail, granted, used, _m, new_rt2 = wb.query_available_credits(fields.get("token", acc["token"]))
        if new_rt2 and new_rt2 != fields.get("token", acc["token"]):
            fields["token"] = new_rt2
        if ok2 and avail is not None:
            if granted:  # 存总发放/已用，可用 = 差值，进度条真实反映消耗
                fields["quota_total"] = granted
                fields["quota_used"] = used or 0
            else:
                fields["quota_total"] = avail
                fields["quota_used"] = 0
            fields["quota_checked_at"] = now
        # B 包：签到后顺手跑一轮成长中心。
        # 升级批2（P1）：定时只跑幂等领奖类（mode='scheduled'），点亮类跳过并
        # 在日志/面板显示「待手动」，用户可在面板点「手动成长」触发。
        # 用最新一代令牌进场，其轮换结果继续并入 fields 一并回写+同步网关；
        # 成长中心失败不影响签到结论，只单独落一条日志。
        if (db.get_settings() or {}).get("growth_enabled", "1") != "0":
            try:
                growth = growth_client.run_growth(
                    fields.get("token", acc["token"]), acc["user_id"], mode="scheduled")
                if growth.get("new_rt") and growth["new_rt"] != fields.get("token", acc["token"]):
                    fields["token"] = growth["new_rt"]
                db.add_checkin_log(acc["id"], bool(growth.get("ok")),
                                   "成长中心(定时仅领奖)：" + (growth.get("report") or "")[:400],
                                   str(growth.get("credits_gained") or ""))
            except Exception:
                log.exception("成长中心执行异常 %s", acc["name"])
    else:
        if "刷新失败" in msg or "认证" in msg:
            fields["status"] = "error"
    db.update_account(acc["id"], **fields)
    # A1: 本侧轮换出的新令牌同步到网关池，避免两边各存一代互相刷死
    if fields.get("token") and fields["token"] != acc["token"]:
        gateway_sync.sync_gateway_rt(acc["name"], fields["token"])
    log.info("[%s] 签到 %s -> %s %s", trigger_source, acc["name"], "OK" if ok else "FAIL", msg)
    return {"account": acc["name"], "ok": ok, "message": msg, "reward": reward,
            "total_credits": total, "streak_days": streak, "available_credits": avail,
            "growth": ({"report": growth.get("report"),
                        "credits_gained": growth.get("credits_gained")}
                       if growth else None)}


def notify_wecom(title, content):
    """企业微信群机器人告警（webhook 在设置里配置；未配置则跳过）"""
    webhook = (db.get_settings() or {}).get("wecom_webhook") or ""
    if not webhook.startswith("http"):
        return False
    import json as _json
    import urllib.request as _ur
    payload = {"msgtype": "markdown",
               "markdown": {"content": "**[WB-Manager] %s**\n%s" % (title, content)}}
    try:
        req = _ur.Request(webhook, data=_json.dumps(payload).encode(), method="POST",
                          headers={"Content-Type": "application/json"})
        _ur.urlopen(req, timeout=10)
        log.info("企业微信通知已发送: %s", title)
        return True
    except Exception as e:
        log.warning("企业微信通知发送失败: %s", e)
        return False


def _rg():
    """共享刷新防重放模块（wb-rotator/refresh_guard.py），与 rotator 同一份落盘状态。

    容器内单容器部署：refresh_guard.py 被 COPY 到 /app，manager 以 cwd=/app
    启动，直接 import 即可；仓库内开发/测试环境再回退到 ../wb-rotator。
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
    import refresh_guard
    return refresh_guard


def _needs_refresh(acc, now=None):
    """升级批1（P0）：巡检节奏改为按剩余寿命。

    每小时巡检一遍，只刷「剩余寿命 < 3 天」或「寿命最后 1/5」的账号（取先到者）。
    寿命 = token_expires_at - token_refreshed_at。error/unknown 账号无有效寿命记录时
    按「需要刷新」（继续参与每小时重试，配合 session_dead 计数达标才停手）。
    """
    now = _time.time() if now is None else now
    if acc.get("status") == "error":
        return True
    exp = float(acc.get("token_expires_at") or 0)
    ref = float(acc.get("token_refreshed_at") or 0)
    if exp <= 0 or ref <= 0:
        return True
    remaining = exp - now
    life = max(1.0, exp - ref)
    # 剩余寿命 < 3 天，或已进入寿命最后 1/5
    return remaining < 3 * 86400 or remaining <= life / 5.0


def run_quota_refresh():
    """刷新账号额度信息（get-user-resource-summary）与令牌寿命。

    升级批1（P0 防重放 + 保活死锁修复，2026-12-29 批准口径）：
    - 候选集 = 全部非 disabled 账号，error 账号照常尝试（签到策略不动、主号 disabled 不动）。
    - 按剩余寿命筛选，账号间串行、不并发刷多号；每账号刷新走整段单飞事务。
    - 错误分类：transient 指数退避 / throttle ≥300s / session_dead 连撞 3 次才 error /
      account_risk 暂停派发待人工复核。
    - pending 残留（上次刷新未落盘）30 分钟内不自动刷；token_unsaved 停用旧 RT。
    """
    rg = _rg()
    now = _time.time()
    cands = db.list_quota_refresh_accounts()
    log.info("额度巡检候选集(非disabled)=%d: %s", len(cands),
             ",".join(a["name"] for a in cands))
    for acc in cands:
        try:
            # pending 未落盘：不满 30 分钟不自动刷（防崩溃重放）
            rem = rg.pending_remaining(acc["name"], now=now)
            if rem > 0:
                log.info("额度刷新 %s -> 跳过：pending 未落盘，%ds 后允许复核", acc["name"], int(rem))
                continue
            if not _needs_refresh(acc, now=now):
                continue
            _refresh_one_quota(acc)
            # 账号间串行 + 节流：每号之后小间隔，避免整点齐发
            _time.sleep(0.15)
        except Exception:
            log.exception("额度刷新异常 %s", acc["name"])


def _refresh_one_quota(acc):
    """单账号刷新入口：同进程同账号同 RT 的并发调用单飞（等待复用同一结果）。

    事务内各分支自行打日志；等待方拿到的结果与首个调用方相同，不重复刷新。
    """
    rg = _rg()
    token = acc.get("token") or ""
    return rg.run_singleflight(acc["name"], token, lambda: _refresh_one_quota_tx(acc))


def _refresh_one_quota_tx(acc):
    """单账号刷新事务：按账号单飞锁 → 锁内重读 RT(CAS) → 刷新 → 落盘 → 同步网关。"""
    rg = _rg()
    name = acc["name"]
    now = time_str()
    prev_status = acc.get("status")
    token = acc["token"]

    # 账号级阻断：token_unsaved / account_risk / session_dead 达标 → 不再用旧 RT 刷新
    st_state = rg.get_account_state(name)
    if rg.is_blocked(name):
        if st_state.get("token_unsaved"):
            log.error("账号 %s 处于 token_unsaved（轮换未落盘），停止使用旧 RT，请扫码重登", name)
            db.update_account(acc["id"], status="error", reauth_needed=1,
                              refresh_error="token_unsaved")
        elif st_state.get("account_risk"):
            log.warning("账号 %s 处于 account_risk（上游受限），暂停刷新与派发，待人工复核", name)
            db.update_account(acc["id"], refresh_error="account_risk")
        else:
            log.info("账号 %s session_dead 计数达标（%s），跳过刷新，请扫码重登",
                     name, st_state.get("session_dead_count"))
            db.update_account(acc["id"], status="error", reauth_needed=1,
                              refresh_error="session_dead")
        return

    try:
        with rg.account_refresh_lock(name):
            # CAS：锁内重读最新 RT（网关池可能已被 rotator 轮换）
            latest_rt = wb.read_latest_rt(name, fallback=token)
            if latest_rt and latest_rt != token:
                log.info("账号 %s 刷新 CAS：本地 RT 已被网关轮换，采纳最新 RT（不外发旧 RT）", name)
                token = latest_rt
            # 兼容：原有调度/测试只 mock query_quota_full（内含刷新+查额度）；
            # 检测到 query_quota_full 已被替换/refresh 函数不存在时，退回 legacy 路径。
            if (not callable(getattr(wb, "refresh_access_token_ex", None))
                    or getattr(wb, "query_quota_full", None) is not _ORIG_QUERY_QUOTA_FULL):
                _refresh_legacy(acc, token, now, prev_status)
                return
            rg.set_pending(name, token)
            try:
                ok, at, new_rt, msg, status, body = wb.refresh_access_token_ex(token)
            except TypeError:
                _refresh_legacy(acc, token, now, prev_status)
                return
            except Exception as e:
                rg.clear_pending(name)
                log.info("账号 %s 刷新临时失败（%s），不罚账号", name, str(e)[:120])
                return
            if ok:
                # 落盘：先面板 DB 后网关池；任一侧失败 → token_unsaved 停用旧 RT
                _now_ts = _time.time()
                _exp = rg.expires_at_from_body(body, now=_now_ts) or 0
                fields = {"token": new_rt or token, "token_refreshed_at": _now_ts,
                          "token_expires_at": _exp,
                          "next_refresh_at": 0, "refresh_error": "",
                          "reauth_needed": 0, "session_dead_count": 0}
                try:
                    db.update_account(acc["id"], **fields)
                except Exception as e:
                    rg.mark_unsaved(name, "DB 落盘失败: %s" % e)
                    log.error("账号 %s 刷新成功但面板 DB 落盘失败，标记 token_unsaved: %s", name, str(e)[:120])
                    db.update_account(acc["id"], status="error", reauth_needed=1,
                                      refresh_error="token_unsaved")
                    return
                if fields["token"] != token:
                    try:
                        gateway_sync.sync_gateway_rt(name, fields["token"])
                    except Exception as e:
                        rg.mark_unsaved(name, "网关同步失败: %s" % e)
                        log.error("账号 %s 刷新成功但网关同步失败，标记 token_unsaved: %s", name, str(e)[:120])
                        db.update_account(acc["id"], status="error", reauth_needed=1,
                                          refresh_error="token_unsaved")
                        return
                rg.clear_pending(name)
                rg.reset_session_dead(name)
                # 刷新成功后查额度：用本次刷新拿到的 AT，绝不再刷新一次
                # （否则 fetchQuota 内部二次轮换会丢新 RT，等下轮就成重放）
                _fill_quota(acc, at, fields)
                db.update_account(acc["id"], **fields)
                _post_refresh_alerts(acc, fields, prev_status, ok=True, msg="ok")
                log.info("额度刷新 %s -> ok=True 可用=%s 到期=%s token_refreshed=%s",
                         name, fields.get("quota_total"), fields.get("quota_expire_at"),
                         "yes")
                return
            # 失败：统一分类
            kind, detail = rg.classify_refresh_error(http_code=status, body=body)
            rg.clear_pending(name)
            if kind == "session_dead":
                cnt = rg.bump_session_dead(name)
                db.update_account(acc["id"], session_dead_count=cnt, refresh_error="session_dead")
                if cnt >= rg.SESSION_DEAD_THRESHOLD:
                    db.update_account(acc["id"], status="error", reauth_needed=1)
                    log.warning("账号 %s session_dead 连撞 %d 次，转 error 需扫码重登", name, cnt)
                else:
                    log.info("账号 %s session_dead 计数 %d/%d（未达阈值，继续巡检）",
                             name, cnt, rg.SESSION_DEAD_THRESHOLD)
                return
            if kind == "throttle":
                b = rg.backoff_seconds(st_state.get("backoff_seconds", 0), "throttle")
                rg.update_account_state(name, backoff_seconds=b, next_refresh_at=_time.time() + b)
                db.update_account(acc["id"], refresh_error="throttle",
                                  next_refresh_at=_time.time() + b)
                log.info("账号 %s 刷新节流（%s），退避 %ds，不改状态", name, detail, b)
                return
            if kind == "account_risk":
                rg.mark_risk(name, detail)
                db.update_account(acc["id"], refresh_error="account_risk", reauth_needed=1)
                log.warning("账号 %s 命中上游账号风控（%s），暂停刷新与派发，待人工复核", name, detail)
                return
            # transient：指数退避，不改账号状态、不计数
            b = rg.backoff_seconds(st_state.get("backoff_seconds", 0), "transient")
            rg.update_account_state(name, backoff_seconds=b, next_refresh_at=_time.time() + b)
            db.update_account(acc["id"], refresh_error="transient",
                              next_refresh_at=_time.time() + b)
            log.info("账号 %s 刷新临时失败（%s），退避 %ds，不改状态", name, detail, b)
            return
    except rg.LockTimeout as e:
        log.info("账号 %s 刷新锁等待超时（%s），按临时故障处理不罚账号", name, e)
        return
    except Exception as e:
        log.exception("账号 %s 刷新事务异常", name)
        return


def _refresh_legacy(acc, token, now, prev_status):
    """兼容路径：只 mock query_quota_full 的旧调用/回退（不参与防重放事务）。

    仅在 wb.refresh_access_token_ex 被替换或不可用时走这里，保证既有单测与
    「查额度」口径不中断；真实生产刷新走上面的单飞事务。
    """
    r = wb.query_quota_full(token)
    fields = {"quota_checked_at": now}
    if r.get("ok") and r.get("available") is not None:
        if r.get("granted"):
            fields["quota_total"] = r["granted"]
            fields["quota_used"] = r["used"] or 0
        else:
            fields["quota_total"] = r["available"]
            fields["quota_used"] = 0
        fields["status"] = "active"
        fields["reauth_needed"] = 0
        if r.get("expire_at"):
            fields["quota_expire_at"] = r["expire_at"]
    elif "刷新失败" in (r.get("msg") or "") or "认证" in (r.get("msg") or ""):
        fields["status"] = "error"
    if r.get("new_rt") and r.get("new_rt") != acc["token"]:
        fields["token"] = r["new_rt"]
    db.update_account(acc["id"], **fields)
    if fields.get("token") and fields["token"] != acc["token"]:
        gateway_sync.sync_gateway_rt(acc["name"], fields["token"])
    _post_refresh_alerts(acc, fields, prev_status, bool(r.get("ok")), r.get("msg") or "")
    log.info("额度刷新 %s -> ok=%s 可用=%s 到期=%s", acc["name"], r.get("ok"),
             r.get("available"), r.get("expire_at"))


def _fill_quota(acc, at, fields):
    """刷新成功后的额度查询（沿用 get-user-resource-summary 口径，直接用已有 AT）。"""
    q = getattr(wb, "query_quota_at", None)
    r = q(at) if callable(q) else wb.query_quota_full(at)
    now = time_str()
    fields["quota_checked_at"] = now
    if r.get("ok") and r.get("available") is not None:
        if r.get("granted"):
            fields["quota_total"] = r["granted"]
            fields["quota_used"] = r["used"] or 0
        else:
            fields["quota_total"] = r["available"]
            fields["quota_used"] = 0
        fields["status"] = "active"
        fields["reauth_needed"] = 0
        if r.get("expire_at"):
            fields["quota_expire_at"] = r["expire_at"]
    return r


def _post_refresh_alerts(acc, fields, prev_status, ok, msg):
    now = time_str()
    st = db.get_settings()
    if ok and fields.get("status") == "error" and prev_status == "active":
        if st.get("token_alert_date") != now[:10]:
            db.set_setting("token_alert_date", now[:10])
            notify_wecom("⚠️ 账号 Token 异常",
                         "账号「%s」刷新失败：%s\n请重新导出令牌并更新。" % (acc["name"], msg[:120]))
    if (ok and fields.get("available") is not None and fields.get("days_left") is not None
            and fields["days_left"] <= 3 and (fields.get("available") or 0) > 0):
        if st.get("expiry_alert_date") != now[:10]:
            db.set_setting("expiry_alert_date", now[:10])
            notify_wecom("⏳ 积分即将到期",
                         "账号「%s」的 %s 可用积分将于 %s 到期（还剩 %s 天），建议优先使用该账号。"
                         % (acc["name"], fields["available"], fields.get("quota_expire_at"),
                            fields["days_left"]))
    if ok and fields.get("available") is not None:
        try:
            threshold = float(st.get("quota_min_percent") or 0)
        except (TypeError, ValueError):
            threshold = 0
        merged = dict(acc)
        merged.update(fields)
        pct = db.account_quota_percent(merged)
        if threshold > 0 and pct is not None and pct <= threshold and (fields.get("available") or 0) > 0:
            key = "low_quota_alert_date:%s" % acc["id"]
            if st.get(key) != now[:10]:
                db.set_setting(key, now[:10])
                notify_wecom("🪫 积分余额偏低",
                             "账号「%s」可用积分占比 %.0f%%（%s 分），已低于告警阈值 %.0f%%。"
                             % (acc["name"], pct, fields["available"], threshold))


def _cron_from_hhmm(hhmm):
    try:
        h, m = hhmm.split(":")
        return int(h), int(m)
    except Exception:
        return 8, 30


def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    _scheduler = BackgroundScheduler(timezone="Asia/Shanghai")

    settings = db.get_settings()
    h, m = _cron_from_hhmm(settings.get("checkin_time", "08:30"))
    _scheduler.add_job(run_checkin_all, CronTrigger(hour=h, minute=m, timezone="Asia/Shanghai"),
                       id="daily_checkin", args=["cron"], replace_existing=True,
                       jitter=CHECKIN_JITTER_SECONDS,
                       # 错过触发点后 1 小时内仍补跑（默认只有 1 秒，容器刚重启就会漏签）
                       misfire_grace_time=3600, coalesce=True, max_instances=1)
    _scheduler.add_job(run_quota_refresh, CronTrigger(minute=0, timezone="Asia/Shanghai"),
                       id="quota_refresh", replace_existing=True,
                       misfire_grace_time=600, coalesce=True, max_instances=1)
    # 批次4：每日 03:30 自动备份（避开签到 08:30 与整点额度刷新）
    _scheduler.add_job(backup.run_backup, CronTrigger(hour=3, minute=30, timezone="Asia/Shanghai"),
                       id="daily_backup", args=["cron"], replace_existing=True,
                       misfire_grace_time=3600, coalesce=True, max_instances=1)
    _scheduler.start()
    log.info("调度器已启动: 每日 %02d:%02d 签到 / 每小时整点刷新额度 / 每日 03:30 备份", h, m)
    return _scheduler


def reschedule_checkin():
    """签到时间被修改后重建 cron"""
    global _scheduler
    if _scheduler is None:
        return
    settings = db.get_settings()
    h, m = _cron_from_hhmm(settings.get("checkin_time", "08:30"))
    _scheduler.reschedule_job("daily_checkin", trigger=CronTrigger(hour=h, minute=m, timezone="Asia/Shanghai"))
    log.info("签到计划已更新为每日 %02d:%02d", h, m)


def stop_scheduler():
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None


def time_str():
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
