# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Parse earn offers from Rewards dashboard / panelflyout payloads (Phase 3).

Supports:
- Legacy ``dapi/me`` shapes with ``dailySetPromotions`` / ``morePromotions``
- Bing panelflyout ``flyoutResult`` (daily set + explore cards)
- Platform Bearer envelope ``{code, response:{promotions:[{name, attributes}]}}``
"""

from __future__ import annotations

import re
from typing import Any

from bing_rewards.earn.models import EarnOffer
from bing_rewards.util import _as_mapping, _first_int

_POINTS_RE = re.compile(r'(\d+)\s*pts?', re.IGNORECASE)

SOURCE_EXPLORE_ON_BING = 'explore_on_bing'
SOURCE_MORE = 'more'
SOURCE_DAILY_SET = 'daily_set'
SOURCE_PLATFORM = 'platform'


def _parse_points(text: str) -> int:
    m = _POINTS_RE.search(text or '')
    return int(m.group(1)) if m else 0


def _attr(data: dict[str, Any], *keys: str) -> object:
    """Read a key from ``data`` or nested ``attributes`` (case-insensitive)."""
    attributes = _as_mapping(data.get('attributes'))
    lower_attrs = {str(k).lower(): v for k, v in attributes.items()}
    for key in keys:
        if key in data and data[key] not in (None, ''):
            return data[key]
        if key in attributes and attributes[key] not in (None, ''):
            return attributes[key]
        low = key.lower()
        if low in lower_attrs and lower_attrs[low] not in (None, ''):
            return lower_attrs[low]
    return None


def _parse_offer(raw: object, date: str = '', source: str = '') -> EarnOffer | None:
    """Build an :class:`EarnOffer` from one raw dashboard offer object."""
    data = _as_mapping(raw)
    if not data:
        return None

    offer_id = str(_attr(data, 'offerId', 'offerid', 'id', 'hash', 'name') or '').strip()
    if not offer_id:
        return None

    title = str(_attr(data, 'title', 'linkText', 'link_text', 'name') or '').strip()
    description = str(_attr(data, 'description', 'extBannerDescription') or '').strip()
    destination_url = str(
        _attr(data, 'destinationUrl', 'destination', 'destinationurl', 'url') or ''
    ).strip()

    points = _first_int(_attr(data, 'pointProgress', 'pointprogress') or 0)
    points_max = _first_int(_attr(data, 'pointProgressMax', 'pointmax', 'point_progress_max') or 0)
    if points_max == 0:
        points_max = _parse_points(str(_attr(data, 'linkText', 'link_text', 'title') or ''))
        if points_max and points == 0:
            complete_flag = _attr(data, 'complete')
            points = (
                points_max
                if str(complete_flag).lower() in {'true', '1'} or complete_flag is True
                else 0
            )

    offer_type = str(
        _attr(data, 'type', 'promotionType', 'promotion_type', 'report_offer_type') or ''
    ).strip()
    state = str(_attr(data, 'state') or '').strip()
    complete_raw = _attr(data, 'complete')
    complete = complete_raw is True or str(complete_raw).lower() == 'true'
    hash_ = str(_attr(data, 'hash') or '').strip()
    subtype = str(_attr(data, 'promotionSubtype', 'promotion_subtype') or '').strip()
    resolved_source = source
    if not resolved_source and (
        subtype.lower() == 'exploreonbing'
        or str(_attr(data, 'isExploreOnBingTask') or '').lower() == 'true'
    ):
        resolved_source = SOURCE_EXPLORE_ON_BING

    return EarnOffer(
        offer_id=offer_id,
        title=title or offer_id,
        description=description,
        destination_url=destination_url,
        points=points,
        points_max=points_max,
        offer_type=offer_type,
        state=state,
        complete=complete,
        date=date,
        hash=hash_,
        source=resolved_source,
    )


def parse_daily_set_promotions(raw: object) -> list[EarnOffer]:
    """Parse ``dailySetPromotions`` (keyed by MM/DD/YYYY date) into offers."""
    offers: list[EarnOffer] = []
    data = _as_mapping(raw)
    if not data:
        return offers

    for date, entries in data.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            offer = _parse_offer(entry, date=str(date), source=SOURCE_DAILY_SET)
            if offer:
                offers.append(offer)
    return offers


def parse_promotions(raw: object, *, source: str = '') -> list[EarnOffer]:
    """Parse a top-level list of promotion/counter objects into offers."""
    offers: list[EarnOffer] = []
    # Accept either a list or a dict of lists (e.g. counters by category).
    if isinstance(raw, list):
        entries: list[object] = list(raw)
    elif isinstance(raw, dict):
        entries = []
        for value in raw.values():
            if isinstance(value, list):
                entries.extend(value)
    else:
        return offers

    for entry in entries:
        offer = _parse_offer(entry, source=source)
        if offer:
            offers.append(offer)
    return offers


def _merge_offers(*groups: list[EarnOffer]) -> list[EarnOffer]:
    seen: set[str] = set()
    merged: list[EarnOffer] = []
    for group in groups:
        for offer in group:
            if offer.offer_id in seen:
                continue
            seen.add(offer.offer_id)
            merged.append(offer)
    return merged


def parse_flyout_result(flyout: object) -> list[EarnOffer]:
    """Parse Bing ``flyoutResult`` daily set / explore / more promotions."""
    data = _as_mapping(flyout)
    if not data:
        return []

    daily_set = parse_daily_set_promotions(data.get('dailySetPromotions') or {})
    explore = parse_promotions(data.get('exploreOnBingPromotions'), source=SOURCE_EXPLORE_ON_BING)
    explore.extend(
        parse_promotions(data.get('exploreOnOutlookPromotions'), source=SOURCE_EXPLORE_ON_BING)
    )
    more_buckets = (
        data.get('morePromotions'),
        data.get('morePromotionsWithoutPromotionalItems'),
        data.get('highValueActionPromotions'),
        data.get('edgeHighValueActionPromotions'),
        data.get('onboardingChecklistPromotions'),
        data.get('browseStreakPromotions'),
        data.get('dailySurpriseL2Promotions'),
        data.get('promotionalItems'),
    )
    more: list[EarnOffer] = []
    for bucket in more_buckets:
        more.extend(parse_promotions(bucket, source=SOURCE_MORE))

    singular_more = (
        data.get('searchAndEarnPromotion'),
        data.get('dailyCheckInPromotion'),
        data.get('dailySurprisePromotion'),
    )
    for item in singular_more:
        offer = _parse_offer(item, source=SOURCE_MORE) if item else None
        if offer:
            more.append(offer)

    explore_bonus = data.get('exploreOnBingAnyCardCompletionPromotion')
    if explore_bonus:
        offer = _parse_offer(explore_bonus, source=SOURCE_EXPLORE_ON_BING)
        if offer:
            explore.append(offer)

    # Explore bucket first so --explore-only keeps the Auf-Bing-erkunden cards
    # when the same offerId also appears under morePromotions.
    return _merge_offers(explore, daily_set, more)


def parse_platform_promotions(raw: object) -> list[EarnOffer]:
    """Parse Bearer ``dapi/me`` envelope promotions (``response.promotions``)."""
    root = _as_mapping(raw)
    response = _as_mapping(root.get('response'))
    promotions = response.get('promotions') if response else root.get('promotions')
    return parse_promotions(promotions, source=SOURCE_PLATFORM)


def parse_earn_offers(raw: object) -> list[EarnOffer]:
    """Parse all earnable offers from a dashboard / panelflyout / platform payload."""
    if not isinstance(raw, dict):
        return []

    if isinstance(raw.get('flyoutResult'), dict):
        return parse_flyout_result(raw.get('flyoutResult'))

    if 'dailySetPromotions' in raw or 'morePromotions' in raw or 'promotions' in raw:
        daily_set = parse_daily_set_promotions(raw.get('dailySetPromotions') or {})
        explore = parse_promotions(raw.get('exploreOnBingPromotions'), source=SOURCE_EXPLORE_ON_BING)
        more_buckets = (
            raw.get('promotions'),
            raw.get('morePromotions'),
            raw.get('shopAndEarn'),
            raw.get('activityAndQuiz'),
            raw.get('dailyPoint'),
            raw.get('counters'),
        )
        more: list[EarnOffer] = []
        for bucket in more_buckets:
            more.extend(parse_promotions(bucket, source=SOURCE_MORE))
        return _merge_offers(explore, daily_set, more)

    # Platform Bearer envelope: { code, response: { promotions: [...] } }
    if isinstance(raw.get('response'), dict):
        return parse_platform_promotions(raw)

    return []
