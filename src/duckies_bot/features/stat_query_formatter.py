"""Discord presentation for composable stat queries."""

import discord

from ..presentation import finish_embed, make_embed
from .stat_queries import METRIC_LABELS, StatQueryResult


def build_stat_query_embed(result: StatQueryResult) -> discord.Embed:
    direction = "highest" if result.direction == "high" else "lowest"
    cohort = "the named characters" if result.subjects_only else "the eligible roster"
    lines = [
        result.scope,
        f"Rank #1 is {direction} among {cohort} for each metric. "
        f"Minimum {result.minimum_games:,} games per character.",
        "",
    ]
    for entry in result.entries:
        label = METRIC_LABELS[entry.metric]
        value = (
            f"{entry.value:.1%}" if entry.metric in {"win_rate", "pick_rate"}
            else f"{entry.value:,.2f}" if entry.metric == "kda"
            else f"{entry.value:,.1f}"
        )
        lines.append(
            f"**{entry.name}** · {label} **{value}** · #{entry.rank}/{entry.peers} · "
            f"{entry.games:,} games"
        )
    if not result.entries:
        lines.append("There weren't enough comparable records for this query.")
    if result.missing_subjects:
        missing = ", ".join(discord.utils.escape_markdown(name) for name in result.missing_subjects)
        lines.append(f"No qualifying stats found for {missing}.")
    embed = make_embed("Character stat rankings", "\n".join(lines), tone="info")
    finish_embed(embed, "Character stat rankings", source=result.source, context="Match data")
    return embed
