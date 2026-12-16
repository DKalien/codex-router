import os
import atexit
import threading
import requests
import json as _json
import math as _math
import pathlib as _pl
from datetime import datetime as _datetime, timezone
from usage_url import UsageUrlError, usage_endpoint

# 确保打包后 requests 也能找到 CA 证书
if "SSL_CERT_FILE" not in os.environ:
    try:
        import certifi
        os.environ["SSL_CERT_FILE"] = certifi.where()
    except Exception:
        pass

MIMO_REGIONS = ("cn", "sgp", "ams")


def parse_mimo_utc(value: str) -> _datetime:
    """Parse the Token Plan billing period as UTC, regardless of local timezone."""
    if not isinstance(value, str) or len(value) != 19:
        raise ValueError("无效的 UTC 账期时间")
    return _datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def fetch_mimo_quota(api_key: str, region: str) -> dict:
    """Read the personal Token Plan quota from the selected official region."""
    if region not in MIMO_REGIONS:
        return {"ok": False, "data": None, "error": "不支持的 MiMo Token Plan 区域"}
    if not isinstance(api_key, str) or not api_key.startswith("tp-") or len(api_key) <= 3:
        return {"ok": False, "data": None, "error": "请配置 Token Plan 专属 MIMO_API_KEY（tp- 开头）"}

    url = f"https://token-plan-{region}.xiaomimimo.com/v1/platform/token_plan"
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(url, headers={"api-key": api_key}, timeout=10,
                             allow_redirects=False) as response:
                if response.status_code != 200:
                    status = response.status_code
                    reason = {
                        401: "认证失败，请核对专属 Key 和区域",
                        403: "访问被拒绝",
                        429: "请求超限",
                        503: "服务暂不可用",
                    }.get(status, "未跟随重定向" if 300 <= status < 400 else "额度查询失败")
                    return {"ok": False, "data": None, "error": f"HTTP {status} · {reason}"}
                data = response.json()
        if not isinstance(data, dict) or data.get("object") != "token_plan":
            raise ValueError
        code, period, quota = data["plan_code"], data["period"], data["quota"]
        if not isinstance(code, str) or not code.strip():
            raise ValueError
        if parse_mimo_utc(period["start_at"]) >= parse_mimo_utc(period["end_at"]):
            raise ValueError
        credits = {name: quota[name] for name in ("used_credits", "total_credits", "remaining_credits")}
        if any(type(value) is not int or value < 0 for value in credits.values()):
            raise ValueError
        auto_renew = data.get("auto_renew")
        return {"ok": True, "error": None, "data": {
            "object": "token_plan", "plan_code": code,
            "period": {"start_at": period["start_at"], "end_at": period["end_at"]},
            "quota": credits,
            "auto_renew": auto_renew if isinstance(auto_renew, bool) else None,
        }}
    except requests.exceptions.Timeout:
        reason = "MiMo 额度查询超时"
    except requests.exceptions.ConnectionError:
        reason = "MiMo 额度服务连接失败"
    except (KeyError, TypeError, ValueError):
        reason = "MiMo 返回的 Token Plan 额度或 UTC 账期无效"
    except requests.exceptions.RequestException:
        reason = "MiMo 额度请求失败"
    return {"ok": False, "data": None, "error": reason}


DEFAULT_THIRD_PARTY_BASE_URL = "https://codex.wlbclub.com"


def _third_party_usage_url(base_url: str, label: str = "WLB") -> str:
    """Build the validated usage endpoint without duplicating a /v1 path.

    与 SuperGPT 共享 ``usage_url`` 的安全规则：默认仅 HTTPS、禁止 URL 内嵌
    登录凭据/查询参数/片段，失败抛 ``UsageUrlError``（消息不含输入原文）。
    """
    return usage_endpoint(
        base_url, default_base=DEFAULT_THIRD_PARTY_BASE_URL, label=label
    )


def parse_third_party_usage(data, window: str = "7d") -> dict:
    """Parse third-party usage API response."""
    empty = {
        "is_valid": False, "window": window, "used": 0, "limit": 0,
        "remaining": 0, "used_percent": 0, "remaining_percent": 0,
        "total_percent": 100, "unit": "%", "has_rate_limit": False,
        "reset_at": None,
    }
    if not isinstance(data, dict):
        return dict(empty)

    source = data
    rate_limits = source.get("rate_limits")
    if not isinstance(rate_limits, list) and isinstance(data.get("data"), dict):
        source = data["data"]
        rate_limits = source.get("rate_limits")
    if not isinstance(rate_limits, list):
        return dict(empty)

    entry = None
    for item in rate_limits:
        if isinstance(item, dict) and item.get("window") == window:
            entry = item
            break

    if entry is None:
        return dict(empty)

    try:
        limit_val = float(entry.get("limit", 0) or 0)
    except (ValueError, TypeError):
        limit_val = 0.0
    try:
        used_val = float(entry.get("used", 0) or 0)
    except (ValueError, TypeError):
        used_val = 0.0

    remaining_raw = entry.get("remaining")
    try:
        remaining_val = float(remaining_raw) if remaining_raw is not None else max(0.0, limit_val - used_val)
    except (ValueError, TypeError):
        remaining_val = max(0.0, limit_val - used_val)

    remaining_pct = (remaining_val / limit_val * 100) if limit_val > 0 else 0
    used_pct = (used_val / limit_val * 100) if limit_val > 0 else 0

    # The CC Switch extractor reads validity from the response root, not the
    # selected rate-limit entry. Keep the nullish fallback semantics of `??`.
    is_valid = data.get("isValid")
    if is_valid is None:
        is_valid = data.get("status") == "active"
        if "isValid" not in data and "status" not in data and source is not data:
            is_valid = source.get("status") == "active"

    reset_after = entry.get("reset_after_seconds")
    if reset_after is None:
        reset_after = entry.get("reset_after")

    parsed = {
        "is_valid": bool(is_valid),
        "window": window,
        "used": used_val,
        "limit": limit_val,
        "total": 100.0,
        "remaining": remaining_val,
        "used_percent": round(used_pct, 2),
        "remaining_percent": round(remaining_pct, 2),
        "total_percent": 100,
        "unit": "%",
        "has_rate_limit": True,
        "reset_at": entry.get("reset_at") or entry.get("resets_at"),
        "reset_after_seconds": reset_after,
    }
    # 原界面的缺省值仅供显示，不将缺失、非法的用量作为对账零点。
    raw_used = entry.get("used")
    if raw_used is None and remaining_raw is not None and not isinstance(remaining_raw, bool):
        try:
            raw_used = limit_val - float(remaining_raw)
            parsed["measured_used"] = raw_used
        except (ValueError, TypeError, OverflowError):
            pass
    try:
        if ((not is_valid and ("isValid" in data or "status" in data or "status" in source))
                or isinstance(raw_used, bool) or isinstance(entry.get("limit"), bool)
                or not _math.isfinite(float(raw_used))):
            parsed["invalid_measurement"] = True
    except (ValueError, TypeError, OverflowError):
        parsed["invalid_measurement"] = True
    if window == "7d":
        # Keep the established weekly fields flat while exposing the daily
        # window from the same response.  A missing 1d entry is valid data.
        daily = parse_third_party_usage(data, "1d")
        if daily["has_rate_limit"] and limit_val > 0:
            effective_remaining = max(0.0, min(daily["remaining"], remaining_val))
            effective_limit = daily["used"] + effective_remaining
            if effective_limit > 0:
                daily["used_percent"] = round(daily["used"] / effective_limit * 100, 2)
                daily["remaining_percent"] = round(effective_remaining / effective_limit * 100, 2)
        parsed["daily"] = daily
    return parsed


def fetch_third_party_usage(base_url: str, api_key: str, window: str = "7d") -> dict:
    """Fetch third-party usage from external API.

    GET the normalized base_url/v1/usage endpoint with Authorization: Bearer apiKey.
    Returns: ok, data, error, url
    """
    try:
        url = _third_party_usage_url(base_url)
    except UsageUrlError as exc:
        return {"ok": False, "data": None, "error": str(exc), "url": ""}

    if not str(api_key or "").strip():
        return {"ok": False, "data": None, "error": "API Key 不能为空", "url": url}

    resp = None
    try:
        with requests.Session() as session:
            session.trust_env = False
            for attempt in range(2):
                try:
                    resp = session.get(
                        url,
                        headers={"Authorization": f"Bearer {api_key}"},
                        timeout=15,
                        allow_redirects=False,
                    )
                    break
                except requests.exceptions.Timeout:
                    if attempt:
                        raise
        if resp.status_code in (301, 302, 303, 307, 308):
            return {
                "ok": False,
                "data": None,
                "error": (
                    f"WLB 用量接口返回重定向（HTTP {resp.status_code}），"
                    "已拒绝跟随，请检查 Base URL 配置"
                ),
                "url": url,
            }
        if resp.status_code == 401:
            return {"ok": False, "data": None, "error": "API Key 无效或已过期", "url": url}
        if resp.status_code >= 400:
            return {"ok": False, "data": None, "error": f"HTTP {resp.status_code}", "url": url}

        raw = resp.json()
        parsed = parse_third_party_usage(raw, window)
        if not parsed["has_rate_limit"]:
            return {
                "ok": False,
                "data": None,
                "error": f"响应中未找到 {window} 用量数据",
                "url": url,
            }
        return {"ok": True, "data": parsed, "error": None, "url": url}
    except requests.exceptions.Timeout as exc:
        reason = {
            "ConnectTimeout": "连接超时",
            "ReadTimeout": "读取响应超时",
        }.get(type(exc).__name__, "请求超时")
        return {"ok": False, "data": None,
                "error": f"{reason}（15 秒，已重试 1 次）", "url": url}
    except requests.exceptions.ConnectionError:
        return {"ok": False, "data": None, "error": "网络连接失败", "url": url}
    except requests.exceptions.JSONDecodeError:
        return {"ok": False, "data": None, "error": "响应不是有效 JSON", "url": url}
    except Exception as exc:
        return {"ok": False, "data": None,
                "error": f"请求或响应解析失败（{type(exc).__name__}）", "url": url}
    finally:
        if resp is not None:
            resp.close()


# -- GPT Weekly Usage -------------------------------------------------------

GPT_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
GPT_AUTH_SESSION_URL = "https://chatgpt.com/api/auth/session"
GPT_PRIMARY_WINDOW_SECONDS = 5 * 60 * 60
GPT_WEEKLY_WINDOW_SECONDS = 7 * 24 * 60 * 60
_GPT_SESSION = requests.Session()
_GPT_SESSION_LOCK = threading.Lock()
atexit.register(_GPT_SESSION.close)


class GPTQueryError(RuntimeError):
    """仅携带脱敏后的 GPT 查询失败原因。"""


def _gpt_get(url: str, headers: dict):
    """网络、429 或服务端瞬时失败时重试一次。"""
    for attempt in range(2):
        try:
            with _GPT_SESSION_LOCK:
                _GPT_SESSION.cookies.clear()
                try:
                    response = _GPT_SESSION.get(url, headers=headers, timeout=15, allow_redirects=False)
                finally:
                    _GPT_SESSION.cookies.clear()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            if not attempt:
                continue
            reason = {
                "ProxyError": "代理连接失败",
                "SSLError": "TLS 连接失败",
                "ConnectTimeout": "连接超时",
                "ReadTimeout": "读取响应超时",
                "Timeout": "请求超时",
            }.get(type(exc).__name__, "网络连接失败")
            raise GPTQueryError(reason) from None
        if attempt == 0 and (response.status_code == 429 or response.status_code >= 500):
            response.close()
            continue
        return response


def _gpt_failure(errors: list | None, source: str, reason: str):
    if errors is not None:
        errors.append(f"{source}: {reason}")
    return None


def _gpt_window_seconds(candidate):
    """Return the declared window duration in seconds, or None."""
    if not isinstance(candidate, dict):
        return None
    try:
        seconds = int(candidate.get("limit_window_seconds") or 0)
    except (TypeError, ValueError, OverflowError):
        seconds = 0
    if seconds > 0:
        return seconds
    try:
        minutes = int(candidate.get("window_minutes") or 0)
    except (TypeError, ValueError, OverflowError):
        minutes = 0
    return minutes * 60 if minutes > 0 else None


def _parse_gpt_window(candidate):
    """Normalize one GPT rate-limit window."""
    if not isinstance(candidate, dict):
        return None
    raw_pct = candidate.get("used_percent")
    if raw_pct is None:
        raw_pct = candidate.get("usedPercent")
    try:
        used_pct = float(raw_pct)
    except (ValueError, TypeError):
        return None
    if not _math.isfinite(used_pct):
        return None
    invalid = isinstance(raw_pct, bool) or not 0 <= used_pct <= 100
    used_pct = max(0.0, min(100.0, used_pct))
    return {
        **({"invalid_measurement": True} if invalid else {}),
        "used_percent": round(used_pct, 2),
        "remaining_percent": round(100.0 - used_pct, 2),
        "reset_at": candidate.get("resets_at") or candidate.get("reset_at"),
        "reset_after_seconds": candidate.get("reset_after_seconds") or candidate.get("reset_after"),
        "window_seconds": _gpt_window_seconds(candidate),
    }


def _parse_gpt_windows(data):
    """Extract weekly/secondary window fields from a ChatGPT usage response.

    Supports multiple response shapes:
      New object:  rate_limits is a dict with a .secondary sub-dict
      New list:    rate_limits is a list; find entry with window=weekly/7d/secondary
      Old:         rate_limit.secondary_window is a dict
    Nested data wrappers are unwrapped automatically.
    Returns ``{"primary": ..., "secondary": ...}``; missing windows are None."""
    if not isinstance(data, dict):
        return None

    source = data.get("data") if isinstance(data.get("data"), dict) else data

    primary = secondary = None

    rate_limits = source.get("rate_limits")
    if isinstance(rate_limits, dict):
        primary = rate_limits.get("primary") or rate_limits.get("primary_window")
        secondary = rate_limits.get("secondary") or rate_limits.get("secondary_window")
    elif isinstance(rate_limits, list):
        for entry in rate_limits:
            if not isinstance(entry, dict):
                continue
            window = str(entry.get("window") or entry.get("type") or "").lower()
            seconds = _gpt_window_seconds(entry) or 0
            if window in {"weekly", "7d", "secondary"} or seconds == GPT_WEEKLY_WINDOW_SECONDS:
                secondary = secondary or entry
            elif window in {"primary", "5h", "5_hour", "5-hour"} or seconds == GPT_PRIMARY_WINDOW_SECONDS:
                primary = primary or entry

    # Old format: rate_limit.secondary_window is normally the weekly window.
    rl = source.get("rate_limit") if isinstance(source.get("rate_limit"), dict) else None
    if rl:
        primary = primary or rl.get("primary_window")
        secondary = secondary or rl.get("secondary_window")

    # 只有一个窗口时，按时长识别放在 primary 中的周窗口。
    if secondary is None and isinstance(primary, dict):
        if _gpt_window_seconds(primary) == GPT_WEEKLY_WINDOW_SECONDS:
            secondary, primary = primary, None

    return {"primary": _parse_gpt_window(primary), "secondary": _parse_gpt_window(secondary)}


def _parse_gpt_secondary_window(data):
    """Backward-compatible weekly-window parser."""
    windows = _parse_gpt_windows(data)
    return windows.get("secondary") if windows else None


def _gpt_plan_type(data):
    """Return a sanitized plan type from a usage response, if present."""
    if not isinstance(data, dict):
        return None
    source = data.get("data") if isinstance(data.get("data"), dict) else data
    plan_type = source.get("plan_type")
    if not isinstance(plan_type, str):
        return None
    plan_type = plan_type.strip()
    if not plan_type or len(plan_type) > 24:
        return None
    if not all(ch.isalnum() or ch in "_-" for ch in plan_type):
        return None
    return plan_type


def _gpt_result_with_windows(data, source):
    """Build a usage result when any window or plan metadata is present.

    A response without the weekly window is still live data, so callers no
    longer fall back to stale local history just because that window is missing.
    """
    windows = _parse_gpt_windows(data)
    primary = windows.get("primary") if windows else None
    secondary = windows.get("secondary") if windows else None
    plan_type = _gpt_plan_type(data)
    if primary is None and secondary is None and plan_type is None:
        return None
    result = dict(secondary) if isinstance(secondary, dict) else {}
    result["primary"] = primary
    result["secondary"] = secondary
    result["source"] = source
    if plan_type is not None:
        result["plan_type"] = plan_type
    return result


def fetch_gpt_weekly_usage(session_cookie=""):
    """Fetch GPT 5-hour/weekly usage.

    Sources tried in order:
      1. HTTP using the local Codex auth.json credentials
      2. Configured ChatGPT session cookie (two-step auth exchange)
      3. Local JSONL session files (offline fallback)

    Returns: {ok, data: {used_percent, remaining_percent, reset_at,
             reset_after_seconds, primary: {...}, secondary: {...}|None,
             window_seconds, source}, error}
    Missing windows stay None; a live response with only one window is kept.
    """
    errors = []
    sources = [
        ("本机 Codex 登录", _gpt_try_local_auth, {"errors": errors}),
        ("ChatGPT Cookie", _gpt_try_session_cookie, {"session_cookie": session_cookie, "errors": errors}),
        ("本地会话", _gpt_try_jsonl, {"errors": errors}),
    ]
    for source, method, kwargs in sources:
        try:
            result = method(**kwargs)
            if result is not None:
                if result.get("source") == "local_jsonl":
                    result["stale"] = True
                    result["source_errors"] = list(errors)
                return {"ok": True, "data": result, "error": None}
        except GPTQueryError as exc:
            errors.append(f"{source}: {exc}")
        except requests.exceptions.Timeout:
            errors.append(f"{source}: 请求超时")
        except requests.exceptions.ConnectionError:
            errors.append(f"{source}: 网络连接失败")
        except requests.exceptions.JSONDecodeError:
            errors.append(f"{source}: 响应不是有效 JSON")
        except requests.exceptions.RequestException:
            errors.append(f"{source}: 网络请求失败")
        except Exception as exc:
            errors.append(f"{source}: {type(exc).__name__}")

    detail = "；".join(errors) if errors else "未找到可用数据源"
    return {"ok": False, "data": None, "error": f"GPT 周限额刷新失败：{detail}"}

def _gpt_try_local_auth(errors=None):
    """Try reading access_token from local Codex auth.json and fetching usage."""
    home = _pl.Path.home()
    candidates = [
        home / ".codex" / "auth.json",
        home / ".chatgpt" / "auth.json",
    ]
    access_token = None
    account_id = None
    for path in candidates:
        if not path.exists():
            continue
        try:
            auth_data = _json.loads(path.read_text(encoding="utf-8"))
            tokens = auth_data.get("tokens") if isinstance(auth_data, dict) else None
            if isinstance(tokens, dict):
                access_token = tokens.get("access_token")
                # Priority: tokens.account_id > root.account_id > root.account.id
                account_id = tokens.get("account_id")
                if not account_id:
                    account_id = auth_data.get("account_id")
                if not account_id:
                    acct = auth_data.get("account")
                    if isinstance(acct, dict):
                        account_id = acct.get("id")
        except Exception:
            continue
        if access_token:
            break

    if not access_token:
        return _gpt_failure(errors, "本机 Codex 登录", "未找到登录令牌")

    hdrs = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": "Mozilla/5.0 Codex-Usage/1.0",
        "Originator": "codex-cli",
    }
    if account_id:
        hdrs["ChatGPT-Account-ID"] = account_id

    resp = _gpt_get(GPT_USAGE_URL, hdrs)
    try:
        if resp.status_code != 200:
            reason = "登录已失效" if resp.status_code in {401, 403} else "用量接口请求失败"
            return _gpt_failure(errors, "本机 Codex 登录", f"{reason}（HTTP {resp.status_code}）")
        data = resp.json()
    finally:
        resp.close()
    parsed = _gpt_result_with_windows(data, "local_codex_auth")
    if parsed is None:
        return _gpt_failure(errors, "本机 Codex 登录", "响应中没有可用额度窗口")

    return parsed

def _gpt_try_session_cookie(session_cookie="", errors=None):
    """Two-step: exchange session cookie for access_token via GET, then fetch usage."""
    if not session_cookie or not session_cookie.strip():
        return _gpt_failure(errors, "ChatGPT Cookie", "未配置")

    resp = _gpt_get(
        GPT_AUTH_SESSION_URL,
        {
            "Cookie": session_cookie,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0",
        },
    )
    try:
        if resp.status_code != 200:
            reason = "已失效" if resp.status_code in {401, 403} else "登录接口请求失败"
            return _gpt_failure(errors, "ChatGPT Cookie", f"{reason}（HTTP {resp.status_code}）")
        auth_data = resp.json()
    finally:
        resp.close()
    if not isinstance(auth_data, dict):
        return None

    access_token = auth_data.get("accessToken")
    if not access_token:
        return _gpt_failure(errors, "ChatGPT Cookie", "登录响应缺少访问令牌")

    account_id = None
    account = auth_data.get("account")
    if isinstance(account, dict):
        account_id = account.get("id")

    hdrs = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0",
        "Originator": "codex-cli",
    }
    if account_id:
        hdrs["ChatGPT-Account-ID"] = account_id

    resp2 = _gpt_get(GPT_USAGE_URL, hdrs)
    try:
        if resp2.status_code != 200:
            reason = "登录已失效" if resp2.status_code in {401, 403} else "用量接口请求失败"
            return _gpt_failure(errors, "ChatGPT Cookie", f"{reason}（HTTP {resp2.status_code}）")
        data = resp2.json()
    finally:
        resp2.close()
    parsed = _gpt_result_with_windows(data, "session_cookie")
    if parsed is None:
        return _gpt_failure(errors, "ChatGPT Cookie", "响应中没有可用额度窗口")

    return parsed


def _gpt_try_jsonl(errors=None):
    """从最近会话中按额度事件时间选择最新完整快照。"""
    home = _pl.Path.home()
    sessions_dir = home / ".codex" / "sessions"
    if not sessions_dir.is_dir():
        return _gpt_failure(errors, "本地会话", "会话目录不存在")

    jsonl_files = sorted(
        sessions_dir.rglob("rollout-*.jsonl"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )[:10]

    newest = None
    newest_time = None
    for jsonl_path in jsonl_files:
        try:
            text = jsonl_path.read_text(encoding="utf-8", errors="replace")
            for line in reversed(text.splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = _json.loads(line)
                except _json.JSONDecodeError:
                    continue
                payload = entry.get("payload") if isinstance(entry, dict) else None
                if not isinstance(payload, dict):
                    continue
                timestamp = entry.get("timestamp")
                try:
                    observed = _datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                except (AttributeError, TypeError, ValueError):
                    continue
                if observed.tzinfo is None:
                    continue
                parsed = _gpt_result_with_windows(payload, "local_jsonl")
                if parsed is not None and (newest_time is None or observed > newest_time):
                    parsed["observed_at"] = timestamp
                    newest, newest_time = parsed, observed
        except Exception:
            continue

    if newest is not None:
        return newest
    return _gpt_failure(errors, "本地会话", "最近 10 个会话没有带有效时间的周限额记录")
