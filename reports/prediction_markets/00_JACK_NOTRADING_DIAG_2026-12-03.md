# PM — Why isn't kalshi_jack trading? (READ-ONLY diagnosis) — 2026-12-03

Agent: PM code agent. Scope: READ-ONLY (sqlite mode=ro, journal/systemctl show, file reads). Nothing
changed on the box. Worktree `cc-pm-jack-notrading-diag-2026-12-03-wt` off `origin/prod-live @ b1ade21c`.

Symptom (Jack, 2026-12-03): kalshi_jack not trading; kalshi_karen IS trading; kalshi_marc + kalshi_trey
still down (credentials/attestation not refreshed).

---

## Hypothesis ranking (written BEFORE any box query, per the Phase-1 instruction)

Cross-check that constrains everything: **karen IS trading ⇒ `arm:global` is ARMED** (a sub is armed only
if global AND sub are armed). So jack's block is at the account/sub scope, not the global master. That alone
excludes a global-disarm cause.

Ranked causes for jack, most→least likely, with the evidence each predicts:

1. **Kalshi location-attestation lapse → `auth_failure` account-wide latch (LEADING).**
   Context fact (from the prior session, to verify): on 2026-11-17 jack's `api_key_region_expiration_ts`
   read **2026-11-24 12:56Z**. jack was 26/26 armed at the 11-20 wrap and attestation was still valid then,
   so his lapse would fall on/after **11-24 12:56Z** — AFTER the wrap. The first gate-passing order POST
   after the lapse returns `403 ... location attestation ... missing or expired`; `live_driver.py:1146-1156`
   routes a 401/403 to `arm.latch_auth_failure(account, ALL active cats)` → every jack category
   `armed=false, latched=true, auto_trigger=auth_failure, manual_exit_required=true`.
   PREDICTS: jack arm rows latched auth_failure, ts on/after 11-24 12:56Z; a `pm_subdivision_order` row for
   jack with `outcome_status='error'` and `error_detail` containing the attestation 403 near that ts;
   jack's last FILL ≈ 11-24; karen's last fill recent; shard snapshots still fresh for jack (reads are not
   attestation-gated). NB the latch *reason* says "dead keypair" for ANY 401/403 — the discriminator that it
   is attestation (not a truly dead key) is the 403 TEXT in `error_detail`, plus that the keypair still
   signs (fresh balance snapshots).

2. **`boot_reconcile_mismatch` latch from one of the many restarts since 11-20.**
   The engine restarted ~7x between 11-24 and 11-26 (MACE holiday deploy; security Batch 2/4-reboot/2b/2c-1/
   2c-2/7). Each boot runs boot-reconcile. LESS likely: attestation blocks POSTs only, not the boot portfolio
   GET, and the book is flat, so reconcile should be clean → no latch. PREDICTS: `auto_trigger=boot_reconcile_mismatch`.

3. **Other latch — `consecutive_order_errors` or `count_ceiling`.** PREDICTS those auto_triggers. Unlikely
   (count_ceiling needs ≥25 orders/day; consec-errors needs a non-auth error storm).

4. **Gate reject, not a latch (jack armed but every signal rejected).** e.g. chase gate C, per-order/daily
   cap, exposure, shard-underfunded. PREDICTS: jack rows `armed=true, latched=false`; heartbeats show
   `n_signals>0, placed=0` with skip/reject reasons. (Note the odd `jack mlb fixed_stake_usd=0.01` override —
   but that is one category, can't silence all of jack.)

5. **Funding (gate 6b shard_underfunded).** jack had $318.94 at the wrap → unlikely. PREDICTS low snapshot cash.

6. **No signals.** jack's whales produce zero signals (attachments removed, or feed dead). Unlikely: karen
   trades off the same v2 feed, and jack had 1xx attachments at the wrap. PREDICTS `n_signals=0` everywhere +
   reduced attachments.

7. **Engine not driving jack's categories** (`cats` fixed at boot; a category attached after the last boot is
   not driven). PREDICTS jack categories absent from the cycle log / no heartbeats. Possible as a *partial*
   contributor for a newly-attached category, not a whole-account stop.

8. **Global disarm** — EXCLUDED a priori by karen trading.

Expectation: #1 by a wide margin. The box queries below test each.

---

## Evidence (filled after the box runner)

_pending board authorization of the read-only runner._
