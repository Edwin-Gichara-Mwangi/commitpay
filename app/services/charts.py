"""Small server-rendered SVG bar charts (no JavaScript library).

Colours come from CSS custom properties defined in app.css (validated reference palette: slot 1 blue,
slot 2 orange, with separate dark-mode steps). Each bar carries a <title> so hovering shows the exact value,
and every chart on the page is followed by its data table.
"""
from __future__ import annotations

from decimal import Decimal
from html import escape


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1
    import math
    mag = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * mag:
            return m * mag
    return 10 * mag


def _fmt(v: float) -> str:
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M".replace(".0M", "M")
    if v >= 1_000:
        return f"{v / 1_000:.0f}k"
    return f"{v:.0f}"


def bars(categories: list[str], series: list[tuple[str, list]], *, title: str, unit: str = "KES",
         height: int = 240) -> str:
    """Grouped vertical bars. series = [(name, values), ...] (1 or 2 series)."""
    width, left, bottom, top = 720, 52, 28, 12
    plot_w, plot_h = width - left - 8, height - bottom - top
    vmax = _nice_max(max([float(v or 0) for _, vals in series for v in vals] + [0]))
    n, k = len(categories), len(series)
    group = plot_w / max(n, 1)
    bw = min(28.0, (group - 10) / k)
    out = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}" '
           f'preserveAspectRatio="xMidYMid meet">']
    for i in range(5):  # recessive grid
        y = top + plot_h - plot_h * i / 4
        out.append(f'<line x1="{left}" x2="{width - 8}" y1="{y:.1f}" y2="{y:.1f}" class="grid"/>')
        out.append(f'<text x="{left - 6}" y="{y + 4:.1f}" class="tick" text-anchor="end">{_fmt(vmax * i / 4)}</text>')
    for ci, cat in enumerate(categories):
        gx = left + group * ci + (group - bw * k - 2 * (k - 1)) / 2
        for si, (name, vals) in enumerate(series):
            v = float(vals[ci] or 0)
            h = plot_h * v / vmax
            x = gx + si * (bw + 2)
            y = top + plot_h - h
            r = min(4.0, bw / 2, h / 2) if h > 0 else 0
            out.append(f'<g class="bar s{si + 1}"><title>{escape(cat)} · {escape(name)}: {unit} {v:,.0f}</title>'
                       f'<rect x="{x - 2:.1f}" y="{top}" width="{bw + 4:.1f}" height="{plot_h}" class="hit"/>'
                       + (f'<path d="M{x:.1f},{top + plot_h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} '
                          f'H{x + bw - r:.1f} Q{x + bw:.1f},{y:.1f} {x + bw:.1f},{y + r:.1f} V{top + plot_h:.1f} Z"/>'
                          if h > 0 else "") + '</g>')
        out.append(f'<text x="{left + group * ci + group / 2:.1f}" y="{height - 8}" class="tick" '
                   f'text-anchor="middle">{escape(cat)}</text>')
    out.append(f'<line x1="{left}" x2="{width - 8}" y1="{top + plot_h}" y2="{top + plot_h}" class="axis"/></svg>')
    legend = ""
    if k > 1:
        legend = '<div class="legend">' + "".join(
            f'<span><i class="sw s{i + 1}"></i>{escape(name)}</span>' for i, (name, _) in enumerate(series)) + "</div>"
    return f'<figure class="chartbox"><figcaption>{escape(title)}</figcaption>{legend}{"".join(out)}</figure>'
