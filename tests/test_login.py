# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Tests for bing_rewards.login session verification."""

from __future__ import annotations

import logging
from argparse import Namespace
from contextlib import contextmanager
from unittest.mock import MagicMock

from bing_rewards import login
from bing_rewards.rewards.oauth import AccessToken


class TestRewardsSessionReachable:
    def test_valid_session(self, monkeypatch) -> None:
        http = MagicMock()
        http.json_get.return_value = {'isRewardsUser': True}
        monkeypatch.setattr(login, 'RewardsHttp', lambda **_kwargs: http)
        assert login.rewards_session_reachable({'MC1': 'value'}, 'UA') is True

    def test_signed_out_flyout(self, monkeypatch) -> None:
        http = MagicMock()
        http.json_get.return_value = {
            'isRewardsUser': False,
            'flyoutResult': {'layout': {'layoutName': 'Acquisition'}},
        }
        monkeypatch.setattr(login, 'RewardsHttp', lambda **_kwargs: http)
        assert login.rewards_session_reachable({'_U': 'x'}, 'UA') is False

    def test_401_session(self, monkeypatch) -> None:
        http = MagicMock()
        http.json_get.side_effect = login.RewardsHttpError('HTTP 401')
        monkeypatch.setattr(login, 'RewardsHttp', lambda **_kwargs: http)
        assert login.rewards_session_reachable({'MC1': 'value'}, 'UA') is False

    def test_uses_panelflyout_not_dapi(self, monkeypatch) -> None:
        """Regression: cookie check must not hit platform dapi/me."""
        seen: list[str] = []

        http = MagicMock()

        def capture(url):
            seen.append(url)
            return {'isRewardsUser': True}

        http.json_get.side_effect = capture
        monkeypatch.setattr(login, 'RewardsHttp', lambda **_kwargs: http)
        assert login.cookie_session_reachable({'MC1': 'v'}) is True
        assert seen
        assert all('dapi/me' not in url for url in seen)
        assert any('panelflyout' in url for url in seen)


class TestRewardsBrowserUnsupported:
    def test_detects_german_interstitial(self) -> None:
        driver = MagicMock()
        driver.page_source = (
            'Microsoft Rewards-Dashboard unterstützt Ihren Browser nicht. '
            'Aktualisieren Sie ihn oder laden Sie Microsoft Edge herunter.'
        )
        assert login.rewards_browser_unsupported(driver) is True

    def test_ignores_edge_download_promo(self) -> None:
        """Regression: promo copy must not abort a successful Edge login."""
        driver = MagicMock()
        driver.page_source = (
            '<html>Your points: 1234. Laden Sie Microsoft Edge herunter for more rewards.</html>'
        )
        assert login.rewards_browser_unsupported(driver) is False

    def test_ok_dashboard(self) -> None:
        driver = MagicMock()
        driver.page_source = '<html>Your points balance</html>'
        assert login.rewards_browser_unsupported(driver) is False


class TestSetupLoginVerifiesRewards:
    def _setup(self, monkeypatch, tmp_path, *, oauth_ok: bool = True):
        driver = MagicMock()
        driver.page_source = '<html>points</html>'
        driver.current_url = 'https://rewards.bing.com/'
        monkeypatch.setattr(login, 'cookies_location', lambda: tmp_path / 'cookies.json')
        monkeypatch.setattr(login, 'tokens_location', lambda: tmp_path / 'tokens.json')
        monkeypatch.setattr(login, 'headless_profile_dir', lambda _options: tmp_path)
        monkeypatch.setattr(login, 'edge_profile_dir', lambda _options: tmp_path)
        monkeypatch.setattr(login, 'find_edge_binary', lambda: None)
        records = [
            {
                'name': '_U',
                'value': 'u',
                'domain': '.bing.com',
                'path': '/',
                'secure': True,
                'httpOnly': False,
            }
        ]
        monkeypatch.setattr(login, 'driver_cookie_records', lambda _driver: records)
        monkeypatch.setattr(login, 'bing_logged_in', lambda _driver: True)
        monkeypatch.setattr(login, 'rewards_browser_unsupported', lambda _driver: False)
        monkeypatch.setattr(login, 'cookie_session_reachable', lambda *_args, **_kwargs: True)

        saved_cookies: list = []
        monkeypatch.setattr(
            login, 'save_cookies', lambda cookies, path: saved_cookies.append((cookies, path))
        )
        saved_tokens: list = []

        def fake_save_token(token, path=None):
            saved_tokens.append(token)
            return path or (tmp_path / 'tokens.json')

        monkeypatch.setattr(login, 'save_access_token', fake_save_token)

        if oauth_ok:
            monkeypatch.setattr(
                login,
                'acquire_access_token_via_driver',
                lambda *_args, **_kwargs: AccessToken(access_token='tok', expires_at=0),
            )
        else:
            monkeypatch.setattr(
                login,
                'acquire_access_token_via_driver',
                lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    login.RewardsHttpError('OAuth failed')
                ),
            )

        prompts: list[str] = []
        monkeypatch.setattr('builtins.input', lambda prompt: prompts.append(prompt) or '')

        @contextmanager
        def fake_driver(*_args, **_kwargs):
            yield driver

        monkeypatch.setattr(login, 'chrome_driver', fake_driver)
        monkeypatch.setattr(login, 'edge_driver', fake_driver)
        return saved_cookies, saved_tokens, driver, prompts, records

    def test_fails_when_oauth_fails(self, monkeypatch, tmp_path, caplog) -> None:
        saved_cookies, saved_tokens, driver, prompts, records = self._setup(
            monkeypatch, tmp_path, oauth_ok=False
        )
        opts = Namespace(
            desktop_agent='UA',
            load_delay=0,
            profile='Default',
            user_data_dir=None,
        )
        with caplog.at_level(logging.ERROR):
            assert login.setup_login(opts) == 1
        assert saved_cookies == [(records, tmp_path / 'cookies.json')]
        assert saved_tokens == []
        assert 'Bearer' in caplog.text or 'OAuth' in caplog.text
        assert any('signed into Microsoft Rewards' in p for p in prompts)
        navigated = [c.args[0] for c in driver.get.call_args_list if c.args]
        assert all('dapi/me' not in url for url in navigated)
        assert any('rewards.bing.com/auth/login' in url for url in navigated)

    def test_saves_cookies_and_token_when_oauth_ok(self, monkeypatch, tmp_path) -> None:
        saved_cookies, saved_tokens, driver, _prompts, records = self._setup(
            monkeypatch, tmp_path, oauth_ok=True
        )
        opts = Namespace(
            desktop_agent='UA',
            load_delay=0,
            profile='Default',
            user_data_dir=None,
        )
        assert login.setup_login(opts) == 0
        assert saved_cookies == [(records, tmp_path / 'cookies.json')]
        assert len(saved_tokens) == 1
        assert saved_tokens[0].access_token == 'tok'
        navigated = [c.args[0] for c in driver.get.call_args_list if c.args]
        assert navigated[0] == login.REWARDS_AUTH_LOGIN
        assert all('dapi/me' not in url for url in navigated)

    def test_warns_but_continues_on_unsupported_browser_page(
        self, monkeypatch, tmp_path, caplog
    ) -> None:
        saved_cookies, saved_tokens, driver, _prompts, _records = self._setup(
            monkeypatch, tmp_path, oauth_ok=True
        )
        monkeypatch.setattr(login, 'rewards_browser_unsupported', lambda _driver: True)
        driver.execute_script.return_value = 'Mozilla/5.0 Edg/158'
        opts = Namespace(
            desktop_agent='UA',
            load_delay=0,
            profile='Default',
            user_data_dir=None,
        )
        with caplog.at_level(logging.WARNING):
            assert login.setup_login(opts) == 0
        assert saved_cookies
        assert saved_tokens
        assert 'unsupported-browser' in caplog.text.lower()
