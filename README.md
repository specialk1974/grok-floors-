# Four-floor paper research desk

A local Python 3.11+ desk that watches four "floors" (Pump.fun, Robinhood, Fomo, Hyperliquid), applies the six rules, ranks WATCH candidates and keeps one shared $150 **paper** balance.

**Paper only.** There are no trading APIs, no wallet keys and no order code. The HTTP client only talks to `api.dexscreener.com` (GET) and `api.hyperliquid.xyz/info` (POST `l2Book`), plus the optional Jev endpoint. Any URL containing `/exchange`, `/order`, `/trade` or `/swap` is refused before a connection is made.

## The bots find coins by themselves

As soon as the app opens the floor bots look for coins every 15 minutes and re-check every coin every 5 minutes. Nothing needs typing in:

| Floor | Where the bots look (public DEX Screener feeds) |
|---|---|
| Pump.fun | newest Solana token profiles and boosts whose mint ends in `pump`, plus PumpSwap pairs from search |
| Robinhood | Robinhood Chain (`robinhood`) tokens from profiles, boosts and search |
| FOMO | other Solana tokens from the newest profiles and boosts (trending), ranked by 1h price change x 1h volume; dead pools under $1K/hour are skipped |
| Hyperliquid | BTC and ETH order books (observe only) |

For each coin the bots pick its deepest pool, then the six checks run on fresh pair data. Found coins are leads only: promoted listings never count as evidence, and a paper fill still needs your approved setup. Up to 8 coins per floor (`config.json > discovery`). Coins you add to `watchlist.csv` are always scanned too, and coins with an open paper position stay on the list until closed. Command line: `py -3 floors.py discover`.

## Auto-trade (paper only)

The app is fully automatic: there is no approval step and no on/off switch. The bots trade on paper by themselves:

1. A coin passes all six checks on a scan (READY).
2. The bots write a setup only if the coin is rising over both 1h and 6h (they never buy a falling coin): entry at or above the current price, stop 8% below, target 2.5x the stop distance, one new setup per scan. Two losses in a row on a floor pause that floor's new setups for 60 minutes (`config.json > auto_trade`).
3. On a **later** quote that meets the entry while all six checks still pass, the desk paper-fills it with modeled fees and slippage.
4. It closes at the stop (at the observed price, not the stop), the target, or after 3 hours at the observed price.

Every risk cap still applies: max 5 positions, 10% of equity per coin, 30% total exposure, 1% planned loss per trade, and no new entries once equity falls to $142.50. Auto setups skip the manual contract review, so their tickets are labelled `AUTO (no manual contract review)`. Nothing here touches real money: there are no wallets, keys or order endpoints. Settings > **Reset paper desk** archives the session and starts a fresh $150.

## Easiest: download the Windows app

**[Download GrokFloorsDesk.exe](https://github.com/specialk1974/grok-floors-/releases/latest/download/GrokFloorsDesk.exe)** and double-click it. No Python or unzipping needed.

- Windows SmartScreen may say "Windows protected your PC" because the app isn't code-signed: click **More info > Run anyway**.
- Pin it: while it's open, right-click its taskbar icon > **Pin to taskbar**. (Move the .exe out of Downloads first, e.g. to `Documents`, if you like.)
- Your data (watchlist, approvals, settings, output) lives in `%LOCALAPPDATA%\GrokFloorsDesk`, so updates never touch it. The Watchlist / Settings / Output folder buttons open it.
- The screen uses the same look as GROKBOT Terminal: floor tabs, the desk-floor scene, scanner cards with six rule lights, desk balance, gate analysis with an approval form, paper positions and activity. Use **Scan** for fresh quotes, **Step** to also process exits and approvals, and **Start session** for 15 min / 1 h / 7.5 h runs. The gear button opens your files, the rules, updates and the engine log.
- The **Update** button (version pill, top right) checks GitHub Releases. Every push to `main` builds and tests a new .exe automatically (`.github/workflows/build-windows.yml`) and publishes it as the latest release; the app downloads it, verifies it and swaps itself, then restarts.

## Desktop app from source (Windows)

1. Download the project: on GitHub press **Code > Download ZIP** and unzip it somewhere permanent, e.g. `Documents\grok-floors`. (Or `git clone` it.)
2. Double-click **`install.bat`**. It checks Python 3.11+, installs the window component, creates **Grok Floors Desk** shortcuts in the Start Menu and on the Desktop with the app icon, and opens the app.
3. Pin it: open Start, find **Grok Floors Desk**, right-click > **Pin to taskbar** (Windows 11: Start > All apps > right-click > More > Pin to taskbar). After that it opens from the taskbar like any other program, no terminal needed.

The window has buttons for everything the CLI does: Check data, Scan, Paper step, Approve setup (select a green WATCH row first), Start/Stop session with a minutes box, Report, and quick links to the watchlist, settings and output folder. Tabs show the floors table, paper tickets and the activity log.

### Update button

The top-right button checks this GitHub repo (`config.json > update.repo`, branch `main`) when the app starts and whenever you press it. When a newer commit exists it reads **Update available - install**. Pressing it:

- downloads the latest code as a zip from `api.github.com` / `codeload.github.com` (no other hosts);
- replaces the program files but **keeps your data**: `watchlist.csv`, `approvals.csv`, `manual_snapshots.csv`, everything in `output/`, and `config.json` (new settings are added, your values are never overwritten);
- backs up every replaced file to `.backup/<time>/`, and rolls back automatically if the new code doesn't compile;
- offers to restart the app.

Updates are blocked while a session is running. If you make the repo private, set a `GITHUB_TOKEN` environment variable with read access so the updater can still download it. The first time you press it, the button says **Get latest version** because a fresh download doesn't know its own version yet.

You can also update from a terminal: `py -3 updater.py`.

## Files

| File | What it is |
|---|---|
| `floors.py` | The whole desk: data collection, six gates, paper desk, CLI, report |
| `desk_app.py` | App launcher: starts the engine and opens the window (pywebview, else Edge/Chrome app window) |
| `server.py` | Local engine API on 127.0.0.1 with a per-launch token |
| `ui/index.html` | The GROKBOT-style screen |
| `updater.py` | Self-update from GitHub, keeps your data, backs up and rolls back |
| `install.bat` / `install.ps1` | Creates the Start Menu + Desktop shortcuts with the icon |
| `assets/icon.ico`, `assets/icon.png` | App icon |
| `config.json` | Interval, staleness, gate thresholds, risk caps, cost model, Jev settings |
| `watchlist.csv` | `floor,chain,token_id,pair_id,label` (ships with Hyperliquid BTC/ETH only) |
| `approvals.csv` | Human-reviewed setups. Without a valid row here, nothing is ever filled |
| `manual_snapshots.csv` | Verified manual observations for pools the API doesn't cover |
| `tests/` | 73 synthetic-fixture tests (no network): engine, updater, local API |
| `output/` | `snapshots.csv`, `decisions.csv`, `trades.csv`, `equity.csv`, `state.json`, `raw/*.jsonl`, `report.html` |

## Setup (Windows PowerShell)

```powershell
cd grok-floors
py -3 -m pip install -r requirements.txt
py -3 -m pytest -q
```

macOS/Linux: use `python3` instead of `py -3`.

## 1. Fill the watchlist

Add 2–3 rows per DEX floor. Identify each token by **chain and contract**, never by ticker. Get `pair_id` from the DEX Screener pair URL (`dexscreener.com/<chain>/<pair_id>`).

```csv
floor,chain,token_id,pair_id,label
Pump.fun,solana,<token mint>,<pair address>,MYTOKEN
Robinhood,robinhood,0x<token contract>,0x<pair address>,RHTOKEN
Fomo,solana,<token mint>,<pair address>,FOMOTOKEN
Hyperliquid,hyperliquid,BTC,BTC,BTC book (observe only)
Hyperliquid,hyperliquid,ETH,ETH,ETH book (observe only)
```

- DEX Screener chain ids: `solana`, `robinhood` (Robinhood Chain), `base`, `ethereum`, etc.
- The same chain/token listed on two floors is merged (first floor wins; both labels are kept).
- The API response's `baseToken.address` must equal your `token_id`, otherwise the snapshot is `MISMATCH` and skipped.
- Early pump.fun bonding-curve tokens often have no DEX pool yet. Record them as unavailable; don't substitute a similar ticker.

## 2. Commands

```powershell
py -3 floors.py check-data        # fetch once, show data health per asset
py -3 floors.py scan              # fetch + six gates + ranked table
py -3 floors.py paper-step        # scan + exits + approvals/fills + equity row
py -3 floors.py run --minutes 15  # pilot: a step every 5 min, then finalize + report
py -3 floors.py report            # rebuild output/report.html
```

Start with the 15-minute pilot, read `output/decisions.csv`, then use `--minutes 450` for a 7.5-hour session. Keep the computer awake. Ctrl+C stops cleanly (finalize + report).

**New session:** delete or rename `output/` first. If `output/state.json` exists, `run` continues that session (this is how restarts avoid duplicate fills).

## 3. The six rules (DEX floors)

| # | Rule | Fails when |
|---|---|---|
| 1 | Liquidity | `liquidity.usd < 40,000` |
| 2 | 1h volume | `volume.h1 <= 50,000` (must exceed) |
| 3 | No chasing | `priceChange.m5 >= +10%`, or missing |
| 4 | Order flow | 1h buys = 0, or sells >= 2 × buys |
| 5 | Loss block | 2 closed losing paper trades in this chain/token this session |
| 6 | Evidence | no verified market observation (a social post never counts) |

Any missing field, `ERROR`, `MISMATCH` or `STALE` data means **SKIP**. Data is STALE when the snapshot is older than `stale_seconds`, when a manual observation is older than that, or when every market field has been identical for `unchanged_source_max_seconds` (retrieval time alone doesn't prove the source is fresh). Hyperliquid rows are always **OBSERVE**: best bid/ask and top-10-level depth are recorded separately and never compared with pool liquidity.

WATCH candidates are ranked by 1h volume ÷ liquidity, ties broken by liquidity. **WATCH is not an entry.**

## 4. Approving a setup (the only way a paper fill happens)

After a `scan` shows a WATCH row, check the contract yourself (transfer restrictions, concentrated holders, mint/freeze authority), define a setup that doesn't rely on a social post, and record it:

```powershell
py -3 floors.py approve --snapshot S1a2b3c4d5e6 --entry 1.02 --stop 0.97 --target 1.12 `
  --trigger-type at_or_above --setup "reclaim of 1h high with buys > sells" `
  --reviewer KS --contract-review PASS --social-only NO
```

On each later `paper-step` the desk fills it only if **all** of these hold:

- the approval is under 5 minutes old (`approval.ttl_seconds`), otherwise `EXPIRED_UNFILLED`;
- a fresh quote retrieved **after** the approval meets the trigger;
- the token is still WATCH on the fresh snapshot (any gate change expires it);
- entries aren't halted, fewer than 5 positions are open and none in this token;
- Jev passes (if enabled), or a named manual reviewer is present (labelled `MANUAL:<name>`).

Rejected, skipped and expired tickets are logged in `decisions.csv` with the reason. Each approval can fill at most once, even across restarts.

## 5. Paper accounting

- Long only, no leverage, $150 shared cash.
- Size = the smallest of: 1% equity planned loss (incl. modeled round-trip costs), 10% equity per token, 30% total exposure, available cash.
- Costs: 0.5% fee + 0.5% slippage per side, plus optional fixed fee (`config.json → paper`). The guide's example ($1 entry, $0.95 stop) gives ~$0.07 risk/unit, so the 10% cap ($15) binds.
- Entry fill = observed price + slippage (an observed price is not treated as a guaranteed fill).
- Stop: if a later observed price is at or below the stop, the exit uses **that adverse observed price** minus slippage and fees, not the stop price.
- No fresh quote means the position stays OPEN and is logged as UNRESOLVED; nothing is interpolated. Missed intervals are logged as GAP and never back-filled.
- New entries stop for the session at equity <= $142.50. Equity marks positions at the last observed price minus exit costs.
- At the end of `run`, entries stop and positions are closed at fresh quotes (`session.end_action: "close"`, or `"mark"` to only mark them). Positions without a fresh quote stay OPEN.

## 6. Optional Jev review

Set `"jev": {"enabled": true}` in `config.json` and put your key in the environment (never in a file):

```powershell
$env:TYPESAFE_API_KEY = "..."
```

The desk sends the snapshot, gate verdicts and setup as `state` to `POST https://api.typesafe.ai/v1/systemone` with two `noul` questions (A: complete verified evidence + documented setup? B: entry based solely on a social post?). It requires A >= 0.80 and B <= 0.20. Errors, missing answers or probabilities outside 0–1 block the ticket. Jev is only asked after the numeric gates pass, and can never override them. The request shape follows TypeSafe's public docs as of Dec 2026; check the current docs before enabling. The key is never logged.

Without Jev, every approval needs `--reviewer` and is labelled MANUAL.

## 7. Morning review

Open `output/report.html` (four floor cards, rejection reasons by rule, equity line with the halt level, paper tickets, activity log). For the Prompt 4 audit, paste `decisions.csv`, `trades.csv` and `equity.csv` into Grok or Claude.

## Tests

`py -3 -m pytest -q` covers gate boundaries, de-duplication, token mismatch, stale/unchanged data, network failure, the two-loss block, risk/token/exposure caps, fees and adverse stop exits, approval expiry and validation, restart without duplicate fills, the equity halt, unresolved positions, gaps, the run loop and report, Jev thresholds/errors, and that no execution endpoint can be called.

Simulated results do not predict live performance. Real fees and slippage on thin pools can be far higher than modeled.
