# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Microsoft account login helpers for automated browsers."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Any

from selenium.common.exceptions import WebDriverException

from bing_rewards.browser import (
    chrome_driver,
    driver_cookie_records,
    edge_desktop_agent,
    edge_driver,
    edge_profile_dir,
    find_edge_binary,
    headless_profile_dir,
)
from bing_rewards.log import get_logger
from bing_rewards.options import cookies_location, tokens_location
from bing_rewards.rewards.http import (
    PANELFLYOUT_URL,
    RewardsHttp,
    RewardsHttpError,
    records_to_flat,
    save_cookies,
)
from bing_rewards.rewards.oauth import (
    acquire_access_token_via_driver,
    save_access_token,
)

if TYPE_CHECKING:
    from argparse import Namespace

log = get_logger('login')

SIGNED_OUT_LABELS = frozenset({'sign in', 'log in', 'anmelden', 'signin'})
REWARDS_HOME = 'https://rewards.bing.com/'
REWARDS_AUTH_LOGIN = 'https://rewards.bing.com/auth/login'
# Cookie markers useful for reportActivity / Bing; platform dapi/me needs OAuth.
AUTH_COOKIE_MARKERS = ('MSPAuth', 'MSPProf', 'MC1', '_U')
IDENTITY_WARMUP_URLS = (
    'https://login.live.com/',
    'https://account.microsoft.com/',
)
UNSUPPORTED_BROWSER_MARKERS = (
    'does not support your browser',
    'unterstützt ihren browser nicht',
    'rewards-dashboard unterstützt ihren browser nicht',
)


class LoginRequiredError(RuntimeError):
    """Raised when the persistent profile is not signed in to Microsoft."""


def bing_logged_in(driver: Any) -> bool:
    """Heuristic: is Bing logged in? Checks the account name header.

    Logged in: <span id="id_n">Lukas</span> (any non-sign-in text).
    Logged out: same element reads "Sign in"/"Anmelden" (or is missing).
    """
    try:
        name = driver.find_element('id', 'id_n').text.strip().lower()
    except WebDriverException:
        return False
    return bool(name) and name not in SIGNED_OUT_LABELS


def rewards_browser_unsupported(driver: Any) -> bool:
    """Return True when rewards.bing.com shows the unsupported-browser interstitial."""
    try:
        text = (driver.page_source or '').lower()
    except WebDriverException:
        return False
    return any(marker in text for marker in UNSUPPORTED_BROWSER_MARKERS)


def profile_dir_label(options: Namespace) -> str:
    """Short description of the profile dir used by Selenium runs."""
    return f'"{options.profile}" in {headless_profile_dir(options)}'


def panelflyout_signed_in(payload: object) -> bool:
    """Return True when a panelflyout JSON body shows an authenticated Rewards user."""
    if not isinstance(payload, dict):
        return False
    if payload.get('isRewardsUser') is True:
        return True
    user_info = payload.get('userInfo')
    if isinstance(user_info, dict) and user_info.get('isRewardsUser') is True:
        return True
    flyout = payload.get('flyoutResult')
    if isinstance(flyout, dict):
        status = flyout.get('userStatus')
        if isinstance(status, dict) and int(status.get('availablePoints') or 0) > 0:
            return True
        layout = flyout.get('layout')
        if isinstance(layout, dict):
            name = str(layout.get('layoutName') or '').lower()
            if name and name not in {'acquisition', 'bingsignedout'}:
                return True
    return False


def cookie_session_reachable(
    cookies: dict[str, str] | None = None,
    user_agent: str = '',
    *,
    cookie_records: list[dict[str, object]] | None = None,
) -> bool:
    """Return True when cookies authenticate Bing Rewards panelflyout.

    A bare HTTP 200 is not enough — signed-out flyouts also return 200 with
    ``isRewardsUser: false`` / Acquisition layout.
    """
    if not cookie_records and not cookies:
        return False
    http = RewardsHttp(
        cookies=cookies or {},
        cookie_records=cookie_records,
        user_agent=user_agent,
    )
    try:
        payload = http.json_get(PANELFLYOUT_URL)
    except RewardsHttpError as e:
        log.warning('Rewards cookie session check failed: %s', e)
        return False
    except Exception as e:  # noqa: BLE001 - network errors must not crash setup
        log.warning('Rewards cookie session check unavailable: %s', e)
        return False
    ok = panelflyout_signed_in(payload)
    if not ok:
        log.warning(
            'Panelflyout reached but Bing still looks signed out '
            '(isRewardsUser/Acquisition). Cookie domains may be wrong — '
            're-run --setup-login or refresh from the Edge login profile.'
        )
    return ok


# Backwards-compatible alias used by older tests.
rewards_session_reachable = cookie_session_reachable


def _prompt_continue(message: str) -> bool:
    """Ask the user to press Enter; return False when they cancel."""
    try:
        input(message)
    except (KeyboardInterrupt, EOFError):
        log.info('Login setup cancelled.')
        return False
    return True


def _warm_identity_session(driver: Any, load_delay: float) -> None:
    """Hit identity hosts so CDP can export live.com / microsoft.com cookies."""
    for url in IDENTITY_WARMUP_URLS:
        log.info('Warming Rewards session via %s', url)
        with contextlib.suppress(WebDriverException):
            driver.get(url)
            time.sleep(max(load_delay, 1.5))


def _export_cookie_records(driver: Any, user_agent: str) -> list[dict[str, object]]:
    """Export domain-aware cookies; warn when Bing Rewards session looks signed out."""
    records = driver_cookie_records(driver)
    flat = records_to_flat(records)
    missing = [name for name in AUTH_COOKIE_MARKERS if name not in flat]
    if missing:
        log.warning(
            'Cookie export is missing some markers (%s); '
            'reportActivity may still work if Bing/_U is present.',
            ', '.join(missing),
        )
    if records and not cookie_session_reachable(flat, user_agent, cookie_records=records):
        log.warning(
            'Panelflyout cookie check failed; continuing to OAuth — '
            'platform APIs use Bearer. Earn/explore still need a Bing-signed '
            'panelflyout session (domain-aware cookies).'
        )
    return records


def refresh_cookies_from_login_profile(options: Namespace) -> list[dict[str, object]]:
    """Re-export cookies from the dedicated Edge/Chrome login profile (headless).

    Used when a legacy flat ``cookies.json`` cannot authenticate panelflyout but
    the interactive login profile is still signed in.
    """
    edge_binary = find_edge_binary()
    use_edge = edge_binary is not None
    agent = '' if use_edge else (edge_desktop_agent(None) or options.desktop_agent)
    driver_cm = (
        edge_driver(options, agent, headed=False)
        if use_edge
        else chrome_driver(options, agent or options.desktop_agent, headed=False)
    )
    with driver_cm as driver:
        driver.get('https://www.bing.com/')
        time.sleep(max(getattr(options, 'load_delay', 1.0), 1.5))
        records = driver_cookie_records(driver)
    if records:
        save_cookies(records, cookies_location())
        log.info('Refreshed domain-aware cookies from the login profile (%d).', len(records))
    return records


def setup_login(options: Namespace) -> int:  # noqa: PLR0911, PLR0915
    """One-time login: dedicated Edge/Chrome profile, cookies + OAuth Bearer.

    Platform ``dapi/me`` (used by ``--points`` / ``--earn``) requires an OAuth
    access token. Session cookies are still saved for Bing ``reportActivity``.
    """
    edge_binary = find_edge_binary()
    use_edge = edge_binary is not None
    agent = '' if use_edge else (edge_desktop_agent(None) or options.desktop_agent)
    profile_dir = edge_profile_dir(options) if use_edge else headless_profile_dir(options)
    browser_name = 'Edge' if use_edge else 'Chrome'

    if use_edge:
        log.info('Opening Microsoft Edge for login (profile dir: %s).', profile_dir)
    else:
        log.warning(
            'Microsoft Edge not found; falling back to Chrome. '
            'If rewards.bing.com says the browser is unsupported, install Edge '
            'and re-run --setup-login.'
        )
        log.info('Opening Chrome (profile dir: %s).', profile_dir)

    log.info(
        '1) Sign into Microsoft on Bing / rewards.bing.com/auth/login. '
        '2) After Enter we open the Rewards home, then acquire an OAuth token '
        'for the platform API (dapi/me is an API — do not open it as a webpage).'
    )

    driver_cm = (
        edge_driver(options, agent, headed=True)
        if use_edge
        else chrome_driver(options, agent or options.desktop_agent, headed=True)
    )

    try:
        with driver_cm as driver:
            driver.get(REWARDS_AUTH_LOGIN)
            time.sleep(options.load_delay)
            if not _prompt_continue(
                'Press Enter HERE after you are signed into Microsoft Rewards '
                '(account / points visible)... '
            ):
                return 1

            # Prefer Bing header check when we land on bing.com; otherwise rely
            # on the Rewards page not showing a signed-out interstitial.
            driver.get('https://www.bing.com')
            time.sleep(options.load_delay)
            if not bing_logged_in(driver):
                log.warning(
                    'Bing still looks logged out. Complete sign-in in the %s window '
                    'and re-run --setup-login.',
                    browser_name,
                )
                return 1

            log.info('Opening %s ...', REWARDS_HOME)
            driver.get(REWARDS_HOME)
            time.sleep(max(options.load_delay, 2.0))
            if rewards_browser_unsupported(driver):
                log.warning(
                    'rewards.bing.com looks like the unsupported-browser interstitial. '
                    'Continuing — finish sign-in if the dashboard is actually visible.'
                )

            check_ua = agent or options.desktop_agent
            with contextlib.suppress(WebDriverException):
                check_ua = driver.execute_script('return navigator.userAgent;') or check_ua

            # Capture Bing-scoped cookies from www.bing.com before live.com warmup
            # overwrites same-named values in a flat map. Domain-aware records keep both.
            driver.get('https://www.bing.com/')
            time.sleep(max(options.load_delay, 1.5))
            records = _export_cookie_records(driver, check_ua)
            if not records:
                log.warning(
                    'No cookies exported yet. Finish sign-in on rewards.bing.com, then press Enter.'
                )
                if not _prompt_continue(
                    'Press Enter HERE after rewards.bing.com shows your points... '
                ):
                    return 1
                driver.get(REWARDS_HOME)
                time.sleep(max(options.load_delay, 2.0))
                driver.get('https://www.bing.com/')
                time.sleep(max(options.load_delay, 1.5))
                records = _export_cookie_records(driver, check_ua)

            if not records:
                log.error('Still no cookies to export from the %s profile.', browser_name)
                return 1

            cookie_path = cookies_location()
            save_cookies(records, cookie_path)
            log.info(
                'Session cookies saved to %s (%d domain-aware record(s)).',
                cookie_path,
                len(records),
            )

            try:
                token = acquire_access_token_via_driver(driver, user_agent=check_ua)
            except RewardsHttpError as e:
                log.error('OAuth token acquisition failed: %s', e)
                log.error(
                    'Cookies were saved, but --points / --earn need a Bearer token. '
                    'Re-run --setup-login and complete any Microsoft consent prompts.'
                )
                return 1

            token_path = save_access_token(token, tokens_location())
            log.info('OAuth access token saved to %s.', token_path)
            log.info('Login looks good! Cookies + Bearer token are ready for --earn / --points.')
            return 0
    except Exception as e:  # noqa: BLE001 - selenium raises many exception types
        log.error('Could not open the login window: %s', e)
        return 1
