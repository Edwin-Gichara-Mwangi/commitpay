"""AI performance metrics: accuracy, per-class precision/recall/F1 and a confusion matrix."""
from __future__ import annotations

from .ai import CATEGORIES, HIGH_STAKES


def evaluate(pairs: list[tuple[str, str]], labels: list[str] | None = None) -> dict:
    """pairs = [(true_label, predicted_label), ...]"""
    labels = labels or list(CATEGORIES)
    matrix = {t: {p: 0 for p in labels} for t in labels}
    for t, p in pairs:
        if t in matrix and p in matrix[t]:
            matrix[t][p] += 1
    n = sum(sum(r.values()) for r in matrix.values())
    correct = sum(matrix[c][c] for c in labels)
    per = {}
    for c in labels:
        tp = matrix[c][c]
        fp = sum(matrix[t][c] for t in labels if t != c)
        fn = sum(matrix[c][p] for p in labels if p != c)
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        per[c] = {"precision": round(prec, 3), "recall": round(rec, 3), "f1": round(f1, 3), "support": tp + fn}
    supported = [c for c in labels if per[c]["support"]]
    macro_f1 = sum(per[c]["f1"] for c in supported) / len(supported) if supported else 0.0
    return {"n": n, "accuracy": round(correct / n, 3) if n else 0.0, "macro_f1": round(macro_f1, 3),
            "per_class": per, "matrix": matrix, "labels": labels,
            "high_stakes": {c: per[c] for c in HIGH_STAKES}}
