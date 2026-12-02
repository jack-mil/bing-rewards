# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Tests for browser session/cookie helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bing_rewards.browser import (
    clear_stale_profile_locks,
    driver_cookie_records,
    driver_cookies,
    edge_desktop_agent,
    reset_corrupt_profile_dir,
)

if TYPE_CHECKING:
    from pathlib import Path


class TestClearStaleProfileLocks:
    def test_removes_known_lock_files(self, tmp_path: Path) -> None:
        (tmp_path / 'lockfile').write_text('')
        (tmp_path / 'SingletonLock').write_text('')
        (tmp_path / 'DevToolsActivePort').write_text('127.0.0.1\n9222')
        (tmp_path / 'Local State').write_text('keep-me')

        removed = clear_stale_profile_locks(tmp_path)

        assert set(removed) == {'lockfile', 'SingletonLock', 'DevToolsActivePort'}
        assert not (tmp_path / 'lockfile').exists()
        assert (tmp_path / 'Local State').exists()

    def test_noop_when_clean(self, tmp_path: Path) -> None:
        assert clear_stale_profile_locks(tmp_path) == []


class TestResetCorruptProfileDir:
    def test_moves_aside_and_recreates(self, tmp_path: Path) -> None:
        profile = tmp_path / 'chrome-headless-profile'
        profile.mkdir()
        (profile / 'Local State').write_text('broken')

        backup = reset_corrupt_profile_dir(profile)

        assert backup is not None
        assert backup.exists()
        assert (backup / 'Local State').read_text() == 'broken'
        assert profile.is_dir()
        assert not (profile / 'Local State').exists()


class TestEdgeDesktopAgent:
    def test_uses_edg_token_not_legacy_edge(self) -> None:
        ua = edge_desktop_agent(edge_binary=None)
        assert 'Edg/' in ua
        assert ' Edge/' not in ua


class _FakeDriver:
    def __init__(self, cdp_cookies, page_cookies=None, cdp_error=None):
        self._cdp_cookies = cdp_cookies
        self._page_cookies = page_cookies or []
        self._cdp_error = cdp_error

    def execute_cdp_cmd(self, command, params):
        assert command == 'Network.getAllCookies'
        assert params == {}
        if self._cdp_error:
            raise self._cdp_error
        return {'cookies': self._cdp_cookies}

    def get_cookies(self):
        return self._page_cookies


class TestDriverCookies:
    def test_exports_all_microsoft_domain_cookies(self) -> None:
        """Regression: get_cookies() on www.bing.com hides .live.com/.microsoft.com auth.

        The Rewards dapi endpoint lives on prod.rewardsplatform.microsoft.com and
        needs those cookies; exporting only the current page's cookies causes 401.
        """
        driver = _FakeDriver(
            cdp_cookies=[
                {'domain': '.bing.com', 'name': 'MUID', 'value': 'bing'},
                {'domain': '.live.com', 'name': 'MSPAuth', 'value': 'auth'},
                {'domain': '.microsoft.com', 'name': 'MC1', 'value': 'mc1'},
                {'domain': 'rewards.bing.com', 'name': 'rn_SID', 'value': 'sid'},
                {'domain': 'login.microsoftonline.com', 'name': 'fpc', 'value': 'fpc'},
                {'domain': 'unrelated.example', 'name': 'tracker', 'value': 'secret'},
            ],
            page_cookies=[{'name': 'MUID', 'value': 'bing'}],
        )
        cookies = driver_cookies(driver)
        assert cookies == {
            'MUID': 'bing',
            'MSPAuth': 'auth',
            'MC1': 'mc1',
            'rn_SID': 'sid',
            'fpc': 'fpc',
        }

    def test_prefers_live_com_over_bing_for_same_name(self) -> None:
        """Flat export must keep identity cookies when Bing reuses the name."""
        driver = _FakeDriver(
            cdp_cookies=[
                {'domain': '.bing.com', 'name': 'MSPAuth', 'value': 'bing-junk'},
                {'domain': '.live.com', 'name': 'MSPAuth', 'value': 'live-auth'},
                {'domain': '.bing.com', 'name': 'RPSSecAuth', 'value': 'bing-rps'},
                {'domain': '.live.com', 'name': 'RPSSecAuth', 'value': 'live-rps'},
            ],
        )
        cookies = driver_cookies(driver)
        assert cookies['MSPAuth'] == 'live-auth'
        assert cookies['RPSSecAuth'] == 'live-rps'

    def test_prefers_bing_anon_over_live(self) -> None:
        """Regression: live.com ANON must not replace Bing ANON in flat maps."""
        driver = _FakeDriver(
            cdp_cookies=[
                {'domain': '.live.com', 'name': 'ANON', 'value': 'live-anon'},
                {'domain': '.bing.com', 'name': 'ANON', 'value': 'bing-anon'},
                {'domain': '.bing.com', 'name': '_U', 'value': 'bing-u'},
            ],
        )
        cookies = driver_cookies(driver)
        assert cookies['ANON'] == 'bing-anon'
        assert cookies['_U'] == 'bing-u'

    def test_skips_disabled_mspauth_sentinel(self) -> None:
        driver = _FakeDriver(
            cdp_cookies=[
                {'domain': '.bing.com', 'name': 'MSPAuth', 'value': 'Disabled'},
                {'domain': '.bing.com', 'name': '_U', 'value': 'bing-u'},
            ],
        )
        records = driver_cookie_records(driver)
        assert all(r['name'] != 'MSPAuth' for r in records)
        assert driver_cookies(driver)['_U'] == 'bing-u'

    def test_records_keep_both_domains(self) -> None:
        driver = _FakeDriver(
            cdp_cookies=[
                {'domain': '.live.com', 'name': 'ANON', 'value': 'live-anon'},
                {'domain': '.bing.com', 'name': 'ANON', 'value': 'bing-anon'},
            ],
        )
        records = driver_cookie_records(driver)
        assert {(r['domain'], r['value']) for r in records} == {
            ('.live.com', 'live-anon'),
            ('.bing.com', 'bing-anon'),
        }

    def test_falls_back_to_page_cookies_when_cdp_unavailable(self) -> None:
        driver = _FakeDriver(
            cdp_cookies=[],
            page_cookies=[{'name': 'MUID', 'value': 'bing'}],
            cdp_error=RuntimeError('CDP unsupported'),
        )
        assert driver_cookies(driver) == {'MUID': 'bing'}
