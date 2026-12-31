# Maintenance backlog after PR #2

PR #2 merged after [review of 4058ec9](https://github.com/fhta0/crypto-investment-advisor/pull/2#pullrequestreview-6572775251) and CI run 52940485377. These are non-blocking review observations, not accepted production risk parameters.

- [ ] History: extremely shallow module paths should return ValueError rather than IndexError (currently fails closed).
- [ ] Legacy/public CLI: nonexistent custom stream codec and both stdout/stderr closed should fail with consistent sanitized exit behavior.
- [ ] CI maintenance: review current action versions and Node.js runner compatibility, update pins separately.
- [x] Distribution test: execute demo in the same process before checking that authenticated client/HTTP libraries remain unloaded (V2.2a).
- [ ] Explicit second wheel build from extracted sdist: default python -m build already builds wheel from sdist; consider a separately asserted build in future CI.
- [ ] Verify old OpenClaw Skill registration on an authorized installation before changing the registered name.
