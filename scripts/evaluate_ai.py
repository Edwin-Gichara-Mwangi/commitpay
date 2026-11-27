"""Measure the AI engine against a hand-labelled set of customer messages.

    python scripts/evaluate_ai.py data/labelled_messages.csv            # rule engine
    python scripts/evaluate_ai.py data/labelled_messages.csv --claude   # Claude (needs ANTHROPIC_API_KEY; costs money)

CSV columns: text,label[,is_client]. Labels: payment_commitment, already_paid, extension_request,
dispute, stop_request, unclear. Payment commitments and stop requests are reported separately because
errors there carry the greatest consequences. Replace the bundled synthetic set with real, anonymised
pilot messages labelled by two people before drawing conclusions.
"""
import argparse
import csv
import datetime as dt
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.ai import CATEGORIES, ClaudeEngine, Context, RuleEngine  # noqa: E402
from app.services.evaluation import evaluate  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--claude", action="store_true")
    ap.add_argument("--errors", action="store_true", help="print misclassified messages")
    a = ap.parse_args()
    engine = ClaudeEngine() if a.claude else RuleEngine()
    rows = list(csv.DictReader(open(a.csv, encoding="utf-8")))
    pairs, errs = [], []
    for r in rows:
        ctx = Context(today=dt.date.today(), is_client=r.get("is_client", "1") == "1", balance=Decimal(200000),
                      arrears=Decimal(20000), next_due_amount=Decimal(20000), next_due_date=dt.date.today())
        pred = engine.classify(r["text"], ctx).category
        pairs.append((r["label"], pred))
        if pred != r["label"]:
            errs.append((r["label"], pred, r["text"]))
    res = evaluate(pairs)
    print(f"engine: {engine.name}   messages: {res['n']}   accuracy: {res['accuracy']:.3f}   macro-F1: {res['macro_f1']:.3f}\n")
    print(f"{'category':22}{'precision':>10}{'recall':>9}{'f1':>8}{'n':>5}")
    for c in CATEGORIES:
        p = res["per_class"][c]
        star = " *" if c in res["high_stakes"] else ""
        print(f"{c + star:22}{p['precision']:>10.3f}{p['recall']:>9.3f}{p['f1']:>8.3f}{p['support']:>5}")
    print("\n* high-stakes categories\n\nconfusion matrix (rows = true label, columns = predicted)")
    short = [c[:8] for c in CATEGORIES]
    print(" " * 10 + "".join(f"{s:>10}" for s in short))
    for t in CATEGORIES:
        print(f"{t[:8]:10}" + "".join(f"{res['matrix'][t][p]:>10}" for p in CATEGORIES))
    if a.errors and errs:
        print("\nerrors:")
        for t, p, x in errs:
            print(f"  {t} -> {p}: {x}")


if __name__ == "__main__":
    main()
