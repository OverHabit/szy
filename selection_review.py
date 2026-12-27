"""Offline validation runner. Outputs are ignored by Git."""

from pathlib import Path

import numpy as np
import pandas as pd

from market_data import read_selection_files
from quant_core import SELECTION_NAMES, run_selection


def reconcile(r, prices):
    """Rebuild an independent cash ledger solely from executed dollar trades."""
    original = prices.pivot(index="date", columns="symbol", values="close").sort_index()
    original.index = pd.to_datetime(original.index)
    close = original.ffill(limit=1)
    if "event" in prices:
        flags = prices.pivot(index="date", columns="symbol", values="event")
        flags.index = pd.to_datetime(flags.index)
        close = close.mask(flags.eq("suspend"), original.ffill())
    pnl = {}
    for name in r.nav.columns.drop("基准"):
        df = r.trades[r.trades.portfolio == name].copy()
        if df.empty:
            np.testing.assert_allclose(r.nav[name], 1)
            continue
        df["qty"] = df.amount / df.price
        df["outlay"] = df.amount + df.fee
        if not r.events.empty:
            paid_out = r.events[
                (r.events.portfolio == name) & (r.events.action == "现金清偿")
            ].copy()
            if not paid_out.empty:
                paid_out["outlay"] = -paid_out.cash
                cols = ["date", "symbol", "qty", "outlay"]
                df = pd.concat([df[cols], paid_out[cols]], ignore_index=True)

        def flow(field, trades=df):
            return (
                trades.pivot(index="date", columns="symbol", values=field)
                .reindex(r.nav.index)
                .fillna(0)
                .cumsum()
            )

        qty, paid = flow("qty"), flow("outlay")
        value = qty * close.reindex_like(qty)
        gain = value.fillna(0) - paid
        np.testing.assert_allclose(1 + gain.sum(axis=1), r.nav[name], atol=1e-8, rtol=0)
        pnl[name] = gain.iloc[-1]
    return pd.DataFrame(pnl)


def main():
    root = Path(__file__).resolve().parent
    folder = root / ".data/selection"
    out = root / "outputs/selection"
    out.mkdir(exist_ok=True, parents=True)
    p, f = read_selection_files(folder / "prices.csv", folder / "reports.csv")
    r = run_selection(p, f)
    for k, frame in vars(r).items():
        frame.to_csv(
            out / (k + ".csv"),
            encoding="utf-8-sig",
            index=k in ("metrics", "annual", "nav"),
        )
    pnl = reconcile(r, p)
    pnl.to_csv(out / "pnl.csv", encoding="utf-8-sig")
    print(r.metrics.round(5), r.gaps, flush=True)
    summary = {"base": r.metrics}
    for label, kwargs in [
        ("30bp", {"fee_bps": 30}),
        ("top15", {"count": 15}),
        ("top5", {"count": 5}),
        ("first", {"end": "2021-07-30"}),
        ("second", {"start": "2021-07-01"}),
    ]:
        q = run_selection(p, f, **kwargs)
        reconcile(q, p)
        summary[label] = q.metrics
    for name in SELECTION_NAMES[:2]:
        # Diagnostic only. The symbol to omit is identified in hindsight.
        symbol = pnl[name].idxmax()
        if "without_" + symbol in summary:
            continue
        subset = p[p.symbol != symbol]
        q = run_selection(subset, f)
        reconcile(q, subset)
        summary["without_" + symbol] = q.metrics
    all_metrics = pd.concat(summary, names=["case", "strategy"])
    all_metrics.to_csv(out / "checks.csv", encoding="utf-8-sig")
    print(all_metrics.unstack()[["年化收益"]].round(5).to_string())
    print("All daily valuations reconcile.")


if __name__ == "__main__":
    main()
