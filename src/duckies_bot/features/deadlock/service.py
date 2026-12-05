"""Deadlock command orchestration."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from statistics import median

from .analytics import (
    comparable_win_rate,
    item_verdict,
    parse_item_question,
    parse_rank_filter,
    resolve_hero,
    wilson_interval,
)
from ..item_questions import (
    InterpretedAnalyticsQuestion,
    ItemQuestionInterpreter,
    QuestionInterpreterUnavailableError,
    canonical_item_question,
    canonical_rank_question,
    validate_analytics_question,
)
from ..stat_queries import CharacterMetrics, StatQueryResult, execute_stat_query
from .models import (
    HeroExperience,
    HeroAnalysis,
    HeroRecord,
    HeroSummary,
    ItemSummary,
    ItemAnalysis,
    ItemStats,
    LiveChatMessage,
    LiveMatchSnapshot,
    MatchScout,
    PlayerHistory,
    PlayerLookup,
    PlayerRank,
    RankAsset,
    RankedInsight,
    RankedInsightsAnalysis,
    PatchSummary,
    ScoutedPlayer,
    SteamProfile,
)
from ...providers.deadlock import (
    DEFAULT_LIVE_PLAYER_DATA_TIMEOUT_SECONDS,
    DeadlockAPIError,
    DeadlockClient,
    DeadlockLiveClient,
    LiveBroadcastEndedBeforeDataError,
    LiveBroadcastStreamError,
    LiveDemoUnavailableError,
    LivePlayerDataTimeoutError,
)
from ...storage import BroadcastURLRepository


_BROADCAST_URL_TTL_SECONDS = 15 * 60
_ACTIVE_MATCHES_TTL_SECONDS = 30
_LIVE_STREAM_STARTUP_ATTEMPTS = 2


LOGGER = logging.getLogger(__name__)


def _performance_verdict(
    win_rate: float | None,
    baseline: float | None,
    matches: int,
) -> str:
    if win_rate is None or baseline is None or matches < 20:
        return "Too little data"
    delta = win_rate - baseline
    if delta >= 0.03:
        return "Strong for this filter"
    if delta <= -0.03:
        return "Below the field"
    return "Around the field average"


def _rank_insights(entries, interpretation) -> tuple[RankedInsight, ...]:
    if interpretation.sort_by in {"popularity", "matches", "pick_rate"}:
        key = lambda entry: (entry.pick_rate or 0.0, entry.matches)
    else:
        key = lambda entry: (entry.win_rate or 0.0, entry.matches)
    return tuple(sorted(
        entries,
        key=key,
        reverse=interpretation.sort_direction == "high",
    )[: interpretation.result_limit])


class DeadlockService:
    def __init__(
        self,
        client: DeadlockClient,
        live_client: DeadlockLiveClient | None = None,
        broadcast_urls: BroadcastURLRepository | None = None,
        *,
        question_interpreter: ItemQuestionInterpreter | None = None,
    ) -> None:
        self.client = client
        self.live_client = live_client
        self.broadcast_urls = broadcast_urls
        self.question_interpreter = question_interpreter
        self._profile_cache: dict[tuple[int, str | None, int | None], _CachedProfile] = {}
        self._experience_cache: dict[
            tuple[int, int, str | None, int | None], _CachedExperience
        ] = {}
        self._total_matches_cache: dict[
            tuple[int, str | None, int | None], _CachedTotalMatches
        ] = {}
        self._ranked_season_cache: _CachedRankedSeason | None = None
        self._hero_cache: dict[int, HeroSummary] = {}
        self._hero_cache_expires_at = 0.0
        self._hero_cache_lock = asyncio.Lock()
        self._hero_icon_cache: dict[int, _CachedAssetIcon] = {}
        self._hero_icon_locks: dict[int, asyncio.Lock] = {}
        self._item_cache: dict[int, ItemSummary] = {}
        self._item_cache_expires_at = 0.0
        self._item_cache_lock = asyncio.Lock()
        self._item_icon_cache: dict[int, _CachedAssetIcon] = {}
        self._item_icon_locks: dict[int, asyncio.Lock] = {}
        self._item_stats_cache: dict[
            tuple[int, int | None, int | None, int | None, str], _CachedItemStats
        ] = {}
        self._patch_cache: _CachedPatch | None = None
        self._asset_icon_limit = asyncio.Semaphore(8)
        self._rank_assets: tuple[RankAsset, ...] = ()
        self._rank_assets_expires_at = 0.0
        self._broadcast_url_cache: dict[int, _CachedBroadcastURL] = {}
        self._broadcast_url_locks: dict[int, asyncio.Lock] = {}
        self._active_match_ids: tuple[int, ...] = ()
        self._active_match_ids_expires_at = 0.0
        self._active_match_ids_lock = asyncio.Lock()

    async def active_match_id(self, account_id: int) -> int | None:
        """Find a linked account's match without fetching unused hero assets."""
        match = await self.client.get_active_match(account_id)
        return match.match_id if match is not None else None

    async def search_players(
        self,
        query: str,
        *,
        limit: int = 10,
    ) -> tuple[SteamProfile, ...]:
        """Find Steam profiles indexed by the Deadlock API."""
        return await self.client.search_steam_profiles(query, limit=limit)

    async def answer_item_question(self, question: str) -> ItemAnalysis:
        result = await self.answer_question(question)
        if not isinstance(result, ItemAnalysis):
            raise ValueError("That question asks about a hero rather than an item.")
        return result

    async def answer_question(
        self, question: str
    ) -> ItemAnalysis | HeroAnalysis | RankedInsightsAnalysis | StatQueryResult:
        """Interpret and route a flexible current-patch analytics question."""
        if self.question_interpreter is None:
            return await self._answer_item_question(question)
        try:
            interpretation = await self.question_interpreter.interpret(
                question, game="deadlock"
            )
        except QuestionInterpreterUnavailableError:
            LOGGER.warning(
                "OpenAI question interpretation unavailable; using Deadlock parser",
                exc_info=True,
            )
            return await self._answer_item_question(question)
        interpretation = validate_analytics_question(
            interpretation, expected_game="deadlock"
        )
        if interpretation.intent == "query":
            return await self._answer_stat_query(interpretation)
        if interpretation.intent == "rank":
            return await self._answer_meta_ranking(interpretation)
        if interpretation.intent == "recommend":
            return await self._answer_item_recommendations(interpretation)
        if interpretation.intent in {"matchup", "synergy"}:
            return await self._answer_hero_relationship(interpretation)
        if interpretation.subject_type == "character":
            return await self._answer_hero_question(interpretation)
        return await self._answer_item_question(
            canonical_item_question(interpretation),
            rank_and_above=interpretation.rank_scope == "and_above",
            match_mode=interpretation.match_mode,
        )

    async def _answer_item_question(
        self,
        question: str,
        *,
        rank_and_above: bool = False,
        match_mode: str = "ranked",
    ) -> ItemAnalysis:
        """Answer a conversational item-strength question with current-patch data."""
        items, ranks, patch, heroes = await asyncio.gather(
            self._get_item_catalog(),
            self._get_rank_assets(),
            self._get_latest_patch(),
            self._get_hero_catalog(),
        )
        if not items or not ranks:
            raise DeadlockAPIError(
                "The current Deadlock item or rank catalog is unavailable. Try again shortly."
            )
        parsed = parse_item_question(question, items, ranks, heroes)
        if rank_and_above:
            rank_filter = parse_rank_filter(question, ranks, and_above=True)
            parsed = replace(
                parsed,
                minimum_badge=rank_filter.minimum_badge,
                maximum_badge=rank_filter.maximum_badge,
                rank_label=rank_filter.rank_label,
            )
        api_match_mode = {
            "ranked": "ranked",
            "unranked": "unranked",
            "all": "ranked,unranked",
        }[match_mode]
        stats = await self._get_item_stats(
            patch,
            parsed.minimum_badge,
            parsed.maximum_badge,
            parsed.hero.hero_id if parsed.hero else None,
            api_match_mode,
        )
        target = next((row for row in stats if row.item_id == parsed.item.item_id), None)
        if target is None:
            raise ValueError(
                f"There are no recorded {parsed.item.name} purchases for {parsed.rank_label} "
                "on the current patch yet."
            )
        item_catalog = {item.item_id: item for item in items}
        comparison_stats = next(
            (
                row
                for row in stats
                if parsed.comparison_item is not None
                and row.item_id == parsed.comparison_item.item_id
            ),
            None,
        )
        if parsed.comparison_item is not None and comparison_stats is None:
            raise ValueError(
                f"There are no recorded {parsed.comparison_item.name} purchases for this filter."
            )
        if comparison_stats is not None:
            peer_rate, peer_count = comparison_stats.win_rate, 1
        else:
            peer_rate, peer_count = comparable_win_rate(
                target, parsed.item, stats, item_catalog
            )
        low, high = wilson_interval(target.wins, target.matches)
        verdict = item_verdict(target, peer_rate)
        if comparison_stats is not None and comparison_stats.matches < 20:
            verdict = "Too little comparison data"
        return ItemAnalysis(
            item=parsed.item,
            stats=target,
            patch=patch,
            rank_label=parsed.rank_label,
            minimum_badge=parsed.minimum_badge,
            maximum_badge=parsed.maximum_badge,
            peer_win_rate=peer_rate,
            peer_count=peer_count,
            confidence_low=low,
            confidence_high=high,
            verdict=verdict,
            hero=parsed.hero,
            comparison_item=parsed.comparison_item,
            comparison_stats=comparison_stats,
        )

    async def _answer_hero_question(self, interpretation) -> HeroAnalysis:
        heroes, ranks, patch = await asyncio.gather(
            self._get_hero_catalog(),
            self._get_rank_assets(),
            self._get_latest_patch(),
        )
        hero = resolve_hero(interpretation.primary_subject or "", heroes)
        if hero is None:
            raise ValueError(f"I could not find a Deadlock hero matching {interpretation.primary_subject!r}.")
        comparison_hero = None
        if interpretation.comparison_subject:
            comparison_hero = resolve_hero(interpretation.comparison_subject, heroes)
            if comparison_hero is None:
                raise ValueError(
                    f"I could not find a Deadlock hero matching {interpretation.comparison_subject!r}."
                )
        rank_filter = parse_rank_filter(
            canonical_rank_question(interpretation),
            ranks,
            and_above=interpretation.rank_scope == "and_above",
        )
        match_mode = {
            "ranked": "ranked",
            "unranked": "unranked",
            "all": "ranked,unranked",
        }[interpretation.match_mode]
        loader = getattr(self.client, "get_hero_stats", None)
        if loader is None:
            raise DeadlockAPIError("Deadlock hero analytics are unavailable right now.")
        rows = await loader(
            minimum_timestamp=patch.published_at,
            minimum_badge=rank_filter.minimum_badge,
            maximum_badge=rank_filter.maximum_badge,
            match_mode=match_mode,
        )
        target = next((row for row in rows if row.hero_id == hero.hero_id), None)
        if target is None:
            raise ValueError(
                f"No current-patch {hero.name} matches were recorded for {rank_filter.rank_label}."
            )
        comparison_stats = (
            next((row for row in rows if row.hero_id == comparison_hero.hero_id), None)
            if comparison_hero else None
        )
        if comparison_hero is not None and comparison_stats is None:
            raise ValueError(
                f"No current-patch {comparison_hero.name} matches were recorded for that filter."
            )
        field_rates = [row.win_rate for row in rows if row.win_rate is not None]
        field_rate = median(field_rates) if field_rates else None
        baseline = comparison_stats.win_rate if comparison_stats else field_rate
        verdict = _performance_verdict(target.win_rate, baseline, target.matches)
        return HeroAnalysis(
            hero=hero,
            stats=target,
            patch=patch,
            rank_label=rank_filter.rank_label,
            minimum_badge=rank_filter.minimum_badge,
            maximum_badge=rank_filter.maximum_badge,
            field_win_rate=field_rate,
            verdict=verdict,
            comparison_hero=comparison_hero,
            comparison_stats=comparison_stats,
        )

    async def _answer_stat_query(
        self, interpretation: InterpretedAnalyticsQuestion
    ) -> StatQueryResult:
        query = interpretation.stat_query
        assert query is not None
        heroes, patch, ranks, match_mode = await self._analytics_context(interpretation)
        rows = await self.client.get_hero_stats(
            minimum_timestamp=patch.published_at,
            minimum_badge=ranks.minimum_badge,
            maximum_badge=ranks.maximum_badge,
            match_mode=match_mode,
        )
        names = {hero.hero_id: hero.name for hero in heroes}
        roster = (
            CharacterMetrics(names[row.hero_id], row.matches, {
                "win_rate": row.win_rate,
                "pick_rate": row.pick_rate,
                "kda": row.kda,
                "damage": (
                    row.total_player_damage / row.matches
                    if row.total_player_damage is not None else None
                ),
                "kills": row.total_kills / row.matches if row.total_kills is not None else None,
                "assists": row.total_assists / row.matches if row.total_assists is not None else None,
            })
            for row in rows if row.hero_id in names and row.matches > 0
        )

        def resolve(subject: str) -> str | None:
            hero = resolve_hero(subject, heroes)
            return hero.name if hero else None

        return execute_stat_query(
            query, roster, resolve,
            limit=interpretation.result_limit,
            direction=interpretation.sort_direction,
            minimum_games=20,
            scope=f"{ranks.rank_label} · {match_mode.replace(',', ' + ')} · {patch.title}",
            source="Deadlock API",
        )

    async def _analytics_context(self, interpretation):
        heroes, ranks, patch = await asyncio.gather(
            self._get_hero_catalog(),
            self._get_rank_assets(),
            self._get_latest_patch(),
        )
        if interpretation.intent == "query":
            for endpoint in (interpretation.minimum_rank, interpretation.maximum_rank):
                if endpoint and parse_rank_filter(endpoint, ranks).minimum_badge is None:
                    raise ValueError("I couldn't find that Deadlock rank.")
        rank_filter = parse_rank_filter(
            canonical_rank_question(interpretation),
            ranks,
            and_above=interpretation.rank_scope == "and_above",
        )
        match_mode = {
            "ranked": "ranked",
            "unranked": "unranked",
            "all": "ranked,unranked",
        }[interpretation.match_mode]
        return heroes, patch, rank_filter, match_mode

    async def _answer_meta_ranking(self, interpretation) -> RankedInsightsAnalysis:
        heroes, patch, rank_filter, match_mode = await self._analytics_context(
            interpretation
        )
        rows = await self.client.get_hero_stats(
            minimum_timestamp=patch.published_at,
            minimum_badge=rank_filter.minimum_badge,
            maximum_badge=rank_filter.maximum_badge,
            match_mode=match_mode,
        )
        catalog = {hero.hero_id: hero for hero in heroes}
        entries = tuple(
            RankedInsight(
                row.hero_id,
                hero.name,
                hero.icon_url,
                row.wins,
                row.matches,
                row.pick_rate,
            )
            for row in rows
            if row.matches >= 20 and (hero := catalog.get(row.hero_id)) is not None
        )
        selected = _rank_insights(entries, interpretation)
        return RankedInsightsAnalysis(
            category="Hero meta",
            subject_name=None,
            entries=selected,
            patch=patch,
            rank_label=rank_filter.rank_label,
            minimum_badge=rank_filter.minimum_badge,
            maximum_badge=rank_filter.maximum_badge,
            description="Current-patch heroes ranked from aggregate match results.",
        )

    async def _answer_item_recommendations(self, interpretation) -> RankedInsightsAnalysis:
        heroes, patch, rank_filter, match_mode = await self._analytics_context(
            interpretation
        )
        hero = resolve_hero(interpretation.character_context or "", heroes)
        if hero is None:
            raise ValueError(
                f"I could not find a Deadlock hero matching {interpretation.character_context!r}."
            )
        items = await self._get_item_catalog()
        rows, hero_rows = await asyncio.gather(
            self._get_item_stats(
                patch,
                rank_filter.minimum_badge,
                rank_filter.maximum_badge,
                hero.hero_id,
                match_mode,
            ),
            self.client.get_hero_stats(
                minimum_timestamp=patch.published_at,
                minimum_badge=rank_filter.minimum_badge,
                maximum_badge=rank_filter.maximum_badge,
                match_mode=match_mode,
            ),
        )
        catalog = {item.item_id: item for item in items}
        hero_matches = next(
            (row.matches for row in hero_rows if row.hero_id == hero.hero_id), 0
        )
        entries = tuple(
            RankedInsight(
                row.item_id,
                item.name,
                item.icon_url,
                row.wins,
                row.matches,
                min(1.0, row.matches / hero_matches) if hero_matches else None,
            )
            for row in rows
            if row.matches >= 20
            and (item := catalog.get(row.item_id)) is not None
            and item.shopable
        )
        selected = _rank_insights(entries, interpretation)
        return RankedInsightsAnalysis(
            category="Item recommendations",
            subject_name=hero.name,
            entries=selected,
            patch=patch,
            rank_label=rank_filter.rank_label,
            minimum_badge=rank_filter.minimum_badge,
            maximum_badge=rank_filter.maximum_badge,
            description=(
                "Hero-filtered purchases ranked by observed results; expensive late-game "
                "items have survivorship bias."
            ),
        )

    async def _answer_hero_relationship(self, interpretation) -> RankedInsightsAnalysis:
        heroes, patch, rank_filter, match_mode = await self._analytics_context(
            interpretation
        )
        hero = resolve_hero(interpretation.primary_subject or "", heroes)
        if hero is None:
            raise ValueError(
                f"I could not find a Deadlock hero matching {interpretation.primary_subject!r}."
            )
        comparison = None
        if interpretation.comparison_subject:
            comparison = resolve_hero(interpretation.comparison_subject, heroes)
            if comparison is None:
                raise ValueError(
                    f"I could not find a Deadlock hero matching {interpretation.comparison_subject!r}."
                )
        filters = dict(
            minimum_timestamp=patch.published_at,
            minimum_badge=rank_filter.minimum_badge,
            maximum_badge=rank_filter.maximum_badge,
            match_mode=match_mode,
            same_lane=interpretation.lane_scope == "same_lane",
            minimum_matches=5,
        )
        if interpretation.intent == "matchup":
            rows = await self.client.get_hero_counter_stats(**filters)
            category = "Counters and matchups"
        else:
            rows = await self.client.get_hero_synergy_stats(**filters)
            category = "Hero synergies"
        catalog = {candidate.hero_id: candidate for candidate in heroes}
        built_entries = []
        for row in rows:
            if row.hero_id == hero.hero_id:
                related_id = row.related_hero_id
                subject_wins = row.wins
            elif row.related_hero_id == hero.hero_id:
                related_id = row.hero_id
                subject_wins = (
                    row.wins
                    if interpretation.intent == "synergy"
                    else row.matches - row.wins
                )
            else:
                continue
            if comparison is not None and related_id != comparison.hero_id:
                continue
            related = catalog.get(related_id)
            if related is None:
                continue
            built_entries.append(RankedInsight(
                related_id,
                related.name,
                related.icon_url,
                subject_wins,
                row.matches,
            ))
        entries = tuple(built_entries)
        if not entries:
            raise ValueError(
                f"No current-patch {category.casefold()} data was recorded for {hero.name} and that filter."
            )
        if comparison is not None:
            selected = entries[:1]
        elif interpretation.intent == "matchup":
            selected = tuple(sorted(
                entries,
                key=lambda entry: (entry.win_rate if entry.win_rate is not None else 1.0),
            )[: interpretation.result_limit])
        else:
            selected = tuple(sorted(
                entries,
                key=lambda entry: (entry.win_rate or 0.0, entry.matches),
                reverse=True,
            )[: interpretation.result_limit])
        return RankedInsightsAnalysis(
            category=category,
            subject_name=hero.name,
            entries=selected,
            patch=patch,
            rank_label=rank_filter.rank_label,
            minimum_badge=rank_filter.minimum_badge,
            maximum_badge=rank_filter.maximum_badge,
            description=(
                "Lowest subject win rates appear first for counters."
                if interpretation.intent == "matchup" and comparison is None
                else "Pair results from matches where both heroes appeared."
            ),
        )

    async def player_lookup(
        self,
        account_id: int,
        *,
        profile: SteamProfile | None = None,
        match_mode: str | None = None,
    ) -> PlayerLookup:
        """Build an API-backed summary for one Deadlock player."""
        if match_mode not in {None, "ranked", "unranked"}:
            raise ValueError("match_mode must be ranked, unranked, or None")
        if profile is not None and profile.account_id != account_id:
            raise ValueError("profile does not belong to the requested account")
        if profile is None:
            profiles = await self.client.get_steam_profiles((account_id,))
            profile = next(
                (item for item in profiles if item.account_id == account_id),
                None,
            )
            if profile is None:
                raise DeadlockAPIError(
                    "No Deadlock player data was found for that Steam account."
                )

        season_start = (
            await self._get_latest_ranked_season_start()
            if match_mode == "ranked"
            else None
        )
        cached_profile, experiences, rank_assets = await asyncio.gather(
            self._get_profile(
                account_id,
                asyncio.Semaphore(1),
                history_match_mode=match_mode,
                minimum_timestamp=season_start,
            ),
            self._try_get_all_experience(
                account_id,
                match_mode=match_mode,
                minimum_timestamp=season_start,
            ),
            self._get_rank_assets(),
        )
        ordered_experiences = tuple(
            sorted(
                (item for item in experiences if item.matches_played > 0),
                key=lambda item: (-item.matches_played, -item.wins, item.hero_id),
            )
        )
        heroes = await self._get_heroes(
            tuple(item.hero_id for item in ordered_experiences)
        )
        rank = cached_profile.rank
        if match_mode == "ranked" and not ordered_experiences:
            rank = None
        rank_name = None
        if rank is not None:
            rank_name = next(
                (
                    asset.name
                    for asset in rank_assets
                    if asset.tier == rank.tier
                ),
                None,
            )
            if rank.tier == 0:
                rank_name = "Unranked"
        return PlayerLookup(
            profile=profile,
            rank=rank,
            rank_name=rank_name,
            recent_outcomes=(
                cached_profile.history.outcomes if cached_profile.history else ()
            ),
            total_matches=sum(item.matches_played for item in ordered_experiences),
            total_wins=sum(item.wins for item in ordered_experiences),
            top_heroes=tuple(
                HeroRecord(item, heroes.get(item.hero_id))
                for item in ordered_experiences
            ),
            match_mode=match_mode,
        )

    async def random_top_200_match_id(self) -> int:
        now = time.monotonic()
        if self._active_match_ids_expires_at <= now:
            async with self._active_match_ids_lock:
                now = time.monotonic()
                if self._active_match_ids_expires_at <= now:
                    matches = await self.client.get_active_matches()
                    self._active_match_ids = tuple(
                        match.match_id
                        for match in matches
                        if match.match_id > 0 and len(match.players) >= 10
                    )
                    self._active_match_ids_expires_at = (
                        now + _ACTIVE_MATCHES_TTL_SECONDS
                    )
        if not self._active_match_ids:
            raise DeadlockAPIError(
                "Deadlock's top-200 Watch feed does not currently contain a "
                "standard 6v6 match."
            )
        return random.choice(self._active_match_ids)

    async def live_match(self, match_id: int) -> LiveMatchSnapshot:
        if self.live_client is None:
            raise DeadlockAPIError("The Deadlock live parser is not configured.")
        broadcast_url = await self._get_broadcast_url(match_id)
        snapshot = await self.live_client.get_match_players(match_id, broadcast_url)
        return await self._enrich_live_snapshot(snapshot)

    async def scout_match(self, match_id: int) -> MatchScout:
        snapshot = await self._live_match_with_retries(match_id)
        return await self.scout_snapshot(snapshot)

    async def scout_snapshot(self, snapshot: LiveMatchSnapshot) -> MatchScout:
        """Build a scouting report from an already-open live match snapshot."""
        season_start = await self._get_latest_ranked_season_start()
        pairs = {
            (player.account_id, player.hero_id)
            for player in snapshot.players
            if player.hero_id is not None
        }
        profile_limit = asyncio.Semaphore(8)
        profiles_task = asyncio.gather(
            *(
                self._get_profile(
                    player.account_id,
                    profile_limit,
                    ranked_history=True,
                    minimum_timestamp=season_start,
                )
                for player in snapshot.players
            )
        )
        experiences_task = self._get_experiences(
            pairs,
            match_mode="ranked",
            minimum_timestamp=season_start,
        )
        rank_assets_task = self._get_rank_assets()
        profiles, experience_data, rank_assets = await asyncio.gather(
            profiles_task,
            experiences_task,
            rank_assets_task,
        )
        experiences, total_matches_by_account, all_experiences = experience_data
        total_wins_by_account = {
            account_id: sum(
                item.wins for item in all_experiences if item.account_id == account_id
            )
            for account_id in {player.account_id for player in snapshot.players}
        }
        top_experiences_by_account: dict[int, tuple[HeroExperience, ...]] = {}
        top_hero_ids: set[int] = set()
        for account_id in {player.account_id for player in snapshot.players}:
            top = tuple(
                sorted(
                    (
                        item
                        for item in all_experiences
                        if item.account_id == account_id and item.matches_played > 0
                    ),
                    key=lambda item: (-item.matches_played, -item.wins, item.hero_id),
                )[:5]
            )
            top_experiences_by_account[account_id] = top
            top_hero_ids.update(item.hero_id for item in top)
        top_hero_assets = await self._get_heroes(tuple(top_hero_ids))
        rank_names = {asset.tier: asset.name for asset in rank_assets}
        experience_by_pair = {
            (experience.account_id, experience.hero_id): experience
            for experience in experiences
        }

        players: list[ScoutedPlayer] = []
        for player, profile in zip(snapshot.players, profiles, strict=True):
            current_matches = total_matches_by_account.get(player.account_id, 0)
            rank = profile.rank if current_matches > 0 else None
            rank_name = None
            if rank is not None:
                rank_name = rank_names.get(rank.tier)
                if rank.tier == 0:
                    rank_name = "Unranked"
            players.append(
                ScoutedPlayer(
                    player=player,
                    hero=snapshot.hero(player.hero_id),
                    rank=rank,
                    rank_name=rank_name,
                    experience=experience_by_pair.get((player.account_id, player.hero_id)),
                    recent_outcomes=profile.history.outcomes if profile.history else (),
                    total_matches=total_matches_by_account.get(player.account_id),
                    total_wins=total_wins_by_account.get(player.account_id),
                    top_heroes=tuple(
                        HeroRecord(
                            experience=item,
                            hero=top_hero_assets.get(item.hero_id),
                        )
                        for item in top_experiences_by_account.get(player.account_id, ())
                    ),
                )
            )
        return MatchScout(
            match_id=snapshot.match_id,
            game_time_seconds=snapshot.game_time_seconds,
            players=tuple(players),
        )

    async def stream_chat_messages(
        self,
        match_id: int,
    ) -> AsyncIterator[LiveChatMessage]:
        if self.live_client is None:
            raise DeadlockAPIError("The Deadlock live parser is not configured.")
        async for message in self.live_client.stream_chat_messages(match_id):
            yield message

    async def stream_live_match(
        self,
        match_id: int,
    ) -> AsyncIterator[LiveMatchSnapshot]:
        if self.live_client is None:
            raise DeadlockAPIError("The Deadlock live parser is not configured.")
        for attempt in range(_LIVE_STREAM_STARTUP_ATTEMPTS):
            broadcast_url = await self._get_broadcast_url(match_id)
            snapshots = self.live_client.stream_match_snapshots(
                match_id,
                broadcast_url,
            )
            produced_snapshot = False
            try:
                try:
                    startup_timeout = getattr(
                        self.live_client,
                        "timeout_seconds",
                        DEFAULT_LIVE_PLAYER_DATA_TIMEOUT_SECONDS,
                    )
                    async with asyncio.timeout(startup_timeout):
                        first_snapshot = await anext(snapshots)
                except TimeoutError as exc:
                    raise LivePlayerDataTimeoutError() from exc
                except StopAsyncIteration as exc:
                    raise LiveBroadcastEndedBeforeDataError() from exc

                produced_snapshot = True
                yield await self._enrich_live_snapshot(first_snapshot)
                async for snapshot in snapshots:
                    yield await self._enrich_live_snapshot(snapshot)
                return
            except (
                LiveBroadcastEndedBeforeDataError,
                LiveBroadcastStreamError,
                LiveDemoUnavailableError,
                LivePlayerDataTimeoutError,
            ) as exc:
                if produced_snapshot:
                    raise
                await self.invalidate_broadcast_url(match_id)
                LOGGER.warning(
                    "Live match %d startup attempt %d/%d failed before player data (%s); "
                    "invalidated broadcast URL",
                    match_id,
                    attempt + 1,
                    _LIVE_STREAM_STARTUP_ATTEMPTS,
                    type(exc).__name__,
                )
                if attempt + 1 >= _LIVE_STREAM_STARTUP_ATTEMPTS:
                    raise
            finally:
                await snapshots.aclose()

    async def invalidate_broadcast_url(self, match_id: int) -> None:
        """Discard a broadcast URL that Valve's CDN could not serve."""

        lock = self._broadcast_url_locks.setdefault(match_id, asyncio.Lock())
        async with lock:
            self._broadcast_url_cache.pop(match_id, None)
            if self.broadcast_urls is not None:
                await self.broadcast_urls.delete(match_id)

    async def scoreboard_item_icons(
        self,
        snapshot: LiveMatchSnapshot,
    ) -> dict[int, bytes]:
        """Return cached icon bytes for the shop items currently on the scoreboard."""
        items = tuple(item for item in snapshot.items if item.icon_url is not None)
        if not items:
            return {}
        resolved = await asyncio.gather(
            *(self._get_item_icon(item) for item in items)
        )
        return {
            item.item_id: payload
            for item, payload in zip(items, resolved, strict=True)
            if payload
        }

    async def scoreboard_hero_icons(
        self,
        snapshot: LiveMatchSnapshot,
    ) -> dict[int, bytes]:
        """Return cached icon bytes for the heroes currently on the scoreboard."""
        heroes = tuple(hero for hero in snapshot.heroes if hero.icon_url is not None)
        if not heroes:
            return {}
        resolved = await asyncio.gather(
            *(
                self._get_asset_icon(
                    hero.hero_id,
                    hero.icon_url,
                    self._hero_icon_cache,
                    self._hero_icon_locks,
                )
                for hero in heroes
            )
        )
        return {
            hero.hero_id: payload
            for hero, payload in zip(heroes, resolved, strict=True)
            if payload
        }

    async def scout_hero_icons(self, scout: MatchScout) -> dict[int, bytes]:
        """Return cached hero portraits used by a graphical scouting report."""
        heroes = tuple(
            {player.hero.hero_id: player.hero for player in scout.players if player.hero and player.hero.icon_url}.values()
        )
        if not heroes:
            return {}
        resolved = await asyncio.gather(
            *(
                self._get_asset_icon(
                    hero.hero_id,
                    hero.icon_url,
                    self._hero_icon_cache,
                    self._hero_icon_locks,
                )
                for hero in heroes
            )
        )
        return {
            hero.hero_id: payload
            for hero, payload in zip(heroes, resolved, strict=True)
            if payload
        }

    async def _enrich_live_snapshot(
        self,
        snapshot: LiveMatchSnapshot,
    ) -> LiveMatchSnapshot:
        hero_ids = sorted(
            {player.hero_id for player in snapshot.players if player.hero_id is not None}
        )
        item_ids = sorted(
            {item_id for player in snapshot.players for item_id in player.upgrades}
        )
        heroes_by_id, items_by_id = await asyncio.gather(
            self._get_heroes(hero_ids),
            self._get_items(item_ids),
        )
        return replace(
            snapshot,
            heroes=tuple(
                heroes_by_id[hero_id]
                for hero_id in hero_ids
                if hero_id in heroes_by_id
            ),
            items=tuple(
                items_by_id[item_id]
                for item_id in item_ids
                if item_id in items_by_id
            ),
        )

    async def _get_broadcast_url(self, match_id: int) -> str:
        now = time.monotonic()
        cached = self._broadcast_url_cache.get(match_id)
        if cached is not None and cached.expires_at > now:
            return cached.url

        lock = self._broadcast_url_locks.setdefault(match_id, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            cached = self._broadcast_url_cache.get(match_id)
            if cached is not None and cached.expires_at > now:
                LOGGER.debug("Using in-memory broadcast URL for match %d", match_id)
                return cached.url

            if self.broadcast_urls is not None:
                stored = await self.broadcast_urls.get(match_id)
                if stored is not None:
                    remaining = stored.expires_at - time.time()
                    if remaining > 0:
                        self._broadcast_url_cache[match_id] = _CachedBroadcastURL(
                            expires_at=now + remaining,
                            url=stored.url,
                        )
                        LOGGER.info("Using stored broadcast URL for match %d", match_id)
                        return stored.url

            LOGGER.info("Fetching fresh broadcast URL for match %d", match_id)
            broadcast_url = await self.client.get_live_broadcast_url(match_id)
            expires_at_epoch = time.time() + _BROADCAST_URL_TTL_SECONDS
            self._broadcast_url_cache[match_id] = _CachedBroadcastURL(
                expires_at=now + _BROADCAST_URL_TTL_SECONDS,
                url=broadcast_url,
            )
            if self.broadcast_urls is not None:
                await self.broadcast_urls.put(
                    match_id,
                    broadcast_url,
                    expires_at_epoch,
                )
            return broadcast_url

    async def _live_match_with_retries(self, match_id: int) -> LiveMatchSnapshot:
        error: DeadlockAPIError | None = None
        for attempt in range(3):
            try:
                return await self.live_match(match_id)
            except DeadlockAPIError as exc:
                error = exc
                if isinstance(
                    exc,
                    (
                        LiveBroadcastEndedBeforeDataError,
                        LiveBroadcastStreamError,
                        LiveDemoUnavailableError,
                        LivePlayerDataTimeoutError,
                    ),
                ):
                    await self.invalidate_broadcast_url(match_id)
                    LOGGER.warning(
                        "Live match %d lookup attempt %d/3 failed before player data (%s); "
                        "invalidated broadcast URL",
                        match_id,
                        attempt + 1,
                        type(exc).__name__,
                    )
                if attempt < 2:
                    await asyncio.sleep(5 * (attempt + 1))
        assert error is not None
        raise error

    async def _get_profile(
        self,
        account_id: int,
        limit: asyncio.Semaphore,
        *,
        ranked_history: bool = False,
        history_match_mode: str | None = None,
        minimum_timestamp: int | None = None,
    ) -> _CachedProfile:
        if ranked_history:
            history_match_mode = "ranked"
        now = time.monotonic()
        cache_key = (account_id, history_match_mode, minimum_timestamp)
        cached = self._profile_cache.get(cache_key)
        if cached is not None and cached.expires_at > now:
            return cached
        async with limit:
            rank_result, history_result = await asyncio.gather(
                self._try_get_rank(account_id),
                self._try_get_history(
                    account_id,
                    match_mode=history_match_mode,
                    minimum_timestamp=minimum_timestamp,
                ),
            )
        cached = _CachedProfile(
            expires_at=now + 15 * 60,
            rank=rank_result,
            history=history_result,
        )
        self._profile_cache[cache_key] = cached
        return cached

    async def _get_experiences(
        self,
        pairs: set[tuple[int, int]],
        *,
        match_mode: str | None = None,
        minimum_timestamp: int | None = None,
    ) -> tuple[
        tuple[HeroExperience, ...],
        dict[int, int],
        tuple[HeroExperience, ...],
    ]:
        now = time.monotonic()
        account_ids = {account_id for account_id, _ in pairs}
        def total_key(account_id: int) -> tuple[int, str | None, int | None]:
            return account_id, match_mode, minimum_timestamp

        def experience_key(
            pair: tuple[int, int],
        ) -> tuple[int, int, str | None, int | None]:
            return pair[0], pair[1], match_mode, minimum_timestamp

        missing_accounts = {
            account_id
            for account_id in account_ids
            if total_key(account_id) not in self._total_matches_cache
            or self._total_matches_cache[total_key(account_id)].expires_at <= now
        }
        if missing_accounts:
            try:
                fetched = await self.client.get_hero_experience(
                    sorted(missing_accounts),
                    match_mode=match_mode,
                    minimum_timestamp=minimum_timestamp,
                )
            except DeadlockAPIError:
                fetched = None
            if fetched is not None:
                fetched_by_pair = {
                    (item.account_id, item.hero_id): item for item in fetched
                }
                totals = {account_id: 0 for account_id in missing_accounts}
                for item in fetched:
                    if item.account_id in totals:
                        totals[item.account_id] += item.matches_played
                    key = (item.account_id, item.hero_id, match_mode, minimum_timestamp)
                    self._experience_cache[key] = _CachedExperience(
                        expires_at=now + 15 * 60,
                        experience=item,
                    )
                for account_id, total in totals.items():
                    self._total_matches_cache[total_key(account_id)] = _CachedTotalMatches(
                        expires_at=now + 15 * 60,
                        matches=total,
                    )
                for pair in pairs:
                    if pair[0] not in missing_accounts:
                        continue
                    self._experience_cache[experience_key(pair)] = _CachedExperience(
                        expires_at=now + 15 * 60,
                        experience=fetched_by_pair.get(pair),
                    )
        experiences = tuple(
            cached.experience
            for pair in pairs
            if (cached := self._experience_cache.get(experience_key(pair))) is not None
            and cached.experience is not None
        )
        totals = {
            account_id: cached.matches
            for account_id in account_ids
            if (cached := self._total_matches_cache.get(total_key(account_id))) is not None
        }
        all_experiences = tuple(
            cached.experience
            for (
                account_id,
                _,
                cached_mode,
                cached_minimum,
            ), cached in self._experience_cache.items()
            if account_id in account_ids
            and cached_mode == match_mode
            and cached_minimum == minimum_timestamp
            and cached.expires_at > now
            and cached.experience is not None
        )
        return experiences, totals, all_experiences

    async def _get_latest_ranked_season_start(self) -> int:
        now = time.monotonic()
        cached = self._ranked_season_cache
        if cached is not None and cached.expires_at > now:
            return cached.start_timestamp
        start = await self.client.get_latest_ranked_season_start()
        self._ranked_season_cache = _CachedRankedSeason(now + 60 * 60, start)
        return start

    async def _get_rank_assets(self) -> tuple[RankAsset, ...]:
        now = time.monotonic()
        if self._rank_assets and self._rank_assets_expires_at > now:
            return self._rank_assets
        try:
            assets = await self.client.get_rank_assets()
        except DeadlockAPIError:
            return self._rank_assets
        self._rank_assets = assets
        self._rank_assets_expires_at = now + 24 * 60 * 60
        return assets

    async def _get_heroes(
        self,
        hero_ids: list[int] | tuple[int, ...],
    ) -> dict[int, HeroSummary]:
        requested = set(hero_ids)
        if not requested:
            return {}
        now = time.monotonic()
        if self._hero_cache_expires_at > now:
            return {
                hero_id: self._hero_cache[hero_id]
                for hero_id in requested
                if hero_id in self._hero_cache
            }
        async with self._hero_cache_lock:
            now = time.monotonic()
            if self._hero_cache_expires_at <= now:
                try:
                    heroes = await self.client.get_heroes()
                except DeadlockAPIError:
                    heroes = ()
                if heroes:
                    self._hero_cache = {hero.hero_id: hero for hero in heroes}
                    self._hero_cache_expires_at = now + 24 * 60 * 60
        return {
            hero_id: self._hero_cache[hero_id]
            for hero_id in requested
            if hero_id in self._hero_cache
        }

    async def _get_items(
        self,
        item_ids: list[int] | tuple[int, ...],
    ) -> dict[int, ItemSummary]:
        requested = set(item_ids)
        if not requested:
            return {}
        await self._ensure_item_catalog()
        return {
            item_id: self._item_cache[item_id]
            for item_id in requested
            if item_id in self._item_cache
        }

    async def _get_hero_catalog(self) -> tuple[HeroSummary, ...]:
        if self._hero_cache_expires_at <= time.monotonic():
            if not hasattr(self.client, "get_heroes"):
                return ()
            await self._get_heroes((-1,))
        return tuple(self._hero_cache.values())

    async def _get_item_catalog(self) -> tuple[ItemSummary, ...]:
        await self._ensure_item_catalog()
        return tuple(self._item_cache.values())

    async def _ensure_item_catalog(self) -> None:
        now = time.monotonic()
        if self._item_cache_expires_at <= now:
            async with self._item_cache_lock:
                now = time.monotonic()
                if self._item_cache_expires_at <= now:
                    try:
                        items = await self.client.get_items()
                    except DeadlockAPIError:
                        items = ()
                    if items:
                        self._item_cache = {
                            item.item_id: item
                            for item in items
                            if item.shopable
                            and item.slot_type in {"weapon", "vitality", "spirit"}
                        }
                        self._item_cache_expires_at = now + 24 * 60 * 60

    async def _get_latest_patch(self) -> PatchSummary:
        now = time.monotonic()
        if self._patch_cache is not None and self._patch_cache.expires_at > now:
            return self._patch_cache.patch
        patch = await self.client.get_latest_gameplay_patch()
        self._patch_cache = _CachedPatch(now + 15 * 60, patch)
        return patch

    async def _get_item_stats(
        self,
        patch: PatchSummary,
        minimum_badge: int | None,
        maximum_badge: int | None,
        hero_id: int | None = None,
        match_mode: str = "ranked",
    ) -> tuple[ItemStats, ...]:
        key = (patch.published_at, minimum_badge, maximum_badge, hero_id, match_mode)
        now = time.monotonic()
        cached = self._item_stats_cache.get(key)
        if cached is not None and cached.expires_at > now:
            return cached.stats
        if match_mode == "ranked":
            stats = await self.client.get_item_stats(
                minimum_timestamp=patch.published_at,
                minimum_badge=minimum_badge,
                maximum_badge=maximum_badge,
                hero_id=hero_id,
            )
        else:
            stats = await self.client.get_item_stats(
                minimum_timestamp=patch.published_at,
                minimum_badge=minimum_badge,
                maximum_badge=maximum_badge,
                hero_id=hero_id,
                match_mode=match_mode,
            )
        self._item_stats_cache[key] = _CachedItemStats(now + 15 * 60, stats)
        return stats

    async def _get_item_icon(self, item: ItemSummary) -> bytes:
        return await self._get_asset_icon(
            item.item_id,
            item.icon_url,
            self._item_icon_cache,
            self._item_icon_locks,
        )

    async def _get_asset_icon(
        self,
        asset_id: int,
        icon_url: str | None,
        cache: dict[int, _CachedAssetIcon],
        locks: dict[int, asyncio.Lock],
    ) -> bytes:
        now = time.monotonic()
        cached = cache.get(asset_id)
        if cached is not None and cached.expires_at > now:
            return cached.payload
        lock = locks.setdefault(asset_id, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            cached = cache.get(asset_id)
            if cached is not None and cached.expires_at > now:
                return cached.payload
            payload = b""
            if icon_url is not None:
                try:
                    async with self._asset_icon_limit:
                        payload = await self.client.get_asset_bytes(icon_url)
                except (DeadlockAPIError, ValueError):
                    payload = b""
            cache[asset_id] = _CachedAssetIcon(
                expires_at=now + (24 * 60 * 60 if payload else 5 * 60),
                payload=payload,
            )
            return payload

    async def _try_get_rank(self, account_id: int) -> PlayerRank | None:
        try:
            return await self.client.get_player_rank(account_id)
        except DeadlockAPIError:
            return None

    async def _try_get_history(
        self,
        account_id: int,
        *,
        ranked_only: bool = False,
        match_mode: str | None = None,
        minimum_timestamp: int | None = None,
    ) -> PlayerHistory | None:
        if ranked_only:
            match_mode = "ranked"
        mode_values = {"ranked": 4, "unranked": 1}
        try:
            return await self.client.get_player_history(
                account_id,
                match_mode=mode_values.get(match_mode),
                minimum_timestamp=minimum_timestamp,
            )
        except DeadlockAPIError:
            return None

    async def _try_get_all_experience(
        self,
        account_id: int,
        *,
        match_mode: str | None = None,
        minimum_timestamp: int | None = None,
    ) -> tuple[HeroExperience, ...]:
        try:
            return await self.client.get_hero_experience(
                (account_id,),
                match_mode=match_mode,
                minimum_timestamp=minimum_timestamp,
            )
        except DeadlockAPIError:
            return ()


@dataclass(frozen=True, slots=True)
class _CachedProfile:
    expires_at: float
    rank: PlayerRank | None
    history: PlayerHistory | None


@dataclass(frozen=True, slots=True)
class _CachedRankedSeason:
    expires_at: float
    start_timestamp: int


@dataclass(frozen=True, slots=True)
class _CachedExperience:
    expires_at: float
    experience: HeroExperience | None


@dataclass(frozen=True, slots=True)
class _CachedTotalMatches:
    expires_at: float
    matches: int


@dataclass(frozen=True, slots=True)
class _CachedAssetIcon:
    expires_at: float
    payload: bytes


@dataclass(frozen=True, slots=True)
class _CachedBroadcastURL:
    expires_at: float
    url: str


@dataclass(frozen=True, slots=True)
class _CachedItemStats:
    expires_at: float
    stats: tuple[ItemStats, ...]


@dataclass(frozen=True, slots=True)
class _CachedPatch:
    expires_at: float
    patch: PatchSummary
