"""2026-12-08 close-order hardening (MACE).

Change 1: close ids unique across rounds / days / restarts ({rung_id}-x{round}.{k}), round
          persisted in extra_json BEFORE the round's first order, + one mace_exit_attempt audit
          row per close attempt.
Change 2: a close refused for BUYING POWER stops that round's ladder, audits
          mace_exit_refused_buying_power, alerts once per rung per session; never books closed.
Change 3: a WINNER round (PT / TIME above floor) that ends unfilled backs off new winner
          rounds for exit_winner_backoff_sec; stops are never backed off.
Each behind its own ExecutionConfig code-default flag; all off == pre-2026-12-08 exactly.

Evidence these replay: 12-04 SPY 676 x2 -x1..-x5 accepted-then-cancelled; 12-07 39 x HTTP 409
"empty response" on the SAME -x1..-x5; RH buying-power refusal text from the entry audits
("You do not have enough overnight buying power to place this order.").
"""
from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timedelta

import pytest

from trading_corp.mace import broker_port as bp
from trading_corp.mace import execution as ex
from trading_corp.mace.domain import EXIT_PT, EXIT_STOP, EXIT_TIME, RUNG_CLOSED, RUNG_CLOSING, RUNG_OPEN
from trading_corp.mace.notify import MaceNotifier
from trading_corp.utils.time import ET, UTC
from tests.test_mace_execution import (
    CFG, RUNG_ID, FakePort, RecChannel, _conn, _exit_quotes, _open_rung, _res,
)

BP_TEXT = ("Robinhood did not accept the debit combo on SPY x2: You do not have enough "
           "overnight buying power to place this order.")
EMPTY_TEXT = "Robinhood did not accept the debit combo on SPY x2: empty response"
LEGACY_IDS = {f"{RUNG_ID}-x{k}" for k in range(1, 6)}


def _cfg(**flags):
    return dataclasses.replace(CFG, execution=dataclasses.replace(CFG.execution, **flags))


CFG_OFF = _cfg(exit_round_ids=False, exit_bp_refusal_stop=False, exit_winner_backoff=False)


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t = self.t + timedelta(**kw)


class DedupPort(FakePort):
    """RH model: a ref_id already seen is refused with no order created (the 12-07 409 ->
    'empty response'); otherwise follow place_script (default: accepted then cancelled)."""

    def __init__(self):
        super().__init__()
        self.seen: set[str] = set()
        self.n = 0

    async def place_condor(self, spec, contracts, net_limit, combo_id, *,
                           direction, time_in_force, fill_timeout_s):
        if combo_id in self.seen:
            self.place_calls.append(type("C", (), {"combo_id": combo_id, "contracts": contracts,
                                                   "net_limit": net_limit})())
            raise bp.MaceOrderRejected(EMPTY_TEXT)
        self.seen.add(combo_id)
        if self.place_script:
            return await super().place_condor(spec, contracts, net_limit, combo_id,
                                              direction=direction, time_in_force=time_in_force,
                                              fill_timeout_s=fill_timeout_s)
        self.place_calls.append(type("C", (), {"combo_id": combo_id, "contracts": contracts,
                                               "net_limit": net_limit})())
        self.n += 1
        oid = f"ORD{self.n}"
        self.status_script[oid] = _res(bp.STATE_CANCELLED, oid)
        return _res(bp.STATE_QUEUED, oid)


def _exe(port, store, chan, audits, *, cfg=None, clock=None):
    clock = clock or Clock(datetime(2026, 12, 7, 15, 0, tzinfo=UTC))
    return ex.MaceExecutor(
        cfg or CFG, port, store, MaceNotifier(channel=chan, enabled=True),
        risk_gate=lambda s, c, d: True, resting_pt=False,
        audit=lambda k, **p: audits.append((k, p)),
        now_utc_fn=clock, now_et_fn=lambda: clock().astimezone(ET),
        poll_interval_s=0.001, poll_timeout_s=0.01)


def _setup(contracts=2):
    conn = _conn()
    store = ex.RungStore(conn)
    rung = _open_rung(store, pt=None)
    conn.execute("UPDATE mace_rung SET contracts=? WHERE rung_id=?", (contracts, RUNG_ID))
    return conn, store, store.get(RUNG_ID)


def _ids(port):
    return [c.combo_id for c in port.place_calls]


def _kinds(audits, kind):
    return [p for k, p in audits if k == kind]


async def _pt_round(exe, store):
    return await exe.close_rung(store.get(RUNG_ID), EXIT_PT, pricing="winner",
                                defer_on_unfilled=True, trigger_mid=0.59)


# ── Change 1: ids ─────────────────────────────────────────────────────────

def test_exit_combo_id_never_equals_a_legacy_id():
    # exhaustive over any plausible round/attempt range: a new suffix always has '.',
    # a legacy suffix is digits only -> disjoint; prefix '{rung_id}-x' preserved.
    new = {ex.exit_combo_id(RUNG_ID, k, r) for r in range(1, 500) for k in range(1, 21)}
    legacy = {ex.exit_combo_id(RUNG_ID, k) for k in range(1, 21)}
    assert len(new) == 499 * 20                     # all distinct
    assert not (new & legacy)
    assert not (new & LEGACY_IDS)
    assert all(i.startswith(f"{RUNG_ID}-x") for i in new)
    assert ex.exit_combo_id(RUNG_ID, 3) == f"{RUNG_ID}-x3"   # legacy form unchanged


@pytest.mark.asyncio
async def test_two_rounds_ten_distinct_ids_none_legacy():
    conn, store, rung = _setup()
    _exit_quotes(port := DedupPort())
    audits, chan = [], RecChannel()
    exe = _exe(port, store, chan, audits, cfg=_cfg(exit_winner_backoff=False))
    o1 = await _pt_round(exe, store)
    o2 = await _pt_round(exe, store)
    ids = _ids(port)
    assert o1.deferred and o2.deferred
    assert len(ids) == 10 and len(set(ids)) == 10
    assert not (set(ids) & LEGACY_IDS)
    assert ids[:5] == [f"{RUNG_ID}-x1.{k}" for k in range(1, 6)]
    assert ids[5:] == [f"{RUNG_ID}-x2.{k}" for k in range(1, 6)]
    assert _kinds(audits, "mace_exit_rejected") == []          # nothing refused as a duplicate


@pytest.mark.asyncio
async def test_one_attempt_retried_reuses_its_id():
    # The broker's in-attempt retry/reconcile (robinhood.py:1611-1672) re-uses the ref_id it was
    # handed; execution hands ONE id per attempt. Prove the id is a pure function of
    # (rung, round, attempt) and that a port which internally retries sees the same id twice.
    assert ex.exit_combo_id(RUNG_ID, 2, 7) == ex.exit_combo_id(RUNG_ID, 2, 7)

    class RetryPort(DedupPort):
        def __init__(self):
            super().__init__()
            self.wire: list[str] = []

        async def place_condor(self, spec, contracts, net_limit, combo_id, **kw):
            self.wire += [combo_id, combo_id]          # submit + the same-id retry
            self.place_calls.append(type("C", (), {"combo_id": combo_id})())
            return _res(bp.STATE_FILLED, "F1")

    conn, store, rung = _setup()
    _exit_quotes(port := RetryPort())
    audits, chan = [], RecChannel()
    out = await _exe(port, store, chan, audits).close_rung(store.get(RUNG_ID), EXIT_STOP)
    assert out.closed
    assert port.wire == [f"{RUNG_ID}-x1.1", f"{RUNG_ID}-x1.1"]


class _Crash(BaseException):
    """Simulates the process dying mid-round (not caught by the ladder's `except Exception`)."""


@pytest.mark.asyncio
async def test_round_counter_survives_restart_mid_round_and_between_rounds():
    conn, store, rung = _setup()
    _exit_quotes(port := DedupPort())
    audits, chan = [], RecChannel()
    cfg = _cfg(exit_winner_backoff=False)

    class CrashOnSecond(DedupPort):
        async def place_condor(self, spec, contracts, net_limit, combo_id, **kw):
            if combo_id.endswith(".2"):
                self.place_calls.append(type("C", (), {"combo_id": combo_id})())
                raise _Crash()
            return await super().place_condor(spec, contracts, net_limit, combo_id, **kw)

    _exit_quotes(crash_port := CrashOnSecond())
    with pytest.raises(_Crash):
        await _pt_round(_exe(crash_port, store, chan, audits, cfg=cfg), store)
    assert json.loads(conn.execute("SELECT extra_json FROM mace_rung").fetchone()[0])["exit_round"] == 1
    # "restart": brand-new store + executor on the same DB
    store2 = ex.RungStore(conn)
    _exit_quotes(port2 := DedupPort())
    port2.seen |= set(_ids(crash_port))
    await _pt_round(_exe(port2, store2, chan, audits, cfg=cfg), store2)
    assert _ids(port2)[0] == f"{RUNG_ID}-x2.1"                  # mid-round restart -> new round
    store3 = ex.RungStore(conn)                                  # restart between rounds
    _exit_quotes(port3 := DedupPort())
    await _pt_round(_exe(port3, store3, chan, audits, cfg=cfg), store3)
    assert _ids(port3)[0] == f"{RUNG_ID}-x3.1"
    assert not ({*_ids(crash_port), *_ids(port2), *_ids(port3)} & LEGACY_IDS)


@pytest.mark.asyncio
async def test_exit_sweep_prefix_matches_new_ids():
    conn, store, rung = _setup()
    port = DedupPort()
    audits, chan = [], RecChannel()
    exe = _exe(port, store, chan, audits)
    port.open_orders_ret = [bp.OpenOrder(order_id="LIVE", state="queued",
                                         ref_id=ex.exit_combo_id(RUNG_ID, 4, 17))]
    w = await exe._working_exit_order(RUNG_ID)
    assert w is not None and w.order_id == "LIVE"


@pytest.mark.asyncio
async def test_replay_1204_then_1207_monday_sends_fresh_ids_and_fills():
    conn, store, rung = _setup()
    _exit_quotes(port := DedupPort())
    audits, chan = [], RecChannel()
    clock = Clock(datetime(2026, 12, 4, 20, 3, tzinfo=UTC))       # Fri 15:03 ET
    exe = _exe(port, store, chan, audits, clock=clock)
    fri = await _pt_round(exe, store)                             # 5 accepted-then-cancelled
    assert fri.deferred and len(_ids(port)) == 5
    clock.t = datetime(2026, 12, 7, 14, 41, tzinfo=UTC)          # Mon 09:41 ET, 1st round
    port.place_script = [_res(bp.STATE_FILLED, "MONFILL")]
    mon = await _pt_round(exe, store)
    assert mon.closed
    assert _ids(port)[5] == f"{RUNG_ID}-x2.1" and _ids(port)[5] not in set(_ids(port)[:5])
    assert _kinds(audits, "mace_exit_rejected") == []             # no 409-equivalent
    assert store.get(RUNG_ID).status == RUNG_CLOSED


@pytest.mark.asyncio
async def test_stop_after_unfilled_pt_round_sends_fresh_ids_and_fills():
    conn, store, rung = _setup()
    _exit_quotes(port := DedupPort())
    audits, chan = [], RecChannel()
    exe = _exe(port, store, chan, audits)
    assert (await _pt_round(exe, store)).deferred
    port.place_script = [_res(bp.STATE_FILLED, "STOPFILL")]
    out = await exe.close_rung(store.get(RUNG_ID), EXIT_STOP)     # within the back-off window
    assert out.closed and out.reason == EXIT_STOP
    assert _ids(port)[-1] == f"{RUNG_ID}-x2.1"
    assert store.get(RUNG_ID).status == RUNG_CLOSED


@pytest.mark.asyncio
async def test_per_attempt_audit_rows_filled_cancelled_refused():
    conn, store, rung = _setup()
    _exit_quotes(port := FakePort())
    audits, chan = [], RecChannel()
    port.place_script = [_res(bp.STATE_QUEUED, "C1"),                # accepted then cancelled
                         bp.MaceOrderRejected(EMPTY_TEXT),            # refused (non-BP)
                         _res(bp.STATE_FILLED, "F3")]                 # filled
    port.status_script = {"C1": _res(bp.STATE_CANCELLED, "C1")}
    out = await _exe(port, store, chan, audits).close_rung(store.get(RUNG_ID), EXIT_STOP)
    assert out.closed
    rows = _kinds(audits, "mace_exit_attempt")
    assert [r["outcome"] for r in rows] == ["cancelled", "refused", "filled"]
    for k, r in enumerate(rows, start=1):
        assert r["ref_id"] == f"{RUNG_ID}-x1.{k}" and r["attempt"] == k and r["round"] == 1
        assert r["quantity"] == 2 and isinstance(r["price"], float)
    assert rows[0]["order_id"] == "C1" and rows[2]["order_id"] == "F3"


def test_longest_open_rung_id_length():
    # The 13 open rungs on 2026-12-08 (box DB). Longest id = longest rung_id + '-x{round}.{k}'.
    open_rungs = [
        "mace-GDX-2027-01-15-69-67-90-92-20261201", "mace-GDX-2027-01-15-70-68-91-93-20261202",
        "mace-IWM-2026-12-31-234-231-277-280-20261120", "mace-IWM-2026-12-31-247-244-281-284-20261123",
        "mace-IWM-2026-12-31-248-245-283-286-20261124", "mace-IWM-2026-12-31-252-249-287-290-20261118",
        "mace-IWM-2027-01-08-254-251-289-292-20261127", "mace-IWM-2027-01-08-258-255-289-292-20261130",
        "mace-SPY-2026-12-31-670-667-753-756-20261124", "mace-SPY-2027-01-08-680-675-765-770-20261127",
        "mace-SPY-2027-01-08-694-689-765-770-20261130", "mace-XLE-2027-01-15-59-57.5-67.5-69-20261201",
        "mace-XLE-2027-01-15-60-57.5-67.5-70-20261202",
    ]
    longest = max(open_rungs, key=len)
    assert len(ex.exit_combo_id(longest, 5, 99)) == len(longest) + 6     # '-x99.5'
    assert len(ex.exit_combo_id(longest, 5, 99)) <= 50


# ── Change 2: buying-power refusal ────────────────────────────────────────

@pytest.mark.asyncio
async def test_bp_refusal_on_winner_stops_ladder_audits_alerts_once_stays_open():
    conn, store, rung = _setup()
    _exit_quotes(port := FakePort())
    audits, chan = [], RecChannel()
    clock = Clock(datetime(2026, 12, 8, 15, 0, tzinfo=UTC))
    exe = _exe(port, store, chan, audits, clock=clock)
    port.place_script = [bp.MaceOrderRejected(BP_TEXT)]
    out = await _pt_round(exe, store)
    assert len(port.place_calls) == 1                              # ladder STOPPED at attempt 1
    assert out.deferred and not out.closed
    assert store.get(RUNG_ID).status == RUNG_OPEN                  # stays open
    bp_rows = _kinds(audits, "mace_exit_refused_buying_power")
    assert len(bp_rows) == 1
    r = bp_rows[0]
    assert r["rung_id"] == RUNG_ID and r["quantity"] == 2 and r["text"] == BP_TEXT
    assert isinstance(r["price"], float) and r["ref_id"] == f"{RUNG_ID}-x1.1"
    alerts = [m for m in chan.msgs if "CLOSE REFUSED" in m]
    assert len(alerts) == 1 and "ONE CONTRACT AT A TIME" in alerts[0] and "URGENT" in alerts[0]
    assert _kinds(audits, "mace_exit_rejected") == []              # not the generic path
    # re-evaluated on a later tick (past the winner back-off): places again (fresh id),
    # refused again -> second audit row, NO second alert the same session.
    clock.advance(minutes=31)
    port.place_script = [bp.MaceOrderRejected(BP_TEXT)]
    out2 = await _pt_round(exe, store)
    assert out2.deferred and _ids(port)[-1] == f"{RUNG_ID}-x2.1"
    assert len(_kinds(audits, "mace_exit_refused_buying_power")) == 2
    assert len([m for m in chan.msgs if "CLOSE REFUSED" in m]) == 1
    # a NEW session re-alerts once
    clock.t = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
    port.place_script = [bp.MaceOrderRejected(BP_TEXT)]
    await _pt_round(exe, store)
    assert len([m for m in chan.msgs if "CLOSE REFUSED" in m]) == 2


@pytest.mark.asyncio
async def test_bp_alert_once_survives_restart_same_session():
    conn, store, rung = _setup()
    _exit_quotes(port := FakePort())
    audits, chan = [], RecChannel()
    port.place_script = [bp.MaceOrderRejected(BP_TEXT)]
    await _exe(port, store, chan, audits).close_rung(store.get(RUNG_ID), EXIT_STOP)
    store2 = ex.RungStore(conn)                                     # restart
    _exit_quotes(port2 := FakePort())
    port2.place_script = [bp.MaceOrderRejected(BP_TEXT)]
    await _exe(port2, store2, chan, audits).close_rung(store2.get(RUNG_ID), EXIT_STOP)
    assert len([m for m in chan.msgs if "CLOSE REFUSED" in m]) == 1


@pytest.mark.asyncio
async def test_bp_refusal_on_stop_not_closed_not_silently_deferred():
    conn, store, rung = _setup()
    _exit_quotes(port := FakePort())
    audits, chan = [], RecChannel()
    exe = _exe(port, store, chan, audits)
    port.place_script = [bp.MaceOrderRejected(BP_TEXT)]
    out = await exe.close_rung(store.get(RUNG_ID), EXIT_STOP)
    r = store.get(RUNG_ID)
    assert not out.closed and not out.deferred and out.exhausted
    assert r.status == RUNG_CLOSING                                 # committed; manager re-drives
    assert r.exit_reason == EXIT_STOP and r.realized_pnl is None and r.exit_ts is None
    assert len(port.place_calls) == 1
    assert any("CLOSE REFUSED" in m and "URGENT" in m for m in chan.msgs)
    assert _kinds(audits, "mace_exit_deferred") == []
    assert "exit_backoff_until" not in (store.get(RUNG_ID).extra or {})   # stops never back off
    # next tick: _drive_closing (manager.py:826) calls close_rung(rung, reason) again ->
    # fresh round id, can fill.
    port.place_script = [_res(bp.STATE_FILLED, "F")]
    out2 = await exe.close_rung(store.get(RUNG_ID), EXIT_STOP)
    assert out2.closed and _ids(port)[-1] == f"{RUNG_ID}-x2.1"


@pytest.mark.asyncio
async def test_non_bp_refusal_behaves_as_before():
    conn, store, rung = _setup()
    _exit_quotes(port := FakePort())
    audits, chan = [], RecChannel()
    port.place_script = [bp.MaceOrderRejected(EMPTY_TEXT) for _ in range(5)]
    out = await _exe(port, store, chan, audits).close_rung(store.get(RUNG_ID), EXIT_STOP)
    assert len(port.place_calls) == 5                               # ladder continues
    assert len(_kinds(audits, "mace_exit_rejected")) == 5
    assert _kinds(audits, "mace_exit_refused_buying_power") == []
    assert out.exhausted and store.get(RUNG_ID).status == RUNG_CLOSING
    assert not any("CLOSE REFUSED" in m for m in chan.msgs)
    assert any("EXIT UNFILLED" in m for m in chan.msgs)             # the existing exhaustion alert


# ── Change 3: winner back-off ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_unfilled_pt_round_not_retried_for_30_min_stop_immediate():
    conn, store, rung = _setup()
    _exit_quotes(port := DedupPort())
    audits, chan = [], RecChannel()
    clock = Clock(datetime(2026, 12, 9, 15, 0, tzinfo=UTC))
    exe = _exe(port, store, chan, audits, clock=clock)
    assert (await _pt_round(exe, store)).deferred
    n = len(port.place_calls)
    for mins in (5, 10, 29):                                          # within 30 min: skipped
        clock.t = datetime(2026, 12, 9, 15, 0, tzinfo=UTC) + timedelta(minutes=mins)
        o = await _pt_round(exe, store)
        assert o.deferred and len(port.place_calls) == n
    assert len(_kinds(audits, "mace_exit_backoff")) == 3
    # TIME above the floor is a winner too -> also backed off
    o = await exe.close_rung(store.get(RUNG_ID), EXIT_TIME, pricing="winner",
                             defer_on_unfilled=True, trigger_mid=0.6)
    assert o.deferred and len(port.place_calls) == n
    # a STOP inside the window is sent immediately
    port.place_script = [_res(bp.STATE_FILLED, "SF")]
    o = await exe.close_rung(store.get(RUNG_ID), EXIT_STOP)
    assert o.closed and len(port.place_calls) == n + 1


@pytest.mark.asyncio
async def test_backoff_expires_and_forced_time_floor_never_backed_off():
    conn, store, rung = _setup()
    _exit_quotes(port := DedupPort())
    audits, chan = [], RecChannel()
    clock = Clock(datetime(2026, 12, 9, 15, 0, tzinfo=UTC))
    exe = _exe(port, store, chan, audits, clock=clock)
    await _pt_round(exe, store)
    n = len(port.place_calls)
    # DTE-floor forced TIME = marketable, defer False (manager._close_pricing) -> not backed off
    port.place_script = [_res(bp.STATE_QUEUED, "T1")]
    port.status_script["T1"] = _res(bp.STATE_CANCELLED, "T1")
    port.place_script += [_res(bp.STATE_FILLED, "T2")]
    o = await exe.close_rung(store.get(RUNG_ID), EXIT_TIME, pricing="marketable",
                             defer_on_unfilled=False)
    assert o.closed and len(port.place_calls) == n + 2


@pytest.mark.asyncio
async def test_backoff_window_elapsed_places_again():
    conn, store, rung = _setup()
    _exit_quotes(port := DedupPort())
    audits, chan = [], RecChannel()
    clock = Clock(datetime(2026, 12, 9, 15, 0, tzinfo=UTC))
    exe = _exe(port, store, chan, audits, clock=clock)
    await _pt_round(exe, store)
    n = len(port.place_calls)
    clock.advance(minutes=30, seconds=1)
    await _pt_round(exe, store)
    assert len(port.place_calls) == n + 5 and _ids(port)[n] == f"{RUNG_ID}-x2.1"


# ── all flags off == today exactly ────────────────────────────────────────

@pytest.mark.asyncio
async def test_flags_off_reproduces_legacy_exactly():
    conn, store, rung = _setup()
    _exit_quotes(port := DedupPort())
    audits, chan = [], RecChannel()
    exe = _exe(port, store, chan, audits, cfg=CFG_OFF)
    await _pt_round(exe, store)                                       # "Friday": accepted+cancelled
    await _pt_round(exe, store)                                       # "Monday": no back-off
    ids = _ids(port)
    assert ids[:5] == [f"{RUNG_ID}-x{k}" for k in range(1, 6)]
    assert ids[5:] == ids[:5]                                         # legacy re-send (the bug)
    assert len(_kinds(audits, "mace_exit_rejected")) == 5             # the 12-07 409 shape
    assert _kinds(audits, "mace_exit_attempt") == []
    assert _kinds(audits, "mace_exit_backoff") == []
    assert store.get(RUNG_ID).extra is None                           # no new extra_json keys
    # BP refusal with the flag off: ladder continues, no BP audit/alert (legacy)
    _exit_quotes(port2 := FakePort())
    conn2, store2, _ = _setup()
    port2.place_script = [bp.MaceOrderRejected(BP_TEXT) for _ in range(5)]
    a2, c2 = [], RecChannel()
    out = await _exe(port2, store2, c2, a2, cfg=CFG_OFF).close_rung(store2.get(RUNG_ID), EXIT_STOP)
    assert len(port2.place_calls) == 5 and out.exhausted
    assert _kinds(a2, "mace_exit_refused_buying_power") == []
    assert not any("CLOSE REFUSED" in m for m in c2.msgs)
    assert [c.combo_id for c in port2.place_calls] == [f"{RUNG_ID}-x{k}" for k in range(1, 6)]


def test_flags_are_code_defaults_not_yaml():
    x = CFG.execution
    assert x.exit_round_ids is True and x.exit_bp_refusal_stop is True
    assert x.exit_winner_backoff is True and x.exit_winner_backoff_sec == 1800
    from pathlib import Path
    raw = (Path(__file__).resolve().parents[1] / "config" / "mace.yaml").read_text()
    for k in ("exit_round_ids", "exit_bp_refusal_stop", "exit_winner_backoff"):
        assert k not in raw
