"""Timing charts: the comparison report's "change by slice" chart, for transpile time.

The charts use the drawing primitives, palette and reading rule of the
comparison report (``benchpress_compare.report.svg``, imported read-only):
change against baseline in percent, negative is better, blue marks an
improvement and red a regression. A thin whisker adds what timing needs and
gate counts do not: the 95% bootstrap interval of each bar. Charts never
compute results of their own; every number comes from the summary.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import tempfile

from benchpress_compare.report import svg
from benchpress_compare.report.common import BAND_LABELS, FAMILY_SHORT_NAMES
from benchpress_compare.report.svg import Canvas, LinearScale

WIDTH = 880
PAD = 24
TITLE_Y = 26
SUBTITLE_Y = 46
HEADER = 66
BAR = 14
ROW_H, HEADING_H, SECTION_GAP = 24, 26, 10
LABEL_ROOM = 46  # space past the last tick for a bar's value label
SUBTITLE = "Change in transpile time against baseline in percent; negative is better (faster)"
DIMENSIONS = (
    ("level", "Optimization level", lambda value: f"Level {value}"),
    ("target_class", "Target class", str),
    ("band", "Width band", lambda value: BAND_LABELS.get(value, str(value))),
    (
        "family",
        "Circuit family",
        lambda value: f"{value} · {FAMILY_SHORT_NAMES[value]}"
        if value in FAMILY_SHORT_NAMES
        else str(value),
    ),
)


@dataclass(frozen=True)
class Mark:
    """One bar: a percent change and, optionally, its interval in percent."""

    value: float | None
    low: float | None = None
    high: float | None = None


@dataclass(frozen=True)
class Row:
    label: str
    marks: dict[str, Mark]
    emphasis: bool = False


@dataclass(frozen=True)
class Panel:
    key: str
    title: str
    scale: str = "shared"  # panels with the same scale name share one axis range


def percent(ratio: float | None) -> float | None:
    return None if ratio is None else 100 * (ratio - 1)


def mark(ratio, interval=None) -> Mark:
    low, high = (interval or [None, None])[:2]
    return Mark(percent(ratio), percent(low), percent(high))


# -- drawing --------------------------------------------------------------------


def _legend(canvas: Canvas, right: float, y: float, labels: tuple[str, str], whisker: bool) -> None:
    """Improvement and regression swatches, and the interval glyph, ending at ``right``."""
    size, swatch, gap = 11, 10, 16
    items = [(svg.BETTER, labels[0]), (svg.WORSE, labels[1])]
    total = sum(swatch + 6 + svg.text_width(label, size) for _, label in items) + gap * (
        len(items) - 1
    )
    interval = "95% interval"
    if whisker:
        total += gap + 18 + 6 + svg.text_width(interval, size)
    x = right - total
    for color, label in items:
        canvas.rect(x, y - swatch / 2, swatch, swatch, color, rx=2)
        canvas.text(x + swatch + 6, y + size * 0.35, label, size=size)
        x += swatch + 6 + svg.text_width(label, size) + gap
    if whisker:
        _whisker(canvas, x, x + 18, y)
        canvas.text(x + 24, y + size * 0.35, interval, size=size)


def _whisker(canvas: Canvas, start: float, end: float, y: float) -> None:
    canvas.line(start, y, end, y, svg.INK, width=1.5)
    for x in (start, end):
        canvas.line(x, y - 3, x, y + 3, svg.INK, width=1.5)


def _bar(canvas: Canvas, scale: LinearScale, y: float, item: Mark, title: str) -> None:
    """A bar from zero to the value, its interval whisker, and the value label."""
    zero, tip = scale(0), scale(item.value)
    label = svg.change_label(item.value)
    has_interval = item.low is not None and item.high is not None
    low = scale(item.low) if has_interval else tip
    high = scale(item.high) if has_interval else tip
    if item.value < 0:
        canvas.bar(tip, y - BAR / 2, zero - tip, BAR, svg.BETTER, rounded="left", title=title)
    elif item.value > 0:
        canvas.bar(zero, y - BAR / 2, tip - zero, BAR, svg.WORSE, rounded="right", title=title)
    else:
        canvas.line(zero, y - BAR / 2, zero, y + BAR / 2, svg.INK_MUTED, width=2)
    if has_interval and high - low >= 1:
        _whisker(canvas, low, high, y)
    if item.value < 0:
        canvas.text(min(tip, low) - 6, y + 4, label, size=11, anchor="end")
    else:
        canvas.text(max(tip, high) + 6, y + 4, label, size=11)


def paired_chart(
    *,
    title: str,
    subtitle: str,
    description: str,
    sections: list[tuple[str, list[Row]]],
    panels: list[Panel],
    legend: tuple[str, str] = ("faster", "slower"),
    footnote: str | None = None,
    width: float = WIDTH,
) -> str | None:
    """Row labels on the left, one bar panel per column, rows shared by all panels."""
    values_by_scale: dict[str, list[float]] = {}
    for panel in panels:
        for _, rows in sections:
            for row in rows:
                item = row.marks.get(panel.key)
                if item is None or item.value is None:
                    continue
                values_by_scale.setdefault(panel.scale, []).extend(
                    value for value in (item.value, item.low, item.high) if value is not None
                )
    if not values_by_scale:
        return None
    label_size = 12.5
    longest = max(svg.text_width(row.label, label_size) for _, rows in sections for row in rows)
    label_right = PAD + min(300.0, longest + 8)
    left, gap = label_right + 16, 40 if len(panels) <= 2 else 28
    panel_w = (width - left - PAD - gap * (len(panels) - 1)) / len(panels)
    top = HEADER + 30
    positions, y = [], top
    for index, (heading, rows) in enumerate(sections):
        positions.append((None, heading, y, index))
        y += HEADING_H
        for row in rows:
            positions.append((row, heading, y + ROW_H / 2, index))
            y += ROW_H
        y += SECTION_GAP
    bottom = y - SECTION_GAP
    canvas = Canvas(
        width, bottom + (62 if footnote else 40), title=title, description=description
    )
    canvas.rect(0, 0, canvas.width, canvas.height, svg.SURFACE)
    canvas.text(PAD, TITLE_Y, title, size=15, fill=svg.INK, weight="600")
    canvas.text(PAD, SUBTITLE_Y, subtitle, size=11.5)
    whiskers = any(
        item.low is not None
        for _, rows in sections
        for row in rows
        for item in row.marks.values()
    )
    _legend(canvas, width - PAD, TITLE_Y - 4, legend, whiskers)
    stripe = False
    for row, heading, y, index in positions:
        if row is None:
            if index:
                canvas.line(PAD, y - 4, width - PAD, y - 4, svg.GRID)
            canvas.text(
                PAD, y + 17, heading.upper(), size=10, fill=svg.INK_MUTED, spacing="0.08em"
            )
            stripe = False
            continue
        if stripe:
            canvas.rect(PAD, y - ROW_H / 2, width - 2 * PAD, ROW_H, svg.STRIPE)
        stripe = not stripe
        canvas.text(
            label_right,
            y + label_size * 0.35,
            row.label,
            size=label_size,
            anchor="end",
            weight="600" if row.emphasis else None,
            fill=svg.INK if row.emphasis else svg.INK_SECONDARY,
        )
    count = max(3, int((panel_w - 2 * LABEL_ROOM) // 55))
    for index, panel in enumerate(panels):
        start = left + index * (panel_w + gap)
        canvas.text(start, HEADER + 14, panel.title, size=12.5, fill=svg.INK, weight="600")
        values = values_by_scale.get(panel.scale)
        if not values:
            continue
        ticks = svg.percent_ticks(min(values), max(values), count)
        scale = LinearScale(ticks[0], ticks[-1], start + LABEL_ROOM, start + panel_w - LABEL_ROOM)
        for tick in ticks:
            x = scale(tick)
            canvas.line(x, top, x, bottom, svg.GRID)
            canvas.text(
                x, bottom + 16, svg.percent_label(tick), size=11, fill=svg.INK_MUTED,
                anchor="middle",
            )
        canvas.line(scale(0), top, scale(0), bottom, svg.REFERENCE)
        for row, _, y, _ in positions:
            if row is None:
                continue
            item = row.marks.get(panel.key)
            if item is None or item.value is None:
                canvas.text(
                    scale(0) + 6, y + 4, "unavailable", size=10.5, fill=svg.INK_MUTED, italic=True
                )
                continue
            tooltip = f"{row.label}: {panel.title} {item.value:+.2f}%"
            if item.low is not None and item.high is not None:
                tooltip += f" (95% interval {item.low:+.2f}% to {item.high:+.2f}%)"
            _bar(canvas, scale, y, item, tooltip)
    if footnote:
        canvas.text(PAD, bottom + 44, footnote, size=10.5, fill=svg.INK_MUTED)
    return canvas.render()


# -- chart: runtime change by slice ----------------------------------------------


def slice_sections(summary: dict, marks) -> list[tuple[str, list[Row]]]:
    """Overall, then one section per slice dimension that has more than one value.

    ``marks(row)`` turns a slice row (or ``None`` for the overall row) into the
    panel marks of that chart row.
    """
    sections = [("Overall", [Row("All inputs", marks(None), emphasis=True)])]
    for dimension, heading, label in DIMENSIONS:
        rows = summary.get("slices", {}).get(dimension, [])
        # A dimension with a single value (one target, one level) repeats the overall row.
        if len(rows) > 1:
            sections.append((heading, [Row(label(row["value"]), marks(row)) for row in rows]))
    return sections


def _revision(summary: dict, arm: str) -> str:
    revision = ((summary.get("source") or {}).get("revisions") or {}).get(arm) or {}
    return (revision.get("git_revision") or summary["builds"][arm])[:9]


def slice_runtime(summary: dict) -> str | None:
    """Percent change of transpile time (CPU and wall) for the benchmark and every slice."""

    def marks(row):
        if row is None:
            return {
                "cpu": mark(summary["headline"]["cpu"], summary["ci95"]["cpu"]),
                "wall": mark(summary["headline"]["wall"], summary["ci95"]["wall"]),
            }
        return {
            "cpu": mark(row["ratio_cpu"], row["ci95_cpu"]),
            "wall": mark(row["ratio_wall"], row["ci95_wall"]),
        }

    counts = summary["counts"]
    subtitle = SUBTITLE
    if summary["state"] != "ok":
        subtitle = (
            f"{'Reduced design' if summary['state'] == 'reduced' else 'Partial'}: "
            f"{counts['cases_measured']} of {counts['cases']} cases; "
            f"{SUBTITLE[0].lower()}{SUBTITLE[1:]}"
        )
    footnote = (
        f"evolve {_revision(summary, 'evolve')} against baseline {_revision(summary, 'baseline')}"
        f" · {counts['blocks_valid']:,} ABBA blocks on {len(summary['hosts'])} "
        f"host{'s' if len(summary['hosts']) != 1 else ''}"
        f" · whiskers: 95% bootstrap interval"
    )
    return paired_chart(
        title="Runtime change by slice",
        subtitle=subtitle,
        description="Bars of the percent change in transpile CPU time and wall time against "
        "baseline for the whole benchmark and for each optimization level, target class, "
        "width band and family, with 95% intervals.",
        sections=slice_sections(summary, marks),
        panels=[Panel("cpu", "CPU · process CPU time"), Panel("wall", "Wall · elapsed time")],
        footnote=footnote,
    )


def build_charts(summary: dict) -> dict[str, str]:
    """Every timing chart the summary supports, by file stem."""
    charts = {"slice_change": slice_runtime(summary)}
    return {name: markup for name, markup in charts.items() if markup}


# -- files ------------------------------------------------------------------------


def _atomic_write(path: Path, data: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def write_charts(folder: Path, charts: dict[str, str]) -> tuple[dict[str, Path], str | None]:
    """Write each chart as SVG and, when the rasterizer is available, as PNG.

    Returns the file to embed for each chart (the PNG when there is one) and a
    note when PNG rendering was not possible.
    """
    from benchpress_compare.report.raster import RasterUnavailable, render_png

    folder.mkdir(parents=True, exist_ok=True)
    embedded, note = {}, None
    for name, markup in charts.items():
        vector = folder / f"{name}.svg"
        _atomic_write(vector, markup.encode())
        embedded[name] = vector
        try:
            image = render_png(markup)
        except RasterUnavailable as exc:
            note = str(exc)
            continue
        _atomic_write(folder / f"{name}.png", image)
        embedded[name] = folder / f"{name}.png"
    return embedded, note


__all__ = [
    "Mark",
    "Row",
    "Panel",
    "mark",
    "percent",
    "paired_chart",
    "slice_sections",
    "slice_runtime",
    "build_charts",
    "write_charts",
]
