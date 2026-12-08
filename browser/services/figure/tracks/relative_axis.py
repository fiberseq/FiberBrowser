"""The metaprofiles' relative x-axis band (windowQuant/relativeAxisBand.ts + RelativeAxisRow.tsx).

A metaprofile row whose x-axis is relative (``frontend.windowQuant.axis``: ``mode="relative"``, ``ruler`` not False)
draws a normal x-axis under its plot: a hairline baseline on the plot's bottom edge, short ticks down, 9px labels
under them, in a band of ``rulerHeight`` px (default 20). The row grows by the band; the plot keeps its height, so
nothing of the axis is drawn over the curves. Not on a meta-locus contig (its ruler is already relative), and not
when the anchor does not resolve here (no gene in view for a TSS anchor, say), as in the browser.
"""
from __future__ import annotations

import math
from typing import Optional

ROW_H = 20
ROW_MIN, ROW_MAX = 14, 48
TICK_PX = 90
EDGE_PX = 30
ANCHORS = ("tss", "gene-end", "centre", "position", "site")


def normalize_frame(raw) -> dict:
    """normalizeAxisFrame (axisFrame.ts), snake_case accepted: mode, anchor, gene, position, ruler, rulerHeight."""
    r = dict(raw) if isinstance(raw, dict) else {}
    if "ruler_height" in r and "rulerHeight" not in r:
        r["rulerHeight"] = r.pop("ruler_height")
    out = {
        "mode": "relative" if r.get("mode") == "relative" else "genome",
        "anchor": r.get("anchor") if r.get("anchor") in ANCHORS else "tss",
        "gene": r.get("gene") if isinstance(r.get("gene"), str) and r.get("gene") else None,
        "position": int(round(r["position"])) if isinstance(r.get("position"), (int, float)) and not isinstance(r.get("position"), bool)
        and math.isfinite(r["position"]) else None,
    }
    if r.get("ruler") is False:
        out["ruler"] = False
    h = r.get("rulerHeight")
    if isinstance(h, (int, float)) and not isinstance(h, bool) and math.isfinite(h):
        h = int(round(max(ROW_MIN, min(ROW_MAX, h))))
        if h != ROW_H:
            out["rulerHeight"] = h
    return out


def validate_option(raw) -> dict:
    """The figure option ``metaprofile_axis`` (a dict, checked): the frame keys it sets."""
    if not isinstance(raw, dict):
        raise ValueError("metaprofile_axis must be an object: {mode, anchor, gene, position, ruler, ruler_height}")
    known = {"mode", "anchor", "gene", "position", "ruler", "ruler_height", "rulerHeight"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ValueError(f"metaprofile_axis: unknown key(s) {', '.join(unknown)}; known: {', '.join(sorted(known))}")
    if raw.get("mode") is not None and raw["mode"] not in ("genome", "relative"):
        raise ValueError("metaprofile_axis mode must be 'genome' or 'relative'")
    if raw.get("anchor") is not None and raw["anchor"] not in ANCHORS:
        raise ValueError(f"metaprofile_axis anchor must be one of {', '.join(ANCHORS)}")
    if raw.get("anchor") == "position" and raw.get("position") is None:
        raise ValueError("metaprofile_axis: anchor 'position' needs a position (bp)")
    out = {("rulerHeight" if k == "ruler_height" else k): v for k, v in raw.items()}
    return out


def apply_option(fe: dict, option: Optional[dict]) -> None:
    """A figure's ``metaprofile_axis`` over the view's own axis (fe.windowQuant.axis)."""
    if not option:
        return
    wq = dict(fe.get("windowQuant") or {})
    wq["axis"] = normalize_frame({**(wq.get("axis") or {}), **option})
    fe["windowQuant"] = wq


def _tss(g: dict) -> int:
    return int(g["end"]) - 1 if g.get("strand") == "-" else int(g["start"])


def _gene_end(g: dict) -> int:
    return int(g["start"]) if g.get("strand") == "-" else int(g["end"]) - 1


def resolve_anchor(frame: dict, chrom: str, start: int, end: int, genes: list) -> Optional[dict]:
    """resolveAnchor (axisFrame.ts) off a meta-locus: {pos, strand, name} or None."""
    anchor = frame.get("anchor")
    if anchor == "centre":
        return {"pos": int(math.floor((start + end) / 2 + 0.5)), "strand": "+", "name": "view centre"}
    if anchor == "position":
        if frame.get("position") is None:
            return None
        return {"pos": int(frame["position"]), "strand": "+", "name": f"position {int(frame['position']):,}"}
    if anchor == "site":
        return None
    from utils.chrom import same_chrom
    c = (start + end) / 2
    on = [g for g in genes if isinstance(g, dict) and (not g.get("chrom") or same_chrom(g["chrom"], chrom))]
    in_view = sorted([g for g in on if g.get("end", 0) > start and g.get("start", 0) < end],
                     key=lambda g: (abs(_tss(g) - c), str(g.get("id", ""))))
    g = next((x for x in on if x.get("id") == frame.get("gene")), None) if frame.get("gene") else (in_view[0] if in_view else None)
    if not g:
        return None
    word = "TSS" if anchor == "tss" else "gene end"
    return {"pos": _tss(g) if anchor == "tss" else _gene_end(g), "strand": "-" if g.get("strand") == "-" else "+",
            "name": f"{word} of {g.get('name') or g.get('id')}"}


def frame_of(fe: dict) -> dict:
    return normalize_frame((fe.get("windowQuant") or {}).get("axis"))


# Gene anchors are looked up over the view padded by this many view widths on each side: the browser's band reads the
# main view's gene prefetch (1.5 views each side, useBrowserDataFetch) or, for a panel at its own locus, the same padded
# range (useMetaprofileAxisBand ANCHOR_GENE_PAD). A chosen gene just off screen anchors the band in both.
ANCHOR_GENE_PAD = 1.5


def anchor_gene_range(start: int, end: int) -> tuple[int, int]:
    pad = int(math.floor(max(3, end - start) * ANCHOR_GENE_PAD + 0.5))
    return max(0, start - pad), end + pad


def _panel_genome(ctx) -> Optional[str]:
    """The panel's own reference (services/panel_genomes; None: the main one), as the browser's panel.genome."""
    try:
        from services.panel_genomes import dataset_genome
        return dataset_genome(ctx.state, getattr(ctx.panel, "dataset_id", None))
    except Exception:
        return None


def anchor_genes(ctx) -> list[dict]:
    """Genes over the padded anchor range (not only those in view), from the panel's own reference's annotation."""
    lo, hi = anchor_gene_range(int(ctx.start), int(ctx.end))
    genome = _panel_genome(ctx)

    def load():
        from services.read_auxiliary_endpoint import get_genes_payload
        from services.panel_genomes import genome_view
        try:
            payload = get_genes_payload(genome_view(ctx.state, genome), chrom=ctx.chrom, start=lo, end=hi)
        except Exception:
            return []
        return [g for g in ((payload.get("content") or {}).get("genes") or []) if g.get("end", 0) > lo and g.get("start", 0) < hi]

    return ctx.data.get(("anchor_genes", genome or "", ctx.chrom, lo, hi), load)


def band(ctx) -> Optional[tuple[dict, int]]:
    """(anchor, band height) for a metaprofile row in this panel's view, or None (no band)."""
    frame = frame_of(ctx.fe)
    if frame["mode"] != "relative" or frame.get("ruler") is False or str(ctx.chrom).startswith("meta:"):
        return None
    genes: list = []
    if frame["anchor"] in ("tss", "gene-end"):
        genes = anchor_genes(ctx)
    a = resolve_anchor(frame, ctx.chrom, ctx.start, ctx.end, genes)
    return (a, int(frame.get("rulerHeight", ROW_H))) if a else None


# --- ticks (utils/niceTicks.ts, axisFrame.ts axisTicks / tickLabel) ---------------------------------------------

def nice_step(raw: float) -> float:
    if not (raw > 0) or not math.isfinite(raw):
        return 1.0
    p = 10 ** math.floor(math.log10(raw))
    f = raw / p
    return (1 if f <= 1 else 2 if f <= 2 else 5 if f <= 5 else 10) * p


def _prec12(v: float) -> float:
    return float(f"{v:.12g}")


def nice_major(lo: float, hi: float, length_px: float, target_px: float) -> list[float]:
    if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo or not length_px > 0:
        return [lo] if math.isfinite(lo) else []
    step = nice_step((hi - lo) * target_px / length_px * 0.75)
    while step > hi - lo and step > 1e-12:
        step = step / 2 if nice_step(step / 2.5) == step else nice_step(step / 2.5)
    eps = step * 1e-9
    out, v = [], math.ceil((lo - eps) / step) * step
    while v <= hi + eps:
        out.append(0.0 if abs(v) < eps else _prec12(v))
        v += step
    return out


def tick_label(v: float) -> str:
    if abs(v) >= 1000:
        s = f"{int(math.floor(v + 0.5)):,}" if v >= 0 else f"-{int(math.floor(-v + 0.5)):,}"
    else:
        x = _prec12(v)
        s = str(int(x)) if x == int(x) else repr(x)
    return f"+{s}" if v > 0 else s


def ticks(start: int, end: int, reversed_: bool, anchor: dict, width: float, gutter: float) -> list[dict]:
    """relativeAxisTicks: [{x, label, zero}] in the band (the plot starts at `gutter`)."""
    plot_w = max(1.0, width - gutter)
    label = f"bp from the {anchor['name']}"
    label_right = gutter + 4 + len(label) * 4.6 + 8
    rel = (lambda g: anchor["pos"] - g) if anchor["strand"] == "-" else (lambda g: g - anchor["pos"])
    back = (lambda r: anchor["pos"] - r) if anchor["strand"] == "-" else (lambda r: anchor["pos"] + r)
    r0, r1 = rel(start), rel(end)
    out = []
    for r in nice_major(min(r0, r1), max(r0, r1), plot_w, TICK_PX):
        t = (back(r) - start) / max(1, end - start)
        t = 1 - t if reversed_ else t
        x = gutter + t * plot_w
        lab = tick_label(r)
        if x < gutter + EDGE_PX or x > width - EDGE_PX or x - len(lab) * 2.6 < label_right:
            continue
        out.append({"x": x, "label": lab, "zero": r == 0, "t": t})
    return sorted(out, key=lambda d: d["t"])


def draw_band(surface, ctx, anchor: dict, top: float, height: float, gutter: float) -> None:
    """The band at `top` (the plot's bottom edge), as RelativeAxisRow draws it."""
    width = ctx.width
    surface.rect(0, top, width, height, fill="#fafafa")
    surface.line(gutter, top + 0.5, width, top + 0.5, "#cccccc", 1)
    for t in ticks(ctx.start, ctx.end, ctx.reversed, anchor, width, gutter):
        x = round(t["x"]) + 0.5
        surface.line(x, top, x, top + 5, "#666666" if t["zero"] else "#cccccc", 1)
        # Labels hang under the ticks (textBaseline top at +6, as the browser).
        surface.text(x, top + 6, t["label"], size=9, color="#333333" if t["zero"] else "#666666", anchor="middle",
                     baseline="top", weight="bold" if t["zero"] else "normal")
    surface.text(gutter + 4, top + 6, f"bp from the {anchor['name']}", size=9, color="#666666", baseline="top")
