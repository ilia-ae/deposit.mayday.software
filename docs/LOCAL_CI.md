# Signed local checks and publication

All project checks run on the owner's Mac or another explicitly designated local
machine. Native Cloudflare build and publication remains the owner's operational
exception. No GitHub-hosted project test, dependency install, build or deployment
is enabled.

## Normal publication

Use Node 24 and the local Docker Desktop. Prepare the verifier image once:

```sh
docker build -t local-ci-signature-verifier:2.338.2 -f .ci/Dockerfile.verifier .
```

Commit the intended changes with the configured Git/YubiKey signer, then run from
the repository root (choose a new report directory for each attempt):

```sh
python3 scripts/local_ci.py run --report-dir /private/tmp/site-ci-run
python3 scripts/local_ci.py sign --report-dir /private/tmp/site-ci-run
python3 scripts/local_ci.py publish --report-dir /private/tmp/site-ci-run
```

The first command executes every mandatory command in `.ci/local-ci.json` on a
clean, signed source commit. It records process results, tool versions, full logs,
and SHA-256 hashes of generated files. A missing tool, failed/blocked check, dirty
tree or incomplete report stops publication. Inspect local private logs before
publishing them; never put secrets in check output.

The second command creates a hardware-signed **Git evidence commit**, whose sole
parent is the exact tested source commit. Its tree contains only `report.json`,
`artifacts.json` and the check logs. Git signing uses the owner's existing signer
and touch window, with an explanatory `YK_SIGN_NOTE`; no new signing key or slot
is created. Evidence is valid for 48 hours, not transferable to another commit,
tree, repository, command set or check policy.

The final command pushes only the immutable evidence branch, starts one isolated
local GitHub Actions verifier, waits for its independently published
`local-ci/verified` check, and only then pushes the tested source to `main`.
Cloudflare's existing native push integration subsequently builds and publishes
the site. Missing local Docker or missing evidence stops this process; it never
falls back to a paid/cloud test runner. `--verify-only` verifies without promoting
`main`. Check `.git`-external reports with `python3 scripts/local_ci.py verify`.

## Trust boundary

- GitHub `main` requires signed commits and the `local-ci/verified` check from the
  GitHub Actions application, with no bypass actors. The local publisher also
  checks the exact workflow run, evidence ID and independent check result.
- The workflow is **dispatch-only on trusted `main`**, never a PR/pull-request-target
  execution. It loads only `scripts/ci_attestation.py` from `github.workflow_sha`;
  its SHA-256 is pinned independently in `LOCAL_CI_VERIFIER_SHA256`.
- `LOCAL_CI_ALLOWED_SIGNERS` pins the owner's registered public Git-signing key,
  restricted to the `git` namespace and the `site-local-ci` principal. Both source
  and evidence signatures must pass native GitHub verification and OpenSSH
  verification against that pinned key. The source policy's independent SHA-256
  is pinned in `LOCAL_CI_POLICY_SHA256`; a source change cannot silently weaken it.
- Repository writers who can author Actions workflows and administrators who can
  change the pins/rules are trusted maintainers. GitHub Actions app identity alone
  does not distinguish two workflows authored by the same trusted maintainer.
  Keep write/admin access limited accordingly; the local publisher additionally
  verifies the expected dispatch and exact check identity.
- The verifier reads Git metadata and hash-checked blobs through one authenticated
  API connection. It validates every command/result, freshness, full log digest,
  manifest digest, required artifact group, exact source/tree and source ancestry.
  It never imports or executes code from the tested source or evidence tree.
- No hosted Actions minutes are used. The existing pinned local ARM64 runner image
  is used for one job in a non-root, read-only container with no host mounts,
  signing key, production credentials or Docker socket. Its unique attempt label
  prevents stale queued jobs consuming a later attempt. The container and runner
  registration are removed on success, failure and interruption.
- The workflow has only `contents: read` and `checks: write`. The runner's temporary
  registration credential crosses stdin only. Nothing grants a project test job
  permission to publish a successful check directly.

## Updating the verification policy

Run `python3 -I scripts/test_ci_attestation.py` **locally** after changing the
verifier. Review the actual policy and verifier diff, then deliberately update
their repository-variable pins through the owner's administrative connection.
Do not auto-pin arbitrary PR content or weaken branch rules to make a failed
publication pass. Re-run the complete local policy for the new signed commit.

The initial installation is bootstrapped once with an already locally verified,
signed source and evidence pair, before the verifier exists on `main`; the
required-check rule is installed only after the independent verifier succeeds.
Subsequent publications must pass that rule before Cloudflare sees a new `main`.

Aliro's deployment mirror includes its existing local browser suite and controller
host tests; its documented five browser skips remain explicit. Deposit includes
its extension build and unit checks. A successful report covers the exact commands
listed in that repository's policy, not unrelated firmware or production hardware.
