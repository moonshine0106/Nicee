# Phase 4E: policy revocation and in-flight effects

Policy revoke and replacement revoke policy-bound decisions that have not reached
the dispatch cut-off, and merge authorizations that are still authorized. The
serialized decisions are:

- An approval is in flight after its SQLite transaction moves
  **approved_decided → reply_dispatched** under the adapter transport's send
  lock. That transaction checks the retained policy id/version, current policy
  status and expiry, approval deadline, operation digest, and mission generation.
- A merge is in flight after its SQLite transaction moves
  **authorized → executing_git**. The same transaction compares the authorized
  candidate, frozen snapshot binding, L2 gate receipts, and current L3 review
  to durable evidence. The merge still requires the Git ref compare-and-swap;
  revoking earlier prevents entry into executing_git.

An in-flight marker means authorization to attempt the effect, not a guarantee
that the RPC reached its provider or that Git moved the ref. A revocation after
the marker does not retract an in-flight effect. SQLite does not make writes to
a subprocess pipe or Git atomic with the database. Inspect the runtime or merge
receipt to determine the outcome.
