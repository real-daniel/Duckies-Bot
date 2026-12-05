"""Typed data used by Deadlock commands."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ActivePlayer:
    account_id: int
    hero_id: int | None
    team: int | None
    team_name: str | None
    abandoned: bool


@dataclass(frozen=True, slots=True)
class ActiveMatch:
    match_id: int
    duration_seconds: int | None
    game_mode: str | None
    match_mode: str | None
    region: str | None
    lobby_id: int | None
    match_score: int | None
    net_worth_team_0: int | None
    net_worth_team_1: int | None
    spectators: int | None
    open_spectator_slots: int | None
    players: tuple[ActivePlayer, ...]

    def player(self, account_id: int) -> ActivePlayer | None:
        return next((player for player in self.players if player.account_id == account_id), None)


@dataclass(frozen=True, slots=True)
class HeroSummary:
    hero_id: int
    name: str
    icon_url: str | None
    development_state: str | None = None
    gender: str | None = None
    search_name: str | None = None
    vote_sticker_url: str | None = None


@dataclass(frozen=True, slots=True)
class ItemSummary:
    item_id: int
    name: str
    icon_url: str | None
    slot_type: str | None
    tier: int | None
    cost: int | None
    shopable: bool
    is_corruptible: bool = False


@dataclass(frozen=True, slots=True)
class ItemStats:
    item_id: int
    wins: int
    losses: int
    matches: int
    players: int
    average_buy_time_seconds: float
    average_sell_time_seconds: float

    @property
    def win_rate(self) -> float | None:
        if self.matches <= 0:
            return None
        return self.wins / self.matches


@dataclass(frozen=True, slots=True)
class PatchSummary:
    title: str
    published_at: int
    link: str


@dataclass(frozen=True, slots=True)
class ItemAnalysis:
    item: ItemSummary
    stats: ItemStats
    patch: PatchSummary
    rank_label: str
    minimum_badge: int | None
    maximum_badge: int | None
    peer_win_rate: float | None
    peer_count: int
    confidence_low: float
    confidence_high: float
    verdict: str
    hero: HeroSummary | None = None
    comparison_item: ItemSummary | None = None
    comparison_stats: ItemStats | None = None
    match_mode: str = "ranked"

    @property
    def win_rate_delta(self) -> float | None:
        if self.stats.win_rate is None or self.peer_win_rate is None:
            return None
        return self.stats.win_rate - self.peer_win_rate


@dataclass(frozen=True, slots=True)
class HeroStats:
    hero_id: int
    wins: int
    losses: int
    matches: int
    bucket_matches_since_first_day: int
    total_kills: int | None = None
    total_deaths: int | None = None
    total_assists: int | None = None
    total_player_damage: int | None = None

    @property
    def win_rate(self) -> float | None:
        return self.wins / self.matches if self.matches else None

    @property
    def pick_rate(self) -> float | None:
        if not self.bucket_matches_since_first_day:
            return None
        return min(1.0, self.matches * 12 / self.bucket_matches_since_first_day)

    @property
    def kda(self) -> float | None:
        if self.total_kills is None or self.total_assists is None or self.total_deaths is None:
            return None
        return (self.total_kills + self.total_assists) / max(self.total_deaths, 1)


@dataclass(frozen=True, slots=True)
class HeroRelationshipStats:
    hero_id: int
    related_hero_id: int
    wins: int
    matches: int

    @property
    def win_rate(self) -> float | None:
        return self.wins / self.matches if self.matches else None


@dataclass(frozen=True, slots=True)
class HeroAnalysis:
    hero: HeroSummary
    stats: HeroStats
    patch: PatchSummary
    rank_label: str
    minimum_badge: int | None
    maximum_badge: int | None
    field_win_rate: float | None
    verdict: str
    comparison_hero: HeroSummary | None = None
    comparison_stats: HeroStats | None = None
    match_mode: str = "ranked"

    @property
    def win_rate_delta(self) -> float | None:
        baseline = (
            self.comparison_stats.win_rate
            if self.comparison_stats is not None
            else self.field_win_rate
        )
        if self.stats.win_rate is None or baseline is None:
            return None
        return self.stats.win_rate - baseline


@dataclass(frozen=True, slots=True)
class RankedInsight:
    entity_id: int
    name: str
    icon_url: str | None
    wins: int
    matches: int
    pick_rate: float | None = None

    @property
    def win_rate(self) -> float | None:
        return self.wins / self.matches if self.matches else None


@dataclass(frozen=True, slots=True)
class RankedInsightsAnalysis:
    category: str
    subject_name: str | None
    entries: tuple[RankedInsight, ...]
    patch: PatchSummary
    rank_label: str
    minimum_badge: int | None
    maximum_badge: int | None
    description: str


@dataclass(frozen=True, slots=True)
class StatueBuff:
    """One permanent golden-statue modifier observed in the live demo."""

    stat: str
    tier: int
    modifier_subclass: int
    serial_number: int | None = None
    entry_id: int | None = None


@dataclass(frozen=True, slots=True)
class LivePlayer:
    account_id: int
    steam_name: str
    hero_id: int | None
    team: int | None
    player_slot: int | None
    kills: int
    deaths: int
    assists: int
    net_worth: int
    assigned_lane: int | None = None
    denies: int = 0
    last_hits: int = 0
    hero_healing: int = 0
    self_healing: int = 0
    hero_damage: int = 0
    objective_damage: int = 0
    health_regen: float | None = None
    ultimate_trained: bool | None = None
    ultimate_cooldown_end: float | None = None
    upgrades: tuple[int, ...] = ()
    statue_buffs: tuple[StatueBuff, ...] = ()

    @property
    def statue_buff_count(self) -> int:
        return len(self.statue_buffs)

    def statue_tiers(self, stat: str) -> tuple[int, int, int]:
        """Return this player's tier 1/2/3 pickup counts for one stat family."""
        counts = tuple(
            sum(buff.stat == stat and buff.tier == tier for buff in self.statue_buffs)
            for tier in (1, 2, 3)
        )
        return counts[0], counts[1], counts[2]


@dataclass(frozen=True, slots=True)
class LiveChatMessage:
    account_id: int | None
    steam_name: str
    text: str
    game_time_seconds: float | None
    all_chat: bool | None


@dataclass(frozen=True, slots=True)
class LiveKillEvent:
    tick: int | None
    game_time_seconds: float | None
    attacker_account_id: int | None
    victim_account_id: int | None
    assister_account_ids: tuple[int, ...] = ()
    killfeed_gold: int | None = None
    killer_ability_id: int | None = None


@dataclass(frozen=True, slots=True)
class LiveMatchSnapshot:
    match_id: int
    game_time_seconds: float | None
    players: tuple[LivePlayer, ...]
    heroes: tuple[HeroSummary, ...] = ()
    items: tuple[ItemSummary, ...] = ()
    kill_events: tuple[LiveKillEvent, ...] = ()

    def hero(self, hero_id: int | None) -> HeroSummary | None:
        if hero_id is None:
            return None
        return next((hero for hero in self.heroes if hero.hero_id == hero_id), None)

    def item(self, item_id: int) -> ItemSummary | None:
        return next((item for item in self.items if item.item_id == item_id), None)

    def inventory(self, player: LivePlayer) -> tuple[ItemSummary, ...]:
        return tuple(
            item
            for item_id in player.upgrades
            if (item := self.item(item_id)) is not None and item.shopable
        )


@dataclass(frozen=True, slots=True)
class PlayerRank:
    tier: int
    subrank: int


@dataclass(frozen=True, slots=True)
class RankAsset:
    tier: int
    name: str


@dataclass(frozen=True, slots=True)
class SteamProfile:
    account_id: int
    personaname: str
    profile_url: str
    avatar_url: str | None
    country_code: str | None
    matches_played_last_30_days: int


@dataclass(frozen=True, slots=True)
class HeroExperience:
    account_id: int
    hero_id: int
    matches_played: int
    wins: int
    last_played: int
    time_played_seconds: int = 0
    kills: int = 0
    deaths: int = 0
    assists: int = 0
    damage_per_minute: float = 0.0
    objective_damage_per_minute: float = 0.0
    net_worth_per_minute: float = 0.0
    last_hits_per_minute: float = 0.0
    denies_per_match: float = 0.0
    accuracy: float = 0.0
    crit_shot_rate: float = 0.0
    mvp_rank_counts: tuple[int, ...] = ()
    mvp_rated_matches: int = 0
    permanent_buffs: int = 0
    permanent_buff_matches: int = 0
    permanent_buffs_per_minute: float | None = None
    average_first_permanent_buff_time_seconds: float | None = None

    @property
    def win_rate(self) -> float | None:
        if self.matches_played <= 0:
            return None
        return self.wins / self.matches_played

    @property
    def average_kda(self) -> tuple[float, float, float] | None:
        if self.matches_played <= 0:
            return None
        return (
            self.kills / self.matches_played,
            self.deaths / self.matches_played,
            self.assists / self.matches_played,
        )

    @property
    def permanent_buffs_per_match(self) -> float | None:
        """Average pickups over matches that carry post-6712 buff data."""
        if self.permanent_buff_matches <= 0:
            return None
        return self.permanent_buffs / self.permanent_buff_matches


@dataclass(frozen=True, slots=True)
class PlayerHistory:
    account_id: int
    outcomes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class HeroRecord:
    experience: HeroExperience
    hero: HeroSummary | None


@dataclass(frozen=True, slots=True)
class PlayerLookup:
    profile: SteamProfile
    rank: PlayerRank | None
    rank_name: str | None
    recent_outcomes: tuple[str, ...]
    total_matches: int
    total_wins: int
    top_heroes: tuple[HeroRecord, ...]
    match_mode: str | None = None

    @property
    def win_rate(self) -> float | None:
        if self.total_matches <= 0:
            return None
        return self.total_wins / self.total_matches


@dataclass(frozen=True, slots=True)
class ScoutedPlayer:
    player: LivePlayer
    hero: HeroSummary | None
    rank: PlayerRank | None
    rank_name: str | None
    experience: HeroExperience | None
    recent_outcomes: tuple[str, ...]
    total_matches: int | None = None
    total_wins: int | None = None
    top_heroes: tuple[HeroRecord, ...] = ()

    @property
    def hero_match_share(self) -> float | None:
        if (
            self.experience is None
            or self.total_matches is None
            or self.total_matches <= 0
        ):
            return None
        return self.experience.matches_played / self.total_matches

    @property
    def ranked_win_rate(self) -> float | None:
        if self.total_matches is None or self.total_wins is None or self.total_matches <= 0:
            return None
        return self.total_wins / self.total_matches


@dataclass(frozen=True, slots=True)
class MatchScout:
    match_id: int
    game_time_seconds: float | None
    players: tuple[ScoutedPlayer, ...]
