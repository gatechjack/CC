"""2026-12-08 overnight buying-power FLOOR for MACE entries (Jack's ruling).

MACE keeps >= $500 of real (1x overnight) buying power: an entry is allowed only if
    overnight_now - consumed_by_entries_placed_this_round - this_entry >= floor.
Consumption = max_risk_usd at the LOWEST credit the entry ladder can accept
(credit_floor_pct_of_width x width) -- Robinhood takes width x 100 x c collateral and credits
the premium, i.e. max risk at the fill credit, and the fill can never be below that floor.
Flags are code defaults (SizingConfig.entry_bp_floor_enabled / entry_bp_floor_usd);
False == pre-floor behaviour exactly. Entries only -- no close path reads the floor.
"""
from __future__ import annotations

import dataclasses
import hashlib
import inspect
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from trading_corp.mace import execution as ex
from trading_corp.mace import manager as mgr_mod
from trading_corp.mace import strategy as st
from trading_corp.mace.config import load_mace_config
from trading_corp.mace.domain import (
    EXIT_PT, EXIT_STOP, EXIT_TIME, IVR_OK, OptionQuote, RungState,
    SKIP_BP_FLOOR, SKIP_NO_EQUITY_SNAPSHOT,
)
from trading_corp.mace.ivr_provider import IvrReading
from trading_corp.mace.manager import MaceManager
from trading_corp.mace.notify import MaceNotifier, format_daily_summary
from trading_corp.persistence import db as dbmod

ROOT = Path(__file__).resolve().parents[1]
CFG = load_mace_config(ROOT / "config" / "mace.yaml",
                       exdiv_calendar_path=ROOT / "config" / "ex_dividend_calendar.yaml")
CFG_OFF = dataclasses.replace(CFG, sizing=dataclasses.replace(
    CFG.sizing, entry_bp_floor_enabled=False))

SESSION = date(2026, 11, 19)
NEXT = date(2026, 11, 20)
EXPIRY = date(2026, 12, 24)

# SPY w3 condor: shorts 585P/615C (0.20d) mid 2.05, wings 582P/618C mid 1.55 -> credit 1.00.
_LEGS = [("put", 582, -0.15, 1.50, 1.60), ("put", 585, -0.20, 2.00, 2.10),
         ("put", 588, -0.25, 2.60, 2.70), ("call", 612, 0.25, 2.60, 2.70),
         ("call", 615, 0.20, 2.00, 2.10), ("call", 618, 0.15, 1.50, 1.60)]
PER = 210.0          # floor-credit consumption per contract: (3 - 0.30*3) * 100


def _chain():
    q = {(EXPIRY, o, float(k)): OptionQuote("SPY", EXPIRY, float(k), o, b, a, delta=d)
         for o, k, d, b, a in _LEGS}
    return st.ChainView("SPY", spot=600.0, expiries=(EXPIRY,), quotes=q)


def _placed(max_risk):
    return RungState(rung_id="placed", symbol="IWM", status="open", expiry=EXPIRY, spec=None,
                     width_dollars=3.0, contracts=1, max_risk_usd=max_risk,
                     entry_iso_week="2026-W47", exit_ts=None, exit_reason=None)


def _ctx(obp, *, placed=None, abp=10_000.0):
    rungs = [_placed(placed)] if placed else []
    return st.EntryContext(
        session_date=SESSION, equity=5_000.0, rungs=rungs, events=[],
        ivr={"SPY": IvrReading("SPY", IVR_OK, 30.0, 0.15, None, 0, "", "test")},
        chains={"SPY": _chain()}, next_session_date=NEXT, available_buying_power=abp,
        eval_start_open_max_risk=0.0 if placed else None, overnight_buying_power=obp)


def _ev(obp, cfg=CFG, **kw):
    return st.evaluate_entry("SPY", cfg, _ctx(obp, **kw))


# ── premises ────────────────────────────────────────────────────────────────

def test_premise_full_size_is_two_and_per_contract_consumption():
    r = _ev(None, cfg=CFG_OFF)
    assert r.entered and r.contracts == 2 and r.spec.width_dollars == 3.0
    assert st.bp_floor_consumption_per_contract(CFG, 3.0) == pytest.approx(PER)
    assert r.max_risk_usd == pytest.approx(400.0)        # mid-based; floor uses 210/contract


def test_flags_are_code_defaults_not_yaml_and_hash_unchanged():
    s = CFG.sizing
    assert s.entry_bp_floor_enabled is True and s.entry_bp_floor_usd == 500.0
    raw = (ROOT / "config" / "mace.yaml").read_bytes()
    assert b"entry_bp_floor" not in raw
    assert hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()[:12] == "158ea99b2a97"


# ── the floor rule ──────────────────────────────────────────────────────────

def test_above_floor_by_more_than_entry_full_size():
    r = _ev(500 + 2 * PER + 100)
    assert r.entered and r.contracts == 2 and r.max_risk_usd == pytest.approx(400.0)
    assert r.bp_floor["sized_down"] is False and r.bp_floor["contracts_allowed"] == 2
    assert r.bp_floor["projected_remaining"] == pytest.approx(600.0)


def test_full_size_breaches_one_does_not_sized_down_to_one():
    # The existing flow DOES size down: size_contracts = min(floor(budget/risk), max_contracts).
    # The floor is one more cap on that same count -> x1, not a skip.
    r = _ev(500 + PER + 100)
    assert r.entered and r.contracts == 1 and r.max_risk_usd == pytest.approx(200.0)
    assert r.bp_floor["sized_down"] is True and r.bp_floor["contracts_full"] == 2
    assert "bp_floor sized x2->x1" in r.detail


def test_one_contract_breaches_skipped_bp_floor_with_numbers():
    r = _ev(500 + PER - 0.01)
    assert not r.entered and r.skip_reason == SKIP_BP_FLOOR
    n = r.bp_floor
    assert n["overnight_buying_power"] == pytest.approx(709.99) and n["floor"] == 500.0
    assert n["consumption"] == pytest.approx(PER) and n["projected_remaining"] == pytest.approx(499.99)
    assert n["contracts_allowed"] == 0 and n["placed_this_round"] == 0.0
    assert "< floor $500.00" in r.detail


def test_exactly_at_floor_allowed_one_cent_below_skipped():
    at = _ev(500 + PER)
    assert at.entered and at.contracts == 1
    assert at.bp_floor["projected_remaining"] == pytest.approx(500.0)
    below = _ev(500 + PER - 0.01)
    assert below.skip_reason == SKIP_BP_FLOOR


def test_second_entry_judged_after_first_in_same_round():
    # 300 already placed this eval (booked max risk) -> judged against overnight - 300.
    ok = _ev(500 + 300 + PER, placed=300.0)
    assert ok.entered and ok.contracts == 1 and ok.bp_floor["placed_this_round"] == 300.0
    no = _ev(500 + 300 + PER - 0.01, placed=300.0)
    assert no.skip_reason == SKIP_BP_FLOOR and no.bp_floor["projected_remaining"] == pytest.approx(499.99)
    # Without the in-round placement the same overnight figure would admit x2.
    assert _ev(500 + 300 + PER).contracts == 2


@pytest.mark.parametrize("obp", [None, 0.0, -5.0])
def test_overnight_missing_or_zero_is_no_basis_skip(obp):
    r = _ev(obp)
    assert not r.entered and r.skip_reason == SKIP_NO_EQUITY_SNAPSHOT
    assert "overnight buying power unavailable" in r.detail


@pytest.mark.parametrize("obp", [None, 0.0, 100.0, 709.99, 810.0, 50_000.0])
def test_flag_off_reproduces_pre_floor_exactly(obp, monkeypatch):
    off = _ev(obp, cfg=CFG_OFF)
    # The pre-floor code path (the legacy suites' fixture) must give the identical result.
    monkeypatch.setattr(st, "bp_floor_enabled", lambda cfg: False)
    legacy = _ev(obp, cfg=CFG)
    assert off == legacy and off.bp_floor is None
    assert off.entered and off.contracts == 2 and off.detail.endswith("x2 credit 1.00")


# ── replays ────────────────────────────────────────────────────────────────

# Tonight (2026-12-08, connector + engine): gross 1821.6194 -> overnight 910.8097.
TONIGHT_OBP = 910.8097


@pytest.mark.parametrize("width,expected", [(3.0, 1), (2.0, 2), (1.0, 2)])
def test_tonight_state_what_tomorrow_round_may_do(width, expected):
    # First entry of the round, max_contracts 2: SPY/IWM (w3) x1, XLE/GDX (w2) x2, FXI/IBIT (w1) x2.
    ctx = _ctx(TONIGHT_OBP)
    fit, nums = st.bp_floor_fit(CFG, ctx, width, 2)
    assert fit == expected
    assert nums["projected_remaining"] >= 500.0


def test_tonight_round_total_room_is_410_81():
    # After any mix of entries, total worst-case consumption is capped at 410.81.
    ctx = _ctx(TONIGHT_OBP)
    assert st.bp_floor_fit(CFG, ctx, 3.0, 2)[1]["projected_remaining"] == pytest.approx(TONIGHT_OBP - 210)
    # SPY x1 (210) leaves 200.81 room -> a w2 x1 (140) fits, a second w2 contract does not.
    ctx2 = dataclasses.replace(ctx, rungs=[_placed(210.0)], eval_start_open_max_risk=0.0)
    assert st.bp_floor_fit(CFG, ctx2, 2.0, 2)[0] == 1
    assert st.bp_floor_fit(CFG, ctx2, 3.0, 2)[0] == 0


# ── manager integration (fake port; no broker) ───────────────────────────────

from tests.test_mace_overflow_dup_entry import _chain as _mchain  # noqa: E402
from tests.test_mace_manager_window import (  # noqa: E402
    _CaptureExecutor, _Clock, _cfg as _mcfg, _t, SESSION as MSESSION,
)

UTC = timezone.utc


class _BPPort:
    def __init__(self, chains, obp=None, *, has_method=True, raises=False):
        self._chains = chains
        self.obp = obp
        self.calls = 0
        self.raises = raises
        if not has_method:
            self.overnight_buying_power = None   # getattr -> None == a port without it

    async def chain(self, sym):
        return self._chains.get(sym) or st.ChainView(sym, None, (), {})

    async def overnight_buying_power(self):
        self.calls += 1
        if self.raises:
            raise RuntimeError("profile read failed")
        return {"overnight_buying_power": self.obp, "overnight_ratio": 0.5}

    async def snapshot(self):
        from trading_corp.mace.broker_port import PortSnapshot
        return PortSnapshot(equity=164.1097, cash=6628.98, available_buying_power=328.2194)


def _store(equity=10_000.0, abp=None):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(dbmod.SCHEMA)
    conn.execute("INSERT INTO mace_equity_snapshot(snap_date,equity,available_buying_power,ts) "
                 "VALUES(?,?,?,?)", ("2026-08-12", equity, abp, "2026-08-12T19:40:00+00:00"))
    return ex.RungStore(conn)


def _manager(cfg, port, execu, store, audits, sent=None):
    class _Chan:
        def push(self, text):
            sent.append(text)
        push_split = push
    return MaceManager(
        cfg, port=port, store=store, executor=execu,
        notifier=MaceNotifier(channel=_Chan() if sent is not None else None,
                              enabled=sent is not None),
        fetch_metrics=lambda syms: [], auto_execute_fn=lambda: True,
        audit=lambda kind, **p: audits.append((kind, p)),
        now_utc_fn=lambda: datetime(2026, 8, 12, 19, 45, tzinfo=UTC),
        now_et_fn=_Clock(_t(15, 46), _t(15, 47), _t(15, 48)))


def _evals(audits):
    return {p["symbol"]: p for k, p in audits if k == "mace_entry_eval"}


def _no_exdiv(d):
    for s in ("XLE", "GDX", "SPY", "GLD"):
        d["symbols"][s]["exdiv_guard"] = False
        d["symbols"][s]["blackout_event_types"] = []


_XLE = lambda: _mchain("XLE", 55, 65, 2, 0.8, 0.5, 60.0)     # noqa: E731  credit 0.60, w2
_GDX = lambda: _mchain("GDX", 65, 85, 2, 0.8, 0.5, 75.0)     # noqa: E731
_SPYm = lambda: _mchain("SPY", 742, 802, 3, 2.0, 1.5, 772.0)  # noqa: E731  credit 1.00, w3
_GLDm = lambda: _mchain("GLD", 244, 256, 3, 2.0, 1.5, 250.0)  # noqa: E731


@pytest.mark.asyncio
async def test_replay_1207_xle_gdx_skipped_bp_floor_before_any_order(tmp_path):
    # 12-07: snapshot gross 328.2194 (overnight 164.1097). XLE + GDX were SENT and RH refused
    # them ("not enough overnight buying power"). With the floor neither reaches the ladder.
    cfg = _mcfg(tmp_path, ["XLE", "GDX"], ["XLE", "GDX"], mutate=_no_exdiv)
    port = _BPPort({"XLE": _XLE(), "GDX": _GDX()}, obp=164.1097)
    execu, audits = _CaptureExecutor(), []
    m = _manager(cfg, port, execu, _store(equity=164.1097, abp=328.2194), audits)
    await m.evaluate_and_enter(MSESSION)
    ev = _evals(audits)
    assert ev["XLE"]["skip_reason"] == SKIP_BP_FLOOR and ev["GDX"]["skip_reason"] == SKIP_BP_FLOOR
    assert ev["XLE"]["bp_floor"]["overnight_buying_power"] == pytest.approx(164.1097)
    assert ev["XLE"]["bp_floor"]["projected_remaining"] < 500.0
    assert execu.calls == []                     # run_entry never called -> RH never asked
    assert port.calls == 1                       # one overnight read per eval
    ob = [p for k, p in audits if k == "mace_overnight_bp"][0]
    assert ob["gross_buying_power"] == pytest.approx(328.2194) and ob["floor"] == 500.0


@pytest.mark.asyncio
async def test_two_entries_second_superseded_after_first_books(tmp_path):
    # GLD (IVR-first? no IVR here -> config order) then SPY; both w3 credit 1.00 -> 210/contract
    # floor consumption, 400 booked for x2. overnight 1020: first x2 (1020-420=600 >= 500); the
    # recheck of the second sees 400 placed -> 1020-400-210 = 410 < 500 -> superseded bp_floor.
    cfg = _mcfg(tmp_path, ["GLD", "SPY"], ["GLD", "SPY"], mutate=_no_exdiv)
    store = _store()
    port = _BPPort({"GLD": _GLDm(), "SPY": _SPYm()}, obp=1020.0)
    execu, audits = _CaptureExecutor(book_into=store), []
    await _manager(cfg, port, execu, store, audits).evaluate_and_enter(MSESSION)
    assert [s for s, _ in execu.calls] == ["GLD"]
    sup = [p for k, p in audits if k == "mace_entry_superseded"]
    assert sup and sup[0]["symbol"] == "SPY" and sup[0]["skip_reason"] == SKIP_BP_FLOOR


@pytest.mark.asyncio
async def test_two_entries_second_sized_down_after_first(tmp_path):
    cfg = _mcfg(tmp_path, ["GLD", "SPY"], ["GLD", "SPY"], mutate=_no_exdiv)
    store = _store()
    port = _BPPort({"GLD": _GLDm(), "SPY": _SPYm()}, obp=1230.0)

    class _Rec(_CaptureExecutor):
        async def run_entry(self, ev, session_date, **kw):
            self.contracts = getattr(self, "contracts", []) + [(ev.symbol, ev.contracts)]
            return await super().run_entry(ev, session_date, **kw)

    execu, audits = _Rec(book_into=store), []
    await _manager(cfg, port, execu, store, audits).evaluate_and_enter(MSESSION)
    assert execu.contracts == [("GLD", 2), ("SPY", 1)]      # 1230-400=830; 830-210=620 >= 500


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["no_method", "raises", "zero"])
async def test_manager_overnight_unavailable_no_entry(tmp_path, kind):
    cfg = _mcfg(tmp_path, ["GLD", "SPY"], ["GLD", "SPY"], mutate=_no_exdiv)
    port = _BPPort({"GLD": _GLDm(), "SPY": _SPYm()}, obp=0.0 if kind == "zero" else 5000.0,
                   has_method=kind != "no_method", raises=kind == "raises")
    execu, audits = _CaptureExecutor(), []
    await _manager(cfg, port, execu, _store(), audits).evaluate_and_enter(MSESSION)
    assert execu.calls == []
    assert {p["skip_reason"] for p in _evals(audits).values()} == {SKIP_NO_EQUITY_SNAPSHOT}
    if kind == "raises":
        assert [p for k, p in audits if k == "mace_overnight_bp_error"]


@pytest.mark.asyncio
async def test_manager_flag_off_never_reads_overnight_and_payloads_unchanged(tmp_path):
    cfg = _mcfg(tmp_path, ["GLD", "SPY"], ["GLD", "SPY"], mutate=_no_exdiv)
    cfg = dataclasses.replace(cfg, sizing=dataclasses.replace(cfg.sizing, entry_bp_floor_enabled=False))
    port = _BPPort({"GLD": _GLDm(), "SPY": _SPYm()}, obp=1.0)   # would block everything if read
    store = _store()
    execu, audits, sent = _CaptureExecutor(book_into=store), [], []
    m = _manager(cfg, port, execu, store, audits, sent)
    await m.evaluate_and_enter(MSESSION)
    await m.snapshot_equity(MSESSION)
    await m.daily_summary(MSESSION)
    assert port.calls == 0 and len(execu.calls) == 2
    snap = [p for k, p in audits if k == "mace_equity_snapshot"][0]
    assert set(snap) == {"snap_date", "equity", "available_buying_power", "deployment_basis"}
    assert not [k for k, p in audits if k == "mace_overnight_bp"]
    assert all("bp_floor" not in p for k, p in audits if k == "mace_entry_eval")
    summ = [p for k, p in audits if k == "mace_daily_summary"][0]
    assert set(summ) == {"session_date", "equity", "open", "day_pnl", "breakers"}
    assert "overnight" not in sent[-1]


@pytest.mark.asyncio
async def test_snapshot_and_summary_carry_overnight_and_floor(tmp_path):
    cfg = _mcfg(tmp_path, ["GLD"], ["GLD"], mutate=_no_exdiv)
    port = _BPPort({"GLD": _GLDm()}, obp=910.8097)
    audits, sent = [], []
    m = _manager(cfg, port, _CaptureExecutor(), _store(), audits, sent)
    await m.snapshot_equity(MSESSION)
    snap = [p for k, p in audits if k == "mace_equity_snapshot"][0]
    assert snap["overnight_buying_power"] == pytest.approx(910.8097)
    assert snap["overnight_ratio"] == 0.5 and snap["bp_floor"] == 500.0
    await m.daily_summary(MSESSION)
    summ = [p for k, p in audits if k == "mace_daily_summary"][0]
    assert summ["overnight_buying_power"] == pytest.approx(910.8097) and summ["bp_floor"] == 500.0
    assert "overnight buying power $910.81 - entry floor $500.00" in sent[-1]


def test_summary_text_unchanged_without_floor_kwargs():
    base = dict(session_date="2026-12-08", equity=910.81, hwm=910.81, open_rungs=[],
                day_pnl=0.0, breaker_states=[], next_blackouts=[])
    assert "overnight" not in format_daily_summary(**base)


# ── exits are never affected ─────────────────────────────────────────────────

from tests.test_mace_execution import (  # noqa: E402
    FakePort, RUNG_ID, _conn, _exit_quotes, _open_rung, _res,
)
from trading_corp.mace import broker_port as bp  # noqa: E402
from trading_corp.utils.time import ET  # noqa: E402


class _NoBPReadPort(FakePort):
    async def overnight_buying_power(self):
        raise AssertionError("a close path read overnight buying power")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,kw", [
    (EXIT_PT, {"pricing": "winner", "defer_on_unfilled": True, "trigger_mid": 0.59}),
    (EXIT_STOP, {}), (EXIT_TIME, {}),            # TIME committed = the forced/DTE-floor close
])
async def test_floor_never_blocks_or_alters_closes(reason, kw):
    # Floor ON with an overnight figure of ZERO available: every close still fills at the same
    # price/quantity it would without the floor, and nothing reads overnight BP.
    conn = _conn()
    store = ex.RungStore(conn)
    _open_rung(store, pt=None)
    port = _NoBPReadPort()
    _exit_quotes(port)
    port.place_script = [_res(bp.STATE_FILLED, "F1")]
    t = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
    exe = ex.MaceExecutor(CFG, port, store, MaceNotifier(channel=None, enabled=False),
                          risk_gate=lambda s, c, d: True, resting_pt=False,
                          audit=lambda k, **p: None, now_utc_fn=lambda: t,
                          now_et_fn=lambda: t.astimezone(ET),
                          poll_interval_s=0.001, poll_timeout_s=0.01)
    out = await exe.close_rung(store.get(RUNG_ID), reason, **kw)
    assert out.closed and port.place_calls[0].contracts == 1


def test_no_close_path_references_the_floor():
    names = ("bp_floor", "overnight_buying_power", "entry_bp_floor", "_read_overnight_bp")
    exe_src = inspect.getsource(ex)
    assert not [n for n in names if n in exe_src]
    for fn in ("manage_tick", "_manage_one", "_drive_closing", "_closeability_target",
               "_enter_ride", "_ride_shorts_threatened", "_pt_mark_guard", "_close_pricing",
               "_spot", "reconcile_tick"):
        src = inspect.getsource(getattr(mgr_mod.MaceManager, fn))
        assert not [n for n in names if n in src], fn
