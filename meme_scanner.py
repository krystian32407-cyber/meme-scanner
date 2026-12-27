#!/usr/bin/env python3
"""
meme_scanner.py - Solana new-coin scanner built from Chris's trade checklist.

ALERT ONLY. It never touches a wallet or private key and never buys anything.
It finds coins that pass your checklist and tells you. You make the call.
No dependencies: Python 3.9+ standard library only.

  python3 meme_scanner.py             scan every minute, alert when a coin passes
  python3 meme_scanner.py --once -v   one scan, shows WHY coins were rejected
  python3 meme_scanner.py --selftest  test the filter logic offline with fake data
  python3 meme_scanner.py --ping      send a Telegram test message

Phone alerts (optional): set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID env vars.
Data: GeckoTerminal (new + trending Solana pools) and RugCheck (holders, contract).
Not financial advice. Most meme coins go to zero. A pass here is NOT a buy signal.
"""
import argparse, csv, json, os, sys, time, tempfile
import urllib.request, urllib.error, urllib.parse
from collections import Counter
from datetime import datetime, timezone

# ============================ YOUR CRITERIA ============================
CONFIG = {
    # Steps 1, 8, 9: your plan for every trade
    "position_usd": 8.0,
    "max_loss_usd": 5.0,
    "take_profit_multiple": 2.0,      # sell half at 2x, pull your original out

    # Step 2: age (not a dead newborn, not already old news)
    "min_age_min": 10,
    "max_age_min": 180,

    # Step 3: is it actually popping? (FDV = market cap on these coins)
    "min_fdv_usd": 15_000,
    "max_fdv_usd": 250_000,           # Step 13: don't chase what already ran
    "min_vol_h1_usd": 15_000,
    "min_buyers_m15": 25,             # real buyers, not 2 wallets
    "min_txns_m15": 60,
    "min_buy_sell_ratio_m15": 0.9,    # buys / sells

    # Steps 13-14: price action. Not dumping, not already vertical.
    "min_change_m5_pct": -8,
    "min_change_m15_pct": -12,
    "min_change_h1_pct": -25,
    "max_change_h1_pct": 400,

    # Step 4: liquidity
    "min_liquidity_usd": 5_000,
    "min_liq_to_fdv": 0.08,

    # Steps 5-6: holders and contract (RugCheck). Unknown data = rejected.
    "check_rugcheck": True,
    "max_top10_pct": 30.0,            # pools/bonding curves are excluded
    "min_holders": 150,
    "max_rug_score_norm": 40,         # 0-100, higher = riskier
    "require_mint_revoked": True,
    "require_freeze_revoked": True,

    # How it runs
    "poll_seconds": 60,
    "new_pool_pages": 2,
    "trending_durations": ["5m", "1h"],
    "realert_hours": 6,
    "log_csv": "scanner_candidates.csv",
    "seen_file": "scanner_seen.json",
}
# ======================================================================

GT = "https://api.geckoterminal.com/api/v2"
RC = "https://api.rugcheck.xyz/v1"
UA = "Mozilla/5.0 (meme-scanner)"


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def http_json(url, timeout=15, retries=2):
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                log(f"rate limited, waiting ({url.split('?')[0]})")
                time.sleep(6 * (attempt + 1))
                continue
            log(f"HTTP {e.code} for {url.split('?')[0]}")
            return None
        except Exception as e:
            log(f"request failed ({e.__class__.__name__}) for {url.split('?')[0]}")
            time.sleep(2)
    return None


def num(x, default=0.0):
    try:
        return default if x is None else float(x)
    except (TypeError, ValueError):
        return default


def fmt_usd(n):
    n = float(n)
    if n >= 1e6:
        return f"${n / 1e6:.2f}M"
    if n >= 1e3:
        return f"${n / 1e3:.1f}K"
    return f"${n:.0f}"


# ----------------------------- discovery -----------------------------
def parse_pool(item, now=None):
    """Turn one GeckoTerminal pool object into a flat dict. None if unusable."""
    try:
        a = item["attributes"]
        base_id = (((item.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
        mint = base_id.split("_", 1)[1] if "_" in base_id else ""
        if not mint:
            return None
        now = now or datetime.now(timezone.utc)
        created = datetime.fromisoformat(a["pool_created_at"].replace("Z", "+00:00"))
        tx = a.get("transactions") or {}
        m15 = tx.get("m15") or {}
        pc = a.get("price_change_percentage") or {}
        vol = a.get("volume_usd") or {}
        name = a.get("name", "?")
        dex = (((item.get("relationships") or {}).get("dex") or {}).get("data") or {}).get("id", "")
        return {
            "pool": a.get("address") or item.get("id", "").split("_", 1)[-1],
            "mint": mint, "name": name, "symbol": name.split(" / ")[0].strip(), "dex": dex,
            "age_min": (now - created).total_seconds() / 60,
            "fdv": num(a.get("fdv_usd")), "liq": num(a.get("reserve_in_usd")),
            "vol_h1": num(vol.get("h1")), "vol_m15": num(vol.get("m15")),
            "buys_m15": num(m15.get("buys")), "sells_m15": num(m15.get("sells")),
            "buyers_m15": num(m15.get("buyers")),
            "chg_m5": num(pc.get("m5")), "chg_m15": num(pc.get("m15")), "chg_h1": num(pc.get("h1")),
        }
    except (KeyError, TypeError, ValueError):
        return None


def fetch_pools():
    urls = [f"{GT}/networks/solana/new_pools?include=base_token&page={p}"
            for p in range(1, CONFIG["new_pool_pages"] + 1)]
    urls += [f"{GT}/networks/solana/trending_pools?include=base_token&duration={d}"
             for d in CONFIG["trending_durations"]]
    pools = {}
    for u in urls:
        data = http_json(u)
        for item in (data or {}).get("data", []) or []:
            p = parse_pool(item)
            if p:
                pools.setdefault(p["pool"], p)
        time.sleep(1.2)  # stay under the free rate limit
    return list(pools.values())


# ----------------------------- filters ------------------------------
def check_pool(p, c=CONFIG):
    """Checklist steps 2, 3, 4, 13, 14 using pool data. Returns [(category, detail)]."""
    r = []
    if p["age_min"] < c["min_age_min"]:
        r.append(("age", f"only {p['age_min']:.0f}m old"))
    if p["age_min"] > c["max_age_min"]:
        r.append(("age", f"{p['age_min']:.0f}m old, too old"))
    if p["fdv"] <= 0:
        r.append(("size", "no market cap data"))
    elif p["fdv"] < c["min_fdv_usd"]:
        r.append(("size", f"mcap {fmt_usd(p['fdv'])} too small"))
    elif p["fdv"] > c["max_fdv_usd"]:
        r.append(("size", f"mcap {fmt_usd(p['fdv'])} too big, don't chase"))
    if p["vol_h1"] < c["min_vol_h1_usd"]:
        r.append(("volume", f"1h volume {fmt_usd(p['vol_h1'])}"))
    if p["buyers_m15"] < c["min_buyers_m15"]:
        r.append(("buyers", f"{p['buyers_m15']:.0f} buyers in 15m"))
    if p["buys_m15"] + p["sells_m15"] < c["min_txns_m15"]:
        r.append(("buyers", f"{p['buys_m15'] + p['sells_m15']:.0f} txns in 15m"))
    ratio = p["buys_m15"] / max(p["sells_m15"], 1)
    if ratio < c["min_buy_sell_ratio_m15"]:
        r.append(("sells", f"buy/sell ratio {ratio:.2f}"))
    if p["chg_m5"] < c["min_change_m5_pct"] or p["chg_m15"] < c["min_change_m15_pct"]:
        r.append(("dumping", f"m5 {p['chg_m5']:+.0f}% m15 {p['chg_m15']:+.0f}%"))
    if p["chg_h1"] < c["min_change_h1_pct"]:
        r.append(("dumping", f"1h {p['chg_h1']:+.0f}%"))
    if p["chg_h1"] > c["max_change_h1_pct"]:
        r.append(("chasing", f"already {p['chg_h1']:+.0f}% in 1h"))
    if p["liq"] < c["min_liquidity_usd"]:
        r.append(("liquidity", f"liquidity {fmt_usd(p['liq'])}"))
    elif p["fdv"] > 0 and p["liq"] / p["fdv"] < c["min_liq_to_fdv"]:
        r.append(("liquidity", f"liquidity only {p['liq'] / p['fdv']:.0%} of mcap"))
    return r


def authority_state(report, key):
    """'active', 'revoked' or 'unknown'. A key that is present but null = revoked."""
    tok = report.get("token") or {}
    if key in tok:
        return "active" if tok[key] else "revoked"
    if key in report:
        return "active" if report[key] else "revoked"
    return "unknown"


def top10_excluding_pools(report, pool_addr):
    """Sum of the top 10 holders after dropping liquidity pools / bonding curves."""
    skip = {pool_addr}
    for m in report.get("markets") or []:
        for k in ("pubkey", "liquidityA", "liquidityB", "mintLP"):
            if m.get(k):
                skip.add(m[k])
    holders = report.get("topHolders")
    if not holders:
        return None
    kept = [h for h in holders if h.get("address") not in skip and h.get("owner") not in skip]
    return sum(num(h.get("pct")) for h in kept[:10])


def evaluate_rugcheck(summary, report, p, c=CONFIG):
    """Checklist steps 5 and 6. Returns (reasons, info). Unknown data counts as a fail."""
    r, info = [], {}
    summary, report = summary or {}, report or {}
    score = summary.get("score_normalised")
    info["score"] = score
    info["risks"] = [x.get("name", "?") for x in (summary.get("risks") or [])][:3]
    if report.get("rugged") or summary.get("rugged"):
        r.append(("contract", "RugCheck says it already rugged"))
    if score is None:
        r.append(("contract", "no risk score"))
    elif num(score) > c["max_rug_score_norm"]:
        r.append(("contract", f"risk score {num(score):.0f}/100"))
    for key, flag, label in (("mintAuthority", "require_mint_revoked", "mint"),
                             ("freezeAuthority", "require_freeze_revoked", "freeze")):
        st = authority_state(report, key)
        info[label] = st
        if c[flag] and st != "revoked":
            r.append(("contract", f"{label} authority {st}"))
    top10 = top10_excluding_pools(report, p["pool"])
    info["top10"] = top10
    if top10 is None:
        r.append(("holders", "no holder data"))
    elif top10 > c["max_top10_pct"]:
        r.append(("holders", f"top 10 hold {top10:.0f}%"))
    holders = report.get("totalHolders")
    info["holders"] = holders
    if holders is not None and num(holders) < c["min_holders"]:
        r.append(("holders", f"only {num(holders):.0f} holders"))
    info["insiders"] = bool(report.get("graphInsidersDetected"))
    return r, info


# ----------------------------- output -------------------------------
def build_plan(p, c=CONFIG):
    stop = p["fdv"] * (1 - c["max_loss_usd"] / c["position_usd"])
    tp = p["fdv"] * c["take_profit_multiple"]
    return (f"PLAN: in ${c['position_usd']:.0f} | stop -${c['max_loss_usd']:.0f} (mcap ~{fmt_usd(stop)}) "
            f"| sell half at {c['take_profit_multiple']:g}x (mcap ~{fmt_usd(tp)})")


def format_alert(p, info, dupes):
    top10 = f"{info['top10']:.0f}%" if info.get("top10") is not None else "n/a"
    lines = [
        f"CANDIDATE: {p['symbol']}  ({p['age_min']:.0f}m old, {p['dex'] or 'dex n/a'})",
        f"mcap {fmt_usd(p['fdv'])} | liq {fmt_usd(p['liq'])} | vol 1h {fmt_usd(p['vol_h1'])}",
        f"buyers 15m {p['buyers_m15']:.0f} | buy/sell {p['buys_m15'] / max(p['sells_m15'], 1):.2f} "
        f"| chg m5 {p['chg_m5']:+.0f}% m15 {p['chg_m15']:+.0f}% h1 {p['chg_h1']:+.0f}%",
        f"top10 {top10} | holders {info.get('holders') if info.get('holders') is not None else 'n/a'} "
        f"| mint {info.get('mint', '-')} | freeze {info.get('freeze', '-')} | rug score {info.get('score')}",
    ]
    if info.get("risks"):
        lines.append("RugCheck flags: " + ", ".join(info["risks"]))
    if info.get("insiders"):
        lines.append("WARNING: RugCheck detected insider wallet networks")
    if dupes:
        lines.append(f"WARNING: {dupes} other new pool(s) share this name. Verify the mint!")
    lines += [
        build_plan(p),
        f"mint: {p['mint']}",
        f"chart: https://dexscreener.com/solana/{p['pool']}",
        f"check: https://rugcheck.xyz/tokens/{p['mint']}",
        "STILL MANUAL: bundlers/snipers/dev % (Bubblemaps), why is it moving (Step 7), "
        "max loss + exit written down (Steps 1, 8, 9)",
    ]
    return "\n".join(lines)


def notify(text):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data), timeout=15)
        return True
    except Exception as e:
        log(f"telegram failed ({e.__class__.__name__})")
        return False


def log_csv(p, info):
    path = CONFIG["log_csv"]
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "symbol", "mint", "pool", "age_min", "mcap", "liq", "vol_h1",
                        "buyers_m15", "top10_pct", "rug_score"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), p["symbol"], p["mint"], p["pool"],
                    f"{p['age_min']:.0f}", f"{p['fdv']:.0f}", f"{p['liq']:.0f}", f"{p['vol_h1']:.0f}",
                    f"{p['buyers_m15']:.0f}", info.get("top10"), info.get("score")])


def load_seen():
    try:
        with open(CONFIG["seen_file"]) as f:
            return json.load(f)
    except Exception:
        return {}


def save_seen(seen):
    try:
        with open(CONFIG["seen_file"], "w") as f:
            json.dump(seen, f)
    except Exception:
        pass


# ------------------------------ scan --------------------------------
def scan_once(verbose=False, seen=None):
    seen = load_seen() if seen is None else seen
    pools = fetch_pools()
    names = Counter(p["symbol"].lower() for p in pools)
    rejects, alerts = Counter(), 0
    passed_pool = 0
    for p in pools:
        reasons = check_pool(p)
        if reasons:
            rejects[reasons[0][0]] += 1
            if verbose:
                log(f"skip {p['symbol']}: " + "; ".join(d for _, d in reasons))
            continue
        passed_pool += 1
        last = seen.get(p["mint"], 0)
        if time.time() - last < CONFIG["realert_hours"] * 3600:
            rejects["already alerted"] += 1
            continue
        info = {}
        if CONFIG["check_rugcheck"]:
            summary = http_json(f"{RC}/tokens/{p['mint']}/report/summary")
            time.sleep(1)
            report = http_json(f"{RC}/tokens/{p['mint']}/report")
            time.sleep(1)
            if summary is None and report is None:
                rejects["rugcheck unreachable"] += 1
                continue
            reasons, info = evaluate_rugcheck(summary, report, p)
            if reasons:
                rejects[reasons[0][0]] += 1
                if verbose:
                    log(f"skip {p['symbol']} (RugCheck): " + "; ".join(d for _, d in reasons))
                continue
        alerts += 1
        seen[p["mint"]] = time.time()
        text = format_alert(p, info, names[p["symbol"].lower()] - 1)
        print("\a\n" + "=" * 60 + "\n" + text + "\n" + "=" * 60, flush=True)
        notify(text)
        log_csv(p, info)
    save_seen(seen)
    log(f"scanned {len(pools)} pools | passed pool filters {passed_pool} | alerts {alerts} | "
        f"rejected: {dict(rejects) or 'none'}")
    return alerts


# ----------------------------- selftest -----------------------------
def selftest():
    global http_json
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)

    def item(mint, name, age_min, fdv, liq, vol_h1, buys, sells, buyers, m5, m15, h1):
        created = datetime.fromtimestamp(now.timestamp() - age_min * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"id": f"solana_pool{mint}", "type": "pool",
                "attributes": {"address": f"pool{mint}", "name": f"{name} / SOL", "pool_created_at": created,
                               "fdv_usd": str(fdv), "market_cap_usd": None, "reserve_in_usd": str(liq),
                               "volume_usd": {"m15": "9000", "h1": str(vol_h1)},
                               "transactions": {"m15": {"buys": buys, "sells": sells, "buyers": buyers, "sellers": 10}},
                               "price_change_percentage": {"m5": str(m5), "m15": str(m15), "h1": str(h1)}},
                "relationships": {"base_token": {"data": {"id": f"solana_{mint}"}},
                                  "dex": {"data": {"id": "pumpswap"}}}}

    good = parse_pool(item("GOOD", "MONO", 29, 30700, 9000, 186000, 120, 80, 90, 4, 9, 45), now)
    assert good and good["mint"] == "GOOD" and good["symbol"] == "MONO", good
    assert check_pool(good) == [], check_pool(good)

    cases = {
        "age": item("A", "NEW", 3, 30000, 9000, 50000, 120, 80, 90, 4, 9, 45),
        "size": item("B", "BIG", 60, 900000, 90000, 500000, 120, 80, 90, 4, 9, 45),
        "volume": item("C", "DEAD", 60, 30000, 9000, 800, 120, 80, 90, 4, 9, 45),
        "buyers": item("D", "FEW", 60, 30000, 9000, 50000, 120, 80, 4, 4, 9, 45),
        "sells": item("E", "DUMP", 60, 30000, 9000, 50000, 40, 90, 60, 4, 9, 45),
        "dumping": item("F", "SLIDE", 60, 30000, 9000, 50000, 120, 80, 90, -20, -30, -40),
        "chasing": item("G", "MOON", 60, 30000, 9000, 50000, 120, 80, 90, 4, 9, 900),
        "liquidity": item("H", "THIN", 60, 30000, 900, 50000, 120, 80, 90, 4, 9, 45),
    }
    for want, it in cases.items():
        p = parse_pool(it, now)
        got = {cat for cat, _ in check_pool(p)}
        assert want in got, (want, got)

    pool = "poolGOOD"
    holders = [{"address": "curve", "owner": "curve", "pct": 55}] + \
              [{"address": f"w{i}", "owner": f"o{i}", "pct": 2.5} for i in range(12)]
    report_ok = {"token": {"mintAuthority": None, "freezeAuthority": None}, "totalHolders": 746,
                 "markets": [{"pubkey": "curve", "liquidityA": "x", "liquidityB": "y"}], "topHolders": holders}
    summary_ok = {"score_normalised": 12, "risks": [{"name": "Low amount of LP providers"}]}
    reasons, info = evaluate_rugcheck(summary_ok, report_ok, good)
    assert reasons == [], reasons
    assert abs(info["top10"] - 25.0) < 1e-9, info  # curve excluded, 10 x 2.5%

    bad_report = json.loads(json.dumps(report_ok))
    bad_report["token"]["mintAuthority"] = "SomeWallet"
    assert any("mint" in d for _, d in evaluate_rugcheck(summary_ok, bad_report, good)[0])
    heavy = json.loads(json.dumps(report_ok))
    heavy["topHolders"] = [{"address": f"w{i}", "owner": f"o{i}", "pct": 6} for i in range(12)]
    assert any(c == "holders" for c, _ in evaluate_rugcheck(summary_ok, heavy, good)[0])
    assert any(c == "contract" for c, _ in evaluate_rugcheck({"score_normalised": 85}, report_ok, good)[0])
    unknown = {"markets": [], "topHolders": holders}
    assert any("unknown" in d for _, d in evaluate_rugcheck(summary_ok, unknown, good)[0])
    assert "$61.4K" in build_plan(good)  # 2x of $30.7K

    # end-to-end with canned network data in a temp folder
    tmp = tempfile.mkdtemp()
    old = (CONFIG["log_csv"], CONFIG["seen_file"], os.getcwd(), http_json, CONFIG["poll_seconds"])
    os.chdir(tmp)
    real_sleep = time.sleep
    time.sleep = lambda s: None
    try:
        fresh = item("GOOD", "MONO", 29, 30700, 9000, 186000, 120, 80, 90, 4, 9, 45)
        # use real clock-relative ages for the end-to-end run
        created = datetime.fromtimestamp(time.time() - 29 * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh["attributes"]["pool_created_at"] = created
        dup = item("COPY", "MONO", 20, 20000, 9000, 50000, 120, 80, 90, 4, 9, 45)
        dup["attributes"]["pool_created_at"] = created

        def fake(url, timeout=15, retries=2):
            if "report/summary" in url:
                return summary_ok
            if "/report" in url:
                return report_ok
            return {"data": [fresh, dup]}
        http_json = fake
        n = scan_once(seen={})
        assert n >= 1, n
        assert os.path.exists(CONFIG["log_csv"])
    finally:
        time.sleep = real_sleep
        http_json = old[3]
        os.chdir(old[2])
    print("selftest ok: parsing, every filter, holders/contract logic, plan math and end-to-end run all pass")


def main():
    ap = argparse.ArgumentParser(description="Alert-only Solana meme coin scanner")
    ap.add_argument("--once", action="store_true", help="scan once and exit")
    ap.add_argument("-v", "--verbose", action="store_true", help="show why each coin was rejected")
    ap.add_argument("--selftest", action="store_true", help="run offline tests")
    ap.add_argument("--ping", action="store_true", help="send a Telegram test message and exit")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    if a.ping:
        if not os.getenv("TELEGRAM_BOT_TOKEN") or not os.getenv("TELEGRAM_CHAT_ID"):
            log("PING FAILED: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing")
            sys.exit(1)
        if notify("Scanner connected. Alerts will show up here. (Alert only, no wallet connected.)"):
            log("ping sent, check Telegram")
        else:
            log("PING FAILED: Telegram rejected it. Check the token and chat ID secrets")
            sys.exit(1)
        return
    log(f"scanner started. Alert-only. mcap {fmt_usd(CONFIG['min_fdv_usd'])}-{fmt_usd(CONFIG['max_fdv_usd'])}, "
        f"age {CONFIG['min_age_min']}-{CONFIG['max_age_min']}m. Ctrl+C to stop.")
    if a.once:
        scan_once(a.verbose)
        return
    seen = load_seen()
    try:
        while True:
            scan_once(a.verbose, seen)
            time.sleep(CONFIG["poll_seconds"])
    except KeyboardInterrupt:
        log("stopped")


if __name__ == "__main__":
    main()
