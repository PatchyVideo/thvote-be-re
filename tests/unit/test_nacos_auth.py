import logging
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from v2.nacos.common.nacos_exception import NacosException
from v2.nacos.transport import nacos_server_connector

from src.common.nacos_sdk import ClientConfigBuilder, FormAuthClient


@pytest.mark.asyncio
async def test_login_refresh_and_failover_keep_credentials_out_of_urls_and_logs(caplog):
    password = "fixture&pw=+/123"
    token = "fixture-token"
    paths = []
    forms = []

    async def login(request):
        paths.append(request.raw_path)
        forms.append(dict(await request.post()))
        return web.json_response({"accessToken": token, "tokenTtl": 120})

    async def unavailable(request):
        return web.Response(status=503, text=password)

    app = web.Application()
    app.router.add_post("/nacos/v1/auth/users/login", login)
    down = web.Application()
    down.router.add_post("/nacos/v1/auth/users/login", unavailable)
    config = ClientConfigBuilder().username("fixture-user").password(password).build()
    caplog.set_level(logging.DEBUG)
    async with TestServer(down) as first, TestServer(app) as second:
        servers = [str(s.make_url("/")).rstrip("/") for s in (first, second)]
        assert nacos_server_connector.AuthClient is FormAuthClient
        client = nacos_server_connector.AuthClient(
            logging.getLogger("test.nacos"),
            config,
            lambda: servers,
            SimpleNamespace(default_timeout=3, ssl_context=None),
        )
        assert await client.get_access_token() == token
        assert await client.get_access_token() == token
        assert len(paths) == 1
        assert await client.get_access_token(force_refresh=True) == token
        client.token_expired_time = 0
        assert await client.get_access_token() == token
        servers.pop()
        with pytest.raises(NacosException):
            await client.get_access_token(force_refresh=True)

    assert paths == ["/nacos/v1/auth/users/login"] * 3
    assert forms == [{"username": "fixture-user", "password": password}] * 3
    assert "503" in caplog.text
    assert password not in caplog.text
    assert token not in caplog.text
