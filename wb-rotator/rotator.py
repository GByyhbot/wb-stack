#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 本机多账号自动轮换代理 (wb-rotator)

作用：在本机 127.0.0.1 起 OpenAI 兼容网关，用账号池里的 WorkBuddy 账号
调用 glm-5.3-flash / deepseek-V4.1-flash。当前账号每日额度耗尽时，
自动切换到下一个账号继续，直到所有账号耗尽。

用法：
  python rotator.py serve --port 8310            # 启动代理
  python rotator.py add --name 备用1 --rt '<refresh_token>'
  python rotator.py list                         # 查看账号池与今日状态
  python rotator.py remove --name 备用1          # 移除账号
  python rotator.py reset [--name xx]            # 重置今日耗尽标记
  python rotator.py check                        # 立即查询所有账号积分余额

调用示例（任何 OpenAI SDK / curl）：
  curl http://127.0.0.1:8310/v1/chat/completions \\
    -H "Content-Type: application/json" \\
    -d '{"model":"glm-5.3-flash","messages":[{"role":"user","content":"hi"}]}'

接口约定：
  - 官方接口仅支持流式；代理对 stream=false 的请求内部聚合后返回完整 JSON。
  - 账号耗尽判定：调用返回 402/429 或错误体含额度关键字 → 查积分确认 →
    余额为 0 则标记当日耗尽并自动切换下一账号重试。
  - refresh token 为轮换型：每次刷新获得新令牌，代理自动回写 accounts.json。
  - 账号状态按「自然日」记录，跨天自动恢复，无需手动重置。
"""
import argparse
import hashlib
import hmac
import json
import os
import random
import re
import sys
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 数据目录可通过环境变量外置（Docker 部署时指向挂载卷）；未设置时保持原有行为
HERE = os.environ.get("WB_ROTATOR_HOME") or os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(HERE, "accounts.json")

# ---- 官方接口（2026-11-06 实测验证）----
REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"
CHAT_URL = "https://copilot.tencent.com/v2/chat/completions"
STATUS_URL = "https://www.codebuddy.cn/v2/billing/meter/checkin-activity-status"
# 真实可用积分接口（不带 /v2 前缀）。注意：WAF 会拦截 python/Node 默认 UA，
# 必须带浏览器形态的 User-Agent，否则返回 403 code=10085。
SUMMARY_URL = "https://www.codebuddy.cn/billing/meter/get-user-resource-summary"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) WorkBuddy/5.9.3 Chrome/136.0.0.0 Safari/537.36")

# 公网部署鉴权：设置 WB_ROTATOR_KEY 后，所有请求必须携带 Authorization: Bearer <key>。
# 未设置时不启用，保持原有局域网直连行为。
AUTH_KEY = os.environ.get("WB_ROTATOR_KEY", "")

# 入站请求体上限（对标社区项目 OOM 护栏）：默认 64 MiB，允许 8–512 MiB。
# 一次几百 MB 的上传会让网关连同伴生 manager 一起 OOM；超限先排空有限字节再回 413，
# 避免直接关连接导致客户端只看到 connection reset。
def _load_max_payload_bytes():
    try:
        v = int(os.environ.get("WB_MAX_PAYLOAD_BYTES", "67108864"))
    except ValueError:
        v = 67108864
    return max(8 * 1024 * 1024, min(512 * 1024 * 1024, v))


MAX_PAYLOAD_BYTES = _load_max_payload_bytes()


def _require_auth(handler):
    if not AUTH_KEY:
        return True
    # 常量时间比较，避免按字节提前退出泄露密钥前缀
    got = handler.headers.get("Authorization", "")
    if got.startswith("Bearer ") and hmac.compare_digest(got[7:], AUTH_KEY):
        return True
    # Anthropic 客户端（Claude Code 的 ANTHROPIC_API_KEY 模式）走 x-api-key 头
    got_x = handler.headers.get("x-api-key", "")
    if got_x and hmac.compare_digest(got_x, AUTH_KEY):
        return True
    handler._json(401, {"error": {"message": "unauthorized"}})
    return False


# 模型白名单（可留空表示不限制）
# 2026-12-01 旗舰模型接入（攻坚组）：三个旗舰按产品配置官方 id 入列。
# 注意 kimi-k3-1 的 name 为「Kimi-K3」，id 并非机械小写 kimi-k3（后者不存在）；
# 另 kimi-k3.1-pro 是不同模型（name「Kimi-K3.1-Pro」），本批不接入。
# 2026-12-16 WorkBuddy 模型更新对拍：deepseek-v4.1-flash 展示描述更新为
# 「已更新至 V4.1-Flash-1214 最新版，支持1M上下文窗口，原生多模态」；
# 产品配置 id 与 maxInputTokens/maxOutputTokens/contextWindow/supportsImages
# 等参数均未变，下述能力表数值无需调整，仅此备注版本对照。
MODEL_WHITELIST = {"glm-5.3-flash", "deepseek-v4.1-flash", "hy4flash-free",
                   "deepseek-v4-pro", "kimi-k3-1", "glm-5.4"}

# 支持图片输入的模型（实测：构造 64x64 PNG 走 image_url 请求，两者均能正确识别）。
# /v1/models 必须显式声明，否则客户端按纯文本模型处理、直接禁用图片入口。
# hy4flash-free（Hy4 flash）产品配置 supportsImages=True，同入视觉集。
# 三个新旗舰产品配置 supportsImages 均为 true，同入视觉集。
VISION_MODELS = {"glm-5.3-flash", "deepseek-v4.1-flash", "hy4flash-free",
                 "deepseek-v4-pro", "kimi-k3-1", "glm-5.4"}

# 上下文窗口与最大输出。/v1/models 显式返回，供 OpenAI 兼容客户端读取；
# 拿不到这两个值的客户端会用自己的默认值（常见 1000k / 128k），
# 要么低估导致过早压缩上下文，要么高估导致请求超限。
# 数值取自官方产品配置中同名内置模型的定义；WorkBuddy 桌面客户端的三档
# 上下文选择器读的是本地 models.json 的 contextWindow 字段，不是这里的接口。
# 实测经 copilot.tencent.com/v2 入口：glm-5.3-flash 最大 prompt 629k、
# deepseek-v4.1-flash 最大 381k，均正常返回，与官方标称 1M 相符。
# hy4flash-free（Hy4 flash）取自产品配置：contextWindow={300000,600000,960000}、
# maxInputTokens=960000、maxOutputTokens=64000、credits=x0.00（免费档）、
# supportsImages/ToolCall/Reasoning=True、onlyReasoning=True（纯推理，思考不可关）。
MODEL_CONTEXT_WINDOW = 1000000
MODEL_CONTEXT_LENGTHS = [300000, 600000, 1000000]
MODEL_MAX_OUTPUT = {
    "glm-5.3-flash": 131072,
    "deepseek-v4.1-flash": 128000,
    "hy4flash-free": 64000,
    # 2026-12-01 旗舰：均取 WorkBuddy 产品配置 maxOutputTokens 官方值
    "deepseek-v4-pro": 128000,
    "kimi-k3-1": 32000,
    "glm-5.4": 32768,
}
# 按模型区分的上下文窗口（/v1/models 用，避免 hy4flash-free 被错误标成 1M）
MODEL_CONTEXT_WINDOW_BY = {
    "hy4flash-free": 960000,
    "glm-5.3-flash": MODEL_CONTEXT_WINDOW,
    "deepseek-v4.1-flash": MODEL_CONTEXT_WINDOW,
    # 2026-12-01 旗舰：产品配置 maxInputTokens=1000000、contextWindow.supportedLengths=[300k,600k,1M]
    "deepseek-v4-pro": MODEL_CONTEXT_WINDOW,
    "kimi-k3-1": MODEL_CONTEXT_WINDOW,
    "glm-5.4": MODEL_CONTEXT_WINDOW,
}
MODEL_CONTEXT_LENGTHS_BY = {
    "hy4flash-free": [300000, 600000, 960000],
    # 2026-12-01 旗舰：产品配置 contextWindow.supportedLengths 官方值
    "deepseek-v4-pro": MODEL_CONTEXT_LENGTHS,
    "kimi-k3-1": MODEL_CONTEXT_LENGTHS,
    "glm-5.4": MODEL_CONTEXT_LENGTHS,
}

# 模型名标准化：官方 ID 大小写敏感，这里把常见写法归一到官方 ID
MODEL_ALIAS = {
    "glm-5.3-flash": "glm-5.3-flash",
    "deepseek-v4.1-flash": "deepseek-v4.1-flash",
    "deepseek-v4.1": "deepseek-v4.1-flash",
    # Hy4 flash：官方 id=hy4flash-free（产品配置 isDefault=true，免费档）；
    # 官方 aliases 含 hy4flash-dev，这里另收 hy4flash/hy4-flash 常见写法。
    "hy4flash-free": "hy4flash-free",
    "hy4flash": "hy4flash-free",
    "hy4-flash": "hy4flash-free",
    "hy4flash-dev": "hy4flash-free",
}

# 模型路由：客户端协议的档位名 → 上游模型。Claude Code / Codex 等客户端发来的是
# 自己的默认模型名（claude-opus-* / claude-sonnet-* / claude-haiku-* 或档位词），
# 网关侧改写到上游模型，客户端零配置。精确键优先，其次按档位子串匹配。
# 可用环境变量 WB_MODEL_ROUTES（JSON 对象）覆盖/增补，例如 {"opus":"hy4flash-free"}。
_DEFAULT_MODEL_ROUTES = {
    "opus": "glm-5.3-flash",
    "sonnet": "glm-5.3-flash",
    "haiku": "deepseek-v4.1-flash",
}


def _load_model_routes():
    """加载模型路由：默认档位 + WB_MODEL_ROUTES 环境变量覆盖/增补。
    配置非法时抛 RuntimeError 拒绝加载（fail-fast），不静默回退到默认路由。"""
    routes = dict(_DEFAULT_MODEL_ROUTES)
    raw = os.environ.get("WB_MODEL_ROUTES", "")
    if raw:
        try:
            extra = json.loads(raw)
        except (ValueError, TypeError) as e:
            raise RuntimeError(
                "WB_MODEL_ROUTES 不是合法 JSON：%s（原始值前 200 字符：%r）"
                % (e, raw[:200]))
        if not isinstance(extra, dict):
            raise RuntimeError(
                "WB_MODEL_ROUTES 必须是 JSON 对象，实际为 %s"
                % type(extra).__name__)
        for k, v in extra.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise RuntimeError(
                    "WB_MODEL_ROUTES 的键和值都必须是字符串，存在非法条目：%r -> %r"
                    % (k, v))
            key = k.strip().lower()
            val = v.strip()
            if not val:
                raise RuntimeError(
                    "WB_MODEL_ROUTES 的值不能为空：%r -> %r" % (k, v))
            if val not in MODEL_WHITELIST:
                raise RuntimeError(
                    "WB_MODEL_ROUTES 目标模型 %r 不在白名单 %s 内"
                    % (val, sorted(MODEL_WHITELIST)))
            routes[key] = val
    return routes


MODEL_ROUTES = _load_model_routes()


def route_model(model_l):
    """把客户端模型名路由到上游模型名；无规则命中返回 None（保持原名）。"""
    if not model_l:
        return None
    if model_l in MODEL_ROUTES:
        return MODEL_ROUTES[model_l]
    for tier in ("opus", "sonnet", "haiku"):
        if tier in model_l and tier in MODEL_ROUTES:
            return MODEL_ROUTES[tier]
    return None


# 额度耗尽的错误特征
EXHAUST_HTTP_CODES = {402, 429}
EXHAUST_KEYWORDS = ("credit", "insufficient", "quota", "余额", "额度", "耗尽", "用尽")

# 上游风控码（对标社区 11140 连坐保护 / 11-128 排障口径）
# 11128: Illegal API invocation from an unapproved channel —— 渠道指纹校验，非额度/账号问题
# 11140: 账号存在异常行为，已被限制使用 —— 账号级风控，就地停手不换号
RISK_CODE_CHANNEL = 11128
RISK_CODE_ACCOUNT = 11140
RESTRICTION_WINDOW_SECONDS = 900
try:
    RESTRICTION_HOLD_SECONDS = max(0, int(os.environ.get(
        "WB_UPSTREAM_RESTRICTION_HOLD_SECONDS", "1800")))
except ValueError:
    RESTRICTION_HOLD_SECONDS = 1800
_restriction_events = []   # [(ts, account_name)]，仅内存
_restriction_hold_until = 0.0


def extract_error_code(body_text):
    """从上游错误体提取数字 code（兼容 JSON 嵌套字符串 / 纯文本形态）"""
    if not body_text:
        return None
    if isinstance(body_text, (bytes, bytearray)):
        body_text = body_text.decode("utf-8", "replace")
    s = str(body_text)
    try:
        obj = json.loads(s)
        # 常见形态：{"error":{"message":"{\"code\":11128,...}"}} 或 {"code":11128}
        for _ in range(3):
            if isinstance(obj, dict):
                if isinstance(obj.get("code"), int):
                    return obj["code"]
                msg = obj.get("message") or obj.get("error") or obj.get("msg")
                if isinstance(msg, dict):
                    obj = msg
                    continue
                if isinstance(msg, str):
                    inner = re.search(r'"code"\s*:\s*(\d+)', msg)
                    if inner:
                        return int(inner.group(1))
                    obj = msg
                    continue
            if isinstance(obj, str):
                inner = re.search(r'"code"\s*:\s*(\d+)', obj)
                if inner:
                    return int(inner.group(1))
            break
    except (ValueError, TypeError):
        pass
    m = re.search(r'"code"\s*:\s*(\d+)|\bcode\s*[:=]\s*(\d+)', s)
    if m:
        return int(m.group(1) or m.group(2))
    return None


def _rg():
    """共享刷新防重放/请求分类模块（refresh_guard.py），与 manager 同源同落盘。"""
    try:
        import refresh_guard as _rg_mod
        return _rg_mod
    except ImportError:
        _d = os.path.dirname(os.path.abspath(__file__))
        if _d not in sys.path:
            sys.path.insert(0, _d)
        import refresh_guard as _rg_mod
        return _rg_mod


def classify_upstream_risk(code, body_text):
    """识别上游风控码，返回 (类别, 可行动提示)；非风控返回 (None, None)。

    升级批2（P1）：唯一分类表在 refresh_guard.UPSTREAM_REQUEST_ERRORS，
    此处仅做旧二元组契约映射，避免 rotator 与 refresh_guard 两份分类表漂移。
    """
    c = code if isinstance(code, int) else extract_error_code(body_text)
    if c is None:
        return (None, None)
    try:
        cat, kind, hint = _rg().classify_request_error(code=c, body_text=body_text)
    except Exception:
        return (None, None)
    if cat == "request" and kind == "channel":
        return ("channel", hint)
    if cat == "account" and kind == "account_restricted":
        return ("account_restricted", hint)
    return (None, None)


def record_restriction(name):
    """记录 11140 命中账号；同窗内 ≥2 个不同账号被限制则全池暂停，返回剩余秒数"""
    global _restriction_hold_until
    now = time.time()
    with _lock:
        _restriction_events[:] = [
            (t, n) for t, n in _restriction_events
            if now - t <= RESTRICTION_WINDOW_SECONDS
        ]
        _restriction_events.append((now, name))
        distinct = {n for _, n in _restriction_events}
        if len(distinct) >= 2 and RESTRICTION_HOLD_SECONDS > 0:
            _restriction_hold_until = max(
                _restriction_hold_until, now + RESTRICTION_HOLD_SECONDS)
        return max(0.0, _restriction_hold_until - now)


def restriction_hold_remaining():
    with _lock:
        return max(0.0, _restriction_hold_until - time.time())


def is_zero_output(result):
    """零输出守卫：上游收下请求却零输出（200 + length + 正文/思考/工具全空）"""
    if not isinstance(result, dict):
        return False
    choices = result.get("choices") or []
    if not choices:
        return False
    ch = choices[0] if isinstance(choices[0], dict) else {}
    if ch.get("finish_reason") != "length":
        return False
    msg = ch.get("message") or {}
    if not isinstance(msg, dict):
        return False
    return (not (msg.get("content") or "").strip()
            and not (msg.get("reasoning_content") or "").strip()
            and not msg.get("tool_calls"))


# 单次请求最多切换账号次数：账号数不足 10 按实际数，硬顶 10（二期第 1 批）
MAX_SWITCH_RETRY = 10

_lock = threading.RLock()


# ----------------------------------------------------------------------------
# 二期第 1 批：模型级额度引擎接入层（observe 先行）
# 原则：引擎只做 pick_and_reserve 内部的事前预检层，不另立选号/冷却/预占体系。
# WB_QUOTA_ENABLED=0 时完全旁路，选号行为与现行逐字节一致（回滚开关）。
# ----------------------------------------------------------------------------
_ROTATOR_DIR = os.path.dirname(os.path.abspath(__file__))
if _ROTATOR_DIR not in sys.path:
    sys.path.insert(0, _ROTATOR_DIR)
try:
    import quota_engine as quota_mod
except Exception as _qe_import_exc:  # 引擎文件缺失时降级旁路，不让网关起不来
    quota_mod = None
    sys.stderr.write("[rotator] 额度引擎导入失败，已旁路: %s\n" % _qe_import_exc)

# 仓库白名单中的免费模型（产品配置 credits=0；限额未知，不伪造）
FREE_MODELS = ("hy4flash-free",)

_quota_engine = None
_quota_init_lock = threading.Lock()
_quota_event_drop_count = 0


def _quota_enabled():
    return os.environ.get("WB_QUOTA_ENABLED", "1").strip() != "0"


def _quota_mode():
    mode = os.environ.get("WB_QUOTA_MODE", "observe").strip().lower()
    return mode if mode in ("observe", "enforce") else "observe"


def get_quota_engine():
    """惰性单例：启动时（cmd_serve）与首次选号时幂等建表；DB 不可用时旁路。"""
    global _quota_engine
    if not _quota_enabled() or quota_mod is None:
        return None
    if _quota_engine is not None:
        return _quota_engine
    with _quota_init_lock:
        if _quota_engine is not None:
            return _quota_engine
        db_path = os.environ.get("WB_DB_PATH", "")
        if not db_path:
            sys.stderr.write("[rotator] 额度引擎旁路：WB_DB_PATH 未设置\n")
            return None
        try:
            eng = quota_mod.QuotaEngine(db_path, default_safe_percent=95.0)
            for mid in FREE_MODELS:
                eng.seed_free_model(mid)
            _quota_engine = eng
            sys.stderr.write(
                "[rotator] 额度引擎已启用: mode=%s db=%s 免费模型种子=%s\n"
                % (_quota_mode(), db_path, ", ".join(FREE_MODELS)))
        except Exception as e:
            sys.stderr.write("[rotator] 额度引擎初始化失败，已旁路: %s\n" % str(e)[:200])
        return _quota_engine


def _quota_candidate(account_name, model):
    """把现行账号快照转成引擎候选；余额字段缺失按 None（未知不拦截）。"""
    acc = find_account(account_name) or {}
    return quota_mod.AccountCandidate(
        name=account_name,
        priority=acc.get("priority", 100),
        enabled=not acc.get("disabled") and acc.get("exhausted_date") != today(),
        credits=acc.get("last_credits"),
    )


def _quota_precheck(session, model, sticky_name, quota_state):
    """对单个候选做事前预检。返回 (reservation, skipped)。

    observe 模式永不 skipped：本应 skip 的候选打 would_skip 后照常放行，
    并仍返回一个预占凭证，保证用量照常记账（施工令第 14 条）。
    """
    eng = get_quota_engine()
    if eng is None or not model:
        return None, False
    cand = _quota_candidate(session.name, model)
    switched = sticky_name if sticky_name and sticky_name != session.name else None
    reason = None
    reservation = None
    try:
        reservation, reason = eng.try_reserve(cand, model, switched_from=switched)
    except Exception as e:
        # 引擎自身异常不得影响选号主流程，按未知放行
        sys.stderr.write("[rotator] 额度预检异常，按放行处理(%s/%s): %s\n"
                         % (session.name, model, str(e)[:150]))
        return None, False
    if reservation is not None:
        if switched:
            quota_state["switched_from"] = switched
        return reservation, False
    reason = reason or "unavailable"
    quota_state["skip_reasons"][session.name] = reason
    if _quota_mode() == "observe":
        try:
            snap = eng.get_snapshot([cand], [model])[0]
            usage_text = "%s/%s" % (snap["success_count"], snap["safe_request_limit"])
        except Exception:
            usage_text = "unknown"
        sys.stderr.write(
            "[rotator] would_skip account=%s model=%s reason=%s usage=%s\n"
            % (session.name, model, reason, usage_text))
        try:
            return eng.reserve_for_observe(
                cand, model, reason, switched_from=switched
            ), False
        except Exception as e:
            sys.stderr.write("[rotator] observe 预占失败，放行但不记账: %s\n" % str(e)[:150])
            return None, False
    return None, True


# 只有「阈值」类 skip 才配得上 quota_threshold_exhausted；积分为 0、冷却等非阈值
# 原因一律沿用现行 all_accounts_exhausted，避免把账单问题误报成阈值停手。
_QUOTA_THRESHOLD_REASONS = {"request_threshold_reached", "token_threshold_reached"}


def _quota_all_threshold(qstate):
    reasons = list((qstate or {}).get("skip_reasons", {}).values())
    return (bool(reasons)
            and len(reasons) >= (qstate or {}).get("candidates", 0)
            and all(r in _QUOTA_THRESHOLD_REASONS for r in reasons))


def _quota_release(reservation, count_failure=True):
    """释放引擎预占；引擎异常不得影响请求主流程。"""
    if reservation is None:
        return
    eng = get_quota_engine()
    if eng is None:
        return
    try:
        eng.release(reservation, count_failure=count_failure)
    except Exception as e:
        sys.stderr.write("[rotator] 额度预占释放失败: %s\n" % str(e)[:150])


def _quota_commit(reservation, prompt_tokens=0, completion_tokens=0):
    """成功请求落盘用量；引擎异常不得影响已返回的响应。"""
    if reservation is None:
        return
    eng = get_quota_engine()
    if eng is None:
        return
    try:
        eng.commit(reservation, prompt_tokens=prompt_tokens,
                   completion_tokens=completion_tokens)
    except Exception as e:
        sys.stderr.write("[rotator] 额度用量落盘失败: %s\n" % str(e)[:150])


def _quota_record_upstream(account, model, http_status, headers, body_text):
    """429/402 响应观测落盘（只记不用）；失败只计数日志，不影响主流程。"""
    global _quota_event_drop_count
    eng = get_quota_engine()
    if eng is None or not account or not model:
        return
    try:
        hdrs = dict(headers) if headers else {}
        eng.record_event(
            account, model, "upstream_exhaust_response",
            http_status=int(http_status),
            error_code="http_%s" % http_status,
            raw_headers=hdrs,
            raw_body=(body_text or "")[:2000] or None,
        )
    except Exception:
        _quota_event_drop_count += 1
        sys.stderr.write("[rotator] 429/402 事件落盘失败（累计 %d 次）\n"
                         % _quota_event_drop_count)


def _extract_usage_tokens(obj):
    """从聊天形态 usage 提取 prompt/completion，取不到返回 (0, 0)。"""
    if not isinstance(obj, dict):
        return 0, 0
    try:
        return (int(obj.get("prompt_tokens") or 0),
                int(obj.get("completion_tokens") or 0))
    except (TypeError, ValueError):
        return 0, 0


# ----------------------------------------------------------------------------
# 跨进程文件锁（A2）：accounts.json 的写者不止本进程——同容器的 wb-manager、
# 以及手动运行的 rotator CLI 都会整表读-改-写。线程锁只管本进程；
# 整表写回若基于旧快照，会把别的进程刚轮换的新令牌覆盖回旧值（令牌链断裂）。
# 所有「读-改-写」序列必须持有这把文件锁；单纯读取靠 tmp+replace 原子写保证不读半截。
# ----------------------------------------------------------------------------
import contextlib


@contextlib.contextmanager
def _accounts_file_lock():
    lock_path = ACCOUNTS_FILE + ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


# ----------------------------------------------------------------------------
# 账号池配置管理
# ----------------------------------------------------------------------------
def load_accounts():
    with _lock:
        if not os.path.isfile(ACCOUNTS_FILE):
            return []
        try:
            with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            accounts = data.get("accounts", []) if isinstance(data, dict) else data
        except Exception:
            return []
        # B2: 选号顺序以 priority 字段为准，不依赖文件物理顺序。
        # 此前只有 rotator 自己的 add/serve 会把文件排好序，面板 OAuth 入库是
        # append 到末尾，新账号 priority 再高也排在最后被选。
        accounts = [a for a in accounts if isinstance(a, dict)]
        accounts.sort(key=lambda a: (a.get("priority", 100), a.get("name") or ""))
        return accounts


def save_accounts(accounts):
    with _lock:
        tmp = ACCOUNTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"accounts": accounts}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ACCOUNTS_FILE)


def today():
    return datetime.now().strftime("%Y-%m-%d")


def mask(t):
    return (t[:8] + "...") if t else "****"


def find_account(name):
    for a in load_accounts():
        if a.get("name") == name:
            return a
    return None


# ----------------------------------------------------------------------------
# 官方 API 封装
# ----------------------------------------------------------------------------
def refresh_access_token(rt):
    """长效令牌换接口令牌。返回 (ok, access_token, new_rt, msg)"""
    ok, at, new_rt, msg, _kind = refresh_access_token_ex(rt)
    return ok, at, new_rt, msg


class TokenAuthError(RuntimeError):
    """上游明确拒绝（令牌失效/被轮换）：账号需标记耗尽并等待人工更新令牌"""


class TokenNetworkError(RuntimeError):
    """网络异常/上游 5xx：临时故障，不应把健康账号标记耗尽"""


def refresh_access_token_ex(rt, account=None):
    """同 refresh_access_token，额外返回失败类型 kind ∈ {ok, auth, network}。

    B4: 此前调用方分不清「令牌死了」和「网络抖了一下」，一律整号标记当日耗尽，
    一次网络抖动就能让健康账号下线一整天。这里把判定收敛到一处：
    上游给出明确业务 code 的拒绝 = auth；连不上/超时/5xx 无业务码 = network。
    返回 (ok, access_token, new_rt, msg, kind)

    升级批1（P0 防重放）：account 传入时走「按账号单飞 + pending 记录 +
    错误分类计数」的整段刷新事务（见 refresh_guard.py）；不传时保持旧的
    裸刷新行为，兼容旧调用方与离线测试。
    """
    if account:
        return _guarded_refresh(account, rt)
    req = urllib.request.Request(REFRESH_URL, data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Refresh-Token", rt)
    req.add_header("X-Auth-Refresh-Source", "plugin")
    req.add_header("X-Domain", "copilot.tencent.com")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except Exception:
            kind = "network" if e.code >= 500 else "auth"
            return False, "", "", "HTTP %s" % e.code, kind
    except Exception as e:
        return False, "", "", str(e)[:120], "network"
    if body.get("code") == 0 and isinstance(body.get("data"), dict):
        d = body["data"]
        at = d.get("accessToken") or ""
        if at:
            return True, at, d.get("refreshToken") or "", "ok", "ok"
    return False, "", "", "code=%s %s" % (body.get("code"), (body.get("msg") or "")[:100]), "auth"


def _raw_refresh_rt(rt):
    """单次上游刷新调用，返回 (ok, at, new_rt, msg, http_code, body)。"""
    req = urllib.request.Request(REFRESH_URL, data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Refresh-Token", rt)
    req.add_header("X-Auth-Refresh-Source", "plugin")
    req.add_header("X-Domain", "copilot.tencent.com")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            code = getattr(resp, "status", 200) or 200
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        code = e.code
        try:
            body = json.loads(e.read())
        except Exception:
            body = {}
        return False, "", "", "HTTP %s" % code, code, body
    except Exception as e:
        return False, "", "", str(e)[:120], None, {"error": str(e)}
    if body.get("code") == 0 and isinstance(body.get("data"), dict):
        d = body["data"]
        at = d.get("accessToken") or ""
        if at:
            return True, at, d.get("refreshToken") or "", "ok", code, body
    return False, "", "", "code=%s %s" % (body.get("code"), (body.get("msg") or "")[:100]), code, body


def _guarded_refresh(account, rt):
    """rotator 侧按账号单飞刷新事务（防重放）。

    同进程同账号同 RT 的并发调用单飞复用同一结果；进入事务后锁内重读
    accounts.json 中该账号最新 RT（CAS）：若与传入 rt 不同说明已被别的
    路径轮换，绝不把旧 RT 发出去，直接采用最新 RT。整个刷新事务在锁内：
    pending 写 → 刷新 → 落盘 → 同步面板 DB → 清 pending。
    返回 (ok, at, new_rt, msg, kind)，kind ∈ {ok, auth, network, throttle, risk}。
    """
    try:
        import refresh_guard as rg
    except ImportError:
        # 以文件方式被加载（单测/嵌入式）时脚本目录不在 sys.path，补一次
        _d = os.path.dirname(os.path.abspath(__file__))
        if _d not in sys.path:
            sys.path.insert(0, _d)
        import refresh_guard as rg

    def _do():
        return _guarded_refresh_locked(account, rt, rg)

    res = rg.run_singleflight(account, rt, _do)
    if res is None:
        return False, "", "", "transient: 并发刷新等待超时", "network"
    return res


def _guarded_refresh_locked(account, rt, rg):
    name = account
    try:
        with rg.account_refresh_lock(name):
            # CAS：重读最新 RT
            latest = find_account(name) or {}
            cur_rt = latest.get("refresh_token") or rt
            if rt and cur_rt and cur_rt != rt:
                sys.stderr.write("[rotator] %s 刷新 CAS：传入 RT 已被轮换，采纳最新 RT 不发旧 RT\n" % name)
                rt = cur_rt
            # 账号级阻断状态：unsaved / account_risk / session_dead 达标 → 不再刷新
            if rg.is_blocked(name):
                st = rg.get_account_state(name)
                if st.get("token_unsaved"):
                    return False, "", "", "token_unsaved: 轮换未落盘，旧 RT 停用，请扫码重登", "auth"
                if st.get("account_risk"):
                    return False, "", "", "account_risk: 账号受限，待人工复核", "risk"
                return False, "", "", "session_dead: 连续失效已停用，请扫码重登", "auth"
            # pending 未满 30 分钟不许自动刷新
            rem = rg.pending_remaining(name)
            if rem > 0:
                return False, "", "", "pending: 上次刷新未落盘，%ds 后允许复核" % int(rem), "network"
            # 退避未到点
            if rg.next_refresh_remaining(name) > 0:
                return False, "", "", "throttle: 退避中，未到下次可刷时间", "throttle"
            rg.set_pending(name, rt)
            ok, at, new_rt, msg, http_code, body = _raw_refresh_rt(rt)
            if ok:
                # 落盘 + 同步；任一侧失败 → token_unsaved
                try:
                    persist_rotation({"name": name, "refresh_token": rt}, new_rt,
                                     expires_at=rg.expires_at_from_body(body))
                except Exception as e:
                    rg.mark_unsaved(name, str(e))
                    sys.stderr.write("[rotator] %s 刷新成功但落盘失败，标记 token_unsaved: %s\n" % (name, str(e)[:100]))
                    return False, "", "", "token_unsaved: 落盘失败", "auth"
                rg.clear_pending(name)
                rg.reset_session_dead(name)
                return True, at, new_rt, "ok", "ok"
            # 失败分类
            kind, detail = rg.classify_refresh_error(http_code=http_code, body=body, exc_text=msg)
            if kind == "session_dead":
                cnt = rg.bump_session_dead(name)
                rg.clear_pending(name)
                return False, "", "", "session_dead(count=%d): %s" % (cnt, detail), "auth"
            if kind == "throttle":
                rg.clear_pending(name)
                b = rg.backoff_seconds(rg.get_account_state(name).get("backoff_seconds", 0), "throttle")
                rg.update_account_state(name, backoff_seconds=b, next_refresh_at=time.time() + b)
                return False, "", "", "throttle: %s" % detail, "throttle"
            if kind == "account_risk":
                rg.mark_risk(name, detail)
                rg.clear_pending(name)
                return False, "", "", "account_risk: %s" % detail, "risk"
            # transient：指数退避，不改状态不计数
            b = rg.backoff_seconds(rg.get_account_state(name).get("backoff_seconds", 0), "transient")
            rg.update_account_state(name, backoff_seconds=b, next_refresh_at=time.time() + b)
            return False, "", "", "transient: %s" % detail, "network"
    except rg.LockTimeout as e:
        return False, "", "", "transient: %s" % e, "network"
    except Exception as e:
        sys.stderr.write("[rotator] %s 刷新事务异常: %s\n" % (name, str(e)[:120]))
        return False, "", "", "transient: %s" % str(e)[:120], "network"


def query_credits(rt, account=None):
    """
    查询账号【可用积分】（真实剩余额度，而非签到接口的累计总积分）。
    接口: POST /billing/meter/get-user-resource-summary
    返回 data.TotalCredits = 各套餐 CycleRemainCapacity 之和（2026-11-06
    与客户端"可用积分"展示实测一致）。
    返回 (ok, credits, new_rt)；查询失败时 ok=False，调用方按未知处理。
    account 传入时走防重放事务，且返回的 new_rt 由事务落盘（调用方可忽略）。
    """
    ok, at, new_rt, msg, _kind = refresh_access_token_ex(rt, account=account)
    if not ok:
        return False, None, ""
    req = urllib.request.Request(SUMMARY_URL, data=b"{}", method="POST")
    req.add_header("Authorization", "Bearer " + at)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", BROWSER_UA)  # 缺失会被 WAF 403
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read())
    except Exception:
        return False, None, new_rt
    if body.get("code") == 0 and isinstance(body.get("data"), dict):
        avail = body["data"].get("TotalCredits")
        try:
            return True, float(avail), new_rt
        except (TypeError, ValueError):
            return False, None, new_rt
    return False, None, new_rt


def persist_rotation(acc, new_rt, expires_at=0):
    """令牌轮换后回写配置文件（expires_at 为 AT 到期时间戳，0 表示未知）。"""
    if not new_rt or new_rt == acc.get("refresh_token"):
        if expires_at:
            _sync_panel_db(acc.get("name"), new_rt or acc.get("refresh_token") or "", expires_at)
        return
    with _lock, _accounts_file_lock():
        accounts = load_accounts()
        for a in accounts:
            if a.get("name") == acc.get("name"):
                a["refresh_token"] = new_rt
                break
        save_accounts(accounts)
        acc["refresh_token"] = new_rt
    _sync_panel_db(acc.get("name"), new_rt, expires_at)


def _sync_panel_db(name, new_rt, expires_at=0):
    """A1: 网关轮换出的新令牌同步回面板 DB（按 resolve_name 解析面板真实账号名）。

    背景：OAuth 入库把同一把轮换型 RT 同时写进面板 DB 与网关 accounts.json，
    两边各自刷新、各自回写自己那份的话，必然有一边攥着上一代令牌互相刷死。
    约定：谁刷新谁负责把新令牌同步到另一份存储。本函数处理「网关 → 面板」方向
    （面板 → 网关方向在 wb-manager 的 app/gateway_sync.py）。

    2026-12-30 修复：面板名可能带备注（如「备用1(向阳而生)」）而网关名是「备用1」，
    原先 WHERE name=? 精确匹配会更新 0 行且静默成功，导致双副本 RT 分叉。现改为
    先用 resolve_name（全等优先、前缀唯一命中，与 manager 侧同一规则）解析面板
    真实账号名；多命中/零命中不更新并告警，UPDATE 后校验 rowcount。
    仅在 WB_DB_PATH 指向真实文件时生效（Docker 单容器部署）；本机单跑网关时
    没有面板 DB，静默跳过。同步失败只记日志，不影响本次调用。
    """
    db_path = os.environ.get("WB_DB_PATH", "")
    if not name or not db_path or not os.path.isfile(db_path):
        return
    try:
        import sqlite3
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            cands = [r[0] for r in conn.execute("SELECT name FROM accounts")]
            panel_name = resolve_name(name, cands)
            if not panel_name:
                hits = [c for c in cands if c and (c.startswith(name) or name.startswith(c))]
                if hits:
                    sys.stderr.write(
                        "[rotator] 同步新令牌到面板 DB 跳过(%s): 面板账号名多命中 %s，不更新\n"
                        % (name, hits))
                else:
                    sys.stderr.write(
                        "[rotator] 同步新令牌到面板 DB 跳过(%s): 面板无匹配账号，现有候选 %s\n"
                        % (name, [c for c in cands if c][:10]))
                return
            if expires_at:
                cur = conn.execute(
                    "UPDATE accounts SET token=?, token_refreshed_at=?, token_expires_at=? WHERE name=?",
                    (new_rt, time.time(), float(expires_at), panel_name))
            else:
                cur = conn.execute("UPDATE accounts SET token=? WHERE name=?", (new_rt, panel_name))
            if not cur.rowcount:
                conn.rollback()
                sys.stderr.write(
                    "[rotator] 同步新令牌到面板 DB 失败(%s→%s): UPDATE 命中 0 行\n"
                    % (name, panel_name))
                return
            conn.commit()
            if panel_name == name:
                sys.stderr.write("[rotator][INFO] 新令牌已同步到面板 DB: %s\n" % panel_name)
            else:
                sys.stderr.write(
                    "[rotator][INFO] 新令牌已同步到面板 DB: %s（网关名 %s）\n"
                    % (panel_name, name))
        finally:
            conn.close()
    except Exception as e:
        sys.stderr.write("[rotator] 同步新令牌到面板 DB 失败(%s): %s\n" % (name, str(e)[:100]))


# ----------------------------------------------------------------------------
# 账号会话：缓存 access token
# ----------------------------------------------------------------------------
class AccountSession:
    """
    每个账号一个会话：只固定 name，其余字段（refresh_token / 状态）
    每次从 accounts.json 实时读取——保证 mark_exhausted / 手改配置立即生效。
    """

    def __init__(self, name):
        self.name = name
        self._at = ""
        self._at_time = 0
        self._at_rt = ""   # 产出当前缓存 AT 的 RT；RT 变了（扫码重登/别处轮换）立即失效

    def current(self):
        """实时获取该账号的最新配置条目；已被删除返回 None"""
        return find_account(self.name)

    def invalidate_access_token(self):
        """丢弃缓存的 access token（上游拒绝令牌时调用）。"""
        self._at = ""
        self._at_time = 0
        self._at_rt = ""

    def get_access_token(self):
        # 简单缓存 30 分钟，避免每请求都刷新；但 JWT 已过期/临近过期时立即刷新。
        # 扫码重登或别处轮换后 accounts.json 的 RT 会变：缓存 AT 对应的是旧 RT，
        # 必须立即作废重取，否则热加载后仍拿旧令牌发请求（免重启的关键）。
        if self._at and time.time() - self._at_time < 1800 and not _jwt_expiring(self._at):
            cur = self.current() or {}
            if not cur or cur.get("refresh_token") == self._at_rt:
                return self._at
        acc = self.current()
        if not acc:
            raise RuntimeError("账号已被移除(%s)" % self.name)
        # 升级批1（P0 防重放）：传入账号名走「单飞 + CAS + pending + 分类计数」
        # 整段刷新事务；_guarded_refresh 内部已负责落盘与同步，这里不再重复一次。
        ok, at, new_rt, msg, kind = refresh_access_token_ex(acc["refresh_token"], account=self.name)
        if not ok:
            # B4: 只有上游明确拒绝才按令牌失效处理；网络/节流/风控单独抛型，
            # 由 _handle 决定「只跳过本次、不标记耗尽」。
            if kind == "auth":
                raise TokenAuthError("令牌刷新被拒(%s): %s" % (self.name, msg))
            if kind == "risk":
                raise TokenAuthError("账号受限(%s): %s" % (self.name, msg))
            raise TokenNetworkError("令牌刷新网络失败(%s): %s" % (self.name, msg))
        self._at = at
        self._at_time = time.time()
        self._at_rt = new_rt or acc.get("refresh_token") or ""
        # 这里只在未走 guarded 路径（理论上不会）时兜底，避免二次写入。
        cur = self.current() or {}
        if new_rt and cur.get("refresh_token") != new_rt:
            try:
                persist_rotation(cur or acc, new_rt)
            except Exception as e:
                sys.stderr.write("[rotator] %s 兜底落盘失败: %s\n" % (self.name, str(e)[:100]))
        return at


def is_exhausted_response(http_code, body_text):
    """判断响应是否为额度耗尽类错误"""
    if http_code in EXHAUST_HTTP_CODES:
        return True
    low = (body_text or "").lower()
    return any(k in low for k in EXHAUST_KEYWORDS) and http_code >= 400


def confirm_exhausted(session):
    """二次确认：查积分余额，为 0 才标记耗尽（区分限流与真耗尽）"""
    try:
        acc = session.current()
        if not acc:
            return True  # 账号已删除，视作不可用
        ok, total, _ = query_credits(acc["refresh_token"], account=session.name)
        return ok and total is not None and total <= 0
    except Exception:
        # 查询失败时保守处理：不标记耗尽
        return False


def mark_exhausted(name):
    with _lock, _accounts_file_lock():
        accounts = load_accounts()
        for a in accounts:
            if a.get("name") == name:
                a["exhausted_date"] = today()
                break
        save_accounts(accounts)


def _sync_sessions():
    """让网关实时感知 accounts.json 里新增/删除的账号，无需重启容器。

    cmd_serve 启动时把账号池快照进 ProxyHandler.sessions；面板「官网授权登录」
    写入 accounts.json 后，若不同步，新账号要重启容器才会进入选号列表。
    仅在名字集合变化时重建，避免每请求都丢掉 access token 缓存。
    """
    try:
        accounts = load_accounts()
    except Exception:
        return
    names = [a.get("name") for a in accounts if a.get("name")]
    with _lock:
        if {s.name for s in ProxyHandler.sessions} == set(names):
            return
        ProxyHandler.sessions = [AccountSession(n) for n in names]
        sys.stderr.write("[rotator] 账号池已同步(%d): %s\n" %
                         (len(names), ", ".join(names)))


# ----------------------------------------------------------------------------
# 升级批2（P1）：选号权重（快过期积分优先 + 短名单加权随机）
# 机制参考（MIT）：ithtelab/workbuddy-manager（积分到期临近程度加权）
# 只读本地现有额度数据与网关自身请求日志：不新增上游查询、不加大巡检频率；
# 数据缺失/过期时对应因子取中性 1.0，绝不因此把账号踢出候选集。
# ----------------------------------------------------------------------------
SHORTLIST_SIZE = 3
_SELECTION_STATS_CACHE = {"quota_at": 0.0, "load_at": 0.0, "quota": {}, "load": {}}
_SELECTION_STATS_TTL = 30.0


def _selection_quota_stats(now=None):
    """只读面板 DB 本地额度快照：{name: {'days_left':..., 'ratio':...}}。"""
    now = time.time() if now is None else now
    cache = _SELECTION_STATS_CACHE
    if now - cache["quota_at"] < _SELECTION_STATS_TTL:
        return cache["quota"]
    out = {}
    db_path = os.environ.get("WB_DB_PATH", "").strip()
    if db_path and os.path.isfile(db_path):
        try:
            import sqlite3 as _sq
            conn = _sq.connect(db_path, timeout=2.0)
            try:
                rows = conn.execute(
                    "SELECT name, quota_total, quota_used, quota_expire_at, quota_checked_at "
                    "FROM accounts").fetchall()
            finally:
                conn.close()
            from datetime import datetime as _dt
            from datetime import timedelta as _td
            from datetime import timezone as _tz
            tz8 = _tz(_td(hours=8))
            for name, total, used, exp, checked in rows:
                rec = {}
                if exp:
                    try:
                        txt = str(exp).strip().replace("Z", "+00:00")
                        dt = (_dt.fromisoformat(txt) if "T" in txt or "+" in txt
                              else _dt.strptime(txt[:19], "%Y-%m-%d %H:%M:%S")
                              if len(txt) > 10 else _dt.strptime(txt[:10], "%Y-%m-%d"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=tz8)
                        rec["days_left"] = (dt.timestamp() - now) / 86400.0
                    except Exception:
                        pass
                if checked:
                    try:
                        t, u = float(total or 0), float(used or 0)
                        rec["ratio"] = max(0.0, (t - u) / t) if t > 0 else None
                    except (TypeError, ValueError):
                        pass
                out[name] = rec
        except Exception:
            out = {}
    cache["quota"] = out
    cache["quota_at"] = now
    return out


def _selection_load_stats(now=None):
    """读网关当日请求日志，统计每账号近期（今日）请求量，越少权重越高。"""
    now = time.time() if now is None else now
    cache = _SELECTION_STATS_CACHE
    if now - cache["load_at"] < _SELECTION_STATS_TTL:
        return cache["load"]
    out = {}
    try:
        fp = os.path.join(LOG_DIR, "requests-%s.jsonl" % datetime.now().strftime("%Y%m"))
        if os.path.isfile(fp):
            day = datetime.now().strftime("%F")
            with open(fp, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-2000:]
            for line in lines:
                try:
                    rec = json.loads(line)
                    if str(rec.get("ts") or "").startswith(day):
                        nm = rec.get("account")
                        if nm:
                            out[nm] = out.get(nm, 0) + 1
                except Exception:
                    continue
    except Exception:
        out = {}
    cache["load"] = out
    cache["load_at"] = now
    return out


def _selection_weight(name, acc, quota_stats, load_stats, load_mean):
    """返回 (weight, factors)；所有因子缺失取中性 1.0。"""
    q = quota_stats.get(name) or {}
    # 因子1：积分到期临近（0~14 天内越高；缺失/已过期中性）
    days = q.get("days_left")
    if days is not None and 0 <= days <= 14:
        f_exp = 1.0 + 1.5 * (1.0 - days / 14.0)
    else:
        f_exp = 1.0
    # 因子2：剩余额度（本地额度占比；缺失取 accounts.json 缓存积分，仍缺失中性）
    ratio = q.get("ratio")
    if ratio is None:
        lc = acc.get("last_credits")
        ratio = max(0.0, min(1.0, float(lc) / 1000.0)) if lc is not None else None
    f_credit = (0.8 + 0.5 * ratio) if ratio is not None else 1.0
    # 因子3：近期请求量（低于均值权重高，摊平流量；无请求数据中性）
    cnt = load_stats.get(name)
    f_load = (max(0.7, min(1.5, 1.0 + 0.5 * (load_mean - cnt) / max(1.0, load_mean)))
              if cnt is not None and sum(load_stats.values()) > 0 else 1.0)
    weight = max(0.3, min(6.0, f_exp * f_credit * f_load))
    factors = {"exp": round(f_exp, 2), "credit": round(f_credit, 2),
               "load": round(f_load, 2), "req_today": cnt or 0}
    return weight, factors


def _weighted_pick(candidates, accounts, now=None):
    """取权重前 SHORTLIST_SIZE 短名单，再在短名单内加权随机。"""
    quota_stats = _selection_quota_stats(now)
    load_stats = _selection_load_stats(now)
    load_mean = (sum(load_stats.values()) / float(len(load_stats))
                 if load_stats else 0.0)
    scored = []
    for s in candidates:
        w, f = _selection_weight(s.name, accounts.get(s.name) or {},
                                 quota_stats, load_stats, load_mean)
        scored.append((s, w, f))
    scored.sort(key=lambda x: (-x[1], x[0].name))
    short = scored[:max(1, SHORTLIST_SIZE)]
    ws = [x[1] for x in short]
    # 权重全相等（额度/请求量数据都缺失的中性场景）：保留 priority 顺序，
    # 避免无依据的随机漂移，同时兼容既有优先级契约；有权重差时短名单内加权随机。
    chosen = (short[0][0] if max(ws) - min(ws) < 1e-6
              else random.choices([x[0] for x in short], weights=ws, k=1)[0])
    return chosen, [x[0] for x in short], scored


def _log_selection(model, candidates, short, chosen, mode, scored=None):
    """选号决策 debug 级日志（候选短名单 + 选中账号 + 主要权重因子，不含 token）。"""
    short_names = [s.name for s in short]
    factor_txt = ""
    if scored:
        by_name = {x[0].name: x for x in scored}
        factor_txt = " factors=" + ",".join(
            "%s(%.2f,exp=%.2f,credit=%.2f,load=%.2f,req=%s)" % (
                s.name, by_name[s.name][1], by_name[s.name][2]["exp"],
                by_name[s.name][2]["credit"], by_name[s.name][2]["load"],
                by_name[s.name][2]["req_today"])
            for s in short)
    sys.stderr.write(
        "[rotator][debug] 选号决策 model=%s mode=%s candidates=[%s] shortlist=[%s] chosen=%s%s\n"
        % (model or "-", mode, ",".join(s.name for s in candidates),
           ",".join(short_names), chosen.name, factor_txt))


def pick_available_session(sessions, model=None, exclude=None, sticky=None):
    """
    选一个可用账号会话（状态实时读文件）。
    P2: model 传入时做「账号×模型」级过滤——某模型当日耗尽/限流冷却中的账号被跳过，
    不整号拉黑（借鉴 icebears111/workbuddy2api 的配额感知切号）。
    手动置顶（pin.json）的账号优先选用。
    稳定性增量（项2）：sticky 传入粘性记录账号，选号优先级 pin > 粘性 > priority 遍历；
    usable() 增账号级/模型级熔断过滤。
    exclude: 本次请求内已试过且失败的账号名集合，不再重复选（见 _handle）。
    """
    exclude = set(exclude or ())
    td = today()
    accounts = {a.get("name"): a for a in load_accounts()}
    pinned = get_pinned()

    def usable(s):
        acc = accounts.get(s.name)
        if not acc:
            return False  # 已被移除
        if s.name in exclude:
            return False  # 本次请求内已试过
        if acc.get("disabled"):
            return False
        if acc.get("exhausted_date") == td:
            return False
        # 升级批1（P0 防重放）：token_unsaved / account_risk / session_dead 达标
        # 的账号停止派发（面板扫码重登成功后清除这些标记）。
        try:
            try:
                import refresh_guard as _rg
            except ImportError:
                _d = os.path.dirname(os.path.abspath(__file__))
                if _d not in sys.path:
                    sys.path.insert(0, _d)
                import refresh_guard as _rg
            if _rg.is_blocked(s.name):
                return False
        except Exception:
            pass
        if model and model_blocked(s.name, model):
            return False
        if _circuit_acc_open(s.name):
            return False  # 账号级熔断
        if model and _circuit_model_open(s.name, model):
            return False  # 模型级熔断
        return True

    usable_sessions = [s for s in sessions if usable(s)]
    if not usable_sessions:
        return None
    # 1. pin 置顶优先（人工决定高于权重与粘性启发式）
    if pinned:
        pin_name = resolve_name(pinned, [s.name for s in sessions])
        if pin_name:
            for s in usable_sessions:
                if s.name == pin_name:
                    _log_selection(model, usable_sessions, [s], s, "pin")
                    return s
    # 2. 粘性记录：仅在 pin 未设或 pin 即记录账号时生效
    if sticky:
        pin_resolved = resolve_name(pinned, [s.name for s in sessions]) if pinned else None
        if not pin_resolved or pin_resolved == sticky:
            for s in usable_sessions:
                if s.name == sticky:
                    _log_selection(model, usable_sessions, [s], s, "sticky")
                    return s
    # 3. 升级批2（P1）：权重靠前短名单 + 短名单内加权随机，摊平单号承压
    chosen, short, scored = _weighted_pick(usable_sessions, accounts)
    _log_selection(model, usable_sessions, short, chosen, "weighted", scored)
    return chosen


# ---- P2: 账号×模型 独立状态（硬耗尽=当日模型额度尽；软冷却=429 限流临时避让） ----
MODEL_STATE_FILE = os.path.join(HERE, "model_state.json")
PIN_FILE = os.path.join(HERE, "pin.json")
SOFT_COOLDOWN_SECONDS = 600  # 429 限流软冷却 10 分钟
_ms_lock = threading.Lock()


def _load_model_state():
    try:
        with _ms_lock:
            return json.load(open(MODEL_STATE_FILE, encoding="utf-8"))
    except Exception:
        return {}


def mark_model(name, model, kind, cooldown_until=None, reset_at=None):
    """kind='hard': 该账号该模型当日额度耗尽（跨自然日自动恢复）；
       kind='soft': 429 限流，冷却 SOFT_COOLDOWN_SECONDS 后自动恢复；
       kind='reset': 升级批2（P1）6004 限额，冷却截止 = 上游重置墙钟 + 抖动，
                     解析不到重置时刻时回退固定冷却 SOFT_COOLDOWN_SECONDS。
    状态写入 model_state.json（tmp + replace 原子写，跨进程可见），
    并镜像一份到 refresh_guard 共享状态供面板账号卡展示冷却截止。
    """
    with _ms_lock:
        try:
            st = json.load(open(MODEL_STATE_FILE, encoding="utf-8"))
        except Exception:
            st = {}
        key = "%s|%s" % (name, model)
        if kind == "hard":
            st[key] = {"date": today(), "hard": True}
        elif kind == "reset":
            until = float(cooldown_until or (time.time() + SOFT_COOLDOWN_SECONDS))
            rec = {"date": today(), "cooldown_until": until,
                   "kind": "limit_reset", "reset_at": float(reset_at or 0)}
            st[key] = rec
        else:
            st[key] = {"date": today(), "cooldown_until": time.time() + SOFT_COOLDOWN_SECONDS}
        # C3: 与 accounts.json 一致的原子写（tmp + replace），避免读到半截文件整表丢弃
        tmp = MODEL_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, MODEL_STATE_FILE)
    if kind == "reset":
        try:
            latest = max((float(v.get("cooldown_until") or 0) for k, v in st.items()
                          if k.startswith(name + "|")), default=0.0)
            _rg().set_cooldown(name, latest, "6004")
        except Exception:
            pass


def model_cooldown_until(name, model):
    """该账号该模型的冷却截止 epoch（0 表示未冷却），供面板展示与测试对账。"""
    e = _load_model_state().get("%s|%s" % (name, model)) or {}
    return float(e.get("cooldown_until") or 0) if not e.get("hard") else 0.0


def model_blocked(name, model):
    st = _load_model_state()
    e = st.get("%s|%s" % (name, model))
    if not e:
        return False
    if e.get("hard"):
        return e.get("date") == today()  # 跨日自动恢复
    return time.time() < float(e.get("cooldown_until") or 0)


def get_pinned():
    """手动置顶的账号名（面板「设为当前」写入，持久生效直到再次设置）"""
    try:
        return (json.load(open(PIN_FILE, encoding="utf-8")) or {}).get("name")
    except Exception:
        return None


# ----------------------------------------------------------------------------
# 第一阶段·项2 稳定性增量：会话粘性 / 熔断冷却 / 并发分配锁
# 三者均为单写者（rotator 网关进程）状态文件，沿用 model_state.json 纪律：
# 进程内线程锁（RLock 可重入）+ tmp+replace 原子写 + 锁内读写，不引入跨进程文件锁。
# ----------------------------------------------------------------------------

# A. 会话粘性：同键优先复用上次账号，降低同会话反复切号的抖动。
#    粘性键三级提取：user 字段 → IP+UA 指纹 → X-Session-Id；皆无则退化现行选号。
SESSION_STATE_FILE = os.path.join(HERE, "session_state.json")
STICKY_TTL_SECONDS = 86400      # 粘性映射 24h 过期
STICKY_MAX_ENTRIES = 1000       # 条目上限，超限先清过期
_ss_lock = threading.RLock()


def _sticky_key_hash(key):
    return hashlib.sha1(("sticky|" + key).encode("utf-8")).hexdigest()[:24]


def _load_session_state():
    """加载粘性映射，惰性清理过期条目（TTL 外、非 dict 值均丢弃）"""
    with _ss_lock:
        try:
            with open(SESSION_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            return {}
        if not isinstance(st, dict):
            return {}
        now = time.time()
        out = {k: v for k, v in st.items()
               if isinstance(v, dict) and now - v.get("ts", 0) <= STICKY_TTL_SECONDS}
        if len(out) > STICKY_MAX_ENTRIES:
            out = dict(sorted(out.items(), key=lambda kv: kv[1].get("ts", 0),
                              reverse=True)[:STICKY_MAX_ENTRIES])
        return out


def _get_sticky_account(key):
    """按粘性键取记录账号；无键或无记录返回 None"""
    if not key:
        return None
    st = _load_session_state()
    rec = st.get(_sticky_key_hash(key))
    if not rec:
        return None
    acc = rec.get("account")
    return acc if isinstance(acc, str) and acc else None


def _save_sticky(key, account):
    """回写粘性映射（先清过期，原子写）；仅键或账号变化时由调用方触发"""
    if not key or not account:
        return
    st = _load_session_state()
    if len(st) >= STICKY_MAX_ENTRIES:
        st = {k: v for k, v in st.items()
              if time.time() - v.get("ts", 0) <= STICKY_TTL_SECONDS}
    st[_sticky_key_hash(key)] = {"account": account, "ts": time.time()}
    tmp = SESSION_STATE_FILE + ".tmp"
    with _ss_lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SESSION_STATE_FILE)


def _extract_sticky_key(handler, req_body):
    """三级粘性键提取，取到即用不再向下探；皆无返回 None（退化现行选号）"""
    # 1. user 字段（Responses 标准字段，其它协议客户端传了也认）
    u = (req_body.get("user") or "").strip()
    if u and len(u) <= 64 and re.fullmatch(r"[A-Za-z0-9_-]+", u):
        return u
    # 2. IP+UA 指纹（不存原文，sha1 截断，兼顾隐私与定长）
    ip = ""
    try:
        ip = handler.client_address[0] if handler.client_address else ""
    except Exception:
        ip = ""
    ua = (handler.headers.get("User-Agent") or "").strip()
    if ip and ua:
        return "ipua:" + hashlib.sha1(
            ("%s|%s" % (ip, ua)).encode("utf-8")).hexdigest()[:16]
    # 3. X-Session-Id
    sid = (handler.headers.get("X-Session-Id") or "").strip()
    if sid and len(sid) <= 128:
        return sid
    return None


# B. 熔断：账号级与模型级独立计数、独立熔断。
#    计数口径（修正②）：只计 network 类与 5xx；429 已走 soft 冷却不计入；
#    402/auth 属额度/鉴权语义，走 mark_exhausted/mark_model，不计入熔断。
CIRCUIT_STATE_FILE = os.path.join(HERE, "circuit_state.json")
CIRCUIT_FAIL_THRESHOLD = 3       # 连续 network/5xx 失败阈值
CIRCUIT_COOLDOWN_SECONDS = 300   # 熔断冷却时长
_cs_lock = threading.RLock()


def _circuit_acc_key(name):
    return "acc|" + name


def _circuit_model_key(name, model):
    return "acc|%s|m|%s" % (name, model)


def _load_circuit_state():
    with _cs_lock:
        try:
            with open(CIRCUIT_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            return {}
        return st if isinstance(st, dict) else {}


def _save_circuit_state(st):
    tmp = CIRCUIT_STATE_FILE + ".tmp"
    with _cs_lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CIRCUIT_STATE_FILE)


def _circuit_entry(st, key):
    e = st.get(key)
    if not isinstance(e, dict):
        e = {}
    e.setdefault("fails", 0)
    e.setdefault("open_until", 0)
    e.setdefault("half_open", False)
    return e


def _record_circuit_fail(name, model):
    """记录一次 network/5xx 失败；达阈值打开熔断，半开试探失败则重开。

    半开判定（修复）：试探失败重开仅适用于两种情形——条目 half_open 已为 True，
    或 open_until>0 且已过期（冷却到期后的那次请求即试探）。
    从未打开的条目（open_until=0）不得走试探分支，只累加 fails，达阈值才打开。"""
    with _cs_lock:
        st = _load_circuit_state()
        now = time.time()
        for key in (_circuit_acc_key(name), _circuit_model_key(name, model)):
            e = _circuit_entry(st, key)
            open_until = e.get("open_until", 0)
            cooldown_elapsed = open_until > 0 and open_until <= now
            if e.get("half_open") or cooldown_elapsed:
                # 试探失败（半开试探 / 冷却到期后首请求）：重新打开熔断
                e["half_open"] = False
                e["open_until"] = now + CIRCUIT_COOLDOWN_SECONDS
                e["fails"] = 0
            else:
                # 从未打开或仍在冷却：只累加 fails，达阈值才打开
                e["fails"] = e.get("fails", 0) + 1
                if e["fails"] >= CIRCUIT_FAIL_THRESHOLD:
                    e["open_until"] = now + CIRCUIT_COOLDOWN_SECONDS
                    e["half_open"] = False
            st[key] = e
        _save_circuit_state(st)


def _record_circuit_success(name, model):
    """试探成功：清零该账号/模型熔断记录；无记录则不写，避免频繁落盘"""
    with _cs_lock:
        st = _load_circuit_state()
        ak, mk = _circuit_acc_key(name), _circuit_model_key(name, model)
        if ak not in st and mk not in st:
            return
        st.pop(ak, None)
        st.pop(mk, None)
        _save_circuit_state(st)


def _circuit_acc_open(name):
    st = _load_circuit_state()
    e = st.get(_circuit_acc_key(name))
    return bool(e and e.get("open_until", 0) > time.time())


def _circuit_model_open(name, model):
    st = _load_circuit_state()
    e = st.get(_circuit_model_key(name, model))
    return bool(e and e.get("open_until", 0) > time.time())


# ---- 独立健康状态（批次4 项4）：/health 不再与 /v1/models 共用响应 ----
_START_TS = time.time()


def health_status():
    """rotator 进程独立健康状态：存活、账号池概况、熔断概况、最近错误。

    供 /health 端点与聚合诊断读取；不触网、不落账，只读本地状态文件。"""
    now = time.time()
    # 账号池概况
    pool = []
    try:
        pool = load_accounts()
    except Exception:
        pool = []
    td = today()
    acct = [{
        "name": a.get("name"),
        "priority": a.get("priority", 100),
        "disabled": bool(a.get("disabled")),
        "exhausted_today": a.get("exhausted_date") == td,
        "credits": a.get("last_credits"),
    } for a in pool]
    # 熔断概况：当前打开中的条目
    try:
        st = _load_circuit_state()
        open_cnt = sum(1 for e in st.values()
                       if isinstance(e, dict) and e.get("open_until", 0) > now)
    except Exception:
        open_cnt = 0
    # 最近错误：从请求日志取最近若干条 error 记录
    recent_errors = _recent_log_errors(5)
    return {
        "status": "ok",
        "process": "rotator",
        "uptime_seconds": round(now - _START_TS, 1),
        "accounts_total": len(acct),
        "accounts_active": sum(1 for a in acct if not a["disabled"]),
        "accounts": acct,
        "circuit_open": open_cnt,
        "recent_errors": recent_errors,
    }


# 面板矩阵固定列顺序（施工令第 7 条）；与 MODEL_WHITELIST 内容一致
# 2026-12-16 删除 hy4free（已不在产品配置）：6 列（9 账号 × 6 = 54 cells）。
QUOTA_MODELS = ["glm-5.3-flash", "deepseek-v4.1-flash", "hy4flash-free",
                "deepseek-v4-pro", "kimi-k3-1", "glm-5.4"]


def quota_snapshot_status():
    """二期第 2 批：只读账号×模型额度快照，供面板展示。不写任何状态文件。"""
    now_ts = time.time()
    pool = []
    try:
        pool = load_accounts()
    except Exception:
        pass
    accounts = [{
        "name": a.get("name"),
        "priority": a.get("priority", 100),
        "disabled": bool(a.get("disabled")),
        "exhausted_today": a.get("exhausted_date") == today(),
        "credits": a.get("last_credits"),
    } for a in pool if a.get("name")]
    base = {
        "status": "ok",
        "process": "rotator",
        "quota_enabled": _quota_enabled(),
        "quota_mode": _quota_mode(),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "accounts": accounts,
        "models": list(QUOTA_MODELS),
        "cells": [],
    }
    eng = get_quota_engine()
    if eng is None:
        return base
    try:
        cands = [quota_mod.AccountCandidate(
            name=a["name"], priority=a["priority"],
            enabled=not a["disabled"] and not a["exhausted_today"],
            credits=a.get("credits")) for a in accounts]
        cells = eng.get_snapshot(cands, QUOTA_MODELS)
    except Exception as e:
        base["error"] = str(e)[:200]
        return base
    # 合并现行 model_state.json：冷却截止与当日真耗尽（口径与 pick 过滤一致）
    state = _load_model_state()
    td = today()
    by_name = {a["name"]: a for a in accounts}
    for c in cells:
        entry = state.get("%s|%s" % (c["account_name"], c["model_id"]))
        entry = entry if isinstance(entry, dict) else {}
        c["soft_cooldown_until"] = entry.get("cooldown_until") if not entry.get("hard") else None
        c["exhausted_today"] = bool(entry.get("hard") and entry.get("date") == td)
        acc = by_name.get(c["account_name"], {})
        c["disabled"] = bool(acc.get("disabled"))
        c["account_exhausted_today"] = bool(acc.get("exhausted_today"))
    base["cells"] = cells
    return base


def _recent_log_errors(limit=5):
    """从请求日志（logs/requests-*.jsonl）尾部读取最近 error 记录。"""
    out = []
    try:
        if not os.path.isdir(LOG_DIR):
            return out
        files = sorted(f for f in os.listdir(LOG_DIR)
                       if f.startswith("requests-") and f.endswith(".jsonl"))
        for fn in reversed(files):
            path = os.path.join(LOG_DIR, fn)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            except Exception:
                continue
            for line in reversed(lines):
                if len(out) >= limit:
                    break
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("error"):
                    out.append({"ts": r.get("ts"), "account": r.get("account"),
                                "model": r.get("model"), "status": r.get("status"),
                                "error": (r.get("error") or "")[:200]})
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out



# C. 并发分配锁：选号与占用原子化，防并发请求撞同号。
#    _inuse 为进程内内存登记，_inuse_lock 保护；请求结束必须释放（try/finally 兜底）。
_inuse = {}            # {账号名: 占用计数}
_inuse_lock = threading.Lock()


def pick_and_reserve(sessions, model=None, exclude=None, sticky=None, quota_state=None):
    """在 pick_available_session 之上做占用登记：选号+占用原子完成。
    sticky: 粘性记录账号，经 pick_available_session 参与优先级（pin > 粘性）。
    全部账号均被占用时，接受共用一个未禁用账号（请求终会完成并释放），避免死锁。

    二期第 1 批：候选在本层既有过滤（含占用）通过后，再过引擎 try_reserve 事前预检；
    quota_state 可选，用于把 skip 原因与「是否全员阈值拦截」写回 _handle。
    """
    qstate = quota_state if quota_state is not None else {}
    qstate.setdefault("skip_reasons", {})
    qstate["all_threshold"] = False
    qstate["switched_from"] = None
    qstate["candidates"] = 0
    with _inuse_lock:
        tried_local = list(exclude or ())
        last = None
        last_reservation = None
        for _ in range(len(sessions) + 1):
            s = pick_available_session(sessions, model, exclude=tried_local,
                                       sticky=sticky)
            if s is None:
                break  # 无可用账号：跳出走兜底，不直接返回
            qstate["candidates"] += 1
            if _inuse.get(s.name, 0) > 0:
                tried_local.append(s.name)
                last = s
                continue
            reservation, skipped = _quota_precheck(s, model, sticky, qstate)
            if skipped:
                # 引擎阈值拦截：换下一候选，且不参与共用兜底
                tried_local.append(s.name)
                continue
            last = s
            last_reservation = reservation
            _inuse[s.name] = _inuse.get(s.name, 0) + 1
            s._quota_reservation = reservation
            return s
        # 兜底：无可用账号，或全部被占用——接受共用 last（请求终会完成并释放），避免死锁。
        # 共用路径同样要过引擎预检，否则 enforce 模式会被并发占用分支穿透。
        if last is not None:
            if last_reservation is None and get_quota_engine() is not None and model:
                reservation, skipped = _quota_precheck(last, model, sticky, qstate)
                if skipped:
                    qstate["all_threshold"] = _quota_all_threshold(qstate)
                    return None
                last_reservation = reservation
            _inuse[last.name] = _inuse.get(last.name, 0) + 1
            last._quota_reservation = last_reservation
            return last
        qstate["all_threshold"] = _quota_all_threshold(qstate)
        return None


def release_reservation(name):
    """释放占用计数，归零即删"""
    if not name:
        return
    with _inuse_lock:
        if name in _inuse:
            _inuse[name] -= 1
            if _inuse[name] <= 0:
                del _inuse[name]


def _name_match(a, b):
    """面板名与池名宽容匹配：全等，或一方为另一方的前缀（如「主号(主人)」↔「主号」）"""
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def resolve_name(target, candidates):
    """B3: 在候选名集合中把 target 解析为唯一账号名。

    _name_match 的前缀规则在「备用1 / 备用10」这类命名下会同时命中多个账号，
    成对比较无法察觉。选号/置顶这类「按名找唯一账号」的路径必须先经这里：
    全等优先；前缀匹配仅在全局唯一命中时生效；多命中返回 None（宁可不匹配）。
    """
    if not target:
        return None
    cands = [c for c in candidates if c]
    if target in cands:
        return target
    hits = [c for c in cands if c.startswith(target) or target.startswith(c)]
    return hits[0] if len(hits) == 1 else None


# ----------------------------------------------------------------------------
# SSE 流转发与聚合
# ----------------------------------------------------------------------------
def _jwt_expiring(tok, skew=60):
    """判断 access token 是否已到期/临近到期（按其 JWT exp，提前 skew 秒生效）。

    此前会话层只按「缓存 30 分钟」判断，JWT 实际有效期短于 30 分钟时，
    会把已过期的令牌继续发给上游直接吃 401。解析失败时按未过期处理。
    """
    try:
        part = tok.split(".")[1]
        part += "=" * (-len(part) % 4)
        import base64 as _b64
        d = json.loads(_b64.urlsafe_b64decode(part))
        exp = float(d.get("exp") or 0)
        return exp > 0 and time.time() >= exp - skew
    except Exception:
        return False


def forward_stream(at, payload_body):
    """转发到官方流式接口，返回 (http, raw_response_obj)"""
    req = urllib.request.Request(CHAT_URL, data=payload_body, method="POST")
    req.add_header("Authorization", "Bearer " + at)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "text/event-stream")
    return urllib.request.urlopen(req, timeout=300)


def _forward_with_auth_retry(session, at, payload_body):
    """带上游 401/403 单次强刷重试的转发。

    AT 被上游拒绝（吊销/缓存陈旧/提前过期）时，丢弃缓存并强制刷新一次再试；
    第二次仍被 401/403 则打上标记抛回，由 _handle 换下一账号而不是直接失败。
    """
    try:
        return forward_stream(at, payload_body)
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            raise
        sys.stderr.write("⚠️ %s 上游 %s，丢弃缓存令牌并强制刷新后重试一次\n"
                         % (session.name, e.code))
        session.invalidate_access_token()
        at2 = session.get_access_token()   # 失败时抛 TokenAuthError/TokenNetworkError，外层换号
        try:
            return forward_stream(at2, payload_body)
        except urllib.error.HTTPError as e2:
            if e2.code in (401, 403):
                e2._wb_reauth_failed = True
            raise


def aggregate_stream(resp):
    """把官方 SSE 聚合为 OpenAI 非流式响应 JSON"""
    content_parts = []
    reasoning_parts = []
    tool_calls = {}
    finish_reason = "stop"
    usage = None
    model = ""
    cid = ""
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        cid = cid or chunk.get("id", "")
        model = model or chunk.get("model", "")
        for ch in chunk.get("choices", []):
            delta = ch.get("delta") or {}
            if delta.get("content"):
                content_parts.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning_parts.append(delta["reasoning_content"])
            # C1: 工具调用分片按 index 拼装（id 只在首片出现，参数是增量字符串）。
            # 此前完全丢弃，stream=false + 工具调用时客户端只会拿到空回复。
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = tool_calls.setdefault(idx, {
                    "id": "", "type": "function",
                    "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                if tc.get("type"):
                    slot["type"] = tc["type"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
        if chunk.get("usage"):
            usage = chunk["usage"]
    message = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    return {
        "id": cid or "rotator",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage or {},
    }


# ----------------------------------------------------------------------------
# A 包：协议翻译层（Anthropic Messages / OpenAI Responses ↔ Chat Completions）
# 上游只有 Chat 形态 SSE；两个新协议在网关侧做请求/响应翻译，选号、轮换、
# 耗尽判定、记账全部复用 _handle 主链。翻译函数均为纯函数，可离线单测。
# ----------------------------------------------------------------------------
import uuid as _uuid


def _clean_id(raw, prefix):
    s = "".join(c for c in str(raw or "") if c.isalnum() or c in "-_")
    return prefix + (s or _uuid.uuid4().hex[:16])


def _anthropic_stop(finish):
    return {"stop": "end_turn", "tool_calls": "tool_use",
            "length": "max_tokens", "content_filter": "refusal"}.get(finish, "end_turn")


def _anthropic_text(content):
    """Anthropic content（str | block 列表）→ 纯文本（tool_result 等场景用）"""
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(b.get("text") or "")
    return "".join(parts)


def _anthropic_image_part(block):
    src = block.get("source") or {}
    if src.get("type") == "base64":
        url = "data:%s;base64,%s" % (src.get("media_type") or "image/png",
                                     src.get("data") or "")
    else:
        url = src.get("url") or ""
    return {"type": "image_url", "image_url": {"url": url}}


def anthropic_to_chat(body):
    """Anthropic Messages 请求 → Chat Completions 请求（纯函数）"""
    msgs = []
    system = body.get("system")
    if system:
        text = _anthropic_text(system)
        if text:
            msgs.append({"role": "system", "content": text})
    for m in body.get("messages") or []:
        role = m.get("role") or "user"
        content = m.get("content")
        if isinstance(content, str):
            msgs.append({"role": role, "content": content})
            continue
        text_parts, image_parts, tool_calls = [], [], []
        for b in content or []:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                text_parts.append(b.get("text") or "")
            elif t == "image":
                image_parts.append(_anthropic_image_part(b))
            elif t == "tool_use":
                tool_calls.append({
                    "id": b.get("id") or "", "type": "function",
                    "function": {"name": b.get("name") or "",
                                 "arguments": json.dumps(b.get("input") or {},
                                                         ensure_ascii=False)}})
            elif t == "tool_result":
                msgs.append({"role": "tool",
                             "tool_call_id": b.get("tool_use_id") or "",
                             "content": _anthropic_text(b.get("content"))})
            # thinking / redacted_thinking：回放无意义，丢弃
        if role == "assistant" and tool_calls:
            msgs.append({"role": "assistant", "content": "".join(text_parts),
                         "tool_calls": tool_calls})
        elif image_parts:
            parts = [{"type": "text", "text": tp} for tp in text_parts if tp]
            msgs.append({"role": role, "content": parts + image_parts})
        elif text_parts or role != "assistant" or not tool_calls:
            if text_parts or not tool_calls:
                msgs.append({"role": role, "content": "".join(text_parts)})
    out = {"model": body.get("model") or "", "messages": msgs}
    for k in ("max_tokens", "temperature", "top_p", "top_k"):
        if body.get(k) is not None:
            out[k] = body[k]
    if body.get("stop_sequences"):
        out["stop"] = body["stop_sequences"]
    tools = []
    for t in body.get("tools") or []:
        if isinstance(t, dict) and t.get("name"):
            tools.append({"type": "function", "function": {
                "name": t["name"], "description": t.get("description") or "",
                "parameters": t.get("input_schema") or {"type": "object"}}})
    if tools:
        out["tools"] = tools
    tc = body.get("tool_choice")
    if isinstance(tc, dict):
        ttype = tc.get("type")
        if ttype == "auto":
            out["tool_choice"] = "auto"
        elif ttype == "any":
            out["tool_choice"] = "required"
        elif ttype == "none":
            out["tool_choice"] = "none"
        elif ttype == "tool" and tc.get("name"):
            out["tool_choice"] = {"type": "function",
                                  "function": {"name": tc["name"]}}
    return out


def chat_to_anthropic(result, model):
    """聚合后的 Chat 响应 → Anthropic Message（纯函数）"""
    choice = (result.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = []
    if msg.get("reasoning_content"):
        content.append({"type": "thinking", "thinking": msg["reasoning_content"]})
    if msg.get("content"):
        content.append({"type": "text", "text": msg["content"]})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        try:
            inp = json.loads(fn.get("arguments") or "{}")
        except Exception:
            inp = {}
        if not isinstance(inp, dict):
            inp = {"value": inp}
        content.append({"type": "tool_use", "id": tc.get("id") or "",
                        "name": fn.get("name") or "", "input": inp})
    if not content:
        content = [{"type": "text", "text": ""}]
    usage = result.get("usage") or {}
    return {
        "id": _clean_id(result.get("id"), "msg_"),
        "type": "message", "role": "assistant",
        "model": result.get("model") or model,
        "content": content,
        "stop_reason": _anthropic_stop(choice.get("finish_reason")),
        "stop_sequence": None,
        "usage": {"input_tokens": usage.get("prompt_tokens") or 0,
                  "output_tokens": usage.get("completion_tokens") or 0},
    }


def responses_to_chat(body):
    """OpenAI Responses 请求 → Chat Completions 请求（纯函数）"""
    msgs = []
    if body.get("instructions"):
        msgs.append({"role": "system", "content": str(body["instructions"])})
    inp = body.get("input")
    if isinstance(inp, str):
        msgs.append({"role": "user", "content": inp})
    pending_calls = []

    def flush_calls():
        if pending_calls:
            msgs.append({"role": "assistant", "content": "",
                         "tool_calls": list(pending_calls)})
            del pending_calls[:]

    for item in inp or []:
        if not isinstance(item, dict):
            continue
        t = item.get("type")
        if t == "function_call":
            pending_calls.append({
                "id": item.get("call_id") or item.get("id") or "",
                "type": "function",
                "function": {"name": item.get("name") or "",
                             "arguments": item.get("arguments") or "{}"}})
            continue
        flush_calls()
        if t == "function_call_output":
            out = item.get("output")
            msgs.append({"role": "tool",
                         "tool_call_id": item.get("call_id") or "",
                         "content": out if isinstance(out, str)
                         else json.dumps(out or "", ensure_ascii=False)})
        elif t == "message" or (t is None and item.get("role")):
            role = item.get("role") or "user"
            c = item.get("content")
            if isinstance(c, str):
                msgs.append({"role": role, "content": c})
                continue
            parts = []
            for p in c or []:
                if not isinstance(p, dict):
                    continue
                pt = p.get("type")
                if pt in ("input_text", "output_text", "text"):
                    parts.append({"type": "text", "text": p.get("text") or ""})
                elif pt == "input_image":
                    parts.append({"type": "image_url",
                                  "image_url": {"url": p.get("image_url") or ""}})
            texts = [p["text"] for p in parts if p["type"] == "text"]
            if len(parts) == len(texts):
                msgs.append({"role": role, "content": "".join(texts)})
            else:
                msgs.append({"role": role, "content": parts})
        # reasoning 等其余条目：回放无意义，跳过
    flush_calls()
    out = {"model": body.get("model") or "", "messages": msgs}
    if body.get("max_output_tokens") is not None:
        out["max_tokens"] = body["max_output_tokens"]
    for k in ("temperature", "top_p"):
        if body.get(k) is not None:
            out[k] = body[k]
    tools = []
    for t in body.get("tools") or []:
        if isinstance(t, dict) and t.get("type") == "function" and t.get("name"):
            tools.append({"type": "function", "function": {
                "name": t["name"], "description": t.get("description") or "",
                "parameters": t.get("parameters") or {"type": "object"}}})
    if tools:
        out["tools"] = tools
    tc = body.get("tool_choice")
    if isinstance(tc, str):
        out["tool_choice"] = tc
    elif isinstance(tc, dict) and tc.get("type") == "function" and tc.get("name"):
        out["tool_choice"] = {"type": "function", "function": {"name": tc["name"]}}
    return out


def _responses_output_items(msg):
    items = []
    text = msg.get("content") or ""
    if text or not msg.get("tool_calls"):
        items.append({
            "id": _clean_id("", "msg_"), "type": "message", "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        items.append({
            "id": _clean_id("", "fc_"), "type": "function_call",
            "status": "completed", "call_id": tc.get("id") or "",
            "name": fn.get("name") or "", "arguments": fn.get("arguments") or ""})
    return items


def _responses_object(rid, model, status, output, usage):
    u = usage or {}
    return {
        "id": rid, "object": "response", "created_at": int(time.time()),
        "status": status, "model": model, "output": output,
        "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        "usage": {"input_tokens": u.get("prompt_tokens") or 0,
                  "output_tokens": u.get("completion_tokens") or 0,
                  "total_tokens": u.get("total_tokens")
                  or ((u.get("prompt_tokens") or 0)
                      + (u.get("completion_tokens") or 0))},
    }


def chat_to_responses(result, model):
    """聚合后的 Chat 响应 → Responses 响应对象（纯函数）"""
    choice = (result.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    return _responses_object(_clean_id(result.get("id"), "resp_"),
                             result.get("model") or model, "completed",
                             _responses_output_items(msg), result.get("usage"))


def _iter_upstream_chunks(resp):
    """迭代上游 SSE，逐个产出已解析的 chunk dict"""
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            yield json.loads(data)
        except json.JSONDecodeError:
            continue


def anthropic_sse(resp, model, sink):
    """上游 Chat SSE → Anthropic Messages SSE（生成器，产出 bytes）。

    sink 回填 {"usage":..., "finish":...} 供记账。块按首次出现顺序开/关：
    thinking → text → tool_use 依次独占，切换类型时先关旧块。
    """
    def ev(event, obj):
        return ("event: %s\ndata: %s\n\n"
                % (event, json.dumps(obj, ensure_ascii=False))).encode("utf-8")

    usage, finish, started = {}, None, False
    open_kind, block_index = None, -1
    tool_meta = {}

    def close_block():
        nonlocal open_kind
        if open_kind is None:
            return []
        open_kind = None
        return [ev("content_block_stop",
                   {"type": "content_block_stop", "index": block_index})]

    for chunk in _iter_upstream_chunks(resp):
        if not started:
            started = True
            yield ev("message_start", {"type": "message_start", "message": {
                "id": _clean_id(chunk.get("id"), "msg_"), "type": "message",
                "role": "assistant", "model": chunk.get("model") or model,
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0}}})
        if chunk.get("usage"):
            usage = chunk["usage"]
        for ch in chunk.get("choices") or []:
            delta = ch.get("delta") or {}
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
            rc = delta.get("reasoning_content")
            if rc:
                if open_kind != "thinking":
                    yield from close_block()
                    block_index += 1
                    open_kind = "thinking"
                    yield ev("content_block_start", {
                        "type": "content_block_start", "index": block_index,
                        "content_block": {"type": "thinking", "thinking": ""}})
                yield ev("content_block_delta", {
                    "type": "content_block_delta", "index": block_index,
                    "delta": {"type": "thinking_delta", "thinking": rc}})
            if delta.get("content"):
                if open_kind != "text":
                    yield from close_block()
                    block_index += 1
                    open_kind = "text"
                    yield ev("content_block_start", {
                        "type": "content_block_start", "index": block_index,
                        "content_block": {"type": "text", "text": ""}})
                yield ev("content_block_delta", {
                    "type": "content_block_delta", "index": block_index,
                    "delta": {"type": "text_delta", "text": delta["content"]}})
            for tc in delta.get("tool_calls") or []:
                ti = tc.get("index", 0)
                meta = tool_meta.setdefault(ti, {"id": "", "name": ""})
                if tc.get("id"):
                    meta["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    meta["name"] += fn["name"]
                if open_kind != ("tool", ti):
                    yield from close_block()
                    block_index += 1
                    open_kind = ("tool", ti)
                    yield ev("content_block_start", {
                        "type": "content_block_start", "index": block_index,
                        "content_block": {"type": "tool_use",
                                          "id": meta["id"] or ("toolu_%d" % ti),
                                          "name": meta["name"], "input": {}}})
                if fn.get("arguments"):
                    yield ev("content_block_delta", {
                        "type": "content_block_delta", "index": block_index,
                        "delta": {"type": "input_json_delta",
                                  "partial_json": fn["arguments"]}})
    if not started:
        yield ev("message_start", {"type": "message_start", "message": {
            "id": _clean_id("", "msg_"), "type": "message", "role": "assistant",
            "model": model, "content": [], "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}})
    yield from close_block()
    sink["usage"] = usage
    sink["finish"] = finish
    yield ev("message_delta", {"type": "message_delta", "delta": {
        "stop_reason": _anthropic_stop(finish), "stop_sequence": None},
        "usage": {"input_tokens": usage.get("prompt_tokens") or 0,
                  "output_tokens": usage.get("completion_tokens") or 0}})
    yield ev("message_stop", {"type": "message_stop"})


def responses_sse(resp, model, sink):
    """上游 Chat SSE → OpenAI Responses SSE（生成器，产出 bytes）"""
    seq = [0]

    def ev(event, obj):
        payload = {"type": event, "sequence_number": seq[0]}
        payload.update(obj)
        seq[0] += 1
        return ("event: %s\ndata: %s\n\n"
                % (event, json.dumps(payload, ensure_ascii=False))).encode("utf-8")

    rid = _clean_id("", "resp_")
    usage, finish = {}, None
    yield ev("response.created", {"response": _responses_object(
        rid, model, "in_progress", [], None)})
    yield ev("response.in_progress", {"response": _responses_object(
        rid, model, "in_progress", [], None)})

    out_index = -1
    text_item = None          # {"id", "parts_text"}
    tool_items = {}           # tool index -> {"id","call_id","name","args","out_index"}

    def close_text_item():
        nonlocal text_item
        if text_item is None:
            return []
        item = {"id": text_item["id"], "type": "message", "status": "completed",
                "role": "assistant", "content": [
                    {"type": "output_text", "text": text_item["text"],
                     "annotations": []}]}
        out = [ev("response.output_text.done", {
                    "item_id": text_item["id"], "output_index": text_item["out_index"],
                    "content_index": 0, "text": text_item["text"]}),
               ev("response.content_part.done", {
                    "item_id": text_item["id"], "output_index": text_item["out_index"],
                    "content_index": 0,
                    "part": {"type": "output_text", "text": text_item["text"],
                             "annotations": []}}),
               ev("response.output_item.done", {
                    "output_index": text_item["out_index"], "item": item})]
        text_item["final"] = item
        return out

    for chunk in _iter_upstream_chunks(resp):
        if chunk.get("usage"):
            usage = chunk["usage"]
        for ch in chunk.get("choices") or []:
            delta = ch.get("delta") or {}
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
            if delta.get("content"):
                if text_item is None:
                    out_index += 1
                    text_item = {"id": _clean_id("", "msg_"), "text": "",
                                 "out_index": out_index}
                    yield ev("response.output_item.added", {
                        "output_index": out_index, "item": {
                            "id": text_item["id"], "type": "message",
                            "status": "in_progress", "role": "assistant",
                            "content": []}})
                    yield ev("response.content_part.added", {
                        "item_id": text_item["id"], "output_index": out_index,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": "",
                                 "annotations": []}})
                text_item["text"] += delta["content"]
                yield ev("response.output_text.delta", {
                    "item_id": text_item["id"], "output_index": text_item["out_index"],
                    "content_index": 0, "delta": delta["content"]})
            for tc in delta.get("tool_calls") or []:
                ti = tc.get("index", 0)
                fn = tc.get("function") or {}
                slot = tool_items.get(ti)
                if slot is None:
                    out_index += 1
                    slot = {"id": _clean_id("", "fc_"),
                            "call_id": tc.get("id") or "",
                            "name": fn.get("name") or "", "args": "",
                            "out_index": out_index}
                    tool_items[ti] = slot
                    yield ev("response.output_item.added", {
                        "output_index": out_index, "item": {
                            "id": slot["id"], "type": "function_call",
                            "status": "in_progress", "call_id": slot["call_id"],
                            "name": slot["name"], "arguments": ""}})
                if tc.get("id"):
                    slot["call_id"] = tc["id"]
                if fn.get("name") and slot["name"] != fn["name"]:
                    # 首片创建 slot 时已写入完整名称；此处仅拼接后续分片的增量名称
                    slot["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]
                    yield ev("response.function_call_arguments.delta", {
                        "item_id": slot["id"], "output_index": slot["out_index"],
                        "delta": fn["arguments"]})
    final_items = []
    if text_item is not None:
        yield from close_text_item()
        final_items.append((text_item["out_index"], text_item["final"]))
    for ti in sorted(tool_items):
        slot = tool_items[ti]
        item = {"id": slot["id"], "type": "function_call", "status": "completed",
                "call_id": slot["call_id"], "name": slot["name"],
                "arguments": slot["args"]}
        yield ev("response.function_call_arguments.done", {
            "item_id": slot["id"], "output_index": slot["out_index"],
            "arguments": slot["args"]})
        yield ev("response.output_item.done", {
            "output_index": slot["out_index"], "item": item})
        final_items.append((slot["out_index"], item))
    final_items = [it for _i, it in sorted(final_items)]
    sink["usage"] = usage
    sink["finish"] = finish
    yield ev("response.completed", {"response": _responses_object(
        rid, model, "completed", final_items, usage)})


# P1 请求记账：JSONL 一调用一行，保留 30 天（借鉴 workbuddy2api 系列的审计日志）
LOG_DIR = os.path.join(HERE, "logs")
USAGE_RETENTION_DAYS = 30
_prune_state = {"last": ""}


def log_request(account, model, status, dur_ms, t_in=None, t_out=None, error=None):
    """每次代理调用追加一条记录：时间/账号/模型/状态码/耗时/token 数"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        rec = {"ts": datetime.now().strftime("%F %T"), "account": account or "",
               "model": model or "", "status": status, "duration_ms": int(dur_ms),
               "prompt_tokens": t_in, "completion_tokens": t_out,
               "error": (error or "")[:200]}
        with open(os.path.join(LOG_DIR, "requests-%s.jsonl" % datetime.now().strftime("%Y%m")),
                  "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _prune_old_logs()
    except Exception:
        pass  # 记账失败不影响主流程


def _prune_old_logs():
    """每天最多执行一次：删除超过保留期的月度日志文件"""
    today_key = datetime.now().strftime("%F")
    if _prune_state.get("last") == today_key:
        return
    _prune_state["last"] = today_key
    cutoff = time.time() - USAGE_RETENTION_DAYS * 86400
    for fn in os.listdir(LOG_DIR):
        p = os.path.join(LOG_DIR, fn)
        try:
            if fn.startswith("requests-") and fn.endswith(".jsonl") and os.path.getmtime(p) < cutoff:
                os.remove(p)
        except Exception:
            pass


def cmd_usage(args):
    """汇总请求日志：按 天/账号/模型 统计调用量与 token 数"""
    import collections, glob, datetime as _dt
    days = args.days
    since = (_dt.datetime.now() - _dt.timedelta(days=days)).strftime("%F")
    agg = collections.Counter()
    if not os.path.isdir(LOG_DIR):
        print("（暂无请求日志）")
        return
    for fp in sorted(glob.glob(os.path.join(LOG_DIR, "requests-*.jsonl"))):
        for line in open(fp, encoding="utf-8"):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("ts", "")[:10] < since:
                continue
            key = (r.get("ts", "")[:10], r.get("account", "?"), r.get("model", "?"))
            agg[key] += 1
            agg[(key, "tin")] += r.get("prompt_tokens") or 0
            agg[(key, "tout")] += r.get("completion_tokens") or 0
    if not agg:
        print("近 %d 天暂无请求记录" % days)
        return
    print("近 %d 天请求统计（日期 / 账号 / 模型：次数, prompt+completion tokens）" % days)
    cur_day = None
    total_req = total_in = total_out = 0
    for (day, acc, model) in sorted({k for k in agg if isinstance(k, tuple) and len(k) == 3}):
        if day != cur_day:
            cur_day = day
            print("── %s ──" % day)
        n = agg[(day, acc, model)]
        ti, to = agg[((day, acc, model), "tin")], agg[((day, acc, model), "tout")]
        total_req += n; total_in += ti; total_out += to
        print("  %-14s %-22s %4d 次  %8d + %8d tk" % (acc, model, n, ti, to))
    print("合计: %d 次, %d + %d tokens" % (total_req, total_in, total_out))


# ----------------------------------------------------------------------------
# HTTP 代理服务
# ----------------------------------------------------------------------------
class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    sessions = []          # 类属性：账号会话列表（serve 启动时构建）

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))

    def _json(self, code, obj, log_obj=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        rid = getattr(self, "_request_id", None)
        if not rid:
            rid = _uuid.uuid4().hex[:12]
            self._request_id = rid
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", rid)
        for k, v in (getattr(self, "_extra_headers", None) or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
        # P1 记账：所有 JSON 响应统一在此落账（流式成功在 _stream_response 落账）
        # log_obj：翻译端点的响应体形状已变（usage 键名不同），记账仍按
        # Chat 形态的原始聚合结果读 usage，传入 log_obj 时以它为准。
        src = log_obj if log_obj is not None else obj
        ctx = getattr(self, "_ctx", None)
        if ctx:
            err = ""
            if isinstance(src, dict) and isinstance(src.get("error"), dict):
                err = str(src["error"].get("message") or "")
            # 非流式响应由 aggregate_stream 聚合，usage 已随响应体返回，这里一并落账。
            # 此前未取 usage，导致 stream=false 的调用 token 恒为 null，用量统计偏低。
            u = src.get("usage") if isinstance(src, dict) else None
            u = u if isinstance(u, dict) else {}
            self._last_usage = u  # 二期第 1 批：供额度引擎 commit 记账
            log_request(ctx.get("account"), ctx.get("model"), code,
                        (time.time() - ctx["t0"]) * 1000,
                        t_in=u.get("prompt_tokens"),
                        t_out=u.get("completion_tokens"),
                        error=err)

    # ---- 路由 ----
    def do_GET(self):
        if not _require_auth(self):
            return
        # 客户端可能带查询串（DSH Go: GET /v1/models?limit=1000），路由只比较路径部分
        route_path = urllib.parse.urlsplit(self.path).path
        if route_path == "/health":
            # 批次4：独立健康状态（不再与 /v1/models 共用响应体）
            self._json(200, health_status())
            return
        if route_path == "/quota/snapshot":
            # 二期第 2 批：只读额度快照（引擎关闭也返回 200 + 空 cells）
            self._json(200, quota_snapshot_status())
            return
        if route_path == "/v1/models":
            models = []
            for m in sorted(MODEL_WHITELIST):
                vision = m in VISION_MODELS
                # 每个模型用各自的上下文窗口，hy4flash-free 与旗舰两档不同
                ctx_len = MODEL_CONTEXT_WINDOW_BY.get(m, MODEL_CONTEXT_WINDOW)
                ctx_opts = MODEL_CONTEXT_LENGTHS_BY.get(m, MODEL_CONTEXT_LENGTHS)
                models.append({
                    "id": m,
                    "object": "model",
                    "owned_by": "workbuddy",
                    # 两种常见能力描述同时给出，兼容不同客户端
                    "capabilities": {"vision": vision, "tool_calls": True, "streaming": True},
                    "architecture": {
                        "input_modalities": ["text", "image"] if vision else ["text"],
                        "output_modalities": ["text"],
                    },
                    # 上下文窗口元数据：缺省会让客户端退回自己的兜底值（常见 1000k）
                    "context_length": ctx_len,
                    "context_window_options": ctx_opts,
                    "max_input_tokens": ctx_len,
                    "max_output_tokens": MODEL_MAX_OUTPUT.get(m, 65536),
                })
            self._json(200, {"object": "list", "data": models,
                             "pinned": get_pinned(),
                             "accounts": self._pool_status()})
            return
        self._json(404, {"error": {"message": "not found"}})

    def _pool_status(self):
        td = today()
        pinned = get_pinned()
        pin_name = resolve_name(pinned, [s.name for s in self.sessions]) if pinned else None
        out = []
        for s in self.sessions:
            acc = s.current() or {}
            out.append({
                "name": s.name,
                "priority": acc.get("priority", 100),
                "exhausted_today": acc.get("exhausted_date") == td,
                "disabled": bool(acc.get("disabled")),
                "credits": acc.get("last_credits"),
                "pinned": bool(pin_name) and s.name == pin_name,
            })
        return out

    def _client_wants_stream(self):
        # 客户端请求体里的 stream 字段在转发前被覆盖，这里还原客户端原始意图
        return getattr(self, "_client_stream", False)

    def _err(self, code, message, etype=None, hint=None):
        """按当前端点协议形状回错误（A 包）：chat/responses 用 OpenAI 形态，
        messages 用 Anthropic 形态 {type:error,error:{type,message}}。
        hint 为可行动诊断提示，只作附加字段，不改变状态码与 error.message。"""
        if getattr(self, "_fmt", "chat") == "messages":
            obj = {"type": "error", "error": {
                "type": etype or "api_error", "message": message}}
        else:
            obj = {"error": {"message": message}}
            if etype:
                obj["error"]["type"] = etype
        if hint:
            obj["gateway_hint"] = hint
        self._json(code, obj)

    def _stream_response_translated(self, resp, fmt):
        """翻译端点的流式回写：边翻译边下发，结束时按上游 usage 落账。"""
        rid = getattr(self, "_request_id", None) or _uuid.uuid4().hex[:12]
        self._request_id = rid
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Request-Id", rid)
        account = (getattr(self, "_ctx", None) or {}).get("account") or ""
        self.send_header("X-Rotator-Account", urllib.parse.quote(account))
        self.end_headers()
        sink = {}
        gen = (anthropic_sse if fmt == "messages" else responses_sse)(
            resp, (self._ctx or {}).get("model") or "", sink)
        try:
            for data in gen:
                self.wfile.write(data)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            ctx = getattr(self, "_ctx", None)
            if ctx:
                u = sink.get("usage") or {}
                self._last_usage = u  # 二期第 1 批：供额度引擎 commit 记账
                log_request(ctx.get("account"), ctx.get("model"), 200,
                            (time.time() - ctx["t0"]) * 1000,
                            t_in=u.get("prompt_tokens"),
                            t_out=u.get("completion_tokens"))

    def _stream_response(self, resp):
        rid = getattr(self, "_request_id", None) or _uuid.uuid4().hex[:12]
        self._request_id = rid
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Request-Id", rid)
        # HTTP 头仅支持 ASCII：中文名 URL 编码后放入。
        # 账号名取本次请求自己的记账上下文（_ctx），不用类级共享状态——
        # 并发请求下共享 state 会让响应头串到别的请求的账号上。
        account = (getattr(self, "_ctx", None) or {}).get("account") or ""
        self.send_header("X-Rotator-Account", urllib.parse.quote(account))
        self.end_headers()
        usage = None
        try:
            for raw in resp:
                self.wfile.write(raw)
                self.wfile.flush()
                # P1 记账：从 SSE 数据帧里抓最终 usage（上游在收尾帧返回）
                if usage is None and b'"usage"' in raw:
                    try:
                        for seg in raw.split(b"data:"):
                            seg = seg.strip()
                            if not seg or seg == b"[DONE]":
                                continue
                            chunk = json.loads(seg)
                            if chunk.get("usage"):
                                usage = chunk["usage"]
                    except Exception:
                        pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            ctx = getattr(self, "_ctx", None)
            if ctx:
                u = usage or {}
                self._last_usage = u  # 二期第 1 批：供额度引擎 commit 记账
                log_request(ctx.get("account"), ctx.get("model"), 200,
                            (time.time() - ctx["t0"]) * 1000,
                            t_in=u.get("prompt_tokens"),
                            t_out=u.get("completion_tokens"))


# 为还原客户端原始 stream 意图，重写读取逻辑（do_POST 在下方统一挂载）


def do_POST_wrapper(self):
    if not _require_auth(self):
        return
    self._path = (self.path or "").split("?")[0]
    try:
        length = int(self.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length > MAX_PAYLOAD_BYTES:
        # 先排空有限字节再回 413，避免 net/http 直接关连接让客户端看到 connection reset
        remain = min(length, 1024 * 1024)
        try:
            while remain > 0:
                chunk = self.rfile.read(min(remain, 65536))
                if not chunk:
                    break
                remain -= len(chunk)
        except Exception:
            pass
        fmt = _POST_ROUTES.get(self._path)
        if fmt == "messages":
            self._json(413, {"type": "error", "error": {
                "type": "api_error", "message": "payload_too_large"}})
        else:
            self._json(413, {"error": {"message": "payload_too_large",
                                       "type": "payload_too_large"}})
        return
    try:
        raw = self.rfile.read(length) if length else b"{}"
        obj = json.loads(raw)
        self._client_stream = bool(obj.get("stream"))
        # 把已读的数据塞回处理函数（用缓存 body 重放）
        self._raw_body = raw
    except Exception:
        self._client_stream = False
        self._raw_body = b"{}"
    _patched(self)


# POST 路由（A 包）：三种协议入口，翻译后统一进 _handle 主链
_POST_ROUTES = {
    "/v1/chat/completions": "chat",
    "/v1/messages": "messages",
    "/v1/responses": "responses",
}


def _patched(self):
    """用缓存的请求体重走主逻辑（避免 rfile 已被消费）"""
    try:
        req_body = json.loads(self._raw_body or b"{}")
    except Exception:
        self._json(400, {"error": {"message": "invalid JSON body"}})
        return
    fmt = _POST_ROUTES.get(getattr(self, "_path", "/v1/chat/completions"))
    if fmt is None:
        self._json(404, {"error": {"message": "not found"}})
        return
    self._fmt = fmt
    if fmt == "messages":
        req_body = anthropic_to_chat(req_body)
    elif fmt == "responses":
        req_body = responses_to_chat(req_body)
    ProxyHandler._handle(self, req_body)


def _handle(self, req_body):
    _sync_sessions()   # 面板新授权/删除账号后立即生效，不必重启容器
    # 11140 连坐保护：同 15 分钟窗内 ≥2 个不同账号被上游限制时全池暂停派发，
    # 防止一个请求顺着轮转把整池账号逐个送进风控。
    hold = restriction_hold_remaining()
    if hold > 0:
        self._extra_headers = {"Retry-After": str(max(1, int(hold)))}
        self._err(503, "上游风控连坐保护：全池暂停派发，%ds 后自动恢复" % int(hold),
                  "account_restricted_hold")
        return
    model = (req_body.get("model") or "").strip()
    model_l = model.lower()
    # A 包模型路由：Claude/Codex 档位名先改写到上游模型，再走别名归一。
    routed = route_model(model_l)
    if routed:
        model_l = routed.lower()
    # 先归一别名：白名单判定必须在归一之后，否则 hy4flash 这类
    # 带连字符的别名会在归一前就被 400 拒掉，别名表形同虚设。
    model_norm = MODEL_ALIAS.get(model_l, model_l)
    # P1 记账上下文：本次请求的模型与计时起点
    self._ctx = {"model": model_norm, "t0": time.time(), "account": None}
    self._last_usage = None  # 请求级 usage，供额度引擎 commit 记账（防复用残留）
    if MODEL_WHITELIST and model_norm not in MODEL_WHITELIST:
        self._err(400, "model '%s' 不在白名单（仅支持: %s）"
                  % (model, ", ".join(sorted(MODEL_WHITELIST))),
                  "invalid_request_error")
        return
    # 标准化为官方模型 ID（官方大小写敏感）
    req_body["model"] = model_norm
    req_body["stream"] = True
    payload = json.dumps(req_body).encode("utf-8")
    want_stream = bool(getattr(self, "_client_stream", False))

    # 稳定性增量（项2）：提取粘性键，查粘性记录账号（三级键皆无则 None，退化现行选号）
    sticky_key = _extract_sticky_key(self, req_body)
    sticky_account = _get_sticky_account(sticky_key)

    tried = []
    cur_reserved = None  # 当前占用账号，try/finally 兜底释放（修正①）
    cur_quota_res = None  # 引擎预占凭证，与 _inuse 占用同生同死
    quota_committed = False
    quota_state = {"skip_reasons": {}}  # 跨切换轮次累计，用于 503 分类
    zero_output_seen = False
    zero_output_retries = 0
    max_switch = min(len(self.sessions), MAX_SWITCH_RETRY)
    try:
        for _ in range(max_switch):
            # 切换账号前先释放上一个占用（双预占成对释放）
            if cur_reserved:
                release_reservation(cur_reserved)
                cur_reserved = None
            if cur_quota_res is not None:
                _quota_release(cur_quota_res)
                cur_quota_res = None
            session = pick_and_reserve(self.sessions, self._ctx["model"],
                                       exclude=tried, sticky=sticky_account,
                                       quota_state=quota_state)
            if session is None:
                if zero_output_seen:
                    self._err(502, "上游返回零输出（finish_reason=length 且正文/思考/工具全空）",
                              "zero_output_length",
                              hint="缩短输入或调大 max_tokens；这是请求形态问题，账号未被冷却。")
                    return
                if quota_state.get("all_threshold"):
                    self._err(
                        503,
                        "所有账号对该模型均已达到安全阈值（已尝试: %s）。"
                        "为保护剩余额度主动停手，并非真实耗尽。"
                        % (", ".join(tried) or "无可用账号"),
                        "quota_threshold_exhausted")
                else:
                    self._err(503, "所有账号今日额度已耗尽（已尝试: %s）。明日自动恢复，或执行 reset。"
                              % (", ".join(tried) or "无可用账号"),
                              "all_accounts_exhausted")
                return
            cur_reserved = session.name
            cur_quota_res = getattr(session, "_quota_reservation", None)
            # 粘性记录回写：账号变化时写；pin 命中的服务不刷新（二期第 1 批）
            pinned_now = get_pinned()
            pin_name = (resolve_name(pinned_now, [s.name for s in self.sessions])
                        if pinned_now else None)
            if (sticky_key and sticky_account != session.name
                    and pin_name != session.name):
                _save_sticky(sticky_key, session.name)
                if quota_state.get("switched_from"):
                    sys.stderr.write("[rotator] 额度阈值切号 %s → %s，粘性绑定已刷新\n"
                                     % (quota_state["switched_from"], session.name))
                sticky_account = session.name
            tried.append(session.name)
            self._ctx["account"] = session.name
            try:
                at = session.get_access_token()
            except TokenAuthError as e:
                # 升级批1：令牌确已失效不再整日标记「额度耗尽」（那是错误语义，
                # 且会把可救账号从巡检视野里藏起来）；仅本次跳过该账号，
                # 是否停用由 refresh_guard 的 session_dead 计数阈值裁决。
                sys.stderr.write("⚠️ %s，跳过该账号\n" % e)
                continue
            except TokenNetworkError as e:
                # B4: 网络抖动只跳过本次请求，不把健康账号下线一整天。
                # 该账号名已在选号时记入 tried 并经 exclude 传回选号器，
                # 本次请求内不会再撞它（避免单账号池对着超时接口连撞数次才返回）。
                # 项2: 网络类失败计入熔断计数（修正②）。
                sys.stderr.write("⚠️ %s，本次跳过（不标记耗尽）\n" % e)
                _record_circuit_fail(session.name, self._ctx["model"])
                continue
            except RuntimeError as e:
                sys.stderr.write("⚠️ %s，跳过该账号\n" % e)
                mark_exhausted(session.name)
                continue
            try:
                resp = _forward_with_auth_retry(session, at, payload)
            except urllib.error.HTTPError as e:
                if getattr(e, "_wb_reauth_failed", False) and e.code in (401, 403):
                    # 强刷后仍被上游拒绝：说明该账号令牌确已不可用，换下一账号
                    sys.stderr.write("⚠️ %s 强刷后仍被上游 %s，跳过该账号\n"
                                     % (session.name, e.code))
                    _record_circuit_fail(session.name, self._ctx["model"])
                    continue
                err_text = ""
                try:
                    err_text = e.read().decode("utf-8", "replace")
                except Exception:
                    pass
                # 升级批2（P1）：统一请求路径错误分类（与 refresh_guard 共表）。
                # request 级（11128 通道/6021 渠道满/参数错）：直接回调用方，
                # 不罚号（不记 exhausted、不计数、不冷却）、不换号轮转。
                err_code = extract_error_code(err_text)
                cat, kind, hint = _rg().classify_request_error(
                    code=err_code, http_code=e.code, body_text=err_text,
                    account=session.name)
                if cat == "request":
                    sys.stderr.write(
                        "[rotator] 请求级错误 %s/%s code=%s http=%s kind=%s：不罚号、不换号\n"
                        % (session.name, self._ctx["model"], err_code, e.code, kind))
                    self._err(e.code, err_text[:500] or ("HTTP %s" % e.code), hint=hint)
                    return
                if cat == "account" and kind == "account_restricted":
                    hold = record_restriction(session.name)
                    sys.stderr.write(
                        "🛑 %s 命中上游 11140 风控，就地停手不换号（全池暂停剩余 %ds）\n"
                        % (session.name, int(hold)))
                    self._err(e.code, err_text[:500] or ("HTTP %s" % e.code),
                              hint=hint)
                    return
                if cat == "account" and kind == "limit_reset":
                    # 6004：冷却对齐上游重置墙钟 + 小幅抖动，落盘跨进程可见；
                    # 不改 quota 统计与 observe 口径。
                    rg = _rg()
                    reset_epoch = rg.parse_reset_wall_epoch(err_text)
                    until = ((reset_epoch + rg.COOLDOWN_JITTER_SECONDS) if reset_epoch
                             else (time.time() + SOFT_COOLDOWN_SECONDS))
                    mark_model(session.name, self._ctx["model"], "reset",
                               cooldown_until=until, reset_at=reset_epoch or 0)
                    sys.stderr.write(
                        "⏳ %s/%s 命中 6004 限额，冷却至 %s（上游重置=%s，抖动=%ds）\n"
                        % (session.name, self._ctx["model"],
                           datetime.fromtimestamp(until).strftime("%F %T"),
                           "有" if reset_epoch else "无", rg.COOLDOWN_JITTER_SECONDS))
                    self._err(e.code, err_text[:500] or ("HTTP %s" % e.code), hint=hint)
                    return
                # 二期第 1 批：429/402 只观测落盘，不启用引擎自带冷却/耗尽
                # （现行 mark_model 的 600s soft + exhausted_date 是唯一状态通道）
                if e.code in EXHAUST_HTTP_CODES:
                    _quota_record_upstream(
                        session.name, self._ctx["model"], e.code,
                        getattr(e, "headers", None), err_text)
                if is_exhausted_response(e.code, err_text):
                    cur = session.current() or {}
                    if e.code == 429:
                        # P2 限流：只对（账号×模型）软冷却，本次请求切下一账号
                        # 项2: 429 已走 soft 冷却，不计入熔断计数（避免双重处罚）
                        mark_model(session.name, self._ctx["model"], "soft")
                        sys.stderr.write("⏳ %s/%s 限流，软冷却 %ds，切下一账号\n"
                                         % (session.name, self._ctx["model"], SOFT_COOLDOWN_SECONDS))
                        continue
                    # 402/额度类错误：区分账号级（积分耗尽）与模型级（模型日额度耗尽）
                    ok_c, credits, _ = query_credits(cur.get("refresh_token", ""), account=session.name)
                    if ok_c and credits is not None and credits <= 0:
                        mark_exhausted(session.name)
                        sys.stderr.write("🔁 %s 可用积分耗尽（余额0确认），整号切换\n" % session.name)
                        continue
                    if ok_c and credits is not None:
                        # 积分充足 → 是模型级日额度问题：仅标记该模型，不误伤同号其它模型
                        mark_model(session.name, self._ctx["model"], "hard")
                        sys.stderr.write("🔁 %s/%s 模型当日额度耗尽（积分尚余 %s），仅切该模型\n"
                                         % (session.name, self._ctx["model"], credits))
                        continue
                    sys.stderr.write("⚠️ %s 返回 %s 但余额查询失败，保守返回错误\n" % (session.name, e.code))
                elif e.code >= 500:
                    # 项2: 5xx（非额度类）计入熔断计数
                    _record_circuit_fail(session.name, self._ctx["model"])
                self._err(e.code, err_text[:500] or ("HTTP %s" % e.code))
                return
            except TokenAuthError as e:
                # 401/403 强刷时令牌刷新被拒：跳过该账号（判罚交给 refresh_guard）
                sys.stderr.write("⚠️ %s，跳过该账号\n" % e)
                continue
            except TokenNetworkError as e:
                # 401/403 强刷时网络失败：只跳过本次
                sys.stderr.write("⚠️ %s，本次跳过（不标记耗尽）\n" % e)
                _record_circuit_fail(session.name, self._ctx["model"])
                continue
            except Exception as e:
                # 网络层瞬断（如大请求体 TLS EOF）：未向客户端输出任何内容，安全重试下一账号
                # 项2: 网络类失败计入熔断计数（修正②）
                sys.stderr.write("⚠️ %s 网络错误: %s，自动重试下一账号\n" % (session.name, str(e)[:120]))
                self._last_net_err = str(e)[:200]
                _record_circuit_fail(session.name, self._ctx["model"])
                continue

            fmt = getattr(self, "_fmt", "chat")
            if want_stream:
                if fmt == "chat":
                    self._stream_response(resp)
                else:
                    self._stream_response_translated(resp, fmt)
            else:
                try:
                    result = aggregate_stream(resp)
                except Exception as e:
                    self._err(502, "读取上游响应失败: %s" % str(e)[:150])
                    return
                # 零输出守卫：上游 200 + finish_reason=length + 正文/思考/工具全空。
                # 此前被当成成功回空回复；现在换号重发一次，不罚账号也不冷却。
                if is_zero_output(result):
                    zero_output_seen = True
                    self._last_usage = None
                    if zero_output_retries < 1:
                        zero_output_retries += 1
                        sys.stderr.write("⚠️ %s/%s 零输出（length 且内容全空），换号重发一次，不罚账号\n"
                                         % (session.name, self._ctx["model"]))
                        continue
                    self._err(502, "上游返回零输出（finish_reason=length 且正文/思考/工具全空）",
                              "zero_output_length",
                              hint="缩短输入或调大 max_tokens；这是请求形态问题，账号未被冷却。")
                    return
                if fmt == "messages":
                    self._json(200, chat_to_anthropic(result, self._ctx["model"]),
                               log_obj=result)
                elif fmt == "responses":
                    self._json(200, chat_to_responses(result, self._ctx["model"]),
                               log_obj=result)
                else:
                    result["rotator"] = {"account": session.name}
                    self._json(200, result)
            # 二期第 1 批：成功请求把用量落进引擎账本（usage 取不到按 0 计并标注）
            u = getattr(self, "_last_usage", None)
            if not isinstance(u, dict) or not u:
                sys.stderr.write("[rotator] 本次响应未取到 usage，额度记账按 0 token: %s/%s\n"
                                 % (session.name, self._ctx["model"]))
            pt, ct = _extract_usage_tokens(u)
            if cur_quota_res is not None:
                _quota_commit(cur_quota_res, pt, ct)
                quota_committed = True
            # 项2: 成功则清零该账号/模型熔断记录（试探成功恢复）
            _record_circuit_success(session.name, self._ctx["model"])
            return
    finally:
        # 修正①: 任何退出路径（成功/失败/异常/切换/耗尽）都兜底释放占用，不漏放 _inuse 计数
        if cur_reserved:
            release_reservation(cur_reserved)
        # 双预占同生同死：未 commit 的引擎预占一律释放
        if cur_quota_res is not None and not quota_committed:
            _quota_release(cur_quota_res)

    self._err(503, "连续切换 %d 个账号仍失败（已尝试: %s%s）" % (
        max_switch, ", ".join(tried),
        ("；最后网络错误: " + self._last_net_err)
        if getattr(self, "_last_net_err", None) else ""),
        "switch_limit_reached")


ProxyHandler._handle = _handle
ProxyHandler.do_POST = do_POST_wrapper


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def cmd_serve(args):
    accounts = load_accounts()
    if not accounts:
        # 容器化部署时允许空池启动：健康检查仍可用，业务请求返回 503，
        # 导入账号后重启容器即可生效，避免 restart: always 陷入崩溃重启循环。
        print("⚠️ 账号池为空：服务已启动，业务请求将返回 503；导入账号后重启生效")
        accounts = []
    accounts.sort(key=lambda a: a.get("priority", 100))
    save_accounts(accounts)
    ProxyHandler.sessions = [AccountSession(a["name"]) for a in accounts]
    # 二期第 1 批：启动时幂等建表并种免费模型规则；WB_QUOTA_ENABLED=0 时完全不触碰 DB
    if _quota_enabled():
        get_quota_engine()

    server = ThreadingHTTPServer((args.host, args.port), ProxyHandler)
    print("🚀 WorkBuddy 账号轮换代理已启动")
    print("   端点: http://%s:%d/v1/chat/completions" % (args.host, args.port))
    print("   模型: %s" % ", ".join(sorted(MODEL_WHITELIST)))
    print("   账号池(%d): %s" % (len(accounts),
          " → ".join(a["name"] + ("⭐" if a.get("priority", 100) == 1 else "") for a in accounts)))
    print("   切换策略: 额度耗尽自动切下一账号，跨日自动恢复")
    print("   额度引擎: %s mode=%s（WB_QUOTA_ENABLED=0 为回滚旁路）"
          % ("on" if get_quota_engine() else "off", _quota_mode()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


def cmd_add(args):
    rt = (args.rt or "").strip()
    if not (len(rt) >= 200 and rt.count(".") == 2):
        print("❌ 内容不像有效的 refresh token（较长 base64 串，含两个点号）")
        sys.exit(1)
    with _lock, _accounts_file_lock():
        accounts = load_accounts()
        if any(a.get("name") == args.name for a in accounts):
            print("❌ 账号名已存在: %s" % args.name)
            sys.exit(1)
        # 新账号先验证可用性
        ok, at, new_rt, msg = refresh_access_token(rt)
        if not ok:
            print("❌ 令牌验证失败: %s" % msg)
            sys.exit(1)
        if new_rt:
            rt = new_rt  # 用轮换后的新令牌入库
        entry = {"name": args.name, "refresh_token": rt,
                 "priority": args.priority, "exhausted_date": ""}
        accounts.append(entry)
        accounts.sort(key=lambda a: a.get("priority", 100))
        save_accounts(accounts)
    print("✅ 账号已添加: %s (priority=%s) 令牌验证通过" % (args.name, args.priority))


def cmd_list(args):
    td = today()
    accounts = load_accounts()
    if not accounts:
        print("（账号池为空）")
        return
    print(f"{'优先级':<7}{'名称':<14}{'今日状态':<12}{'可用积分':<10}{'令牌'}")
    for a in accounts:
        st = "⛔ 已耗尽" if a.get("exhausted_date") == td else \
             ("🚫 已禁用" if a.get("disabled") else "✅ 可用")
        print(f"{a.get('priority', 100):<7}{a.get('name', ''):<14}{st:<12}"
              f"{str(a.get('last_credits', '?')):<10}{mask(a.get('refresh_token'))}")


def cmd_remove(args):
    with _lock, _accounts_file_lock():
        accounts = load_accounts()
        new_list = [a for a in accounts if a.get("name") != args.name]
        if len(new_list) == len(accounts):
            print("❌ 未找到账号: %s" % args.name)
            sys.exit(1)
        save_accounts(new_list)
    print("✅ 已移除: %s" % args.name)


def cmd_reset(args):
    with _lock, _accounts_file_lock():
        accounts = load_accounts()
        n = 0
        for a in accounts:
            if args.name and a.get("name") != args.name:
                continue
            if a.get("exhausted_date"):
                a["exhausted_date"] = ""
                n += 1
        save_accounts(accounts)
    print("✅ 已重置 %d 个账号的今日耗尽标记" % n)


def cmd_check(args):
    accounts = load_accounts()
    td = today()
    for a in accounts:
        if a.get("exhausted_date") == td and not args.force:
            print(f"⏭️ {a.get('name')}: 今日已标记耗尽（--force 可强制查询）")
            continue
        ok, total, new_rt = query_credits(a.get("refresh_token"), account=a.get("name"))
        if new_rt:
            persist_rotation(a, new_rt)
        if ok:
            # 更新余额缓存（整段读-改-写持有跨进程文件锁，防与服务进程互相覆盖）
            with _lock, _accounts_file_lock():
                accs = load_accounts()
                for x in accs:
                    if x.get("name") == a.get("name"):
                        x["last_credits"] = total
                        if total is not None and total > 0 and x.get("exhausted_date") == td:
                            x["exhausted_date"] = ""  # 余额恢复则解除标记
                        break
                save_accounts(accs)
            state = "✅" if (total or 0) > 0 else "⛔ 耗尽"
            print(f"{state} {a.get('name')}: 可用积分 {total}")
            if total is not None and total <= 0:
                mark_exhausted(a.get("name"))
        else:
            print(f"❌ {a.get('name')}: 查询失败")


def main():
    parser = argparse.ArgumentParser(description="WorkBuddy 本机多账号自动轮换代理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="启动代理服务")
    p.add_argument("--port", type=int, default=8310)
    p.add_argument("--host", default="127.0.0.1",
                   help="监听地址（NAS 部署用 0.0.0.0 供局域网访问）")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("add", help="添加账号")
    p.add_argument("--name", required=True)
    p.add_argument("--rt", required=True, help="refresh token（长效令牌）")
    p.add_argument("--priority", type=int, default=100, help="数字越小越先用")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("list", help="查看账号池状态")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("remove", help="移除账号")
    p.add_argument("--name", required=True)
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("reset", help="重置今日耗尽标记")
    p.add_argument("--name", default=None)
    p.set_defaults(func=cmd_reset)

    p = sub.add_parser("check", help="立即查询所有账号积分余额")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("usage", help="查看近 N 天请求用量统计（默认 7 天）")
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(func=cmd_usage)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
