# Ledger review guidance

- Scope reads to one account, even for owners who manage multiple accounts.
- Amounts are integer cents. For billing changes, trace a partial refund through
  persistence, API and export. Give the expected and observed balance.
- Retries with the same operation key must return the original receipt.
- Each batch accepts starts strictly before its cutoff. Test equality and both
  sides of the boundary.
- Exports use a frozen snapshot. Later edits appear in the next export by design.

Replace the path below with an existing small text file or remove the line.

@context docs/billing-rules.md
