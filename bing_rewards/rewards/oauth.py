# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""OAuth access-token helpers for Microsoft Rewards platform APIs.

Mirrors the public client used by Microsoft-Rewards-Script (MobileAccessLogin):
``dapi/me`` on ``prod.rewardsplatform.microsoft.com`` expects
``Authorization: Bearer <token>``, not session cookies alone.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from bing_rewards.log import get_logger
from bing_rewards.options import tokens_location
from bing_rewards.rewards.http import RewardsHttp, RewardsHttpError

log = get_logger('rewards.oauth')

# Public MSA client used by the Rewards desktop/mobile apps (not a secret).
OAUTH_CLIENT_ID = '0000000040170455'
OAUTH_SCOPE = 'service::prod.rewardsplatform.microsoft.com::MBI_SSL'
OAUTH_AUTHORIZE_URL = 'https://login.live.com/oauth20_authorize.srf'
OAUTH_REDIRECT_URI = 'https://login.live.com/oauth20_desktop.srf'
OAUTH_TOKEN_URL = 'https://login.microsoftonline.com/consumers/oauth2/v2.0/token'

# Prefer refreshing a bit before absolute expiry.
_EXPIRY_SKEW_S = 120


@dataclass
class AccessToken:
    """Bearer token for Rewards platform APIs."""

    access_token: str
    expires_at: float = 0.0  # unix seconds; 0 = unknown / treat as session-only

    @property
    def expired(self) -> bool:
        if not self.access_token:
            return True
        if self.expires_at <= 0:
            return False
        return time.time() >= (self.expires_at - _EXPIRY_SKEW_S)

    def to_dict(self) -> dict[str, object]:
        return {
            'access_token': self.access_token,
            'expires_at': self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: object) -> AccessToken | None:
        if not isinstance(data, dict):
            return None
        token = str(data.get('access_token') or '').strip()
        if not token:
            return None
        try:
            expires_at = float(data.get('expires_at') or 0)
        except (TypeError, ValueError):
            expires_at = 0.0
        return cls(access_token=token, expires_at=expires_at)


def build_authorize_url(*, login_hint: str = '', state: str | None = None) -> str:
    """Build the live.com authorize URL that yields a desktop redirect with ``code``."""
    params = {
        'response_type': 'code',
        'client_id': OAUTH_CLIENT_ID,
        'redirect_uri': OAUTH_REDIRECT_URI,
        'scope': OAUTH_SCOPE,
        'state': state or secrets.token_hex(16),
        'access_type': 'offline_access',
    }
    if login_hint:
        params['login_hint'] = login_hint
    return f'{OAUTH_AUTHORIZE_URL}?{urlencode(params)}'


def extract_oauth_code(url: str) -> str:
    """Return the ``code`` query param from an ``oauth20_desktop.srf`` redirect URL."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return ''
    if parsed.path.lower() != '/oauth20_desktop.srf':
        return ''
    values = parse_qs(parsed.query).get('code') or []
    return values[0] if values else ''


def exchange_code_for_token(
    code: str,
    *,
    http: RewardsHttp | None = None,
    user_agent: str = '',
) -> AccessToken:
    """Exchange an authorization code for a Bearer access token."""
    if not code:
        raise RewardsHttpError('OAuth code is empty')

    client = http or RewardsHttp(user_agent=user_agent)
    body = {
        'grant_type': 'authorization_code',
        'client_id': OAUTH_CLIENT_ID,
        'code': code,
        'redirect_uri': OAUTH_REDIRECT_URI,
        'scope': OAUTH_SCOPE,
    }
    resp = client.post(OAUTH_TOKEN_URL, data=body)
    if not 200 <= resp.status < 300:  # noqa: PLR2004
        raise RewardsHttpError(f'{OAUTH_TOKEN_URL} returned HTTP {resp.status}')
    try:
        payload = json.loads(resp.data.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as e:
        raise RewardsHttpError(f'{OAUTH_TOKEN_URL} returned invalid JSON: {e}') from e
    if not isinstance(payload, dict):
        raise RewardsHttpError(f'{OAUTH_TOKEN_URL} returned unexpected JSON shape')

    token = str(payload.get('access_token') or '').strip()
    if not token:
        error = payload.get('error') or 'unknown_error'
        description = payload.get('error_description') or 'No access_token in response'
        raise RewardsHttpError(f'OAuth token exchange failed: {error} ({description})')

    expires_at = 0.0
    try:
        expires_in = float(payload.get('expires_in') or 0)
    except (TypeError, ValueError):
        expires_in = 0.0
    if expires_in > 0:
        expires_at = time.time() + expires_in

    return AccessToken(access_token=token, expires_at=expires_at)


def save_access_token(token: AccessToken, path: str | Path | None = None) -> Path:
    """Persist an access token (chmod 600). Returns the path written."""
    p = Path(path) if path else tokens_location()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('w', encoding='utf-8') as f:
        json.dump(token.to_dict(), f, indent=2)
    try:
        p.chmod(0o600)
    except OSError:
        log.debug('Could not set restrictive permissions on %s', p)
    return p


def load_access_token(path: str | Path | None = None) -> AccessToken | None:
    """Load a previously saved access token, or ``None`` if missing/invalid/expired."""
    p = Path(path) if path else tokens_location()
    if not p.is_file():
        return None
    if os.name == 'posix':
        mode = stat.S_IMODE(p.stat().st_mode)
        if mode & 0o077:
            raise ValueError(
                f'token file {p} is readable by others ({oct(mode)}); '
                'chmod 600 it or use a more private location'
            )
    with p.open('r', encoding='utf-8') as f:
        data = json.load(f)
    token = AccessToken.from_dict(data)
    if token is None or token.expired:
        return None
    return token


def acquire_access_token_via_driver(
    driver: Any,
    *,
    login_hint: str = '',
    user_agent: str = '',
    timeout_s: float = 60.0,
) -> AccessToken:
    """Drive the already-signed-in browser through the desktop OAuth redirect flow."""
    authorize = build_authorize_url(login_hint=login_hint)
    log.info('Starting OAuth authorize flow for Rewards platform token...')
    driver.get(authorize)

    deadline = time.time() + timeout_s
    code = ''
    while time.time() < deadline:
        current = ''
        try:
            current = driver.current_url or ''
        except Exception:  # noqa: BLE001 - selenium raises many types
            time.sleep(0.5)
            continue
        code = extract_oauth_code(current)
        if code:
            break
        # Error redirect still lands on oauth20_desktop.srf without a code.
        if '/oauth20_desktop.srf' in current.lower() and 'error=' in current.lower():
            raise RewardsHttpError(
                f'OAuth authorize returned an error at {current.split("?", 1)[0]}'
            )
        time.sleep(0.5)

    if not code:
        raise RewardsHttpError(
            'Timed out waiting for OAuth redirect (oauth20_desktop.srf?code=...). '
            'Complete any Microsoft prompts in the browser window and retry --setup-login.'
        )

    return exchange_code_for_token(code, user_agent=user_agent)
