"""Whole-market scanner, built to run every 15 minutes.

Stage 1  screen every Nasdaq/NYSE/Cboe stock for volume surges (bulk download).
Stage 2  deep-scan the most active names, plus any company with a fresh SEC Form 4,
         for unusual options activity and executive open-market buying.
Every stock gets a 0-100 score and an A-F grade; the top N are published to docs/results.json.
"""
import json, math, os, re, time, datetime as dt
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET
import requests
import yfinance as yf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "state", "insiders.json")
CFG = {
    "min_price": 1.0,
    "min_avg_dollar_volume": 0,          # 0 = keep every stock over the price floor
    "deep_scan_n": 60,                   # most active names that get the options/insider check
    "publish_n": 10000,                  # publish the whole watch list
    "opt_min_volume": 500, "opt_vol_oi_x": 3.0, "opt_min_premium": 100_000, "opt_expiries": 3, "otm_min_pct": 5.0,
    "insider_days": 30, "insider_min_value": 100_000,
}
EXEC_WORDS = ("chief", "ceo", "cfo", "coo", "cto", "president", "chairman", "founder")
SEC = {"User-Agent": os.environ.get("SEC_USER_AGENT") or "MarketScanner contact@example.com"}


# ---------- universe ----------
def load_universe():
    d = requests.get("https://www.sec.gov/files/company_tickers_exchange.json", headers=SEC, timeout=30).json()
    rows = [dict(zip(d["fields"], r)) for r in d["data"]]
    return {r["ticker"]: int(r["cik"]) for r in rows
            if r["exchange"] in ("Nasdaq", "NYSE", "Cboe") and re.fullmatch(r"[A-Z]{1,5}(-[A-Z])?", r["ticker"] or "")}


def session_fraction():
    """How much of today's regular session has elapsed (1.0 when closed)."""
    now = dt.datetime.now(ZoneInfo("America/New_York"))
    mins = (now - now.replace(hour=9, minute=30, second=0, microsecond=0)).total_seconds() / 60
    if now.weekday() >= 5 or mins < 0 or mins >= 390:
        return 1.0
    return max(mins / 390, 0.05)


# ---------- stage 1 ----------
def screen(tickers):
    frac, rows = session_fraction(), []
    for i in range(0, len(tickers), 500):
        batch = tickers[i:i + 500]
        try:
            df = yf.download(batch, period="1mo", interval="1d", group_by="ticker",
                             threads=True, progress=False, auto_adjust=False)
        except Exception as e:
            print("batch failed:", e); continue
        for t in batch:
            try:
                h = df[t].dropna(subset=["Close"])
                if len(h) < 16:
                    continue
                vol, avg = float(h["Volume"].iloc[-1]), float(h["Volume"].iloc[-16:-1].mean())
                px, prev = float(h["Close"].iloc[-1]), float(h["Close"].iloc[-2])
                if avg <= 0 or px < CFG["min_price"] or avg * px < CFG["min_avg_dollar_volume"]:
                    continue
                rows.append({"ticker": t, "price": round(px, 2), "move_pct": round((px / prev - 1) * 100, 1),
                             "vol_ratio": round(vol / (avg * frac), 1), "dollar_vol": int(vol * px)})
            except Exception:
                continue
    return rows


# ---------- stage 2 ----------
def options_signal(t, spot):
    tk, hits = yf.Ticker(t), []
    for exp in tk.options[: CFG["opt_expiries"]]:
        ch = tk.option_chain(exp)
        for side, df in (("call", ch.calls), ("put", ch.puts)):
            for r in df.fillna(0).itertuples():
                vol, oi, px = float(r.volume), float(r.openInterest), float(r.lastPrice)
                prem = vol * px * 100
                if vol >= CFG["opt_min_volume"] and vol >= CFG["opt_vol_oi_x"] * max(oi, 1) and prem >= CFG["opt_min_premium"]:
                    k = float(r.strike)
                    otm = (k / spot - 1) * 100 if side == "call" else (1 - k / spot) * 100
                    hits.append({"expiry": exp, "type": side, "strike": k, "volume": int(vol),
                                 "open_interest": int(oi), "premium": int(prem), "otm_pct": round(otm, 1)})
    hits.sort(key=lambda x: -x["premium"])
    return hits[:40] or None


def recent_form4_issuers(cik2t):
    """Tickers of companies that just had a Form 4 filed (one cheap request for the whole market)."""
    url = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&company=&dateb=&owner=include"
           "&start=0&count=100&output=atom")
    root = ET.fromstring(requests.get(url, headers=SEC, timeout=30).content)
    ns, out = {"a": "http://www.w3.org/2005/Atom"}, set()
    for e in root.findall("a:entry", ns):
        m = re.search(r"\((\d{10})\)\s*\(Issuer\)", e.findtext("a:title", default="", namespaces=ns))
        if m and int(m.group(1)) in cik2t:
            out.add(cik2t[int(m.group(1))])
    return out


def insider_check(t, cik, state):
    seen, hits = set(state["seen"]), state["hits"].setdefault(t, [])
    have = {h["filing"] for h in hits}
    sub = requests.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", headers=SEC, timeout=30).json()
    rec = sub["filings"]["recent"]
    cutoff = (dt.date.today() - dt.timedelta(days=CFG["insider_days"])).isoformat()
    for form, date, acc, doc in zip(rec["form"], rec["filingDate"], rec["accessionNumber"], rec["primaryDocument"]):
        if form != "4" or date < cutoff:
            continue
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{doc.split('/')[-1]}"
        if url in seen or url in have:
            continue
        seen.add(url); time.sleep(0.15)  # SEC allows ~10 requests/second
        try:
            root = ET.fromstring(requests.get(url, headers=SEC, timeout=30).content)
        except Exception:
            continue
        rel = root.find("reportingOwner/reportingOwnerRelationship")
        title = (rel.findtext("officerTitle") or "") if rel is not None else ""
        if not (rel is not None and rel.findtext("isOfficer") in ("1", "true") and any(w in title.lower() for w in EXEC_WORDS)):
            continue
        shares = value = 0.0
        for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
            if tx.findtext("transactionCoding/transactionCode") != "P":  # P = open-market purchase
                continue
            s = float(tx.findtext("transactionAmounts/transactionShares/value") or 0)
            p = float(tx.findtext("transactionAmounts/transactionPricePerShare/value") or 0)
            shares += s; value += s * p
        if value >= CFG["insider_min_value"]:
            hits.append({"insider": root.findtext("reportingOwner/reportingOwnerId/rptOwnerName"), "title": title,
                         "date": date, "shares": int(shares), "value": int(value), "filing": url})
    state["seen"] = list(seen)[-5000:]
    state["hits"][t] = [h for h in hits if h["date"] >= cutoff]
    return state["hits"][t] or None


# ---------- scoring ----------
def grade(s):
    return "A" if s >= 80 else "B" if s >= 65 else "C" if s >= 50 else "D" if s >= 35 else "F"


def score(vol_ratio, opts, ins):
    s = min(max(vol_ratio - 1, 0) / 5, 1) * 40                      # volume surge: up to 40
    if opts:                                                          # options premium: 10-30
        s += min(10 + 20 * math.log10(max(opts[0]["premium"], 1e5) / 1e5) / 1.7, 30)
    if ins:                                                           # executive buying: 20-30
        s += min(20 + 10 * math.log10(max(sum(i["value"] for i in ins), 1e5) / 1e5), 30)
    if (vol_ratio >= 2) + bool(opts) + bool(ins) >= 2:                # several signals agree
        s += 10
    return round(min(s, 100))


def main():
    uni = load_universe()
    cik2t = {c: t for t, c in uni.items()}
    state = {"seen": [], "hits": {}}
    if os.path.exists(STATE_PATH):
        state = json.load(open(STATE_PATH))
    rows = screen(list(uni))
    print(f"universe {len(uni)}, screened {len(rows)}")
    rows.sort(key=lambda r: -r["vol_ratio"])
    by_t = {r["ticker"]: r for r in rows}
    try:
        fresh = recent_form4_issuers(cik2t)
    except Exception as e:
        print("form4 feed:", e); fresh = set()
    deep = {r["ticker"] for r in rows[: CFG["deep_scan_n"]]} | (fresh & by_t.keys()) | (set(state["hits"]) & by_t.keys())
    for t in deep:
        r = by_t[t]
        for name, fn in (("options", lambda: options_signal(t, r["price"])), ("insider", lambda: insider_check(t, uni[t], state))):
            try:
                v = fn()
                if v and name == "options":
                    r["otm_options"] = [h for h in v if h["otm_pct"] >= CFG["otm_min_pct"]][:3]
                    r["options"] = v[:5]
                elif v:
                    r[name] = v
            except Exception as e:
                print(t, name, e)
        if r.get("options"):
            c = sum(o["premium"] for o in r["options"] if o["type"] == "call")
            p = sum(o["premium"] for o in r["options"] if o["type"] == "put")
            r["bias"] = "bullish" if c > 1.5 * p else "bearish" if p > 1.5 * c else "mixed"
    for r in rows:
        r["score"] = score(r["vol_ratio"], r.get("options"), r.get("insider"))
        r["grade"] = grade(r["score"])
    rows.sort(key=lambda r: (-r["score"], -r["dollar_vol"]))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    otm = [{"ticker": r["ticker"], "price": r["price"], **o} for r in rows for o in r.get("otm_options", [])]
    otm.sort(key=lambda o: -o["premium"])
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    json.dump(state, open(STATE_PATH, "w"))
    json.dump({"generated_at": dt.datetime.utcnow().isoformat() + "Z", "universe": len(uni), "scored": len(rows), "otm": otm[:100],
               "results": rows[: CFG["publish_n"]]}, open(os.path.join(ROOT, "docs", "results.json"), "w"))
    print("done")


if __name__ == "__main__":
    main()
