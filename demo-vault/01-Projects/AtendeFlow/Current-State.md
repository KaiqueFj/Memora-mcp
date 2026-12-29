---
schema: memora-checkpoint/v1
type: checkpoint
project: AtendeFlow
status: current
timestamp: 2026-12-29T00:19:11Z
---
# Verify booking confirmations

Synthetic checkpoint replacing the earlier Current-State.md at d52f65f.
Decision — ADR-DEMO-017 rejects stale confirmations so an old reply cannot accept a replacement time. Valid replays reuse the same appointment ID.
Change — Recorded the confirmation cases against the Memora demo at d52f65f.
Evidence — On Windows at d52f65f, `.venv\Scripts\python.exe -B -m unittest discover -s tests -v` passed all 15 Memora tests with no skips. This covers retrieval only.
Open issue — Booking behavior remains unverified.
Next — Run AMBER-ORCHID-731 with a stale reply after a replacement proposal, then replay a valid confirmation and compare appointment IDs using synthetic bookings.
Sources — 01-Projects/AtendeFlow/Decisions.md lines 5–10 and Memora tests/test_index.py and tests/test_vault.py at d52f65f.
