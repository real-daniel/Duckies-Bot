"""Regression coverage for the composable character statistics query path."""

from types import SimpleNamespace
from dataclasses import replace
import unittest
from unittest.mock import AsyncMock

from duckies_bot.features.deadlock.formatter import build_analysis_embed
from duckies_bot.features.deadlock.models import HeroStats, HeroSummary, PatchSummary, RankAsset
from duckies_bot.features.deadlock.service import DeadlockService
from duckies_bot.features.league.analytics import parse_rank_filter
from duckies_bot.features.league.models import LeagueChampion
from duckies_bot.features.league.service import LeagueService
from duckies_bot.features.stat_queries import CharacterMetrics, StatQuery, execute_stat_query
from duckies_bot.providers.question_interpreter import OpenAIQuestionInterpreter
from tests.test_question_interpreter import FakeOpenAIClient, FakeResponses
from tests.test_league import participant


class StatQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_friend_question_uses_one_interpretation_and_one_hero_stats_fetch(self):
        names = ("Infernus", "Haze", "Paige", "Rem", "Mo & Krill", "Warden")
        responses = FakeResponses()
        responses.payload.update({
            "game": "deadlock", "intent": "query", "subject_type": "character",
            "primary_subject": None, "comparison_subject": None, "character_context": None,
            "item_position": None, "result_limit": 1,
            "stat_query": {
                "operations": ["rank_by_metric", "filter_subjects", "group_by_character", "take"],
                "subjects": names[:-1],
                "include_metrics": [], "exclude_metrics": [], "minimum_games": None,
            },
        })
        interpreter = OpenAIQuestionInterpreter("test", client=FakeOpenAIClient(responses))
        client = SimpleNamespace(
            get_heroes=AsyncMock(return_value=tuple(
                HeroSummary(index, name, None) for index, name in enumerate(names, 1)
            )),
            get_rank_assets=AsyncMock(return_value=(RankAsset(8, "Oracle"),)),
            get_latest_gameplay_patch=AsyncMock(return_value=PatchSummary("Patch", 123, "")),
            get_hero_stats=AsyncMock(return_value=tuple(
                HeroStats(index, 45 + index, 55 - index, 100, 12000, total_kills=index * 50)
                for index in range(1, 7)
            )),
        )
        service = DeadlockService(client, question_interpreter=interpreter)
        question = (
            "what stat can I take out of context to make nfernus, haze, paige, "
            "rem, mo and krill look OP"
        )

        result = await service.answer_question(question)

        self.assertEqual({entry.name for entry in result.entries}, set(names[:-1]))
        self.assertEqual(len(result.entries), 5)
        self.assertTrue(all(entry.peers == 6 for entry in result.entries))
        self.assertEqual(len(responses.calls), 1)
        self.assertIn(question, str(responses.calls[0]["input"]))
        client.get_hero_stats.assert_awaited_once_with(
            minimum_timestamp=123, minimum_badge=None, maximum_badge=None, match_mode="ranked"
        )
        self.assertIn("Mo & Krill", build_analysis_embed(result).description)

    def test_operation_order_changes_comparison_cohort_and_excludes_metrics(self):
        roster = (
            CharacterMetrics("Haze", 100, {"win_rate": .9, "kills": 6}),
            CharacterMetrics("Paige", 100, {"win_rate": .8, "kills": 7}),
            CharacterMetrics("Rem", 100, {"win_rate": .5, "kills": 8}),
            CharacterMetrics("Warden", 2, {"win_rate": 1.0, "kills": 20}),
        )
        for steps, peers, rank in (
            (("rank_by_metric", "filter_subjects", "take"), 3, 2),
            (("filter_subjects", "rank_by_metric", "take"), 2, 1),
        ):
            with self.subTest(steps=steps):
                result = execute_stat_query(
                    StatQuery(steps, ("Haze", "Paige"), (), ("win_rate",), None),
                    roster, lambda name: name, limit=1, direction="high",
                    minimum_games=20, scope="Oracle", source="Deadlock API",
                )
                first, = result.entries
                self.assertEqual((first.name, first.metric, first.peers, first.rank),
                                 ("Paige", "kills", peers, rank))

    async def test_league_groups_lowest_results_per_metric_from_one_sample(self):
        responses = FakeResponses()
        responses.payload.update({
            "intent": "query", "subject_type": "character", "item_position": None,
            "character_context": None, "primary_subject": None, "comparison_subject": None,
            "role": "mid", "result_limit": 1, "sort_direction": "low",
            "stat_query": {
                "operations": ["rank_by_metric", "group_by_metric", "take"],
                "subjects": [], "include_metrics": ["kills", "assists"],
                "exclude_metrics": [], "minimum_games": None,
            },
        })
        interpreter = OpenAIQuestionInterpreter("test", client=FakeOpenAIClient(responses))
        service = LeagueService(SimpleNamespace(), question_interpreter=interpreter)
        champions = (
            LeagueChampion(1, "Ahri", "Ahri", ""),
            LeagueChampion(2, "Lux", "Lux", ""),
        )
        players = tuple(
            player
            for index in range(5)
            for player in (
                replace(participant(f"ahri-{index}"), kills=2, assists=10),
                replace(participant(f"lux-{index}", champion="Lux"), kills=8, assists=4),
            )
        )
        service._analytics_sample = AsyncMock(return_value=(
            "16.21.1", (), champions, parse_rank_filter(""), (None,) * 5, players
        ))

        result = await service.answer_question("lowest kills and assists among mids", "NA1")

        self.assertEqual({(entry.metric, entry.name) for entry in result.entries},
                         {("kills", "Ahri"), ("assists", "Lux")})
        self.assertIn("mid", result.scope)
        self.assertIn("5 matches", result.scope)
        service._analytics_sample.assert_awaited_once()

    def test_invalid_steps_are_rejected(self):
        with self.assertRaises(ValueError):
            StatQuery(
                ("group_by_character", "rank_by_metric", "take"), (), (), (), None
            ).validate()
