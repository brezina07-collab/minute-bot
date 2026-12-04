"""Minutový bot (POKUS) – obchoduje Ethereum (ETH/USD) na DEMO účtu Alpaca, rozhoduje KAŽDOU MINUTU.

Je to experiment ve stylu botů z TikToku: rychlé vstupy a výstupy po malých ziscích.
Hlavní bot (repozitář trading-bot) obchoduje Bitcoin, tenhle jen Ethereum, takže si nepřekáží.

Pravidla:
  VSTUP:   rychlá EMA (9 min) překříží pomalou (21 min) nahoru a RSI(7) není přehřáté (< 70)
  VÝSTUP:  zisk +0,4 %  (take-profit)  NEBO  ztráta −0,3 %  (stop-loss)  NEBO  EMA překříží zpět dolů
  VELIKOST: pevně 10 000 $ na obchod (zbytek účtu patří hlavnímu botovi)
  POJISTKA: když minutový bot ztratí víc než 1 000 $ za den, do půlnoci UTC už nenakupuje.

Jeden běh na GitHubu trvá ~6 hodin (6× 54 minut) a pak se sám spustí znovu, takže jede pořád dokola.
"""
import argparse
import csv
import json
import os
import time
from datetime import datetime, timezone

import pandas as pd

SYMBOL = "ETH/USD"
POS_SYMBOL = "ETHUSD"
BUDGET = 10_000.0
TP, SL = 0.004, 0.003
FAST, SLOW, RSI_N, RSI_MAX = 9, 21, 7, 70
DAILY_LOSS_LIMIT = 1_000.0
STATE = "results/state.json"
JOURNAL = "results/journal.csv"
STATUS = "STATUS.md"


def rsi(s: pd.Series, n: int) -> pd.Series:
    d = s.diff()
    g = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    l = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + g / l)


def signal(close: pd.Series) -> dict:
    """Spočítá ukazatele z minutových svíček (jen uzavřené svíčky)."""
    f, s = close.ewm(span=FAST, adjust=False).mean(), close.ewm(span=SLOW, adjust=False).mean()
    r = rsi(close, RSI_N)
    return {"price": float(close.iloc[-1]), "cross_up": bool(f.iloc[-2] <= s.iloc[-2] and f.iloc[-1] > s.iloc[-1]),
            "trend_down": bool(f.iloc[-1] < s.iloc[-1]), "rsi": float(r.iloc[-1])}


def decide(sig: dict, pos: dict | None, blocked: bool) -> tuple[str, str]:
    """pos = {"entry": cena nákupu} nebo None. Vrací (akce, důvod)."""
    p = sig["price"]
    if pos:
        ch = p / pos["entry"] - 1
        if ch >= TP:
            return "SELL", f"Take-profit {ch * 100:+.2f} %"
        if ch <= -SL:
            return "SELL", f"Stop-loss {ch * 100:+.2f} %"
        if sig["trend_down"]:
            return "SELL", f"EMA se otočila dolů ({ch * 100:+.2f} %)"
        return "HOLD", f"Držím ({ch * 100:+.2f} %)"
    if blocked:
        return "WAIT", "Denní limit ztráty – dnes už nenakupuji"
    if sig["cross_up"] and sig["rsi"] < RSI_MAX:
        return "BUY", f"EMA {FAST} překřížila EMA {SLOW} nahoru, RSI {sig['rsi']:.0f}"
    return "WAIT", "Čekám na signál"


class Broker:
    def __init__(self):
        from alpaca.trading.client import TradingClient
        from alpaca.data.historical import CryptoHistoricalDataClient
        key, sec = os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY")
        if not key or not sec:
            raise SystemExit("Chybí ALPACA_API_KEY / ALPACA_SECRET_KEY.")
        self.c = TradingClient(key, sec, paper=True)            # NIKDY neměnit na False
        if "paper-api.alpaca.markets" not in self.c._base_url.value:
            raise SystemExit("Pojistka: není to demo účet. Končím.")
        self.data = CryptoHistoricalDataClient()

    def bars(self) -> pd.Series:
        from alpaca.data.requests import CryptoBarsRequest
        from alpaca.data.timeframe import TimeFrame
        start = pd.Timestamp.now("UTC") - pd.Timedelta(hours=3)
        df = self.data.get_crypto_bars(CryptoBarsRequest(symbol_or_symbols=SYMBOL, timeframe=TimeFrame.Minute, start=start)).df
        close = df.reset_index().set_index("timestamp")["close"]
        now_min = pd.Timestamp.now("UTC").floor("min")
        return close[close.index < now_min]                     # jen uzavřené minuty

    def qty(self) -> float:
        try:
            return float(self.c.get_open_position(POS_SYMBOL).qty)
        except Exception:
            return 0.0

    def buy(self, usd):
        from alpaca.trading.requests import MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce
        o = self.c.submit_order(MarketOrderRequest(symbol=SYMBOL, notional=round(usd, 2), side=OrderSide.BUY, time_in_force=TimeInForce.GTC))
        return self._fill(o.id)

    def sell_all(self):
        o = self.c.close_position(POS_SYMBOL)
        return self._fill(o.id)

    def _fill(self, oid, wait=20):
        for _ in range(wait):
            o = self.c.get_order_by_id(oid)
            if o.filled_avg_price:
                return float(o.filled_avg_price), float(o.filled_qty)
            time.sleep(1)
        return None, 0.0


def load_state():
    s = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    s.setdefault("pos", None)
    s.setdefault("day", None)
    s.setdefault("day_pl", 0.0)
    s.setdefault("total_pl", 0.0)
    s.setdefault("trades", 0)
    s.setdefault("wins", 0)
    return s


def recompute(s):
    """Spočítá výsledky znovu z deníku: zisk = prodej × cena × (1 − poplatek) − (nákup × cena)."""
    if not os.path.exists(JOURNAL):
        return s
    rows, trades, buy = list(csv.DictReader(open(JOURNAL, encoding="utf-8"))), [], None
    for r in rows:
        if r["akce"] == "BUY":
            buy = r
        elif r["akce"] == "SELL" and buy:
            pl = float(r["mnozstvi"]) * float(r["cena"]) * (1 - 0.0025) - float(buy["mnozstvi"]) * float(buy["cena"])
            trades.append((r["cas_utc"][:10], pl))
            buy = None
    today = datetime.now(timezone.utc).date().isoformat()
    s["trades"], s["wins"] = len(trades), sum(pl > 0 for _, pl in trades)
    s["total_pl"] = sum(pl for _, pl in trades)
    s["day_pl"] = sum(pl for d, pl in trades if d == today)
    s["day"] = today
    return s


def log(row):
    new = not os.path.exists(JOURNAL)
    with open(JOURNAL, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["cas_utc", "akce", "cena", "mnozstvi", "zisk_usd", "duvod"])
        w.writerow(row)


def write_status(s, last_price, last_action):
    rows = list(csv.DictReader(open(JOURNAL, encoding="utf-8"))) if os.path.exists(JOURNAL) else []
    wr = s["wins"] / s["trades"] * 100 if s["trades"] else 0
    lines = ["# Minutový bot – pokus (ETH, DEMO účet)", "",
             f"_Aktualizováno: {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC · rozhoduje každou minutu_", "",
             "| | |", "|---|---|",
             f"| Cena ETH | {last_price:,.2f} $ |",
             f"| Teď | {last_action} |",
             f"| Pozice | {'ANO, nakoupeno za ' + format(s['pos']['entry'], ',.2f') + ' $' if s['pos'] else 'ne'} |",
             f"| Uzavřených obchodů | {s['trades']} (ziskových {wr:.0f} %) |",
             f"| **Celkový výsledek** | **{s['total_pl']:+,.2f} $** (včetně poplatků) |",
             f"| Výsledek dnes | {s['day_pl']:+,.2f} $ |", "",
             "## Posledních 15 záznamů", "| Čas (UTC) | Akce | Cena | Zisk | Důvod |", "|---|---|---|---|---|"]
    buy = None
    for r in rows:                      # zisk vždy přepočítat z nákupu a prodeje (staré záznamy měly chybný odhad)
        if r["akce"] == "BUY":
            buy = r
        elif r["akce"] == "SELL" and buy:
            r["zisk_usd"] = f"{float(r['mnozstvi']) * float(r['cena']) * (1 - 0.0025) - float(buy['mnozstvi']) * float(buy['cena']):+.2f}"
            buy = None
    lines += [f"| {r['cas_utc'][5:16]} | {r['akce']} | {float(r['cena']):,.2f} | {r['zisk_usd']} | {r['duvod']} |" for r in rows[-15:][::-1]]
    lines += ["", "Zastavení: Actions → Minutový bot → ⋯ → Disable workflow + Cancel workflow u běžícího běhu."]
    open(STATUS, "w", encoding="utf-8").write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=int, default=55)
    a = ap.parse_args()
    os.makedirs("results", exist_ok=True)
    b, s = Broker(), recompute(load_state())
    end = time.time() + a.minutes * 60
    last_price, last_action = 0.0, "start"
    if s["pos"] and b.qty() <= 0:          # pozice zmizela (např. ruční prodej) -> srovnat stav
        s["pos"] = None
    while time.time() < end:
        today = datetime.now(timezone.utc).date().isoformat()
        if s["day"] != today:
            s["day"], s["day_pl"] = today, 0.0
        try:
            sig = signal(b.bars())
        except Exception as e:
            print("data nedostupná:", e)
            time.sleep(30)
            continue
        last_price = sig["price"]
        held = b.qty()
        if s["pos"] is None and held * sig["price"] > 50:        # nákup se vyplnil pozdě -> převzít pozici
            s["pos"] = {"entry": sig["price"], "qty": held, "cost": held * sig["price"]}
        elif s["pos"] and held <= 0:                              # pozice zmizela -> srovnat stav
            s["pos"] = None
        action, why = decide(sig, s["pos"], s["day_pl"] <= -DAILY_LOSS_LIMIT)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if action == "BUY":
            px, q = b.buy(BUDGET)
            if px:
                s["pos"] = {"entry": px, "qty": q, "cost": px * q}
                log([now, "BUY", px, q, "", why])
                print(now, "KOUPENO", q, "ETH za", px, "|", why)
        elif action == "SELL":
            px, q = b.sell_all()
            if px:
                pl = q * px * (1 - 0.0025) - s["pos"]["cost"]       # vč. poplatku Alpaky (u nákupu je už v menším množství)
                s["day_pl"] += pl
                s["total_pl"] += pl
                s["trades"] += 1
                s["wins"] += pl > 0
                s["pos"] = None
                log([now, "SELL", px, q, round(pl, 2), why])
                print(now, "PRODÁNO za", px, f"zisk {pl:+.2f} $ |", why)
        last_action = f"{action} – {why}"
        json.dump(s, open(STATE, "w", encoding="utf-8"), indent=1)
        time.sleep(max(1, 60 - datetime.now().second + 2))       # další kontrola těsně po uzavření další minuty
    write_status(s, last_price, last_action)
    print("Konec běhu:", last_action, "| celkem", round(s["total_pl"], 2), "$")


if __name__ == "__main__":
    main()
