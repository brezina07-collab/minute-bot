"""Cvičný sniper (BEZ PENĚZ) – napodobuje bota z TikToku („Night Sniper“ na Banana Gunu).

Sleduje ŽIVĚ nově vzniklé tokeny na Ethereu a Solaně (veřejná data GeckoTerminal), vybírá je podle podobných
pravidel jako bot z videa a „jakože“ koupí za 100 $. Nic se nekupuje doopravdy – jen se zapisuje,
co by se s penězi stalo. Po pár týdnech uvidíme, jestli by takový bot vydělával.

Pravidla výběru (jako na videu: new pair → contract → holders → LP → buy):
  - pool vznikl před max. 6 hodinami, obchoduje se proti WETH / SOL
  - likvidita aspoň 3 000 $, za poslední hodinu aspoň 15 nákupů od aspoň 10 různých lidí
  - Ethereum navíc: kontrola podvodu přes honeypot.is (jde prodat, daň ≤ 10 %, token nový)
Prodej (jako na videu): cena 2× (take-profit)  NEBO  pokles o 10 % pod maximum od nákupu (trailing)
  NEBO  po 24 hodinách. Když likvidita zmizí (rug pull), počítá se ztráta 100 %.
Náklady: skluz 2 % při nákupu i prodeji, poplatek bota 1 %, poplatek sítě (Ethereum 2 $, Solana 0,05 $).
"""
import argparse
import csv
import json
import os
import time
import urllib.request
from datetime import datetime, timezone

GT = "https://api.geckoterminal.com/api/v2"
HEADERS = {"Accept": "application/json;version=20230302", "User-Agent": "paper-sniper/1.0"}
NETWORKS = {
    "eth": {"name": "Ethereum", "quote": {"WETH"}, "gas": 2.0, "honeypot_chain": 1},
    "solana": {"name": "Solana", "quote": {"SOL", "WSOL"}, "gas": 0.05, "honeypot_chain": None},
}
STAKE = 100.0
SLIP, BOT_FEE = 0.02, 0.01
MAX_AGE_H, MIN_LIQ, MIN_BUYS_H1, MIN_BUYERS_H1 = 6, 3_000, 15, 10
TP_MULT, TRAIL, MAX_HOLD_H, RUG_LIQ = 2.0, 0.10, 24, 0.25
MAX_OPEN = 40
DIR = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(DIR, "results", "state.json")
JOURNAL = os.path.join(DIR, "results", "trades.csv")
STATUS = os.path.join(DIR, "STATUS.md")


def get(url, retries=2):
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.load(r)
        except Exception as e:
            if i == retries:
                print("chyba dat:", url[:90], e)
                return None
            time.sleep(3 + 5 * i)


def now():
    return datetime.now(timezone.utc)


def parse_pool(p):
    a = p["attributes"]
    tx = a.get("transactions", {}).get("h1", {}) or {}
    return {
        "pool": a["address"], "name": a.get("name", "?"),
        "price": float(a.get("base_token_price_usd") or 0),
        "liq": float(a.get("reserve_in_usd") or 0),
        "fdv": float(a.get("fdv_usd") or 0),
        "created": a.get("pool_created_at"),
        "buys_h1": int(tx.get("buys") or 0), "buyers_h1": int(tx.get("buyers") or 0),
        "token": p["relationships"]["base_token"]["data"]["id"].split("_", 1)[1],
        "quote_sym": a.get("name", "").split("/")[-1].strip().split(" ")[0].upper(),
    }


def honeypot_ok(token, chain_id):
    """Kontrola podvodu na Ethereu. Vrací (ok, důvod)."""
    d = get(f"https://api.honeypot.is/v2/IsHoneypot?address={token}&chainID={chain_id}", retries=1)
    if not d:
        return False, "kontrola podvodu nedostupná"
    if (d.get("honeypotResult") or {}).get("isHoneypot"):
        return False, "honeypot – nejde prodat"
    if not d.get("simulationSuccess"):
        return False, "simulace nákupu/prodeje selhala"
    sim = d.get("simulationResult") or {}
    if float(sim.get("buyTax") or 0) > 10 or float(sim.get("sellTax") or 0) > 10:
        return False, f"vysoká daň ({sim.get('buyTax')} / {sim.get('sellTax')} %)"
    risk = (d.get("summary") or {}).get("risk", "unknown")
    if risk in ("high", "very_high", "honeypot"):
        return False, f"riziko {risk}"
    created = ((d.get("pair") or {}).get("createdAtTimestamp"))
    if created and time.time() - int(created) > 24 * 3600:
        return False, "starý token (nový je jen pool)"
    return True, f"podvod nezjištěn (riziko {risk})"


def select(c, net):
    """Filtr podle pravidel. Vrací (ok, důvod)."""
    cfg = NETWORKS[net]
    if c["quote_sym"] not in cfg["quote"]:
        return False, "neobchoduje se proti WETH/SOL"
    try:
        age_h = (now() - datetime.fromisoformat(c["created"].replace("Z", "+00:00"))).total_seconds() / 3600
    except Exception:
        return False, "neznámé stáří"
    if age_h > MAX_AGE_H:
        return False, "starší než 6 h"
    if c["liq"] < MIN_LIQ:
        return False, f"malá likvidita ({c['liq']:.0f} $)"
    if c["buys_h1"] < MIN_BUYS_H1 or c["buyers_h1"] < MIN_BUYERS_H1:
        return False, "málo kupujících"
    if c["price"] <= 0:
        return False, "bez ceny"
    if cfg["honeypot_chain"]:
        return honeypot_ok(c["token"], cfg["honeypot_chain"])
    return True, "prošel filtry"


def exit_value(pos, price, net):
    """Kolik $ dostanu při prodeji za danou cenu (po skluzu, poplatku bota a síti)."""
    gross = pos["tokens"] * price
    return gross * (1 - SLIP) * (1 - BOT_FEE) - NETWORKS[net]["gas"]


def open_position(c, net):
    cost_in = STAKE * (1 - BOT_FEE) - NETWORKS[net]["gas"]
    fill = c["price"] * (1 + SLIP)
    return {"net": net, "pool": c["pool"], "name": c["name"], "token": c["token"], "entry": fill,
            "tokens": cost_in / fill, "peak": c["price"], "liq0": c["liq"], "opened": now().isoformat(), "misses": 0}


def check_exit(pos, cur):
    """cur = aktuální data poolu nebo None. Vrací (prodat?, důvod, cena)."""
    if cur is None:
        pos["misses"] += 1
        if pos["misses"] >= 15:
            return True, "Pool zmizel (rug pull)", 0.0
        return False, "", 0.0
    pos["misses"] = 0
    price = cur["price"]
    pos["peak"] = max(pos["peak"], price)
    held_h = (now() - datetime.fromisoformat(pos["opened"])).total_seconds() / 3600
    if cur["liq"] < pos["liq0"] * RUG_LIQ:
        # Likvidita zmizela. Když spadla i cena -> rug pull (ztráta 100 %).
        # Když cena drží, pool se nejspíš jen přesunul jinam (např. pump.fun -> Raydium) -> prodej za poslední cenu.
        if price < pos["peak"] * 0.5 or price <= 0:
            return True, f"Likvidita spadla z {pos['liq0']:.0f} na {cur['liq']:.0f} $ a cena se zřítila (rug pull)", 0.0
        return True, "Pool uzavřen / přesunut – prodáno za poslední cenu", price
    if price >= pos["entry"] * TP_MULT:
        return True, "Take-profit 2×", price
    if price <= pos["peak"] * (1 - TRAIL):
        return True, "Trailing stop −10 % pod maximem", price
    if held_h >= MAX_HOLD_H:
        return True, "Časový limit 24 h", price
    return False, "", price


def load_state():
    s = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    s.setdefault("open", [])
    s.setdefault("seen", [])
    s.setdefault("checked", {"eth": 0, "solana": 0})
    s.setdefault("rejected", {})
    return s


def log_trade(pos, value, reason):
    new = not os.path.exists(JOURNAL)
    with open(JOURNAL, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["sit", "token", "nakup_utc", "prodej_utc", "vlozeno_usd", "vysledek_usd", "zisk_usd", "duvod", "pool"])
        w.writerow([pos["net"], pos["name"], pos["opened"][:16], now().isoformat()[:16], STAKE, round(value, 2),
                    round(value - STAKE, 2), reason, pos["pool"]])


def write_status(s):
    rows = list(csv.DictReader(open(JOURNAL, encoding="utf-8"))) if os.path.exists(JOURNAL) else []
    lines = ["# Cvičný sniper – nové memecoiny (BEZ PENĚZ)", "",
             f"_Aktualizováno: {now():%Y-%m-%d %H:%M} UTC · sleduje nové tokeny živě, „nákupy“ jsou jen simulace po 100 $_", "",
             "Pravidla jako bot z TikToku: nový token (max 6 h), likvidita ≥ 3 000 $, aspoň 15 nákupů za hodinu, "
             "kontrola podvodu (Ethereum). Prodej při 2×, při poklesu o 10 % pod maximum, nebo po 24 h.", "",
             "| Síť | Posouzeno tokenů | Uzavřených „nákupů“ | Ziskových | Vloženo | Výsledek | Nejlepší | Nejhorší |",
             "|---|---|---|---|---|---|---|---|"]
    for net, cfg in NETWORKS.items():
        r = [x for x in rows if x["sit"] == net]
        z = [float(x["zisk_usd"]) for x in r]
        wins = sum(v > 0 for v in z)
        lines.append(f"| {cfg['name']} | {s['checked'].get(net, 0)} | {len(r)} | {wins} ({wins / len(r) * 100:.0f} %) | "
                     f"{len(r) * STAKE:,.0f} $ | **{sum(z):+,.2f} $** | {max(z):+,.0f} $ | {min(z):+,.0f} $ |" if r else
                     f"| {cfg['name']} | {s['checked'].get(net, 0)} | 0 | — | — | — | — | — |")
    all_z = [float(x["zisk_usd"]) for x in rows]
    if all_z:
        lines += ["", f"**Celkem:** {len(all_z)} uzavřených, vloženo {len(all_z) * STAKE:,.0f} $, výsledek **{sum(all_z):+,.2f} $** "
                      f"({sum(all_z) / (len(all_z) * STAKE) * 100:+.1f} %)."]
    lines += ["", f"## Otevřené „pozice“ ({len(s['open'])})", "| Síť | Token | Od (UTC) | Nákup | Maximum |", "|---|---|---|---|---|"]
    lines += [f"| {NETWORKS[p['net']]['name']} | {p['name']} | {p['opened'][5:16]} | {p['entry']:.3g} $ | {p['peak']:.3g} $ |" for p in s["open"]] or ["| — | — | — | — | — |"]
    lines += ["", "## Posledních 15 uzavřených", "| Síť | Token | Zisk | Důvod |", "|---|---|---|---|"]
    lines += [f"| {NETWORKS[x['sit']]['name']} | {x['token']} | {float(x['zisk_usd']):+,.2f} $ | {x['duvod']} |" for x in rows[-15:][::-1]] or ["| — | — | — | — |"]
    top = sorted(s["rejected"].items(), key=lambda kv: -kv[1])[:6]
    lines += ["", "## Proč filtr tokeny odmítl", "| Důvod | Počet |", "|---|---|"] + [f"| {k} | {v} |" for k, v in top]
    lines += ["", "Zastavení: Actions → Cvičný sniper → ⋯ → Disable workflow + Cancel workflow u běžícího běhu."]
    open(STATUS, "w", encoding="utf-8").write("\n".join(lines) + "\n")


def cycle(s, scan_new: bool):
    # 1) hlídat otevřené pozice (každou minutu)
    for net in NETWORKS:
        mine = [p for p in s["open"] if p["net"] == net]
        for i in range(0, len(mine), 30):
            batch = mine[i:i + 30]
            d = get(f"{GT}/networks/{net}/pools/multi/{','.join(p['pool'] for p in batch)}")
            cur = {x["attributes"]["address"]: parse_pool(x) for x in (d or {}).get("data", [])} if d else None
            for p in batch:
                if cur is None:              # výpadek dat: tuhle minutu přeskočit
                    continue
                sell, why, price = check_exit(p, cur.get(p["pool"]))
                if sell:
                    value = max(0.0, exit_value(p, price, net)) if price > 0 else 0.0
                    log_trade(p, value, why)
                    s["open"].remove(p)
                    print(now().isoformat()[:16], NETWORKS[net]["name"], p["name"], f"PRODÁNO {value - STAKE:+.2f} $ |", why)
    # 2) hledat nové tokeny (každé 2 minuty)
    if not scan_new:
        return
    for net in NETWORKS:
        found = []
        # nejnovější pooly + „trendující“ (mladé tokeny, o které je právě zájem – na Solaně vzniká tolik tokenů,
        # že nejnovější stránka obsahuje jen pár vteřin staré pooly bez kupujících)
        for url in (f"{GT}/networks/{net}/new_pools?page=1", f"{GT}/networks/{net}/new_pools?page=2",
                    f"{GT}/networks/{net}/trending_pools?page=1&duration=1h"):
            d = get(url)
            found += (d or {}).get("data", [])
        for p in found:
            c = parse_pool(p)
            if c["pool"] in s["seen"]:
                continue
            ok, why = select(c, net)
            if not ok and why in ("málo kupujících", "bez ceny"):
                continue                     # zájem může ještě přijít -> zkontrolovat znovu při dalším skenu
            s["seen"].append(c["pool"])
            s["checked"][net] = s["checked"].get(net, 0) + 1
            if not ok:
                key = why.split(" (")[0]
                s["rejected"][key] = s["rejected"].get(key, 0) + 1
                continue
            if len(s["open"]) >= MAX_OPEN:
                continue
            pos = open_position(c, net)
            s["open"].append(pos)
            print(now().isoformat()[:16], NETWORKS[net]["name"], c["name"], "„KOUPENO“ za 100 $ |", why)
        s["seen"] = s["seen"][-3000:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=int, default=54)
    a = ap.parse_args()
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    s = load_state()
    end, k = time.time() + a.minutes * 60, 0
    while time.time() < end:
        cycle(s, scan_new=(k % 2 == 0))
        k += 1
        json.dump(s, open(STATE, "w", encoding="utf-8"))
        time.sleep(max(1, 60 - now().second))
    write_status(s)
    print("Konec kola | otevřeno", len(s["open"]))


if __name__ == "__main__":
    main()
