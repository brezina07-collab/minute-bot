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
MAX_HOLD_H, RUG_LIQ = 24, 0.25
MAX_OPEN = 40          # na jednu variantu
# Tři varianty běží zároveň na stejných datech -> po pár týdnech uvidíme, která pravidla fungují nejlíp.
VARIANTS = {
    "video":  {"label": "Jako na videu", "min_age_m": 0, "max_age_h": 6, "min_liq": 3_000, "min_buys": 15, "min_buyers": 10, "tp": 2.0, "trail": 0.10},
    "prisny": {"label": "Přísný (přežil 30 min, větší zájem)", "min_age_m": 30, "max_age_h": 6, "min_liq": 20_000, "min_buys": 60, "min_buyers": 40, "tp": 2.0, "trail": 0.15},
    "trpelivy": {"label": "Trpělivý (přežil 2 h, drží déle)", "min_age_m": 120, "max_age_h": 24, "min_liq": 30_000, "min_buys": 50, "min_buyers": 30, "tp": 3.0, "trail": 0.30},
}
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


_HP = {}


def honeypot_ok(token, chain_id):
    """Kontrola podvodu na Ethereu (výsledek se pamatuje). Vrací (ok, důvod)."""
    if token not in _HP:
        _HP[token] = _honeypot(token, chain_id)
    return _HP[token]


def _honeypot(token, chain_id):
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


def age_hours(c):
    try:
        return (now() - datetime.fromisoformat(c["created"].replace("Z", "+00:00"))).total_seconds() / 3600
    except Exception:
        return None


def select(c, net, v="video"):
    """Filtr podle pravidel varianty. Vrací (ok, důvod)."""
    cfg, r = NETWORKS[net], VARIANTS[v]
    if c["quote_sym"] not in cfg["quote"]:
        return False, "neobchoduje se proti WETH/SOL"
    age_h = age_hours(c)
    if age_h is None:
        return False, "neznámé stáří"
    if age_h > r["max_age_h"]:
        return False, "příliš starý"
    if age_h * 60 < r["min_age_m"]:
        return False, "ještě moc mladý"
    if c["liq"] < r["min_liq"]:
        return False, f"malá likvidita ({c['liq']:.0f} $)"
    if c["buys_h1"] < r["min_buys"] or c["buyers_h1"] < r["min_buyers"]:
        return False, "málo kupujících"
    if c["price"] <= 0:
        return False, "bez ceny"
    if cfg["honeypot_chain"]:
        return honeypot_ok(c["token"], cfg["honeypot_chain"])
    return True, "prošel filtry"


def exit_value(pos, price, net):
    """Kolik $ dostanu při prodeji za danou cenu (po skluzu, poplatku bota a síti)."""
    gross = pos["tokens"] * price
    impact = min(0.5, gross / max(pos.get("liq_now") or pos["liq0"], 1))   # větší prodej v malém poolu = horší cena
    return gross * (1 - SLIP - impact) * (1 - BOT_FEE) - NETWORKS[net]["gas"]


def open_position(c, net, v="video"):
    cost_in = STAKE * (1 - BOT_FEE) - NETWORKS[net]["gas"]
    fill = c["price"] * (1 + SLIP)
    return {"var": v, "feat": {"stari_min": round((age_hours(c) or 0) * 60), "likvidita": round(c["liq"]),
                               "nakupy_h1": c["buys_h1"], "kupujici_h1": c["buyers_h1"], "fdv": round(c["fdv"])},
            "net": net, "pool": c["pool"], "name": c["name"], "token": c["token"], "entry": fill,
            "tokens": cost_in / fill, "peak": c["price"], "liq0": c["liq"], "opened": now().isoformat(), "misses": 0}


def check_exit(pos, cur):
    """cur = aktuální data poolu nebo None. Vrací (prodat?, důvod, cena)."""
    if cur is None:
        pos["misses"] += 1
        if pos["misses"] >= 15:
            return True, "Pool zmizel (rug pull)", 0.0
        return False, "", 0.0
    pos["misses"] = 0
    pos["liq_now"] = cur["liq"]
    price = cur["price"]
    pos["peak"] = max(pos["peak"], price)
    held_h = (now() - datetime.fromisoformat(pos["opened"])).total_seconds() / 3600
    if cur["liq"] < pos["liq0"] * RUG_LIQ:
        # Likvidita zmizela. Když spadla i cena -> rug pull (ztráta 100 %).
        # Když cena drží, pool se nejspíš jen přesunul jinam (např. pump.fun -> Raydium) -> prodej za poslední cenu.
        if price < pos["peak"] * 0.5 or price <= 0:
            return True, f"Likvidita spadla z {pos['liq0']:.0f} na {cur['liq']:.0f} $ a cena se zřítila (rug pull)", 0.0
        return True, "Pool uzavřen / přesunut – prodáno za poslední cenu", price
    r = VARIANTS[pos.get("var", "video")]
    if price >= pos["entry"] * r["tp"]:
        # skutečný bot prodá v okamžiku, kdy cena dosáhne cíle – ne na vrcholu skoku, který vidíme až o minutu později
        return True, f"Take-profit {r['tp']:g}×", min(price, pos["entry"] * r["tp"])
    if price <= pos["peak"] * (1 - r["trail"]):
        return True, f"Trailing stop −{r['trail'] * 100:.0f} % pod maximem", price
    if held_h >= MAX_HOLD_H:
        return True, "Časový limit 24 h", price
    return False, "", price


def load_state():
    s = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    s.setdefault("open", [])
    s.setdefault("seen", {})
    if isinstance(s["seen"], list):
        s["seen"] = {"video": s["seen"]}
    for v in VARIANTS:
        s["seen"].setdefault(v, [])
    s.setdefault("checked", {"eth": 0, "solana": 0})
    s.setdefault("rejected", {})
    return s


def log_trade(pos, value, reason):
    new = not os.path.exists(JOURNAL)
    with open(JOURNAL, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["varianta", "sit", "token", "nakup_utc", "prodej_utc", "vlozeno_usd", "vysledek_usd", "zisk_usd",
                        "max_nasobek", "duvod", "stari_min", "likvidita", "nakupy_h1", "kupujici_h1", "fdv", "pool"])
        f_ = pos.get("feat", {})
        w.writerow([pos.get("var", "video"), pos["net"], pos["name"], pos["opened"][:16], now().isoformat()[:16], STAKE,
                    round(value, 2), round(value - STAKE, 2), round(pos["peak"] / pos["entry"], 2), reason,
                    f_.get("stari_min"), f_.get("likvidita"), f_.get("nakupy_h1"), f_.get("kupujici_h1"), f_.get("fdv"), pos["pool"]])


def write_status(s):
    rows = list(csv.DictReader(open(JOURNAL, encoding="utf-8"))) if os.path.exists(JOURNAL) else []
    lines = ["# Cvičný sniper – nové memecoiny (BEZ PENĚZ)", "",
             f"_Aktualizováno: {now():%Y-%m-%d %H:%M} UTC · sleduje nové tokeny živě, „nákupy“ jsou jen simulace po 100 $_", "",
             "Tři varianty pravidel běží zároveň (stejné tokeny, 100 $ na obchod): **Jako na videu** (hned nové tokeny), "
             "**Přísný** (jen tokeny, které přežily 30 min a mají velký zájem), **Trpělivý** (přežily 2 h, prodej až při 3× nebo poklesu o 30 %). "
             "Ethereum navíc kontrola podvodu. Prodej nejpozději po 24 h.", "",
             "| Varianta | Síť | Uzavřených | Ziskových | Vloženo | Výsledek | Nejlepší | Rug pully |",
             "|---|---|---|---|---|---|---|---|"]
    for v, r_ in VARIANTS.items():
        for net, cfg in NETWORKS.items():
            r = [x for x in rows if x.get("varianta", "video") == v and x["sit"] == net]
            z = [float(x["zisk_usd"]) for x in r]
            if not r:
                lines.append(f"| {r_['label']} | {cfg['name']} | 0 | — | — | — | — | — |")
                continue
            wins, rugs = sum(q > 0 for q in z), sum("rug" in x["duvod"] for x in r)
            lines.append(f"| {r_['label']} | {cfg['name']} | {len(r)} | {wins} ({wins / len(r) * 100:.0f} %) | {len(r) * STAKE:,.0f} $ | "
                         f"**{sum(z):+,.2f} $** ({sum(z) / (len(r) * STAKE) * 100:+.0f} %) | {max(z):+,.0f} $ | {rugs} |")
    lines += ["", f"Posouzeno nových tokenů: Ethereum {s['checked'].get('eth', 0)}, Solana {s['checked'].get('solana', 0)}."]
    lines += ["", f"## Otevřené „pozice“ ({len(s['open'])})", "| Varianta | Síť | Token | Od (UTC) | Nákup | Maximum |", "|---|---|---|---|---|---|"]
    lines += [f"| {p.get('var', 'video')} | {NETWORKS[p['net']]['name']} | {p['name']} | {p['opened'][5:16]} | {p['entry']:.3g} $ | {p['peak']:.3g} $ |" for p in s["open"]] or ["| — | — | — | — | — | — |"]
    lines += ["", "## Posledních 15 uzavřených", "| Varianta | Síť | Token | Zisk | Důvod |", "|---|---|---|---|---|"]
    lines += [f"| {x.get('varianta', 'video')} | {NETWORKS[x['sit']]['name']} | {x['token']} | {float(x['zisk_usd']):+,.2f} $ | {x['duvod']} |" for x in rows[-15:][::-1]] or ["| — | — | — | — | — |"]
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
        seen_now = set()
        for p in found:
            c = parse_pool(p)
            if c["pool"] in seen_now:
                continue
            seen_now.add(c["pool"])
            for v in VARIANTS:
                if c["pool"] in s["seen"][v]:
                    continue
                ok, why = select(c, net, v)
                if not ok and why in ("málo kupujících", "bez ceny", "ještě moc mladý") or (not ok and "malá likvidita" in why and v != "video"):
                    continue                 # může se ještě zlepšit -> zkusit znovu při dalším skenu
                s["seen"][v].append(c["pool"])
                if v == "video":
                    s["checked"][net] = s["checked"].get(net, 0) + 1
                if not ok:
                    if v == "video":
                        key = why.split(" (")[0]
                        s["rejected"][key] = s["rejected"].get(key, 0) + 1
                    continue
                if sum(1 for q in s["open"] if q.get("var", "video") == v) >= MAX_OPEN:
                    continue
                s["open"].append(open_position(c, net, v))
                print(now().isoformat()[:16], VARIANTS[v]["label"], NETWORKS[net]["name"], c["name"], "„KOUPENO“ za 100 $")
    for v in VARIANTS:
        s["seen"][v] = s["seen"][v][-4000:]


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
