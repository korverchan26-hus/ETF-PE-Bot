"""
Fund valuation bot: VOO, VTI, QQQM, XLI, DXJ, VT, VEA.

Two ways of valuing a fund:

  CAPE (VOO, VTI)
    CAPE = S&P 500 price / average of the last 10 years of inflation-adjusted
    earnings (Robert Shiller's data + today's price from yfinance).
    VTI uses the S&P 500's CAPE: the S&P 500 is about 85% of the US market.
    Tier = where today's CAPE sits in the last 20 years of monthly CAPE.

  Trailing P/E (QQQM, XLI, DXJ, VT, VEA)
    No free CAPE history exists for these, so the bot records each fund's
    trailing P/E from yfinance every run.
    - Until it has PE_MIN_HISTORY_DAYS of its own records, tiers use the fixed
      cut-offs in FUNDS below.
    - After that, tiers are 20% bands of the fund's own P/E history
      (up to the last 20 years). The switch happens quietly and is noted in
      the next email.

Tiers: Cheap, Below average, Fair, Expensive, Very expensive.

Emails (at most ONE per run, everything combined):
  - a fund moves into a CHEAPER tier,
  - a fund rises INTO Expensive or Very expensive,
  - a new tier must hold for 2 runs in a row before it counts,
  - first time a fund is seen: "bot is live" with all readings,
  - data problems (once each).

Env vars:
  SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, EMAIL_TO   (required)
  SHILLER_URL   optional: direct download link for ie_data.xls
                (normally not needed: the bot finds the link on shillerdata.com)
  DRY_RUN=1     print the email instead of sending
  SEND_STATUS=1 email the current readings now
"""
import bisect
import csv
import io
import json
import os
import re
import smtplib
import time
from datetime import datetime, timezone
from email.mime.text import MIMEText
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yfinance as yf

# ---------------------------------------------------------------- config
# method "cape": valued with the S&P 500's CAPE
# method "pe":   valued with the fund's trailing P/E. `cutoffs` = the 4 fixed P/E
#                values between the 5 tiers, used until enough history builds up.
#                These are starting guesses: change them to suit your own view.
FUNDS = {
    "VOO":  {"name": "Vanguard S&P 500 ETF",                "method": "cape"},
    "VTI":  {"name": "Vanguard Total Stock Market ETF",     "method": "cape"},
# P/E cut-offs (Dec 2026): estimated from each index's 10-year average and spread
# (worldperatio), scaled to Yahoo's P/E levels. DXJ uses MSCI Japan and VEA uses
# MSCI EAFE as stand-ins, so treat those two as rougher.
    "QQQM": {"name": "Invesco NASDAQ-100 ETF",              "method": "pe", "cutoffs": [23, 25.3, 27.1, 29.3]},
    "XLI":  {"name": "Industrial Select Sector SPDR",       "method": "pe", "cutoffs": [17.5, 19.5, 21.3, 23.3]},
    "DXJ":  {"name": "WisdomTree Japan Hedged Equity",      "method": "pe", "cutoffs": [11.3, 12.1, 12.8, 13.5]},
    "VT":   {"name": "Vanguard Total World Stock ETF",      "method": "pe", "cutoffs": [14.4, 15.6, 16.6, 17.7]},
    "VEA":  {"name": "Vanguard FTSE Developed Markets ETF", "method": "pe", "cutoffs": [13, 14, 14.7, 15.5]},
}

WINDOW_YEARS = 20                    # history the percentiles are measured against
PE_MIN_HISTORY_DAYS = 730            # own P/E history needed before switching to percentiles
TIER_NAMES = ["Cheap", "Below average", "Fair", "Expensive", "Very expensive"]
ALERT_WHEN_RISING_INTO = {3, 4}      # Expensive, Very expensive
CONFIRM_RUNS = 2
FAIL_ALERT_AFTER = 3                 # failed fetches in a row before a warning
SHILLER_REFRESH_DAYS = 7             # how often to re-download Shiller data
SHILLER_STALE_DAYS = 120             # data older than this is not trusted for tiers
SHILLER_HOME = "https://shillerdata.com/"
OLD_YALE_URL = "http://www.econ.yale.edu/~shiller/data/ie_data.xls"  # stopped updating 2023

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state.json"
HISTORY_FILE = ROOT / "valuation_history.csv"
SHILLER_CACHE = ROOT / "shiller_cache.csv"
HISTORY_FIELDS = ["date", "ticker", "price", "metric", "value", "percentile", "tier", "basis"]
DRY_RUN = os.getenv("DRY_RUN") == "1"


def now_utc():
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- storage
def load_state():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    # Older VOO-only state (built from out-of-date data): start fresh
    if "funds" not in state:
        state = {k: v for k, v in state.items() if k == "shiller_last_refresh"}
    state.setdefault("funds", {})
    return state


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def load_history():
    if not HISTORY_FILE.exists():
        return []
    with HISTORY_FILE.open(newline="") as f:
        return list(csv.DictReader(f))


def save_history(rows):
    with HISTORY_FILE.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- Shiller data
def _shiller_month(x):
    """Shiller dates are floats: 1871.01 = Jan, 1871.1 = Oct."""
    year = int(x)
    month = int(round((x - year) * 100))
    return f"{year:04d}-{month:02d}"


def parse_shiller(content):
    raw = pd.read_excel(io.BytesIO(content), sheet_name="Data", header=None)
    header_row = None
    for i in range(min(25, len(raw))):
        vals = [str(v).strip() for v in raw.iloc[i].tolist()]
        if {"Date", "P", "E", "CPI", "CAPE"} <= set(vals):
            header_row = i
            break
    if header_row is None:
        raise ValueError("Could not find the Date/P/E/CPI/CAPE header row")

    names = [str(v).strip() for v in raw.iloc[header_row].tolist()]
    pick = {n: names.index(n) for n in ("Date", "P", "E", "CPI", "CAPE")}
    body = raw.iloc[header_row + 1:]
    df = pd.DataFrame({n: pd.to_numeric(body.iloc[:, i], errors="coerce")
                       for n, i in pick.items()})
    df = df.dropna(subset=["Date", "P", "CPI"])
    df["month"] = df["Date"].map(_shiller_month)
    df = df[["month", "P", "E", "CPI", "CAPE"]].drop_duplicates("month", keep="last")
    if len(df) < 12 * 40:
        raise ValueError(f"Only {len(df)} rows parsed; file layout may have changed")
    return df.reset_index(drop=True)


UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) cape-bot"}


def find_shiller_links():
    """Find the current ie_data download link(s) on shillerdata.com."""
    try:
        html = requests.get(SHILLER_HOME, timeout=60, headers=UA).text
    except Exception as e:
        print(f"Could not open {SHILLER_HOME}: {e}")
        return []
    links = []
    for href in re.findall(r'href=["\']([^"\']+)["\']', html, flags=re.I):
        href = href.replace("&amp;", "&")
        if "ie_data" in href.lower() and "trcape" not in href.lower():
            if href.startswith("//"):
                href = "https:" + href
            elif href.startswith("/"):
                href = SHILLER_HOME.rstrip("/") + href
            if href not in links:
                links.append(href)
    print(f"Found on shillerdata.com: {links or 'no ie_data link'}")
    return links


def data_age_days(df):
    latest = datetime.strptime(df["month"].iloc[-1], "%Y-%m").replace(tzinfo=timezone.utc)
    return (now_utc() - latest).days


def download_freshest():
    """Try every source; return the parsed data with the latest month."""
    urls = [u for u in [os.getenv("SHILLER_URL"), *find_shiller_links(), OLD_YALE_URL] if u]
    best = None
    for url in urls:
        try:
            r = requests.get(url, timeout=90, headers=UA)
            r.raise_for_status()
            df = parse_shiller(r.content)
            print(f"  {url[:90]} -> data through {df['month'].iloc[-1]}")
            if best is None or df["month"].iloc[-1] > best["month"].iloc[-1]:
                best = df
            if data_age_days(df) <= SHILLER_STALE_DAYS:
                break               # fresh enough, stop looking
        except Exception as e:
            print(f"  {url[:90]} -> failed: {e}")
    return best


def load_shiller(state):
    """Returns (data, is_fresh)."""
    cached = pd.read_csv(SHILLER_CACHE, dtype={"month": str}) if SHILLER_CACHE.exists() else None
    last = state.get("shiller_last_refresh")
    due = (cached is None or not last or data_age_days(cached) > SHILLER_STALE_DAYS or
           (now_utc() - datetime.fromisoformat(last)).days >= SHILLER_REFRESH_DAYS)
    if due:
        new = download_freshest()
        if new is not None and (cached is None or new["month"].iloc[-1] >= cached["month"].iloc[-1]):
            new.to_csv(SHILLER_CACHE, index=False)
            cached = new
            state["shiller_last_refresh"] = now_utc().isoformat()
    if cached is None:
        return None, False
    return cached, data_age_days(cached) <= SHILLER_STALE_DAYS


def ten_year_real_earnings(df):
    """Average of the last 120 months of earnings, in latest-CPI dollars."""
    cpi_now = df["CPI"].dropna().iloc[-1]
    e = df.dropna(subset=["E", "CPI"]).tail(120)
    if len(e) < 120:
        raise ValueError("Not enough earnings data for a 10-year average")
    real_e = e["E"] * cpi_now / e["CPI"]
    return float(real_e.mean()), e["month"].iloc[-1]


def rolling_window(df):
    cape = df.dropna(subset=["CAPE"])
    cape = cape[cape["CAPE"] > 0].tail(WINDOW_YEARS * 12)
    return cape["CAPE"].to_numpy(), cape["month"].iloc[0], cape["month"].iloc[-1]


# ---------------------------------------------------------------- yfinance
def last_close(symbol, retries=3):
    for attempt in range(retries):
        try:
            h = yf.Ticker(symbol).history(period="5d", auto_adjust=False)
            if not h.empty:
                return round(float(h["Close"].dropna().iloc[-1]), 2)
            print(f"[{symbol}] empty price history (attempt {attempt + 1})")
        except Exception as e:
            print(f"[{symbol}] price error (attempt {attempt + 1}): {e}")
        time.sleep(3 * (attempt + 1))
    return None


def trailing_pe(symbol, retries=3):
    for attempt in range(retries):
        try:
            pe = (yf.Ticker(symbol).info or {}).get("trailingPE")
            if pe and 0 < float(pe) < 200:
                return round(float(pe), 2)
            print(f"[{symbol}] no usable trailingPE: {pe!r} (attempt {attempt + 1})")
        except Exception as e:
            print(f"[{symbol}] P/E error (attempt {attempt + 1}): {e}")
        time.sleep(3 * (attempt + 1))
    return None


# ---------------------------------------------------------------- tiers
def tier_for(value, cutoffs):
    return bisect.bisect_right(cutoffs, value)


def should_alert(old, new):
    return new < old or (new > old and new in ALERT_WHEN_RISING_INTO)


def ordinal(n):
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def pe_history(history, ticker, today):
    """This fund's past P/E records (excluding today), newest last, max 20 years."""
    rows = [r for r in history if r["ticker"] == ticker and r["metric"] == "P/E"
            and r["date"] != today and r["value"]]
    if not rows:
        return [], 0
    first = datetime.strptime(rows[0]["date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    span_days = (now_utc() - first).days
    cutoff = now_utc().replace(year=now_utc().year - WINDOW_YEARS).strftime("%Y-%m-%d")
    vals = [float(r["value"]) for r in rows if r["date"] >= cutoff]
    return vals, span_days


def fmt_cutoffs(c):
    return f"{c[0]} / {c[1]} / {c[2]} / {c[3]}"


# ---------------------------------------------------------------- readings
def read_cape_funds(state, history, today, notes):
    """Returns {ticker: reading} for the CAPE funds (empty if Shiller data is stale)."""
    df, fresh = load_shiller(state)
    if not fresh:
        latest = df["month"].iloc[-1] if df is not None else "none"
        if not state.get("stale_alerted") or os.getenv("SEND_STATUS") == "1":
            notes.append(
                f"⚠️ Shiller's data is out of date (latest month: {latest}), so VOO and VTI "
                "are paused until current data is available.\n"
                "Fix: go to shillerdata.com, right-click the ie_data download button, "
                "copy the link, and save it as a repo secret called SHILLER_URL.")
            state["stale_alerted"] = True
        return {}
    state["stale_alerted"] = False

    avg_real_e, earnings_through = ten_year_real_earnings(df)
    window, w_from, w_to = rolling_window(df)
    cutoffs = [round(float(x), 2) for x in np.percentile(window, [20, 40, 60, 80])]

    spx = last_close("^GSPC")
    if spx is None:
        return {"__spx_failed__": True}
    cape = round(spx / avg_real_e, 2)
    pct = round(100 * float((window <= cape).mean()))
    state["cape_info"] = {"spx": spx, "earnings_through": earnings_through,
                          "window": f"{w_from} to {w_to}"}

    out = {}
    for t, cfg in FUNDS.items():
        if cfg["method"] != "cape":
            continue
        out[t] = {"price": last_close(t), "metric": "CAPE", "value": cape,
                  "percentile": pct, "tier": tier_for(cape, cutoffs), "cutoffs": cutoffs,
                  "basis": f"20-yr percentile"}
    return out


def read_pe_fund(t, cfg, history, today):
    pe = trailing_pe(t)
    if pe is None:
        return None
    vals, span = pe_history(history, t, today)
    if span >= PE_MIN_HISTORY_DAYS and len(vals) >= 250:
        cutoffs = [round(float(x), 2) for x in np.percentile(vals, [20, 40, 60, 80])]
        pct = round(100 * float((np.array(vals) <= pe).mean()))
        basis = f"own-history percentile ({span // 365} yrs)"
    else:
        cutoffs, pct = cfg["cutoffs"], None
        basis = "fixed cut-offs"
    return {"price": last_close(t), "metric": "P/E", "value": pe, "percentile": pct,
            "tier": tier_for(pe, cutoffs), "cutoffs": cutoffs, "basis": basis}


def line(t, r):
    pct = f", {ordinal(r['percentile'])} pct" if r.get("percentile") is not None else ""
    price = f"${r['price']}" if r.get("price") else "price n/a"
    return (f"{t:<5} {TIER_NAMES[r['tier']]:<15} {r['metric']} {r['value']:<6} "
            f"{price}{pct}\n      cut-offs {fmt_cutoffs(r['cutoffs'])}  ({r['basis']})")


# ---------------------------------------------------------------- email
def send(subject, body):
    if DRY_RUN:
        print(f"\n=== DRY RUN EMAIL ===\nSubject: {subject}\n\n{body}\n")
        return
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = os.environ["SMTP_USER"]
    msg["To"] = os.environ["EMAIL_TO"]
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT") or 587)) as s:
        s.starttls()
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(msg)


# ---------------------------------------------------------------- main
def main():
    state = load_state()
    history = load_history()
    today = now_utc().strftime("%Y-%m-%d")
    alerts, new_funds, notes = [], [], []

    readings = read_cape_funds(state, history, today, notes)
    spx_failed = readings.pop("__spx_failed__", False)
    for t, cfg in FUNDS.items():
        if cfg["method"] == "pe":
            r = read_pe_fund(t, cfg, history, today)
            if r:
                readings[t] = r

    for t, cfg in FUNDS.items():
        f = state["funds"].setdefault(t, {})
        r = readings.get(t)
        # A paused CAPE fund (stale Shiller data) is not a fetch failure
        failed = cfg["method"] == "pe" or spx_failed
        if r is None:
            if failed:
                f["fail_count"] = f.get("fail_count", 0) + 1
                if f["fail_count"] == FAIL_ALERT_AFTER:
                    what = "S&P 500 price" if cfg["method"] == "cape" else "trailing P/E"
                    notes.append(f"⚠️ {t}: no {what} from yfinance for "
                                 f"{FAIL_ALERT_AFTER} runs in a row.")
            continue
        f["fail_count"] = 0
        history = [h for h in history if not (h["date"] == today and h["ticker"] == t)]
        history.append({"date": today, "ticker": t, "price": r["price"], "metric": r["metric"],
                        "value": r["value"], "percentile": r["percentile"] if r["percentile"] is not None else "",
                        "tier": r["tier"], "basis": r["basis"]})
        new = r["tier"]

        # First time seen, or switched from fixed cut-offs to own-history percentiles
        if f.get("tier") is None:
            f.update(tier=new, pending_tier=None, pending_count=0, basis=r["basis"],
                     cutoffs=r["cutoffs"] if r["basis"] == "fixed cut-offs" else None)
            new_funds.append(t)
            continue
        # You edited this fund's fixed cut-offs: reset quietly, no alert
        # (also covers state saved before cut-offs were recorded)
        if r["basis"] == "fixed cut-offs" and f.get("cutoffs") != r["cutoffs"]:
            if f["tier"] != new:
                notes.append(f"ℹ️ {t}: cut-offs changed, tier reset to {TIER_NAMES[new]} "
                             f"(was {TIER_NAMES[f['tier']]}).")
            f.update(tier=new, pending_tier=None, pending_count=0, cutoffs=r["cutoffs"])
            continue
        if f.get("basis", "").split(" (")[0] != r["basis"].split(" (")[0]:
            if f.get("basis") == "fixed cut-offs":
                notes.append(f"ℹ️ {t} now has enough history: tiers use its own P/E "
                             f"percentiles instead of fixed cut-offs (now {TIER_NAMES[new]}).")
            f.update(tier=new, pending_tier=None, pending_count=0, basis=r["basis"])
            continue

        if new == f["tier"]:
            f.update(pending_tier=None, pending_count=0)
            continue
        if new == f.get("pending_tier"):
            f["pending_count"] += 1
        else:
            f.update(pending_tier=new, pending_count=1)
        if f["pending_count"] >= CONFIRM_RUNS:
            old = f["tier"]
            f.update(tier=new, pending_tier=None, pending_count=0)
            if should_alert(old, new):
                arrow = "📉" if new < old else "📈"
                alerts.append(f"{arrow} {t}: {TIER_NAMES[old]} → {TIER_NAMES[new]}")

    save_history(history)
    save_state(state)
    for t, r in readings.items():
        print(line(t, r))

    status = os.getenv("SEND_STATUS") == "1"
    if not (alerts or new_funds or notes or status):
        print("No email this run.")
        return

    # Subject
    if alerts:
        subject = "Valuation alert: " + ", ".join(a.split(" ", 1)[1].split(":")[0] + " → " +
                                                    a.split("→ ")[1] for a in alerts)
    elif new_funds:
        subject = "Valuation bot is live" if len(new_funds) == len(FUNDS) else \
                  "Valuation bot: now tracking " + ", ".join(new_funds)
    elif status:
        subject = "Valuation status"
    elif any(n.startswith("⚠️") for n in notes):
        subject = "Valuation bot: data problem"
    else:
        subject = "Valuation bot: update"

    # Body
    parts = []
    if alerts:
        parts.append("TIER CHANGES\n" + "\n".join(alerts))
    if new_funds and len(new_funds) < len(FUNDS):
        parts.append("NEWLY TRACKED: " + ", ".join(new_funds))
    if notes:
        parts.append("\n\n".join(notes))
    if readings:
        table = "\n".join(line(t, readings[t]) for t in FUNDS if t in readings)
        parts.append("ALL FUNDS\n" + table)
    ci = state.get("cape_info")
    if any(FUNDS[t]["method"] == "cape" for t in readings) and ci:
        parts.append(f"CAPE: S&P 500 {ci['spx']:,}, Shiller earnings through "
                     f"{ci['earnings_through']}, percentiles over {ci['window']}.\n"
                     "VOO and VTI share the S&P 500's CAPE, so they move together.")
    parts.append("Cut-offs are the values between Cheap / Below avg / Fair / Expensive / Very expensive.")
    send(subject, ("\n\n" + "-" * 40 + "\n\n").join(parts))


if __name__ == "__main__":
    main()
