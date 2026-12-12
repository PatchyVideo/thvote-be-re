"""管理端鉴权依赖(B-049):X-Admin-Secret 强制必填 + IP 白名单,fail-closed。

放独立模块(不放 router.py)以便 admin/router 与 monitor/router 共用,避免循环导入。
"""

from __future__ import annotations

import ipaddress
import logging
import secrets
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request

from src.apps.admin.disposition import AdminPrincipal, SHARED_ADMIN
from src.apps.user.deps import get_client_ip
from src.common.config import Settings, get_settings
from src.common import redis as common_redis

_logger = logging.getLogger(__name__)

# M-5: rate-limit repeated failed admin auth attempts per client IP to block
# online brute-forcing of X-Admin-Secret (10 failures / 5 minutes -> 429).
_ADMIN_AUTH_FAIL_PREFIX = "admin-auth-fail:"
_ADMIN_AUTH_FAIL_WINDOW = 300
_ADMIN_AUTH_FAIL_MAX = 10


async def _check_admin_fail_limit(client_ip: str) -> None:
    try:
        redis = await common_redis.get_redis()
        raw = await redis.get(f"{_ADMIN_AUTH_FAIL_PREFIX}{client_ip or 'unknown'}")
    except Exception:  # noqa: BLE001 -- never bypass auth when Redis is down
        _logger.warning("Admin auth rate-limit check failed (Redis unavailable)")
        return
    if raw is not None and int(raw) >= _ADMIN_AUTH_FAIL_MAX:
        raise HTTPException(status_code=429, detail="TOO_MANY_FAILED_ATTEMPTS")


async def _record_admin_auth_failure(client_ip: str) -> None:
    key = f"{_ADMIN_AUTH_FAIL_PREFIX}{client_ip or 'unknown'}"
    try:
        redis = await common_redis.get_redis()
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, _ADMIN_AUTH_FAIL_WINDOW)
    except Exception:  # noqa: BLE001 -- do not mask the 403 rejection
        _logger.warning("Admin auth failure counter update failed")


def _ip_allowed(client_ip: str, allowlist: list[str]) -> bool:
    """空白名单=放行(逃生舱);否则精确 IP 或 CIDR 命中才放行。"""
    if not allowlist:
        return True
    try:
        ip = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for entry in allowlist:
        try:
            if "/" in entry:
                if ip in ipaddress.ip_network(entry, strict=False):
                    return True
            elif ip == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue  # 白名单里写错的条目跳过,不影响其余
    return False


async def require_admin(
    request: Request,
    x_admin_secret: Optional[str] = Header(None),
    settings: Settings = Depends(get_settings),
) -> AdminPrincipal:
    client_ip = get_client_ip(request)
    await _check_admin_fail_limit(client_ip)
    # fail-closed:未配 secret 一律拒(不留"未配=放行"的开放后门)
    # 常量时间比较,避免逐字节比较的响应耗时差被用于旁路猜测 secret。
    if (
        not settings.admin_secret
        or not x_admin_secret
        or not secrets.compare_digest(x_admin_secret, settings.admin_secret)
    ):
        await _record_admin_auth_failure(client_ip)
        raise HTTPException(status_code=403, detail="FORBIDDEN")
    if not _ip_allowed(client_ip, settings.admin_allowed_ips):
        await _record_admin_auth_failure(client_ip)
        # 不记完整 IP,避免噪声;仅计一次拒绝
        _logger.warning("admin request rejected: IP not in allowlist")
        raise HTTPException(status_code=403, detail="FORBIDDEN_IP")
    return SHARED_ADMIN
