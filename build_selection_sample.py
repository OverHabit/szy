"""Rebuild the optional offline research sample. No credentials required."""

import json
import time
from pathlib import Path

import pandas as pd
import requests

from market_data import read_selection_files

BASE = Path(__file__).resolve().parent
CACHE = BASE / ".cache/p0"
SAMPLE = BASE / ".data/selection"
REV = "59d8ab06016f4eb5f2984860bccbc168711dd10d"
HF = "https://huggingface.co/datasets/tchoai/sec-financials/resolve/" + REV + "/"
END = "2026-08-14"
TAGS = {
    "Assets": "assets",
    "Liabilities": "liabilities",
    "NetIncomeLoss": "profit",
    "ProfitLoss": "inclusive_profit",
    "StockholdersEquity": "parent_equity",
    "NetCashProvidedByUsedInOperatingActivities": "cashflow",
    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest": "equity_total",
}


def download(url, name):
    p = CACHE / name
    if p.is_file():
        return p
    time.sleep(0.25)
    response = requests.get(url, timeout=40, headers={"User-Agent": "SZY-research/1.0"})
    response.raise_for_status()
    if name.endswith(".parquet"):
        assert response.content.startswith(b"PAR1")
    else:
        if not response.json()["chart"]["result"]:
            raise ValueError("Missing quotes: " + name)
    p.write_bytes(response.content)
    return p


def statements(paths, companies):
    cols = [
        "cik",
        "accession_number",
        "form",
        "period_start",
        "period_end",
        "filed_at",
        "concept",
        "unit",
        "value_text",
        "dimensions_json",
    ]
    batches = []
    for path in paths:
        x = pd.read_parquet(path, columns=cols)
        x = x[
            (x.form == "10-K")
            & (x.unit == "USD")
            & x.dimensions_json.eq("{}")
            & x.concept.isin(["us-gaap:" + tag for tag in TAGS])
        ].copy()
        x["item"] = x.concept.str.split(":").str[-1].map(TAGS)
        x["value"] = pd.to_numeric(x.value_text)
        batches.append(x)
    df = pd.concat(batches, ignore_index=True)
    for key in ("period_start", "period_end", "filed_at"):
        df[key] = pd.to_datetime(df[key])
    # Never merge comparative prior-year figures into a previous filing.
    latest = df.groupby("accession_number").period_end.transform("max")
    days = (df.period_end - df.period_start).dt.days
    flow = df.item.isin(["profit", "cashflow", "inclusive_profit"])
    df = df[
        (df.period_end == latest)
        & (df.filed_at <= END)
        & ((flow & days.between(350, 380)) | (~flow & days.isna()))
    ]
    keys = ["cik", "filed_at", "period_end", "accession_number", "item"]
    if df.groupby(keys).value.nunique().max() > 1:
        raise ValueError("Conflicting SEC facts")
    wide = df.drop_duplicates(keys).set_index(keys).value.unstack().reset_index()
    wide["symbol"] = wide.cik.map(companies.set_index("cik").ticker)
    wide["profit"] = wide.inclusive_profit.fillna(wide.profit)
    wide["liability_basis"] = "reported"
    wide.loc[wide.liabilities.isna(), "liability_basis"] = "assets_less_total_equity"
    wide.loc[wide.liabilities.isna() & wide.equity_total.isna(), "liability_basis"] = (
        "assets_less_parent_equity"
    )
    wide["liabilities"] = wide.liabilities.fillna(
        wide.assets - wide.equity_total.fillna(wide.parent_equity)
    )
    return wide[wide.symbol.notna()][
        [
            "symbol",
            "period_end",
            "filed_at",
            "assets",
            "profit",
            "cashflow",
            "liabilities",
            "accession_number",
            "liability_basis",
        ]
    ]


def prices(symbol):
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + symbol
        + "?period1=1388534400&period2=1798156800&interval=1d&events=div%2Csplits"
    )
    r = json.loads(download(url, symbol + ".json").read_bytes())["chart"]["result"][0]
    if r["meta"]["symbol"] != symbol or r["meta"]["currency"] != "USD":
        raise ValueError("Unexpected instrument: " + symbol)
    q = pd.DataFrame(r["indicators"]["quote"][0])
    q["adj"] = r["indicators"]["adjclose"][0]["adjclose"]
    q["date"] = pd.to_datetime(r["timestamp"], unit="s", utc=True).strftime("%Y-%m-%d")
    q = q[(q.date <= END) & (q.volume > 0)].copy()
    q["open"] *= q.adj / q.close
    q["close"] = q.adj
    q["symbol"] = symbol
    return q[["date", "symbol", "open", "close"]]


def build():
    CACHE.mkdir(exist_ok=True, parents=True)
    companies = pd.read_parquet(
        download(HF + "data/companies/part-000.parquet", "companies.parquet")
    )
    companies = companies[~companies.sic.astype(int).between(6000, 6799)].copy()
    companies["sector"] = companies.sic.astype(str).str[:2]
    if not (CACHE / "paths.txt").exists():
        resp = requests.get(
            "https://huggingface.co/api/datasets/tchoai/sec-financials/revision/" + REV,
            timeout=30,
        )
        resp.raise_for_status()
        paths = [
            x["rfilename"]
            for x in resp.json()["siblings"]
            if x["rfilename"].startswith("data/facts/year=")
            and x["rfilename"] >= "data/facts/year=2014"
        ]
        if len(paths) != 152:
            raise ValueError("Check financial snapshot")
        (CACHE / "paths.txt").write_text("\n".join(paths), encoding="utf-8")
    paths = (CACHE / "paths.txt").read_text(encoding="utf-8").splitlines()
    reports = statements([download(HF + s, Path(s).name) for s in paths], companies)
    data = pd.concat([prices(t) for t in ["SPY", *companies.ticker]], ignore_index=True)
    data["sector"] = data.symbol.map(companies.set_index("ticker").sector).fillna(
        "index"
    )
    print("No prices:", sorted(set(companies.ticker) - set(data.symbol)))
    reports = reports[reports.symbol.isin(data.symbol)]
    print(data.groupby("symbol").size().describe(), reports.count())
    print("lacking", sorted(set(data.symbol) - set(reports.dropna().symbol)))
    for t, g in data.groupby("symbol"):
        ref = data.loc[(data.symbol == "SPY") & (data.date >= g.date.min()), "date"]
        missing = set(ref) - set(g.date)
        if missing:
            print(t, len(missing), sorted(missing)[:5])
    SAMPLE.mkdir(exist_ok=True, parents=True)
    data.to_csv(SAMPLE / "prices.csv", index=False, float_format="%.9f")
    reports.to_csv(SAMPLE / "reports.csv", index=False)
    read_selection_files(SAMPLE / "prices.csv", SAMPLE / "reports.csv")


if __name__ == "__main__":
    build()
