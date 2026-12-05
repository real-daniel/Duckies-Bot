"""Discord presentation for composable stat queries."""

import discord

from ..presentation import make_embed
from .stat_queries import METRIC_LABELS, StatQueryResult


def format_ask_record(wins: int, losses: int, count: int, rate: float | None, unit: str) -> str:
    record = f"{wins:,}W–{losses:,}L · {count:,} {unit}"
    return f"{rate:.1%} WR · {record}" if rate is not None else record


def build_stat_query_embed(result: StatQueryResult) -> discord.Embed:
    direction = "High to low" if result.direction == "high" else "Low to high"
    cohort = "Named characters" if result.subjects_only else "Eligible roster"
    lines = [
        result.scope,
        f"{cohort} · {direction} · Min. {result.minimum_games:,} games per character",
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
        lines.append("No qualifying results.")
    if result.missing_subjects:
        missing = ", ".join(discord.utils.escape_markdown(name) for name in result.missing_subjects)
        lines.append(f"Missing stats · {missing}")
    embed = make_embed("Character stat rankings", "\n".join(lines), tone="info")
    embed.set_footer(text=result.source)
    return embed
