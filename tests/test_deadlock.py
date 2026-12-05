"""Tests for Deadlock active-match lookup."""

import asyncio
from typing import Any
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from duckies_bot.features.deadlock import DeadlockService
from duckies_bot.features.deadlock.analytics import parse_item_question, wilson_interval
from duckies_bot.features.deadlock.formatter import (
    build_item_analysis_embed,
    build_live_match_embed,
    build_player_hero_embed,
    build_player_lookup_embed,
    build_player_search_embeds,
    build_scout_overview_embeds,
    build_scout_player_embed,
    build_watch_tab_embed,
)
from duckies_bot.features.deadlock.models import (
    ActiveMatch,
    ActivePlayer,
    HeroExperience,
    HeroAnalysis,
    HeroStats,
    HeroRelationshipStats,
    HeroRecord,
    HeroSummary,
    ItemSummary,
    ItemAnalysis,
    ItemStats,
    LiveChatMessage,
    LiveKillEvent,
    LiveMatchSnapshot,
    LivePlayer,
    MatchScout,
    PlayerHistory,
    PlayerLookup,
    PlayerRank,
    PatchSummary,
    RankAsset,
    RankedInsightsAnalysis,
    ScoutedPlayer,
    StatueBuff,
    SteamProfile,
)
from duckies_bot.features.item_questions import InterpretedItemQuestion
from duckies_bot.providers.deadlock import (
    DEFAULT_LIVE_PLAYER_DATA_TIMEOUT_SECONDS,
    DeadlockAPIError,
    LiveBroadcastEndedBeforeDataError,
    LiveBroadcastStreamError,
    LiveDemoUnavailableError,
    LivePlayerDataTimeoutError,
)
from duckies_bot.providers.deadlock.client import DeadlockClient
from duckies_bot.providers.deadlock.live_client import DeadlockLiveClient
from duckies_bot.storage import CompanionPairing
from duckies_bot.views import (
    DeadlockPlayerLookupView,
    DeadlockPlayerSearchView,
    DeadlockScoutView,
    DeadlockWatchView,
)
from duckies_bot.views.access import can_control_response
from duckies_bot.cogs.deadlock import (
    DeadlockCog,
    _bot_authenticated_message,
    _format_chat_message,
    _newer_live_snapshot,
)


class FakeResponse:
    def __init__(self, body: Any, status: int = 200) -> None:
        self.body = body
        self.status = status

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def json(self) -> Any:
        return self.body

    async def read(self) -> bytes:
        return self.body if isinstance(self.body, bytes) else b""


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, dict[str, str] | None]] = []
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append((url, kwargs.get("params")))
        return self.responses.pop(0)


class FakeContent:
    def __init__(self, lines: list[bytes]) -> None:
        self.lines = lines

    def __aiter__(self):
        async def iterate():
            for line in self.lines:
                yield line

        return iterate()


class FakeSSEResponse:
    def __init__(self, body: str, status: int = 200) -> None:
        self.status = status
        self.body = body
        self.content = FakeContent(
            [line.encode("utf-8") for line in body.splitlines(keepends=True)]
        )

    async def __aenter__(self) -> "FakeSSEResponse":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def text(self) -> str:
        return self.body


class FakeSSESession:
    def __init__(self, response: FakeSSEResponse) -> None:
        self.response = response
        self.closed = False
        self.params: dict[str, str] | None = None
        self.url: str | None = None

    def get(self, url: str, **kwargs: Any) -> FakeSSEResponse:
        self.url = url
        self.params = kwargs.get("params")
        return self.response


def active_match_document() -> list[dict[str, Any]]:
    return [
        {
            "match_id": 987654,
            "duration_s": 754,
            "game_mode_parsed": "KECitadelGameModeNormal",
            "match_mode_parsed": "Unranked",
            "region_mode_parsed": "NA",
            "lobby_id": 42,
            "match_score": 3,
            "net_worth_team_0": 45_000,
            "net_worth_team_1": 43_500,
            "spectators": 5,
            "open_spectator_slots": 10,
            "players": [
                {
                    "account_id": 123456,
                    "hero_id": 1,
                    "team": 0,
                    "team_parsed": "Team0",
                    "abandoned": False,
                }
            ],
        }
    ]


class DeadlockClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_filters_ranked_player_stats_to_latest_started_season(self) -> None:
        session = FakeSession(
            [
                FakeResponse(
                    [
                        {"intervals": [{"start_timestamp": 1_700_000_000}]},
                        {"intervals": [{"start_timestamp": 1_790_000_000}]},
                    ]
                ),
                FakeResponse(
                    [
                        {
                            "start_time": 1_789_999_999,
                            "player_match_outcome": 1,
                            "match_mode": 4,
                        },
                        {
                            "start_time": 1_790_000_001,
                            "player_match_outcome": 2,
                            "match_mode": 4,
                        },
                    ]
                ),
                FakeResponse([]),
            ]
        )
        client = DeadlockClient(session=session)  # type: ignore[arg-type]

        season_start = await client.get_latest_ranked_season_start()
        history = await client.get_player_history(
            123,
            match_mode=4,
            minimum_timestamp=season_start,
        )
        await client.get_hero_experience(
            [123],
            match_mode="ranked",
            minimum_timestamp=season_start,
        )

        self.assertEqual(season_start, 1_790_000_000)
        self.assertEqual(history.outcomes, ("L",))
        self.assertEqual(
            session.requests[2][1],
            [
                ("account_ids", "123"),
                ("match_mode", "ranked"),
                ("min_unix_timestamp", "1790000000"),
            ],
        )

    async def test_downloads_catalog_image_assets(self) -> None:
        session = FakeSession([FakeResponse(b"image-bytes")])
        client = DeadlockClient(session=session)  # type: ignore[arg-type]

        payload = await client.get_asset_bytes("https://assets.example.test/item.webp")

        self.assertEqual(payload, b"image-bytes")
        self.assertEqual(session.requests[0][0], "https://assets.example.test/item.webp")

    async def test_filters_active_matches_by_steam_account_id(self) -> None:
        session = FakeSession([FakeResponse(active_match_document())])
        client = DeadlockClient(base_url="https://example.test", session=session)  # type: ignore[arg-type]

        match = await client.get_active_match(123456)

        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.match_id, 987654)
        self.assertEqual(match.player(123456).hero_id, 1)  # type: ignore[union-attr]
        self.assertEqual(session.requests[0][1], {"account_ids": "123456"})

    async def test_empty_active_match_result_is_not_in_game(self) -> None:
        client = DeadlockClient(session=FakeSession([FakeResponse([])]))  # type: ignore[arg-type]
        self.assertIsNone(await client.get_active_match(123456))

    async def test_parses_live_broadcast_url(self) -> None:
        session = FakeSession(
            [FakeResponse({"broadcast_url": "https://relay.example.test/match/123/"})]
        )
        client = DeadlockClient(base_url="https://example.test", session=session)  # type: ignore[arg-type]

        url = await client.get_live_broadcast_url(123)

        self.assertEqual(url, "https://relay.example.test/match/123")
        self.assertEqual(
            session.requests[0][0],
            "https://example.test/v1/matches/123/live/url",
        )

    async def test_parses_hero_asset(self) -> None:
        session = FakeSession(
            [
                FakeResponse(
                    {
                        "id": 1,
                        "name": "Infernus",
                        "development_state": "release",
                        "gender": "male",
                        "search_name": "Infernus",
                        "images": {
                            "icon_image_small_webp": "https://example.test/hero.webp",
                            "vote_sticker_webp": "https://example.test/vote.webp",
                        },
                    }
                ),
                FakeResponse(
                    [
                        {"id": 1, "name": "Infernus", "images": {}},
                        {"id": 2, "name": "Seven", "images": {}},
                    ]
                ),
                FakeResponse(
                    [
                        {
                            "id": 1548066885,
                            "name": "Extended Magazine",
                            "type": "upgrade",
                            "shopable": True,
                            "item_slot_type": "weapon",
                            "item_tier": 1,
                            "cost": 800,
                            "shop_image_webp": "https://example.test/item.webp",
                            "corrupted_info": {
                                "property_upgrades": [],
                                "excluded_penalties": [],
                            },
                        },
                        {"id": 2, "name": "Internal Ability", "shopable": False},
                    ]
                ),
            ]
        )
        client = DeadlockClient(session=session)  # type: ignore[arg-type]
        hero = await client.get_hero(1)
        heroes = await client.get_heroes()
        items = await client.get_items()
        self.assertEqual(hero.name, "Infernus")
        self.assertEqual(hero.development_state, "release")
        self.assertEqual(hero.gender, "male")
        self.assertEqual(hero.search_name, "Infernus")
        self.assertEqual(hero.vote_sticker_url, "https://example.test/vote.webp")
        self.assertEqual([item.name for item in heroes], ["Infernus", "Seven"])
        self.assertEqual(items[0].item_id, 1548066885)
        self.assertEqual(items[0].slot_type, "weapon")
        self.assertEqual(items[0].icon_url, "https://example.test/item.webp")
        self.assertTrue(items[0].shopable)
        self.assertTrue(items[0].is_corruptible)

    async def test_parses_rank_history_experience_and_rank_assets(self) -> None:
        session = FakeSession(
            [
                FakeResponse({"badge": 85, "rank": 8, "subrank": 5}),
                FakeResponse(
                    [
                        {"start_time": 20, "player_match_outcome": 2, "match_mode": 4},
                        {"start_time": 30, "player_match_outcome": 1, "match_mode": 4},
                        {"start_time": 25, "player_match_outcome": 1, "match_mode": 1},
                        {"start_time": 10, "player_match_outcome": 5, "match_mode": 4},
                    ]
                ),
                FakeResponse(
                    [
                        {
                            "account_id": 123,
                            "hero_id": 69,
                            "matches_played": 50,
                            "wins": 30,
                            "last_played": 999,
                            "time_played": 90000,
                            "kills": 250,
                            "deaths": 150,
                            "assists": 400,
                            "damage_per_min": 1234.5,
                            "obj_damage_per_min": 321.5,
                            "networth_per_min": 1100.0,
                            "last_hits_per_min": 8.4,
                            "denies_per_match": 2.2,
                            "accuracy": 0.42,
                            "crit_shot_rate": 0.15,
                            "mvp_rank_counts": [3, 2, 1],
                            "mvp_rated_matches": 20,
                            "permanent_buffs": 75,
                            "permanent_buff_matches": 25,
                            "permanent_buffs_per_min": 0.12,
                            "avg_first_permanent_buff_time_s": 455.5,
                        }
                    ]
                ),
                FakeResponse([{"tier": 8, "name": "Oracle"}]),
            ]
        )
        client = DeadlockClient(session=session)  # type: ignore[arg-type]

        rank = await client.get_player_rank(123)
        history = await client.get_player_history(123, match_mode=4)
        experience = await client.get_hero_experience(
            [123, 456],
            [69],
            match_mode="ranked",
        )
        assets = await client.get_rank_assets()

        self.assertEqual(rank, PlayerRank(8, 5))
        self.assertEqual(history.outcomes, ("W", "L"))
        self.assertEqual(experience[0].win_rate, 0.6)
        self.assertEqual(experience[0].average_kda, (5.0, 3.0, 8.0))
        self.assertEqual(experience[0].damage_per_minute, 1234.5)
        self.assertEqual(experience[0].mvp_rank_counts, (3, 2, 1))
        self.assertEqual(experience[0].permanent_buffs_per_match, 3.0)
        self.assertEqual(experience[0].permanent_buffs_per_minute, 0.12)
        self.assertEqual(
            experience[0].average_first_permanent_buff_time_seconds,
            455.5,
        )
        self.assertEqual(assets, (RankAsset(8, "Oracle"),))
        self.assertEqual(
            session.requests[2][1],
            [
                ("account_ids", "123"),
                ("account_ids", "456"),
                ("hero_ids", "69"),
                ("match_mode", "ranked"),
            ],
        )

    async def test_parses_current_patch_item_analytics(self) -> None:
        session = FakeSession(
            [
                FakeResponse(
                    [
                        {
                            "source": "steam",
                            "title": "Ranked - Beta Season 2",
                            "pub_date": "2026-11-05T19:58:14Z",
                            "link": "https://example.test/season",
                        },
                        {
                            "source": "steam",
                            "title": "Minor Update - 11-04-2026",
                            "pub_date": "2026-11-05T05:02:30Z",
                            "link": "https://example.test/patch",
                        },
                    ]
                ),
                FakeResponse(
                    [
                        {
                            "item_id": 42,
                            "wins": 60,
                            "losses": 40,
                            "matches": 100,
                            "players": 88,
                            "avg_buy_time_s": 900.5,
                            "avg_sell_time_s": 1800.0,
                        }
                    ]
                ),
            ]
        )
        client = DeadlockClient(base_url="https://example.test", session=session)  # type: ignore[arg-type]

        latest = await client.get_latest_gameplay_patch()
        stats = await client.get_item_stats(
            minimum_timestamp=latest.published_at,
            minimum_badge=81,
            maximum_badge=96,
        )

        self.assertEqual(latest.title, "Minor Update - 11-04-2026")
        self.assertEqual(latest.link, "https://example.test/patch")
        self.assertEqual(stats[0].win_rate, 0.6)
        self.assertEqual(stats[0].average_buy_time_seconds, 900.5)
        self.assertEqual(
            session.requests[1][1],
            {
                "game_mode": "normal",
                "match_mode": "ranked",
                "min_unix_timestamp": str(latest.published_at),
                "min_matches": "1",
                "corrupted_items": "exclude",
                "min_average_badge": "81",
                "max_average_badge": "96",
            },
        )

    async def test_fetches_global_hero_analytics_with_rank_filters(self) -> None:
        session = FakeSession([FakeResponse([{
            "hero_id": 7,
            "bucket": 0,
            "wins": 560,
            "losses": 440,
            "matches": 1000,
            "matches_per_bucket": 12000,
            "bucket_matches_since_first_day": 12000,
            "total_kills": 9000,
            "total_deaths": 7000,
            "total_assists": 11000,
            "total_player_damage": 2_000_000,
        }])])
        client = DeadlockClient(base_url="https://example.test", session=session)  # type: ignore[arg-type]

        stats = await client.get_hero_stats(
            minimum_timestamp=1_762_317_750,
            minimum_badge=81,
            maximum_badge=None,
            match_mode="ranked",
        )

        self.assertEqual(stats[0].hero_id, 7)
        self.assertAlmostEqual(stats[0].win_rate or 0, 0.56)
        self.assertEqual(session.requests[0][1]["min_average_badge"], "81")
        self.assertNotIn("max_average_badge", session.requests[0][1])

    async def test_fetches_counter_and_synergy_analytics(self) -> None:
        counter = {
            "hero_id": 7, "enemy_hero_id": 8, "wins": 40, "matches_played": 100
        }
        synergy = {
            "hero_id1": 7, "hero_id2": 9, "wins": 60, "matches_played": 100
        }
        session = FakeSession([FakeResponse([counter]), FakeResponse([synergy])])
        client = DeadlockClient(base_url="https://example.test", session=session)  # type: ignore[arg-type]

        counters = await client.get_hero_counter_stats(
            minimum_timestamp=1_762_317_750, same_lane=True
        )
        synergies = await client.get_hero_synergy_stats(
            minimum_timestamp=1_762_317_750
        )

        self.assertEqual(counters, (HeroRelationshipStats(7, 8, 40, 100),))
        self.assertEqual(synergies, (HeroRelationshipStats(7, 9, 60, 100),))
        self.assertEqual(session.requests[0][1]["same_lane_filter"], "true")

    async def test_fetches_and_searches_steam_profiles(self) -> None:
        document = [
            {
                "account_id": 123,
                "personaname": "Ducky",
                "profileurl": "https://steamcommunity.com/profiles/76561197960265851",
                "avatarfull": "https://example.test/avatar.jpg",
                "countrycode": "CA",
                "matches_played_last_30d": 14,
            }
        ]
        session = FakeSession([FakeResponse(document), FakeResponse(document)])
        client = DeadlockClient(base_url="https://example.test", session=session)  # type: ignore[arg-type]

        profiles = await client.get_steam_profiles((123,))
        matches = await client.search_steam_profiles("Ducky", limit=5)

        self.assertEqual(profiles[0].personaname, "Ducky")
        self.assertEqual(profiles[0].matches_played_last_30_days, 14)
        self.assertEqual(matches, profiles)
        self.assertEqual(session.requests[0][1], {"account_ids": "123"})
        self.assertEqual(
            session.requests[1][1],
            {
                "search_query": "Ducky",
                "limit": "5",
                "min_matches_played_last_30d": "0",
            },
        )


class DeadlockLiveClientTests(unittest.IsolatedAsyncioTestCase):
    def test_default_player_data_timeout_exceeds_lobby_cancellation_timer(self) -> None:
        client = DeadlockLiveClient()

        self.assertEqual(client.timeout_seconds, DEFAULT_LIVE_PLAYER_DATA_TIMEOUT_SECONDS)
        self.assertGreater(client.timeout_seconds, 120)

    async def test_parser_error_event_is_reported_as_stream_failure(self) -> None:
        response = FakeSSEResponse(
            "event: error\ndata: relay packet fetch failed\n\n"
        )
        client = DeadlockLiveClient(
            session=FakeSSESession(response)
        )  # type: ignore[arg-type]

        with self.assertRaises(LiveBroadcastStreamError):
            await client.get_match_players(
                123,
                "https://relay.example.test/match/123",
            )

    async def test_classifies_valve_demo_not_available_as_retryable(self) -> None:
        response = FakeSSEResponse(
            "Internal server error: Demo not available: error sending request for url",
            status=500,
        )
        client = DeadlockLiveClient(
            session=FakeSSESession(response)
        )  # type: ignore[arg-type]

        with self.assertRaises(LiveDemoUnavailableError):
            await client.get_match_players(
                100651563,
                "http://dist1-ord1.steamcontent.com/tv/example/sync",
            )

    async def test_maps_hero_killed_entity_indexes_to_exact_players(self) -> None:
        events = []
        for slot in range(1, 13):
            events.append(
                'event: player_controller_entity_create\n'
                f'data: {{"tick":100,"game_time":60,"entity_index":{slot},'
                f'"steam_id":{3000 + slot},"steam_name":"Player {slot}",'
                f'"player_slot":{slot},"pawn":{100 + slot},'
                f'"team":{2 if slot <= 6 else 3}}}\n\n'
            )
        events.append(
            'event: hero_killed\n'
            'data: {"tick":120,"game_time":75.5,"event_type":"hero_killed",'
            '"entindex_victim":107,"entindex_attacker":101,'
            '"entindex_scorer":101,"entindex_assisters":[102],'
            '"killfeed_gold":525,"killer_ability_id":12345}\n\n'
            'event: end\ndata: {}\n\n'
        )
        client = DeadlockLiveClient(
            session=FakeSSESession(FakeSSEResponse("".join(events)))
        )  # type: ignore[arg-type]

        snapshots = [
            snapshot
            async for snapshot in client.stream_match_snapshots(
                789,
                "https://relay.example.test/match/789",
            )
        ]

        kill = snapshots[-1].kill_events[0]
        self.assertEqual(kill.tick, 120)
        self.assertEqual(kill.game_time_seconds, 75.5)
        self.assertEqual(kill.attacker_account_id, 3001)
        self.assertEqual(kill.victim_account_id, 3007)
        self.assertEqual(kill.assister_account_ids, (3002,))
        self.assertEqual(kill.killfeed_gold, 525)
        self.assertEqual(kill.killer_ability_id, 12345)

    async def test_parses_detailed_controller_statistics(self) -> None:
        body = (
            'event: player_controller_entity_create\n'
            'data: {"steam_id":1001,"steam_name":"Ducky","player_slot":1,"team":2,'
            '"hero_id":1,"kills":3,"deaths":1,"assists":5,"net_worth":12345,'
            '"assigned_lane":2,"denies":4,"last_hits":50,"hero_healing":600,'
            '"self_healing":700,"hero_damage":8000,"objective_damage":900,'
            '"health_regen":3.5,"ultimate_trained":true,'
            '"ultimate_cooldown_end":42.5,"upgrades":[101,202],"game_time":120}\n\n'
            'event: tick_end\ndata: {"tick":1}\n\n'
        )
        client = DeadlockLiveClient(
            session=FakeSSESession(FakeSSEResponse(body))
        )  # type: ignore[arg-type]

        snapshot = await client.get_match_players(
            123,
            "https://relay.example.test/match/123",
        )

        player = snapshot.players[0]
        self.assertEqual(player.assigned_lane, 2)
        self.assertEqual(player.hero_damage, 8_000)
        self.assertEqual(player.objective_damage, 900)
        self.assertEqual(player.upgrades, (101, 202))
        self.assertEqual(player.health_regen, 3.5)
        self.assertTrue(player.ultimate_trained)

    async def test_maps_statue_modifiers_to_pawns_and_deduplicates_them(self) -> None:
        body = (
            'event: statue_buff\n'
            'data: {"parent":101,"entry_id":10,"serial_number":7,"modifier_subclass":305643471,'
            '"stat":"health","tier":1,"game_time":40}\n\n'
            'event: player_controller_entity_create\n'
            'data: {"entity_index":1,"steam_id":1001,"steam_name":"Ducky",'
            '"player_slot":1,"team":2,"pawn":101,"game_time":40}\n\n'
            'event: tick_end\ndata: {"tick":1}\n\n'
            'event: statue_buff\n'
            'data: {"parent":101,"entry_id":10,"serial_number":7,"modifier_subclass":305643471,'
            '"stat":"health","tier":1,"game_time":41}\n\n'
            'event: statue_buff\n'
            'data: {"parent":101,"entry_id":11,"serial_number":8,"modifier_subclass":2902074031,'
            '"stat":"health","tier":3,"game_time":42}\n\n'
            'event: player_controller_entity_update\n'
            'data: {"steam_id":1001,"kills":2,"game_time":43}\n\n'
            'event: end\ndata: {}\n\n'
        )
        client = DeadlockLiveClient(
            session=FakeSSESession(FakeSSEResponse(body))
        )  # type: ignore[arg-type]

        snapshots = [
            snapshot
            async for snapshot in client.stream_match_snapshots(
                123,
                "https://relay.example.test/match/123",
            )
        ]

        self.assertEqual(
            [item.players[0].statue_buff_count for item in snapshots],
            [1, 2, 2],
        )
        self.assertEqual(snapshots[-1].players[0].statue_tiers("health"), (1, 0, 1))

    async def test_collects_twelve_players_and_excludes_sourcetv(self) -> None:
        events = [
            'event: player_controller_entity_create\n'
            'data: {"steam_id":0,"steam_name":"SourceTV","player_slot":1}\n\n'
        ]
        for slot in range(1, 13):
            events.append(
                'event: player_controller_entity_create\n'
                f'data: {{"steam_id":{1000 + slot},"steam_name":"Player {slot}",'
                f'"player_slot":{slot},"team":{2 if slot <= 6 else 3},'
                f'"hero_id":{slot},"kills":1,"deaths":2,"assists":3,'
                '"net_worth":12345,"game_time":456.5}\n\n'
            )
        events.append(
            'event: player_controller_entity_update\n'
            'data: {"steam_id":1001,"steam_name":"Player 1","player_slot":1,'
            '"team":2,"hero_id":1,"game_time":456.5}\n\n'
        )
        session = FakeSSESession(FakeSSEResponse("".join(events)))
        client = DeadlockLiveClient(session=session)  # type: ignore[arg-type]

        snapshot = await client.get_match_players(
            98832895,
            "https://relay.example.test/match/98832895",
        )

        self.assertEqual(snapshot.match_id, 98832895)
        self.assertEqual(snapshot.game_time_seconds, 456.5)
        self.assertEqual(len(snapshot.players), 12)
        self.assertNotIn(0, {player.account_id for player in snapshot.players})
        self.assertEqual(session.url, "http://127.0.0.1:3000/v1/live/demo/events")
        self.assertEqual(
            session.params,
            {
                "broadcast_url": "https://relay.example.test/match/98832895",
                "subscribed_entities": "player_controller",
            },
        )

    async def test_first_update_completes_a_smaller_mode_roster(self) -> None:
        events = []
        for slot in range(1, 9):
            events.append(
                'event: player_controller_entity_create\n'
                f'data: {{"steam_id":{2000 + slot},"steam_name":"Player {slot}",'
                f'"player_slot":{slot},"team":{2 if slot <= 4 else 3}}}\n\n'
            )
        events.append('event: tick_end\ndata: {"tick":1}\n\n')
        session = FakeSSESession(FakeSSEResponse("".join(events)))

        snapshot = await DeadlockLiveClient(session=session).get_match_players(  # type: ignore[arg-type]
            123,
            "https://relay.example.test/match/123",
        )

        self.assertEqual(len(snapshot.players), 8)

    async def test_streams_updated_match_snapshots_without_losing_partial_fields(self) -> None:
        events = []
        for slot in range(1, 13):
            events.append(
                'event: player_controller_entity_create\n'
                f'data: {{"steam_id":{3000 + slot},"steam_name":"Player {slot}",'
                f'"player_slot":{slot},"team":{2 if slot <= 6 else 3},'
                f'"hero_id":{slot},"kills":1,"deaths":2,"assists":3,'
                '"net_worth":10000,"game_time":100}\n\n'
            )
        events.append(
            'event: player_controller_entity_update\n'
            'data: {"steam_id":3001,"kills":2,"net_worth":11000,"game_time":120}\n\n'
            'event: end\ndata: {}\n\n'
        )
        client = DeadlockLiveClient(
            session=FakeSSESession(FakeSSEResponse("".join(events)))
        )  # type: ignore[arg-type]

        snapshots = [
            snapshot
            async for snapshot in client.stream_match_snapshots(
                789,
                "https://relay.example.test/match/789",
            )
        ]

        self.assertEqual(len(snapshots), 2)
        updated = snapshots[-1].players[0]
        self.assertEqual(updated.kills, 2)
        self.assertEqual(updated.deaths, 2)
        self.assertEqual(updated.assists, 3)
        self.assertEqual(updated.hero_id, 1)
        self.assertEqual(updated.net_worth, 11_000)
        self.assertEqual(snapshots[-1].game_time_seconds, 120)

    async def test_inventory_is_replaced_only_when_upgrades_is_included(self) -> None:
        body = (
            'event: player_controller_entity_create\n'
            'data: {"steam_id":1001,"steam_name":"Ducky","player_slot":1,'
            '"team":2,"upgrades":[101,202,303],"game_time":100}\n\n'
            'event: tick_end\ndata: {"tick":1}\n\n'
            'event: player_controller_entity_update\n'
            'data: {"steam_id":1001,"kills":1,"game_time":101}\n\n'
            'event: player_controller_entity_update\n'
            'data: {"steam_id":1001,"upgrades":[101,303],"game_time":102}\n\n'
            'event: player_controller_entity_update\n'
            'data: {"steam_id":1001,"upgrades":[],"game_time":103}\n\n'
            'event: end\ndata: {}\n\n'
        )
        client = DeadlockLiveClient(
            session=FakeSSESession(FakeSSEResponse(body))
        )  # type: ignore[arg-type]

        snapshots = [
            snapshot
            async for snapshot in client.stream_match_snapshots(
                123,
                "https://relay.example.test/match/123",
            )
        ]

        inventories = [snapshot.players[0].upgrades for snapshot in snapshots]
        self.assertEqual(
            inventories,
            [
                (101, 202, 303),
                (101, 202, 303),
                (101, 303),
                (),
            ],
        )

    async def test_streams_chat_messages_until_end_event(self) -> None:
        body = (
            'event: tick_end\ndata: {"tick":1}\n\n'
            'event: chat_message\n'
            'data: {"steam_id":123,"steam_name":"Ducky","text":"gl hf",'
            '"game_time":65.2,"all_chat":true}\n\n'
            'event: end\ndata: {}\n\n'
        )
        session = FakeSSESession(FakeSSEResponse(body))
        client = DeadlockLiveClient(session=session)  # type: ignore[arg-type]

        messages = [
            message
            async for message in client.stream_chat_messages(456)
        ]

        self.assertEqual(
            messages,
            [LiveChatMessage(123, "Ducky", "gl hf", 65.2, True)],
        )
        self.assertEqual(
            session.params,
            {
                "subscribed_entities": "player_controller",
                "subscribed_chat_messages": "true",
            },
        )
        self.assertEqual(
            session.url,
            "http://127.0.0.1:3000/v1/matches/456/live/demo/events",
        )

    def test_chat_format_escapes_mentions_and_markdown(self) -> None:
        rendered = _format_chat_message(
            LiveChatMessage(
                123,
                "**Ducky**",
                "@everyone visit **mid** now",
                65.2,
                True,
            )
        )

        self.assertIn("`[1:05]`", rendered)
        self.assertIn("All", rendered)
        self.assertNotIn("@everyone", rendered)
        self.assertNotIn("****Ducky****", rendered)
        self.assertLessEqual(len(rendered), 2_000)

        team_rendered = _format_chat_message(
            LiveChatMessage(1, "A", "rotate", 1, False)
        )
        self.assertIn("· Team", team_rendered)

    def test_chat_commands_are_registered(self) -> None:
        command_names = {command.name for command in DeadlockCog.deadlock.commands}
        self.assertIn("ask", command_names)
        self.assertIn("player", command_names)
        self.assertIn("chat", command_names)
        self.assertIn("chat-stop", command_names)
        self.assertIn("watch", command_names)
        self.assertIn("companion-pair", command_names)
        self.assertIn("companion-disable", command_names)
        self.assertNotIn("watchtest", command_names)

    def test_match_commands_accept_screenshots(self) -> None:
        commands = {command.name: command for command in DeadlockCog.deadlock.commands}
        self.assertNotIn("live", commands)
        for command_name in ("scout", "chat", "watch", "chat-stop", "watch-stop"):
            parameter_names = {parameter.name for parameter in commands[command_name].parameters}
            self.assertIn("match_id", parameter_names)
            self.assertIn("screenshot", parameter_names)


class DeadlockItemAnalysisTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.items = (
            ItemSummary(1, "Glass Cannon", "https://example.test/1.webp", "weapon", 4, 6200, True),
            ItemSummary(2, "Lucky Shot", None, "weapon", 4, 6200, True),
            ItemSummary(3, "Ricochet", None, "weapon", 4, 6200, True),
            ItemSummary(4, "Silencer", None, "weapon", 4, 6200, True),
            ItemSummary(5, "Decay", None, "spirit", 2, 1600, True),
        )
        self.ranks = tuple(
            RankAsset(tier, name)
            for tier, name in enumerate(
                (
                    "Obscurus",
                    "Initiate",
                    "Seeker",
                    "Acolyte",
                    "Sentinel",
                    "Mystic",
                    "Ritualist",
                    "Emissary",
                    "Oracle",
                    "Phantom",
                    "Ascendant",
                    "Eternus",
                )
            )
        )

    def test_parses_item_and_rank_ranges_from_natural_language(self) -> None:
        parsed = parse_item_question(
            "How good is Glass Cannon in Oracle V to Phantom II?",
            self.items,
            self.ranks,
        )

        self.assertEqual(parsed.item.name, "Glass Cannon")
        self.assertEqual(parsed.minimum_badge, 85)
        self.assertEqual(parsed.maximum_badge, 92)
        self.assertEqual(parsed.rank_label, "Oracle V–Phantom II")

    def test_parses_discord_style_questions_with_typos_and_missing_punctuation(self) -> None:
        cases = (
            ("glass cannon oracle phantom", 81, 96, "Oracle–Phantom"),
            ("how good glass canon oracle to phantom", 81, 96, "Oracle–Phantom"),
            ("HOW GOOD IS GLASS CANNON ORACLE-PHANTOM", 81, 96, "Oracle–Phantom"),
            ("is glass cannon gud orcale thru phatom", 81, 96, "Oracle–Phantom"),
            ("glass cannon oracle 5 phantom 2", 85, 92, "Oracle V–Phantom II"),
            ("glass cannon oracle5 phantom2", 85, 92, "Oracle V–Phantom II"),
            ("glass cannon??? oracle...phantom!!!", 81, 96, "Oracle–Phantom"),
        )

        for question, minimum, maximum, label in cases:
            with self.subTest(question=question):
                parsed = parse_item_question(question, self.items, self.ranks)
                self.assertEqual(parsed.item.name, "Glass Cannon")
                self.assertEqual(parsed.minimum_badge, minimum)
                self.assertEqual(parsed.maximum_badge, maximum)
                self.assertEqual(parsed.rank_label, label)

        typo = parse_item_question("is decya gud in phatom", self.items, self.ranks)
        self.assertEqual(typo.item.name, "Decay")
        self.assertEqual(typo.rank_label, "Phantom")

        rank_typo = parse_item_question("decay ritualst", self.items, self.ranks)
        self.assertEqual(rank_typo.rank_label, "Ritualist")

    def test_question_without_rank_uses_all_ranks(self) -> None:
        parsed = parse_item_question("Is Glass Cannon good?", self.items, self.ranks)

        self.assertIsNone(parsed.minimum_badge)
        self.assertIsNone(parsed.maximum_badge)
        self.assertEqual(parsed.rank_label, "all ranks")

    def test_parses_hero_item_comparisons_without_purchase_order(self) -> None:
        heroes = (
            HeroSummary(1, "Haze", None),
            HeroSummary(2, "Lady Geist", None),
        )
        cases = (
            "glass cannon on haze vs decay",
            "how gud is glass canon for hze compared to decay???",
            "glass cannon haze instead of decay",
        )
        for question in cases:
            with self.subTest(question=question):
                parsed = parse_item_question(question, self.items, self.ranks, heroes)
                self.assertEqual(parsed.item.name, "Glass Cannon")
                self.assertEqual(parsed.comparison_item.name, "Decay")
                self.assertEqual(parsed.hero.name, "Haze")

    def test_parses_realistic_discord_hero_comparison_errors(self) -> None:
        heroes = (
            HeroSummary(1, "Haze", None),
            HeroSummary(2, "Lady Geist", None),
        )
        cases = (
            ("glasscannon haze v decay", "all ranks"),
            ("is glass cannon on haze better than decay", "all ranks"),
            ("how gud glass canon on hze compard to decya", "all ranks"),
            ("glass cannon@haze vs decay no punctuation lol", "all ranks"),
            ("GLASS CANNON HAZE VERSUS DECAY!!!", "all ranks"),
            ("glass cannon for haze compared 2 decay oracle", "Oracle"),
            ("glass canon hze against decy phatom", "Phantom"),
            ("glasscannon on haze instead of decay?", "all ranks"),
            ("yo is glass cannon good haze vs decay", "all ranks"),
        )
        for question, rank_label in cases:
            with self.subTest(question=question):
                parsed = parse_item_question(question, self.items, self.ranks, heroes)
                self.assertEqual(parsed.item.name, "Glass Cannon")
                self.assertEqual(parsed.comparison_item.name, "Decay")
                self.assertEqual(parsed.hero.name, "Haze")
                self.assertEqual(parsed.rank_label, rank_label)

    def test_rank_word_inside_item_name_is_not_used_as_rank_filter(self) -> None:
        items = self.items + (
            ItemSummary(6, "Phantom Strike", None, "spirit", 4, 6200, True),
        )

        parsed = parse_item_question("Is Phantom Strike good?", items, self.ranks)

        self.assertEqual(parsed.item.name, "Phantom Strike")
        self.assertIsNone(parsed.minimum_badge)
        self.assertEqual(parsed.rank_label, "all ranks")

    def test_rejects_question_without_known_item(self) -> None:
        with self.assertRaisesRegex(ValueError, "could not find an item"):
            parse_item_question("Is Made Up Thing good in Oracle?", self.items, self.ranks)

    def test_rejects_ambiguous_item_typo_instead_of_guessing(self) -> None:
        items = self.items + (
            ItemSummary(7, "Glas Cannon", None, "weapon", 4, 6200, True),
        )

        with self.assertRaisesRegex(ValueError, "ambiguous"):
            parse_item_question("is gass cannon good", items, self.ranks)

    def test_rejects_incomplete_discord_comparison(self) -> None:
        with self.assertRaisesRegex(ValueError, "both sides"):
            parse_item_question("glass cannon on haze vs", self.items, self.ranks)

    async def test_service_builds_and_caches_current_patch_analysis(self) -> None:
        patch_summary = PatchSummary("Minor Update - 11-04-2026", 1_762_317_750, "https://example.test/patch")
        stats = (
            ItemStats(1, 72, 48, 120, 110, 1500.0, 0.0),
            ItemStats(2, 50, 50, 100, 90, 1450.0, 0.0),
            ItemStats(3, 52, 48, 100, 91, 1550.0, 0.0),
            ItemStats(4, 51, 49, 100, 89, 1600.0, 0.0),
        )
        client = SimpleNamespace(
            get_items=AsyncMock(return_value=self.items),
            get_rank_assets=AsyncMock(return_value=self.ranks),
            get_latest_gameplay_patch=AsyncMock(return_value=patch_summary),
            get_item_stats=AsyncMock(return_value=stats),
        )
        service = DeadlockService(client)  # type: ignore[arg-type]

        result = await service.answer_item_question(
            "How good is Glass Cannon in Oracle to Phantom?"
        )
        again = await service.answer_item_question(
            "Is Glass Cannon good from Oracle through Phantom?"
        )

        self.assertEqual(result.verdict, "Strong in this range")
        self.assertAlmostEqual(result.peer_win_rate or 0, 0.51)
        self.assertEqual(result.rank_label, "Oracle–Phantom")
        self.assertEqual(again, result)
        client.get_item_stats.assert_awaited_once()
        client.get_latest_gameplay_patch.assert_awaited_once()

    async def test_service_filters_deadlock_comparison_by_hero(self) -> None:
        patch_summary = PatchSummary("Patch", 1_762_317_750, "https://example.test/patch")
        stats = (
            ItemStats(1, 60, 40, 100, 90, 1500.0, 0.0),
            ItemStats(5, 45, 55, 100, 88, 1450.0, 0.0),
        )
        heroes = (HeroSummary(7, "Haze", None),)
        client = SimpleNamespace(
            get_items=AsyncMock(return_value=self.items),
            get_heroes=AsyncMock(return_value=heroes),
            get_rank_assets=AsyncMock(return_value=self.ranks),
            get_latest_gameplay_patch=AsyncMock(return_value=patch_summary),
            get_item_stats=AsyncMock(return_value=stats),
        )

        interpreter = SimpleNamespace(
            interpret=AsyncMock(
                return_value=InterpretedItemQuestion(
                    game="deadlock",
                    intent="compare",
                    subject_type="item",
                    primary_subject="Glass Cannon",
                    comparison_subject="Decay",
                    character_context="Haze",
                    item_position=None,
                    minimum_rank="Oracle",
                    maximum_rank=None,
                    rank_scope="exact",
                    metrics=("win_rate",),
                    match_mode="ranked",
                    role="any",
                    lane_scope="any",
                    result_limit=5,
                    sort_by="win_rate",
                    sort_direction="high",
                    needs_clarification=False,
                    clarification=None,
                    confidence="high",
                )
            )
        )
        result = await DeadlockService(
            client, question_interpreter=interpreter
        ).answer_item_question(
            "would glass cannon be a better pickup than decay for hze around oracle"
        )

        self.assertEqual(result.hero.name, "Haze")
        self.assertEqual(result.comparison_item.name, "Decay")
        self.assertEqual(result.comparison_stats, stats[1])
        self.assertAlmostEqual(result.win_rate_delta or 0, 0.15)
        client.get_item_stats.assert_awaited_once_with(
            minimum_timestamp=patch_summary.published_at,
            minimum_badge=81,
            maximum_badge=86,
            hero_id=7,
        )
        interpreter.interpret.assert_awaited_once_with(
            "would glass cannon be a better pickup than decay for hze around oracle",
            game="deadlock",
        )

    async def test_flexible_hero_questions_route_to_ranked_hero_analytics(self) -> None:
        patch_summary = PatchSummary("Patch", 1_762_317_750, "https://example.test/patch")
        heroes = (
            HeroSummary(7, "Haze", "https://example.test/haze.png"),
            HeroSummary(8, "Warden", None),
        )
        rows = (
            HeroStats(7, 560, 440, 1000, 12_000, 9000, 7000, 11000, 2_000_000),
            HeroStats(8, 500, 500, 1000, 12_000, 8000, 8000, 10000, 1_800_000),
        )
        interpretation = InterpretedItemQuestion(
            game="deadlock",
            intent="analyze",
            subject_type="character",
            primary_subject="Haze",
            comparison_subject=None,
            character_context=None,
            item_position=None,
            minimum_rank="Oracle",
            maximum_rank=None,
            rank_scope="and_above",
            metrics=("win_rate", "pick_rate", "sample_size"),
            match_mode="ranked",
            role="any",
            lane_scope="any",
            result_limit=5,
            sort_by="win_rate",
            sort_direction="high",
            needs_clarification=False,
            clarification=None,
            confidence="high",
        )
        interpreter = SimpleNamespace(interpret=AsyncMock(return_value=interpretation))
        client = SimpleNamespace(
            get_heroes=AsyncMock(return_value=heroes),
            get_rank_assets=AsyncMock(return_value=self.ranks),
            get_latest_gameplay_patch=AsyncMock(return_value=patch_summary),
            get_hero_stats=AsyncMock(return_value=rows),
        )
        service = DeadlockService(client, question_interpreter=interpreter)  # type: ignore[arg-type]

        realistic_questions = (
            "is haze good oracle+",
            "hze any gud in orcale plus",
            "HAZE GOOD ORACLE AND ABOVE",
            "yo hows haze doing oracle+ no punctuation",
        )
        for question in realistic_questions:
            with self.subTest(question=question):
                result = await service.answer_question(question)
                self.assertIsInstance(result, HeroAnalysis)
                self.assertEqual(result.hero.name, "Haze")
                self.assertAlmostEqual(result.stats.win_rate or 0, 0.56)
                self.assertEqual(result.rank_label, "Oracle+")

        client.get_hero_stats.assert_awaited_with(
            minimum_timestamp=patch_summary.published_at,
            minimum_badge=81,
            maximum_badge=None,
            match_mode="ranked",
        )

    async def test_routes_meta_items_counters_and_synergies(self) -> None:
        patch_summary = PatchSummary("Patch", 1_762_317_750, "https://example.test/patch")
        heroes = (
            HeroSummary(7, "Haze", None),
            HeroSummary(8, "Warden", None),
            HeroSummary(9, "Ivy", None),
        )
        hero_rows = (
            HeroStats(7, 55, 45, 100, 1200),
            HeroStats(8, 48, 52, 100, 1200),
            HeroStats(9, 60, 40, 100, 1200),
        )
        item_rows = (
            ItemStats(1, 60, 40, 100, 90, 1500.0, 0.0),
            ItemStats(2, 45, 55, 100, 70, 1400.0, 0.0),
        )
        client = SimpleNamespace(
            get_heroes=AsyncMock(return_value=heroes),
            get_rank_assets=AsyncMock(return_value=self.ranks),
            get_latest_gameplay_patch=AsyncMock(return_value=patch_summary),
            get_hero_stats=AsyncMock(return_value=hero_rows),
            get_items=AsyncMock(return_value=self.items),
            get_item_stats=AsyncMock(return_value=item_rows),
            get_hero_counter_stats=AsyncMock(return_value=(
                HeroRelationshipStats(7, 8, 40, 100),
                HeroRelationshipStats(7, 9, 55, 100),
            )),
            get_hero_synergy_stats=AsyncMock(return_value=(
                HeroRelationshipStats(7, 8, 52, 100),
                HeroRelationshipStats(7, 9, 61, 100),
            )),
        )
        interpreter = SimpleNamespace(interpret=AsyncMock())
        service = DeadlockService(client, question_interpreter=interpreter)  # type: ignore[arg-type]

        def plan(intent: str, *, subject_type: str = "character"):
            return InterpretedItemQuestion(
                game="deadlock",
                intent=intent,
                subject_type=subject_type,
                primary_subject="Haze" if intent in {"matchup", "synergy"} else None,
                comparison_subject=None,
                character_context="Haze" if intent == "recommend" else None,
                item_position=None,
                minimum_rank="Oracle",
                maximum_rank=None,
                rank_scope="exact",
                metrics=("win_rate", "sample_size"),
                match_mode="ranked",
                role="any",
                lane_scope="any",
                result_limit=2,
                sort_by="win_rate",
                sort_direction="high",
                needs_clarification=False,
                clarification=None,
                confidence="high",
            )

        cases = (
            ("top 2 heros oracle", plan("rank"), "Hero meta", "Ivy"),
            ("best items haze oracle", plan("recommend", subject_type="item"), "Item recommendations", "Glass Cannon"),
            ("who counters hze oracle", plan("matchup"), "Counters and matchups", "Warden"),
            ("best teamates haze oracle", plan("synergy"), "Hero synergies", "Ivy"),
        )
        for question, interpretation, category, first_name in cases:
            interpreter.interpret.return_value = interpretation
            with self.subTest(question=question):
                result = await service.answer_question(question)
                self.assertIsInstance(result, RankedInsightsAnalysis)
                self.assertEqual(result.category, category)
                self.assertEqual(result.entries[0].name, first_name)

    def test_wilson_interval_contains_observed_rate(self) -> None:
        low, high = wilson_interval(60, 100)
        self.assertLess(low, 0.6)
        self.assertGreater(high, 0.6)


class DeadlockFormatterTests(unittest.TestCase):
    def test_item_analysis_embed_shows_numbers_without_a_verdict(self) -> None:
        analysis = ItemAnalysis(
            item=self._analysis_item(),
            stats=ItemStats(1, 72, 48, 120, 110, 1500.0, 0.0),
            patch=PatchSummary("Minor Update - 11-04-2026", 1_762_317_750, "https://example.test/patch"),
            rank_label="Oracle–Phantom",
            minimum_badge=81,
            maximum_badge=96,
            peer_win_rate=0.51,
            peer_count=3,
            confidence_low=0.51,
            confidence_high=0.68,
            verdict="Strong in this range",
        )

        embed = build_item_analysis_embed(analysis)

        self.assertEqual(embed.title, "Glass Cannon")
        self.assertIn("60.0% WR", embed.fields[0].value)
        self.assertIn("120 purchases", embed.fields[0].value)
        self.assertEqual(embed.fields[1].value, "51.0% median WR · 3 in cohort")
        self.assertEqual(embed.fields[2].value, "+9.0 pp")
        self.assertIn("Oracle–Phantom", embed.description)
        self.assertEqual(embed.url, "https://example.test/patch")

    @staticmethod
    def _analysis_item() -> ItemSummary:
        return ItemSummary(
            1,
            "Glass Cannon",
            "https://example.test/glass.webp",
            "weapon",
            4,
            6200,
            True,
        )

    def test_live_match_embed_lists_players_by_team(self) -> None:
        snapshot = LiveMatchSnapshot(
            match_id=98832895,
            game_time_seconds=456.5,
            players=(
                LivePlayer(1001, "Ducky", 1, 2, 1, 4, 2, 8, 12_345),
                LivePlayer(1002, "Goose", 2, 3, 7, 1, 3, 2, 9_876),
            ),
            heroes=(HeroSummary(1, "Infernus", None), HeroSummary(2, "Seven", None)),
        )

        embed = build_live_match_embed(snapshot, highlighted_account_id=1001)

        self.assertEqual(embed.title, "Deadlock match 98832895")
        self.assertEqual(len(embed.fields), 2)
        self.assertIn("**Ducky** — Infernus — 4/2/8", embed.fields[0].value)
        self.assertIn("Goose — Seven — 1/3/2", embed.fields[1].value)

    def test_live_match_embed_displays_connection_and_end_states(self) -> None:
        snapshot = LiveMatchSnapshot(
            98832895,
            840,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 4, 2, 8, 12_345),),
        )

        reconnecting = build_live_match_embed(snapshot, stream_status="reconnecting")
        unavailable = build_live_match_embed(snapshot, stream_status="unreachable")
        ended = build_live_match_embed(snapshot, stream_status="ended")

        self.assertIn("Reconnecting", reconnecting.title)
        self.assertIn("14:00", reconnecting.description)
        self.assertIn("unreachable", unavailable.description)
        self.assertIn("Ended", ended.title)
        self.assertIn("match has ended", ended.description)

    def test_watch_tabs_render_detailed_match_views(self) -> None:
        player = LivePlayer(
            1001,
            "Ducky",
            1,
            2,
            1,
            4,
            2,
            8,
            12_345,
            assigned_lane=3,
            denies=4,
            last_hits=80,
            hero_healing=1_500,
            self_healing=900,
            hero_damage=20_000,
            objective_damage=4_500,
            upgrades=(101, 202),
            statue_buffs=(
                StatueBuff("health", 1, 305643471, 1),
                StatueBuff("spirit", 2, 3992882918, 2),
            ),
        )
        snapshot = LiveMatchSnapshot(
            98832895,
            600,
            (player,),
            (HeroSummary(1, "Infernus", None),),
        )

        combat = build_watch_tab_embed(snapshot, "combat")
        economy = build_watch_tab_embed(snapshot, "economy")
        builds = build_watch_tab_embed(snapshot, "builds")
        statues = build_watch_tab_embed(snapshot, "statues")
        timeline = build_watch_tab_embed(snapshot, "timeline", timeline=("A kill",))
        detail = build_watch_tab_embed(snapshot, "player", selected_account_id=1001)

        self.assertIn("Combat", combat.title)
        self.assertIn("20.0k", combat.fields[0].value)
        self.assertIn("80", economy.fields[0].value)
        self.assertIn("101", builds.fields[0].value)
        self.assertIn("Golden Statues", statues.title)
        self.assertIn("HP `1/0/0`", statues.fields[0].value)
        self.assertIn("Spirit `0/1/0`", statues.fields[0].value)
        self.assertIn("A kill", timeline.description)
        self.assertTrue(any(field.name == "Damage" for field in detail.fields))

    def test_reconnect_snapshot_filter_rejects_replayed_old_state(self) -> None:
        player = LivePlayer(1001, "Ducky", 1, 2, 1, 1, 0, 0, 10_000)
        current = LiveMatchSnapshot(123, 840, (player,))
        replayed = LiveMatchSnapshot(123, 300, (player,))
        advanced = LiveMatchSnapshot(
            123,
            850,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 2, 0, 0, 11_000),),
        )
        kill_at_current_time = LiveMatchSnapshot(
            123,
            840,
            (player,),
            kill_events=(LiveKillEvent(500, 840, 1001, 1002),),
        )

        self.assertFalse(_newer_live_snapshot(replayed, current))
        self.assertTrue(_newer_live_snapshot(advanced, current))
        self.assertTrue(_newer_live_snapshot(kill_at_current_time, current))

    def test_scout_embed_explains_rank_history_and_form(self) -> None:
        live_player = LivePlayer(1001, "Ducky", 1, 2, 1, 0, 0, 0, 0)
        scout = MatchScout(
            match_id=98832895,
            game_time_seconds=65,
            players=(
                ScoutedPlayer(
                    player=live_player,
                    hero=HeroSummary(1, "Infernus", None),
                    rank=PlayerRank(8, 5),
                    rank_name="Oracle",
                    experience=HeroExperience(1001, 1, 50, 30, 999),
                    recent_outcomes=("W", "W", "L", "W", "L"),
                    total_matches=200,
                    total_wins=96,
                    top_heroes=(
                        HeroRecord(
                            HeroExperience(1001, 2, 80, 48, 998),
                            HeroSummary(2, "Seven", None),
                        ),
                        HeroRecord(
                            HeroExperience(1001, 1, 50, 30, 999),
                            HeroSummary(1, "Infernus", None),
                        ),
                    ),
                ),
            ),
        )

        embeds = build_scout_overview_embeds(scout, highlighted_account_id=1001)

        self.assertEqual(len(embeds), 2)
        self.assertEqual(embeds[1].title, "Amber")
        self.assertEqual(embeds[1].fields[0].name, "Ducky · You")
        value = embeds[1].fields[0].value
        self.assertIn("**Infernus**", value)
        self.assertIn("Oracle V · 200 total games", value)
        self.assertIn("50 (25%) hero games · 60% WR", value)
        self.assertIn("`96W–104L | 48%`", value)

        detail = build_scout_player_embed(scout, 0, highlighted_account_id=1001)
        self.assertIn("Player 1 of 1", detail.description)
        self.assertIn("Your linked account", detail.description)
        self.assertTrue(any(field.name == "Rank" and field.value == "Oracle V" for field in detail.fields))
        self.assertTrue(
            any(
                field.name == "Hero history"
                and "50 (25%) hero games" in field.value
                for field in detail.fields
            )
        )
        top_heroes = next(field.value for field in detail.fields if field.name == "Top heroes")
        self.assertIn("**Seven** — 80 games · 60% WR · 40% played", top_heroes)
        self.assertIn("**Infernus** — 50 games · 60% WR · 25% played", top_heroes)
        self.assertTrue(any("steamcommunity.com/profiles/" in field.value for field in detail.fields))

    def test_player_lookup_embed_shows_identity_and_recorded_stats(self) -> None:
        profile = SteamProfile(
            account_id=1001,
            personaname="Ducky",
            profile_url="https://steamcommunity.com/profiles/76561197960266729",
            avatar_url="https://example.test/avatar.jpg",
            country_code="CA",
            matches_played_last_30_days=14,
        )
        player = PlayerLookup(
            profile=profile,
            rank=PlayerRank(8, 5),
            rank_name="Oracle",
            recent_outcomes=("W", "L", "W"),
            total_matches=50,
            total_wins=26,
            top_heroes=(
                HeroRecord(
                    HeroExperience(1001, 1, 30, 18, 999),
                    HeroSummary(1, "Infernus", None),
                ),
            ),
        )

        embed = build_player_lookup_embed(player)

        self.assertEqual(embed.title, "Ducky")
        self.assertEqual(embed.url, profile.profile_url)
        self.assertTrue(any(field.name == "Rank" and field.value == "Oracle V" for field in embed.fields))
        history = next(field.value for field in embed.fields if field.name == "Recorded history")
        self.assertIn("50", history)
        self.assertIn("52%", history)
        self.assertIn("14 in the last 30 days", history)
        heroes = next(field.value for field in embed.fields if field.name == "Top heroes")
        self.assertIn("Infernus", heroes)
        self.assertIn("60% WR", heroes)

    def test_player_hero_embed_shows_detailed_performance(self) -> None:
        profile = SteamProfile(1001, "Ducky", "https://example.test", None, "CA", 14)
        experience = HeroExperience(
            1001,
            1,
            20,
            12,
            999,
            time_played_seconds=36_000,
            kills=100,
            deaths=60,
            assists=140,
            permanent_buffs=30,
            permanent_buff_matches=10,
            permanent_buffs_per_minute=0.15,
            average_first_permanent_buff_time_seconds=455.5,
            damage_per_minute=1_250,
            objective_damage_per_minute=300,
            net_worth_per_minute=1_100,
            last_hits_per_minute=8.5,
            denies_per_match=2.1,
            accuracy=0.45,
            crit_shot_rate=0.12,
            mvp_rank_counts=(3, 2, 1),
            mvp_rated_matches=18,
        )
        player = PlayerLookup(
            profile,
            PlayerRank(8, 5),
            "Oracle",
            ("W", "L"),
            20,
            12,
            (HeroRecord(experience, HeroSummary(1, "Infernus", None)),),
            "ranked",
        )

        embed = build_player_hero_embed(player, 0)

        self.assertIn("Infernus", embed.title)
        self.assertIn("Ranked hero performance", embed.description)
        combat = next(field.value for field in embed.fields if field.name == "Combat")
        self.assertIn("5.0 / 3.0 / 7.0", combat)
        damage = next(field.value for field in embed.fields if field.name == "Damage")
        self.assertIn("1,250/min", damage)
        permanent_buffs = next(
            field.value for field in embed.fields if field.name == "Permanent buffs"
        )
        self.assertIn("3.0/game", permanent_buffs)
        self.assertIn("7:35", permanent_buffs)

    def test_player_search_results_show_numbered_profiles_and_avatars(self) -> None:
        profiles = (
            SteamProfile(
                1001,
                "Ducky",
                "https://steamcommunity.com/profiles/76561197960266729",
                "https://example.test/ducky.jpg",
                "CA",
                14,
            ),
            SteamProfile(
                1002,
                "Ducky",
                "https://steamcommunity.com/profiles/76561197960266730",
                "https://example.test/other.jpg",
                None,
                3,
            ),
        )

        embeds = build_player_search_embeds(profiles)

        self.assertEqual([embed.title for embed in embeds], ["1. Ducky", "2. Ducky"])
        self.assertEqual(embeds[0].thumbnail.url, "https://example.test/ducky.jpg")
        self.assertIn("Account `1002`", embeds[1].description)
        self.assertIn("3 matches in the last 30 days", embeds[1].description)

    def test_full_scout_overview_is_two_six_card_team_grids(self) -> None:
        players = tuple(
            ScoutedPlayer(
                player=LivePlayer(
                    2000 + index,
                    f"Player {index}",
                    index,
                    2 if index <= 6 else 3,
                    index,
                    0,
                    0,
                    0,
                    0,
                ),
                hero=HeroSummary(index, f"Hero {index}", None),
                rank=PlayerRank(8, 3),
                rank_name="Oracle",
                experience=HeroExperience(2000 + index, index, 100, 55, 999),
                recent_outcomes=("W", "L", "W", "W", "L"),
                total_matches=400,
            )
            for index in range(1, 13)
        )

        embeds = build_scout_overview_embeds(MatchScout(123, 65, players))

        self.assertEqual(len(embeds), 3)
        self.assertEqual([len(embed.fields) for embed in embeds], [0, 6, 6])
        self.assertTrue(all(field.inline for embed in embeds[1:] for field in embed.fields))
        self.assertTrue(all(len(field.value) < 1024 for embed in embeds for field in embed.fields))


class FakeScoutAPI:
    def __init__(self) -> None:
        self.ranked_season_start = 1_793_908_800
        self.ranked_season_calls = 0
        self.rank_calls = 0
        self.history_calls = 0
        self.history_match_modes: list[int | None] = []
        self.history_minimum_timestamps: list[int | None] = []
        self.experience_calls = 0
        self.experience_match_modes: list[str | None] = []
        self.experience_minimum_timestamps: list[int | None] = []
        self.asset_calls = 0
        self.broadcast_url_calls = 0
        self.hero_asset_calls = 0
        self.item_asset_calls = 0
        self.image_download_calls = 0
        self.active_match_calls = 0

    async def get_active_matches(self) -> tuple[ActiveMatch, ...]:
        self.active_match_calls += 1
        standard_players = tuple(
            ActivePlayer(index + 1, None, None, None, False) for index in range(12)
        )
        street_brawl_players = tuple(
            ActivePlayer(index + 101, None, None, None, False) for index in range(8)
        )
        return (
            ActiveMatch(
                111,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                standard_players,
            ),
            ActiveMatch(
                222,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                street_brawl_players,
            ),
        )

    async def get_live_broadcast_url(self, match_id: int) -> str:
        self.broadcast_url_calls += 1
        return f"https://relay.example.test/match/{match_id}"

    async def get_heroes(self) -> tuple[HeroSummary, ...]:
        self.hero_asset_calls += 1
        return (HeroSummary(1, "Infernus", "https://example.test/hero.webp"),)

    async def get_items(self) -> tuple[ItemSummary, ...]:
        self.item_asset_calls += 1
        return (
            ItemSummary(
                1548066885,
                "Extended Magazine",
                "https://example.test/item.webp",
                "weapon",
                1,
                800,
                True,
            ),
            ItemSummary(2, "Internal Ability", None, None, None, None, False),
        )

    async def get_asset_bytes(self, url: str) -> bytes:
        self.image_download_calls += 1
        return f"image:{url}".encode()

    async def get_player_rank(self, account_id: int) -> PlayerRank:
        self.rank_calls += 1
        return PlayerRank(8, 5)

    async def get_latest_ranked_season_start(self) -> int:
        self.ranked_season_calls += 1
        return self.ranked_season_start

    async def get_player_history(
        self,
        account_id: int,
        *,
        match_mode: int | None = None,
        minimum_timestamp: int | None = None,
    ) -> PlayerHistory:
        self.history_calls += 1
        self.history_match_modes.append(match_mode)
        self.history_minimum_timestamps.append(minimum_timestamp)
        return PlayerHistory(account_id, ("W", "L"))

    async def get_hero_experience(
        self,
        account_ids: list[int],
        hero_ids: list[int] | None = None,
        *,
        match_mode: str | None = None,
        minimum_timestamp: int | None = None,
    ):
        self.experience_calls += 1
        self.experience_match_modes.append(match_mode)
        self.experience_minimum_timestamps.append(minimum_timestamp)
        return tuple(
            experience
            for account_id in account_ids
            for experience in (
                HeroExperience(account_id, 1, 20, 11, 999),
                HeroExperience(account_id, 2, 30, 15, 998),
            )
        )

    async def get_rank_assets(self):
        self.asset_calls += 1
        return (RankAsset(8, "Oracle"),)


class FakeScoutLiveClient:
    def __init__(self) -> None:
        self.broadcast_urls: list[str] = []

    async def get_match_players(
        self,
        match_id: int,
        broadcast_url: str,
    ) -> LiveMatchSnapshot:
        self.broadcast_urls.append(broadcast_url)
        return LiveMatchSnapshot(
            match_id,
            65,
            (
                LivePlayer(
                    1001,
                    "Ducky",
                    1,
                    2,
                    1,
                    0,
                    0,
                    0,
                    0,
                    upgrades=(1548066885, 2, 999),
                ),
                LivePlayer(1002, "Goose", 1, 3, 7, 0, 0, 0, 0),
            ),
        )


def _companion_snapshot(player_count: int = 12) -> LiveMatchSnapshot:
    return LiveMatchSnapshot(
        123,
        10,
        tuple(
            LivePlayer(
                2000 + index,
                f"Player {index}",
                index,
                2 if index < 6 else 3,
                index + 1,
                0,
                0,
                0,
                0,
            )
            for index in range(player_count)
        ),
    )


def _street_brawl_snapshot() -> LiveMatchSnapshot:
    return LiveMatchSnapshot(
        123,
        10,
        tuple(
            LivePlayer(
                3000 + index,
                f"Brawler {index}",
                index,
                2 if index < 4 else 3,
                index + 1,
                0,
                0,
                0,
                0,
            )
            for index in range(8)
        ),
    )


class DeadlockServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_player_name_lookup_does_not_silently_choose_ambiguously(self) -> None:
        profiles = (
            SteamProfile(1001, "Ducky", "https://example.test/1", None, None, 10),
            SteamProfile(1002, "Ducky", "https://example.test/2", None, None, 8),
        )
        cog = object.__new__(DeadlockCog)
        cog.service = SimpleNamespace(search_players=AsyncMock(return_value=profiles))
        cog.links = SimpleNamespace(get=AsyncMock(return_value=None))
        requester = SimpleNamespace(id=1, display_name="Requester")

        with self.assertRaisesRegex(ValueError, "Choose a matching Steam profile"):
            await cog._resolve_player_input(requester, "Ducky", None)

    async def test_builds_standalone_player_lookup(self) -> None:
        api = FakeScoutAPI()
        service = DeadlockService(api)  # type: ignore[arg-type]
        profile = SteamProfile(
            1001,
            "Ducky",
            "https://steamcommunity.com/profiles/76561197960266729",
            None,
            None,
            14,
        )

        result = await service.player_lookup(1001, profile=profile)

        self.assertEqual(result.profile, profile)
        self.assertEqual(result.rank_name, "Oracle")
        self.assertEqual(result.total_matches, 50)
        self.assertEqual(result.total_wins, 26)
        self.assertEqual(
            [item.hero.name if item.hero else None for item in result.top_heroes],
            [None, "Infernus"],
        )

    async def test_filters_player_lookup_to_ranked_or_standard(self) -> None:
        api = FakeScoutAPI()
        service = DeadlockService(api)  # type: ignore[arg-type]
        profile = SteamProfile(1001, "Ducky", "https://example.test", None, None, 14)

        ranked = await service.player_lookup(1001, profile=profile, match_mode="ranked")
        standard = await service.player_lookup(1001, profile=profile, match_mode="unranked")

        self.assertEqual(ranked.match_mode, "ranked")
        self.assertEqual(standard.match_mode, "unranked")
        self.assertEqual(api.experience_match_modes, ["ranked", "unranked"])
        self.assertEqual(api.history_match_modes, [4, 1])
        self.assertEqual(
            api.experience_minimum_timestamps,
            [api.ranked_season_start, None],
        )
        self.assertEqual(
            api.history_minimum_timestamps,
            [api.ranked_season_start, None],
        )

    async def test_ranked_lookup_hides_prior_season_rank_without_current_games(self) -> None:
        class PriorSeasonOnlyAPI(FakeScoutAPI):
            async def get_hero_experience(self, *args: object, **kwargs: object):
                self.experience_calls += 1
                self.experience_match_modes.append(kwargs.get("match_mode"))  # type: ignore[arg-type]
                self.experience_minimum_timestamps.append(
                    kwargs.get("minimum_timestamp")  # type: ignore[arg-type]
                )
                return ()

        api = PriorSeasonOnlyAPI()
        service = DeadlockService(api)  # type: ignore[arg-type]
        profile = SteamProfile(1001, "Ducky", "https://example.test", None, None, 14)

        result = await service.player_lookup(1001, profile=profile, match_mode="ranked")

        self.assertIsNone(result.rank)
        self.assertIsNone(result.rank_name)
        self.assertEqual(result.total_matches, 0)

    async def test_live_stream_refreshes_unavailable_broadcast_url(self) -> None:
        snapshot = LiveMatchSnapshot(123, 0, ())

        class RefreshingAPI(FakeScoutAPI):
            async def get_live_broadcast_url(self, match_id: int) -> str:
                self.broadcast_url_calls += 1
                return f"https://relay.example.test/match/{match_id}/{self.broadcast_url_calls}"

        class RefreshingLiveClient:
            def __init__(self) -> None:
                self.urls: list[str] = []

            async def stream_match_snapshots(self, _match_id: int, url: str):
                self.urls.append(url)
                if len(self.urls) == 1:
                    raise LiveDemoUnavailableError()
                yield snapshot

        api = RefreshingAPI()
        live_client = RefreshingLiveClient()
        service = DeadlockService(api, live_client)  # type: ignore[arg-type]

        received = [item async for item in service.stream_live_match(123)]

        self.assertEqual(received, [snapshot])
        self.assertEqual(api.broadcast_url_calls, 2)
        self.assertEqual(
            live_client.urls,
            [
                "https://relay.example.test/match/123/1",
                "https://relay.example.test/match/123/2",
            ],
        )

    async def test_live_stream_refreshes_url_when_first_stream_ends_without_data(self) -> None:
        snapshot = LiveMatchSnapshot(123, 0, ())

        class RefreshingAPI(FakeScoutAPI):
            async def get_live_broadcast_url(self, match_id: int) -> str:
                self.broadcast_url_calls += 1
                return f"https://relay.example.test/match/{match_id}/{self.broadcast_url_calls}"

        class EndedLiveClient:
            timeout_seconds = 1.0

            def __init__(self) -> None:
                self.urls: list[str] = []

            async def stream_match_snapshots(self, _match_id: int, url: str):
                self.urls.append(url)
                if len(self.urls) == 1:
                    return
                yield snapshot

        api = RefreshingAPI()
        live_client = EndedLiveClient()
        service = DeadlockService(api, live_client)  # type: ignore[arg-type]

        received = [item async for item in service.stream_live_match(123)]

        self.assertEqual(received, [snapshot])
        self.assertEqual(api.broadcast_url_calls, 2)
        self.assertEqual(len(live_client.urls), 2)
        self.assertNotEqual(*live_client.urls)

    async def test_live_stream_refreshes_url_when_first_stream_has_no_events(self) -> None:
        snapshot = LiveMatchSnapshot(123, 0, ())

        class RefreshingAPI(FakeScoutAPI):
            async def get_live_broadcast_url(self, match_id: int) -> str:
                self.broadcast_url_calls += 1
                return f"https://relay.example.test/match/{match_id}/{self.broadcast_url_calls}"

        class QuietLiveClient:
            timeout_seconds = 0.001

            def __init__(self) -> None:
                self.urls: list[str] = []

            async def stream_match_snapshots(self, _match_id: int, url: str):
                self.urls.append(url)
                if len(self.urls) == 1:
                    await asyncio.Event().wait()
                yield snapshot

        api = RefreshingAPI()
        live_client = QuietLiveClient()
        service = DeadlockService(api, live_client)  # type: ignore[arg-type]

        received = [item async for item in service.stream_live_match(123)]

        self.assertEqual(received, [snapshot])
        self.assertEqual(api.broadcast_url_calls, 2)
        self.assertEqual(len(live_client.urls), 2)
        self.assertNotEqual(*live_client.urls)

    async def test_scout_refreshes_url_after_player_data_timeout(self) -> None:
        snapshot = LiveMatchSnapshot(123, 0, ())

        class RefreshingAPI(FakeScoutAPI):
            async def get_live_broadcast_url(self, match_id: int) -> str:
                self.broadcast_url_calls += 1
                return f"https://relay.example.test/match/{match_id}/{self.broadcast_url_calls}"

        class TimeoutLiveClient:
            def __init__(self) -> None:
                self.urls: list[str] = []

            async def get_match_players(self, _match_id: int, url: str):
                self.urls.append(url)
                if len(self.urls) == 1:
                    raise LivePlayerDataTimeoutError()
                return snapshot

        api = RefreshingAPI()
        live_client = TimeoutLiveClient()
        service = DeadlockService(api, live_client)  # type: ignore[arg-type]

        with patch("duckies_bot.features.deadlock.service.asyncio.sleep", new=AsyncMock()):
            received = await service._live_match_with_retries(123)

        self.assertEqual(received, snapshot)
        self.assertEqual(api.broadcast_url_calls, 2)
        self.assertEqual(len(live_client.urls), 2)
        self.assertNotEqual(*live_client.urls)

    async def test_live_stream_reports_typed_failure_after_refresh_is_exhausted(self) -> None:
        class EndedLiveClient:
            timeout_seconds = 1.0

            async def stream_match_snapshots(self, _match_id: int, _url: str):
                return
                yield  # pragma: no cover - keeps this an async generator

        api = FakeScoutAPI()
        service = DeadlockService(api, EndedLiveClient())  # type: ignore[arg-type]

        with self.assertRaises(LiveBroadcastEndedBeforeDataError):
            _ = [item async for item in service.stream_live_match(123)]

        self.assertEqual(api.broadcast_url_calls, 2)

    async def test_companion_waits_for_delayed_demo_then_opens_watch(self) -> None:
        snapshot = _companion_snapshot()

        class DelayedDemoService:
            def __init__(self) -> None:
                self.calls = 0
                self.invalidated: list[int] = []

            def stream_live_match(self, _match_id: int):
                async def generate():
                    self.calls += 1
                    if self.calls == 1:
                        raise LiveDemoUnavailableError()
                    yield snapshot

                return generate()

            async def invalidate_broadcast_url(self, match_id: int) -> None:
                self.invalidated.append(match_id)

        service = DelayedDemoService()
        cog = object.__new__(DeadlockCog)
        cog.service = service
        notice = SimpleNamespace(edit=AsyncMock())
        with (
            patch(
                "duckies_bot.cogs.deadlock._COMPANION_DEMO_RETRY_DELAYS",
                (0.0,),
            ),
            patch("duckies_bot.cogs.deadlock.asyncio.sleep", new=AsyncMock()),
        ):
            stream, received = await cog._wait_for_companion_demo(123, notice)

        self.assertEqual(received, snapshot)
        self.assertEqual(service.calls, 2)
        self.assertEqual(service.invalidated, [123])
        notice.edit.assert_awaited_once()
        await stream.aclose()

    async def test_companion_waits_past_partial_roster_for_all_players(self) -> None:
        partial = _companion_snapshot(4)
        eight_player_standard_partial = _companion_snapshot(8)
        complete = _companion_snapshot()
        invalid_slot = LivePlayer(0, "Connecting…", None, 3, 11, 0, 0, 0, 0)
        twelve_slots_but_one_disconnected = LiveMatchSnapshot(
            123,
            9,
            (*complete.players[:11], invalid_slot),
        )

        class GrowingRosterService:
            def stream_live_match(self, _match_id: int):
                async def generate():
                    yield partial
                    yield eight_player_standard_partial
                    yield twelve_slots_but_one_disconnected
                    yield complete

                return generate()

        cog = object.__new__(DeadlockCog)
        cog.service = GrowingRosterService()
        notice = SimpleNamespace(edit=AsyncMock())

        stream, received = await cog._wait_for_companion_demo(123, notice)

        self.assertEqual(received, complete)
        self.assertEqual(len(received.players), 12)
        notice.edit.assert_not_awaited()
        await stream.aclose()

    async def test_companion_accepts_complete_street_brawl_roster(self) -> None:
        street_brawl = _street_brawl_snapshot()

        class StreetBrawlService:
            def stream_live_match(self, _match_id: int):
                async def generate():
                    yield street_brawl

                return generate()

        cog = object.__new__(DeadlockCog)
        cog.service = StreetBrawlService()
        notice = SimpleNamespace(edit=AsyncMock())

        stream, received = await cog._wait_for_companion_demo(123, notice)

        self.assertEqual(received, street_brawl)
        self.assertEqual(len(received.players), 8)
        notice.edit.assert_not_awaited()
        await stream.aclose()

    async def test_companion_retries_quiet_broadcast_then_opens_watch(self) -> None:
        snapshot = _companion_snapshot()

        class QuietDemoService:
            def __init__(self) -> None:
                self.calls = 0
                self.invalidated: list[int] = []

            def stream_live_match(self, _match_id: int):
                async def generate():
                    self.calls += 1
                    if self.calls == 1:
                        raise TimeoutError
                    yield snapshot

                return generate()

            async def invalidate_broadcast_url(self, match_id: int) -> None:
                self.invalidated.append(match_id)

        service = QuietDemoService()
        cog = object.__new__(DeadlockCog)
        cog.service = service
        notice = SimpleNamespace(edit=AsyncMock())
        with (
            patch(
                "duckies_bot.cogs.deadlock._COMPANION_DEMO_RETRY_DELAYS",
                (0.0,),
            ),
            patch("duckies_bot.cogs.deadlock.asyncio.sleep", new=AsyncMock()),
        ):
            stream, received = await cog._wait_for_companion_demo(123, notice)

        self.assertEqual(received, snapshot)
        self.assertEqual(service.calls, 2)
        self.assertEqual(service.invalidated, [123])
        notice.edit.assert_awaited_once()
        self.assertIn("not ready yet", notice.edit.await_args.kwargs["content"])
        await stream.aclose()

    async def test_companion_retries_broadcast_that_ends_without_player_data(self) -> None:
        snapshot = _companion_snapshot()

        class EndedDemoService:
            def __init__(self) -> None:
                self.calls = 0
                self.invalidated: list[int] = []

            def stream_live_match(self, _match_id: int):
                async def generate():
                    self.calls += 1
                    if self.calls == 1:
                        return
                    yield snapshot

                return generate()

            async def invalidate_broadcast_url(self, match_id: int) -> None:
                self.invalidated.append(match_id)

        service = EndedDemoService()
        cog = object.__new__(DeadlockCog)
        cog.service = service
        notice = SimpleNamespace(edit=AsyncMock())
        with (
            patch(
                "duckies_bot.cogs.deadlock._COMPANION_DEMO_RETRY_DELAYS",
                (0.0,),
            ),
            patch("duckies_bot.cogs.deadlock.asyncio.sleep", new=AsyncMock()),
        ):
            stream, received = await cog._wait_for_companion_demo(123, notice)

        self.assertEqual(received, snapshot)
        self.assertEqual(service.calls, 2)
        self.assertEqual(service.invalidated, [123])
        notice.edit.assert_awaited_once()
        self.assertIn("not ready yet", notice.edit.await_args.kwargs["content"])
        await stream.aclose()

    async def test_companion_quiet_broadcast_stops_after_retry_budget(self) -> None:
        class QuietDemoService:
            def __init__(self) -> None:
                self.calls = 0
                self.invalidated: list[int] = []

            def stream_live_match(self, _match_id: int):
                async def generate():
                    self.calls += 1
                    raise TimeoutError
                    yield  # pragma: no cover - keeps this an async generator

                return generate()

            async def invalidate_broadcast_url(self, match_id: int) -> None:
                self.invalidated.append(match_id)

        service = QuietDemoService()
        cog = object.__new__(DeadlockCog)
        cog.service = service
        notice = SimpleNamespace(edit=AsyncMock())
        with (
            patch(
                "duckies_bot.cogs.deadlock._COMPANION_DEMO_RETRY_DELAYS",
                (0.0,),
            ),
            patch("duckies_bot.cogs.deadlock.asyncio.sleep", new=AsyncMock()),
        ):
            with self.assertRaises(TimeoutError):
                await cog._wait_for_companion_demo(123, notice)

        self.assertEqual(service.calls, 2)
        self.assertEqual(service.invalidated, [123, 123])
        notice.edit.assert_awaited_once()

    async def test_companion_quiet_broadcast_obeys_overall_startup_deadline(self) -> None:
        class NeverReadyService:
            def __init__(self) -> None:
                self.invalidated: list[int] = []

            def stream_live_match(self, _match_id: int):
                async def generate():
                    await asyncio.Event().wait()
                    yield  # pragma: no cover - keeps this an async generator

                return generate()

            async def invalidate_broadcast_url(self, match_id: int) -> None:
                self.invalidated.append(match_id)

        service = NeverReadyService()
        cog = object.__new__(DeadlockCog)
        cog.service = service
        notice = SimpleNamespace(edit=AsyncMock())
        with (
            patch(
                "duckies_bot.cogs.deadlock._COMPANION_DEMO_RETRY_DELAYS",
                (10.0,),
            ),
            patch(
                "duckies_bot.cogs.deadlock._COMPANION_DEMO_ATTEMPT_TIMEOUT_SECONDS",
                1.0,
            ),
            patch(
                "duckies_bot.cogs.deadlock._COMPANION_DEMO_STARTUP_TIMEOUT_SECONDS",
                0.01,
            ),
        ):
            with self.assertRaises(TimeoutError):
                await cog._wait_for_companion_demo(123, notice)

        self.assertEqual(service.invalidated, [123])
        notice.edit.assert_not_awaited()

    async def test_companion_posts_scout_then_delays_then_starts_watch(self) -> None:
        events: list[str] = []
        snapshot = _companion_snapshot()
        report = MatchScout(123, 10, ())

        async def stream():
            if False:
                yield snapshot

        class FakeMessage:
            id = 55

            def __init__(self, name: str) -> None:
                self.name = name

            async def edit(self, **kwargs: object) -> None:
                attachments = kwargs.get("attachments")
                if attachments:
                    events.append("scout")
                    for attachment in attachments:  # type: ignore[union-attr]
                        attachment.close()

        class FakeChannel:
            def __init__(self) -> None:
                self.calls = 0

            async def send(self, *args: object, **kwargs: object) -> FakeMessage:
                del args
                self.calls += 1
                if self.calls == 1:
                    events.append("notice")
                    return FakeMessage("notice")
                events.append("watch")
                file = kwargs.get("file")
                if file is not None:
                    file.close()  # type: ignore[union-attr]
                return FakeMessage("watch")

        class FakeBot:
            async def wait_until_ready(self) -> None:
                pass

            def get_guild(self, _guild_id: int) -> object:
                return object()

            def get_channel(self, _channel_id: int) -> FakeChannel:
                return channel

        class FakeService:
            async def scout_snapshot(self, received: LiveMatchSnapshot) -> MatchScout:
                self.received = received
                return report

        async def record_delay(_delay: float) -> None:
            events.append("delay")

        async def finish_watch(*_args: object) -> None:
            pass

        channel = FakeChannel()
        cog = object.__new__(DeadlockCog)
        cog.bot = FakeBot()
        cog.service = FakeService()
        cog.links = SimpleNamespace(get=AsyncMock(return_value=None))
        cog.scout_templates = SimpleNamespace(save=AsyncMock())
        cog._live_watches = {}
        cog._wait_for_companion_demo = AsyncMock(return_value=(stream(), snapshot))
        cog._render_scout_graphic = AsyncMock(return_value=b"scout")
        cog._render_watch_scoreboard = AsyncMock(return_value=b"watch")
        cog._update_live_watch = finish_watch
        pairing = CompanionPairing("token", 42, 10, 100)

        with (
            patch("duckies_bot.cogs.deadlock.discord.TextChannel", FakeChannel),
            patch("duckies_bot.cogs.deadlock.asyncio.sleep", side_effect=record_delay),
        ):
            await cog.start_companion_watch(pairing, 123)

        self.assertEqual(events[:4], ["notice", "scout", "delay", "watch"])
        self.assertEqual(cog.service.received, snapshot)
        self.assertEqual(cog._live_watches[(10, 123)].message.name, "watch")
        await asyncio.sleep(0)

    async def test_match_id_token_resolves_numeric_and_top_200_values(self) -> None:
        api = FakeScoutAPI()
        service = DeadlockService(api)  # type: ignore[arg-type]
        cog = object.__new__(DeadlockCog)
        cog.service = service

        self.assertEqual(await cog._resolve_match_id(" 123 "), 123)
        self.assertEqual(await cog._resolve_match_id("TOP-200"), 111)
        with self.assertRaisesRegex(ValueError, "top-200"):
            await cog._resolve_match_id("random")

    async def test_random_top_200_match_uses_cached_active_feed(self) -> None:
        api = FakeScoutAPI()
        service = DeadlockService(api)  # type: ignore[arg-type]

        first = await service.random_top_200_match_id()
        second = await service.random_top_200_match_id()

        self.assertEqual(first, 111)
        self.assertEqual(second, 111)
        self.assertEqual(api.active_match_calls, 1)

    async def test_scout_enrichment_is_cached_between_lookups(self) -> None:
        api = FakeScoutAPI()
        live_client = FakeScoutLiveClient()
        service = DeadlockService(api, live_client)  # type: ignore[arg-type]

        first = await service.scout_match(123)
        second = await service.scout_match(123)

        self.assertEqual(len(first.players), 2)
        self.assertEqual(len(second.players), 2)
        self.assertEqual(api.rank_calls, 2)
        self.assertEqual(api.history_calls, 2)
        self.assertEqual(api.history_match_modes, [4, 4])
        self.assertEqual(api.experience_calls, 1)
        self.assertEqual(api.experience_match_modes, ["ranked"])
        self.assertEqual(
            api.experience_minimum_timestamps,
            [api.ranked_season_start],
        )
        self.assertEqual(
            api.history_minimum_timestamps,
            [api.ranked_season_start, api.ranked_season_start],
        )
        self.assertEqual(api.ranked_season_calls, 1)
        self.assertEqual(api.asset_calls, 1)
        self.assertEqual(api.hero_asset_calls, 1)
        self.assertEqual(api.item_asset_calls, 1)
        self.assertEqual(api.broadcast_url_calls, 1)
        self.assertTrue(all(player.total_matches == 50 for player in first.players))
        self.assertTrue(all(player.total_wins == 26 for player in first.players))
        self.assertTrue(all(player.hero_match_share == 0.4 for player in first.players))
        self.assertTrue(all(len(player.top_heroes) == 2 for player in first.players))
        self.assertTrue(
            all(player.top_heroes[0].experience.hero_id == 2 for player in first.players)
        )
        self.assertEqual(
            live_client.broadcast_urls,
            [
                "https://relay.example.test/match/123",
                "https://relay.example.test/match/123",
            ],
        )

    async def test_scout_snapshot_reuses_an_open_companion_roster(self) -> None:
        api = FakeScoutAPI()
        live_client = FakeScoutLiveClient()
        service = DeadlockService(api, live_client)  # type: ignore[arg-type]
        snapshot = await live_client.get_match_players(123, "already-open")

        report = await service.scout_snapshot(snapshot)

        self.assertEqual(report.match_id, 123)
        self.assertEqual(api.broadcast_url_calls, 0)
        self.assertEqual(api.history_match_modes, [4, 4])
        self.assertEqual(api.experience_match_modes, ["ranked"])
        self.assertEqual(
            api.experience_minimum_timestamps,
            [api.ranked_season_start],
        )

    async def test_live_match_maps_shopable_upgrade_ids_to_items(self) -> None:
        api = FakeScoutAPI()
        live_client = FakeScoutLiveClient()
        service = DeadlockService(api, live_client)  # type: ignore[arg-type]

        snapshot = await service.live_match(123)

        inventory = snapshot.inventory(snapshot.players[0])
        self.assertEqual([item.name for item in inventory], ["Extended Magazine"])
        self.assertIsNone(snapshot.item(2))
        self.assertEqual(api.item_asset_calls, 1)

    async def test_scoreboard_item_icons_are_downloaded_once_and_cached(self) -> None:
        api = FakeScoutAPI()
        service = DeadlockService(api, FakeScoutLiveClient())  # type: ignore[arg-type]
        snapshot = await service.live_match(123)

        first = await service.scoreboard_item_icons(snapshot)
        second = await service.scoreboard_item_icons(snapshot)

        self.assertEqual(first, second)
        self.assertEqual(set(first), {1548066885})
        self.assertEqual(api.image_download_calls, 1)

    async def test_scoreboard_hero_icons_are_downloaded_once_and_cached(self) -> None:
        api = FakeScoutAPI()
        service = DeadlockService(api, FakeScoutLiveClient())  # type: ignore[arg-type]
        snapshot = await service.live_match(123)

        first = await service.scoreboard_hero_icons(snapshot)
        second = await service.scoreboard_hero_icons(snapshot)

        self.assertEqual(first, second)
        self.assertEqual(set(first), {1})
        self.assertEqual(api.image_download_calls, 1)


class DeadlockWatchReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_lived_watch_uses_bot_authenticated_message_handle(self) -> None:
        bot_message = SimpleNamespace(id=123)

        class FakeChannel:
            def __init__(self) -> None:
                self.requested_id: int | None = None

            def get_partial_message(self, message_id: int):
                self.requested_id = message_id
                return bot_message

        channel = FakeChannel()
        webhook_message = SimpleNamespace(id=123, channel=channel)

        result = _bot_authenticated_message(webhook_message)  # type: ignore[arg-type]

        self.assertIs(result, bot_message)
        self.assertEqual(channel.requested_id, 123)

    async def test_idle_open_stream_is_closed_and_eventually_marked_ended(self) -> None:
        snapshot = LiveMatchSnapshot(
            123,
            840,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 1, 0, 0, 10_000),),
        )
        never = __import__("asyncio").Event()

        async def hanging_stream():
            await never.wait()
            if False:
                yield snapshot

        async def empty_stream():
            if False:
                yield snapshot

        class FakeService:
            def stream_live_match(self, _match_id: int):
                return empty_stream()

        class FakeMessage:
            id = 41

            def __init__(self) -> None:
                self.embeds = []

            async def edit(self, *, embed, attachments=None, view=None):
                del view
                self.embeds.append(embed)
                for attachment in attachments or ():
                    attachment.close()

        cog = object.__new__(DeadlockCog)
        cog.service = FakeService()
        cog._live_watches = {}
        message = FakeMessage()

        with (
            patch("duckies_bot.cogs.deadlock._WATCH_IDLE_SECONDS", 0.01),
            patch("duckies_bot.cogs.deadlock._WATCH_RECONNECT_DELAYS", (0, 0)),
        ):
            await cog._update_live_watch(  # type: ignore[arg-type]
                (1, 123),
                hanging_stream(),
                message,
                None,
                snapshot,
            )

        self.assertTrue(any("Reconnecting" in embed.title for embed in message.embeds))
        self.assertIn("Ended", message.embeds[-1].title)

    async def test_clean_stream_end_reconnects_and_keeps_newer_state(self) -> None:
        initial = LiveMatchSnapshot(
            123,
            840,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 1, 0, 0, 10_000),),
        )
        recovered = LiveMatchSnapshot(
            123,
            900,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 2, 0, 0, 12_000),),
        )

        async def empty_stream():
            if False:
                yield initial

        async def recovered_stream():
            yield recovered

        class FakeService:
            def __init__(self) -> None:
                self.calls = 0

            def stream_live_match(self, _match_id: int):
                self.calls += 1
                return recovered_stream() if self.calls == 1 else empty_stream()

        class FakeMessage:
            id = 42

            def __init__(self) -> None:
                self.embeds = []

            async def edit(self, *, embed, attachments=None, view=None):
                del view
                self.embeds.append(embed)
                for attachment in attachments or ():
                    attachment.close()

        cog = object.__new__(DeadlockCog)
        cog.service = FakeService()
        cog._live_watches = {}
        message = FakeMessage()

        with (
            patch("duckies_bot.cogs.deadlock._WATCH_REFRESH_SECONDS", 0),
            patch("duckies_bot.cogs.deadlock._WATCH_RECONNECT_DELAYS", (0,)),
        ):
            await cog._update_live_watch(  # type: ignore[arg-type]
                (1, 123),
                empty_stream(),
                message,
                None,
                initial,
            )

        self.assertEqual(cog.service.calls, 2)
        self.assertTrue(any("15:00" in (embed.description or "") for embed in message.embeds))
        self.assertIn("Ended", message.embeds[-1].title)

    async def test_repeated_connection_errors_mark_embed_unreachable(self) -> None:
        snapshot = LiveMatchSnapshot(
            123,
            840,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 1, 0, 0, 10_000),),
        )

        async def failing_stream():
            if False:
                yield snapshot
            raise DeadlockAPIError("parser unavailable")

        class FakeService:
            def stream_live_match(self, _match_id: int):
                return failing_stream()

        class FakeMessage:
            id = 43

            def __init__(self) -> None:
                self.embeds = []

            async def edit(self, *, embed, attachments=None, view=None):
                del view
                self.embeds.append(embed)
                for attachment in attachments or ():
                    attachment.close()

        cog = object.__new__(DeadlockCog)
        cog.service = FakeService()
        cog._live_watches = {}
        message = FakeMessage()

        with patch("duckies_bot.cogs.deadlock._WATCH_RECONNECT_DELAYS", (0,)):
            await cog._update_live_watch(  # type: ignore[arg-type]
                (1, 123),
                failing_stream(),
                message,
                None,
                snapshot,
            )

        self.assertIn("Feed unavailable", message.embeds[-1].title)
        self.assertIn("unreachable", message.embeds[-1].description)


class DeadlockWatchStopTests(unittest.TestCase):
    def test_defaults_to_most_recent_active_watch_in_the_guild(self) -> None:
        class FakeTask:
            def __init__(self, done: bool) -> None:
                self._done = done

            def done(self) -> bool:
                return self._done

        def watch(message_id: int, *, done: bool = False):
            return SimpleNamespace(
                message=SimpleNamespace(id=message_id),
                task=FakeTask(done),
            )

        cog = object.__new__(DeadlockCog)
        cog._live_watches = {
            (1, 100): watch(10),
            (1, 200): watch(30),
            (1, 300): watch(40, done=True),
            (2, 400): watch(50),
        }

        selected = cog._most_recent_live_watch(1)

        self.assertIsNotNone(selected)
        self.assertEqual(selected[0], 200)
        self.assertIsNone(cog._most_recent_live_watch(3))


class ResponseControlAccessTests(unittest.TestCase):
    def interaction(
        self,
        user_id: int,
        *,
        in_guild: bool,
        manage_messages: bool,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            user=SimpleNamespace(
                id=user_id,
                guild_permissions=SimpleNamespace(manage_messages=manage_messages),
            ),
            guild=SimpleNamespace() if in_guild else None,
        )

    def test_requester_can_control_response_without_moderator_permissions(self) -> None:
        interaction = self.interaction(42, in_guild=True, manage_messages=False)

        self.assertTrue(can_control_response(interaction, requester_id=42))

    def test_server_moderator_can_control_another_users_response(self) -> None:
        interaction = self.interaction(99, in_guild=True, manage_messages=True)

        self.assertTrue(can_control_response(interaction, requester_id=42))

    def test_regular_server_member_cannot_control_another_users_response(self) -> None:
        interaction = self.interaction(99, in_guild=True, manage_messages=False)

        self.assertFalse(can_control_response(interaction, requester_id=42))

    def test_dm_user_cannot_gain_moderator_access(self) -> None:
        interaction = self.interaction(99, in_guild=False, manage_messages=True)

        self.assertFalse(can_control_response(interaction, requester_id=42))


class DeadlockWatchViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_overview_uses_the_scoreboard_attachment(self) -> None:
        snapshot = LiveMatchSnapshot(
            123,
            100,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 1, 0, 2, 10_000),),
        )

        embed = DeadlockWatchView(snapshot, requester_id=42).render()

        self.assertEqual(embed.image.url, "attachment://deadlock-scoreboard.png")
        self.assertEqual(len(embed.fields), 0)

    async def test_discord_overview_leaves_scoreboard_as_a_raw_attachment(self) -> None:
        snapshot = LiveMatchSnapshot(
            123,
            100,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 1, 0, 2, 10_000),),
        )

        view = DeadlockWatchView(
            snapshot,
            requester_id=42,
            embed_scoreboard=False,
            scoreboard_layout="discord",
        )
        embed = view.render()

        self.assertIsNone(embed)
        self.assertEqual(view.scoreboard_layout, "discord")

    async def test_end_snapshot_keeps_last_known_statue_buffs(self) -> None:
        buffs = (
            StatueBuff("health", 1, 305643471, serial_number=10, entry_id=20),
            StatueBuff("spirit", 2, 3992882918, serial_number=11, entry_id=21),
        )
        initial = LiveMatchSnapshot(
            123,
            1_200,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 4, 2, 8, 30_000, statue_buffs=buffs),),
        )
        final_without_modifier_table = LiveMatchSnapshot(
            123,
            1_260,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 5, 2, 9, 32_000),),
        )
        view = DeadlockWatchView(initial, requester_id=42)

        view.update_snapshot(final_without_modifier_table)
        view.set_stream_status("ended")

        player = view.snapshot.players[0]
        self.assertEqual(player.net_worth, 32_000)
        self.assertEqual(player.statue_buffs, buffs)
        self.assertEqual(player.statue_buff_count, 2)
        self.assertEqual(view.stream_status, "ended")

    async def test_view_keeps_selected_tab_and_records_snapshot_changes(self) -> None:
        initial = LiveMatchSnapshot(
            123,
            100,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 1, 0, 2, 10_000, upgrades=(100,)),),
            items=(ItemSummary(100, "Basic Magazine", None, "weapon", 1, 500, True),),
        )
        updated = LiveMatchSnapshot(
            123,
            120,
            (
                LivePlayer(
                    1001,
                    "Ducky",
                    1,
                    2,
                    1,
                    2,
                    1,
                    2,
                    12_000,
                    upgrades=(101,),
                ),
            ),
            items=(ItemSummary(101, "Titanic Magazine", None, "weapon", 3, 3000, True),),
            kill_events=(
                LiveKillEvent(120, 120, 1001, 1002, killfeed_gold=525),
            ),
        )
        updated = LiveMatchSnapshot(
            updated.match_id,
            updated.game_time_seconds,
            updated.players
            + (LivePlayer(1002, "Goose", 2, 3, 7, 0, 1, 0, 9_000),),
            updated.heroes,
            updated.items,
            updated.kill_events,
        )
        view = DeadlockWatchView(initial, requester_id=42)
        view.tab = "combat"

        view.update_snapshot(updated)

        self.assertEqual(view.tab, "combat")
        self.assertIn("Combat", view.render().title)
        self.assertTrue(any("Ducky** killed **Goose" in event for event in view.timeline))
        self.assertTrue(any("+525 souls" in event for event in view.timeline))
        self.assertTrue(
            any(
                "replaced **Basic Magazine** with **Titanic Magazine**" in event
                for event in view.timeline
            )
        )
        self.assertEqual(len(view.children), 7)

    async def test_timeline_names_added_and_removed_items(self) -> None:
        items = (
            ItemSummary(100, "Basic Magazine", None, "weapon", 1, 500, True),
            ItemSummary(200, "Extra Health", None, "vitality", 1, 500, True),
            ItemSummary(300, "Mystic Burst", None, "spirit", 1, 500, True),
        )
        initial = LiveMatchSnapshot(
            123,
            100,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 0, 0, 0, 10_000, upgrades=(100,)),),
            items=items,
        )
        updated = LiveMatchSnapshot(
            123,
            120,
            (
                LivePlayer(
                    1001,
                    "Ducky",
                    1,
                    2,
                    1,
                    0,
                    0,
                    0,
                    12_000,
                    upgrades=(100, 200, 300),
                ),
            ),
            items=items,
        )
        cleared = LiveMatchSnapshot(
            123,
            140,
            (LivePlayer(1001, "Ducky", 1, 2, 1, 0, 0, 0, 13_000, upgrades=()),),
            items=(),
        )
        view = DeadlockWatchView(initial, requester_id=42)

        view.update_snapshot(updated)
        view.update_snapshot(cleared)

        self.assertTrue(
            any("added **Extra Health**, **Mystic Burst**" in event for event in view.timeline)
        )
        self.assertTrue(
            any(
                "removed **Basic Magazine**, **Extra Health**, **Mystic Burst**" in event
                for event in view.timeline
            )
        )


class DeadlockScoutViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_view_starts_on_overview_and_expires_with_disabled_select(self) -> None:
        report = MatchScout(
            match_id=123,
            game_time_seconds=10,
            players=(
                ScoutedPlayer(
                    LivePlayer(1001, "Ducky", 1, 2, 1, 0, 0, 0, 0),
                    HeroSummary(1, "Infernus", None),
                    PlayerRank(8, 5),
                    "Oracle",
                    HeroExperience(1001, 1, 50, 30, 999),
                    ("W", "L"),
                ),
            ),
        )
        view = DeadlockScoutView(report, requester_id=42)

        self.assertIsNone(view.player_index)
        self.assertEqual(view.page_select.custom_id, "deadlock_scout:page")
        self.assertEqual(
            [option.label for option in view.page_select.options],
            ["Lobby overview", "Ducky"],
        )
        self.assertTrue(view.page_select.options[0].default)
        self.assertFalse(view.page_select.disabled)
        self.assertFalse(hasattr(view, "render"))

        view.player_index = 0
        view._sync_select()
        self.assertTrue(view.page_select.options[1].default)

        class FakeResponse:
            def __init__(self) -> None:
                self.edits: list[dict[str, object]] = []

            async def edit_message(self, **kwargs: object) -> None:
                self.edits.append(kwargs)

        class FakeInteraction:
            def __init__(self) -> None:
                self.response = FakeResponse()

        interaction = FakeInteraction()
        await view.render_interaction(interaction)  # type: ignore[arg-type]
        self.assertIsNone(interaction.response.edits[-1]["embed"])
        self.assertNotIn("embeds", interaction.response.edits[-1])

        await view.on_timeout()
        self.assertTrue(view.page_select.disabled)


class DeadlockPlayerSearchViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_selecting_visual_result_opens_player_lookup(self) -> None:
        profile = SteamProfile(
            1001,
            "Ducky",
            "https://steamcommunity.com/profiles/76561197960266729",
            "https://example.test/ducky.jpg",
            "CA",
            14,
        )
        result = PlayerLookup(
            profile,
            PlayerRank(8, 5),
            "Oracle",
            ("W", "L"),
            50,
            26,
            (),
        )
        service = SimpleNamespace(player_lookup=AsyncMock(return_value=result))
        view = DeadlockPlayerSearchView((profile,), 42, service)
        select = view.children[0]
        select._values = ["0"]  # type: ignore[attr-defined]
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),
        )

        await select.callback(interaction)  # type: ignore[attr-defined]

        service.player_lookup.assert_awaited_once_with(1001, profile=profile)
        interaction.response.defer.assert_awaited_once()
        interaction.edit_original_response.assert_awaited_once()
        embed = interaction.edit_original_response.await_args.kwargs["embed"]
        self.assertEqual(embed.title, "Ducky")
        self.assertIsInstance(
            interaction.edit_original_response.await_args.kwargs["view"],
            DeadlockPlayerLookupView,
        )


class DeadlockPlayerLookupViewTests(unittest.IsolatedAsyncioTestCase):
    def _player(self, *, match_mode: str | None = None) -> PlayerLookup:
        profile = SteamProfile(1001, "Ducky", "https://example.test", None, "CA", 14)
        experience = HeroExperience(
            1001,
            1,
            20,
            12,
            999,
            kills=100,
            deaths=60,
            assists=140,
        )
        return PlayerLookup(
            profile,
            PlayerRank(8, 5),
            "Oracle",
            ("W", "L"),
            20,
            12,
            (HeroRecord(experience, HeroSummary(1, "Infernus", None)),),
            match_mode,
        )

    async def test_ranked_button_refetches_and_updates_the_overview(self) -> None:
        ranked = self._player(match_mode="ranked")
        service = SimpleNamespace(player_lookup=AsyncMock(return_value=ranked))
        view = DeadlockPlayerLookupView(self._player(), 42, service)
        button = next(child for child in view.children if child.label == "Ranked")
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),
        )

        await button.callback(interaction)  # type: ignore[attr-defined]

        service.player_lookup.assert_awaited_once_with(
            1001,
            profile=ranked.profile,
            match_mode="ranked",
        )
        embed = interaction.edit_original_response.await_args.kwargs["embed"]
        self.assertIn("Ranked match overview", embed.description)

    async def test_hero_select_opens_detailed_stats(self) -> None:
        view = DeadlockPlayerLookupView(
            self._player(),
            42,
            SimpleNamespace(player_lookup=AsyncMock()),
        )
        select = next(
            child
            for child in view.children
            if child.custom_id == "deadlock_player_lookup:hero"
        )
        select._values = ["0"]  # type: ignore[attr-defined]
        interaction = SimpleNamespace(
            response=SimpleNamespace(edit_message=AsyncMock()),
        )

        await select.callback(interaction)  # type: ignore[attr-defined]

        embed = interaction.response.edit_message.await_args.kwargs["embed"]
        self.assertIn("Infernus", embed.title)
        self.assertTrue(any(field.name == "Combat" for field in embed.fields))
