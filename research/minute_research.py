"""Laboratoř minutových „specialistů“.

Data: 1minutové svíčky BTC, ETH, SOL (Binance spot, veřejná data) 2025-01 až 2026-11.
Ladění: 2025, test: 2026 (data, která strategie při ladění neviděla).
Každý obchod: vstup na otevírací ceně další minuty, výstup na take-profitu / stop-lossu (kontrola na minutovém
max/min; když by v jedné minutě padlo obojí, počítá se horší varianta = stop-loss) nebo po časovém limitu.

Poplatky (za nákup i za prodej, + skluz 0,02 %):
  Alpaca 0,25 %  |  Binance spot 0,10 %  |  Binance nejlevněji (limitní příkazy, VIP) 0,02 %

Spuštění: python research/minute_research.py   ->  results/research.md, results/research.json
"""
import io
import itertools
import json
import os
import urllib.request
import zipfile

import numpy as np
import pandas as pd

COINS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
MONTHS = pd.period_range("2025-01", "2026-11", freq="M")
TRAIN_END = pd.Timestamp("2026-01-01")
FEES = {"Alpaca 0,25 %": 0.0025, "Binance 0,10 %": 0.0010, "Binance VIP 0,02 %": 0.0002}
SLIP = 0.0002
CACHE = "data_cache"


# ---------------- data ----------------
def load(coin):
    os.makedirs(CACHE, exist_ok=True)
    path = f"{CACHE}/{coin}-1m.parquet"
    if os.path.exists(path):
        return pd.read_parquet(path)
    parts = []
    for m in MONTHS:
        url = f"https://data.binance.vision/data/spot/monthly/klines/{coin}/1m/{coin}-1m-{m}.zip"
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                z = zipfile.ZipFile(io.BytesIO(r.read()))
                df = pd.read_csv(z.open(z.namelist()[0]), header=None, usecols=range(6))
        except Exception as e:
            print("chybí", url, e)
            continue
        df.columns = ["t", "o", "h", "l", "c", "v"]
        t = df["t"].astype("int64")
        unit = "us" if t.iloc[0] > 1e14 else "ms"          # od 2025 Binance používá mikrosekundy
        df.index = pd.to_datetime(t, unit=unit)
        parts.append(df[["o", "h", "l", "c", "v"]].astype("float64"))
        print(coin, m, len(df))
    d = pd.concat(parts).sort_index()
    d = d[~d.index.duplicated()]
    d.to_parquet(path)
    return d


# ---------------- simulace obchodů ----------------
def simulate(d, entries, tp, sl, max_hold):
    """Vrátí hrubé výnosy obchodů (bez poplatků) a časy vstupů. Obchody se nepřekrývají."""
    o, h, l, c = d["o"].values, d["h"].values, d["l"].values, d["c"].values
    idx = np.flatnonzero(entries[:-1]) + 1            # vstup na další minutě
    n, out_r, out_t, busy_until = len(c), [], [], -1
    for i in idx:
        if i <= busy_until or i >= n:
            continue
        px = o[i]
        j_end = min(i + max_hold, n - 1)
        hh, ll = h[i:j_end + 1], l[i:j_end + 1]
        hit_sl = np.flatnonzero(ll <= px * (1 - sl))
        hit_tp = np.flatnonzero(hh >= px * (1 + tp))
        k_sl = hit_sl[0] if len(hit_sl) else 10 ** 9
        k_tp = hit_tp[0] if len(hit_tp) else 10 ** 9
        if k_sl <= k_tp and k_sl < 10 ** 9:
            r, k = -sl, k_sl
        elif k_tp < 10 ** 9:
            r, k = tp, k_tp
        else:
            k = j_end - i
            r = c[j_end] / px - 1
        out_r.append(r)
        out_t.append(i)
        busy_until = i + k
    return np.array(out_r), np.array(out_t, dtype=int)


def score(d, r, t, fee):
    """Složený výsledek s poplatkem; rozdělení ladění / test."""
    net = (1 + r) * (1 - fee - SLIP) ** 2 - 1
    times = d.index.values[t] if len(t) else np.array([], dtype="datetime64[ns]")
    res = {}
    for name, mask in (("trenink", times < np.datetime64(TRAIN_END)), ("test", times >= np.datetime64(TRAIN_END))):
        x = net[mask]
        res[name] = {"obchodu": int(len(x)),
                     "zisk_pct": round(float((np.prod(1 + x) - 1) * 100), 1) if len(x) else 0.0,
                     "ziskovych_pct": round(float((x > 0).mean() * 100), 0) if len(x) else 0.0,
                     "prumer_na_obchod_pct": round(float(x.mean() * 100), 3) if len(x) else 0.0}
    return res


# ---------------- specialisté (každý vrací bool pole "vstup") ----------------
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    dd = s.diff()
    g = dd.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    q = (-dd.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + g / q)


def sp_ema_cross(d, fast, slow):
    f, s = ema(d["c"], fast), ema(d["c"], slow)
    return ((f > s) & (f.shift() <= s.shift()) & (rsi(d["c"], 7) < 70)).values


def sp_dip(d, drop, window):
    return (d["c"] / d["c"].rolling(window).max() - 1 <= -drop).values


def sp_dip_trend(d, drop, window):
    trend = d["c"] > ema(d["c"], 60 * 24)                      # cena nad ~denním průměrem
    return ((d["c"] / d["c"].rolling(window).max() - 1 <= -drop) & trend).values


def sp_breakout(d, window, vol_mult):
    hi = d["h"].rolling(window).max().shift()
    vol = d["v"] > d["v"].rolling(window).mean().shift() * vol_mult
    return ((d["c"] > hi) & vol).values


def sp_bollinger(d, n, k):
    m, sd = d["c"].rolling(n).mean(), d["c"].rolling(n).std()
    return ((d["c"] < m - k * sd) & (rsi(d["c"], 14) < 25)).values


def sp_breakout_us(d, window, vol_mult):
    hours = d.index.hour + d.index.minute / 60
    us = (hours >= 13.5) & (hours < 20)
    return sp_breakout(d, window, vol_mult) & us


SPECIALISTS = {
    "EMA křížení (dnešní minutový bot)": (sp_ema_cross, [dict(fast=9, slow=21), dict(fast=20, slow=60)]),
    "Nákup po prudkém pádu": (sp_dip, [dict(drop=dr, window=w) for dr in (0.01, 0.02, 0.03) for w in (15, 60)]),
    "Nákup po pádu jen v rostoucím trhu": (sp_dip_trend, [dict(drop=dr, window=w) for dr in (0.01, 0.02) for w in (15, 60)]),
    "Průraz nahoru s objemem": (sp_breakout, [dict(window=w, vol_mult=vm) for w in (60, 240) for vm in (2, 4)]),
    "Průraz jen v americké seanci": (sp_breakout_us, [dict(window=w, vol_mult=vm) for w in (60, 240) for vm in (2, 4)]),
    "Návrat k průměru (Bollinger + RSI)": (sp_bollinger, [dict(n=n, k=k) for n in (20, 60) for k in (2.5, 3.0)]),
}
EXITS = [dict(tp=tp, sl=sl, max_hold=mh) for tp, sl in ((0.004, 0.003), (0.008, 0.005), (0.015, 0.01), (0.03, 0.015)) for mh in (60, 240)]


def main():
    os.makedirs("results", exist_ok=True)
    rows = []
    for coin in COINS:
        d = load(coin)
        print(coin, "minut:", len(d))
        for name, (fn, grid) in SPECIALISTS.items():
            cands = []
            for p in grid:
                ent = fn(d, **p)
                for ex in EXITS:
                    r, t = simulate(d, ent, **ex)
                    cands.append((p, ex, r, t))
            for fee_name, fee in FEES.items():
                # vyber nejlepší nastavení podle LADĚNÍ (2025) pro daný poplatek, pak se podívej na TEST (2026)
                best = max(cands, key=lambda c: score(d, c[2], c[3], fee)["trenink"]["zisk_pct"])
                sc = score(d, best[2], best[3], fee)
                rows.append({"mena": coin.replace("USDT", ""), "specialista": name, "poplatek": fee_name,
                             "nastaveni": {**best[0], **best[1]}, **sc})
                print(f"{coin:8} {name:38} {fee_name:18} ladění {sc['trenink']['zisk_pct']:>8}% | TEST {sc['test']['zisk_pct']:>8}% "
                      f"({sc['test']['obchodu']} obch., ziskových {sc['test']['ziskovych_pct']} %)")
        bh = {k: round(float((d["c"][d.index >= TRAIN_END].iloc[-1] / d["c"][d.index >= TRAIN_END].iloc[0] - 1) * 100), 1)
              if k == "test" else round(float((d["c"][d.index < TRAIN_END].iloc[-1] / d["c"].iloc[0] - 1) * 100), 1)
              for k in ("trenink", "test")}
        rows.append({"mena": coin.replace("USDT", ""), "specialista": "Koupit a držet", "poplatek": "—",
                     "nastaveni": {}, "trenink": {"zisk_pct": bh["trenink"]}, "test": {"zisk_pct": bh["test"]}})
    json.dump(rows, open("results/research.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    md = ["# Minutoví specialisté – výsledky testu", "",
          "Ladění na roce 2025, **test na roce 2026** (leden–listopad). Zisk = celkový výsledek za období, obchody se skládají.", ""]
    for fee_name in FEES:
        md += [f"## Poplatek {fee_name} (za nákup i prodej)", "", "| Měna | Specialista | Test 2026 | Obchodů | Ziskových | Ladění 2025 |", "|---|---|---|---|---|---|"]
        for r in rows:
            if r["poplatek"] == fee_name:
                md.append(f"| {r['mena']} | {r['specialista']} | **{r['test']['zisk_pct']:+.1f} %** | {r['test']['obchodu']} | "
                          f"{r['test']['ziskovych_pct']:.0f} % | {r['trenink']['zisk_pct']:+.1f} % |")
        md.append("")
    md += ["## Koupit a držet (pro srovnání)", "", "| Měna | 2025 | 2026 |", "|---|---|---|"]
    md += [f"| {r['mena']} | {r['trenink']['zisk_pct']:+.1f} % | {r['test']['zisk_pct']:+.1f} % |" for r in rows if r["poplatek"] == "—"]
    open("results/research.md", "w", encoding="utf-8").write("\n".join(md) + "\n")


if __name__ == "__main__":
    main()
