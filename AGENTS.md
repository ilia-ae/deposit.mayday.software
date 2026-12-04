# Project checks and publication

## Signed local CI publication

- Mandatory checks and artifact groups are in `.ci/local-ci.json`; run them only locally.
- Use `scripts/local_ci.py run`, `sign`, then `publish` with a private `--report-dir`.
- The sole Actions workflow is the dispatch-only signed-evidence verifier, run in a one-job local container; no hosted runners or project code.
- Require `local-ci/verified` from GitHub Actions and signed commits before pushing `main`; Cloudflare native publication remains enabled.
- Missing, stale, failed or incomplete evidence must block publication. Do not waive or silently skip checks.
- Follow `docs/LOCAL_CI.md` and the reviewed trust design in `docs/adr/0001-signed-local-ci.md`.
