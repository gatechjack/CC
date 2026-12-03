# PM — Why isn't kalshi_jack trading? (READ-ONLY diagnosis) — 2026-12-03

Agent: PM code agent. Scope: **READ-ONLY** (sqlite `mode=ro`/`-readonly`, `systemctl show`, `journalctl`,
file reads). Nothing was changed on the box. Code read from worktree
`cc-pm-jack-notrading-diag-2026-12-03-wt` @ `origin/prod-live b1ade21c`. Box == prod-live per the security
workstream's 11-27 drift check (I did not independently md5-sweep this session). Raw box output:
`analysis/diag1_raw.txt`, `analysis/diag2_raw.txt`.

Symptom (Jack, 2026-12-03): kalshi_jack not trading; kalshi_karen IS trading; kalshi_marc + kalshi_trey
still down (credentials/attestation not refreshed).

---

## 1. VERDICT — kalshi_jack

**jack's Kalshi location attestation lapsed at ~2026-11-25 03:13Z; his next order POST got a 403, which
auto-latched `auth_failure` across ALL 26 of his sub-divisions (account-wide, `manual_exit_required=true`).
A latch clears only by hand, so he has placed no new entries since and will not until the latch is cleared.**

This is **not** a global kill (karen trades → `arm:global` is ARMED), not a gate reject, not funding, not a
feed outage, not a boot-reconcile latch. It is the account-wide auth latch, exactly as `arm.latch_auth_failure`
(`prediction_markets/arm.py:375-382`) is driven from `live_driver.py:1146-1156` on a 401/403.

### Evidence lines

| Fact | Evidence (box, 2026-12-03 15:22–15:40Z) |
|---|---|
| `arm:global` ARMED | `agent_state pm_live arm:global` = `armed:true` (by jack, 2026-11-18T01:20:20Z) → karen can trade |
| jack latched, all cats | per-account tally: **jack 0 armed / 26 latched**, trigger=`auth_failure`; karen **22 armed / 0 latched** |
| jack latch shape | all 26 rows `armed=0 latched=1 auto_trigger=auth_failure manual_exit_required=1`, **ts 2026-11-25T03:13:41Z** |
| latch reason | `order-path auth failure (dead keypair; latching 26 account categ.: atp,boxing,bra,…)` |
| the triggering 403 (durable) | `pm_subdivision_order` jack/nba row, `2026-11-25 03:13:13Z`, status=`error`: `OrderPlacementError('kalshi V2 POST rejected for KXNBASPREAD-26NOV24DALDEN-DEN8 (yes x10): 403: Your location attestation for API trading is missing or expired. Please verify your location…')` |
| lapse window pinned | nba **exit filled 03:06:37Z** (broker_order_id present → attestation valid), nba **entry 403'd 03:13:13Z** → attestation died in that ~6½-min window |
| jack's last real entry | last filled **entry** `2026-11-25 01:15:07Z`; last **entry attempt** `2026-11-25 03:13:13Z`; **zero entries after the latch** (diag2 A4 empty) |
| post-latch "fills" explained | the 11-25 03:29–05:39 + 11-27 + 11-28 jack `filled` rows are all `is_exit=1` with **no broker_order_id** = settlement/exit bookings (markets self-resolving), not live POSTs — consistent with the uniform latch ts (no re-arm) |
| signals ARE arriving now | jack per-category heartbeats all evaluated ~15:22Z today with `n_signals>0` (f1 137, bun 159, mex 88, mls 41, nba 27, cfb 28…) and **placed=0 everywhere, errors=0** |
| named gate | nothing places because **Gate 1 (disarm)** blocks every order pre-POST (a pre-submit skip; no order row, no new 403). Secondary chase-gate skips exist (cfb 3, nba 2, lal 1, nfl 1) but are irrelevant while disarmed |
| karen contrast | karen placing daily; last fill **2026-12-03 13:56:24Z**; cycle logs show `placed:1`/`placed:3` |
| keypair is fine | jack shard snapshot fresh 15:21:43Z, `$326.36`, `has_breakdown=1` → the RSA signing path works; this is attestation, not a dead key |
| engine healthy | trading-corp PID 33075, NRestarts=0, booted 2026-11-26 21:34:32Z (Batch 7 restart); task-heartbeat for all 4 accounts current (~15:22Z) |

**Why it latched then and not on 11-24:** the 11-17 session projected jack's expiry at 2026-11-24 12:56Z, but
the box shows he traded through 11-24 and into 11-25 01:15Z and still placed a reduce-only exit at 03:06:37Z —
so his attestation was renewed/extended past the projection and actually lapsed ~03:13Z on 11-25 (see §5).

**Restarts since the 11-20 wrap did NOT cause this.** The engine bounced ~7× 11-24→11-26 (MACE holiday deploy;
security Batch 2 / Batch 4 reboot / 2b / 2c-1 / 2c-2 / 2c-2 Batch 7). None latched jack: boot-reconcile does
GET-only portfolio reads (attestation-independent) on a flat book, and **no jack row carries
`boot_reconcile_mismatch`** — all 26 are `auth_failure` from the single 03:13:41Z event. Latches persist across
restart (`agent_state` is durable), so each reboot came up with jack already disarmed.

---

## 2. FIX OPTIONS for jack (Jack decides; nothing run)

jack's keypair already loads and signs (fresh snapshots). Renewing attestation is a **Kalshi-UI action on the
existing key — no Key Vault change, no engine restart** (`utils/secrets.py` loads boot-only + frozen; attestation
has zero code refs). Re-arm takes effect **live** (arm is re-read per order, `live_driver.py:1134`).

| Option | What Jack does / approves | Commands an agent would run (NOT run) | Restart? | Risk |
|---|---|---|---|---|
| **A — renew + re-arm (full recovery)** | 1) Jack renews jack's location attestation at kalshi.com → Account & Security → API Keys. 2) Board picks jack's category list. 3) authorize the re-arm runner. | one per chosen category: `pm_cli.py live-arm --account kalshi_jack --category <cat> --by jack --clear-latch` | **No** | Re-arming re-enables live copying immediately; jack copies the whale backlog within caps. **Must renew attestation FIRST** or the first POST 403s and re-latches. Division is a known net-loser — re-arming resumes fee drag. |
| **B — renew, re-arm a subset** | same as A but Board arms only a chosen few (e.g. the ones with live whales / positive watch, drop the zero-whale legacy cats bra/fed/nhl/sea/soccer/tennis/ucl/uel) | `live-arm … --clear-latch` for the chosen subset only | No | Lower exposure; same "renew first" ordering rule. Arm has **no history** — Jack must state the set (the pre-latch set was all 26, several zero-whale/legacy). |
| **C — leave latched (status quo)** | nothing | nothing | No | jack stays flat, zero new entries, zero fees. Zero downside beyond "not trading." Safe default until Jack wants him back. |

Ordering rule (hard): **attestation renewal must precede the latch-clear/re-arm**, else the first order 403s and
re-latches the whole account (this is the exact failure that just happened). The re-arm commands are a Board
decision; per the sanctioned channel I would present a single reviewed `.ps1` and run it only after your
authorization phrase.

**Before re-arming, confirm jack is flat.** `manual_exit_required=true` flags open positions for manual exit
(a dead-auth account can't place its own exits). jack's last 4 days of activity are **exclusively
settlement/exit bookings** (sports markets self-resolve), so he is almost certainly flat — but I did not compute
`entered − exited` this session. **Recommend a one-line reconcile to confirm zero open before relying on that.**
(Inference, labelled.)

---

## 3. MARC & TREY — what exactly is needed

**Confirmed current state (box):** marc **22 auth_failure-latched** (first ts 2026-10-28T09:01:29Z, last fill
2026-10-28 05:41:33Z), trey **22 auth_failure-latched** (first ts 2026-10-22T09:31:47Z, last fill
2026-10-23 03:34:22Z); both `manual_exit_required=1`. **Their keypairs still sign** — shard snapshots fresh
15:21:44Z (marc $44.29, trey $53.53, `has_breakdown=1`), and the 11-26 Batch 2c-2 deploy verified "all 4 Kalshi
accounts, 0 auth/signature errors." So this is the **same attestation-lapse class as jack, not dead key material.**

### From code (no secrets read)

- **Key Vault secret names** (pattern `KALSHI-<ACCOUNT>-API-KEY-ID` / `KALSHI-<ACCOUNT>-PRIVATE-KEY-PEM`,
  `utils/secrets.py:54-65,325-331,361`):
  - marc → `KALSHI-MARC-API-KEY-ID` + `KALSHI-MARC-PRIVATE-KEY-PEM`
  - trey → `KALSHI-TREY-API-KEY-ID` + `KALSHI-TREY-PRIVATE-KEY-PEM`
- **Load timing:** boot only. `load_secrets()` runs once (`main.py:256`), builds a **frozen** `Secrets`
  dataclass, broker `connect()` materializes the PEM once and holds the client for process life
  (`brokers/kalshi.py:116-145`). No lru_cache, no per-cycle refetch, no reload path.
- **Restart rule:** rotating a key + updating the KV secret value → **engine restart required** (boot-only load).
  Renewing **attestation** → the key is unchanged → **no KV change, no restart** (attestation is a Kalshi-side
  attribute; zero code refs anywhere).
- **Reads vs POSTs:** shard-balance snapshots use the *same signed client* as order POSTs
  (`shard_balance.py:131-140`, `shard_snapshot_task.py:63-69`) → a fresh snapshot proves the keypair signs,
  independent of attestation.

### Jack's checklist — two branches; the box says it's branch (a)

**(a) If marc/trey only need ATTESTATION renewed** (matches all evidence — keys sign, same auth_failure latch):
1. Jack renews the location attestation for **marc** and **trey** at kalshi.com → Account & Security → API Keys
   (per key). Record each `api_key_region_expiration_ts`.
2. **No Key Vault change. No engine restart.**
3. *Then* Board picks each account's category list → authorize a re-arm runner →
   `pm_cli.py live-arm --account kalshi_marc --category <cat> --by jack --clear-latch` (and `kalshi_trey`),
   one per category. Takes effect live.

**(b) If Jack is actually ROTATING their keys** (the phrase "credentials/token not refreshed" could mean new
keypairs):
1. Jack generates new API keys for marc/trey in the Kalshi UI **and** completes location attestation on each.
2. Jack updates the four Key Vault secrets (`KALSHI-MARC-API-KEY-ID`, `KALSHI-MARC-PRIVATE-KEY-PEM`,
   `KALSHI-TREY-API-KEY-ID`, `KALSHI-TREY-PRIVATE-KEY-PEM`) — **his hands, never the agent's.**
3. **Engine restart required** (secrets load boot-only) — timing is Jack's call; a restart bounces ALL divisions
   (~3.5 min). Canonical `restart_tc.ps1`.
4. Then latch-clear + re-arm as in (a.3).

**Which branch?** The box evidence (both keypairs sign *right now*) means the *current* keys are valid, so **(a)
is sufficient** unless Jack intends to rotate. Please confirm which "refresh" you mean — that decides whether a
restart is in play.

---

## 4. DIVISION HEALTH (read-only, brief)

| Check | Result | Verdict |
|---|---|---|
| Engine up | trading-corp PID 33075, active, NRestarts=0, boot 2026-11-26 21:34:32Z | OK |
| pm_web up | prediction-markets-web PID 33118, active, boot 2026-11-26 21:34:45Z | OK |
| PM DB schema | `prediction_markets.db` schema_version **25** | OK |
| Polymarket v2 feed | 0 "has been retired" lines, 0 HTTP-410 in 3d (the diag1 "1521" was `,410` ms-timestamp noise); continuous successful `/v2/positions` 200s; karen placing off it | **Healthy (v2)** |
| Cron paper-poll (*/30) | ~81 firings in the retained window (~49/day; journal retains from 12-01 23:18Z) | OK |
| Cron refresh (05:00Z) | 2 firings (12-02, 12-03) | OK |
| Cron adjudicate (05:40Z) | 2 firings | OK |
| Cron rollup (05:50Z) | 2 firings; `pm_rollup.log` last line `{"rolled_pairs": 271}`, 0 errors | OK |
| Engine `-p err` (3d) | **No entries** | Clean |
| Tracebacks (3d) | 15 from `trading_corp.main` + 18 from `polymarket_data_api_client` (known-benign 429-retry class); **none from the PM order/execution path** | No new PM fault |
| Disk `/` | 47G/62G = **75%**, 16G free | OK |
| Memory | MemAvailable **3.83 GB** / 8.13 GB | OK |
| **`pm_poll.log` size** | **2.8 GB**, unrotated append since 2026-08-27 (`>> pm_poll.log`) | **FLAG — housekeeping** |

**Health flag:** `pm_poll.log` is 2.8 GB and never rotated. Its 257k "error"-substring grep count is **not
confirmed errors** (the pattern also matches benign JSON fields like `"errors": 0`) — but the raw size is a real,
growing disk item, adjacent to the open engine-log-volume handoff (`handoff-pm-log-volume-2026-11-24`, which
covers the journal, not these cron logs). Recommend (separate, Jack's call): a precise `tail`/grep to confirm
paper-poll isn't actually erroring, then `logrotate`/truncate. Not touched (read-only).

---

## 5. Contradictions vs the second brain / jacks-log

1. **jack's attestation lapse date.** jacks-log 11-20 wrap + the 11-17 reading implied jack's expiry was
   2026-11-24 12:56Z. The box shows jack traded fine through 11-24 and placed a filled exit at 2026-11-25
   03:06:37Z, lapsing ~03:13Z on 11-25 — ~15 h later than projected. Attestation was evidently renewed/extended
   after 11-17, or the projection was approximate. The box time governs.
2. **marc/trey "credentials not refreshed" vs the evidence.** The symptom framing reads as dead keys/tokens,
   but the box shows both keypairs **sign fine** and are `auth_failure`-latched like jack = **attestation lapse,
   not dead key material.** Attestation renewal ≠ key rotation (the former needs no KV change and no restart).
   Flagged for Jack's confirmation (§3).
3. **"some marc/trey categories never armed"** (jacks-log open item 2). Box shows each has exactly **22 latched**
   categories (all from one account-wide auth_failure event) and 27 active attachments. Not provable either way —
   `arm.py` keeps no history (the known Defect-2 gap). No contradiction, just the known blind spot.
4. **diag1 grep over-counts** (403=6967 / 401=6689 / 410=1521 / latch=45 / disarm=45): artifacts of matching the
   millisecond field (`,403`/`,401`/`,410`) and JSON keys (`n_disarm_blocked`, `ceiling_latched`). diag2's precise
   greps gave the true picture (0 real 410s, 0 new attestation/auth/OrderPlacementError in the retained window).
   Noted for transparency; the durable DB rows (arm + error_detail) are the load-bearing evidence, not the greps.

---

## 6. SSH sessions (both read-only, via ssh STDIN to azureuser@trading.jacksumner.com; nothing written)

**Session 1 — `pm_jack_diag_2026_12_03.ps1` (15:22–15:32Z).** Read: `data/*.db` listing + PM schema_version;
`systemctl show` trading-corp (PID/NRestarts/boot/ExecStart) + prediction-markets-web; `agent_state pm_live`
arm rows (global, per-account tally, jack full 26, marc/trey confirm); `pm_subdivision_order` (per-account
activity + last fill, 20-day cliff, jack last 15 incl. error_detail, 30-day error rows); `pm_driver_task_heartbeat`
+ `pm_driver_heartbeat` (jack + karen); `pm_shard_balance_snapshot` latest per account; `pm_subdivision_attachment`
(+ events since 11-20); `journalctl -u trading-corp` greps (auth/attestation/latch/boot-reconcile counts+lines,
retention window, jack cycle, boot-reconcile); health (410, cron firings, `-p err`, Traceback count, `df`,
`/proc/meminfo`).

**Session 2 — `pm_jack_diag2_2026_12_03.ps1` (15:38–15:40Z).** Read: `pm_subdivision_order` jack entry/exit
classification since 11-25 + daily entry/exit 25d + last entry; precise `journalctl` 410 + traceback-logger
identification; `tail`/`stat`/`grep -c` on the 4 `pm_*.log` cron logs.

Nothing was armed, cleared, re-armed, attached, written, restarted, deployed, pushed, or FF'd. No Key Vault
access; no secret/token read, printed, or written.
