"""MACE config — frozen dataclasses over config/mace.yaml (plan T1).

Split: `config/strategies.yaml` keeps ONLY the hot kill-switches
(enabled / auto_execute); EVERYTHING else lives in `config/mace.yaml`,
loaded ONCE at boot into a frozen MaceConfig, restart-gated.

Fail-fast: ANY invalid field aborts the load with EVERY violation listed
(one pass, fix-all). The sha256 of the raw file bytes travels on the
object as `config_hash` — logged at boot and shown on /mace so the
operator can prove which config is live.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import time as dtime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

import yaml

_ENFORCEMENT_MODES = ("off", "pause_entries", "halt_flat")
_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_ACCT_RE = re.compile(r"^\d+$")
# Which snapshot figure the reserve/deployment-cap gate (strategy filter 9) sizes
# on. 'equity' = settled-cash sizing basis (legacy default); 'available_buying_power'
# = free/available BP after existing option collateral (2026-08-25 risk-envelope
# change). Per-rung contract sizing ALWAYS stays on equity regardless.
_DEPLOYMENT_BASES = ("equity", "available_buying_power")


@dataclass(frozen=True)
class EntryConfig:
    eval_time_et: str
    entry_cutoff_et: str
    dte_min: int
    dte_max: int
    short_delta_target: float
    short_delta_band: tuple[float, float]
    credit_floor_pct_of_width: float
    risk_band_min_per_width_usd: float   # min max-risk = this * width_dollars (width-scaled)
    risk_band_max_usd: float             # absolute max-risk ceiling
    enforce_risk_band: bool
    ivr_floor: float
    weekly_new_rungs_per_symbol: int
    max_rungs_per_symbol: int
    stop_cooldown_sessions: int
    ibit_overflow_cap: int
    overflow_max_per_symbol_session: int
    strike_band_pct: float               # chain() fetch bound: +/- this * spot (rh_broker)
    min_strike_separation_usd: float     # 0 = OFF; >0 blocks a new rung whose short
                                         # lands within $ of an existing same-expiry short


@dataclass(frozen=True)
class SizingConfig:
    rung_risk_pct: float
    deployment_target_pct: float
    equity_snapshot_time_et: str
    # Reserve/deployment-cap sizing basis (see _DEPLOYMENT_BASES). Defaults to the
    # legacy 'equity' basis so a config that omits the key (and any direct
    # SizingConfig construction in tests) is byte-compatible; the shipped
    # config/mace.yaml sets it explicitly.
    deployment_basis: str = "equity"
    # Overnight buying-power FLOOR for entries (Jack's ruling 2026-12-08). CODE DEFAULTS ONLY --
    # never read from mace.yaml, so config_hash (sha256 of the yaml bytes) is preserved. When
    # enabled, an entry is allowed only if
    #   overnight_bp_now - consumed_by_entries_placed_this_round - this_entry_consumption >= floor
    # where consumption = max_risk_usd at the LOWEST credit the entry ladder may accept
    # (credit_floor_pct_of_width x width; a fill can never be below it). Missing / zero overnight
    # BP -> today's no-basis skip (no_equity_snapshot), never room to trade. Entries only: no
    # close path reads these. False reproduces the pre-floor behaviour exactly.
    entry_bp_floor_enabled: bool = True
    entry_bp_floor_usd: float = 500.0


@dataclass(frozen=True)
class MarkGuardConfig:
    """PT mark-trust guard (2026-09-18). Gates ONLY the synthetic PT fire on a mark that is
    TIMELY (not frozen) + SANE (no arbitrage/structural violation); an untrusted mark HOLDS the
    rung + alerts. Optional-with-defaults so an older config still loads (mirrors exit_winner_band)."""
    enabled: bool = True             # kill-switch; False -> pass-through (PT fires as before)
    frozen_cycles: int = 2           # TIMELY: reject a mark bit-identical (to cents) across >= this many consecutive PT-eligible ticks
    sane_epsilon_usd: float = 0.01   # SANE: tolerance (1 tick) on the sibling arbitrage compare + structural floor
    max_cycle_drop_pct: float = 0.35 # FALLBACK (no sibling): reject a single-cycle cost-to-close collapse > this while DTE > time_exit_dte


@dataclass(frozen=True)
class CloseabilityConfig:
    """Closeability gate + CLOSING un-latch knobs (2026-10-09 exit-redesign). Optional-with-defaults
    (mirrors MarkGuardConfig) so the shipped code needs NO config/mace.yaml change -> config_hash
    931a8214be50 is preserved for the deploy. The gate decides, on EXECUTABLE prices, whether a
    PT/TIME winner close can actually fill; an uncloseable dead-wing OTM condor RIDES to expiry
    instead of looping an unfillable close. `enabled=False` restores pre-redesign trigger behaviour
    (a boot-time SELECTIVE revert -- NOT a live switch; the /mace Halt stops ENTRIES only)."""
    enabled: bool = True             # kill-switch: False -> PT/TIME fire as before (no gate, no ride)
    slack_usd: float = 0.05          # natural may exceed (target + exit_winner_band) by this and still attempt
    max_closing_redrives: int = 8    # committed-CLOSING re-drive cap before parking (~40 min)
    park_retry_ticks: int = 12       # while parked, pulse one re-drive every N ticks (~hourly at 300s)
    ride_shorts_buffer_pct: float = 0.02  # a short within this % of spot -> drop ride, re-manage (pin risk)
    time_force_when_threatened: bool = True  # 2026-11-20: a TIME exit blocked natural_above_cap on a
                                             # THREATENED (spot at/through/within buffer of a short) or
                                             # LOSING (mark >= credit) rung takes the DTE-floor forced
                                             # marketable path instead of riding. True OTM winners ride.


@dataclass(frozen=True)
class WatchdogConfig:
    """Manage-loop liveness watchdog (2026-10-23 durability fix). Runs in a SIBLING, broker-free
    loop (it cannot live inside the loop it watches). Alerts when the manage loop stops completing
    ticks (the 2026-10-13 9-day SILENT hang) OR ticks but cannot price any open rung (broker session
    dead -- the 10-13 ROOT). Optional-with-defaults (mirrors MarkGuardConfig/CloseabilityConfig) so
    the shipped code needs NO config/mace.yaml change -> config_hash 931a8214be50 is preserved; add a
    `management.watchdog` block to tune."""
    enabled: bool = True             # kill-switch; False -> watchdog loop logs online then no-ops
    poll_interval_sec: int = 60      # how often the (broker-free) watchdog checks the heartbeat
    stall_alert_sec: int = 900       # no COMPLETED manage tick within this during market hrs -> alert (HANG)
    marks_dead_alert_sec: int = 900  # ticking but 0 rungs priced within this w/ open rungs -> alert (SESSION DEAD)


@dataclass(frozen=True)
class ManagementConfig:
    check_interval_sec: int
    window_et: tuple[str, str]
    pt_pct_of_credit: float
    stop_multiple: float
    time_exit_dte: int
    time_exit_at_et: str
    exdiv_guard_sessions: int
    exit_winner_band: float          # winner (time/PT) close cap = mid + this (GDX P1 2026-09-11)
    time_exit_defer_floor_dte: int   # time-exit defers above this DTE, forces natural at/below
    mark_guard: MarkGuardConfig = MarkGuardConfig()   # PT mark-trust guard (2026-09-18)
    closeability: CloseabilityConfig = CloseabilityConfig()  # closeability gate + un-latch (2026-10-09)
    # Durability fix (2026-10-23): bound the per-tick + per-leg-quote broker awaits so a hung
    # broker call can never freeze the manage loop again (the 10-13 root). Optional-with-defaults
    # -> absent from mace.yaml -> these defaults, config_hash preserved. Deploy = code graft + restart.
    manage_tick_timeout_sec: int = 600   # outer wait_for on manage_tick; exceeded -> cancel + audit + next tick
    leg_quote_timeout_sec: int = 30      # per broker leg-quote await; exceeded -> that leg None (fail-fast)
    watchdog: WatchdogConfig = WatchdogConfig()  # sibling liveness watchdog (2026-10-23)
    # Mark-quality check for the mark-path stop (2026-11-19): a tick is WIDE when the quoted
    # natural sits more than this fraction above the mid (SPY 11-19: 21% -> the mid was quote
    # geometry, not value). Optional-with-default -> absent from mace.yaml, config_hash preserved.
    stop_quote_width_max_pct: float = 0.15
    # SPY-spot fix (2026-11-20): max age of a mace_candle close usable as the spot
    # fallback when the broker price is unavailable. Older -> spot stays None.
    # Optional-with-default -> absent from mace.yaml, config_hash preserved.
    spot_candle_max_age_sec: int = 600
    # Holiday / early-close awareness (2026-11-23, Option 2): when True, the clock-gated MACE
    # loops (daily-slots, manage, watchdog) skip FULL market closures for the day and anchor
    # their afternoon gates to that day's ACTUAL close -- a 13:00 half-day shifts time-exit /
    # snapshot / entry / summary / window-end earlier by the SAME offset each sits before a
    # 16:00 close (time-exit close-30m, snapshot close-20m, entry close-15m, summary close-10m,
    # window-end close-5m). A normal 16:00 close reproduces the fixed ET times EXACTLY (the
    # regression guard); False restores the pre-2026-11-23 fixed-wall-clock behaviour on every
    # day type. Calendar source is utils.market_hours.default_calendar() (read-only); if it is
    # unavailable/raises the loops fall back to today's fixed behaviour. DTE, 2x stop, PT, the
    # DTE-14 floor and the 11-20 forced time-exit are all UNCHANGED apart from WHEN the time gate
    # opens. Optional-with-default -> absent from mace.yaml, config_hash preserved.
    session_close_aware: bool = True


@dataclass(frozen=True)
class ExecutionConfig:
    entry_start_offset_usd: float
    entry_tick_usd: float
    entry_fill_wait_sec: int
    entry_max_attempts: int
    exit_fill_wait_sec: int
    exit_max_attempts: int
    exit_hard_ceiling_mult_of_width: float
    # 2026-12-08 close-order hardening. CODE DEFAULTS ONLY -- deliberately NOT read from mace.yaml,
    # so config_hash (sha256 of the yaml bytes) is preserved. Each False reproduces the
    # pre-2026-12-08 behaviour exactly.
    # Change 1: per-round close ids {rung_id}-x{round}.{k} (round persisted in extra_json before
    # the round's first order) + one mace_exit_attempt audit row per close attempt. Off -> legacy
    # {rung_id}-x{k} (k restarts every round -> RH refuses the repeat; the 12-07 409s).
    exit_round_ids: bool = True
    # Change 2: a close refused for BUYING POWER stops that round's ladder, audits
    # mace_exit_refused_buying_power and alerts once per rung per session (close 1 lot at a time).
    exit_bp_refusal_stop: bool = True
    # Change 3: after a WINNER round (PT / TIME above the DTE floor) ends unfilled, skip new close
    # rounds on that rung for exit_winner_backoff_sec. Stops, exdiv/gap, the DTE-floor forced time
    # exit and the 21-DTE threatened force are NEVER backed off (they are not winner rounds).
    exit_winner_backoff: bool = True
    exit_winner_backoff_sec: int = 1800


@dataclass(frozen=True)
class BreakersConfig:
    day_loss_pct: float
    week_loss_pct: float
    hwm_soft_pct: float
    hwm_hard_pct: float
    breaker_enforcement: str  # off | pause_entries | halt_flat (SHIPS "off")


@dataclass(frozen=True)
class DataConfig:
    ivr_source: str
    iv_snapshot_daily: bool
    calendar_refresh_weekday: str


@dataclass(frozen=True)
class NotificationsConfig:
    daily_summary_time_et: str


@dataclass(frozen=True)
class SymbolConfig:
    enabled: bool
    width_dollars: float
    blackout_event_types: tuple[str, ...]
    exdiv_guard: bool
    fallback_width_dollars: float | None = None
    overflow_only: bool = False


@dataclass(frozen=True)
class MaceConfig:
    account_number: str
    acknowledge_foreign_positions: bool
    universe: tuple[str, ...]
    max_contracts: int
    entry: EntryConfig
    sizing: SizingConfig
    management: ManagementConfig
    execution: ExecutionConfig
    breakers: BreakersConfig
    data: DataConfig
    notifications: NotificationsConfig
    symbols: Mapping[str, SymbolConfig]
    config_hash: str
    source_path: str


def _symbols_with_ex_div_data(path: str | Path) -> set[str] | None:
    """Symbols with >=1 entry in the ex-dividend calendar YAML (schema owned by
    data/ex_dividend_calendar.py). Returns None if the file can't be read.

    Feeds the boot gate below (Board ruling 2026-08-09, Checkpoint 1): a
    zero-HITL engine must NEVER enable a symbol whose exdiv guard is on but has
    no ex-div dates to close against — the guard would be silently inert (false
    protection). EWZ/FXI are structured-empty until real dates are sourced, so
    enabling either without dates fails the load."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except (FileNotFoundError, OSError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    return {
        str(e["symbol"]).upper()
        for e in (data.get("ex_dividends") or [])
        if isinstance(e, dict) and e.get("symbol")
    }


def load_mace_config(
    path: str | Path = "config/mace.yaml",
    *,
    exdiv_calendar_path: str | Path = "config/ex_dividend_calendar.yaml",
) -> MaceConfig:
    """Load + validate. Raises ValueError listing EVERY violation."""
    p = Path(path)
    raw = p.read_bytes()
    cfg_hash = hashlib.sha256(raw).hexdigest()
    data = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{p}: top level is not a mapping")

    errs: list[str] = []

    def sect(name: str) -> dict:
        v = data.get(name)
        if not isinstance(v, dict):
            errs.append(f"{name}: missing or not a mapping")
            return {}
        return v

    def num(d: dict, key: str, ctx: str, *, typ=float, lo=None, hi=None,
            lo_excl: bool = False, hi_excl: bool = False):
        v = d.get(key)
        if v is None:
            errs.append(f"{ctx}.{key}: missing")
            return None
        if isinstance(v, bool):  # bool is an int subclass — reject explicitly
            errs.append(f"{ctx}.{key}: expected {typ.__name__}, got bool")
            return None
        try:
            v = typ(v)
        except (TypeError, ValueError):
            errs.append(f"{ctx}.{key}: not a {typ.__name__}: {v!r}")
            return None
        if lo is not None and (v <= lo if lo_excl else v < lo):
            errs.append(f"{ctx}.{key}: {v} below {'open' if lo_excl else ''} bound {lo}")
        if hi is not None and (v >= hi if hi_excl else v > hi):
            errs.append(f"{ctx}.{key}: {v} above {'open' if hi_excl else ''} bound {hi}")
        return v

    def flag(d: dict, key: str, ctx: str):
        v = d.get(key)
        if not isinstance(v, bool):
            errs.append(f"{ctx}.{key}: missing or not a bool: {v!r}")
            return None
        return v

    def hhmm(d: dict, key: str, ctx: str):
        v = d.get(key)
        if not isinstance(v, str):
            errs.append(f"{ctx}.{key}: missing or not an HH:MM string: {v!r}")
            return None
        try:
            dtime.fromisoformat(v)
        except ValueError:
            errs.append(f"{ctx}.{key}: not a valid HH:MM time: {v!r}")
            return None
        return v

    def pair(d: dict, key: str, ctx: str, *, typ=float):
        v = d.get(key)
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            errs.append(f"{ctx}.{key}: expected a 2-item list: {v!r}")
            return None
        try:
            lo, hi = typ(v[0]), typ(v[1])
        except (TypeError, ValueError):
            errs.append(f"{ctx}.{key}: non-numeric items: {v!r}")
            return None
        if lo >= hi:
            errs.append(f"{ctx}.{key}: lower bound {lo} must be < upper {hi}")
        return (lo, hi)

    # ── top level ─────────────────────────────────────────────────────
    acct = data.get("account_number")
    if not isinstance(acct, str) or not _ACCT_RE.match(acct):
        errs.append(f"account_number: must be a digits-only string, got {acct!r}")
    ack_foreign = flag(data, "acknowledge_foreign_positions", "<top>")
    max_contracts = num(data, "max_contracts", "<top>", typ=int, lo=1)

    uni_raw = data.get("universe")
    universe: tuple[str, ...] = ()
    if not isinstance(uni_raw, list) or not uni_raw:
        errs.append(f"universe: must be a non-empty list, got {uni_raw!r}")
    else:
        universe = tuple(str(s).upper() for s in uni_raw)
        if len(set(universe)) != len(universe):
            errs.append("universe: contains duplicates")

    # ── sections ──────────────────────────────────────────────────────
    e = sect("entry")
    entry = None
    eval_t = hhmm(e, "eval_time_et", "entry")
    cutoff_t = hhmm(e, "entry_cutoff_et", "entry")
    if eval_t and cutoff_t and eval_t >= cutoff_t:
        errs.append(f"entry: eval_time_et {eval_t} must be before entry_cutoff_et {cutoff_t}")
    dte_min = num(e, "dte_min", "entry", typ=int, lo=1)
    dte_max = num(e, "dte_max", "entry", typ=int, lo=1)
    if dte_min is not None and dte_max is not None and dte_min > dte_max:
        errs.append(f"entry: dte_min {dte_min} > dte_max {dte_max}")
    delta_target = num(e, "short_delta_target", "entry", lo=0.0, hi=1.0,
                       lo_excl=True, hi_excl=True)
    delta_band = pair(e, "short_delta_band", "entry")
    if delta_band and delta_target is not None and not (
        delta_band[0] <= delta_target <= delta_band[1]
    ):
        errs.append(
            f"entry: short_delta_target {delta_target} outside band {delta_band}"
        )
    credit_floor = num(e, "credit_floor_pct_of_width", "entry", lo=0.0, hi=1.0,
                       lo_excl=True, hi_excl=True)
    rb_min_per_width = num(e, "risk_band_min_per_width_usd", "entry", lo=0.0, lo_excl=True)
    rb_max = num(e, "risk_band_max_usd", "entry", lo=0.0, lo_excl=True)
    enforce_rb = flag(e, "enforce_risk_band", "entry")
    ivr_floor = num(e, "ivr_floor", "entry", lo=0.0, hi=100.0)
    weekly = num(e, "weekly_new_rungs_per_symbol", "entry", typ=int, lo=1)
    max_rungs = num(e, "max_rungs_per_symbol", "entry", typ=int, lo=1)
    cooldown = num(e, "stop_cooldown_sessions", "entry", typ=int, lo=0)
    ibit_cap = num(e, "ibit_overflow_cap", "entry", typ=int, lo=0)
    overflow_max = num(e, "overflow_max_per_symbol_session", "entry", typ=int, lo=0)
    strike_band = num(e, "strike_band_pct", "entry", lo=0.0, hi=1.0, lo_excl=True)
    # Optional (default 0 = OFF). Present in the shipped config as a documented knob.
    min_sep = (num(e, "min_strike_separation_usd", "entry", lo=0.0)
               if "min_strike_separation_usd" in e else 0.0)

    s = sect("sizing")
    rung_risk = num(s, "rung_risk_pct", "sizing", lo=0.0, hi=1.0, lo_excl=True)
    deploy_target = num(s, "deployment_target_pct", "sizing", lo=0.0, hi=1.0,
                        lo_excl=True)
    # Optional (default 'equity' = legacy behavior). Present in the shipped config
    # as a documented knob; must be one of _DEPLOYMENT_BASES if given.
    deploy_basis = s.get("deployment_basis", "equity")
    if deploy_basis not in _DEPLOYMENT_BASES:
        errs.append(
            f"sizing.deployment_basis: {deploy_basis!r} not in {_DEPLOYMENT_BASES}"
        )
    snap_t = hhmm(s, "equity_snapshot_time_et", "sizing")
    if snap_t and eval_t and snap_t >= eval_t:
        errs.append(
            f"sizing: equity_snapshot_time_et {snap_t} must be before "
            f"entry.eval_time_et {eval_t}"
        )

    m = sect("management")
    check_iv = num(m, "check_interval_sec", "management", typ=int, lo=10)
    window = m.get("window_et")
    win: tuple[str, str] | None = None
    if (
        isinstance(window, (list, tuple)) and len(window) == 2
        and all(isinstance(x, str) for x in window)
    ):
        try:
            dtime.fromisoformat(window[0]); dtime.fromisoformat(window[1])
            if window[0] >= window[1]:
                errs.append(f"management.window_et: start {window[0]} >= end {window[1]}")
            win = (window[0], window[1])
        except ValueError:
            errs.append(f"management.window_et: invalid HH:MM values: {window!r}")
    else:
        errs.append(f"management.window_et: expected [HH:MM, HH:MM], got {window!r}")
    pt_pct = num(m, "pt_pct_of_credit", "management", lo=0.0, hi=1.0,
                 lo_excl=True, hi_excl=True)
    stop_mult = num(m, "stop_multiple", "management", lo=1.0, lo_excl=True)
    time_exit_dte = num(m, "time_exit_dte", "management", typ=int, lo=1)
    time_exit_at = hhmm(m, "time_exit_at_et", "management")
    exdiv_sessions = num(m, "exdiv_guard_sessions", "management", typ=int, lo=0)
    # GDX P1 fix (2026-09-11): winner-close band + time-exit defer floor. Optional with
    # defaults so an older config still loads (mirrors min_strike_separation_usd).
    exit_band = (num(m, "exit_winner_band", "management", lo=0.0, lo_excl=True)
                 if "exit_winner_band" in m else 0.10)
    time_defer_floor = (num(m, "time_exit_defer_floor_dte", "management", typ=int, lo=0)
                        if "time_exit_defer_floor_dte" in m else 14)
    # PT mark-trust guard (2026-09-18) — optional-with-defaults block; validated into MarkGuardConfig.
    mg = m.get("mark_guard")
    if mg is None:
        mg = {}
    elif not isinstance(mg, dict):
        errs.append(f"management.mark_guard: expected a mapping, got {mg!r}")
        mg = {}
    mg_enabled = mg.get("enabled", True)
    if not isinstance(mg_enabled, bool):
        errs.append(f"management.mark_guard.enabled: missing or not a bool: {mg_enabled!r}")
    mg_frozen = (num(mg, "frozen_cycles", "management.mark_guard", typ=int, lo=1)
                 if "frozen_cycles" in mg else 2)
    mg_eps = (num(mg, "sane_epsilon_usd", "management.mark_guard", lo=0.0, lo_excl=True)
              if "sane_epsilon_usd" in mg else 0.01)
    mg_drop = (num(mg, "max_cycle_drop_pct", "management.mark_guard", lo=0.0, hi=1.0,
                   lo_excl=True, hi_excl=True) if "max_cycle_drop_pct" in mg else 0.35)
    # Closeability gate + CLOSING un-latch (2026-10-09) — optional-with-defaults (mirrors mark_guard);
    # absent block -> CloseabilityConfig() defaults, so the shipped config needs NO change.
    cc = m.get("closeability")
    if cc is None:
        cc = {}
    elif not isinstance(cc, dict):
        errs.append(f"management.closeability: expected a mapping, got {cc!r}")
        cc = {}
    cc_enabled = cc.get("enabled", True)
    if not isinstance(cc_enabled, bool):
        errs.append(f"management.closeability.enabled: missing or not a bool: {cc_enabled!r}")
    cc_slack = (num(cc, "slack_usd", "management.closeability", lo=0.0)
                if "slack_usd" in cc else 0.05)
    cc_maxrd = (num(cc, "max_closing_redrives", "management.closeability", typ=int, lo=1)
                if "max_closing_redrives" in cc else 8)
    cc_parkrt = (num(cc, "park_retry_ticks", "management.closeability", typ=int, lo=1)
                 if "park_retry_ticks" in cc else 12)
    cc_buf = (num(cc, "ride_shorts_buffer_pct", "management.closeability", lo=0.0, hi=1.0,
                  hi_excl=True) if "ride_shorts_buffer_pct" in cc else 0.02)
    # 21-DTE force (2026-11-20) — optional-with-default (config_hash preserved).
    cc_tf = cc.get("time_force_when_threatened", True)
    if not isinstance(cc_tf, bool):
        errs.append("management.closeability.time_force_when_threatened: "
                    f"not a bool: {cc_tf!r}")
    # Durability fix (2026-10-23) — manage-tick/leg-quote timeouts + liveness watchdog.
    # Optional-with-defaults (mirrors closeability); absent -> defaults, config_hash preserved.
    mtt = (num(m, "manage_tick_timeout_sec", "management", typ=int, lo=1)
           if "manage_tick_timeout_sec" in m else 600)
    lqt = (num(m, "leg_quote_timeout_sec", "management", typ=int, lo=1)
           if "leg_quote_timeout_sec" in m else 30)
    # Mark-quality width threshold (2026-11-19) — optional-with-default (config_hash preserved).
    sqw = (num(m, "stop_quote_width_max_pct", "management", lo=0.0, lo_excl=True)
           if "stop_quote_width_max_pct" in m else 0.15)
    # Spot candle-fallback age bound (2026-11-20) — optional-with-default (config_hash preserved).
    scma = (num(m, "spot_candle_max_age_sec", "management", typ=int, lo=1)
            if "spot_candle_max_age_sec" in m else 600)
    wd = m.get("watchdog")
    if wd is None:
        wd = {}
    elif not isinstance(wd, dict):
        errs.append(f"management.watchdog: expected a mapping, got {wd!r}")
        wd = {}
    wd_enabled = wd.get("enabled", True)
    if not isinstance(wd_enabled, bool):
        errs.append(f"management.watchdog.enabled: missing or not a bool: {wd_enabled!r}")
    wd_poll = (num(wd, "poll_interval_sec", "management.watchdog", typ=int, lo=1)
               if "poll_interval_sec" in wd else 60)
    wd_stall = (num(wd, "stall_alert_sec", "management.watchdog", typ=int, lo=1)
                if "stall_alert_sec" in wd else 900)
    wd_marks = (num(wd, "marks_dead_alert_sec", "management.watchdog", typ=int, lo=1)
                if "marks_dead_alert_sec" in wd else 900)
    # Holiday / early-close awareness (2026-11-23) — optional-with-default (config_hash preserved).
    sca = m.get("session_close_aware", True)
    if not isinstance(sca, bool):
        errs.append(f"management.session_close_aware: not a bool: {sca!r}")

    x = sect("execution")
    start_off = num(x, "entry_start_offset_usd", "execution", lo=0.0)
    tick = num(x, "entry_tick_usd", "execution", lo=0.0, lo_excl=True)
    entry_wait = num(x, "entry_fill_wait_sec", "execution", typ=int, lo=1)
    entry_attempts = num(x, "entry_max_attempts", "execution", typ=int, lo=1)
    exit_wait = num(x, "exit_fill_wait_sec", "execution", typ=int, lo=1)
    exit_attempts = num(x, "exit_max_attempts", "execution", typ=int, lo=1)
    ceiling = num(x, "exit_hard_ceiling_mult_of_width", "execution", lo=0.0,
                  lo_excl=True)

    b = sect("breakers")
    day_loss = num(b, "day_loss_pct", "breakers", lo=0.0, hi=1.0, lo_excl=True)
    week_loss = num(b, "week_loss_pct", "breakers", lo=0.0, hi=1.0, lo_excl=True)
    hwm_soft = num(b, "hwm_soft_pct", "breakers", lo=0.0, hi=1.0, lo_excl=True)
    hwm_hard = num(b, "hwm_hard_pct", "breakers", lo=0.0, hi=1.0, lo_excl=True)
    if hwm_soft is not None and hwm_hard is not None and hwm_soft <= hwm_hard:
        errs.append(
            f"breakers: hwm_soft_pct {hwm_soft} must be > hwm_hard_pct {hwm_hard}"
        )
    enforcement = b.get("breaker_enforcement")
    if enforcement not in _ENFORCEMENT_MODES:
        errs.append(
            f"breakers.breaker_enforcement: {enforcement!r} not in {_ENFORCEMENT_MODES}"
        )

    d = sect("data")
    ivr_source = d.get("ivr_source")
    if not isinstance(ivr_source, str) or not ivr_source:
        errs.append(f"data.ivr_source: missing/empty: {ivr_source!r}")
    iv_daily = flag(d, "iv_snapshot_daily", "data")
    refresh_wd = d.get("calendar_refresh_weekday")
    if refresh_wd not in _WEEKDAYS:
        errs.append(
            f"data.calendar_refresh_weekday: {refresh_wd!r} not in {_WEEKDAYS}"
        )

    n = sect("notifications")
    summary_t = hhmm(n, "daily_summary_time_et", "notifications")

    # ── symbols ───────────────────────────────────────────────────────
    syms_d = sect("symbols")
    symbols: dict[str, SymbolConfig] = {}
    for key, sv in syms_d.items():
        ctx = f"symbols.{key}"
        if not isinstance(key, str) or key != key.upper():
            errs.append(f"{ctx}: symbol keys must be UPPERCASE")
        if not isinstance(sv, dict):
            errs.append(f"{ctx}: not a mapping")
            continue
        s_enabled = flag(sv, "enabled", ctx)
        width = num(sv, "width_dollars", ctx, lo=0.0, lo_excl=True)
        fallback = None
        if "fallback_width_dollars" in sv:
            fallback = num(sv, "fallback_width_dollars", ctx, lo=0.0, lo_excl=True)
            if fallback is not None and width is not None and fallback >= width:
                errs.append(
                    f"{ctx}: fallback_width_dollars {fallback} must be < "
                    f"width_dollars {width}"
                )
        bo = sv.get("blackout_event_types")
        blackout: tuple[str, ...] = ()
        if isinstance(bo, list):
            blackout = tuple(str(t).upper() for t in bo)
        else:
            errs.append(f"{ctx}.blackout_event_types: expected a list, got {bo!r}")
        exdiv_g = flag(sv, "exdiv_guard", ctx)
        overflow_only = bool(sv.get("overflow_only", False))
        symbols[str(key).upper()] = SymbolConfig(
            enabled=bool(s_enabled),
            width_dollars=float(width or 0.0),
            blackout_event_types=blackout,
            exdiv_guard=bool(exdiv_g),
            fallback_width_dollars=fallback,
            overflow_only=overflow_only,
        )

    for sym in universe:
        sc = symbols.get(sym)
        if sc is None:
            errs.append(f"universe: {sym} has no symbols.{sym} block")
            continue
        if not sc.enabled:
            errs.append(f"universe: {sym} is listed but symbols.{sym}.enabled is false")
        if sc.overflow_only:
            errs.append(
                f"universe: {sym} is overflow_only and can NEVER be a primary "
                f"(OQ-3 ratified — remove it from universe)"
            )

    # Ex-div guard boot gate (Board ruling 2026-08-09, Checkpoint 1): any symbol
    # that is BOTH enabled and exdiv_guard-on must have real ex-div dates in the
    # calendar — else the position-closing guard is silently inert. Applies to
    # every enabled symbol (not just the universe). Sourcing dates for EWZ/FXI is
    # an expansion-runbook prerequisite for enabling them.
    exdiv_syms = _symbols_with_ex_div_data(exdiv_calendar_path)
    for sym, sc in symbols.items():
        if not (sc.enabled and sc.exdiv_guard):
            continue
        if exdiv_syms is None:
            errs.append(
                f"symbols.{sym}: enabled + exdiv_guard but the ex-div calendar "
                f"{exdiv_calendar_path} is unreadable — cannot validate the guard"
            )
        elif sym not in exdiv_syms:
            errs.append(
                f"symbols.{sym}: enabled + exdiv_guard but the ex-div calendar has "
                f"NO entries for {sym} — a zero-HITL engine must not run a "
                f"position-closing guard with no dates; source real ex-div dates "
                f"before enabling (expansion-runbook prerequisite)"
            )

    if errs:
        raise ValueError(
            f"{p} INVALID — fail-fast, fix ALL of:\n  - " + "\n  - ".join(errs)
        )

    return MaceConfig(
        account_number=str(acct),
        acknowledge_foreign_positions=bool(ack_foreign),
        universe=universe,
        max_contracts=int(max_contracts),
        entry=EntryConfig(
            eval_time_et=eval_t, entry_cutoff_et=cutoff_t,
            dte_min=int(dte_min), dte_max=int(dte_max),
            short_delta_target=float(delta_target),
            short_delta_band=delta_band,
            credit_floor_pct_of_width=float(credit_floor),
            risk_band_min_per_width_usd=float(rb_min_per_width),
            risk_band_max_usd=float(rb_max),
            enforce_risk_band=bool(enforce_rb),
            ivr_floor=float(ivr_floor),
            weekly_new_rungs_per_symbol=int(weekly),
            max_rungs_per_symbol=int(max_rungs),
            stop_cooldown_sessions=int(cooldown),
            ibit_overflow_cap=int(ibit_cap),
            overflow_max_per_symbol_session=int(overflow_max),
            strike_band_pct=float(strike_band),
            min_strike_separation_usd=float(min_sep),
        ),
        sizing=SizingConfig(
            rung_risk_pct=float(rung_risk),
            deployment_target_pct=float(deploy_target),
            equity_snapshot_time_et=snap_t,
            deployment_basis=str(deploy_basis),
        ),
        management=ManagementConfig(
            check_interval_sec=int(check_iv),
            window_et=win,
            pt_pct_of_credit=float(pt_pct),
            stop_multiple=float(stop_mult),
            time_exit_dte=int(time_exit_dte),
            time_exit_at_et=time_exit_at,
            exdiv_guard_sessions=int(exdiv_sessions),
            exit_winner_band=float(exit_band),
            time_exit_defer_floor_dte=int(time_defer_floor),
            mark_guard=MarkGuardConfig(
                enabled=bool(mg_enabled),
                frozen_cycles=int(mg_frozen),
                sane_epsilon_usd=float(mg_eps),
                max_cycle_drop_pct=float(mg_drop),
            ),
            closeability=CloseabilityConfig(
                enabled=bool(cc_enabled),
                slack_usd=float(cc_slack),
                max_closing_redrives=int(cc_maxrd),
                park_retry_ticks=int(cc_parkrt),
                ride_shorts_buffer_pct=float(cc_buf),
                time_force_when_threatened=bool(cc_tf),
            ),
            manage_tick_timeout_sec=int(mtt),
            leg_quote_timeout_sec=int(lqt),
            stop_quote_width_max_pct=float(sqw),
            spot_candle_max_age_sec=int(scma),
            watchdog=WatchdogConfig(
                enabled=bool(wd_enabled),
                poll_interval_sec=int(wd_poll),
                stall_alert_sec=int(wd_stall),
                marks_dead_alert_sec=int(wd_marks),
            ),
            session_close_aware=bool(sca),
        ),
        execution=ExecutionConfig(
            entry_start_offset_usd=float(start_off),
            entry_tick_usd=float(tick),
            entry_fill_wait_sec=int(entry_wait),
            entry_max_attempts=int(entry_attempts),
            exit_fill_wait_sec=int(exit_wait),
            exit_max_attempts=int(exit_attempts),
            exit_hard_ceiling_mult_of_width=float(ceiling),
        ),
        breakers=BreakersConfig(
            day_loss_pct=float(day_loss),
            week_loss_pct=float(week_loss),
            hwm_soft_pct=float(hwm_soft),
            hwm_hard_pct=float(hwm_hard),
            breaker_enforcement=str(enforcement),
        ),
        data=DataConfig(
            ivr_source=str(ivr_source),
            iv_snapshot_daily=bool(iv_daily),
            calendar_refresh_weekday=str(refresh_wd),
        ),
        notifications=NotificationsConfig(daily_summary_time_et=summary_t),
        symbols=MappingProxyType(symbols),
        config_hash=cfg_hash,
        source_path=str(p),
    )
