# Maintenance backlog after PR #2

PR #2 merged after [review of 4058ec9](https://github.com/fhta0/crypto-investment-advisor/pull/2#pullrequestreview-6572775251) and CI run 52940485377. These are non-blocking review observations, not accepted production risk parameters.

- [ ] History: extremely shallow module paths should return ValueError rather than IndexError (currently fails closed).
- [ ] Legacy/public CLI: nonexistent custom stream codec and both stdout/stderr closed should fail with consistent sanitized exit behavior.
- [ ] CI maintenance: review current action versions and Node.js runner compatibility, update pins separately.
- [x] Distribution test: execute demo in the same process before checking that authenticated client/HTTP libraries remain unloaded (V2.2a).
- [ ] Explicit second wheel build from extracted sdist: default python -m build already builds wheel from sdist; consider a separately asserted build in future CI.
- [ ] Verify old OpenClaw Skill registration on an authorized installation before changing the registered name.

## PR #3 re-review (merged at ee30e11)

- [ ] Observe OKX funding settlement transition (processing window) and CDN identity encoding during authorized read-only live integration; preserve fail-closed behavior and do not loosen thresholds without evidence. No live call in V2.2b CI.
- [x] Explicit data_version 2.2a.2 serialization assertion (V2.2b regression). Node.js 20 Action deprecation is covered by the CI maintenance item above; pin updates remain separate.

## PR #4 re-review (merged at 484f54c)

- [x] Deterministic clock probes for expiry after serialization/before reservation
  and after response validation (V2.2c regressions). No code defect found in
  independent re-review; tracked and closed without changing live risk policy.


## PR #5 first review (V2.2c, f55dd70; pending re-review)

- [x] Shared absolute deadline and cooperative cancellation; test late replies
  and preflight/claim timeout without remote admission, and post-reservation expiry.
- [x] Conservative provider schema projection, unchanged local validation;
  support dotted pinned snapshot IDs/read-only model identity.
- [x] Separate local abort from remote failure; failed half-open cooldown renewal.
- [x] Initialization cleanup only for the newly-created matching database;
  cross-day/month settlement, path and spawned process regression tests.
- [x] Aggregate real case detail, exact cost, tokens, latency and evidence coverage;
  closed stdout, encoding and sanitized CLI errors.
- [ ] Before any authorized live experiment, confirm snapshot schema, count
  endpoint charges, pricing/retention and actual vendor billing. No live test
  or paid call in this PR. Cancellation cannot guarantee server termination.


## PR #5 second review (merged at 070200d, reviewed 5b1df99)

These are accepted non-blocking observations, not changed in the approved merge.

- [ ] Validate the calendar date of pinned provider model IDs; add invalid calendar
  date (e.g. 2025-99-99) negative tests.
- [ ] Before sharing the breaker across additional adapters, introduce unique
  slot lease tokens for enter/abort/finish, reject stale/double release; current
  single-adapter internal ownership is unchanged.
- [ ] Recursively assert nested outbound strict object required/additionalProperties
  and add an over-128-character rejection test for full local validation.

## V2.3 offline replay follow-up

- [ ] Independently authorize real forward data receipt/clock attestation and
  frozen prediction collection before claiming empirical return. The virtual
  clock and caller-supplied retrospective stances are not evidence of blindness.
- [ ] Actual cashflow/bill ingestion and external-account NAV reconciliation,
  live funding settlement schedules/contract multipliers/liquidation and
  private deployment gates remain separate; never infer them from replay.
- [ ] Add independently retained journal tail checkpoints and verified private
  backup/restore; in-file hash chains are not tamper-proof against the file owner.

## PR #6 first review remediation

- [x] Bound the max-window settlement receipt while preserving deterministic full
  report reconstruction and a full-report digest; regression exercises 744h
  SWAP with hourly funding and verifies reopen/idempotence.
- [x] Suppress near-zero variance Sharpe artifacts; test constant nonzero and
  single-return cases.
- [x] Cache verified evidence within the owned connection; invalidate and replay
  on concurrent commits; no open transaction between API calls.
- [x] Validate frozen funding schedule, canonical JSON types, and effective-open
  expiry semantics; add adversarial replay and cost/risk/causality regressions.
- [ ] For future larger or distributed journals, benchmark cross-process replay,
  consider independent authenticated checkpoints and an explicit migration plan.
  The current bounded prerelease format intentionally does not auto-migrate 2.3.1.

## PR #6 second review (merged at 5af7817, reviewed f896891)

Accepted non-blocking observations for later maintenance:

- [ ] In V2.3 ShadowHistory create=True, close the SQLite connection on
  non-standard BaseException (e.g. KeyboardInterrupt) before unlinking
  the exclusively created file; add Windows cleanup regression.
- [ ] Add independent V2.3 regressions for same-direction zero-delta
  effective-open expiry refresh and explicit 2.3.1 old journal rejection.

## V2.4 forward slice follow-up gates

- [ ] Live separately authorized exchange conformance, private client transport
  hardening (legacy account client uses per-request timeout rather than a bounded
  raw-body/whole-capture deadline), account timestamp/flow reconciliation,
  independent prospective timestamp/tail checkpoints and backup/restore.
- [ ] Actual SWAP settlement rate plus independently sourced settlement mark before
  net performance; never use forecast funding for outcome.
- [ ] Confirm private retention and paid model budgets, pair genuine real model
  arms before comparative claims; current forward comparator is disabled.
- [ ] Benchmark max-window repeated verification and cross-process throughput before
  scheduling; no automation, private deployment or emails in this slice.

## PR #7 first review remediation (2.4.1)

- [x] Currency-scope P&L completeness: no partial sum on invalid rows, unknown
  scope or excluded positions; explicit diagnostics and safe null sections.
- [x] Fixed 30-place half-even RSI/MACD projection; tiny residues remain
  valid, prerelease journal version isolated. Document rolling outcome window.
- [x] Add private projection, CLI/encoding/isolation, interrupted creation,
  streamed bounds/deadline, rehashed type/chronology regressions.

## PR #7 second review (merged at f7ef96a, reviewed ca71f7a)

Accepted three non-blocking test enhancements, unchanged in the reviewed merge:

- [ ] Stream EOF after a complete valid JSON body crosses the monotonic deadline:
  explicitly exercise the post-loop deadline guard in forward_market.
- [ ] Assert _project(None, ...) rejects non-dict input; separately exercise valid
  account sections with top-level complete != True yielding snapshot_incomplete.
- [ ] Assert a negative subquantum MACD residue normalizes to canonical zero.


## PR #8 first review remediation (2.5a.1)

- [x] Reject existing main database reparse point/dangling symlink and every
  pre-existing sidecar before exclusive create; check clock before opening.
- [x] Reject Windows device/extended/UNC namespaces and non-fixed/mapped
  volumes both before and after resolution, and preserve source-tree privacy.
- [x] Infer protected roots from actual source/archive, installed wheel/venv
  and flat layouts, never a whole filesystem root; standalone test imports.
- [x] Normalize config lookup/parse failures to path-free ValueError;
  document UTF-8 without BOM and development queue version isolation.
- [x] Add six requested regression groups, standalone checkout CI and flat
  wheel runtime probe; original offline fixture-only policy unchanged.

## PR #8 second review (merged c097aac, reviewed 91ccd7a)

- [x] Resolve both flat wheel probe paths to exercise protection rather than
  an incidental temp-directory link rejection.
- [x] Normalize direct Scheduler initialization/runtime OSError to path-free
  exceptions (preserve FileExistsError type); recheck resolved ancestor Git
  markers including alias paths. Operator ACL and real Windows SUBST environment
  remain deployment checks; regression simulates resolved alias and real
  Windows namespace/Junction coverage remains in V2.5a tests.

## V2.5b offline research follow-up gates

- [ ] Benchmark full bounded replay/lease headroom and provide independent
  checkpoint/backup/restore and explicit archive scope transition before
  reaching journal capacity; no automatic reset of cashflow-adjusted NAV.
- [ ] Separately authorize real read-only exchange client, valuation and bill
  reconciliation (pagination, external vs internal scope and boundary timing),
  independent receipt/timestamp, and data privacy. Synthetic coverage is not
  proof of actual external flow completeness.
- [ ] No true account/model/email/transaction action from this offline
  supervisor. Future real model budget/circuit and private notification outbox
  must be separately reviewed and authorized.

## PR #9 first review remediation

- [x] Reuse transaction-local semantic replay; combine admission/claim, avoid
  clean idle writes, restrict research lease to 30–120s. Test 743-row ledger
  with real monotonic elapsed time at the minimum lease.
- [x] Existing-store open/history/status read-only at committed watermark;
  no audit clock advancement or maintenance, including owner-read-only backup.
- [x] Persist structurally valid nonpositive equity as permanent chain break;
  no divide-by-zero, no re-anchor, exact single rounding.
- [x] Treat deterministic record/capacity overflow as terminal failure.
- [x] Add five regression groups and flat installation research CLI checks.
- [ ] Production host throughput, clock/lease headroom under load, and
  independent archival/checkpoint verification remain deployment gates.

## PR #9 second review (merged 21ad285; reviewed 685c8fd)

- [x] Validate exported synthetic Chain construction: positive equity for known
  NAV, valid peak/max drawdown and all-null unknown state.
- [x] Window-outside pending running/queued tasks fall back to write maintenance.
- [x] Odd half-even and integer-crossing exact rounding.
- [x] Backward audit clock within existing freshness window remains stale.

## V2.5c-1 account ingestion gates

- [x] Fixed OKX GET allowlist, separate timestamp/bill-ID pagination, explicit
  live authorization gate, scoped pseudonymous local snapshot ledger and
  conservative per-currency reconciliation using MockTransport.
- [ ] Independently confirm live regional endpoint/permission, coherent valuation
  times, funding valuation and balance semantics, bill finality/watermark and
  coverage (including subaccounts, fees, earn, fiat and supported bill types).
  Real NAV remains unknown until these gates are satisfied. Do not infer USD from USDT.
- [ ] Production timer authorization, backup/restore, independent checkpoints,
  retained account scope, capacity/rotation and operational throughput.

## PR #10 first review remediation

- [x] M-1: separate account last-change time and local receipt times; shared
  bounded skew validation, preserve bounded pre-slot/future observations as
  unknown, accept old/empty uTime, keep strict proof boundaries.
- [x] L-1: propagate committed clock watermark; reject rollback before
  authentication and idempotent return.
- [x] L-2: retain interval-local trading sequence after numeric cursor
  validation; distinguish unknown transfer codes from pagination failures.
- [x] N-2: reject demo configuration in both modes, remove dead header branch.
- [x] Six suggested test groups plus timestamp, scope and replay regressions.
- [ ] N-1 / L-2 calibration: separately authorized read-only samples to measure
  valuation disagreement and cross-ledger transfer timestamp offsets; assess
  bounded absolute/relative equity tolerance and uniquely matched transfer legs.
  Current cent tolerance and exact pairing unchanged; no live NAV attestation.

## PR #10 second review (merged 5124a79; reviewed 1de9444)

- [x] Capture clock sampled after read snapshot; reject window/clock rollback
  before dedup or network. Deterministic concurrent watermark and window tests.
- [x] Reject 2.5c1.0 old ledger read/create, byte-for-byte unchanged.
- [x] LIMIT=2 multirow/page sequence replay and cross-page timestamp inversion.
- [x] Concurrent same-hour committed record returns idempotently without request.

## V2.5c-2 local personal research and calibration diagnostics

- [x] Independent predeclared public market ledger and fail-closed private
  archive read gate; coarse local-only account projection, strategy/risk/challenge
  and synthesis; existing public model adapter and budget gate, no private prompt.
- [x] Paired fixture evaluation, valuation discrepancy bins and uniquely matched
  transfer candidate window diagnostics (no rule relaxation).
- [ ] Separately authorized genuine samples, independent labels and held-out
  calibration/validation approval, verified real account NAV, out-of-sample
  economic efficacy, production private scheduler/timer/backup and email consent.

## PR #11 first review remediation

- [x] L-1: separate completed model semantic disagreement from execution/
  validation failure; hard wait_for_data and abstain in both single/team.
- [x] L-2: non-USD positive trading equity over max(scoped cross-checked
  equity, all positive trading equity), no USD-cash or tiny-subaccount
  false concentration; unknown if equity not verified/current/positive.
- [x] N-2: fixed zero-filled calibration windows; symmetric ambiguous leg
  counts and conservation, no greedy or cross-window matching.
- [x] Four regression groups: model failure and completed disagreement,
  positive/negative concentration cases and resolved team, transfer graphs
  and window degeneration, exact consent/type gates and repeating fixed
  request budget settlement.
- [ ] N-1: independently sourced USDT/USD and USDC/USD price/collateral
  evidence, depeg detection and held-out normal/stress labels; no assumed
  parity, no new endpoint or relaxed coverage/NAV gate before explicit
  independent read-only validation and approval.

## PR #11 second review (merged 946c188; reviewed 53f914d)

- [x] Nit-1: require non-USD pure spot consistency across spotBal, cashBal,
  eq and positive eqUsd; incomplete/borrowed or mismatched component is not
  covered. Zero spot with nonzero positive/negative/account USD evidence tests.
- [x] Unknown trading transfer subcode excluded from all candidate windows
  and counted in excluded_trading_transfer_rows.
- [x] Nonpure zero-spot/negative borrow balance regression on full archive.

## V2.5c-3 offline validation contracts

- [x] Fixed synthetic dual-source direct USD quote contract, depeg and
  disagreement boundaries, explicit collateral/negative liability coverage.
- [x] Training-only bounded candidate, precommitted chronological holdout
  with explicit labels and matching identity/false-pair error checks.
- [ ] Obtain truly independent source provenance, actual account valuation,
  complete collateral/liability/settlement, finality and independently
  retained signed labels and split commitment. Real certificate remains
  impossible to grant in this slice; approve live data and threshold change
  separately. No private data or credentials in public CI.


## PR #12 first review remediation

- [x] M-1: quote observation age and observation-to-receipt latency anchored
  to the valuation/observation, not late research or label cutoff. Preserve
  historical depeg diagnostics; reject future data and flag late receipt.
- [x] M-2: strictly after last training label availability for all holdout
  sample times, candidate legs, and quote observation times; reject equality.
- [x] L-1: supported linear swap margin and instrument quote/settlement currency
  both checked, with no new instrument/scope admission.
- [x] L-2: exact finite-decimal priced-component value and separate stablecoin
  liability face-floor stress scenario; uncovered amounts never filled/netted.
- [x] N-1: exact version/hash/nullable candidate integer-list grid validation
  before frozen plan comparison; sanitized invalid-input rejection.
- [x] N-2: nonpure and failed quote/valuation components explicitly counted as
  unknown and unverified USD; document overlapping diagnostic counters.
- [x] Five regression groups: false and missed transfer/label scoring, quote
  age/latency/skew/spread and delayed labels, strict internal feature split,
  funding/spot USD band and pure USD live rejection, exact decimal values and
  independent liability/collateral stress with uncovered components.
- [ ] Actual independent sources, account completeness, label custody and
  signed live certification remain separate authorized validation work;
  existing production equity/transfer proof and real NAV hard denial unchanged.

## PR #12 second review (merged 89c1f826; reviewed d090df0)

- [x] Low: downgrade fixture component coverage when cross-checked equity is
  false or earn/classic is nonzero, even if visible balances are priced.
- [x] Nit: explicit USD spotBal, when supplied, must equal cashBal.
- [x] Regression: observed-after-valuation, reversed receipt and valuation
  after cutoff fail closed.
- [x] Regression: whole-archive equity mismatch, nonzero external subaccount
  valuation and anomalous USD spotBal downgrade regardless of quote status.
- [ ] V2.5d-1 validation follow-up: independently confirm actual direct USD
  trading availability by region, full account inventory/export coverage,
  independent label custody, revocation freshness/rollback controls,
  and independently review real certificate issuance. No production NAV change.

## PR #13 first review (reviewed 0088b158)

- [x] M-1: explicit Kraken canonical/alias key allowlists, strict coin isolation.
- [x] M-2: four bounded 50-trade windows, exact causal as-of selection per
  source, no pre-valuation trade means unknown; strict validation of all rows.
- [x] L-1: signed mode hashes for the three evidence roles, signed cutoff,
  revocation issuer key and bounded integer sequence; protocol 2.5d1.1.
- [x] L-2: spot-only empty position mode and independent spot borrowing setting.
- [x] N-1/2/3: positive volume and IDs, broken trade rejection, fixed User-Agent,
  recursive-input fail-closed boundary and README dependency consistency.
- [x] Five critical test groups: independent signed binding mutation cases,
  live-shaped candidate/never NAV, exact certificate and revocation boundaries,
  independent explicit network gates, subaccount/cardinality/submillisecond
  and real-format time-window regressions.
- [ ] Authorized live API shape, source availability, completeness and custody
  verification; persistent monotonic issuer revocation watermarks and latest
  trustworthy revocation distribution. Signed sequence alone cannot prevent
  rollback across calls. No certified production NAV or policy relaxation.


## PR #13 second review (merged 92f38ecd; reviewed c2baac6c)

- [x] Nit: reject explicit null/non-boolean Gemini broken marker.
- [x] Regression: same-millisecond trade ordering/selection across source normalization.
- [x] Regression: reject the old signed protocol version.
- [x] Regression: reject explicit null broken marker.
- [x] V2.5d-2: persistent monotonic revocation sequence and issuer scope,
  append-only candidate evidence, independent latest chain-head checkpoint.
- [ ] Authorized private acceptance: confirm raw export pagination, actual
  independent roster and reference custody, true labels, full product and
  nonstablecoin price coverage. Provision independent durable checkpoint
  custody and latest revocation distribution; test recovery procedures before
  deployment. No actual live certificate or production NAV authorization.


## PR #14 first review (reviewed 1ea85b80)

- [x] M-1: separately signed stablecoin book USD and independent market USD;
  market price-band rounding only, unchanged production equity/transfer gate.
- [x] M-2: journal-specific millisecond clock, persistent event/watermark units
  and exclusive expiry, versioned old-journal rejection.
- [x] M-3: exact proportional partial collateral with bounded one-cent
  representation, no double counting or full collateral relaxation.
- [x] L-1: master mode/position side and spot-only consistency.
- [x] L-2: canonical decimal strings before hashing and verification;
  v2.5d2.1 domain-separated dimension digests reject old signatures.
- [x] L-3: explicitly close the SQLite tamper test connection.
- [x] Five test groups: stablecoin price/rounding and non-USD collateral,
  cash-flow window/external/duplicate transfer, causal signature and bounds,
  projection/mode/numeric binding, and journal live gates, ms expiry,
  capacity and renewal. Byte-limit test uses reduced exact serialized budget.
- [ ] Private real data acceptance, subaccount mode evidence, independent
  nonstable price evidence and checkpoint custody remain unverified.
  Old journals have no automatic migration or authorization; never reset a
  revocation lineage as continuation. Production NAV hard denial unchanged.

## PR #14 second review (merged 6a4d9769)

- [x] Low risk: same-currency gross asset/liability and net direction
  consistency, including stablecoin independent market valuation.
- [x] Low risk: validate position decimal fields before signing.
- [x] Regression: same-currency gross/debt and net-direction boundaries;
  pre-sign noncanonical stablecoin market_usd and cash_flows.usd rejection.
- [x] Regression: exercise actual 128-row dimension capacity and 129-row rejection.
- [x] V2.5d-3 offline raw pagination replay, configuration and nonstable
  price attestations, separate checkpoint ledger/recovery and hourly acceptance.
- [ ] Authorized independent real exports, live nonstable sources, external
  backup custody, real hourly execution and unsupported cashflow patterns:
  not yet operationally validated. NAV remains hard-denied.

## PR #15 first review (9f6f6e0e)

- [x] Medium: capture receipt <= primary availability <= signed inventory
  availability <= cutoff; 60s freshness unchanged.
- [x] Low: mutual journal/vault file and sidecar exclusion before create/open
  and on path revalidation; check file identity after BEGIN.
- [x] Low: document nonstable price coverage/agreement-only semantics and
  private acceptance plan; real independent USD valuation and book price
  reasonableness gate remain prerequisites to a real shadow certification.
- [x] Regression: nonempty USD cashflow and unsupported/mismatched
  cross-account cases, OKX-shaped gates/clock without network, active
  revocation, fork and exact hour/price/size capacities.
- [ ] Independent V2.2c maintenance: investigate Windows budget contention
  (SQLite 1s lock wait and two write transactions per reservation). Consider
  bounded 10s wait or read-only reopen validation; add thread/process
  contention regressions while preserving strict budget and failure-closed
  behavior. No change to budget code or model-call gate in PR #15.
- [ ] Private rollout (after merge and separate opt-in): source/role
  provisioning, independent price reasonableness and externally held
  checkpoint recovery, 2 then 24 hourly observations, model evaluation
  and separately authorized email. Do not claim live certification yet.

## PR #15 second review (merged cec42291)

- [x] Low risk: outer role signatures cannot predate the latest inner
  certificate or revocation evidence availability.
- [x] Regression: reject a dangling sidecar symlink where the platform
  supports creating it (otherwise explicitly skip the OS-specific case).
- [x] Regression: all four role signatures reject sub-second causal inversion;
  late primary/config evidence also fails the unchanged freshness gate.
- [x] Regression: longer divergent checkpoint chain and valid revocation
  transition coverage.
- [x] V2.6a: isolated private install, local doctor/config, consent-gated
  single capture and independently signed hourly acceptance with additional
  nonstable book/mark valuation gate.
- [ ] Private acceptance still requires independent signed source provisioning,
  initial baseline, actual account capture, checkpoint recovery and 2–24 hour
  shadow chain. The 1% extra pilot price envelopes require real-data
  calibration, not a production threshold relaxation.
- [ ] Separate existing V2.2c budget lock contention maintenance remains open.

## PR #16 first review (846c5809)

- [x] M1: mandatory independently pinned trust before capture; true single-master
  roster only for real pilot, exact master scope/role and local receipt matching.
  Subaccount/multiple roster real deployment is deliberately unsupported.
- [x] M2: private source wheelhouse and regular single-link wheels, fixed-volume
  validation, exclusive staged copy of all wheels, project SHA-256 checked during
  copy and all staged hashes rechecked before install; explicit Windows ACL acknowledgement.
- [x] L1: scrub pip environment, disable all config files without conflicting pip
  isolated flag, reject direct dependency references, audit installed metadata.
- [x] L2: resolved Windows drive and safe wheel names, launcher fallback and
  case-insensitive valid SHA-256; Windows wrapper preflight in CI.
- [x] L3: only stablecoin-quoted linear SWAP with matching settlement, positive
  nonzero notional, separate exact market valuation; inverse/cross/futures blocked.
- [x] L4: thin private deployment shadow wrapper checks every retained local hour
  against the existing journal/checkpoint chain and added market gates.
- [x] L5: bidirectional known SQLite/hour file exclusion, Doctor existing file
  inspection and redacted API failures.
- [x] Five added test groups: exact asymmetric book/mark edges, nonstable debt/
  collateral and short positions, unsupported products, real gates and receipt
  binding/chain, installer path/permission/link/staging protections.
- [ ] Separate live private validation still required; no actual ACL verification,
  dependency provenance certification, real evidence provisioning, calibrated NAV
  or automatic scheduling. Independently verified empty subaccount roster is mandatory
  for the single-master pilot. Multi-account deployment deferred.
