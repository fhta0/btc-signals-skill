# Advisor V2.1 — private history and email notification preparation

## Scope

Local read-only research foundation. No scheduled workflow, live trade, external email service, or LLM call has been enabled. Public CI only exercises synthetic fixtures. Personal account data must never enter the Git repository, the Actions logs/artifacts, or a public website.

## Storage model

One local SQLite file per explicitly named account scope and environment (real or simulated). The scope alias is chosen by the user; do not combine different OKX keys/accounts into the same alias. Create the private parent directory first, outside the checkout and outside public/shared/synced directories. Protect it with OS permissions/ACL; SQLite is not itself encryption. The database and its temporary journal contain financial data. Back up privately.

- snapshots: UTC observation and exchange valuation timestamps, USD funding+unified trading equity, validity, allowlisted position, spot and funding fields. Exact duplicate import is idempotent; conflicting timestamps and backdated data are rejected. A non-increasing exchange valuation timestamp is retained as an invalid observation, not a new NAV point.
- flow_attestations: verified net external cash flow between consecutive valid valuations. No implicit zero. Independent later attestation allowed, but conflicting attestations fail instead of silently overwriting; ending equity minus the verified flow must be positive before insertion. Existing historical mistakes are not silently repaired; retain the original database and seek an audited correction plan.
- alert_state: last risk level/reason for de-duplication.
- outbox: private email subject/body, creation timestamp, event ID. Drafts only; no recipient configuration or send status. Daily drafts keyed by date/timezone and risk alerts by deterministic snapshot/state transition. Risk state reads and writes are serialized in one transaction; a repeated identical risk transition for the same snapshot is suppressed. A daily draft is immutable once queued; it uses the latest valid observation and discloses the actual latest observation.

The existing snapshot output remains compatible for V2.0 consumers and now includes explicit `account_environment`. Older snapshots lacking this field require a fresh query. Do not infer an account's environment.

## Usage example

All commands run on a trusted local computer with appropriate read-only credentials securely injected into the process (not the terminal history, source code, or chat). Example PowerShell paths are placeholders; create a private directory with suitable ACL.

```powershell
$private = Join-Path $env:USERPROFILE "private-advisor"
# Create and protect this directory yourself before use.
python scripts/advisor_review.py --account --output "$private\snapshot-001.json"
python scripts/advisor_history.py --db "$private\history.sqlite" --scope example-main record --snapshot "$private\snapshot-001.json"
```

Collect later snapshots under unique names and import in chronological order. To view the exact observed timestamp in private saved history (never paste account data into chat without authorization):

```powershell
python scripts/advisor_history.py --db "$private\history.sqlite" --scope example-main export --kind history --output "$private\history-view-001.json"
```

When the full external flow for an interval between **consecutive valid** observations is verified as zero, attest it. Substitute the actual observed timestamp from the history export; do not use the illustration as a real observation:

```powershell
python scripts/advisor_history.py --db "$private\history.sqlite" --scope example-main attest --observed-at "2025-01-01T01:00:00.000+00:00" --verified-net-flow-usd 0
```

A verified nonzero flow is supported only if all included flow occurred at the measured end valuation boundary (after investment return); specify `--at-end-boundary` explicitly. If there is any ambiguity in timing, amount, cross-scope transfers or valuations, leave it unknown.

```powershell
python scripts/advisor_history.py --db "$private\history.sqlite" --scope example-main queue --risk
python scripts/advisor_history.py --db "$private\history.sqlite" --scope example-main queue --daily-date 2025-01-01 --timezone Asia/Shanghai
python scripts/advisor_history.py --db "$private\history.sqlite" --scope example-main export --kind outbox --output "$private\drafts-001.json"
```

The daily date must be completed in the chosen timezone. Export destinations must be new files outside the repository. The user must consciously approve reading or sending private exports. No email is sent by any command.

## NAV and risk qualifications

First valid observation starts a normalized NAV of 1. For a verified boundary flow F and consecutive valid USD equity values E_prev and E_end, NAV_end = NAV_prev × (E_end − F)/E_prev. For zero flows this is an observed equity return. Non-boundary deposits/withdrawals require additional valuations/flow-aware methodology; do not apply this formula blindly. Internal transfers between trading and funding cancel; flows across this scope (e.g. Earn, external transfers) do not. Fees and funding are investment returns/costs, not external flows.

Unknown intervals invalidate cumulative NAV and observed peak/drawdown until the missing evidence is attested. Invalid readings are retained as such, then a new valid point can bridge the gap only with an attestation covering the previous valid point to the new valuation. Gaps over two hours are labeled; true intraperiod drawdown is not observable from hourly snapshots. Inclusive 20% is a provisional breach threshold, not a loss guarantee. A fresh baseline alone is not sufficient history to assess new risk. Freshness for a risk report is provisionally 75 minutes. Stale, future, or insufficient history also forces the nested drawdown gate to unknown; no new risk. The daily email describes observed points relative to the last earlier valuation, not exact midnight-to-midnight return. Unavailable results are not zero.

## Proposed private deployment (future milestone, intentionally disabled)

1. Keep public GitHub repo for algorithms, mock data and tests. Public hourly market-only runner can be added later, without credential access.
2. Verify the account host and a dedicated Read-only API key locally; confirm permitted region and trusted stable egress/IP policy. Then choose private execution with durable encrypted storage (a private runner/VM or trusted local machine). Hosted CI is ephemeral and must not be treated as a database; this version intentionally refuses private data in CI, including private GitHub Actions, until a reviewed dedicated adapter and secrets policy exist.
3. Use a singleton hourly collection job with idempotency, bounded retries, timestamps, gap monitoring, protected persistent storage, backup/restore test and least privileges. Add authoritative account transaction/billing history to attest flows automatically before relying on drawdown.
4. Generate daily summary for prior local day, proposed 09:00 Asia/Shanghai, with immediate risk alert evaluation each successful hourly cycle and data-gap warnings. Dedup by risk transition or local date. This is independent of an eventual AI synthesis job. The schedule timing is a proposal, not configured.
5. Integrate a private email transport after recipient, provider, credentials, and explicit send approval are configured. Prefer authenticated TLS; secrets external to source; no attached raw account files by default. Add delivery states (pending/sending/sent/failed), stable provider idempotency key where supported, bounded retry/backoff, ambiguous-delivery handling and quota caps. Actual email transmission to user is not implemented.
6. Add private strategy evaluation and AI recommendations only with trustworthy portfolio and market data, fee assumptions, history, and user-approved risk parameters. LLM usage, free-tier storage/compute, and mailing may incur costs; set budgets before enabling any resource.

## Offline tests

```bash
python -m unittest tests.test_advisor tests.test_advisor_history -v
python -m pytest -m "not integration" -q
```

Test data and temp databases are synthetic and discarded; no network, real account or email credentials are needed.
