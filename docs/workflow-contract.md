# FileRank: C

# Reusable Workflow Contract — Test v1 (development)

Provider: `HyungseonSong-plasma/work`. The reusable test workflow builds the exact reviewed provider commit `c21f73ae8f1bd1f8d80f1ae3955c57607cf85896` (D5 integrated; Python package version `0.1.0.dev0`), pins checkout/setup-python actions and verifies the pinned setuptools backend wheel SHA256 before building. The workflow revision and embedded provider revision are intentionally distinct and reviewed together. No public release or license grant is implied.

A consumer owns its local event subscription, the fixed `tests/work_contract.py` script and least-privilege caller permissions. The script uses installed `work.libs` APIs, with no need to copy the provider source, YAML job mechanics or TOML registries. It must be self-contained (isolated Python, no caller cwd import), exit nonzero on failure, and not mutate remote resources. See `tests/work_contract.py` for a real two-test fixture.

Example caller (replace FULL_REVIEWED_WORKFLOW_SHA with the exact approved provider workflow commit):

```yaml
name: Work contract
on:
  workflow_dispatch:
permissions: {}
jobs:
  contract:
    permissions:
      contents: read
    uses: HyungseonSong-plasma/work/.github/workflows/reusable_test.yml@FULL_REVIEWED_WORKFLOW_SHA
```

Test v1 supports a fresh owner-initiated push or workflow_dispatch on a personal repository branch. Callers should restrict their normal event triggers to their own trusted refs; pull_request/pull_request_target, tags, reruns and untrusted authors are not accepted. A rejected event fails the validation step, rather than silently skipping the job. The provider checks out the caller event SHA and its own pinned commit in separate directories, verifies them, builds the wheel with an exact backend hash, and installs into a fresh environment outside the checkouts. The caller script must be a regular file at the exact fixed path with no symlink redirection. No secrets inheritance, runtime token, arbitrary path, ref, command, configuration override or mutation inputs are provided. The callee grants contents:read only; it cannot elevate caller permission. The isolated Python and reduced environment limit accidental imports/credentials; this is **not a sandbox** and the caller code must be trusted. It is not a release signature or byte-reproducibility guarantee.

The workflow logs caller repository/SHA, provider SHA, built wheel SHA256, installed package path and test outcome. It does not establish that the consumer has adequate tests or that write operations are authorized. All four existing mutation workflows remain local and unchanged. Before sharing those workflows, review repository-local policy ownership, authorization evidence, workflow identity, dispatch and serial/concurrency semantics. Never silently apply the provider's deletion policy to a consumer repository.

External adoption requires the consuming repository's own Work/authority gates. In particular work-controller classifies both .github and tests as B-rank; an exact scoped owner approval is required before changing those files. Do not bypass this by using a temporary branch.


## Push execution v1 primitives (development, #87)

The library primitives are independently read-only. The Push PR worker adapter uses them
for explicitly requested merge and branch deletion; Comment Trigger and Direct Dispatch
remain available during functional migration.
For an independently selected route, `work.libs.workflow.parse_push_request` accepts
bounded UTF-8 JSON bytes with exactly schema (integer 1), request_id, base_sha,
ordered execution array and parameters object. A trusted caller provides its expected
branch (`run/<route>/<request_id>`), workflow, existing WorkflowRegistry and
operation-specific parameter validator. The immutable result holds the normalized
execution tuple and canonical parameter JSON. Unknown keys, duplicate JSON keys,
unregistered routes and invalid parameters fail closed. The caller must obtain a
regular request blob at the fixed path, verify reviewed base/commit/approval and
persist identity; parsing is not authorization.

`work.libs.github.PushRunKey` binds repository name/ID, workflow filename, branch
and published head SHA. `find_push_run(api, key)` makes GET requests only:
filter workflow runs by branch, head SHA and push event, validate response identity
including head repository and attempt 1, reject ambiguous/incomplete listings,
and re-fetch the unique exact run ID. None means no matching run in a consistent
listing, not failure to execute. Transport exceptions and identity mismatch must
not trigger another push. A caller persists intent and published SHA, polls within
a bounded deadline or reconciles on its next invocation, and uses the exact run
ID for jobs/logs and final outcome. Do not confuse submission with success.
No automatic retry, branch publication, cleanup, locking, or privileged worker
event adapter is included in these primitives; those are later integration work.


### Push PR workers (incremental)

The request-only ingress and default-branch receiver reuse the existing PR merge and
branch deletion domain operations. Ordinary request IDs remain validation-only;
an owner-reviewed interactive mutation must explicitly use `apply-manual-<unique-id>`.
A scheduled mutation uses `apply-queue-<owner-queue-comment-id>` and the receiver
re-fetches the exact unchanged /queue approval on the target PR and compares its chain
and reviewed SHA. Queue approval comments are evidence, not execution triggers.
Do not reuse a request ID, recreate an old branch, or use the manual route for
scheduled queue work. Exactly-once and advanced replay isolation are not guaranteed.

The receiver validates the exact upstream run and request on its default-branch SHA
before either mutation job starts. Each stage independently revalidates the same
immutable request and calls the existing PR action/report bindings. For a serial
request Delete needs successful Merge; Single Delete requires Merge to be skipped.
Existing target SHA, PR state, Git lease and branch-use checks remain unchanged.
A successful deletion job can represent a safety skip; inspect the report and remote
ref. Both the validation and mutation jobs log source/receiver Run IDs before later
validation, including rejected requests. Existing manual dispatch and comment ingress
remain until migration is verified. Actions deletion uses the separate route described below.


### Push Actions deletion (incremental)

Use `run/actions-delete/<request_id>` and `execution: ["delete actions"]`.
The parameters object contains the existing exact single-run fields or a `runs`
array; do not combine them. Manual owner apply IDs require no source PR.
A scheduled apply-queue ID additionally supplies `source_pr` and re-fetches the
exact unchanged owner /queue comment on that PR; the approved single/batch wire
input must match before normalizing. The common receiver performs read-only
validation, then a dedicated actions:write job revalidates and calls the existing
batch worker, with the existing concurrency group and retention/target checks.
Neither the ingress run nor the current worker run may be targeted. Probe IDs
remain non-mutating. Existing Actions dispatch and Comment Trigger remain.


### External controller operation receipts

An owner connector may create a unique `controller/run/<plan-sha256>/<nonce>` branch containing a single commit on current default HEAD that adds only regular `controller.json`. The read-only receipt triggers the trusted default-branch Controller receiver. The envelope has exactly schema (integer 1), operation (init/status/prepare/step), plan_sha256 (full lowercase SHA-256), plan_base64 (exact plan bytes encoded as base64), and expected_state_sha (null for init; exact current state revision otherwise). The receiver rejects stale base/ref, non-owner or replayed run, wrong repository or plan digest, and stale state. It executes no source from the request branch. External step cannot publish a fresh request; prepare persists intent and returns the canonical publication descriptor. The external owner must independently recheck state revision/base/absence and create the request once. Missing output/ambiguous publication requires reconciliation, not retry. Results are timestamped CONTROLLER_OPERATION_RESULT JSON records with receipt/receiver IDs, request and receiver SHA, operation, state revision and result. State/request/operation refs are append-only; no automatic cleanup or force update. Existing queue approval is still required for apply. No new PAT. Do not use this as evidence of live mutation safety until the live gates pass.

The receiver additionally restricts REST writes to its own state-only tree/commit/ref checkpoint. `status` permits no writes. State revision binding prevents repeated state-changing operations under the append-only contract; duplicate read-only responses are not an exactly-once delivery guarantee. A premature `step` before publication can change waiting detail and invalidate the original descriptor; the publisher must reconcile instead of retrying blindly.
