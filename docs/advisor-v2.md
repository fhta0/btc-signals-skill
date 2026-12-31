# Advisor V2.0: read-only portfolio research

This optional module does not import or call the existing live or paper trading executors. It is for investment research, not automated orders or a guarantee of returns.

## First run: public, offline, no API key

Run from the repository root (Python 3.10+, tested with Python 3.12):

```bash
python -m pip install -r requirements.txt
python scripts/advisor_review.py --demo
python -m unittest tests.test_advisor -v
python -m pytest -m "not integration" -q
```

The demo uses explicitly synthetic account data and no network. The offline tests use mock transports and fixture candles.

## Public market analysis

```bash
python scripts/advisor_review.py --market --symbol BTC-USDT --market-type SPOT
python scripts/advisor_review.py --market --symbol ETH-USDT --market-type SWAP
```

This reuses the repository's existing RSI, MACD, Bollinger and MA methods on OKX exchange-confirmed completed candles (15m, 1h, 4h); incomplete/unconfirmed or stale data is not used. The legacy score is a heuristic, not a win probability. SWAP is explicitly the USDT perpetual instrument; do not substitute it for a dated futures contract. No private account API is used in market mode. Market prices are quoted in USDT, not assumed USD.

## Private portfolio snapshot (local only in V2.0)

Use a dedicated OKX key with **Read only**. Provide these process environment variables via your trusted local secret mechanism (don't paste keys into the CLI, chat, a repository, or reports):

- OKX_API_KEY
- OKX_API_SECRET
- OKX_API_PASSPHRASE
- OKX_API_HOST — explicit registered region: openapi.okx.com (global), us.okx.com (US/AU), eea.okx.com (EEA); www.okx.com is allowed only as the existing project's legacy host. Confirm regional API requirements with OKX.
- OKX_DEMO — 0 live data, 1 simulated account.

No .env is loaded by this module. It verifies the key's permissions at each private read; only the explicitly listed GET endpoints for account configuration, balance, positions, funding balance and asset valuation are allowed. Authentication uses HMAC-SHA256 and UTC time with public time synchronization. No redirect/automatic regional fallback/proxy forwarding. The module rejects any key with trade or withdrawal permission, and works independently of the repository's existing live-trading implementation.

Examples on a trusted local computer (create the private directory first, use a new file each run):

```powershell
python scripts/advisor_review.py --account --output "$env:USERPROFILE\private-advisor\snapshot-001.json"
```

Explicit private output is required and the destination must be outside the repository. The CLI refuses private account mode in GitHub Actions and common CI environments. Only a generic status appears on stdout/stderr. The output contains sensitive account data: protect it with OS permissions (on Windows ensure the directory ACL permits only trusted users). Do not upload or commit it, include it in CI logs/artifacts, or synchronize it to a public directory. This is a guardrail, not a full secret-management or sandbox system.

The report gives official USD estimates for the funding + unified trading account scope, plus overall OKX valuation; do not count derivatives notional or P&L again in NAV. Contract P&L is grouped by margin currency rather than summed across currencies. True spot balance can be unavailable by account mode. API Key account only, no aggregation across subaccounts.

Risk review: optionally provide verified current and peak values of the same cash-flow-adjusted NAV series using --nav and --peak. If unavailable, do not estimate drawdown from a single snapshot. Current drawdown is not historical maximum drawdown. Example research gates at 10/15/20% are provisional and not personalized position sizing, automatic liquidation, or a loss guarantee. No-new-risk applies when inputs are incomplete or drawdown is unknown. Gross contract USD notional / scoped equity is not exchange leverage and excludes spot and options.

## V2.1 private history

See [private history and notification planning](advisor-v2.1-history.md) for local SQLite persistence and draft mail outbox.

## Future work (not activated)

- Verified account net-flow history and persistent NAV calculation.
- Derivatives market sentiment (funding, OI), costs, news and regime model.
- Out-of-sample/forward-test strategy evaluation; append-only recommendation journal.
- Separate private scheduled deployment and private notification route after credential, egress and privacy checks; never publish private data to the public repo.
- LLM synthesis is optional and not implemented yet. V2.0 outputs research data rather than personalized trade orders or recommendations.
