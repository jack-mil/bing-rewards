# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Tests for Rewards OAuth helpers and Bearer wiring on dapi/me."""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

from bing_rewards.rewards import http as rewards_http
from bing_rewards.rewards.http import cookies_header_for_url
from bing_rewards.rewards.oauth import (
    OAUTH_CLIENT_ID,
    OAUTH_SCOPE,
    AccessToken,
    build_authorize_url,
    exchange_code_for_token,
    extract_oauth_code,
    load_access_token,
    save_access_token,
)


class TestAuthorizeUrl:
    def test_includes_mrs_client_and_scope(self) -> None:
        url = build_authorize_url(login_hint='user@example.com', state='abc')
        assert 'login.live.com/oauth20_authorize.srf' in url
        assert f'client_id={OAUTH_CLIENT_ID}' in url
        assert 'response_type=code' in url
        assert OAUTH_SCOPE.replace(':', '%3A') in url or 'service%3A%3Aprod.rewardsplatform' in url
        assert 'login_hint=user%40example.com' in url
        assert 'state=abc' in url


class TestExtractOauthCode:
    def test_extracts_code_from_desktop_redirect(self) -> None:
        url = 'https://login.live.com/oauth20_desktop.srf?code=M.C123_BAY.0.Abc&state=xyz&lc=1033'
        assert extract_oauth_code(url) == 'M.C123_BAY.0.Abc'

    def test_rejects_non_desktop_path(self) -> None:
        assert extract_oauth_code('https://login.live.com/oauth20_authorize.srf?code=x') == ''

    def test_missing_code(self) -> None:
        assert (
            extract_oauth_code('https://login.live.com/oauth20_desktop.srf?error=access_denied')
            == ''
        )


class TestTokenPersistence:
    def test_roundtrip(self, tmp_path) -> None:
        path = tmp_path / 'tokens.json'
        token = AccessToken(access_token='tok-1', expires_at=time.time() + 3600)
        save_access_token(token, path)
        loaded = load_access_token(path)
        assert loaded is not None
        assert loaded.access_token == 'tok-1'

    def test_expired_returns_none(self, tmp_path) -> None:
        path = tmp_path / 'tokens.json'
        save_access_token(AccessToken(access_token='old', expires_at=time.time() - 10), path)
        assert load_access_token(path) is None


class TestExchangeCode:
    def test_posts_form_and_parses_token(self) -> None:
        http = MagicMock()
        resp = MagicMock()
        resp.status = 200
        resp.data = json.dumps(
            {'access_token': 'bearer-xyz', 'expires_in': 3600, 'token_type': 'bearer'}
        ).encode()
        http.post.return_value = resp

        token = exchange_code_for_token('the-code', http=http)
        assert token.access_token == 'bearer-xyz'
        assert token.expires_at > time.time()
        kwargs = http.post.call_args
        assert kwargs.args[0].endswith('/token')
        assert kwargs.kwargs['data']['code'] == 'the-code'
        assert kwargs.kwargs['data']['client_id'] == OAUTH_CLIENT_ID


class TestDomainAwareCookies:
    def test_bing_request_keeps_bing_anon(self) -> None:
        records = [
            {'name': 'ANON', 'value': 'live', 'domain': '.live.com', 'path': '/'},
            {'name': 'ANON', 'value': 'bing', 'domain': '.bing.com', 'path': '/'},
            {'name': '_U', 'value': 'u', 'domain': '.bing.com', 'path': '/'},
        ]
        header = cookies_header_for_url(
            records, 'https://www.bing.com/rewards/panelflyout/getuserinfo'
        )
        assert 'ANON=bing' in header
        assert 'ANON=live' not in header
        assert '_U=u' in header

    def test_get_forwards_query_params(self, monkeypatch) -> None:
        """Regression: earn reportActivity passes query_params to get()."""
        captured: dict[str, object] = {}

        class FakePool:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, url, headers=None, body=None):
                del method, headers, body
                captured['url'] = url
                resp = MagicMock()
                resp.status = 200
                resp.data = b'{}'
                return resp

        monkeypatch.setattr(rewards_http.urllib3, 'PoolManager', FakePool)
        client = rewards_http.RewardsHttp()
        client.get(
            'https://www.bing.com/rewardsapp/reportActivity',
            query_params={'activityType': 'UrlReward', 'activityId': 'abc'},
        )
        assert 'activityType=UrlReward' in str(captured['url'])
        assert 'activityId=abc' in str(captured['url'])

    def test_cookie_header_survives_sanitize(self, monkeypatch) -> None:
        """Regression: Cookie must be sent after header sanitization."""
        captured: dict[str, object] = {}

        class FakePool:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, url, headers=None, body=None):
                del method, body
                captured['url'] = url
                captured['headers'] = dict(headers or {})
                resp = MagicMock()
                resp.status = 200
                resp.data = b'{"isRewardsUser":true}'
                return resp

        monkeypatch.setattr(rewards_http.urllib3, 'PoolManager', FakePool)
        client = rewards_http.RewardsHttp(
            cookie_records=[
                {'name': '_U', 'value': 'secret', 'domain': '.bing.com', 'path': '/'}
            ]
        )
        client.get(rewards_http.PANELFLYOUT_URL)
        headers = captured['headers']
        assert isinstance(headers, dict)
        assert headers.get('Cookie') == '_U=secret'


class TestBearerOnDapiMe:
    def test_platform_request_sends_bearer_and_edge_headers(self, monkeypatch) -> None:
        captured: dict[str, object] = {}

        class FakePool:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, url, headers=None, body=None):
                del body
                captured['method'] = method
                captured['url'] = url
                captured['headers'] = dict(headers or {})
                resp = MagicMock()
                resp.status = 200
                resp.data = b'{"availablePoints": 1}'
                return resp

        monkeypatch.setattr(rewards_http.urllib3, 'PoolManager', FakePool)

        client = rewards_http.RewardsHttp(
            cookies={'MC1': 'x'},
            access_token='secret-token',
            user_agent='UA',
        )
        client.get(rewards_http.EDGE_DAPI_ME_URL)

        headers = captured['headers']
        assert isinstance(headers, dict)
        assert headers.get('Authorization') == 'Bearer secret-token'
        assert headers.get('X-Rewards-AppId') == 'EdgeDesktop'
        assert headers.get('X-Rewards-PartnerId') == 'EdgeHub'
        assert 'channel=edge' in str(captured['url'])

    def test_non_platform_url_skips_bearer(self, monkeypatch) -> None:
        captured: dict[str, object] = {}

        class FakePool:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, url, headers=None, body=None):
                del method, url, body
                captured['headers'] = dict(headers or {})
                resp = MagicMock()
                resp.status = 200
                resp.data = b'{}'
                return resp

        monkeypatch.setattr(rewards_http.urllib3, 'PoolManager', FakePool)
        client = rewards_http.RewardsHttp(access_token='secret-token')
        client.get(rewards_http.PANELFLYOUT_URL)
        headers = captured['headers']
        assert isinstance(headers, dict)
        assert 'Authorization' not in headers
