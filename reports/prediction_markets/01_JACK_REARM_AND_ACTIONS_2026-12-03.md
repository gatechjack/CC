# PM — jack re-arm + monitor/alarm build + log rotation + vault (actions) — 2026-12-03

Follow-on to `00_JACK_NOTRADING_DIAG_2026-12-03.md`. Jack's rulings on the diagnosis:
1. jack: attestation **renewed** in Kalshi UI → clear latches + re-arm all 26 categories as before 11-25. **DONE.**
2. marc & trey: **stay offline** — not touched.
3. Build the attestation-expiry monitor + silent-account alarm. (Part B.)
4. Log rotation for the PM cron logs. (Part C.)
5. File a vault Handoff. (Part D.)

Standing rules honored: no Key Vault access by the agent; no credential material read/printed/written; no sudo
(az is the root channel, not used here); no blocked command reworded; df-guard before any copy; backups kept;
Kalshi bulk public reads only from Jack's local IP (none made); restart/deploy timing is Jack's — Part B is
built + staged only, then STOP for a window; a read-only cross-division reconcile precedes any restart.

---

## PART A — RE-ARM JACK (executed + verified; nothing else changed)

**Pre-check (RO gate) — jack is FLAT.** Journal net-open per (ticker,leg) from filled rows =
**0 open ticker-legs**; entry_contracts 10913.24 == exit_contracts 10913.24, net_all 0.0. `manual_exit_required`
was therefore moot (nothing open to hand-exit). Baseline = 93 arm rows; jack exactly 0 armed / 26 latched
(auth_failure, ts 2026-11-25T03:13:41Z); karen 22 armed; marc/trey 22 latched; global armed. Both accounts
cycling. (Runner `pm_jack_flatcheck_2026_12_03.ps1`; raw in diag1/flatcheck sessions.)

**Prediction (written before arming):** within 1–2 cycles jack's 26 rows flip armed=1/latched=0, only those
change; jack starts placing within caps (chase/floor gates still apply); zero 403s if the renewal took; karen
untouched.

**Re-arm (26 writes via the sanctioned `pm_cli live-arm --clear-latch`, by jack).** `pm_jack_rearm_2026_12_03.ps1`,
executed 2026-12-03 16:09:21–31Z.

| | GLOBAL | jack | karen | marc | trey |
|---|---|---|---|---|---|
| BEFORE | armed | 0 armed / 26 latched | 22 armed | 22 latched | 22 latched |
| AFTER | armed | **26 armed / 0 latched** | 22 armed | 22 latched | 22 latched |

DIFF = exactly 52 lines (the 26 jack rows, each `0\|1 → 1\|0`), nothing else. VERDICT: **OK — exactly jack's 26
re-armed, nothing else changed.** Each `pm_cli` readback confirmed `effective_armed:true, global_armed:true`.

**30-minute watch** (`pm_jack_watch_2026_12_03.ps1`, run 17:15Z — covers ~66 min post-arm). jack stayed
**26 armed / 0 latched, no auth_failure trigger, zero 403/error rows** → attestation renewal **verified working**.

| utc | cat | leg | whale side (signal_outcome) | fill | leg_audit |
|---|---|---|---|---|---|
| 16:09:53 | cfb | yes | Georgia | 2 | na — CLEAN |
| 16:09:53 | cfb | no | Louisiana Tech | 2 | na — CLEAN |
| 16:09:53 | cfb | yes | Jacksonville State | 2 | na — CLEAN |
| 16:09:53 | cfb | yes | Utah | 2 | na — CLEAN |
| 16:09:53 | nba | no | Jazz | 9 | na — CLEAN |
| 16:29:12 | lal | no | No | 10 | ok — CLEAN |

6 entries, **all filled, all leg-audit CLEAN** (0 INVERSION, 0 SOFT) → no wrong competitor/side/strike/series →
**no global disarm fired.** The modest count is the **chase gate (C)** correctly skipping copies priced >2¢ over
the whale entry (nba CLE4 +2.76¢, cfb WAKEMIA +2.68¢, nfl CARMIN +3.36¢). karen unaffected (22 armed, last order
16:54Z). Evidence: `analysis/partA_watch_raw.txt`.

**Part A result: jack is trading again, cleanly. No anomalies, no kill-switch.**

---

## PART B — attestation monitor + silent-account alarm (BUILT + COMMITTED; NOT DEPLOYED)

Commit `6957b2d1` on branch `pm-jack-notrading-diag-2026-12-03` (off prod-live `b1ade21c`, unpushed). 702 insertions,
5 files. Independently reviewed (Sonnet adversarial pass): isolation, no-key-material, boot-safety, rules all OK.

**B1 — attestation monitor** (`trading_corp/prediction_markets/attestation_monitor.py`, new).
Hourly per-account `GET /trade-api/v2/api_keys` via each account's EXISTING authenticated client (reuses the M3
shard-snapshot `_snap_brokers`; no second broker build; the engine holds the keypair — **no Key Vault access**).
Reads ONLY the top-level `api_key_region_expiration_ts` (int Unix-sec; absent = never attested, past = lapsed —
[Kalshi docs](https://docs.kalshi.com/api-reference/api-keys/get-api-keys)). `classify_attestation`: ≥48h valid/green,
[12h,48h) warning/amber, (0,12h) error/red, ≤0 expired/red, absent-but-read-ok never_attested/red, **failed read →
unknown/grey (never "valid")**. Rate-limited WARN(<48h)/ERROR(<12h/expired) logs. **No key material** stored or
logged (only the int + bands). Stored in `agent_state` (actor `pm_live`, key `attest:{account}`) via the same
engine-write (`set_agent_state`, lazy-imported) / pm_web-`mode=ro`-read split `arm.py` uses — **no migration** (the
task-preferred path; next free number would have been 026).

**B2 — silent-account alarm** (`silent_account_alarm`, pure). Flags an account when (a) any sub latched; (b) global
armed AND ≥1 sub armed AND signals arriving AND 0 orders placed in 24h (the jack shape); (c) attestation
expired/never-attested OR an UNKNOWN read older than 6h. A fully-latched account whose latch is >48h old reads
`known_offline` (muted amber) — so marc/trey don't drown out a NEW red on jack/karen. **This would have caught
jack's 11-25 lapse immediately** (rule a on the latch + rule c on the expiry).

**B3 — surface + notification channels.**
- pm_web banner (`pm_shell.html`, gated on `pm_health`; shows on the accounts overview + account page): per-account
  attestation expiry ("expires in 31h" / EXPIRED / UNKNOWN / unmonitored), armed/latched counts, hours-since-last-
  order, R/A/G band, monitor-staleness. Built in Python (`_pm_health_banner` in `app.py`); pm_web stays credential-free.
- **Existing notification channels (reported, NOT extended — Jack decides):** the ONLY outbound push in all of
  Trading Corp is **Telegram**, and it lives in the ENGINE process: `trading_corp/comms/telegram_bot.py`
  `TelegramChannel.push()` (the canonical Board channel) + `comms/exec_alert.py`. **pm_web cannot reach it** (separate
  process, no engine imports, requires a polling loop). `card_assets/card_sender.py` is a standalone raw-HTTP Telegram
  sender but calls `load_secrets()` (Key Vault) — off-limits to pm_web. **No email/SMTP/SMS/Slack/PagerDuty anywhere.**
  Two clean options for phone/email alerting (Jack's call, not built): **(a)** the ENGINE (which already holds the
  Telegram channel) emits a Board push when the monitor logs ERROR/expired — a few lines in the loop, reuses the
  existing channel; **(b)** keep pm_web as the pure display (banner only) and rely on a human glance. The banner ships
  either way; a push is a separate opt-in.

**B4 — tests** (`tests/prediction_markets/test_attestation_monitor.py`, 15 cases): classify thresholds
(49h/47h/11h/expired/never/failed-read + boundaries), read extracts ONLY the expiry (no key material), snapshot_once
failed-read=UNKNOWN + no-secrets, rate-limit, mode=ro display (fresh/stale-monitor/unmonitored), arm summary, the
silent-account rules a/b/c + known_offline + global-off-suppresses-b, and an AST import-surface guard (module pulls
no engine/broker/fastapi at top level). **Not run locally** (this PC has no Python interpreter + `run_capped`'s
`procgov` cap is absent → running the suite unwrapped is the crash-#9 risk). Authoritative run is box-scratch at
deploy (B5).

**B5 — DEPLOY PLAN (staged, NOT run; reserved for Jack's window).**
1. **Pick the window** — a restart bounces ALL divisions (~3.5 min boot); main US equity market closed per Jack's
   standing ruling. Jack sets it.
2. **Pre-flight (RO):** box drift-gate `box == prod-live b1ade21c` for the 3 edited files (main.py, app.py,
   pm_shell.html) via CR-stripped sha256; **cross-division read-only reconcile** (PM arm/flat + MACE rungs<->RH +
   PMCC/PEAD/bitunix) so the restart is safe; quiet-60s gate.
3. **Stage binary-exact (scp+tar, per the command-paste-rule multi-file/non-ASCII rule):** tar the 4 runtime files
   (`attestation_monitor.py` new, `main.py`, `web/app.py`, `web/templates/pm_shell.html`) + the test file → scp →
   box `/tmp/stage` → verify each staged file's CR-sha256 == TARGET BEFORE touching the tree → backup the 3 edited
   files → `cp` into place → re-verify CR-sha256 == TARGET → `py_compile` the 3 `.py` → **box-scratch pytest
   `-p no:pytest_ethereum`** incl. the new test file, failure-id set == base (zero new) → import-closure
   (`python -c "import trading_corp.main"` + the pm_web no-engine import test). Abort+rollback on ANY mismatch.
4. **Restart (Jack's reserved action):** canonical `restart_tc.ps1` (engine, az-root) + `az ... restart
   prediction-markets-web` (pm_web). Both reserved for Jack to run.
5. **Post-checks:** within the hour the monitor writes `attest:{account}` for all 4 (jack/karen valid; marc/trey
   expired/never); the pm_web banner renders (jack/karen green, marc/trey amber "latched (known)"); **no key material
   in any log** (`journalctl ... | grep -iE 'api_key_id|private|pem'` = 0); 6 divisions up; 0 tracebacks/5min; jack
   still armed + placing. **FF prod-live + deploy_log ledger entry in the SAME session as the deploy.**
6. **Rollback triggers:** any staged-hash mismatch, any new pytest failure, import-closure failure, a boot traceback,
   the monitor logging key material, or the banner 500ing → restore the 3 backed-up files + restart. The monitor is
   additive + fail-soft (its own try/except at boot; never places an order), so the blast radius is the banner +
   the hourly task only.

➡️ **QUESTION FOR JACK: what deploy window for Part B (engine + pm_web restart)?** I'll author + dry-run-verify the
scp+tar graft runner against the live box at that time (hashes computed from the live drift-check).

---

## PART C — PM cron-log rotation (runner staged; authorized)

Inventory (box, 2026-12-03, from diag2): `pm_poll.log` **2.8 GB** / `pm_refresh.log` 327 KB / `pm_adjudicate.log`
20 KB / `pm_rollup.log` 2.1 KB — all under `/home/azureuser/`, written by the 4 PM crons (`>> ~/pm_*.log 2>&1`).
Disk 75% / 16 G free.

Runner `cc\pm_logrotate_setup_2026_12_03.ps1` (validated: ASCII, parses, no backslash-$). **azureuser-level, no
root, no sudo.** It: df-guards (abort if <5 G free) → writes `~/pm_logrotate.conf` (`copytruncate`, `compress`,
`delaycompress`, `rotate 8`, `weekly`, `maxsize 200M`) → installs an idempotent daily azureuser cron (06:10 UTC,
after the 05:50 rollup) → runs the first forced rotation (compresses the 2.8 GB into the rotation set; `copytruncate`
needs no writer restart since the crons re-open with `>>` each run) → reports sizes + df before/after → writes a
probe line to confirm the fresh (truncated) log is writable. Deletes nothing else; keeps all rotations. (Real
confirmation that paper-poll writes cleanly = the next `*/30` run.)

➡️ It is a box WRITE (config + crontab + rotate). One line to run it:
`powershell -ep bypass -f .\pm_logrotate_setup_2026_12_03.ps1`

---

## PART D — vault + jacks-log (done; committed, not pushed)

- **Vault (non-git, Jack's PC):** `00 Meta/Handoffs/handoff-pm-attestation-monitor-2026-12-03.md` +
  `Trading Corp/Divisions/Prediction Markets/Decisions/Decision -- jack re-arm, attestation monitor, marc-trey
  offline 2026-12-03.md`. Both record the rulings + the standing "renew-attestation-BEFORE-clearing-a-latch" rule.
- **jacks-log:** appended the 2026-12-03 entry on branch `pm-docs-jackslog-2026-09-12` @ `70a7c8cb` (committed, NOT
  pushed).

---

## SSH SESSIONS THIS TURN (all logged)
- `pm_jack_flatcheck_2026_12_03.ps1` (RO): 93 arm-row baseline + jack flat-check (net-open per ticker) + liveness.
- `pm_jack_rearm_2026_12_03.ps1` (WRITE, authorized): 26 `pm_cli live-arm --clear-latch` for jack + before/after diff.
- `pm_jack_watch_2026_12_03.ps1` (RO): post-re-arm watch (arm state, orders+leg-audit, 403 check, heartbeats, karen).
- (Staged, NOT run this turn: `pm_logrotate_setup_*.ps1`; `pm_global_disarm_*.ps1` kept ready as the kill switch.)
No Key Vault access; no secret/key read, printed, or written. No engine restart, deploy, push, FF, or tag.

