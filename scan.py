#!/usr/bin/env python3
"""Daily full-market buy-timing scanner for the stock-timing mini-app.

Scans every symbol in data/kr_stocks.json (KOSPI+KOSDAQ) or data/us_stocks.json
(NYSE/Nasdaq/CBOE/TXSE) using Yahoo Finance daily chart data and writes
scan_kr.json / scan_us.json to the repository root.

The rules and the consensus score are the same as analyze_stock() in the
mini-app backend (mini-apps/stock-timing-web-v2/app.py):

  buy hits (0~4):
    - Bollinger %B(20, 2) <= 2
    - Stochastic %K(14)   <= 15
    - CCI(20)             <= -130
    - RSI(14)             <= 28
  score = round((trend + meanRev + supply + macro) / 4)   (each clamped 0~100)
    trend   = clamp(50 + ((price - MA20) / MA20) * 300 + (12 if price >= MA100 else -10))
    meanRev = clamp(100 - RSI * 0.9 + (15 if %B < 20 else 0))
    supply  = clamp(48 + (14 if changePct > 0 else -8) + min(18, (volRatio - 1) * 20))
    macro   = clamp(78 - max(0, VIX - 14) * 3.0 - max(0, DXY - 102) * 3.8)
  tiers:
    strong = score >= 80 or buyHits >= 3
    review = 70 <= score <= 79 (and not strong)
    near   = the next 20 by (buyHits, score) desc

Usage:
    python scan.py --market KR
    python scan.py --market US
    python scan.py --market ALL
    python scan.py --market KR --limit 50 --outdir /tmp/scan-test
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from typing import Any

# curl_cffi impersonates a real Chrome TLS fingerprint, which is what keeps
# Yahoo's chart API from answering 429 on bulk scans (plain `requests` gets
# throttled after ~50 symbols). Falls back to requests if curl_cffi is absent.
try:
    from curl_cffi import requests as http_client
    _IMPERSONATE = "chrome"
except ImportError:  # pragma: no cover - fallback path
    import requests as http_client  # type: ignore[no-redef]
    _IMPERSONATE = None

KST = timezone(timedelta(hours=9))
BASE_DIR = Path(__file__).resolve().parent
HOSTS = (
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
)
USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
)

_thread_local = threading.local()
_stats_lock = threading.Lock()
STATS = {"429": 0, "5xx": 0, "timeout": 0, "network": 0, "bad": 0}
# Shared cool-down when Yahoo starts answering 429; every worker waits for it.
_backoff_lock = threading.Lock()
_backoff_until = 0.0


def _session():
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        if _IMPERSONATE:
            sess = http_client.Session(impersonate=_IMPERSONATE)
            sess.headers.update(
                {
                    "Accept": "application/json,text/plain,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                }
            )
        else:
            sess = http_client.Session()
            sess.headers.update(
                {
                    "User-Agent": random.choice(USER_AGENTS),
                    "Accept": "application/json,text/plain,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                }
            )
        _thread_local.session = sess
    return sess


def _bump(key: str) -> None:
    with _stats_lock:
        STATS[key] = STATS.get(key, 0) + 1


def _set_backoff(seconds: float) -> None:
    global _backoff_until
    with _backoff_lock:
        _backoff_until = max(_backoff_until, time.time() + seconds)


def _wait_backoff() -> None:
    while True:
        with _backoff_lock:
            remaining = _backoff_until - time.time()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 2.0))


# ---------------------------------------------------------------------------
# Yahoo Finance chart fetch
# ---------------------------------------------------------------------------

def fetch_chart(symbol: str, range_str: str = "1y", retries: int = 4, timeout: float = 12.0) -> dict[str, Any] | None:
    """Fetch daily bars for one symbol. Returns None for unknown/invalid tickers."""
    sess = _session()
    params = {"range": range_str, "interval": "1d"}
    path = f"/v8/finance/chart/{quote(symbol, safe='')}"
    last_exc: Exception | None = None
    for attempt in range(retries):
        _wait_backoff()
        host = HOSTS[(attempt + (hash(symbol) & 1)) % len(HOSTS)]
        try:
            r = sess.get(host + path, params=params, timeout=timeout)
        except Exception as e:  # noqa: BLE001 - timeout / network hiccup, retry
            msg = str(e).lower()
            _bump("timeout" if ("timed out" in msg or "timeout" in msg) else "network")
            last_exc = e
            time.sleep(0.8 * (attempt + 1) + random.random() * 0.4)
            continue

        if r.status_code == 200:
            try:
                return parse_chart(r.json(), symbol)
            except Exception:  # noqa: BLE001 - malformed payload, treat as retryable
                _bump("bad")
                last_exc = ValueError("malformed chart payload")
                time.sleep(0.5 * (attempt + 1))
                continue
        if r.status_code in (400, 404):
            # Unknown / delisted ticker — no point retrying.
            return None
        if r.status_code == 429:
            _bump("429")
            cool = min(30.0, 2.5 * (2 ** attempt)) + random.random()
            _set_backoff(cool)
            time.sleep(0.2 + random.random() * 0.3)
            continue
        if r.status_code >= 500:
            _bump("5xx")
            time.sleep(1.0 * (attempt + 1) + random.random() * 0.5)
            continue
        # Other 4xx (e.g. 401 crumb-less edge) — short retry then give up.
        time.sleep(0.6 * (attempt + 1))
    return None


def parse_chart(payload: dict[str, Any], symbol: str) -> dict[str, Any] | None:
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        return None
    item = res[0]
    meta = item.get("meta") or {}
    ts_list = item.get("timestamp") or []
    quote_data = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quote_data.get("open") or []
    highs = quote_data.get("high") or []
    lows = quote_data.get("low") or []
    closes = quote_data.get("close") or []
    vols = quote_data.get("volume") or []

    bars: list[list[Any]] = []
    for i, t in enumerate(ts_list):
        if i >= len(closes):
            break
        c = closes[i]
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        v = vols[i] if i < len(vols) else 0
        if c is None or o is None or h is None or l is None:
            continue
        dt = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")
        bars.append([dt, round(float(o), 2), round(float(h), 2), round(float(l), 2), round(float(c), 2), int(v or 0)])
    if not bars:
        return None

    price = round(float(meta.get("regularMarketPrice") or bars[-1][4]), 2)
    if len(bars) >= 2:
        prev_c = bars[-2][4]
        change = round(price - prev_c, 2)
        change_pct = round(((price - prev_c) / prev_c) * 100, 2) if prev_c else 0.0
    else:
        change = 0.0
        change_pct = 0.0

    return {
        "symbol": symbol,
        "currency": meta.get("currency", "USD"),
        "price": price,
        "changePct": change_pct,
        "longName": meta.get("longName") or meta.get("shortName") or symbol,
        "bars": bars,
    }


# ---------------------------------------------------------------------------
# Indicators (identical to app.py)
# ---------------------------------------------------------------------------

def sma(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(vals)
    if n <= 0:
        return out
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = round(s / n, 2)
    return out


def rsi_series(closes: list[float], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        if d >= 0:
            gains += d
        else:
            losses -= d
    avg_g = gains / n
    avg_l = losses / n
    out[n] = 100.0 if avg_l == 0 else round(100 - 100 / (1 + avg_g / avg_l), 2)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        avg_g = (avg_g * (n - 1) + g) / n
        avg_l = (avg_l * (n - 1) + l) / n
        out[i] = 100.0 if avg_l == 0 else round(100 - 100 / (1 + avg_g / avg_l), 2)
    return out


def bollinger(closes: list[float], n: int = 20, k: float = 2.0):
    mid = sma(closes, n)
    up: list[float | None] = [None] * len(closes)
    lo: list[float | None] = [None] * len(closes)
    pb: list[float | None] = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        m = mid[i]
        if m is None:
            continue
        w = closes[i - n + 1 : i + 1]
        var = sum((x - m) ** 2 for x in w) / n
        sd = math.sqrt(var)
        u = m + k * sd
        l = m - k * sd
        up[i] = round(u, 2)
        lo[i] = round(l, 2)
        pb[i] = round(((closes[i] - l) / (u - l)) * 100, 1) if (u - l) > 0 else 50.0
    return up, mid, lo, pb


def stoch_k(highs: list[float], lows: list[float], closes: list[float], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        hh = max(highs[i - n + 1 : i + 1])
        ll = min(lows[i - n + 1 : i + 1])
        out[i] = round(((closes[i] - ll) / (hh - ll)) * 100, 1) if hh > ll else 50.0
    return out


def cci_series(highs: list[float], lows: list[float], closes: list[float], n: int = 20) -> list[float | None]:
    tps = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(len(closes))]
    out: list[float | None] = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = tps[i - n + 1 : i + 1]
        m = sum(w) / n
        md = sum(abs(x - m) for x in w) / n
        out[i] = round((tps[i] - m) / (0.015 * md), 1) if md > 0 else 0.0
    return out


def clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


# ---------------------------------------------------------------------------
# Exclusion filter (user-approved 2026-12-29: drop SPACs and delisting crashes)
#  1) SPAC: name has '스팩'/'기업인수목적' or the English word SPAC. US SPACs are
#     named '... Acquisition Corp', so 'Acquisition'/'Blank Check' counts too (US only).
#     English matches use word boundaries so 'Space' is not caught.
#  2) Delisting / abnormal crash (KR only): KRX daily price limit is ±30%, so a
#     daily drop <= -35% is outside the limit (정리매매·상장폐지 등). Delisting trading
#     usually lasts several sessions, so a close-to-close drop <= -35% anywhere in
#     the last 10 bars also excludes the symbol. US has no price limit -> not applied.
#  Low-priced(동전주) stocks are NOT excluded unless they match the above.
# ---------------------------------------------------------------------------
KR_CRASH_PCT = -35.0
KR_CRASH_LOOKBACK_BARS = 10
_SPAC_KR_WORDS = ("스팩", "기업인수목적")
_SPAC_LATIN_RE = re.compile(r"(?<![A-Za-z])SPAC(?![A-Za-z])", re.IGNORECASE)
_US_SPAC_RE = re.compile(r"(?<![A-Za-z])(?:acquisition|blank\s+check)(?![A-Za-z])", re.IGNORECASE)


def exclusion_reason(row: dict[str, Any], market: str) -> str | None:
    """Return 'spac' | 'crash' if the scan row must be dropped, else None."""
    name = str(row.get("name") or "").strip()
    mkt = str(market or "").upper()
    if any(w in name for w in _SPAC_KR_WORDS) or _SPAC_LATIN_RE.search(name):
        return "spac"
    if mkt == "US" and _US_SPAC_RE.search(name):
        return "spac"
    if mkt == "KR":
        try:
            cp = float(row.get("changePct"))
        except (TypeError, ValueError):
            cp = None
        if cp is not None and cp <= KR_CRASH_PCT:
            return "crash"
        if row.get("_recentCrash"):
            return "crash"
    return None


# ---------------------------------------------------------------------------
# Scoring (same as analyze_stock / api_scanner in app.py)
# ---------------------------------------------------------------------------

def score_symbol(raw: dict[str, Any], name: str, exchange: str, vix_val: float, dxy_val: float) -> dict[str, Any] | None:
    bars = raw.get("bars") or []
    if len(bars) < 30:
        return None
    closes = [b[4] for b in bars]
    highs = [b[2] for b in bars]
    lows = [b[3] for b in bars]
    vols = [b[5] for b in bars]
    last = bars[-1]
    price = raw["price"]
    n = len(bars)

    ma20 = sma(closes, 20)
    ma60 = sma(closes, 60)
    ma100 = sma(closes, 100)
    _bb_up, _bb_mid, bb_lo, bb_pb = bollinger(closes, 20, 2.0)
    rsi = rsi_series(closes, 14)
    sk = stoch_k(highs, lows, closes, 14)
    cci = cci_series(highs, lows, closes, 20)

    cur_pb = bb_pb[-1] if bb_pb[-1] is not None else 50.0
    cur_sk = sk[-1] if sk[-1] is not None else 50.0
    cur_cci = cci[-1] if cci[-1] is not None else 0.0
    cur_rsi = rsi[-1] if rsi[-1] is not None else 50.0
    cur_ma100 = ma100[-1] if ma100[-1] is not None else (ma60[-1] or price)
    above_100 = price >= cur_ma100

    buy_hits = [cur_pb <= 2.0, cur_sk <= 15.0, cur_cci <= -130.0, cur_rsi <= 28.0]
    b_hit = int(sum(1 for h in buy_hits if h))

    change_pct = raw.get("changePct", 0.0)
    # KR: was there a single-day close-to-close drop <= -35% within the last 10 bars?
    crash_recent = False
    for i in range(max(1, n - KR_CRASH_LOOKBACK_BARS), n):
        prev = closes[i - 1]
        if prev > 0 and ((closes[i] - prev) / prev) * 100 <= KR_CRASH_PCT:
            crash_recent = True
            break
    trend_score = int(round(clamp(50 + ((price - (ma20[-1] or price)) / max(1e-6, ma20[-1] or price)) * 300 + (12 if above_100 else -10))))
    rev_score = int(round(clamp(100 - cur_rsi * 0.9 + (15 if cur_pb < 20 else 0))))
    vol20 = sum(vols[max(0, n - 20) :]) / max(1, len(vols[max(0, n - 20) :]))
    vol_ratio = (last[5] / vol20) if vol20 > 0 else 1.0
    supply_score = int(round(clamp(48 + (14 if change_pct > 0 else -8) + min(18, (vol_ratio - 1) * 20))))
    macro_score = int(round(clamp(78 - max(0, vix_val - 14) * 3.0 - max(0, dxy_val - 102) * 3.8)))

    avg_score = int(round((trend_score + rev_score + supply_score + macro_score) / 4))

    if avg_score >= 80 or b_hit >= 3:
        tier = "strong"
    elif 70 <= avg_score <= 79:
        tier = "review"
    elif avg_score >= 65:
        tier = "watch"
    else:
        tier = "other"

    is_kr = raw.get("currency") == "KRW"
    return {
        "symbol": raw["symbol"],
        "name": name or raw.get("longName") or raw["symbol"],
        "exchange": exchange,
        "price": price,
        "currency": "KRW" if is_kr else raw.get("currency", "USD"),
        "changePct": round(float(change_pct), 2),
        "score": avg_score,
        "buyHits": b_hit,
        "rsi": round(cur_rsi, 1),
        "above100": bool(above_100),
        "tier": tier,
        # internal, dropped before output
        "_asOf": last[0],
        "_recentCrash": crash_recent,
    }


def fetch_macro() -> tuple[float, float]:
    """Latest VIX and DXY close, same inputs the app's live scanner uses."""
    vix, dxy = 16.0, 104.0
    for sym, default in (("^VIX", 16.0), ("DX-Y.NYB", 104.0)):
        raw = fetch_chart(sym, "3mo", retries=3)
        val = default
        if raw and raw.get("bars"):
            val = float(raw["bars"][-1][4])
        if sym == "^VIX":
            vix = val
        else:
            dxy = val
    return vix, dxy


# ---------------------------------------------------------------------------
# Scan driver
# ---------------------------------------------------------------------------

def run_scan(market: str, catalog_path: Path, outdir: Path, limit: int, workers: int) -> bool:
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    total_catalog = len(catalog)
    if limit and limit > 0:
        catalog = catalog[:limit]
    attempted = len(catalog)

    t0 = time.time()
    vix, dxy = fetch_macro()
    print(f"[{market}] catalog={total_catalog} attempted={attempted} workers={workers} vix={vix:.2f} dxy={dxy:.3f}", flush=True)

    results: list[dict[str, Any]] = []
    failed = 0
    done = 0
    progress_every = max(100, min(500, attempted // 10 or 1))
    last_progress = 0.0

    def work(row: dict[str, Any]):
        try:
            raw = fetch_chart(row["symbol"], "1y")
            if not raw:
                return None
            return score_symbol(raw, row.get("name", ""), row.get("exchange", ""), vix, dxy)
        except Exception:  # noqa: BLE001 - one bad symbol must not stop the scan
            return None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(work, row) for row in catalog]
        for fut in as_completed(futs):
            done += 1
            try:
                res = fut.result()
            except Exception:  # noqa: BLE001
                res = None
            if res is None:
                failed += 1
            else:
                results.append(res)
            now = time.time()
            if done % progress_every == 0 or now - last_progress > 60 or done == attempted:
                elapsed = now - t0
                rate = done / elapsed if elapsed > 0 else 0
                eta = (attempted - done) / rate if rate > 0 else 0
                print(
                    f"[{market}] {done}/{attempted} ok={len(results)} fail={failed} "
                    f"rate={rate:.1f}/s elapsed={elapsed:.0f}s eta={eta:.0f}s 429={STATS['429']} 5xx={STATS['5xx']} timeout={STATS['timeout']} net={STATS['network']}",
                    flush=True,
                )
                last_progress = now

    elapsed = time.time() - t0
    print(
        f"[{market}] finished in {elapsed:.1f}s: scanned={len(results)} failed={failed} "
        f"429={STATS['429']} 5xx={STATS['5xx']} timeout={STATS['timeout']} network={STATS['network']} bad={STATS['bad']}",
        flush=True,
    )

    # Safety guard: don't overwrite a good file with an empty/throttled scan.
    if attempted > 0 and len(results) < max(10, attempted * 0.3):
        print(f"[{market}] ERROR: only {len(results)}/{attempted} symbols scanned — refusing to overwrite output", file=sys.stderr, flush=True)
        return False
    if not results:
        print(f"[{market}] ERROR: nothing scanned", file=sys.stderr, flush=True)
        return False

    results.sort(key=lambda x: (x["buyHits"], x["score"]), reverse=True)
    for r in results:
        r["tier"] = "strong" if (r["score"] >= 80 or r["buyHits"] >= 3) else ("review" if 70 <= r["score"] <= 79 else ("watch" if r["score"] >= 65 else "other"))

    # Drop SPAC and delisting-crash symbols before building the published tiers.
    kept: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for r in results:
        reason = exclusion_reason(r, market)
        if reason:
            excluded.append({"symbol": r["symbol"], "name": r["name"], "reason": reason, "changePct": r["changePct"], "tier": r["tier"]})
        else:
            kept.append(r)
    results = kept
    ex_spac = sum(1 for e in excluded if e["reason"] == "spac")
    ex_crash = len(excluded) - ex_spac
    if excluded:
        print(
            f"[{market}] excluded={len(excluded)} (spac={ex_spac}, crash={ex_crash}): "
            + ", ".join(f"{e['symbol']} {e['name']} [{e['reason']}]" for e in excluded[:40]),
            flush=True,
        )

    strong = [r for r in results if r["tier"] == "strong"]
    review = [r for r in results if r["tier"] == "review"]
    near = [r for r in results if r["tier"] not in ("strong", "review")][:20]

    as_of = max(r["_asOf"] for r in results) if results else datetime.now(KST).strftime("%Y-%m-%d")
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")

    def public(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "symbol": r["symbol"],
            "name": r["name"],
            "price": r["price"],
            "currency": r["currency"],
            "changePct": r["changePct"],
            "score": r["score"],
            "buyHits": r["buyHits"],
            "rsi": r["rsi"],
            "above100": r["above100"],
            "tier": r["tier"],
        }

    out = {
        "market": market,
        "asOf": as_of,
        "updatedAt": now_kst,
        "scanned": len(results),
        "totalCatalog": total_catalog,
        "failed": failed,
        "excluded": {"total": len(excluded), "spac": ex_spac, "crash": ex_crash, "items": excluded},
        "strong": [public(r) for r in strong],
        "review": [public(r) for r in review],
        "near": [public(r) for r in near],
    }

    outdir.mkdir(parents=True, exist_ok=True)
    target = outdir / f"scan_{market.lower()}.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, target)
    print(
        f"[{market}] wrote {target} asOf={as_of} updatedAt={now_kst} scanned={len(results)} "
        f"strong={len(strong)} review={len(review)} near={len(near)} excluded={len(excluded)}",
        flush=True,
    )
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="KR/US daily stock timing scanner")
    ap.add_argument("--market", choices=["KR", "US", "ALL"], default="ALL")
    ap.add_argument("--limit", type=int, default=0, help="scan only the first N symbols of each catalog (testing)")
    ap.add_argument("--workers", type=int, default=int(os.environ.get("SCAN_WORKERS", "4")))
    ap.add_argument("--data-dir", default=str(BASE_DIR / "data"))
    ap.add_argument("--outdir", default=str(BASE_DIR))
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    outdir = Path(args.outdir)
    markets = ["KR", "US"] if args.market == "ALL" else [args.market]

    ok_all = True
    for mkt in markets:
        ok = run_scan(
            mkt,
            data_dir / f"{mkt.lower()}_stocks.json",
            outdir,
            args.limit,
            max(1, args.workers),
        )
        ok_all = ok_all and ok
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
