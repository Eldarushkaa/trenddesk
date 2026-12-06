# TrendDesk

A BTC-direction / ETHUSDT trading dashboard. BTC supplies the signal and orders use ETHUSDT.

A new installation starts with live execution **disabled** and Bybit testnet selected. A signed-in owner
must open **Enable live trading**, review the current configuration and type
`ENABLE LIVE TRADING`. Activation applies to the next future UTC four-hour
decision, never to an old signal. This project was tested with mocked order
responses; deployment validation does not establish actual exchange fills.

## Strategy and execution

- Regular decisions use completed UTC four-hour candles, BTC EMA72 (12 days)
  and a 24-bar momentum lookback (4 days).
- ETH simple ATR uses the last 24 completed four-hour true ranges. Each entry
  order anchors its fixed stop to the latest completed ETH one-minute close at
  placement, minus/plus three ATRs. Every retry gets a fresh minute-close anchor;
  an existing order and its resulting position retain their original fixed stop.
- One position, no averaging, take profit, trailing stop, or reversal exit.
- Planned exit exactly 72 hours after the first confirmed fill timestamp; the default
  maker exit may extend this by up to 15 minutes while exchange responses are timely.
- Default planned stop risk: 10% of USDT equity before fees and gaps.
- The entry-notional cap is 20× current equity. This limits sizing at entry, not the subsequent ratio
  as prices and equity change. It is **not** exchange leverage.
  The service reads the existing leverage and rejects infeasible orders instead
  of changing leverage or silently shrinking the research size to fit margin.
- **Post-only maker entry is the default.** A buy rests at the current bid and a
  sell at the ask, rounded to the exchange tick. An unfilled remainder expires
  after 60 minutes. A partial fill is protected and its remainder is cancelled
  immediately. No market fallback or add-on order is submitted.
- After a definitively unfilled maker entry, retries inspect the forming BTC
  signal at UTC :00/:15/:30/:45, starting with the next slot after the miss.
  The provisional close is appended once to the completed BTC EMA history;
  momentum uses the corresponding 24-bar lookback. The same scheduled checks
  also inspect a pending maker entry. A neutral or opposite BTC signal cancels
  its unfilled remainder and permanently ends that retry sequence; a recovered
  signal cannot restart it before the next normal four-hour decision. A fill
  racing the cancellation is still adopted and protected.
  One order at a time; no retry after an actual position has closed. The next
  regular four-hour decision supersedes the previous retry window.
- At the planned 72-hour exit, a reduce-only PostOnly order rests at the best
  ask for a long close or best bid for a short close. After 15 minutes, the bot
  cancels it, verifies its terminal state and remaining owned position, and
  submits one reduce-only market order for that remainder. A partial maker exit
  retains the original stop. Unknown cancellation/order outcomes block a second
  order and require reconciliation; the deadline cannot guarantee a fill.
- Protective stops remain immediate exchange-hosted `LastPrice` market stops,
  including during the maker-exit window. Actual account maker/taker fees are read from
  Bybit; live market slippage is not guaranteed by the research assumption.

Maker fills, missed fills, receipt latency, tick/quantity rounding, actual fees,
margin exclusions and Bybit prices change the executable path. Historical
Binance reproduction remains a separately labeled research model. Liquidation
checks are conservative estimates, not a verified exchange liquidation simulator.

## Owner controls

Pause/disable stops new entries and cancels an outstanding maker remainder;
it keeps the existing position's stop and timeout management. It does not
immediately close a position. Parameter changes are versioned, pause new entries,
and preserve the stop, quantity and timeout of an already-owned position.
The position also retains its entry-time exit policy and maker-exit deadline.
Changing parameters clears an old retry window.

Controls include entry mode and maker wait, retry enablement/interval/direction,
stop anchor, holding clock, planned holding time, exit mode and maker-exit wait, plus the existing indicator
and risk settings. Protective stops always use market execution. New installations
default to maker entry 60 minutes, forming-BTC checks every 15 minutes that cancel
the sequence on a changed/neutral direction, a completed-minute ETH stop anchor,
an exact fill-time holding clock, and maker-first exit with a 15-minute deadline.
The earlier latest-direction retry, four-hour ETH anchor and inclusive-minute
clock remain explicit alternatives for old saved configurations; they are
different strategy variants, not equivalent to the corrected default.

Named configurations are stored in SQLite and survive restarts. Save, rename,
replace, load or delete up to 50 snapshots. Loading a saved configuration or the
default only edits the form; **Apply parameters** applies it and pauses entries.
Saving/deleting a snapshot never applies parameters or enables trading. Revisions
prevent stale browser tabs from silently overwriting another edit. Snapshots contain
strategy parameters only, never credentials or trading activation state.

If an order or cancellation loses its acknowledgement, TrendDesk tracks its original
order link across restarts. **Verifying order** appears on the dashboard. A matching
terminal Bybit record and its execution quantities establish what filled. If the
protective stop already closed the position, TrendDesk checks its link to the entry
and its closing fills. Two fresh account checks must then agree before new entries
can resume at the next normal four-hour decision. An owner pause stays in effect.
Immediately before entry, the executor rechecks all USDT-linear positions and
working orders. Keep this account exclusive to the bot while it is enabled;
external manual activity can still race between an exchange read and submission.
Position side, quantity and average entry must match the recorded trade before
stop repairs or timeout orders. An indistinguishable manual replacement cannot
be reliably identified, which is another reason to keep the account exclusive.
Two consecutive successful flat observations are required before releasing
recorded position ownership.
An uncertain cancellation blocks entries without a replacement order. Missing
protection gets one persisted repair attempt at the original fixed stop; the
service then verifies it and alerts the owner. A changed nonzero/manual stop is
not overwritten. Telegram alerts the owner when protection is unverified or the account and order history disagree.
TrendDesk continues checking unresolved orders automatically.

If the position appears before the order reports its fill, the bot keeps the
original order and waits for the execution records. It verifies the size and
protective stop before clearing the hold automatically.

## Telegram notifications

Notifications use short HTML cards with a clear event title, relevant prices and
quantity, the next step, Moscow date/time, and an **Open TrendDesk** button. Entry
acceptance is distinct from a confirmed fill. Cancellation acknowledgements are
kept in the audit log; the owner sees the reconciled result. Control actions send
one owner-facing message rather than both controller and runtime notices.

Filled-position messages include direction, size, average entry, the confirmed
fixed stop, price risk before fees/gaps, and the position's frozen exit timing.
Provisional holding deadlines are explicitly labeled. Status messages only claim
verified protection when a fresh account position matches the recorded position
and stop. Unknown or stale balances are not replaced with zero.

A close alert reports that the owned position is flat; it does not invent the
exit reason or PnL. If complete exchange rows arrive later, one follow-up gives the
matched result across all maker/taker exit legs. Bybit closed PnL is not reduced
by fees a second time. Previous/manual trades are never replayed as new alerts.

Routine status updates run silently every six hours while the bot is active.
Disabled bots do not send periodic heartbeats. Startup announces readiness only
after account/data refresh. Temporary API outages have a separate recovery state;
owner pauses stay in effect until the owner resumes entries. Technical
details remain available in dashboard events.

Transient read failures (transport, server/rate-limit errors and HTTP 403) block
entries without changing the owner's pause/live settings. Reads back off from
5 to 60 seconds. HTTP 403 imposes a shared ten-minute quiet period across workers,
restored after restart, following Bybit's conservative IP-ban guidance. The bot retries failed reads, including permission errors, and requires a successful
refresh before resuming. Uncertain orders
follow the order reconciliation process above. The client never retries a submitted write.

Recovery requires two distinct recent account snapshots, fresh market data and
direct account-wide position/order checks at least three seconds apart. An owned
position must match its quantity, side, entry and fixed stop; unexpected positions
or working orders keep entries on hold while checks continue. Pending executions must reconcile first. The
bot then drops the old retry sequence and waits for the next normal four-hour
decision. Existing exchange-hosted stops remain independent of API connectivity;
position management continues when exchange access is available. Automatic recovery preserves owner controls. A rejected final exit or excess
fill risk keeps the hold in place until the account is flat and verified.

Fill-clock reconciliation accepts actual exchange fills observed during a polling
request instead of permanently rejecting them against the earlier tick-start
time. It never extends an exit that has already begun. Closed historical trade
records are not rewritten by this change.

Rendering and queue failures are isolated from execution, and sending remains
asynchronous with bounded retries. The dashboard Telegram health includes the
last accepted delivery time/message ID. Telegram delivery is best-effort; a
transport timeout can still make the delivery outcome uncertain.

## Data and interface

The dashboard contains BTC/ETH candle charts, current signal ingredients,
decision countdown, real USDT equity, open positions, fees, service health,
90-day ETH closed PnL, strategy-owned position history, CSV export, settings,
audit events and historical reproduction progress. Account equity history starts
when this service begins observing; it does not fabricate prior equity points.

The Overview includes account performance for 24 hours, 7 days, 30 days or all
recorded history. Equity is the observed USDT account value, including open
profit/loss; wallet balance is recorded separately from the exchange. Older
samples without an observed wallet balance remain blank. CSV export contains
the recorded observations rather than the reduced set drawn on screen.

Drawdown is the decline from a previous positive equity peak within the selected
period: `(peak - equity) / peak`. Maximum drawdown and the other summary values
are calculated from every valid recorded sample before chart downsampling.
These are minute-snapshot account metrics, not intraminute extremes or
strategy-only returns. Deposits, withdrawals and manual activity affect equity
change and drawdown; cash flows are not adjusted out. Coverage dates and gaps
show what was actually observed.

Exchange history includes legacy and manual trades. Strategy history uses the
durable ownership journal. Where a server-generated stop exit cannot yet be
matched to an exact closing order ID, its price/PnL remains explicitly pending;
the exchange ledger still shows the venue's actual closed PnL.

BTC's recursive EMA is initialized from January 2021. Bybit ETHUSDT was listed
on 15 March 2021; its verified history starts at that listing. ETH simple ATR
uses only the latest 24 true ranges and their preceding close, so omitted
pre-listing history cannot affect the current ATR. No pre-listing candles are
invented. Original Bybit responses and
SHA-256 manifests are stored separately from derived caches. Missing,
misidentified, duplicate-conflicting, unfinished and out-of-order bars cannot
advance strategy readiness.

## Local checks

Use Python 3.12.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest -q
node --check static/app.js
```

Tests use temporary journals and mocked exchange clients. Never run automated
browser tests against a real live-activation or order endpoint.

## Backtest with public historical data

```bash
.venv/bin/python scripts/reproduce.py \
  --directory state/research \
  --start-month 2021-01 --end-month 2026-08
```

The script fetches official Binance USD-M monthly minute candles and ETH funding
archives, verifies their official checksum sidecars, preserves millisecond
funding timestamps, audits continuity and streams the backtest with bounded
memory. It runs the 0.5% reference first, then separately reports frozen-path
10% baseline/stress rescaling and direct-sizing baseline/stress runs. It does
not optimize parameters to match the PDF. Reports contain exact benchmark
differences, configuration, source fingerprints, trade ledgers, minute equity,
annual results, terminal state and limitations. Re-running reuses verified raw
files and only reuses completed outputs with matching code/input fingerprints.

Format reference: https://github.com/binance/binance-public-data

## Run locally

After installing the dependencies, run the dashboard on loopback with the background
worker disabled. Generate a password hash at the prompt.

```bash
export TREND_PASSWORD_HASH="$(.venv/bin/python -c 'from getpass import getpass; from trenddesk.auth import hash_password; print(hash_password(getpass("Dashboard password: ")))')"
export TREND_WORKER_ENABLED=false TREND_SECURE_COOKIES=false
.venv/bin/uvicorn trenddesk.app:create_app --factory --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. Set `TREND_PUBLIC_ORIGIN` to the exact HTTPS
origin and enable secure cookies for a hosted deployment. The sample systemd
unit runs one worker under a dedicated service account and reads its environment
from `/opt/trenddesk/shared/.env`. Set `TREND_STATE_DIR` to the writable state
directory. Set `TREND_HOST` in the Caddy service environment before using the
reverse-proxy fragment.

The exchange client reads `BYBIT_API_KEY` and `BYBIT_API_SECRET` from the
environment. Configure `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` to enable
notifications. Real exchange orders require an explicit switch away from
Bybit testnet and activation in the dashboard.
