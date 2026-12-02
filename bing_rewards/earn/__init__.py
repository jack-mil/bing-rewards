# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Earn automation on dashboard JSON (Phase 3).

Replaces the DOM-scraping ``earn.py`` with a clean-room, HTTP-driven earn
client that reads Bing panelflyout / platform dashboard snapshots, parses
daily-set and explore offers, and completes reportable ones via the
``reportActivity`` endpoint — no browser required for the activities.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from bing_rewards.earn.client import EarnClient
from bing_rewards.earn.dashboard import SOURCE_EXPLORE_ON_BING, parse_earn_offers
from bing_rewards.earn.models import EarnOffer, EarnReport
from bing_rewards.log import get_logger
from bing_rewards.login import panelflyout_signed_in, refresh_cookies_from_login_profile
from bing_rewards.options import cookies_location
from bing_rewards.rewards.http import (
    DAPI_ME_URL,
    EDGE_DAPI_ME_URL,
    PANELFLYOUT_URL,
    RewardsHttp,
    load_cookie_records,
    records_to_flat,
)
from bing_rewards.rewards.oauth import load_access_token

if TYPE_CHECKING:
    from argparse import Namespace

log = get_logger('earn')

SKIP_TITLE_MARKERS = (
    'edge-browsing',
    'edge browsing',
    'edge herunter',
    'download edge',
    'microsoft edge',
    'bing-app',
    'bing app',
)

# Sweepstakes / spend-points / partner punchcards — never "Auf Bing erkunden".
SKIP_SPEND_OR_SWEEP_MARKERS = (
    'gewinnspiel',
    'gewinnspiel-teilnahme',
    'sweepstake',
    'sweepstakes',
    'you could win',
    'bonus entries',
    'bonus entry',
    'more entries',
    'prize could',
    'one search away',
    'drive away happy',
    'score 10 bonus',
    'referral',
    'referrals',
    'sea of thieves',
    'game pass',
    'discord nitro',
    'spotify',
    'punchcard',
    'epl december',
    'claim sea of',
    'claim xbox',
)


def is_explore_on_bing(offer: EarnOffer) -> bool:
    """True for Auf-Bing-erkunden cards (flyout ``exploreOnBingPromotions``)."""
    if offer.source == SOURCE_EXPLORE_ON_BING:
        return True
    # Legacy / untagged payloads: only accept explicit explore markers.
    markers = f'{offer.offer_id} {offer.title} {offer.destination_url}'.lower()
    compact = markers.replace('_', '').replace('-', '').replace(' ', '')
    if 'exploreonbing' in compact:
        return True
    return 'rwautoflyout=exb' in markers.replace(' ', '')


def is_spend_or_sweepstake(offer: EarnOffer) -> bool:
    """True for sweepstakes / entry / partner promo cards that are not explore."""
    low = f'{offer.title} {offer.description} {offer.destination_url} {offer.offer_id}'.lower()
    return any(m in low for m in SKIP_SPEND_OR_SWEEP_MARKERS)


def _filter_offers(
    offers: list[EarnOffer],
    options: Namespace,
) -> tuple[list[EarnOffer], list[str]]:
    """Apply --daily-set-only / --explore-only and skip non-auto-completable.

    ``--explore-only`` keeps only Auf-Bing-erkunden (``exploreOnBingPromotions``),
    not "Weiter verdienen" / sweepstakes / partner punchcards.

    Returns ``(filtered_offers, skipped_messages)`` without mutating any
    external state.
    """
    daily_only = bool(getattr(options, 'daily_set_only', False))
    explore_only = bool(getattr(options, 'explore_only', False))
    filtered: list[EarnOffer] = []
    skipped: list[str] = []

    for offer in offers:
        low = f'{offer.title} {offer.destination_url}'.lower()
        if any(m in low for m in SKIP_TITLE_MARKERS):
            skipped.append(f'{offer.title} (not auto-completable)')
            continue
        if is_spend_or_sweepstake(offer):
            skipped.append(f'{offer.title} (sweepstake/spend)')
            continue
        if explore_only and not is_explore_on_bing(offer):
            skipped.append(f'{offer.title} (not explore-on-bing)')
            continue
        # Explore tiles always award points; 0-pt partner/entry cards are not
        # "Auf Bing erkunden" even if they share a urlreward type.
        if explore_only and offer.points_max <= 0 and offer.points_remaining <= 0:
            skipped.append(f'{offer.title} (no explore points)')
            continue
        if (
            daily_only
            and offer.offer_type not in ('urlreward', 'quiz', 'poll')
            and 'daily' not in low
        ):
            skipped.append(f'{offer.title} (not daily set)')
            continue
        filtered.append(offer)
    return filtered, skipped


def _load_records(options: Namespace) -> tuple[list[dict[str, Any]], str | None]:
    """Load domain-aware cookie records; return ``(records, error)``."""
    explicit = getattr(options, 'cookies_file', None)
    cookies_file = explicit if explicit else str(cookies_location())
    try:
        return load_cookie_records(cookies_file), None
    except (OSError, ValueError, TypeError) as e:
        return [], (
            f'--earn needs session cookies: run --setup-login or pass --cookies-file <path> ({e})'
        )


def _fetch_dashboard_payload(
    http: RewardsHttp,
    options: Namespace,
) -> object | None:
    """Fetch offer-bearing JSON: panelflyout first, then platform dapi/me."""
    # 1) Bing panelflyout has daily set + explore (needs Bing-scoped cookies).
    try:
        flyout = http.json_get(PANELFLYOUT_URL)
        if panelflyout_signed_in(flyout):
            return flyout
        log.warning('Panelflyout is signed out; refreshing cookies from the login profile…')
        records = refresh_cookies_from_login_profile(options)
        if records:
            http.cookie_records = list(records)
            http.cookies = records_to_flat(records)
            flyout = http.json_get(PANELFLYOUT_URL)
            if panelflyout_signed_in(flyout):
                return flyout
        log.warning('Panelflyout still signed out after refresh; trying platform API.')
    except Exception as e:  # noqa: BLE001 - network is flaky
        log.debug('panelflyout fetch failed: %s', e)

    # 2) Platform Bearer dashboard (promotions envelope / options=613).
    last_error: Exception | None = None
    raw: object | None = None
    try:
        raw = http.json_get(DAPI_ME_URL)
    except Exception as e:  # noqa: BLE001
        last_error = e
        log.debug('dashboard fetch via %s failed: %s', DAPI_ME_URL, e)
        try:
            raw = http.json_get(EDGE_DAPI_ME_URL)
            last_error = None
        except Exception as e2:  # noqa: BLE001
            last_error = e2
            log.debug('dashboard fetch via %s failed: %s', EDGE_DAPI_ME_URL, e2)
    if raw is not None:
        return raw
    if last_error is not None:
        log.warning('Could not fetch raw dashboard: %s', last_error)
    return None


def run_earn(options: Namespace) -> EarnReport:
    """Discover and complete earn activities from the dashboard JSON.

    Returns an :class:`EarnReport`.  Never raises: network/parse failures are
    logged and the affected offers are counted as failed.
    """
    report = EarnReport()

    records, error = _load_records(options)
    if error:
        report.failed.append(error)
        log.error(error)
        return report

    token = load_access_token()
    access_token = token.access_token if token else ''
    if not access_token:
        log.warning(
            'No OAuth Bearer token found; platform dapi/me fallback will not work. '
            'Run --setup-login if panelflyout alone is insufficient.'
        )

    http = RewardsHttp(
        cookie_records=records,
        user_agent=getattr(options, 'desktop_agent', ''),
        access_token=access_token,
    )

    raw = _fetch_dashboard_payload(http, options)
    if raw is None:
        report.failed.append('dashboard raw: unavailable (panelflyout + dapi/me failed)')
        return report

    offers = parse_earn_offers(raw)
    log.info('Found %d earnable offer(s) on the dashboard.', len(offers))

    offers, skipped = _filter_offers(offers, options)
    report.skipped.extend(skipped)
    log.info('%d offer(s) remain after filtering.', len(offers))
    show_skips = bool(
        getattr(options, 'explore_only', False) or getattr(options, 'daily_set_only', False)
    )
    if show_skips and skipped:
        # Summarize by reason so --explore-only does not dump 20+ skip lines.
        reason_counts: dict[str, int] = {}
        for message in skipped:
            reason = message.rsplit(' (', 1)[-1].rstrip(')') if ' (' in message else message
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
            log.debug('skipped offer: %s', message)
        summary = ', '.join(f'{count} {reason}' for reason, count in sorted(reason_counts.items()))
        log.info('skipped %d offer(s): %s', len(skipped), summary)
    else:
        for message in skipped:
            log.debug('skipped offer: %s', message)
    for offer in offers:
        log.debug(
            'offer: %s | type=%s | reportable=%s',
            offer.title,
            offer.offer_type,
            offer.is_reportable,
        )

    earn_client = EarnClient(
        http=http,
        user_agent=getattr(options, 'desktop_agent', ''),
        earn_delay=getattr(options, 'earn_delay', None),
    )
    dryrun = bool(getattr(options, 'dryrun', False))
    result = earn_client.run(iter(offers), dryrun=dryrun)

    report.completed.extend(result.completed)
    report.skipped.extend(result.skipped)
    report.failed.extend(result.failed)
    report.points_earned += result.points_earned
    return report
