"""Validated operations over current-patch character statistics."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from itertools import groupby, zip_longest
from math import isfinite
from typing import Literal


Metric = Literal[
    "win_rate", "pick_rate", "kda", "damage", "kills", "assists",
]
Operation = Literal[
    "filter_subjects", "rank_by_metric", "group_by_character",
    "group_by_metric", "take",
]
METRIC_LABELS: dict[Metric, str] = {
    "win_rate": "Win rate",
    "pick_rate": "Pick rate",
    "kda": "KDA",
    "damage": "Player damage per game",
    "kills": "Kills per game",
    "assists": "Assists per game",
}


@dataclass(frozen=True, slots=True)
class StatQuery:
    operations: tuple[Operation, ...]
    subjects: tuple[str, ...]
    include_metrics: tuple[Metric, ...]
    exclude_metrics: tuple[Metric, ...]
    minimum_games: int | None

    def validate(self) -> None:
        steps = self.operations
        groups = {"group_by_character", "group_by_metric"}
        if (
            not 2 <= len(steps) <= 4
            or len(set(steps)) != len(steps)
            or set(steps) - (groups | {"filter_subjects", "rank_by_metric", "take"})
            or len(set(steps) & groups) > 1
            or "rank_by_metric" not in steps
            or steps[-1] != "take"
            or (len(steps) >= 2 and set(steps[:-2]) & groups)
            or len(self.subjects) > 8
            or any(not name.strip() or len(name) > 50 for name in self.subjects)
            or bool(self.subjects) != ("filter_subjects" in steps)
            or (self.minimum_games is not None and not 1 <= self.minimum_games <= 100_000)
        ):
            raise ValueError("I couldn't build that stats query. Try naming up to eight characters and the stats to rank.")
        self.metrics()

    def metrics(self) -> tuple[Metric, ...]:
        chosen = self.include_metrics or tuple(METRIC_LABELS)
        if set(chosen + self.exclude_metrics) - METRIC_LABELS.keys():
            raise ValueError("That metric isn't available for character rankings.")
        metrics = tuple(metric for metric in dict.fromkeys(chosen) if metric not in self.exclude_metrics)
        if not metrics:
            raise ValueError("Choose at least one metric to rank.")
        return metrics


@dataclass(frozen=True, slots=True)
class CharacterMetrics:
    name: str
    games: int
    values: Mapping[Metric, float | None]


@dataclass(frozen=True, slots=True)
class RankedMetric:
    name: str
    games: int
    metric: Metric
    value: float
    rank: int = 0
    peers: int = 0
    standing: float = 0.0


@dataclass(frozen=True, slots=True)
class StatQueryResult:
    entries: tuple[RankedMetric, ...]
    missing_subjects: tuple[str, ...]
    scope: str
    source: str
    minimum_games: int
    direction: str
    subjects_only: bool


def execute_stat_query(
    query: StatQuery,
    roster: Iterable[CharacterMetrics],
    resolve_subject: Callable[[str], str | None],
    *,
    limit: int,
    direction: str,
    minimum_games: int,
    scope: str,
    source: str,
) -> StatQueryResult:
    query.validate()
    minimum_games = max(minimum_games, query.minimum_games or 0)
    resolutions = [(name, resolve_subject(name)) for name in query.subjects]
    subjects = tuple(dict.fromkeys(resolved or name for name, resolved in resolutions))
    resolved = {name for _, name in resolutions if name is not None}
    metrics = query.metrics()
    rows = [
        RankedMetric(character.name, character.games, metric, value)
        for character in roster
        if character.games >= minimum_games
        for metric in metrics
        if (value := character.values.get(metric)) is not None and isfinite(value)
    ]
    groups: list[list[RankedMetric]] = []
    ranked_subjects: set[str] = set()
    for step in query.operations:
        if step == "filter_subjects":
            rows = [row for row in rows if row.name in resolved]
        elif step == "rank_by_metric":
            rows = _rank_metrics(rows, descending=direction == "high")
        elif step in {"group_by_character", "group_by_metric"}:
            by_group: dict[str, list[RankedMetric]] = defaultdict(list)
            for row in rows:
                key = row.name if step == "group_by_character" else row.metric
                by_group[key].append(row)
            groups = list(by_group.values())
        elif step == "take":
            ranked_subjects = {row.name for row in rows}
            selected = [
                sorted(group, key=lambda entry: (
                    -entry.standing, entry.rank, -entry.games, entry.name, entry.metric
                ))[:limit]
                for group in groups or [rows]
            ]
            # Give each group its first result before applying the shared display cap.
            rows = [row for batch in zip_longest(*selected) for row in batch if row is not None][:20]
    # A global top-N can legitimately omit a subject. Only report subjects with no ranked data.
    subjects_only = bool(subjects) and (
        query.operations.index("filter_subjects") < query.operations.index("rank_by_metric")
    )
    return StatQueryResult(
        tuple(rows),
        tuple(name for name in subjects if name not in ranked_subjects),
        scope, source, minimum_games, direction, subjects_only,
    )


def _rank_metrics(rows: list[RankedMetric], *, descending: bool) -> list[RankedMetric]:
    grouped: dict[Metric, list[RankedMetric]] = defaultdict(list)
    for row in rows:
        grouped[row.metric].append(row)
    ranked = []
    for group in grouped.values():
        peers = len(group)
        if peers < 2:
            continue
        ordered = sorted(group, key=lambda row: row.value, reverse=descending)
        better = 0
        for _, tied_rows in groupby(ordered, key=lambda row: row.value):
            tied = list(tied_rows)
            # Give ties the same standing and account for different eligible roster sizes.
            standing = (peers - better - (len(tied) + 1) / 2) / (peers - 1)
            ranked.extend(
                replace(row, rank=better + 1, peers=peers, standing=standing)
                for row in tied
            )
            better += len(tied)
    return ranked
