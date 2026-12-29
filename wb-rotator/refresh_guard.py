# -*- coding: utf-8 -*-
"""按账号单飞刷新 + 防重放共享模块（wb-rotator 与 wb-manager 共用）。

背景 / 机制来源
---------------
WorkBuddy 的 refresh token 是一次性轮换凭证：每次刷新服务端下发新 RT、旧 RT
立即作废；旧 RT 被提交第二次（重放）即撞 invalid_grant / 12153，整条 RT 链作废。
manager（签到/额度巡检/成长中心）与 rotator（请求路径）两条刷新路径此前各自
发请求、各自落盘，跨进程文件锁只覆盖 accounts.json 的写，不覆盖刷新 HTTP
调用本身 —— 同一把 RT 可被两边同刻提交而重放。

本模块补齐「整段刷新事务单飞 + pending 记录 + 未落盘停用 + 错误分类计数」，
让两条路径共用同一把锁与同一份落盘状态。

机制参考（MIT 许可，仅借鉴机制不搬运整仓）：
- ithtelab/workbuddy-manager  server/services/renew.py（巡检节奏、锁内快照比对、
  unsaved 停用）、filelock.py（跨进程刷新锁）、refreshwait.py（pending 记录）、
  tencent.py:1031-1180（刷新协议与错误分类）
- linguo2625469/workbuddy2api-panel  internal/upstream/client.go:1005-1180
  （按 UID 单飞、两段式锁、撞 12153 时读磁盘采纳新 token、12153 连续 3 次才禁用）

落盘位置（manager 与 rotator 指向同一目录，由 WB_ROTATOR_HOME 统一）：
- refresh_lock/<sha1(account)>.lock   跨进程刷新锁（fcntl.flock，沿用 accounts.json.lock 协议）
- refresh_pending.json                 pending 记录（只存 RT 指纹哈希，不存明文；原子写）
- refresh_state.json                   账号刷新状态（session_dead 计数、token_unsaved、
                                       待核实、下次可刷时间、退避/节流）原子写
"""
import contextlib
import hashlib
import json
import os
import threading
import time

LOCK_TIMEOUT_DEFAULT = 25.0
PENDING_STALE_SECONDS = 30 * 60          # pending 未满 30 分钟不许自动刷新
SESSION_DEAD_THRESHOLD = 3               # 连续 3 次 session_dead 才转 error
TRANSIENT_BACKOFF_START = 60
TRANSIENT_BACKOFF_MAX = 1800
THROTTLE_MIN_WAIT = 300
WAIT_POLL_SECONDS = 0.25

# 进程内互斥：Windows 无 fcntl 时作为降级锁；POSIX 下也先拿它避免多个线程
# 在同进程里各自 flock（flock 对不同 fd 是同进程可重入的，不能单独依赖它）。
_thread_locks = {}
_thread_locks_guard = threading.Lock()
_inflight = {}   # (account_key, rt_fp) -> threading.Event，用于复用同账号并发刷新结果
_inflight_guard = threading.Lock()


def data_dir():
    """刷新状态目录：优先 WB_ROTATOR_HOME（容器内 /data/rotator），
    回退到 rotator 源码同级 accounts.json 所在目录。"""
    home = os.environ.get("WB_ROTATOR_HOME", "").strip()
    if home:
        return home
    return os.path.join(os.path.dirname(os.path.abspath(__file__)))


def canonical_account(account):
    """账号名归一：面板昵称可能带括号备注（「主号(主人)」），网关池里是裸名（「主号」）。
    两侧的锁/pending/计数必须以同一账号为粒度，否则会各记一份、互相看不见。
    仅去掉末尾成对括号备注；不含括号的名字原样返回。
    """
    s = str(account or "").strip()
    i = s.find("(")
    if i > 0 and s.endswith(")"):
        s = s[:i].strip()
    return s


def _acc_key(account):
    return hashlib.sha1(("acc:" + canonical_account(account)).encode("utf-8")).hexdigest()[:16]


def rt_fingerprint(rt):
    """RT 指纹（哈希），用于 pending / 日志；绝不存明文。"""
    if not rt:
        return ""
    return hashlib.sha256(("wb-rt:" + str(rt)).encode("utf-8")).hexdigest()[:16]


def _lock_file(account):
    d = os.path.join(data_dir(), "refresh_lock")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, _acc_key(account) + ".lock")


def _thread_lock(account):
    with _thread_locks_guard:
        lk = _thread_locks.get(account)
        if lk is None:
            lk = threading.Lock()
            _thread_locks[account] = lk
        return lk


class LockTimeout(RuntimeError):
    """拿不到刷新锁（另一个进程正持有该账号的刷新事务）——按 transient 处理。"""


@contextlib.contextmanager
def account_refresh_lock(account, timeout=LOCK_TIMEOUT_DEFAULT):
    """按账号的跨进程刷新锁；持有范围 = 整个刷新事务。

    先拿进程内互斥（带超时），再拿跨进程 flock（带超时轮询，不许死等）。
    Windows 无 fcntl：降级为进程内锁（仅同进程单飞，跨进程需 POSIX）。
    """
    deadline = time.time() + max(0.5, float(timeout))
    tl = _thread_lock(account)
    got_tl = False
    while True:
        if tl.acquire(timeout=0.1):
            got_tl = True
            break
        if time.time() >= deadline:
            raise LockTimeout("等待刷新锁超时(进程内): %s" % account)
    fd = None
    try:
        path = _lock_file(account)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
        if os.name == "nt":
            # Windows 降级：进程内锁已持有，跨进程不阻塞（注明）
            yield
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, OSError):
                    if time.time() >= deadline:
                        raise LockTimeout("等待刷新锁超时(跨进程): %s" % account)
                    time.sleep(WAIT_POLL_SECONDS)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception:
                    pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        if got_tl:
            tl.release()


# ---------------------------------------------------------------------------
# 原子 JSON 读写（临时文件 + replace）
# ---------------------------------------------------------------------------
def _atomic_write_json(path, obj):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), int(time.time() * 1000))
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _pending_path():
    return os.path.join(data_dir(), "refresh_pending.json")


def _state_path():
    return os.path.join(data_dir(), "refresh_state.json")


_state_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Pending 记录（发刷新请求之前写；落盘+同步成功后删）
# ---------------------------------------------------------------------------
def set_pending(account, rt):
    """写 pending：账号标识 + 时间戳 + 本次将消费 RT 的指纹哈希（不含明文）。"""
    with _state_lock:
        p = _read_json(_pending_path())
        p[_acc_key(account)] = {"account": account, "at": time.time(), "rt_fp": rt_fingerprint(rt)}
        _atomic_write_json(_pending_path(), p)


def clear_pending(account):
    with _state_lock:
        p = _read_json(_pending_path())
        k = _acc_key(account)
        if k in p:
            p.pop(k, None)
            _atomic_write_json(_pending_path(), p)
        else:
            # 文件可能不存在，仍然确保清理
            if os.path.exists(_pending_path()):
                _atomic_write_json(_pending_path(), p)


def get_pending(account):
    with _state_lock:
        p = _read_json(_pending_path())
        rec = p.get(_acc_key(account))
        if not rec:
            return None
        return rec


def pending_remaining(account, now=None):
    """0 表示无 pending 或已满 30 分钟可刷；>0 表示距可刷还差的秒数。"""
    rec = get_pending(account)
    if not rec:
        return 0
    now = time.time() if now is None else now
    age = now - float(rec.get("at") or 0)
    if age >= PENDING_STALE_SECONDS:
        return 0
    return PENDING_STALE_SECONDS - age


# ---------------------------------------------------------------------------
# 账号刷新状态（落盘、跨进程共享）
# ---------------------------------------------------------------------------
def get_account_state(account):
    st = _read_json(_state_path())
    rec = st.get(_acc_key(account)) or {}
    return dict(rec)


def update_account_state(account, **patch):
    with _state_lock:
        st = _read_json(_state_path())
        k = _acc_key(account)
        rec = dict(st.get(k) or {})
        rec.update(patch)
        st[k] = rec
        _atomic_write_json(_state_path(), st)
        return dict(rec)


def bump_session_dead(account):
    """session_dead 计数 +1；返回新计数。"""
    with _state_lock:
        st = _read_json(_state_path())
        k = _acc_key(account)
        rec = dict(st.get(k) or {})
        rec["session_dead_count"] = int(rec.get("session_dead_count") or 0) + 1
        rec["updated_at"] = time.time()
        st[k] = rec
        _atomic_write_json(_state_path(), st)
        return rec["session_dead_count"]


def reset_session_dead(account):
    """刷新成功清零计数与退避。"""
    with _state_lock:
        st = _read_json(_state_path())
        k = _acc_key(account)
        rec = dict(st.get(k) or {})
        rec["session_dead_count"] = 0
        rec["next_refresh_at"] = 0
        rec["backoff_seconds"] = 0
        rec["updated_at"] = time.time()
        st[k] = rec
        _atomic_write_json(_state_path(), st)
        return dict(rec)


def set_next_refresh_at(account, ts):
    return update_account_state(account, next_refresh_at=float(ts or 0))


def next_refresh_remaining(account, now=None):
    rec = get_account_state(account)
    ts = float(rec.get("next_refresh_at") or 0)
    now = time.time() if now is None else now
    return max(0.0, ts - now)


def mark_unsaved(account, reason=""):
    return update_account_state(account, token_unsaved=True, unsaved_reason=str(reason)[:200],
                                updated_at=time.time())


def clear_unsaved(account):
    return update_account_state(account, token_unsaved=False, unsaved_reason="")


def mark_risk(account, reason=""):
    return update_account_state(account, account_risk=True, risk_reason=str(reason)[:200],
                                updated_at=time.time())


def clear_risk(account):
    return update_account_state(account, account_risk=False, risk_reason="")


def is_blocked(account):
    """该账号是否应停止派发/刷新：token_unsaved / account_risk / session_dead 达标。"""
    rec = get_account_state(account)
    if rec.get("token_unsaved"):
        return True
    if rec.get("account_risk"):
        return True
    if int(rec.get("session_dead_count") or 0) >= SESSION_DEAD_THRESHOLD:
        return True
    return False


def reset_account(account):
    """扫码重登成功后的整号复位：清 pending、token_unsaved、account_risk、
    session_dead 计数与退避、下次可刷时间。"""
    k = _acc_key(account)
    with _state_lock:
        p = _read_json(_pending_path())
        if k in p:
            p.pop(k, None)
            _atomic_write_json(_pending_path(), p)
        st = _read_json(_state_path())
        if k in st:
            st.pop(k, None)
            _atomic_write_json(_state_path(), st)


# ---------------------------------------------------------------------------
# 同进程并发单飞：同账号同 RT 的并发刷新只向上游发一次，其余调用方等待并复用结果
# ---------------------------------------------------------------------------
def run_singleflight(account, rt, fn, timeout=60.0):
    """同进程内 (账号, RT 指纹) 单飞。

    首个调用方执行 fn()，并发到达的调用方阻塞等待并拿到同一结果（复用，
    不排队重复刷新）。失败/超时时返回 None，由调用方按 transient 处理。
    """
    key = (account, rt_fingerprint(rt))
    with _inflight_guard:
        ev = _inflight.get(key)
        if ev is None:
            ev = {"event": threading.Event(), "result": None, "owner": True}
            _inflight[key] = ev
            owner = True
        else:
            owner = False
    if owner:
        try:
            ev["result"] = fn()
        except Exception:
            ev["result"] = None
        finally:
            with _inflight_guard:
                _inflight.pop(key, None)
            ev["event"].set()
        return ev["result"]
    if not ev["event"].wait(timeout):
        return None
    return ev["result"]


# ---------------------------------------------------------------------------
# 刷新错误分类（manager 与 rotator 统一口径）
# ---------------------------------------------------------------------------
DEAD_CODES = {12153, "12153"}
THROTTLE_CODES = {6020, "6020"}
RISK_CODES = {11140, "11140"}


def classify_refresh_error(http_code=None, body=None, exc_text="", code=None):
    """统一分类，返回 (kind, detail)。

    kind ∈ {ok, transient, throttle, session_dead, account_risk}
    - transient: 网络超时/连接失败/上游 5xx 无业务码
    - throttle: HTTP 429 或业务码 6020（尊重 Retry-After）
    - session_dead: invalid_grant / 12153 / token_revoked
    - account_risk: 11140 账号受限
    """
    msg = ""
    if isinstance(body, dict):
        msg = str(body.get("msg") or body.get("message") or "")
        if code is None:
            code = body.get("code")
    elif isinstance(body, str):
        msg = body
    text = ("%s %s" % (msg, exc_text or "")).lower()
    if code is not None:
        if str(code) in {str(c) for c in DEAD_CODES}:
            return "session_dead", "code=%s %s" % (code, msg[:100])
        if str(code) in {str(c) for c in THROTTLE_CODES}:
            return "throttle", "code=%s %s" % (code, msg[:100])
        if str(code) in {str(c) for c in RISK_CODES}:
            return "account_risk", "code=%s %s" % (code, msg[:100])
    if "invalid_grant" in text or "token_revoked" in text or "revoked" in text:
        return "session_dead", msg[:120] or "invalid_grant"
    if http_code == 429:
        return "throttle", "HTTP 429"
    if http_code is not None and int(http_code) >= 500:
        return "transient", "HTTP %s" % http_code
    # 其余带明确 code 的业务拒绝：按令牌问题处理（保守）
    if code is not None and str(code) not in ("0", "None"):
        return "session_dead", "code=%s %s" % (code, msg[:100])
    return "transient", (exc_text or msg or "network")[:120]


def backoff_seconds(prev, kind):
    """transient 指数退避（60s 起、上限 1800s）；throttle 至少 300s。"""
    try:
        prev = int(prev or 0)
    except (TypeError, ValueError):
        prev = 0
    if kind == "transient":
        nxt = TRANSIENT_BACKOFF_START if prev <= 0 else min(TRANSIENT_BACKOFF_MAX, max(TRANSIENT_BACKOFF_START, prev * 2))
        return int(nxt)
    if kind == "throttle":
        return max(THROTTLE_MIN_WAIT, prev or 0)
    return 0


def expires_at_from_body(body, now=None):
    """从刷新响应提取 AT 到期时间戳（优先 expiresIn 秒数，其次 expiresAt）。

    升级批1：按剩余寿命巡检的前提是刷新成功时把 expiresIn/刷新时间落盘。
    解析不到返回 0（由调用方按「未知寿命」处理）。
    """
    try:
        d = (body or {}).get("data") if isinstance(body, dict) else None
        if not isinstance(d, dict):
            d = (body or {}) if isinstance(body, dict) else {}
        now = time.time() if now is None else now
        exp_in = d.get("expiresIn") or d.get("expires_in")
        if exp_in:
            return float(now) + float(exp_in)
        exp_at = d.get("expiresAt") or d.get("expires_at")
        if exp_at:
            if isinstance(exp_at, (int, float)):
                v = float(exp_at)
                return v / 1000.0 if v > 1e12 else v
            txt = str(exp_at).strip().replace("Z", "+00:00")
            from datetime import datetime
            return datetime.fromisoformat(txt).timestamp()
    except Exception:
        pass
    return 0.0


# ===========================================================================
# 升级批2（P1）：请求级错误分类表 & 6004 上游重置时刻解析
# 机制参考（MIT）：linguo2625469/workbuddy2api-panel
#   - 上游错误码分类表与「请求级错误不罚号、不换号轮转」判定
#   - 6004 冷却对齐上游重置时刻（本仓 2026-11-28 实测 6004 响应体含
#     「将在 YYYY-MM-DD HH:MM:SS UTC+8 重置」墙钟文本）
# 数据驱动：新增/调整业务码只改 UPSTREAM_REQUEST_ERRORS，不改分类逻辑。
# ===========================================================================
UPSTREAM_REQUEST_ERRORS = {
    # 11128: Illegal API invocation from an unapproved channel —— 渠道指纹校验（请求级）
    11128: ("request", "channel",
            "上游渠道指纹校验未通过（code 11128），非额度或账号健康问题；换号重试无效，请检查客户端 system 提示词/UA 指纹。"),
    # 6021: 渠道额度已满 —— 请求级，换号无效
    6021: ("request", "channel_full",
            "上游渠道额度已满（code 6021），换号重试无效，请稍后重试或减少并发。"),
    # 11140: 账号存在异常行为已被限制 —— 账号级，就地停手不换号
    11140: ("account", "account_restricted",
            "上游已限制该账号（code 11140）；就地停手不换号，避免连坐整个账号池。"),
    # 6004: 频率/额度限额，带上游重置时刻 —— 账号级冷却，不改 quota 统计
    6004: ("account", "limit_reset",
           "上游限额（code 6004），按上游重置时刻冷却该账号，不改 quota 统计与 observe 口径。"),
}

REQUEST_PARAM_HTTP_CODES = {400, 422}
REQUEST_PARAM_KEYWORDS = (
    "invalid param", "invalid_request", "bad request", "参数错误", "参数不合法", "参数无效",
)

try:
    COOLDOWN_JITTER_SECONDS = max(0, min(300, int(os.environ.get("WB_6004_JITTER_SECONDS", "30"))))
except ValueError:
    COOLDOWN_JITTER_SECONDS = 30


def parse_reset_wall_epoch(body_text, now=None):
    """解析上游响应体里的重置墙钟文本（实测样例：
    「您的使用量已超出频率限制，将在 2026-11-27 14:16:29 UTC+8 重置」），
    返回 epoch 秒；解析不到返回 None，绝不猜。"""
    import re as _re
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    s = str(body_text or "")
    m = _re.search(
        r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})\s*"
        r"(?:UTC([+-]\d{1,2})(?::?(\d{2}))?|Z)?", s)
    if not m:
        return None
    try:
        d_part, t_part, tz_h, tz_m = m.group(1), m.group(2), m.group(3), m.group(4)
        if tz_h is not None:
            hours = int(tz_h)
            minutes = int(tz_m or 0)
            if hours < 0:
                minutes = -minutes
            tz = _tz(_td(hours=hours, minutes=minutes))
        else:
            # 实测上游文本显式带 UTC+8；未带时区时按东八区解释，避免本机时区漂移
            tz = _tz(_td(hours=8))
        dt = _dt.strptime(d_part + " " + t_part, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
        ts = dt.timestamp()
        # 已过去的墙钟视为无效（避免把次日/陈旧的字段误当未来重置点）
        return ts if ts > (time.time() if now is None else now) else None
    except Exception:
        return None


def classify_request_error(code=None, http_code=None, body=None, body_text="", account=""):
    """统一请求路径分类，返回 (category, kind, hint)。

    category ∈ {request, account, transient}：
    - request：请求级错误（11128 通道、6021 渠道满、参数错）→ 不罚号、不换号轮转；
    - account：账号级错误（11140 受限、6004 限额、401/403 鉴权）→ 账号级动作；
    - transient：网络/5xx/未知业务码 → 现有重试口径 + 一条可观测日志
      （只记业务码与账号名，不含 token/请求体）。
    """
    import logging as _logging
    if code is None and isinstance(body, dict):
        code = body.get("code")
    text = str(body_text or "")
    if isinstance(body, dict):
        text = text or str(body.get("msg") or body.get("message") or "")
    try:
        code_int = int(code) if code is not None else None
    except (TypeError, ValueError):
        code_int = None
    low = text.lower()
    if code_int is not None:
        table = UPSTREAM_REQUEST_ERRORS.get(code_int)
        if table:
            return table
        if any(k in low for k in REQUEST_PARAM_KEYWORDS):
            return ("request", "param", "请求参数无效，请检查模型名与消息体格式；不罚号、换号无效。")
        # 未知业务码：不因 HTTP 400/422 就误判为参数错，默认 transient 并留可观测日志
        _logging.getLogger("rotator.upstream_classify").warning(
            "未知上游业务码 code=%s account=%s http=%s，按 transient 处理",
            code_int, account or "-", http_code)
        return ("transient", "unknown_code", "未知上游业务码，按 transient 处理。")
    if http_code in REQUEST_PARAM_HTTP_CODES or any(k in low for k in REQUEST_PARAM_KEYWORDS):
        return ("request", "param", "请求参数无效，请检查模型名与消息体格式；不罚号、换号无效。")
    if http_code in (401, 403):
        return ("account", "auth", "上游鉴权拒绝，走强刷换号或跳过该账号。")
    if http_code is not None and int(http_code) >= 500:
        return ("transient", "upstream_5xx", "上游 5xx 临时故障，按现有重试口径处理。")
    return ("transient", "network_or_unknown", "上游临时错误，按现有重试口径处理。")


def set_cooldown(account, until, source="6004"):
    """6004 冷却镜像写入共享状态文件（跨进程可见，供面板账号卡显示）。"""
    return update_account_state(account, cooldown_until=float(until or 0),
                                cooldown_source=str(source)[:40],
                                updated_at=time.time())


def clear_cooldown(account):
    return update_account_state(account, cooldown_until=0, cooldown_source="")

