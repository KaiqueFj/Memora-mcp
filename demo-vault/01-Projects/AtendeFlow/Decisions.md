# AtendeFlow | fictional proof-of-concept notes

These are synthetic examples, not actual AtendeFlow project decisions.

## ADR-DEMO-017: confirmation of booking

The booking engine requires the customer to confirm the currently proposed time.
When an old confirmation arrives after a replacement proposal, reject it as stale.
A replay of the valid confirmation must resolve to the same appointment identifier.
The fictional regression case is called AMBER-ORCHID-731.

## Observability

Log the operation identifier and outcome, not the customer's message.
