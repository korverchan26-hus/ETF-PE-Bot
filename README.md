# Valuation bot

A GitHub Actions bot that tracks how expensive seven funds are and emails you when
one moves into a different valuation tier. It's built as a **buy signal**: you hear
about it when a fund gets cheaper, and when it moves into Expensive or Very expensive.

| Fund | What it is | Valued with |
|---|---|---|
| VOO | S&P 500 | CAPE (Shiller P/E) |
| VTI | Total US stock market | CAPE of the S&P 500 (about 85% of the US market) |
| QQQM | Nasdaq-100 | Trailing P/E |
| XLI | US industrials sector | Trailing P/E |
| DXJ | Japan, currency-hedged | Trailing P/E |
| VT | Total world stock market | Trailing P/E |
| VEA | Developed markets outside the US | Trailing P/E |

---

## The two methods

### CAPE (VOO, VTI)

```
CAPE = S&P 500 price ÷ average of the last 10 years of earnings, adjusted for inflation
```

Normal P/E uses only the last 12 months of earnings, which jump around with the business
cycle. CAPE averages 10 years, so it's steadier.

- Earnings and inflation come from Robert Shiller's free dataset (monthly, back to 1871).
  The bot finds the current download link on shillerdata.com, refreshes it weekly, and
  keeps a copy in the repo (`shiller_cache.csv`).
- Today's S&P 500 price comes from yfinance, so CAPE updates every weekday.
- **Tier** = where today's CAPE sits in the S&P 500's monthly CAPE over the **last 20 years**.
- If Shiller's data is more than ~4 months old, VOO and VTI are **paused** (an out-of-date
  CAPE would be wrong) and you're told once. The other five keep running.
- VOO and VTI share one CAPE, so they always move together.

### Trailing P/E (QQQM, XLI, DXJ, VT, VEA)

Free CAPE history doesn't exist for these, so the bot uses each fund's **trailing P/E**
(price ÷ last 12 months of earnings) from yfinance, and records it every run.

- **For the first ~2 years:** tiers use **fixed cut-offs** set in `cape_bot.py`
  (starting guesses; change them to suit your view, see Settings).
- **After 2 years of records:** each fund switches to **percentiles of its own P/E
  history** (up to the last 20 years). The switch is quiet: you get a one-line note,
  not an alert.

## Tiers

| Tier | CAPE funds | P/E funds (after 2 years) |
|---|---|---|
| Cheap | bottom 20% of the last 20 years | bottom 20% of its own history |
| Below average | 20–40% | 20–40% |
| Fair | 40–60% | 40–60% |
| Expensive | 60–80% | 60–80% |
| Very expensive | top 20% | top 20% |

A new tier must hold for **2 runs in a row** before it counts, so a one-day wobble
around a cut-off doesn't trigger anything.

## When you get an email

Each run sends **at most one email**, combining everything that happened.

| Situation | Email? |
|---|---|
| First run | ✅ "Valuation bot is live" with all seven readings |
| A fund moves into any **cheaper** tier | ✅ |
| A fund rises into **Expensive** or **Very expensive** | ✅ |
| A fund rises into Below average or Fair | ❌ |
| No tier changes | ❌ |
| A fund's data missing for 3 runs in a row | ⚠️ once |
| Shiller data out of date (VOO/VTI paused) | ⚠️ once |
| A P/E fund switches to own-history percentiles | ℹ️ one-line note |

Every email ends with a table of all seven funds: tier, CAPE or P/E, price, percentile
(where available) and the current cut-offs.

## Schedule

Monday–Friday at **22:30 UTC**, after the US close: about **9:30am Melbourne**
Tuesday–Saturday in summer (AEDT), **8:30am** in winter (AEST). GitHub sometimes starts
scheduled runs 5–30 minutes late.

---

## Setup

### 1. Repo
Upload everything in this folder to the repo, keeping `.github/workflows/cape-bot.yml`
in its folder (Finder hides `.github`: press **Cmd + Shift + .** to show it).

### 2. Secrets
**Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Example | Notes |
|---|---|---|
| `SMTP_HOST` | `smtp.gmail.com` | |
| `SMTP_PORT` | `587` | Optional, defaults to 587 |
| `SMTP_USER` | `you@gmail.com` | The account that sends the email |
| `SMTP_PASS` | `abcd efgh ijkl mnop` | For Gmail, an **App Password**, not your normal password |
| `EMAIL_TO` | `you@gmail.com` | Where alerts go |
| `SHILLER_URL` | *(optional)* | Only if the bot can't find the Shiller link itself (see Troubleshooting) |

### 3. Permissions
**Settings → Actions → General → Workflow permissions → Read and write permissions.**
The bot saves `state.json`, `valuation_history.csv` and `shiller_cache.csv` after each run.

### 4. First run
**Actions → Valuation bot → Run workflow.** You should get "Valuation bot is live"
within a few minutes. Check the numbers look sensible.

## Getting the current readings any time

**Actions → Valuation bot → Run workflow**, tick **Email me the current readings**.

## Starting fresh

Delete `state.json` (and `valuation_history.csv` if you want to wipe the P/E history too),
then run the workflow. The next run behaves like a first run.

---

## Files

| File | What it is |
|---|---|
| `cape_bot.py` | The bot |
| `.github/workflows/cape-bot.yml` | Schedule and GitHub Actions setup |
| `requirements.txt` | Python packages |
| `state.json` | *(created by the bot)* Each fund's tier, pending changes, failure counts |
| `valuation_history.csv` | *(created by the bot)* One row per fund per run: date, ticker, price, CAPE or P/E, percentile, tier |
| `shiller_cache.csv` | *(created by the bot)* Saved copy of Shiller's monthly data |

`valuation_history.csv` is also what the P/E funds' percentiles are built from, so don't
delete it unless you want to start their history again.

## Settings

All at the top of `cape_bot.py`.

**Funds and fixed P/E cut-offs** (`FUNDS`). The four numbers are the P/E values between
the five tiers. They're starting guesses, so adjust them to your own view:

| Fund | Cheap below | Below avg | Fair | Expensive | Very expensive above |
|---|---|---|---|---|---|
| QQQM | 23 | 23–25.3 | 25.3–27.1 | 27.1–29.3 | 29.3 |
| XLI | 17.5 | 17.5–19.5 | 19.5–21.3 | 21.3–23.3 | 23.3 |
| DXJ | 11.3 | 11.3–12.1 | 12.1–12.8 | 12.8–13.5 | 13.5 |
| VT | 14.4 | 14.4–15.6 | 15.6–16.6 | 16.6–17.7 | 17.7 |
| VEA | 13 | 13–14 | 14–14.7 | 14.7–15.5 | 15.5 |

These were estimated (Dec 2026) from each index's 10-year P/E average and spread, scaled
to Yahoo's P/E levels, which run lower than most other providers. DXJ and VEA used similar
indexes as stand-ins, so they're rougher.

If you edit a fund's cut-offs, the next run resets that fund's tier quietly (a one-line
note, not an alert). To add or remove a fund, add or delete its line in `FUNDS`.

**Other settings:**

| Setting | Default | Meaning |
|---|---|---|
| `WINDOW_YEARS` | `20` | Years of history the percentiles use |
| `PE_MIN_HISTORY_DAYS` | `730` | Own P/E history needed before switching to percentiles |
| `ALERT_WHEN_RISING_INTO` | `{3, 4}` | Rising tiers that also email (3 = Expensive, 4 = Very expensive) |
| `CONFIRM_RUNS` | `2` | Runs a new tier must hold before it counts |
| `FAIL_ALERT_AFTER` | `3` | Failed fetches in a row before a warning |
| `SHILLER_REFRESH_DAYS` | `7` | How often to re-download Shiller data |
| `SHILLER_STALE_DAYS` | `120` | Shiller data older than this pauses VOO/VTI |

## Testing without sending email

```bash
pip install -r requirements.txt
DRY_RUN=1 python cape_bot.py
```

Delete `state.json` afterwards so the test doesn't count as the first run.

---

## Troubleshooting

**"Shiller's data is out of date" email**
The bot couldn't get current Shiller data (the old Yale file stopped updating in 2023).
Go to shillerdata.com, right-click the **ie_data** download button, copy the link, save it
as the `SHILLER_URL` secret, and run again. The P/E funds keep working meanwhile.

**"No trailing P/E from yfinance" for a fund**
Yahoo doesn't always publish a P/E for every ETF. If it keeps happening for one fund,
that fund may need a different data source; the others are unaffected.

**"Commit state and history" step fails**
Check workflow permissions are **Read and write** (Setup step 3). The step already retries
if you edited the repo while the bot was running.

**No email**
Usually means nothing changed: that's normal. To check the bot is alive, run it with
**Email me the current readings** ticked. Also check Spam. For Gmail, `SMTP_PASS` must be
an App Password.

---

## Things to keep in mind

- **The P/E funds start on guesses.** For the first two years their tiers depend on the
  fixed cut-offs. Look at the first email and adjust them if they don't match your view.
- **Trailing P/E is noisier than CAPE.** It jumps when earnings rise or fall, so the P/E
  funds may change tier more often than VOO/VTI.
- **Yahoo's P/E won't match fund factsheets exactly.** Each provider calculates it
  differently. That's fine: tiers only need one consistent source.
- **"Cheap" is relative.** For VOO/VTI it means cheap compared with the last 20 years,
  when CAPE was mostly high. For P/E funds it means cheap compared with the bot's own record.
- **This is a valuation signal, not a timing tool.** Markets can stay cheap or expensive
  for years.

Data: Robert Shiller, *Irrational Exuberance* dataset (shillerdata.com); prices and P/E via
Yahoo Finance (yfinance).
