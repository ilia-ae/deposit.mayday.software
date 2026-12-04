# ADR: Signed local CI evidence and native site publication

**Status:** Accepted and implemented after local trust-boundary regression review
**Date:** 2026-12-04
**Deciders:** Owner's local-only testing and signed-report publication instructions

## Context

Six private sites use native Cloudflare push builds. GitHub's commit-signature
rule establishes authorship but proves no local checks. Hosted Actions minutes
have been exhausted. Project checks must remain local, existing operational
Cloudflare builds must remain enabled, and untrusted PR code must never enter
a verifier with a check-writing token.

## Decision

Use the existing owner-controlled, isolated ARM64 Actions runner pattern and
hardware-signed Git evidence commits. A report commit has exactly one parent:
the tested source. It signs results, full logs and a build artifact hash manifest.
GitHub's dispatch-only verifier is loaded from trusted main and independently
hash-pinned; it reads only Git objects, verifies the pinned public key, exact
source/tree, independently pinned mandatory policy and all evidence digests.
The publisher waits for the exact verifier's check before pushing main. GitHub
Pro's required-check rule enforces this gate for ordinary direct pushes, without
changing Cloudflare's native build triggers or increasing the Actions budget.

## Options considered

- Commit signature alone: already available and inexpensive, but cannot establish
  completed local checks. Rejected as evidence.
- GitHub-hosted signature-only jobs: technically suitable, but subject to the
  exhausted hosted-minute budget. Kept out of this implementation.
- Signed Git evidence plus one-job local verifier: reuses the existing proven
  owner-controlled runner pattern, requires no new hardware key or long-lived
  secret, and supports independently issued GitHub checks. Selected.
- Running project tests in Cloudflare or GitHub: conflicts with the owner's local
  testing policy. Native Cloudflare's existing production build remains solely
  the explicit publication exception, not a substitute for local evidence.

## Consequences and reviewed failure cases

The Mac and Docker must be available to issue a new verified publication. There
is no always-on runner, cloud-test fallback or idle executor. A signer touch is
needed for the source and its report; report expiry requires a new local run.
Policy/verifier changes require intentional administrative pin updates. Trusted
repository writers/admins remain within the trust boundary.

Local regression checks cover a valid real SSH signature; rejected unsigned or
untrusted evidence; forged signature/payload; wrong source, tree, repository or
parent; stale/future/dirty reports; missing, duplicate, reordered or substituted
checks; failed/timeout/boolean exit codes; altered/missing logs; altered manifests
and path traversal; policy weakening; divergent source; extra files/symlinks;
duplicate JSON keys and corrupt Git blobs. None of these tests runs in Actions.
