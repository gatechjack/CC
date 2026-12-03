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
                                     legacy_db_path: str | None = None, pm_db_path: str | None = None,
                                     log=None) -> None:
    """Hourly: read every account's attestation expiry via its own client, persist it, then evaluate the
    silent-account conditions and fire Telegram on STATE TRANSITIONS (the first cycle sends the one-time
    deploy-confirmation summary). Per-account fail-soft (a bad account is logged + persisted UNKNOWN; the loop
    never dies on one account, and a Telegram failure never blocks it). Mirrors
    shard_snapshot_task.scheduled_shard_snapshot_loop. `brokers_by_account` is {account_id -> KalshiLiveBroker};
    the client is broker._client() (same object the shard snapshot + order POSTs use)."""
    import asyncio
    first = True
    while True:
        for account_id, broker in list(brokers_by_account.items()):
            try:
                await snapshot_once(account_id, broker._client(), legacy_db_path=legacy_db_path, log=log)
            except Exception as e:  # noqa: BLE001 -- fail-soft: skip THIS account this cycle, persist nothing worse
                if log is not None:
                    log.warning("pm_attestation: cycle for %s failed (skip; display AGE will show it): %s",
                                account_id, repr(e)[:160])
        # ── evaluate conditions + alert (fail-soft; never blocks the next read) ──
        try:
            now = int(_now())
            ids = list(brokers_by_account.keys())
            attest = read_attestation_display(ids, now_ts=now, legacy_db_path=legacy_db_path)
            armsum, global_armed = read_arm_summary(ids, now_ts=now, legacy_db_path=legacy_db_path)
            states = {}
            for aid in ids:
                s = armsum.get(aid, {})
                conds, muted = account_conditions(
                    attest.get(aid), global_armed=global_armed, armed_count=int(s.get("armed", 0)),
                    latched_count=int(s.get("latched", 0)), total_subs=int(s.get("total", 0)),
                    latch_triggers=s.get("triggers"), latch_age_sec=s.get("latch_age_sec"),
                    any_signals=_engine_any_signals(pm_db_path, aid),
                    last_entry_ts=_engine_last_entry_ts(pm_db_path, aid), now_ts=now)
                states[aid] = {"conds": conds, "muted": muted, "attest": attest.get(aid),
                               "latch_triggers": s.get("triggers")}
            await evaluate_and_alert(states, now_ts=now, log=log, announce=first)
        except Exception as e:  # noqa: BLE001 -- alerting must never break the monitor
            if log is not None:
                log.warning("pm_attestation: alert-eval failed (non-fatal): %s", repr(e)[:160])
        first = False
        await asyncio.sleep(interval_sec)


def _now() -> float:
    import time as _t
    return _t.time()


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


# ══════════════════════════ TELEGRAM ALERTS (engine-side only; fires on STATE CHANGES) ══════════════════════
# Reuses the engine's existing Board channel (comms/telegram_bot.py TelegramChannel.push) wired at boot the SAME
# way exec_alert does (exec_alert.set_exec_alert_sender(channel.push), main.py). pm_web NEVER sends -- it only
# reads the agent_state snapshot + renders the banner. No new bot/token/chat. No key/token/chat-id in any text.
#
# TRANSITION-ONLY: an alert fires when a condition ENTERS, a recovery when it CLEARS, and at most ONE reminder per
# condition per 24h while it persists. Accounts that read 'known_offline' (fully latched, old -- marc/trey) are
# MUTED (no per-condition alerts) and appear only in the once-per-24h summary, so a NEW break on jack/karen is loud.
# Fail-soft: a send is bounded by TG_SEND_TIMEOUT_SEC and any failure logs a rate-limited WARNING; it can NEVER
# block or slow the monitor loop (and the monitor is itself off the trading path).

_NOTIFIER = None                       # async callable (text:str) -> bool  (== TelegramChannel.push), or None
TG_SEND_TIMEOUT_SEC = 10.0
REMINDER_SEC = 24 * 3600               # at most one repeat per condition per 24h while it persists
SUMMARY_SEC = 24 * 3600                # the daily summary cadence (also the startup deploy-confirmation)

_PREV_CONDS: dict = {}                 # account_id -> set(condition_key)  (previous cycle, for transitions)
_COND_LAST_ALERT: dict = {}            # (account_id, condition_key) -> last-alert epoch (reminder throttle)
_LAST_SUMMARY_TS = [None]             # mutable 1-slot: last daily-summary epoch
_TG_FAIL_LOG = [None]                 # mutable 1-slot: last send-failure WARNING epoch (rate-limit)


def set_notifier(fn) -> None:
    """Wire the reused Board bot's send helper (TelegramChannel.push), once at boot AFTER channel.start(). Signature
    async (text) -> bool. None disables Telegram (the monitor still logs + persists -- alerts are additive)."""
    global _NOTIFIER
    _NOTIFIER = fn


def _et_str(ts) -> str:
    """Unix-sec -> 'YYYY-MM-DD HH:MM ET' (America/New_York, DST-correct). Falls back to UTC if zoneinfo is absent."""
    if ts is None:
        return "unknown"
    import datetime as _dt
    try:
        from zoneinfo import ZoneInfo
        return _dt.datetime.fromtimestamp(int(ts), ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M ET")
    except Exception:  # noqa: BLE001 -- never let a tz lookup break an alert
        return _dt.datetime.utcfromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M UTC")


async def _send(text: str, *, log=None) -> bool:
    """Fire-and-forget Board push, bounded + fail-soft. No-op (returns False) if no notifier is wired. NEVER raises,
    NEVER blocks the loop beyond TG_SEND_TIMEOUT_SEC. A failure logs a rate-limited WARNING (never the text's secrets
    -- there are none by construction)."""
    import asyncio
    if _NOTIFIER is None:
        return False
    try:
        return bool(await asyncio.wait_for(_NOTIFIER(text), timeout=TG_SEND_TIMEOUT_SEC))
    except Exception as e:  # noqa: BLE001 -- Telegram must never break the monitor
        import time as _t
        now = int(_t.time())
        if log is not None and (_TG_FAIL_LOG[0] is None or now - _TG_FAIL_LOG[0] > 300):
            _TG_FAIL_LOG[0] = now
            log.warning("pm_attestation: Telegram send failed (non-fatal, alerts degraded): %s", repr(e)[:160])
        return False


def account_conditions(attest: "AttestDisplay | None", *, global_armed: bool, armed_count: int, latched_count: int,
                       total_subs: int, latch_triggers: str | None, latch_age_sec: int | None,
                       any_signals: bool, last_entry_ts, now_ts: int):
    """Canonical ACTIVE-condition keys for one account + whether it is MUTED (known_offline). Keys:
    'latched', 'attest_expired', 'attest_lt12h', 'attest_unknown6h', 'silent_24h'. Pure; the alert layer diffs this
    set across cycles. Muted = the silent_account_alarm 'known_offline' verdict (fully latched + old latch)."""
    conds = set()
    if latched_count > 0:
        conds.add("latched")
    if attest is not None:
        if attest.status in ("expired", "never_attested"):
            conds.add("attest_expired")
        elif attest.status == "error":                        # < 12h remaining (not yet expired)
            conds.add("attest_lt12h")
        elif attest.status == "unknown" and attest.read_age_sec is not None and attest.read_age_sec > READ_STALE_SEC:
            conds.add("attest_unknown6h")
    if global_armed and armed_count > 0 and any_signals and (
            last_entry_ts is None or (now_ts - int(last_entry_ts)) > 86400):
        conds.add("silent_24h")
    health = silent_account_alarm(
        "x", global_armed=global_armed, armed_count=armed_count, latched_count=latched_count, total_subs=total_subs,
        latch_triggers=latch_triggers, latch_age_sec=latch_age_sec, any_signals=any_signals,
        last_entry_ts=last_entry_ts, attest=attest, now_ts=now_ts)
    return conds, (health.severity == "known_offline")


def _cond_text(account_id: str, cond: str, attest, latch_triggers, now_ts: int) -> str:
    """Human alert line for a condition. Account + condition + expiry (ET) + what to do. No key/token/chat-id."""
    exp = _et_str(attest.expiry_ts) if (attest and attest.expiry_ts) else "unknown"
    hrs = ("%.0fh" % attest.hours_remaining) if (attest and attest.hours_remaining is not None) else "?"
    renew = "Renew the location attestation in the Kalshi UI, then clear the latch + re-arm."
    m = {
        "attest_lt12h": "%s: attestation expires in ~%s (at %s). %s" % (account_id, hrs, exp, renew),
        "attest_expired": "%s: attestation EXPIRED (was %s). %s" % (account_id, exp, renew),
        "attest_unknown6h": "%s: attestation read UNKNOWN for >6h (monitor can't confirm). Check the engine + Kalshi." % account_id,
        "latched": "%s: account LATCHED (%s). %s" % (account_id, latch_triggers or "auto", renew),
        "silent_24h": "%s: armed + signals arriving but 0 orders placed in 24h. Check gates/funding/attestation." % account_id,
    }
    return "[PM] ALARM " + m.get(cond, "%s: %s" % (account_id, cond))


async def evaluate_and_alert(account_states: dict, *, now_ts: int, log=None, announce: bool = False) -> None:
    """Diff each account's ACTIVE conditions vs the previous cycle and fire Telegram on transitions (new -> alert,
    cleared -> recovery, persisting -> one reminder / 24h). MUTED (known_offline) accounts fire NO per-condition
    alerts -- they ride the once-per-24h summary only. `announce=True` (first cycle after boot) always sends the
    deploy-confirmation summary. All sends are fail-soft. `account_states` = {account_id -> dict(conds:set,
    muted:bool, attest:AttestDisplay|None, latch_triggers:str|None)}."""
    # per-condition transitions for the NON-muted accounts
    for aid, st in account_states.items():
        cur = st["conds"]
        prev = _PREV_CONDS.get(aid, set())
        if st["muted"]:
            _PREV_CONDS[aid] = cur                            # track, but never fire individually
            continue
        for c in (cur - prev):                                # newly entered -> ALERT
            if await _send(_cond_text(aid, c, st["attest"], st["latch_triggers"], now_ts), log=log):
                _COND_LAST_ALERT[(aid, c)] = now_ts
        for c in (prev - cur):                                # cleared -> RECOVERY
            await _send("[PM] RECOVERED %s: %s cleared." % (aid, c), log=log)
            _COND_LAST_ALERT.pop((aid, c), None)
        for c in (cur & prev):                                # persisting -> one reminder / 24h
            last = _COND_LAST_ALERT.get((aid, c))
            if last is None or (now_ts - last) > REMINDER_SEC:
                if await _send("[PM] STILL " + _cond_text(aid, c, st["attest"], st["latch_triggers"], now_ts)[11:], log=log):
                    _COND_LAST_ALERT[(aid, c)] = now_ts
        _PREV_CONDS[aid] = cur
    # once-per-24h summary (and the one-time startup/deploy confirmation)
    due = announce or _LAST_SUMMARY_TS[0] is None or (now_ts - _LAST_SUMMARY_TS[0]) > SUMMARY_SEC
    if due:
        parts = []
        for aid in sorted(account_states):
            a = account_states[aid]["attest"]
            if account_states[aid]["muted"]:
                parts.append("%s latched(known)" % aid)
            elif a is not None and a.status == "valid":
                parts.append("%s valid (exp %s)" % (aid, _et_str(a.expiry_ts)))
            elif a is not None:
                parts.append("%s %s" % (aid, a.status))
            else:
                parts.append("%s unmonitored" % aid)
        head = "[PM] attestation monitor live -- " if announce else "[PM] attestation daily summary -- "
        await _send(head + "; ".join(parts), log=log)
        _LAST_SUMMARY_TS[0] = now_ts


# ── engine-side PM-DB reads for the alarm inputs (mode=ro; no write intent) ──────────────────────────────────
def _pm_ro_conn(pm_db_path):
    import os as _os
    from .db import pm_db_path as _pmp
    path = pm_db_path or _pmp()
    return sqlite3.connect("file:%s?mode=ro" % _os.path.abspath(path), uri=True)


def _engine_any_signals(pm_db_path, account_id: str) -> bool:
    try:
        conn = _pm_ro_conn(pm_db_path)
        try:
            r = conn.execute("SELECT 1 FROM pm_driver_heartbeat WHERE account_id=? AND COALESCE(n_signals,0)>0 LIMIT 1",
                             (account_id,)).fetchone()
        finally:
            conn.close()
        return r is not None
    except Exception:  # noqa: BLE001
        return False


def _engine_last_entry_ts(pm_db_path, account_id: str):
    try:
        conn = _pm_ro_conn(pm_db_path)
        try:
            r = conn.execute("SELECT MAX(submitted_ts) FROM pm_subdivision_order WHERE dry_run=0 AND account_id=? "
                             "AND is_exit=0 AND outcome_status='filled'", (account_id,)).fetchone()
        finally:
            conn.close()
        return int(r[0]) if r and r[0] is not None else None
    except Exception:  # noqa: BLE001
        return None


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
