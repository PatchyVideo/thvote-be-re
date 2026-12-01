"""Nacos SDK 3.2.0 integration shared by configuration and service discovery."""

import asyncio
import json
import time

import aiohttp
from v2.nacos import (
    ClientConfigBuilder,
    ConfigParam,
    NacosConfigService,
    NacosNamingService,
)
from v2.nacos.common.nacos_exception import SERVER_ERROR, NacosException
from v2.nacos.transport import nacos_server_connector
from v2.nacos.transport.auth_client import AuthClient

__all__ = [
    "ClientConfigBuilder",
    "ConfigParam",
    "NacosConfigService",
    "NacosNamingService",
]


class FormAuthClient(AuthClient):
    """Send credentials only in a form body and keep them out of SDK logs."""

    async def get_access_token(self, force_refresh=False):
        if (
            not force_refresh
            and self.access_token
            and time.monotonic() < self.token_expired_time
        ):
            return self.access_token

        path = self.client_config.build_context_prefix() + "/v1/auth/users/login"
        form = {"username": self.username, "password": self.password}
        timeout = aiohttp.ClientTimeout(total=self.http_agent.default_timeout)
        connector = aiohttp.TCPConnector(ssl=self.http_agent.ssl_context or True)
        async with aiohttp.ClientSession(
            timeout=timeout, connector=connector
        ) as session:
            for server in self.get_server_list():
                if not server.startswith(("http://", "https://")):
                    server = "http://" + server
                try:
                    async with session.post(
                        server.rstrip("/") + path, data=form, allow_redirects=False
                    ) as response:
                        if response.status != 200:
                            self.logger.warning("Nacos login HTTP %d", response.status)
                            continue
                        data = json.loads(await response.read())
                        token = data["accessToken"]
                        ttl = int(data.get("tokenTtl", 18000))
                        if not isinstance(token, str) or not token or ttl <= 0:
                            raise ValueError("invalid token response")
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                    ValueError,
                    KeyError,
                    TypeError,
                ) as exc:
                    self.logger.warning("Nacos login failed (%s)", type(exc).__name__)
                    continue
                self.access_token = token
                self.token_ttl = ttl
                self.token_expired_time = time.monotonic() + max(ttl - 10, 0)
                self.logger.info("Nacos login succeeded (TTL %d seconds)", ttl)
                return token
        raise NacosException(SERVER_ERROR, "Nacos login failed")


# The pinned SDK has no auth-client factory option. Both gRPC clients use this
# connector, which starts its first login task inside its constructor.
nacos_server_connector.AuthClient = FormAuthClient
