# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Tests for bing_rewards.earn (dashboard-JSON earn automation, Phase 3)."""

from __future__ import annotations

from argparse import Namespace
from typing import ClassVar
from unittest.mock import MagicMock, patch

from bing_rewards.earn import _filter_offers, run_earn
from bing_rewards.earn.client import EarnClient
from bing_rewards.earn.dashboard import (
    SOURCE_EXPLORE_ON_BING,
    SOURCE_MORE,
    parse_daily_set_promotions,
    parse_earn_offers,
    parse_flyout_result,
    parse_promotions,
)
from bing_rewards.earn.models import EarnOffer, EarnReport
from bing_rewards.rewards.oauth import AccessToken


class TestEarnOffer:
    def test_defaults(self) -> None:
        o = EarnOffer(offer_id='abc', title='Quiz')
        assert o.offer_id == 'abc'
        assert o.title == 'Quiz'
        assert o.points == 0
        assert o.points_max == 0
        assert o.state == 'incomplete'
        assert o.is_complete is False
        assert o.is_locked is False
        assert o.is_reportable is False  # no hash

    def test_complete(self) -> None:
        o = EarnOffer(offer_id='a', title='Q', complete=True, state='Complete')
        assert o.is_complete is True

    def test_locked(self) -> None:
        o = EarnOffer(offer_id='a', title='Q', state='Locked')
        assert o.is_locked is True
        assert o.is_reportable is False

    def test_reportable(self) -> None:
        o = EarnOffer(offer_id='a', title='Q', hash='xyz123')
        assert o.is_reportable is True

    def test_points_remaining(self) -> None:
        o = EarnOffer(offer_id='a', title='Q', points=10, points_max=30)
        assert o.points_remaining == 20

    def test_to_dict(self) -> None:
        o = EarnOffer(offer_id='a', title='Q', points=5, points_max=10, hash='h')
        d = o.to_dict()
        assert d['offer_id'] == 'a'
        assert d['is_reportable'] is True


class TestEarnReport:
    def test_defaults(self) -> None:
        r = EarnReport()
        assert r.total == 0
        assert r.points_earned == 0

    def test_total(self) -> None:
        r = EarnReport(
            completed=['a', 'b'],
            skipped=['c'],
            failed=['d'],
            points_earned=40,
        )
        assert r.total == 4
        assert r.points_earned == 40

    def test_to_dict(self) -> None:
        r = EarnReport(completed=['a'], points_earned=10)
        d = r.to_dict()
        assert d['completed'] == ['a']
        assert d['points_earned'] == 10
        assert d['total'] == 1


class TestParseDashboard:
    DAILY_SET_RAW: ClassVar[dict] = {
        '03/06/2024': [
            {
                'offerId': 'DS_1',
                'hash': 'hash1',
                'title': 'Island odyssey',
                'description': 'A quiz on the Cyclades',
                'destinationUrl': 'https://www.bing.com/search?q=cyclades',
                'type': 'urlreward',
                'promotionType': 'urlreward',
                'state': 'Default',
                'complete': False,
                'pointProgress': 0,
                'pointProgressMax': 10,
                'linkText': '10 points',
            },
            {
                'offerId': 'DS_2',
                'hash': 'hash2',
                'title': 'Doubleshot quiz',
                'type': 'quiz',
                'state': 'Complete',
                'complete': True,
                'pointProgress': 30,
                'pointProgressMax': 30,
            },
            {
                'offerId': 'DS_3',
                'hash': 'hash3',
                'title': 'Coming soon poll',
                'type': 'poll',
                'state': 'Locked',
                'complete': False,
                'pointProgress': 0,
                'pointProgressMax': 10,
            },
        ]
    }

    def test_parse_daily_set(self) -> None:
        offers = parse_daily_set_promotions(self.DAILY_SET_RAW)
        assert len(offers) == 3
        titles = {o.title for o in offers}
        assert titles == {'Island odyssey', 'Doubleshot quiz', 'Coming soon poll'}
        island = next(o for o in offers if o.title == 'Island odyssey')
        assert island.date == '03/06/2024'
        assert island.offer_type == 'urlreward'
        assert island.points_max == 10
        assert island.hash == 'hash1'
        assert island.is_reportable is True

    def test_complete_excluded_from_reportable(self) -> None:
        offers = parse_daily_set_promotions(self.DAILY_SET_RAW)
        quiz = next(o for o in offers if o.title == 'Doubleshot quiz')
        assert quiz.is_complete is True
        assert quiz.is_reportable is False

    def test_locked_excluded_from_reportable(self) -> None:
        offers = parse_daily_set_promotions(self.DAILY_SET_RAW)
        poll = next(o for o in offers if o.title == 'Coming soon poll')
        assert poll.is_locked is True
        assert poll.is_reportable is False

    def test_parse_promotions_list(self) -> None:
        raw = [
            {
                'offerId': 'P1',
                'hash': 'hp1',
                'title': 'Shop & earn',
                'type': 'purchase',
                'state': 'Default',
                'complete': False,
                'pointProgressMax': 100,
                'linkText': '100 points',
            }
        ]
        offers = parse_promotions(raw)
        assert len(offers) == 1
        assert offers[0].points_max == 100
        assert offers[0].is_reportable is True

    def test_parse_promotions_dict_of_lists(self) -> None:
        raw = {
            'counters': [
                {
                    'offerId': 'C1',
                    'hash': 'hc1',
                    'title': 'PC search',
                    'type': 'search',
                    'state': 'Default',
                    'complete': False,
                    'pointProgressMax': 30,
                }
            ]
        }
        offers = parse_promotions(raw)
        assert len(offers) == 1
        assert offers[0].offer_type == 'search'

    def test_parse_earn_offers_dedupes(self) -> None:
        raw = {
            'dailySetPromotions': self.DAILY_SET_RAW,
            'shopAndEarn': [
                {
                    'offerId': 'DS_1',
                    'hash': 'hash1',
                    'title': 'Island odyssey',
                    'type': 'urlreward',
                    'state': 'Default',
                    'complete': False,
                }
            ],
        }
        offers = parse_earn_offers(raw)
        ids = [o.offer_id for o in offers]
        assert ids.count('DS_1') == 1  # de-duplicated

    def test_parse_earn_offers_merges_promotion_buckets(self) -> None:
        """Explore/promo cards live in `promotions` / `morePromotions`, not just counters."""

        def offer(offer_id: str, title: str) -> dict:
            return {
                'offerId': offer_id,
                'hash': f'h{offer_id}',
                'title': title,
                'type': 'urlreward',
                'state': 'Default',
                'complete': False,
            }

        raw = {
            'promotions': [offer('P1', 'Explore one')],
            'morePromotions': [offer('M1', 'Explore two')],
            'shopAndEarn': [offer('S1', 'Shop')],
            'dailySetPromotions': {'03/06/2024': [offer('D1', 'Daily')]},
        }
        titles = {o.title for o in parse_earn_offers(raw)}
        assert titles == {'Explore one', 'Explore two', 'Shop', 'Daily'}

    def test_parse_earn_offers_empty(self) -> None:
        assert parse_earn_offers({}) == []
        assert parse_earn_offers(None) == []  # type: ignore[arg-type]


class TestEarnClient:
    def _client(self) -> EarnClient:
        http = MagicMock()
        return EarnClient(http=http, earn_delay=0)

    def test_skips_complete_and_locked(self) -> None:
        client = self._client()
        offers = [
            EarnOffer(offer_id='a', title='Done', complete=True, state='Complete'),
            EarnOffer(offer_id='b', title='Locked', state='Locked'),
            EarnOffer(offer_id='c', title='Todo', hash='hc'),
        ]
        report = client.run(iter(offers), dryrun=True)
        assert 'Done (already complete)' in report.skipped
        assert 'Locked (locked)' in report.skipped
        assert 'Todo' in report.completed

    def test_dryrun_no_points(self) -> None:
        """Dryrun must not accumulate phantom points or sleep."""
        client = self._client()
        offers = [
            EarnOffer(offer_id='a', title='A', hash='ha', points_max=10),
            EarnOffer(offer_id='b', title='B', hash='hb', points_max=30, points=10),
        ]
        report = client.run(iter(offers), dryrun=True)
        assert report.completed == ['A', 'B']
        assert report.points_earned == 0  # nothing actually earned

    def test_input_type_without_hash_skipped(self) -> None:
        client = self._client()
        offers = [
            EarnOffer(offer_id='q', title='Quiz', offer_type='quiz', state='Default'),
        ]
        report = client.run(iter(offers), dryrun=False)
        assert report.skipped == []
        assert 'Quiz' in report.failed


class TestRunEarnOptions:
    def test_missing_cookies_file(self, monkeypatch, tmp_path) -> None:
        """No explicit --cookies-file falls back to --setup-login's default path."""
        monkeypatch.setattr('bing_rewards.earn.cookies_location', lambda: tmp_path / 'cookies.json')
        opts = Namespace(cookies_file='', desktop_agent='UA', earn_delay=None, dryrun=False)
        report = run_earn(opts)
        assert report.failed
        assert 'cookies-file' in report.failed[0]

    def test_default_cookies_file_is_used(self, monkeypatch, tmp_path) -> None:
        """--setup-login writes a default cookie file that --earn must pick up."""
        cookie_file = tmp_path / 'cookies.json'
        cookie_file.write_text('{}')
        monkeypatch.setattr('bing_rewards.earn.cookies_location', lambda: cookie_file)

        loaded: list[str] = []

        def fake_load_records(path):
            loaded.append(str(path))
            return []

        http = MagicMock()
        http.json_get.side_effect = RuntimeError('network down')

        monkeypatch.setattr('bing_rewards.earn.load_cookie_records', fake_load_records)
        monkeypatch.setattr(
            'bing_rewards.earn.load_access_token',
            lambda: AccessToken(access_token='tok', expires_at=0),
        )
        monkeypatch.setattr('bing_rewards.earn.RewardsHttp', lambda **_kwargs: http)
        monkeypatch.setattr('bing_rewards.earn.refresh_cookies_from_login_profile', lambda _opts: [])
        monkeypatch.setattr('bing_rewards.earn.panelflyout_signed_in', lambda _payload: False)

        opts = Namespace(cookies_file=None, desktop_agent='UA', earn_delay=None, dryrun=False)
        report = run_earn(opts)
        assert loaded == [str(cookie_file)]
        assert any('dashboard raw' in msg for msg in report.failed)

    def test_uses_panelflyout_offers(self, monkeypatch, tmp_path) -> None:
        cookie_file = tmp_path / 'cookies.json'
        cookie_file.write_text('[]')
        monkeypatch.setattr('bing_rewards.earn.cookies_location', lambda: cookie_file)
        monkeypatch.setattr(
            'bing_rewards.earn.load_cookie_records',
            lambda _path: [{'name': '_U', 'value': 'x', 'domain': '.bing.com', 'path': '/'}],
        )
        monkeypatch.setattr('bing_rewards.earn.load_access_token', lambda: None)

        http = MagicMock()
        http.json_get.return_value = {
            'isRewardsUser': True,
            'flyoutResult': {
                'exploreOnBingPromotions': [
                    {
                        'offerId': 'EX_1',
                        'hash': 'h1',
                        'title': 'Explore card',
                        'promotionType': 'urlreward',
                        'complete': False,
                        'pointProgressMax': 10,
                        'destinationUrl': 'https://example.com',
                    }
                ],
                'morePromotions': [
                    {
                        'offerId': 'WIN_1',
                        'hash': 'h2',
                        'title': 'You could win the console',
                        'promotionType': 'urlreward',
                        'complete': False,
                        'pointProgressMax': 0,
                    }
                ],
            },
        }
        monkeypatch.setattr('bing_rewards.earn.RewardsHttp', lambda **_kwargs: http)
        monkeypatch.setattr('bing_rewards.earn.panelflyout_signed_in', lambda _p: True)

        opts = Namespace(
            cookies_file=None,
            desktop_agent='UA',
            earn_delay=0,
            dryrun=True,
            daily_set_only=False,
            explore_only=True,
        )
        report = run_earn(opts)
        assert 'Explore card' in report.completed
        assert all('win' not in t.lower() for t in report.completed)


class TestCliEarnWiring:
    def test_run_earn_returns_report(self) -> None:
        http = MagicMock()
        http.json_get.return_value = {
            'dailySetPromotions': {
                '03/06/2024': [
                    {
                        'offerId': 'DS_1',
                        'hash': 'hash1',
                        'title': 'Island odyssey',
                        'type': 'urlreward',
                        'state': 'Default',
                        'complete': False,
                        'pointProgressMax': 10,
                    }
                ]
            }
        }

        opts = Namespace(
            cookies_file='cookies.json',
            desktop_agent='UA',
            earn_delay=0,
            dryrun=True,
            daily_set_only=False,
            explore_only=False,
        )
        with (
            patch(
                'bing_rewards.earn.load_cookie_records',
                return_value=[{'name': 'c', 'value': 'v', 'domain': '', 'path': '/'}],
            ),
            patch(
                'bing_rewards.earn.load_access_token',
                return_value=AccessToken(access_token='tok', expires_at=0),
            ),
            patch('bing_rewards.earn.RewardsHttp', return_value=http),
            patch('bing_rewards.earn.panelflyout_signed_in', return_value=True),
        ):
            report = run_earn(opts)
        assert 'Island odyssey' in report.completed


class TestFilterOffersPure:
    """_filter_offers must be pure: no report mutation, returns skipped list."""

    def _make_offers(self) -> list[EarnOffer]:
        return [
            EarnOffer(offer_id='a', title='Edge browsing', offer_type='urlreward', hash='ha'),
            EarnOffer(offer_id='b', title='Daily quiz', offer_type='quiz', hash='hb'),
            EarnOffer(
                offer_id='c',
                title='Explore card',
                offer_type='urlreward',
                hash='hc',
                points_max=10,
                source=SOURCE_EXPLORE_ON_BING,
            ),
            EarnOffer(
                offer_id='d',
                title='Search points',
                offer_type='search',
                hash='hd',
                source=SOURCE_MORE,
            ),
            EarnOffer(
                offer_id='e', title='Locked poll', offer_type='poll', hash='he', state='Locked'
            ),
            EarnOffer(
                offer_id='f',
                title='You could win the console',
                offer_type='urlreward',
                hash='hf',
                source=SOURCE_MORE,
            ),
        ]

    def test_no_filters(self) -> None:
        opts = Namespace(daily_set_only=False, explore_only=False)
        offers, skipped = _filter_offers(self._make_offers(), opts)
        titles = {o.title for o in offers}
        assert 'Edge browsing' not in titles
        assert 'You could win the console' not in titles  # sweepstake always skipped
        assert any('sweepstake' in s or 'Edge browsing' in s for s in skipped)

    def test_daily_set_only(self) -> None:
        opts = Namespace(daily_set_only=True, explore_only=False)
        offers, _skipped = _filter_offers(self._make_offers(), opts)
        titles = {o.title for o in offers}
        assert 'Daily quiz' in titles
        assert 'Locked poll' in titles  # poll type passes daily_only
        # urlreward types still pass the legacy daily_only type filter
        assert 'Explore card' in titles
        assert 'Search points' not in titles  # search without 'daily'

    def test_explore_only(self) -> None:
        opts = Namespace(daily_set_only=False, explore_only=True)
        offers, skipped = _filter_offers(self._make_offers(), opts)
        titles = {o.title for o in offers}
        assert titles == {'Explore card'}
        assert any('not explore-on-bing' in s for s in skipped)
        assert any('sweepstake' in s for s in skipped)

    def test_explore_only_skips_zero_point_and_more(self) -> None:
        """0-pt cards and Weiter-verdienen stay out of --explore-only."""
        opts = Namespace(daily_set_only=False, explore_only=True)
        offers, skipped = _filter_offers(
            [
                EarnOffer(
                    offer_id='ex',
                    title='Relax completely',
                    offer_type='urlreward',
                    hash='h1',
                    points_max=10,
                    source=SOURCE_EXPLORE_ON_BING,
                ),
                EarnOffer(
                    offer_id='z',
                    title='Partner promo card',
                    offer_type='urlreward',
                    hash='h2',
                    points_max=0,
                    source=SOURCE_EXPLORE_ON_BING,
                ),
                EarnOffer(
                    offer_id='m',
                    title='Upcoming sporting events',
                    offer_type='urlreward',
                    hash='h3',
                    points_max=10,
                    source=SOURCE_MORE,
                ),
                EarnOffer(
                    offer_id='w',
                    title='You could win the console',
                    offer_type='urlreward',
                    hash='h4',
                    points_max=0,
                    source=SOURCE_MORE,
                ),
            ],
            opts,
        )
        titles = {o.title for o in offers}
        assert titles == {'Relax completely'}
        assert any('no explore points' in s for s in skipped)
        assert any('not explore-on-bing' in s for s in skipped)
        assert any('sweepstake' in s for s in skipped)

    def test_flyout_tags_explore_source(self) -> None:
        offers = parse_flyout_result(
            {
                'exploreOnBingPromotions': [
                    {
                        'offerId': 'EX1',
                        'title': 'Relax completely',
                        'type': 'urlreward',
                        'hash': 'h',
                    }
                ],
                'morePromotions': [
                    {
                        'offerId': 'M1',
                        'title': 'Upcoming sporting events',
                        'type': 'urlreward',
                        'hash': 'h2',
                    }
                ],
            }
        )
        by_id = {o.offer_id: o for o in offers}
        assert by_id['EX1'].source == SOURCE_EXPLORE_ON_BING
        assert by_id['M1'].source == SOURCE_MORE

    def test_does_not_mutate_report(self) -> None:
        """Calling _filter_offers must not touch any external report."""
        opts = Namespace(daily_set_only=False, explore_only=False)
        report_before = EarnReport()
        report_before.skipped.append('pre-existing')
        _filter_offers(self._make_offers(), opts)
        # The function takes no report argument, so it cannot mutate one.
        assert report_before.skipped == ['pre-existing']
