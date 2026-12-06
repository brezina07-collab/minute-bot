"""Lovec propadů (POKUS) – hlídá Ethereum a Solanu KAŽDOU MINUTU na DEMO účtu Alpaca.

Proč tahle metoda: v testu na minutových datech (research/minute_research.py) byla jediná ze 6, která v roce 2026
vydělala i s poplatky Alpaky (ETH +4,5 %, SOL +1,9 %). Pozor: v roce 2025 stejná metoda prodělala, takže je to pokus.

Pravidla (stejná pro obě měny, nalezená v testu):
  VSTUP:   cena spadla o 3 % nebo víc pod nejvyšší cenu za posledních 15 minut  -> koupí (čeká na odraz)
  VÝSTUP:  zisk +3 % (take-profit)  NEBO  ztráta −1,5 % (stop-loss)  NEBO  po 60 minutách
  VELIKOST: 10 000 $ na obchod a měnu
  POJISTKA: když lovec za den prodělá víc než 1 000 $, do půlnoci UTC už nenakupuje.

Bitcoin záměrně nehlídá – ten na stejném demo účtu obchoduje hlavní bot (repozitář trading-bot).
Jeden běh na GitHubu trvá ~6 hodin (6× 54 minut) a pak se sám spustí znovu, takže jede pořád dokola.
"""
import argparse
import csv
import json
import os
import time
from datetime import datetime, timezone

import pandas as pd

SYMBOLS = ["ETH/USD", "SOL/USD"]
BUDGET = 10_000.0
DROP, WINDOW = 0.03, 15            # pád o 3 % pod maximum posledních 15 minut
TP, SL, MAX_HOLD_MIN = 0.03, 0.015, 60
FEE = 0.0025                       # poplatek Alpaky za každou stranu obchodu (u nákupu je strhnut v menším množství měny)
DAILY_LOSS_LIMIT = 1_000.0
STATE = "results/state.json"
JOURNAL = "results/journal.csv"
STATUS = "STATUS.md"


def pos_symbol(sym):
    return sym.replace("/", "")


MAX_SPREAD = 0.005                 # nekupovat, když je rozdíl nákupní/prodejní ceny větší než 0,5 %
MAX_DATA_GAP = 0.015               # svíčky a skutečná nabídka se liší o víc než 1,5 % -> data nespolehlivá


def signal(close: pd.Series, bid: float, ask: float) -> dict:
    """Rozhoduje se podle SKUTEČNÉ nabídky na burze (bid = za kolik prodám, ask = za kolik koupím).

    Minutové svíčky slouží jen k určení 15minutového maxima. Jednotlivé ojedinělé výkyvy ve svíčkách
    (chybné obchody) se vyhladí klouzavým mediánem ze 3 minut, aby nevznikaly falešné propady ani zisky.
    """
    mid = (bid + ask) / 2
    smooth = close.rolling(3, min_periods=1).median()
    high = float(smooth.iloc[-WINDOW:].max())
    drop = mid / high - 1
    spread = (ask - bid) / mid
    data_ok = abs(float(close.iloc[-1]) / mid - 1) <= MAX_DATA_GAP
    return {"price": mid, "bid": bid, "ask": ask, "drop": drop, "spread": spread, "data_ok": data_ok,
            "dip": drop <= -DROP and spread <= MAX_SPREAD and data_ok}


def decide(sig: dict, pos: dict | None, blocked: bool, now: datetime) -> tuple[str, str]:
    """pos = {"entry", "qty", "cost", "time"} nebo None. Vrací (akce, důvod)."""
    if pos:
        ch = sig["bid"] / pos["entry"] - 1                 # zisk počítám z ceny, za kterou opravdu prodám
        held_min = (now - datetime.fromisoformat(pos["time"])).total_seconds() / 60
        if ch >= TP:
            return "SELL", f"Take-profit {ch * 100:+.2f} %"
        if ch <= -SL:
            return "SELL", f"Stop-loss {ch * 100:+.2f} %"
        if held_min >= MAX_HOLD_MIN:
            return "SELL", f"Časový limit {MAX_HOLD_MIN} min ({ch * 100:+.2f} %)"
        return "HOLD", f"Držím {held_min:.0f} min ({ch * 100:+.2f} %)"
    if blocked:
        return "WAIT", "Denní limit ztráty – dnes už nenakupuji"
    if not sig["data_ok"]:
        return "WAIT", "Data ze svíček nesedí s nabídkou na burze – nevěřím jim, čekám"
    if sig["drop"] <= -DROP and sig["spread"] > MAX_SPREAD:
        return "WAIT", f"Propad, ale trh je teď moc řídký (rozdíl cen {sig['spread'] * 100:.2f} %) – nekupuji"
    if sig["dip"]:
        return "BUY", f"Propad {sig['drop'] * 100:.2f} % za {WINDOW} min – kupuji na odraz"
    return "WAIT", f"Čekám na propad (teď {sig['drop'] * 100:+.2f} % pod 15min maximem)"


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

    def closes(self) -> dict:
        """Uzavřené minutové ceny za poslední hodinu pro všechny hlídané měny."""
        from alpaca.data.requests import CryptoBarsRequest
        from alpaca.data.timeframe import TimeFrame
        start = pd.Timestamp.now("UTC") - pd.Timedelta(minutes=60)
        df = self.data.get_crypto_bars(CryptoBarsRequest(symbol_or_symbols=SYMBOLS, timeframe=TimeFrame.Minute, start=start)).df
        df = df.reset_index()
        now_min = pd.Timestamp.now("UTC").floor("min")
        out = {}
        for sym in SYMBOLS:
            s = df[df["symbol"] == sym].set_index("timestamp")["close"]
            s = s[s.index < now_min]
            if len(s) >= 5:
                out[sym] = s
        return out

    def quotes(self) -> dict:
        """Aktuální nejlepší nabídka (bid, ask) pro všechny hlídané měny."""
        from alpaca.data.requests import CryptoLatestQuoteRequest
        q = self.data.get_crypto_latest_quote(CryptoLatestQuoteRequest(symbol_or_symbols=SYMBOLS))
        return {s: (float(v.bid_price), float(v.ask_price)) for s, v in q.items() if v.bid_price and v.ask_price}

    def qty(self, sym) -> float:
        try:
            return float(self.c.get_open_position(pos_symbol(sym)).qty)
        except Exception:
            return 0.0

    def buy(self, sym, usd):
        from alpaca.trading.requests import MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce
        o = self.c.submit_order(MarketOrderRequest(symbol=sym, notional=round(usd, 2), side=OrderSide.BUY, time_in_force=TimeInForce.GTC))
        return self._fill(o.id)

    def sell_all(self, sym):
        o = self.c.close_position(pos_symbol(sym))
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
    s.setdefault("pos", {})
    s.setdefault("day", None)
    s.setdefault("day_pl", 0.0)
    s.setdefault("total_pl", 0.0)
    s.setdefault("trades", 0)
    s.setdefault("wins", 0)
    s.setdefault("last", {})
    return s


def trade_results():
    """Uzavřené obchody z deníku: [(čas prodeje, měna, zisk $)]. Zisk = prodej × cena × (1 − poplatek) − nákup × cena."""
    if not os.path.exists(JOURNAL):
        return []
    open_buys, out = {}, []
    for r in csv.DictReader(open(JOURNAL, encoding="utf-8")):
        if r["akce"] == "BUY":
            open_buys[r["mena"]] = r
        elif r["akce"] == "SELL" and r["mena"] in open_buys:
            b = open_buys.pop(r["mena"])
            pl = float(r["mnozstvi"]) * float(r["cena"]) * (1 - FEE) - float(b["mnozstvi"]) * float(b["cena"])
            out.append((r["cas_utc"], r["mena"], pl))
    return out


def recompute(s):
    t = trade_results()
    today = datetime.now(timezone.utc).date().isoformat()
    s["trades"], s["wins"] = len(t), sum(pl > 0 for *_, pl in t)
    s["total_pl"] = sum(pl for *_, pl in t)
    s["day_pl"] = sum(pl for ts, _, pl in t if ts[:10] == today)
    s["day"] = today
    return s


def log(row):
    new = not os.path.exists(JOURNAL)
    with open(JOURNAL, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["cas_utc", "mena", "akce", "cena", "mnozstvi", "duvod"])
        w.writerow(row)


def write_status(s):
    t = trade_results()
    wr = s["wins"] / s["trades"] * 100 if s["trades"] else 0
    lines = ["# Lovec propadů – pokus (Ethereum a Solana, DEMO účet)", "",
             f"_Aktualizováno: {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC · kontroluje trh každou minutu_", "",
             "Kupuje, když cena za 15 minut spadne o 3 % a víc. Prodá při +3 %, −1,5 % nebo po 60 minutách.", "",
             "| Měna | Cena | Teď |", "|---|---|---|"]
    for sym in SYMBOLS:
        last = s["last"].get(sym, {})
        lines.append(f"| {sym.split('/')[0]} | {last.get('price', 0):,.2f} $ | {last.get('action', '—')} |")
    lines += ["", "| | |", "|---|---|",
              f"| Uzavřených obchodů | {s['trades']} (ziskových {wr:.0f} %) |",
              f"| **Celkový výsledek** | **{s['total_pl']:+,.2f} $** (včetně poplatků) |",
              f"| Výsledek dnes | {s['day_pl']:+,.2f} $ |", "",
              "## Posledních 10 uzavřených obchodů", "| Prodej (UTC) | Měna | Zisk |", "|---|---|---|"]
    lines += [f"| {ts[5:16]} | {m.split('/')[0]} | {pl:+,.2f} $ |" for ts, m, pl in t[-10:][::-1]] or ["| — | — | zatím žádný |"]
    lines += ["", "Starší pokus s EMA křížením (prodělal) je v results/journal_ema.csv.",
              "", "Zastavení: Actions → Minutový bot → ⋯ → Disable workflow + Cancel workflow u běžícího běhu."]
    open(STATUS, "w", encoding="utf-8").write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=int, default=55)
    a = ap.parse_args()
    os.makedirs("results", exist_ok=True)
    b, s = Broker(), recompute(load_state())
    end = time.time() + a.minutes * 60
    while time.time() < end:
        now = datetime.now(timezone.utc)
        if s["day"] != now.date().isoformat():
            s = recompute(s)
        try:
            closes, quotes = b.closes(), b.quotes()
        except Exception as e:
            print("data nedostupná:", e)
            time.sleep(30)
            continue
        for sym, close in closes.items():
            if sym not in quotes:
                continue
            sig = signal(close, *quotes[sym])
            held = b.qty(sym)
            pos = s["pos"].get(sym)
            if pos is None and held * sig["price"] > 50:          # pozice bez záznamu (pozdní vyplnění) -> převzít
                pos = s["pos"][sym] = {"entry": sig["price"], "qty": held, "cost": held * sig["price"], "time": now.isoformat()}
            elif pos and held <= 0:                               # pozice zmizela -> srovnat stav
                pos = s["pos"].pop(sym)
                pos = None
            action, why = decide(sig, pos, s["day_pl"] <= -DAILY_LOSS_LIMIT, now)
            ts = now.isoformat(timespec="seconds")
            if action == "BUY":
                px, q = b.buy(sym, BUDGET)
                if px:
                    s["pos"][sym] = {"entry": px, "qty": q, "cost": px * q, "time": ts}
                    log([ts, sym, "BUY", px, q, why])
                    print(ts, sym, "KOUPENO", q, "za", px, "|", why)
            elif action == "SELL":
                px, q = b.sell_all(sym)
                if px:
                    s["pos"].pop(sym, None)
                    log([ts, sym, "SELL", px, q, why])
                    s = recompute(s)
                    print(ts, sym, "PRODÁNO za", px, "|", why, f"| celkem {s['total_pl']:+.2f} $")
            s["last"][sym] = {"price": sig["price"], "action": f"{action} – {why}"}
        json.dump(s, open(STATE, "w", encoding="utf-8"), indent=1)
        time.sleep(max(1, 60 - datetime.now().second + 2))       # další kontrola těsně po uzavření další minuty
    write_status(s)
    print("Konec běhu | celkem", round(s["total_pl"], 2), "$ |", s["trades"], "obchodů")


if __name__ == "__main__":
    main()
