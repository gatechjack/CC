"""Kalshi location-attestation monitor + silent-account alarm (2026-12-03).

WHY THIS EXISTS: on 2026-11-25 kalshi_jack's location attestation lapsed; his next order POST got a Kalshi
403 ("location attestation ... missing or expired") which auto-latched the whole account. He then placed NOTHING
for 8 days and no surface warned anyone -- arm state said "latched" but nobody was watching it, and the attestation
expiry (`api_key_region_expiration_ts`) had ZERO code refs so there was no early warning. This module closes both
gaps: (B1) an hourly per-account read of the attestation expiry, persisted so pm_web can show "expires in 31h /
EXPIRED / UNKNOWN"; (B2) a silent-account alarm that fires on a latch, an armed-but-not-placing drought, or an
expired/unknown attestation -- the shapes that were invisible on 2026-11-25.

ENGINE writes (it holds each account's keypair, same as shard_snapshot); pm_web READS (credential-free). Storage is
agent_state (actor 'pm_live', key 'attest:{account_id}') -- the SAME legacy-DB store + engine-write / mode=ro-read
split arm.py already uses, so NO migration is needed and pm_web stays engine-free. Attestation is arm-adjacent
(it governs whether an account CAN trade), so it sits naturally beside the arm rows.

ISOLATION (pm_web-safe): top-level imports are stdlib + the sibling `arm` module ONLY (arm is itself stdlib-at-
import). The engine WRITE lazily imports trading_corp.persistence.db.set_agent_state inside the function (mirrors
arm._write), so importing this module for the READ path pulls no engine code. The client READ path imports no
broker -- the caller passes an already-connected client (same as shard_balance).

NO KEY MATERIAL, EVER: the only field read from GET /trade-api/v2/api_keys is the top-level
`api_key_region_expiration_ts` (an int timestamp). api_key_id, names, scopes and any PEM are never read, stored,
logged, or returned. A failed read is UNKNOWN -- never silently "valid".

Kalshi API ref: GET /trade-api/v2/api_keys returns an object whose top-level `api_key_region_expiration_ts` is a
Unix-seconds int = when the account's location attestation expires; a past value = lapsed; ABSENT = never attested.
(https://docs.kalshi.com/api-reference/api-keys/get-api-keys ; https://docs.kalshi.com/changelog)
"""
from __future__ import annotations

import inspect
import json
import os
import sqlite3
import time
from dataclasses import dataclass

from . import arm  # stdlib-at-import; gives resolve_legacy_db_path + PM_LIVE_ACTOR without pulling engine code

PM_LIVE_ACTOR = arm.PM_LIVE_ACTOR          # 'pm_live' -- the same actor the arm rows use
ATTEST_KEY_PREFIX = "attest:"              # agent_state key = 'attest:{account_id}'
API_KEYS_PATH = "/api_keys"                # client auto-prefixes /trade-api/v2 (see shard_balance._BALANCE_PATH)

DEFAULT_INTERVAL_SEC = 3600                # hourly read (B1)
WARN_SEC = 48 * 3600                       # < 48h remaining -> WARNING (amber)
ERR_SEC = 12 * 3600                        # < 12h remaining -> ERROR (red); expired/never-attested also red
LOG_RATELIMIT_SEC = 3600                   # at most one WARN/ERROR log per account per band per hour
READ_STALE_SEC = 6 * 3600                  # a read older than this (or UNKNOWN that long) is itself an alarm (rule c)

# ── the verdict (pure; the one classification used by the monitor AND the display) ───────────────────────────
@dataclass(frozen=True)
class AttestVerdict:
    status: str          # 'valid' | 'warning' | 'error' | 'expired' | 'never_attested' | 'unknown'
    band: str            # 'green' | 'amber' | 'red' | 'grey'
    hours_remaining: float | None   # None when expired/never/unknown
    expiry_ts: int | None
    read_ok: bool

    def to_json(self, *, read_ts: int) -> dict:
        return {"status": self.status, "band": self.band, "hours_remaining": self.hours_remaining,
                "expiry_ts": self.expiry_ts, "read_ok": self.read_ok, "read_ts": int(read_ts)}


def classify_attestation(expiry_ts, read_ok: bool, now_ts: int) -> AttestVerdict:
    """Map (expiry_ts, read_ok) -> verdict. FAIL-SAFE: a failed read (read_ok=False) is UNKNOWN/grey, NEVER
    'valid'. A successful read with NO expiry field (expiry_ts is None) = the account has never attested -> red.
    expiry in the past -> expired (red). < ERR_SEC -> error (red). < WARN_SEC -> warning (amber). else valid (green)."""
    if not read_ok:
        return AttestVerdict("unknown", "grey", None, None, False)
    if expiry_ts is None:
        return AttestVerdict("never_attested", "red", None, None, True)
    exp = int(expiry_ts)
    remaining = exp - int(now_ts)
    if remaining <= 0:
        return AttestVerdict("expired", "red", None, exp, True)
    hrs = remaining / 3600.0
    if remaining < ERR_SEC:
        return AttestVerdict("error", "red", hrs, exp, True)
    if remaining < WARN_SEC:
        return AttestVerdict("warning", "amber", hrs, exp, True)
    return AttestVerdict("valid", "green", hrs, exp, True)


# ── ENGINE READ side (needs an authenticated client; imports no broker -- caller passes the client) ──────────
def read_attestation_ts(client) -> int | None:
    """GET /api_keys with the SAME authenticated client the shard snapshot uses; return the TOP-LEVEL
    `api_key_region_expiration_ts` (int Unix-seconds) or None if the field is absent (never attested). Raises on a
    transport/auth error -> the caller classifies that as UNKNOWN. ONLY this one top-level field is touched; no
    api_key_id / name / scope / key material is read or returned."""
    r = client.get(API_KEYS_PATH)
    if inspect.isawaitable(r):
        r = _sync_await(r)
    exp = (r or {}).get("api_key_region_expiration_ts")
    return int(exp) if exp is not None else None


async def read_attestation_ts_async(client) -> int | None:
    """Async form: await the client.get; same single-field extraction + no-key-material rule as the sync form."""
    r = client.get(API_KEYS_PATH)
    if inspect.isawaitable(r):
        r = await r
    exp = (r or {}).get("api_key_region_expiration_ts")
    return int(exp) if exp is not None else None


# ── ENGINE WRITE side (lazy engine import; writes agent_state, same mechanism as arm._write) ─────────────────
def _write_snapshot(account_id: str, verdict: AttestVerdict, *, read_ts: int, legacy_db_path: str | None = None) -> None:
    """Persist the verdict to agent_state(pm_live, 'attest:{account}'). Lazily imports the engine writer so the
    READ path (pm_web) pulls no engine code. No key material in the stored JSON (verdict carries only ts + bands)."""
    from trading_corp.persistence.db import set_agent_state  # lazy: engine-side only
    set_agent_state(PM_LIVE_ACTOR, ATTEST_KEY_PREFIX + account_id, verdict.to_json(read_ts=read_ts),
                    db_url=arm.resolve_legacy_db_path(legacy_db_path))


# ── rate-limited logging (in-memory; per account+band) ───────────────────────────────────────────────────────
_LAST_LOG: dict = {}   # (account_id, band) -> last-log epoch


def _should_log(account_id: str, band: str, now_ts: int) -> bool:
    k = (account_id, band)
    last = _LAST_LOG.get(k)
    if last is not None and (now_ts - last) < LOG_RATELIMIT_SEC:
        return False
    _LAST_LOG[k] = now_ts
    return True


async def snapshot_once(account_id: str, client, *, now_ts: int | None = None, legacy_db_path: str | None = None,
                        log=None) -> AttestVerdict:
    """One account's attestation read -> classify -> persist -> rate-limited WARN/ERROR log. A failed read is
    persisted as UNKNOWN (never dropped, never 'valid'). Returns the verdict. Never raises on a read failure --
    it is caught and classified."""
    now = int(now_ts if now_ts is not None else time.time())
    try:
        expiry = await read_attestation_ts_async(client)
        v = classify_attestation(expiry, True, now)
    except Exception as e:  # noqa: BLE001 -- a failed read is UNKNOWN, not a crash and not 'valid'
        v = classify_attestation(None, False, now)
        if log is not None and _should_log(account_id, "read_fail", now):
            log.warning("pm_attestation: read FAILED for %s -> UNKNOWN (not 'valid'): %s", account_id, repr(e)[:160])
    _write_snapshot(account_id, v, read_ts=now, legacy_db_path=legacy_db_path)
    if log is not None and v.band in ("amber", "red") and _should_log(account_id, v.band, now):
        hrs = ("%.1fh" % v.hours_remaining) if v.hours_remaining is not None else "n/a"
        msg = "pm_attestation: %s attestation %s (band=%s, remaining=%s) -- renew in the Kalshi UI" % (
            account_id, v.status, v.band, hrs)
        (log.error if v.band == "red" else log.warning)(msg)
    return v


async def scheduled_attestation_loop(brokers_by_account: dict, *, interval_sec: int = DEFAULT_INTERVAL_SEC,
                                     legacy_db_path: str | None = None, log=None) -> None:
    """Hourly: read every account's attestation expiry via its own client and persist it. Per-account fail-soft
    (a bad account is logged + persisted UNKNOWN; the loop never dies on one account). Mirrors
    shard_snapshot_task.scheduled_shard_snapshot_loop. `brokers_by_account` is {account_id -> KalshiLiveBroker};
    the client is broker._client() (same object the shard snapshot + order POSTs use)."""
    import asyncio
    while True:
        for account_id, broker in list(brokers_by_account.items()):
            try:
                await snapshot_once(account_id, broker._client(), legacy_db_path=legacy_db_path, log=log)
            except Exception as e:  # noqa: BLE001 -- fail-soft: skip THIS account this cycle, persist nothing worse
                if log is not None:
                    log.warning("pm_attestation: cycle for %s failed (skip; display AGE will show it): %s",
                                account_id, repr(e)[:160])
        await asyncio.sleep(interval_sec)


# ── pm_web READ side (mode=ro; credential-free; stdlib + arm only) ───────────────────────────────────────────
@dataclass(frozen=True)
class AttestDisplay:
    account_id: str
    status: str           # as stored, or 'unmonitored' when no snapshot row yet
    band: str             # green/amber/red/grey
    hours_remaining: float | None
    expiry_ts: int | None
    read_ts: int | None
    read_age_sec: int | None   # age of the monitor's last READ (not the attestation) -- a stale monitor is itself amber
    monitor_stale: bool        # the read is older than READ_STALE_SEC (or missing) -> the monitor may be down


def _read_attest_rows(account_ids, legacy_db_path):
    """mode=ro read of the attest:{account} rows. Returns {account_id -> parsed dict} ; missing/unreadable -> absent.
    Mirrors arm._read_row_status's mode=ro discipline; never writes, never raises out (fail-safe to empty)."""
    path = arm.resolve_legacy_db_path(legacy_db_path)
    out: dict = {}
    if not os.path.exists(path):
        return out
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True)
        try:
            rows = conn.execute("SELECT key, value_json FROM agent_state WHERE agent=? AND key LIKE 'attest:%'",
                                (PM_LIVE_ACTOR,)).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 -- unreadable -> honest-empty (display shows 'unmonitored'/grey, never 'valid')
        return out
    want = set(account_ids) if account_ids is not None else None
    for k, vj in rows:
        aid = k[len(ATTEST_KEY_PREFIX):]
        if want is not None and aid not in want:
            continue
        try:
            v = json.loads(vj)
        except (TypeError, ValueError):
            continue
        if isinstance(v, dict):
            out[aid] = v
    return out


def read_attestation_display(account_ids, *, now_ts: int | None = None, legacy_db_path: str | None = None) -> dict:
    """pm_web-side: per-account attestation display derived from the persisted snapshot. An account with NO snapshot
    row reads 'unmonitored' (grey) -- NEVER 'valid'. A snapshot whose READ is older than READ_STALE_SEC is flagged
    monitor_stale (the hourly monitor may be down). Read-only; opens trading_corp.db mode=ro; pulls no engine/broker
    code. Returns {account_id -> AttestDisplay}."""
    now = int(now_ts if now_ts is not None else time.time())
    rows = _read_attest_rows(account_ids, legacy_db_path)
    out: dict = {}
    ids = list(account_ids) if account_ids is not None else list(rows.keys())
    for aid in ids:
        v = rows.get(aid)
        if not v:
            out[aid] = AttestDisplay(aid, "unmonitored", "grey", None, None, None, None, True)
            continue
        read_ts = v.get("read_ts")
        read_age = (now - int(read_ts)) if read_ts is not None else None
        monitor_stale = (read_age is None) or (read_age > READ_STALE_SEC) or (read_age < -READ_STALE_SEC)
        status, band = v.get("status", "unknown"), v.get("band", "grey")
        # if the monitor itself is stale, the figure is not trustworthy -> never show a confident green
        if monitor_stale and band == "green":
            band = "amber"
        out[aid] = AttestDisplay(aid, status, band, v.get("hours_remaining"), v.get("expiry_ts"),
                                 int(read_ts) if read_ts is not None else None, read_age, bool(monitor_stale))
    return out


# ── pm_web READ side: per-account arm summary (mode=ro; feeds the silent-account alarm) ─────────────────────
def read_arm_summary(account_ids, *, now_ts: int | None = None, legacy_db_path: str | None = None):
    """mode=ro read of the arm rows -> per-account summary (armed/latched counts, distinct latch triggers, the age
    of the MOST-RECENT latch, and the global master state). Credential-free; mirrors arm's mode=ro discipline.
    latch_age_sec uses the newest latched-row ts so a FRESH re-latch reads 'new' (loud) while an old latch reads
    'known'. Returns ({account_id -> dict}, global_armed:bool)."""
    now = int(now_ts if now_ts is not None else time.time())
    path = arm.resolve_legacy_db_path(legacy_db_path)
    summ: dict = {}
    global_armed = False
    if not os.path.exists(path):
        return summ, False
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True)
        try:
            rows = conn.execute("SELECT key, value_json FROM agent_state WHERE agent=? AND key LIKE 'arm:%'",
                                (PM_LIVE_ACTOR,)).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 -- unreadable -> empty summary (the display shows unavailable, never a false ok)
        return summ, False
    want = set(account_ids) if account_ids is not None else None
    for key, vj in rows:
        try:
            v = json.loads(vj)
        except (TypeError, ValueError):
            continue
        if not isinstance(v, dict):
            continue
        if key == "arm:global":
            global_armed = v.get("armed") is True
            continue
        # key = 'arm:{account_id}:{category}'
        rest = key[len("arm:"):]
        aid = rest.rsplit(":", 1)[0] if ":" in rest else rest
        if want is not None and aid not in want:
            continue
        s = summ.setdefault(aid, {"armed": 0, "latched": 0, "total": 0, "_triggers": set(), "_latch_ts": []})
        s["total"] += 1
        if v.get("armed") is True:
            s["armed"] += 1
        if v.get("latched") is True:
            s["latched"] += 1
            if v.get("auto_trigger"):
                s["_triggers"].add(str(v.get("auto_trigger")))
            ts = v.get("ts")
            if ts:
                try:
                    from datetime import datetime
                    s["_latch_ts"].append(int(datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()))
                except (ValueError, TypeError, OSError):
                    pass
    for aid, s in summ.items():
        s["triggers"] = ",".join(sorted(s.pop("_triggers"))) or None
        lt = s.pop("_latch_ts")
        s["latch_age_sec"] = (now - max(lt)) if lt else None   # newest latch -> fresh re-latch reads 'new'
    return summ, global_armed


# ── B2 silent-account alarm (pure; operates on already-read state -- pm_web calls it at render) ──────────────
@dataclass(frozen=True)
class AccountHealth:
    account_id: str
    severity: str         # 'ok' | 'known_offline' | 'alarm'
    reasons: tuple        # human strings
    band: str             # green / amber / red / grey (for the banner dot)


# an account whose latch is this old is treated as deliberately/known offline (muted), so a FRESH break on a
# normally-live account (jack/karen) stands out as a loud alarm instead of blending in with marc/trey.
KNOWN_OFFLINE_LATCH_AGE_SEC = 48 * 3600


def silent_account_alarm(account_id: str, *, global_armed: bool, armed_count: int, latched_count: int,
                         total_subs: int, latch_triggers: str | None, latch_age_sec: int | None,
                         any_signals: bool, last_entry_ts: int | None, attest: AttestDisplay | None,
                         now_ts: int) -> AccountHealth:
    """Rules (Jack 2026-12-03):
      (a) any sub auth-latched or boot-reconcile-latched -> flag.
      (b) global armed AND >=1 sub armed AND signals arriving AND 0 orders placed for 24h -> flag (the jack shape).
      (c) attestation expired / never-attested, OR an UNKNOWN read older than 6h -> flag.
    An account that is FULLY latched with an OLD latch (>48h) is 'known_offline' (muted amber) so marc/trey do not
    drown out a NEW red on jack/karen. Everything else that flags is a loud 'alarm' (red)."""
    reasons = []
    if latched_count > 0:
        reasons.append("%d/%d sub(s) latched%s" % (latched_count, total_subs,
                                                   (" (%s)" % latch_triggers) if latch_triggers else ""))
    if global_armed and armed_count > 0 and any_signals and (
            last_entry_ts is None or (now_ts - int(last_entry_ts)) > 86400):
        reasons.append("armed + signals arriving but 0 orders placed in 24h")
    if attest is not None:
        if attest.status in ("expired", "never_attested"):
            reasons.append("attestation %s" % attest.status)
        elif attest.status == "unknown" and attest.read_age_sec is not None and attest.read_age_sec > READ_STALE_SEC:
            reasons.append("attestation read UNKNOWN > %dh" % (READ_STALE_SEC // 3600))
        elif attest.status in ("warning", "error"):
            reasons.append("attestation %s (%s)" % (attest.status,
                           ("%.0fh left" % attest.hours_remaining) if attest.hours_remaining is not None else "?"))
    if not reasons:
        return AccountHealth(account_id, "ok", (), "green")
    fully_latched = total_subs > 0 and latched_count >= total_subs
    known = fully_latched and (latch_age_sec is not None and latch_age_sec > KNOWN_OFFLINE_LATCH_AGE_SEC)
    if known:
        return AccountHealth(account_id, "known_offline", tuple(reasons), "amber")
    return AccountHealth(account_id, "alarm", tuple(reasons), "red")


# ── small sync-await shim (only used by the sync read_attestation_ts, which the loop does not call) ──────────
def _sync_await(coro):
    import asyncio
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
    if loop.is_running():
        raise RuntimeError("read_attestation_ts (sync) called inside a running loop; use read_attestation_ts_async")
    return loop.run_until_complete(coro)
