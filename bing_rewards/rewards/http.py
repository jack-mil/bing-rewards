# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Small HTTP client for the Microsoft Rewards endpoints.

Uses :mod:`urllib3` (a transitive dependency of :mod:`selenium`) so no new
package is introduced.  All requests carry the cookies extracted from a live
Selenium session (or a saved cookie file) so the Microsoft session is reused.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import urllib3
from urllib3.util.retry import Retry

from bing_rewards.log import get_logger

log = get_logger('rewards.http')

# Cookie names that must stay Bing-scoped when flattening for legacy callers.
_BING_SCOPED_NAMES = frozenset(
    {
        'ANON',
        'NAP',
        '_U',
        'MUID',
        'MUIDB',
        '.MSA.Auth',
        'WLSSC',
        'rn_S',
        'rn_SID',
        'MSFPC',
    }
)
# Cookie names that prefer live.com identity hosts when flattening.
_LIVE_SCOPED_NAMES = frozenset({'MSPAuth', 'MSPProf', 'RPSSecAuth'})
_DISABLED_SENTINELS = frozenset({'disabled', 'Disabled', 'DISABLED'})

REWARDS_ORIGIN = 'https://rewards.bing.com'
PLATFORM_ORIGIN = 'https://prod.rewardsplatform.microsoft.com'
BING_ORIGIN = 'https://www.bing.com'

# Cookie-era bitmask (legacy). Prefer EDGE_DAPI_ME_URL with a Bearer token.
DAPI_ME_URL = f'{PLATFORM_ORIGIN}/dapi/me?channel=&options=613'
# Edge desktop profile/promotions shape used by Microsoft-Rewards-Script.
EDGE_DAPI_ME_URL = f'{PLATFORM_ORIGIN}/dapi/me?channel=edge&options=Profile,Promotions'
# Bing flyout carries daily set / explore cards (needs Bing-scoped session cookies).
PANELFLYOUT_URL = (
    f'{BING_ORIGIN}/rewards/panelflyout/getuserinfo?channel=BingFlyout&partnerId=BingRewards'
)
GETUSERINFO_URL = f'{REWARDS_ORIGIN}/api/getuserinfo'
# Browserless search-activity reporting endpoint used by --backend api.
REPORT_ACTIVITY_URL = f'{BING_ORIGIN}/rewardsapp/reportActivity'

HEADERS_JSON = {
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'en-US,en;q=0.9',
}

# Platform API headers expected alongside Bearer (Edge desktop partner).
EDGE_PLATFORM_HEADERS = {
    'X-Rewards-AppId': 'EdgeDesktop',
    'X-Rewards-PartnerId': 'EdgeHub',
}

# Headers urllib3 / the stack owns; never set them manually (except Cookie,
# which we inject after sanitizing). Origin/Referer are allowed — Bing Rewards
# panelflyout requires a same-site Origin or it returns a signed-out flyout.
BROWSER_OWNED_HEADERS = frozenset(
    {
        'accept-charset',
        'accept-encoding',
        'access-control-request-headers',
        'access-control-request-method',
        'connection',
        'content-length',
        'cookie',
        'date',
        'dnt',
        'expect',
        'host',
        'keep-alive',
        'permissions-policy',
        'te',
        'trailer',
        'transfer-encoding',
        'upgrade',
        'user-agent',
        'via',
    }
)


class RewardsHttpError(RuntimeError):
    """Raised when a Rewards endpoint returns an error status."""


def _sanitize_headers(headers: dict[str, str]) -> dict[str, str]:
    """Drop browser-owned headers urllib3 must not set."""
    return {k: v for k, v in headers.items() if k.lower() not in BROWSER_OWNED_HEADERS}


def _read_cookie_file(path: str | Path) -> object:
    """Read and permission-check a cookie JSON file; return the parsed payload."""
    # Keep an existing Path concrete type (e.g. pytest's tmp_path on Windows)
    # so tests can mock ``os.name == 'posix'`` without forcing PosixPath.
    p = path if isinstance(path, Path) else Path(path)
    if os.name == 'posix':
        mode = stat.S_IMODE(os.stat(os.fspath(p)).st_mode)  # noqa: PTH116
        if mode & 0o077:
            raise ValueError(
                f'cookie file {p} is readable by others ({oct(mode)}); '
                'chmod 600 it or use a more private location'
            )
    with p.open('r', encoding='utf-8') as f:
        return json.load(f)


def _normalize_record(item: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one cookie record; raises KeyError if name/value missing."""
    name = str(item['name'])
    value = str(item['value'])
    return {
        'name': name,
        'value': value,
        'domain': str(item.get('domain') or ''),
        'path': str(item.get('path') or '/'),
        'secure': bool(item.get('secure', False)),
        'httpOnly': bool(item.get('httpOnly', False)),
    }


def _domain_rank(domain: str, *, prefer_bing: bool) -> int:
    """Lower is better when collapsing same-named cookies for legacy flat maps."""
    host = domain.lower().lstrip('.')
    order = (
        ('bing.com', 'live.com', 'microsoftonline.com', 'microsoft.com', 'msn.com')
        if prefer_bing
        else ('live.com', 'microsoftonline.com', 'microsoft.com', 'bing.com', 'msn.com')
    )
    for index, suffix in enumerate(order):
        if host == suffix or host.endswith(f'.{suffix}'):
            return index
    return len(order)


def records_to_flat(records: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Collapse domain-aware records to name→value for legacy callers.

    Bing session cookies (ANON/NAP/_U/…) prefer ``.bing.com``. MSA identity
    cookies prefer ``.live.com``. Sentinel values like ``MSPAuth=Disabled``
    lose to any non-sentinel value.
    """
    best: dict[str, tuple[int, str]] = {}
    for raw in records:
        try:
            record = _normalize_record(raw)
        except KeyError:
            continue
        name = record['name']
        value = record['value']
        if value in _DISABLED_SENTINELS:
            # Keep only if nothing better exists yet.
            if name in best:
                continue
            rank = 100
        else:
            prefer_bing = name in _BING_SCOPED_NAMES or name not in _LIVE_SCOPED_NAMES
            if name in _LIVE_SCOPED_NAMES:
                prefer_bing = False
            rank = _domain_rank(record['domain'], prefer_bing=prefer_bing)
        prev = best.get(name)
        if prev is None or rank < prev[0]:
            best[name] = (rank, value)
    return {name: value for name, (_rank, value) in best.items()}


def cookie_matches_url(record: Mapping[str, Any], url: str) -> bool:
    """Return True when ``record`` should be sent to ``url`` (browser-ish rules)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or '').lower()
    path = parsed.path or '/'
    domain = str(record.get('domain') or '')
    cookie_path = str(record.get('path') or '/') or '/'
    name = str(record.get('name') or '')

    # Legacy flat cookies (no domain) are sent everywhere.
    if not host or not domain:
        return bool(host) or not domain

    domain_host = domain.lower().lstrip('.')
    host_ok = host == domain_host or host.endswith(f'.{domain_host}')
    if name.startswith('__Host-'):
        host_ok = (not domain.startswith('.')) and domain_host == host
    if not host_ok:
        return False

    if cookie_path == '/':
        return True
    prefix = cookie_path if cookie_path.endswith('/') else f'{cookie_path}/'
    return path == cookie_path or path.startswith(prefix)


def cookies_header_for_url(records: Sequence[Mapping[str, Any]], url: str) -> str:
    """Build a Cookie header with only the records that match ``url``."""
    matched: list[dict[str, Any]] = []
    for raw in records:
        try:
            record = _normalize_record(raw)
        except KeyError:
            continue
        if record['value'] in _DISABLED_SENTINELS and record['name'] in _LIVE_SCOPED_NAMES:
            continue
        if cookie_matches_url(record, url):
            matched.append(record)

    # Prefer the most specific domain (longest) then longest path per name.
    chosen: dict[str, dict[str, Any]] = {}
    for record in matched:
        name = record['name']
        prev = chosen.get(name)
        if prev is None:
            chosen[name] = record
            continue
        prev_dom = str(prev.get('domain') or '')
        cur_dom = str(record.get('domain') or '')
        if len(cur_dom) > len(prev_dom) or (
            len(cur_dom) == len(prev_dom)
            and len(str(record.get('path') or '/')) > len(str(prev.get('path') or '/'))
        ):
            chosen[name] = record
    return '; '.join(f'{name}={rec["value"]}' for name, rec in chosen.items())


def load_cookie_records(path: str | Path) -> list[dict[str, Any]]:
    """Load domain-aware cookie records (list) or synthesize from a legacy dict."""
    data = _read_cookie_file(path)
    if isinstance(data, dict):
        # Legacy flat map: no domain → sent to every host (old behaviour).
        return [
            {
                'name': str(k),
                'value': str(v),
                'domain': '',
                'path': '/',
                'secure': False,
                'httpOnly': False,
            }
            for k, v in data.items()
        ]
    if not isinstance(data, list):
        raise TypeError(f'cookie file {path} must contain a JSON object or list of objects')
    records: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            raise TypeError(f'cookie file {path} contains a non-object entry')
        try:
            records.append(_normalize_record(item))
        except KeyError as e:
            raise ValueError(f'cookie file {path} entry missing required key: {e}') from e
    return records


def load_cookies(path: str | Path) -> dict[str, str]:
    """Load cookies from a JSON file written by :func:`save_cookies`.

    Cookie files are session-equivalent credentials.  On POSIX we refuse to
    read files that are group- or world-readable; on Windows we proceed and
    let the OS ACLs enforce access.

    Prefer :func:`load_cookie_records` for HTTP calls that must preserve Bing
    vs live.com cookie domains.
    """
    records = load_cookie_records(path)
    # Legacy dict files stay as a plain flat map.
    data = _read_cookie_file(path)
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items()}
    return records_to_flat(records)


def save_cookies(
    cookies: Mapping[str, str] | Sequence[Mapping[str, Any]],
    path: str | Path,
) -> None:
    """Persist cookies to a JSON file.

    Accepts either a legacy name→value map or a sequence of domain-aware
    records (preferred). The file is session-equivalent credential material:
    treat it like a password (chmod 600, never commit to git).
    """
    p = Path(path)
    if isinstance(cookies, Mapping):
        data: object = dict(cookies)
    else:
        data = [_normalize_record(item) for item in cookies]
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)
    try:
        p.chmod(0o600)
    except OSError:
        log.debug('Could not set restrictive permissions on %s', p)


class RewardsHttp:
    """Thin wrapper around urllib3 for the Rewards endpoints."""

    def __init__(
        self,
        cookies: dict[str, str] | None = None,
        user_agent: str = '',
        timeout_s: float = 15.0,
        access_token: str = '',
        cookie_records: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        self._http = urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=5.0, read=timeout_s),
            retries=Retry(
                total=3,
                backoff_factor=0.5,
                status_forcelist=[429, 500, 502, 503, 504],
                redirect=5,
            ),
            headers={'User-Agent': user_agent} if user_agent else None,
        )
        if cookie_records:
            self.cookie_records = [_normalize_record(r) for r in cookie_records]
            self.cookies = records_to_flat(self.cookie_records)
        else:
            self.cookies = dict(cookies or {})
            # Legacy flat cookies: empty domain matches every host.
            self.cookie_records = [
                {
                    'name': str(k),
                    'value': str(v),
                    'domain': '',
                    'path': '/',
                    'secure': False,
                    'httpOnly': False,
                }
                for k, v in self.cookies.items()
            ]
        self.access_token = (access_token or '').strip()

    @property
    def cookie_header(self) -> str:
        """Legacy flat Cookie header (all cookies). Prefer per-URL headers."""
        return '; '.join(f'{k}={v}' for k, v in self.cookies.items()) if self.cookies else ''

    def cookie_header_for(self, url: str) -> str:
        """Cookie header filtered to cookies that match ``url``."""
        return cookies_header_for_url(self.cookie_records, url)

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str | None = None,
        query_params: dict[str, str] | None = None,
    ) -> urllib3.HTTPResponse:
        merged = dict(HEADERS_JSON)
        # Match Origin/Referer to the request host. A fixed rewards.bing.com Origin
        # on www.bing.com panelflyout makes Bing treat the session as signed out.
        try:
            parsed = urlparse(url)
            if parsed.scheme and parsed.netloc:
                origin = f'{parsed.scheme}://{parsed.netloc}'
                merged['Origin'] = origin
                merged['Referer'] = f'{origin}/'
        except ValueError:
            pass
        if self.access_token and PLATFORM_ORIGIN in url:
            merged['Authorization'] = f'Bearer {self.access_token}'
            merged.update(EDGE_PLATFORM_HEADERS)
            merged.setdefault('Origin', REWARDS_ORIGIN)
            merged.setdefault('Referer', f'{REWARDS_ORIGIN}/')
        if headers:
            merged.update(_sanitize_headers(headers))
        merged = _sanitize_headers(merged)
        # Inject Cookie after sanitize — 'cookie' is browser-owned and would be
        # stripped above (that bug made panelflyout always look signed out).
        cookie_header = self.cookie_header_for(url)
        if cookie_header:
            merged['Cookie'] = cookie_header

        encoded_body: bytes | None = None
        if body is not None:
            encoded_body = body if isinstance(body, bytes) else body.encode('utf-8')
            merged.setdefault('Content-Type', 'application/x-www-form-urlencoded')

        if query_params:
            url = (
                f'{url}&{urlencode(query_params)}'
                if '?' in url
                else f'{url}?{urlencode(query_params)}'
            )

        log.debug('%s %s', method, url)
        return self._http.request(method, url, headers=merged, body=encoded_body)

    def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
    ) -> urllib3.HTTPResponse:
        return self._request('GET', url, headers=headers, query_params=query_params)

    def post(
        self,
        url: str,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
    ) -> urllib3.HTTPResponse:
        body = None
        if data:
            body = '&'.join(f'{k}={v}' for k, v in data.items())
        return self._request('POST', url, headers=headers, body=body, query_params=query_params)

    def json_get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
    ) -> object:
        """GET and parse JSON, raising :class:`RewardsHttpError` on non-2xx."""
        resp = self.get(url, headers=headers, query_params=query_params)
        if not 200 <= resp.status < 300:  # noqa: PLR2004 - HTTP 2xx range check
            raise RewardsHttpError(f'{url} returned HTTP {resp.status}')
        try:
            return json.loads(resp.data.decode('utf-8'))
        except (ValueError, UnicodeDecodeError) as e:
            raise RewardsHttpError(f'{url} returned invalid JSON: {e}') from e
