# Ledger review guidance

This file adds domain rules to the shared reviewer. Keep only rules relevant to
this repository. Replace the example context path with an existing small text
file or remove that line before adoption.

## Invariants

- Each record belongs to one account. A request for one account must never
  include records from a different account, even when the owner has access to both.
- Amounts are integer cents. Refunds reduce the balance. Compare persisted
  values with API and export results for partial refunds.
- Repeating an operation key after a lost response must return the original
  receipt. Distinguish retries from genuinely new requests.

## Where to focus

- For changes under `src/billing/`, trace one numeric example through persistence
  and serialization. Give the expected and observed values.
- A batch includes starts strictly before the cutoff. Equality belongs to the
  next batch. Check the boundary itself and either side of it.
- Exports intentionally use a fixed snapshot. Later edits appearing only in the
  next export are expected.

@context docs/billing-rules.md
