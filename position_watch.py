#!/usr/bin/env python3
"""
position_watch.py - exit alerts for coins you are holding.

ALERT ONLY. It never touches a wallet or private key and never sells anything.
It watches the coins listed in positions.csv and messages you on Telegram when:
  - take-profit price is hit (your plan: sell half, pull your original out)
  - your stop price is hit
  - dump signals show up (price falling fast, liquidity draining)

Uses meme_scanner.py (same folder) for data and Telegram.
Checks only run when GitHub runs the workflow, so alerts can be late.
A fast crash can happen between checks. Alerts are NOT a replacement for a stop order.

  python3 position_watch.py             check every coin in positions.csv once
  python3 position_watch.py --selftest  test the logic offline with fake data

positions.csv, one coin per line:  symbol,mint,entry_mcap[,take_profit_mcap,stop_mcap]
Lines starting with # are ignored. Delete a line when you've fully sold.
Not financial advice. Most meme coins go to zero.
"""
import argparse, json, os, sys, tempfile, time
import meme_scanner as ms

POS_FILE = "positions.csv"
STATE_FILE = "watch_state.json"

# ============================ YOUR EXIT RULES ============================
WATCH = {
    "dump_m5_pct": -20,          # alert if price fell this much in 5 minutes
    "dump_m15_pct": -30,         # or this much in 15 minutes
    "liq_drop_pct": 30,          # alert if liquidity fell this much since the last check
    "min_liquidity_usd": 3_000,  # alert if liquidity is below this
    "cooldown_min": 60,          # repeat a warning no sooner than this
    "nodata_after": 3,           # checks in a row with no data before warning you
}
# =========================================================================


def parse_amount(text):
    """'30500', '30,500', '$30.5K', '1.2M' -> float. Raises ValueError if unusable."""
    s = str(text).strip().replace("$", "").replace(",", "").lower()
    mult = 1.0
    if s.endswith("k"):
        mult, s = 1e3, s[:-1]
    elif s.endswith("m"):
        mult, s = 1e6, s[:-1]
    v = float(s) * mult
    if v <= 0:
        raise ValueError("must be positive")
    return v


def load_positions(path=POS_FILE):
    """Returns (positions, problems). Bad lines are reported, never crash the run."""
    positions, problems = [], []
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return [], []
    for n, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [x.strip() for x in line.split(",")]
        if parts and parts[0].lower() == "symbol":
            continue  # header row
        if len(parts) < 3:
            problems.append(f"line {n}: need symbol,mint,entry_mcap")
            continue
        try:
            entry = parse_amount(parts[2])
            tp = parse_amount(parts[3]) if len(parts) > 3 and parts[3] else entry * ms.CONFIG["take_profit_multiple"]
            stop = parse_amount(parts[4]) if len(parts) > 4 and parts[4] else \
                entry * (1 - ms.CONFIG["max_loss_usd"] / ms.CONFIG["position_usd"])
        except ValueError as e:
            problems.append(f"line {n}: bad number ({e})")
            continue
        if len(parts[1]) < 32:
            problems.append(f"line {n}: the mint address looks too short")
            continue
        positions.append({"symbol": parts[0], "mint": parts[1], "entry": entry, "tp": tp, "stop": stop})
    return positions, problems


def best_pool(mint):
    """The pool for this token with the most liquidity, or None."""
    data = ms.http_json(f"{ms.GT}/networks/solana/tokens/{mint}/pools?include=base_token&page=1")
    if data is None:
        return None
    pools = []
    for item in data.get("data", []) or []:
        p = ms.parse_pool(item)
        if p and p["mint"] == mint:
            pools.append(p)
    return max(pools, key=lambda p: p["liq"]) if pools else None


def due(state, kind, now, cooldown_min):
    last = state.get("alerted", {}).get(kind)
    return last is None or (now - last) >= cooldown_min * 60


def check_position(pos, pool, state, now, w=WATCH):
    """Pure logic. Returns a list of (kind, headline, detail). Updates `state` in place."""
    alerts = []
    mcap, liq = pool["fdv"], pool["liq"]
    mult = mcap / pos["entry"] if pos["entry"] else 0
    state.setdefault("alerted", {})
    where = f"{pos['symbol']} mcap {ms.fmt_usd(mcap)} ({mult:.2f}x your entry of {ms.fmt_usd(pos['entry'])})"

    if mcap >= pos["tp"] and "tp" not in state["alerted"]:
        alerts.append(("tp", "TAKE PROFIT HIT",
                       f"{where}. Your plan: sell half now and pull your original money out."))
    if 0 < mcap <= pos["stop"] and "stop" not in state["alerted"]:
        alerts.append(("stop", "STOP HIT",
                       f"{where}. Your plan said leave at about {ms.fmt_usd(pos['stop'])}. No hoping."))
    if (pool["chg_m5"] <= w["dump_m5_pct"] or pool["chg_m15"] <= w["dump_m15_pct"]) \
            and due(state, "dump", now, w["cooldown_min"]):
        alerts.append(("dump", "DUMP WARNING (checklist Step 14)",
                       f"{where}. Price m5 {pool['chg_m5']:+.0f}% | m15 {pool['chg_m15']:+.0f}%."))
    prev_liq = state.get("last_liq")
    if prev_liq and liq < prev_liq * (1 - w["liq_drop_pct"] / 100) and due(state, "liqdrop", now, w["cooldown_min"]):
        alerts.append(("liqdrop", "LIQUIDITY DRAINING",
                       f"{where}. Liquidity fell from {ms.fmt_usd(prev_liq)} to {ms.fmt_usd(liq)} since the last check."))
    if liq < w["min_liquidity_usd"] and due(state, "lowliq", now, w["cooldown_min"]):
        alerts.append(("lowliq", "LIQUIDITY VERY LOW",
                       f"{where}. Liquidity is only {ms.fmt_usd(liq)}. Selling may move the price a lot."))
    for kind, _, _ in alerts:
        state["alerted"][kind] = now
    state["last_liq"] = liq
    state["nodata"] = 0
    return alerts


def format_alert(pos, pool, headline, detail):
    return "\n".join([
        f"{headline}: {pos['symbol']}",
        detail,
        f"chart: https://dexscreener.com/solana/{pool['pool']}",
        "ALERT ONLY. I can't sell for you. Open your wallet and act on your plan.",
    ])


def load_state(path=STATE_FILE):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state, path=STATE_FILE):
    try:
        with open(path, "w") as f:
            json.dump(state, f)
    except Exception:
        pass


def run_once(now=None):
    now = now or time.time()
    positions, problems = load_positions()
    for p in problems:
        ms.log(f"positions.csv {p}")
    if problems:
        ms.notify("positions.csv has a problem, so some coins aren't being watched:\n" + "\n".join(problems[:5]))
    if not positions:
        ms.log("no positions to watch (positions.csv is empty or missing)")
        return 0
    state = load_state()
    sent = 0
    for pos in positions:
        st = state.setdefault(pos["mint"], {})
        pool = best_pool(pos["mint"])
        time.sleep(1.2)  # stay under the free rate limit
        if pool is None:
            st["nodata"] = st.get("nodata", 0) + 1
            ms.log(f"{pos['symbol']}: no price data ({st['nodata']} in a row)")
            if st["nodata"] >= WATCH["nodata_after"] and due(st, "nodata", now, 180):
                st.setdefault("alerted", {})["nodata"] = now
                ms.notify(f"NO PRICE DATA: {pos['symbol']}\nI couldn't find this coin for {st['nodata']} checks in a row. "
                          f"It may have died, or the mint in positions.csv is wrong. Check it yourself now.")
                sent += 1
            continue
        alerts = check_position(pos, pool, st, now)
        ms.log(f"{pos['symbol']}: mcap {ms.fmt_usd(pool['fdv'])} ({pool['fdv'] / pos['entry']:.2f}x) "
               f"liq {ms.fmt_usd(pool['liq'])} m5 {pool['chg_m5']:+.0f}% m15 {pool['chg_m15']:+.0f}% | alerts {len(alerts)}")
        for _, headline, detail in alerts:
            text = format_alert(pos, pool, headline, detail)
            print("\a\n" + "=" * 60 + "\n" + text + "\n" + "=" * 60, flush=True)
            ms.notify(text)
            sent += 1
    save_state(state)
    return sent


# ----------------------------- selftest -----------------------------
def selftest():
    mint = "M" * 44
    # amounts
    assert parse_amount("30500") == 30500 and parse_amount("$30.5K") == 30500 and parse_amount("1.2M") == 1.2e6
    assert parse_amount("30,500") == 30500
    for bad in ("abc", "-5", "0"):
        try:
            parse_amount(bad)
            raise AssertionError(bad)
        except ValueError:
            pass

    tmp = tempfile.mkdtemp()
    old_cwd = os.getcwd()
    os.chdir(tmp)
    real = (ms.http_json, ms.notify, time.sleep)
    time.sleep = lambda s: None
    sent_msgs = []
    ms.notify = lambda text: sent_msgs.append(text) or True
    try:
        # positions file: defaults, explicit values, comments, a bad line
        with open(POS_FILE, "w") as f:
            f.write(f"# my coins\nsymbol,mint,entry_mcap,take_profit_mcap,stop_mcap\n"
                    f"AAA,{mint},30000\nBBB,{'N' * 44},$20K,50K,12K\nbroken,line\nCCC,short,1000\n")
        pos, problems = load_positions()
        assert [p["symbol"] for p in pos] == ["AAA", "BBB"], pos
        assert abs(pos[0]["tp"] - 60000) < 1e-6 and abs(pos[0]["stop"] - 12000) < 1e-6, pos[0]  # 2x and 40%
        assert pos[1]["tp"] == 50000 and pos[1]["stop"] == 12000
        assert len(problems) == 2, problems

        def pool_item(mcap, liq, m5=0, m15=0, mint_=mint):
            return {"id": "solana_poolX", "attributes": {
                        "address": "poolX", "name": "AAA / SOL", "pool_created_at": "2026-12-27T10:00:00Z",
                        "fdv_usd": str(mcap), "reserve_in_usd": str(liq), "volume_usd": {"h1": "1000"},
                        "transactions": {"m15": {"buys": 10, "sells": 10, "buyers": 10}},
                        "price_change_percentage": {"m5": str(m5), "m15": str(m15), "h1": "0"}},
                    "relationships": {"base_token": {"data": {"id": f"solana_{mint_}"}},
                                      "dex": {"data": {"id": "pumpswap"}}}}

        # fake network
        payload = {"data": []}
        ms.http_json = lambda url, timeout=15, retries=2: payload

        # 1. quiet: price near entry, healthy liquidity -> no alerts
        with open(POS_FILE, "w") as f:
            f.write(f"AAA,{mint},30000\n")
        payload = {"data": [pool_item(33000, 16000)]}
        assert run_once(now=1000) == 0 and not sent_msgs

        # 2. take profit fires once, not on every check
        payload = {"data": [pool_item(63000, 16000)]}
        assert run_once(now=2000) == 1 and "TAKE PROFIT" in sent_msgs[-1] and "sell half" in sent_msgs[-1]
        assert run_once(now=3000) == 0
        # 3. stop hit
        payload = {"data": [pool_item(11000, 16000)]}
        assert run_once(now=4000) == 1 and "STOP HIT" in sent_msgs[-1]
        # 4. dump signal, cooldown holds, then repeats after cooldown
        n = len(sent_msgs)
        payload = {"data": [pool_item(25000, 16000, m5=-25, m15=-40)]}
        assert run_once(now=5000) == 1 and "DUMP" in sent_msgs[-1]
        assert run_once(now=5600) == 0 and len(sent_msgs) == n + 1
        assert run_once(now=5000 + 3601) == 1
        # 5. liquidity draining (state remembers last liquidity)
        payload = {"data": [pool_item(25000, 8000)]}
        run_once(now=20000)  # liquidity 16000 -> 8000 (-50%)
        assert any("LIQUIDITY DRAINING" in m for m in sent_msgs)
        # 6. very low liquidity
        payload = {"data": [pool_item(25000, 1500)]}
        run_once(now=40000)
        assert any("LIQUIDITY VERY LOW" in m for m in sent_msgs)
        # 7. no data for several checks in a row -> one warning
        os.remove(STATE_FILE)
        payload = {"data": []}
        counts = [run_once(now=60000 + i * 100) for i in range(4)]
        assert counts[:2] == [0, 0] and counts[2] == 1 and counts[3] == 0, counts
        assert "NO PRICE DATA" in sent_msgs[-1]
        # 8. network failure (None) counts as no data, never crashes
        ms.http_json = lambda url, timeout=15, retries=2: None
        run_once(now=90000)
        # 9. a different token's pool is ignored
        os.remove(STATE_FILE)
        ms.http_json = lambda url, timeout=15, retries=2: {"data": [pool_item(63000, 16000, mint_="Z" * 44)]}
        assert best_pool(mint) is None
        # 10. a bad positions line sends one warning but the good coin is still watched
        with open(POS_FILE, "w") as f:
            f.write(f"AAA,{mint},30000\nbroken,line\n")
        sent_msgs.clear()
        ms.http_json = lambda url, timeout=15, retries=2: {"data": [pool_item(63000, 16000)]}
        run_once(now=100000)
        assert any("positions.csv has a problem" in m for m in sent_msgs)
        assert any("TAKE PROFIT" in m for m in sent_msgs)
        # 11. empty / missing file does nothing
        os.remove(POS_FILE)
        assert run_once(now=1) == 0
    finally:
        ms.http_json, ms.notify, time.sleep = real
        os.chdir(old_cwd)
    print("selftest ok: amounts, defaults, bad lines, take profit, stop, dump, liquidity, no-data and cooldowns all pass")


def main():
    ap = argparse.ArgumentParser(description="Alert-only exit watcher for coins you hold")
    ap.add_argument("--selftest", action="store_true", help="run offline tests")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    run_once()


if __name__ == "__main__":
    main()
