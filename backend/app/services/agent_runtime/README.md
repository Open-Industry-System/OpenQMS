# Agent runtime services

## Controlled attachments

`attachment_storage.py` is a private filesystem primitive for scan-gated task attachments. It accepts only validated, server-generated namespaces and attachment UUIDs; it never accepts or returns filenames, storage keys, or paths. The storage root and namespace directories are `0700`, staging files are `0600`, symlinks are rejected, and `promote`/`open_clean` revalidate the caller-provided SHA-256 and size.

`clamav_scan.py` is an internal ClamAV `zINSTREAM` wire client. It sends `zVERSIONCOMMANDS\0`, then `zINSTREAM\0` and big-endian chunk frames ending in a zero-length frame. It uses one bounded 60-second-or-less exchange, accepts only a strict single `OK`, `FOUND`, or `ERROR` result, and collapses connection, timeout, malformed, and daemon-error cases to `unavailable` without exposing daemon failure text.

`task_attachments.py` commits per-task and per-user inflight quotas before receiving client input. Bounded staging owns no scanner slot; the scanner slot is acquired only after the complete local staging descriptor can be rewound. A separate short metadata lock coordinates staging creation with recovery snapshots and orphan sweeps. Recovery preserves live reservations and expired reservations cannot resume into publication. Busy scanner admission removes staged bytes and releases quota rather than retaining an unbounded queue.

`attachment_recovery.py` is platform/maintenance-only reconciliation. It serializes
with the attachment pipeline, finishes only durable `promoting`, expired
`scanning`, and `purging` metadata states in the exact current live namespace,
and preserves unknown or historical namespaces. Whole-generation removal requires
a durable exact platform disposal record (`test_rebuild` or future
`tenant_destroyed`); it never relies on upload-owner authority and cannot publish
an orphan file. When attachments are already enabled, startup validates and runs
one bounded reconciliation pass. A live pipeline lock defers that pass; other
validation/recovery failures leave attachments closed for that process. The fixed
`python -m app.cli.agent_task_attachments reconcile` command exposes the same
aggregate-only maintenance pass without accepting paths, tenants, or wildcards.

These primitives are not routes and do not enable attachment upload, plugin/model delivery, or lifecycle behavior.


## R5 D5 commands (T4 internal service, admission not yet open)

`d5_commands.save_proposal` re-resolves the target from the signed run, keeps the installation -> task -> run lock order, then locks the CAPA, the complete source parent rows and the current ACL. Save, parallel alternatives and explicit replacement write the proposal, task sequence number, command ledger and reference audit in one transaction. `POST /api/agent/runtime/capa/d5/proposals` is registered, but `model_d5_proposal_v1` is not in the profile directory and is rejected by default; metadata, R4b and staff credentials gain no write capability.

See [R5 D5 proposal service](../../../../docs/development/capa-d5-proposals.md) for the source closure and retry contract. T6/T7 must wire in real deployment bindings, complete tool/message release and model egress before this opens. The T4 real-database tests only stand in for the final R5 admission condition; they still execute the signed run, existing canonical installation/task source authorization and live ACL; no model is called.

R5 T6 adds a default-off Darwin controlled model pilot, immutable selected model
versions/task bindings, a managed-only claim path and platform-owned pinned model
HTTP egress. Historical task DTOs expose only the original model ID/name/version.
Failed or unknown model sends leave control audit attempts, not usable D5 basis.
See [R5 model egress](../../../../docs/development/r5-model-egress.md) for approval,
credential references, exact network isolation and checkpoint compatibility.
