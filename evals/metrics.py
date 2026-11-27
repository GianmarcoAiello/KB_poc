"""Pure metric functions for the Layer 1 fact-quality evals (no I/O, no LLM, no kb imports)."""

from __future__ import annotations

from itertools import combinations
from typing import Iterable, Sequence

LINK_CONFIRM_THRESHOLD_DEFAULT = 0.8  # the runner passes kb.config.LINK_CONFIRM_THRESHOLD explicitly


def normalise_capability(text: str | None, aliases: dict[str, Sequence[str]]) -> str | None:
    """Map the model's free-text capability to a canonical id by lowercase substring match.

    Returns None for no capability, the canonical id on exactly one match, and a marker string
    "ambiguous:<a>|<b>" (matches several ids) or "unmapped:<text>" (matches none). Markers never equal a
    canonical id, so they always count as a miss."""
    if text is None or not text.strip():
        return None
    low = text.lower()
    hits = sorted(cid for cid, subs in aliases.items() if any(s.lower() in low for s in subs))
    if len(hits) == 1:
        return hits[0]
    if hits:
        return "ambiguous:" + "|".join(hits)
    return f"unmapped:{text}"


def accuracy(flags: Iterable[bool]) -> float | None:
    flags = list(flags)
    return sum(flags) / len(flags) if flags else None


def capability_ok(got_norm: str | None, any_of: Sequence[str | None]) -> bool:
    return got_norm in set(any_of)


def is_false_positive(capability: str | None, kind: str) -> bool:
    """A signal was produced where the label says there is none."""
    return capability is not None or kind != "none"


def pairwise_precision_recall(pred: Sequence, gold: Sequence) -> tuple[float, float, set[int]]:
    """Pairwise P/R of 'same group'. `pred[i]`/`gold[i]` are group labels of item i.
    Returns (precision, recall, indices of items involved in at least one wrong pair).
    Vacuous cases (no predicted / no gold same-pairs) give 1.0."""
    tp = fp = fn = 0
    bad: set[int] = set()
    for i, j in combinations(range(len(pred)), 2):
        p, g = pred[i] == pred[j], gold[i] == gold[j]
        if p and g:
            tp += 1
        elif p:
            fp += 1
            bad.update((i, j))
        elif g:
            fn += 1
            bad.update((i, j))
    return (tp / (tp + fp) if tp + fp else 1.0, tp / (tp + fn) if tp + fn else 1.0, bad)


def link_metrics(preds: Sequence[str | None], golds: Sequence[str | None], confs: Sequence[float],
                 threshold: float = LINK_CONFIRM_THRESHOLD_DEFAULT) -> dict:
    """Epic-link scoring. `preds[i]` is the predicted epic key or None, `golds[i]` the labelled epic or None
    (None = no epic exists). A link is 'confirmed' when conf >= threshold, else 'pending'.

    * confirmed_precision: share of confirmed links whose epic is the labelled one (None if no confirmed link).
    * recall: positives (gold not None) linked to the right epic, at any confidence.
    * negative_wrong_links: negatives (gold None) that got any epic, confirmed or pending.
    * stranded_share: correct links sitting below the threshold, as a share of all correct links."""
    n_conf = n_conf_ok = n_all = n_all_ok = n_pos = n_pos_ok = neg_wrong = stranded = 0
    for p, g, c in zip(preds, golds, confs):
        if g is not None:
            n_pos += 1
            n_pos_ok += p == g
        elif p is not None:
            neg_wrong += 1
        if p is None:
            continue
        ok = p == g
        n_all += 1
        n_all_ok += ok
        if c >= threshold:
            n_conf += 1
            n_conf_ok += ok
        elif ok:
            stranded += 1
    correct = n_all_ok
    return {
        "confirmed_precision": n_conf_ok / n_conf if n_conf else None, "n_confirmed": n_conf,
        "precision_all": n_all_ok / n_all if n_all else None, "n_links": n_all,
        "recall": n_pos_ok / n_pos if n_pos else None, "n_positives": n_pos,
        "negative_wrong_links": neg_wrong, "n_negatives": len(golds) - n_pos,
        "stranded_share": stranded / correct if correct else None,
    }


def ece(confs: Sequence[float], correct: Sequence[bool], edges: Sequence[float] = (0.5, 0.8)) -> float | None:
    """Expected calibration error over 3 bins: [0,0.5), [0.5,0.8), [0.8,1.0] (edges are the interior cuts)."""
    n = len(confs)
    if not n:
        return None
    bins: list[list[tuple[float, bool]]] = [[] for _ in range(len(edges) + 1)]
    for c, ok in zip(confs, correct):
        bins[sum(c >= e for e in edges)].append((c, ok))
    total = 0.0
    for b in bins:
        if b:
            total += len(b) / n * abs(sum(ok for _, ok in b) / len(b) - sum(c for c, _ in b) / len(b))
    return total


def precision_by_band(confs: Sequence[float], correct: Sequence[bool], threshold: float) -> dict:
    hi = [ok for c, ok in zip(confs, correct) if c >= threshold]
    lo = [ok for c, ok in zip(confs, correct) if c < threshold]
    return {"confirmed_precision": accuracy(hi), "n_confirmed": len(hi),
            "pending_precision": accuracy(lo), "n_pending": len(lo)}
