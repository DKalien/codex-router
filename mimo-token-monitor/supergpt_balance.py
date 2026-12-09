"""查询 SuperGPT 账户余额，支持本地设置并兼容 Router 密钥。"""

import math
import time

import requests
from requests import exceptions

from provider_keys import read_key
from usage_url import UsageUrlError, usage_endpoint

DEFAULT_BASE_URL = "https://api.supergpt.dev"


def _api_key() -> str:
    return read_key("supergpt-relay")


def _failure(message: str) -> dict:
    return {"ok": False, "balance": None, "currency": None, "error": message}


def fetch_balance(base_url: str = "", api_key: str = "") -> dict:
    """使用设置地址查询余额，默认从 Router 共享存储读取密钥。"""
    # 与 WLB 共享 usage_url 的安全规则：默认仅 HTTPS、禁止内嵌凭据与查询
    # 参数；校验失败在读取密钥和发起请求之前返回。
    try:
        url = usage_endpoint(
            base_url, default_base=DEFAULT_BASE_URL, label="SuperGPT"
        )
    except UsageUrlError as exc:
        return _failure(str(exc))
    try:
        key = api_key.strip() or _api_key()
    except (OSError, UnicodeError, RuntimeError):
        return _failure("无法读取 Router 的 SuperGPT 密钥")
    if not key:
        return _failure("请在设置中填写 SuperGPT API Key，或通过 provider-key supergpt-relay set 配置密钥")
    try:
        with requests.Session() as session:
            session.trust_env = False
            for attempt in range(2):
                try:
                    response = session.get(
                        url,
                        headers={"Authorization": f"Bearer {key}"},
                        timeout=(6, 10),
                        allow_redirects=False,
                    )
                    break
                except exceptions.SSLError:
                    return _failure("SuperGPT 余额查询 TLS 安全连接失败")
                except (exceptions.Timeout, exceptions.ConnectionError, exceptions.ChunkedEncodingError) as exc:
                    if attempt == 0:
                        time.sleep(0.5)
                        continue
                    reason = {
                        "ConnectTimeout": "连接超时",
                        "ReadTimeout": "读取响应超时",
                        "Timeout": "请求超时",
                        "ChunkedEncodingError": "响应传输中断",
                    }.get(type(exc).__name__, "网络连接失败")
                    return _failure(f"SuperGPT 余额查询{reason}（已重试 1 次）")
    except requests.RequestException:
        return _failure("SuperGPT 余额查询请求失败")
    try:
        if response.status_code in (301, 302, 303, 307, 308):
            return _failure(
                f"SuperGPT 余额查询返回重定向（HTTP {response.status_code}），已拒绝跟随"
            )
        if response.status_code in (401, 403):
            return _failure("SuperGPT API Key 无效或已过期")
        if response.status_code != 200:
            return _failure(f"SuperGPT 余额查询 HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            return _failure("SuperGPT 余额响应不是有效 JSON")
        if not isinstance(data, dict):
            return _failure("SuperGPT 余额响应格式无效")
        if data.get("isValid") is False:
            return _failure("SuperGPT API Key 当前不可用")
        raw_balance = data.get("balance")
        try:
            if isinstance(raw_balance, bool):
                raise ValueError("Not a monetary value")
            balance = float(raw_balance)
        except (TypeError, ValueError, OverflowError):
            return _failure("SuperGPT 未返回有效的账户余额")
        if not math.isfinite(balance):
            return _failure("SuperGPT 未返回有效的账户余额")
        currency = str(data.get("unit", "")).upper()
        if currency not in ("USD", "CNY"):
            return _failure("SuperGPT 返回了未知的余额币种")
        return {"ok": True, "balance": balance, "currency": currency, "error": None}
    finally:
        response.close()
