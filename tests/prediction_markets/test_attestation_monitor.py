"""Tests for the Kalshi attestation monitor + silent-account alarm (2026-12-03).

Self-contained: pure-function classification + alarm rules, a fake client for the read path (asserting NO key
material is read/returned), and a hand-built temp sqlite `agent_state` table for the mode=ro display/summary reads
(no engine-DB coupling). The module imports only stdlib + the sibling `arm` at top level, so these tests pull no
engine code.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from trading_corp.prediction_markets import attestation_monitor as am

NOW = 1_796_000_000  # a fixed epoch ~2026-11-30 (AFTER the 2026-10-28 latch ts used below); tests pass now_ts explicitly
H = 3600


# ── classify_attestation (B4: 49h/47h/11h/expired/never/failed-read) ─────────────────────────────────────────
def test_classify_valid_green_49h():
    v = am.classify_attestation(NOW + 49 * H, True, NOW)
    assert (v.status, v.band) == ("valid", "green")
    assert 48.9 < v.hours_remaining < 49.1


def test_classify_warning_amber_47h():
    v = am.classify_attestation(NOW + 47 * H, True, NOW)
    assert (v.status, v.band) == ("warning", "amber")


def test_classify_error_red_11h():
    v = am.classify_attestation(NOW + 11 * H, True, NOW)
    assert (v.status, v.band) == ("error", "red")


def test_classify_boundary_48h_is_warning_and_12h_is_error():
    # < WARN_SEC -> warning; exactly 48h is NOT < 48h -> still valid. 12h exactly is NOT < 12h -> warning.
    assert am.classify_attestation(NOW + 48 * H, True, NOW).status == "valid"
    assert am.classify_attestation(NOW + 48 * H - 1, True, NOW).status == "warning"
    assert am.classify_attestation(NOW + 12 * H, True, NOW).status == "warning"
    assert am.classify_attestation(NOW + 12 * H - 1, True, NOW).status == "error"


def test_classify_expired_red():
    v = am.classify_attestation(NOW - 1, True, NOW)
    assert (v.status, v.band) == ("expired", "red")
    assert v.hours_remaining is None


def test_classify_never_attested_red():
    v = am.classify_attestation(None, True, NOW)
    assert (v.status, v.band) == ("never_attested", "red")


def test_classify_failed_read_is_unknown_never_valid():
    v = am.classify_attestation(None, False, NOW)
    assert (v.status, v.band) == ("unknown", "grey")
    assert v.read_ok is False
    # a failed read must NEVER present as valid/green
    assert v.band != "green" and v.status != "valid"


# ── read path: ONLY the top-level expiry is read; NO key material ────────────────────────────────────────────
class _FakeClient:
    def __init__(self, payload, raise_exc=None):
        self._payload = payload
        self._raise = raise_exc

    def get(self, path):
        assert path == am.API_KEYS_PATH
        if self._raise:
            raise self._raise
        return self._payload


def test_read_attestation_ts_extracts_only_expiry():
    payload = {"api_keys": [{"api_key_id": "SECRET-KEY-ID-DO-NOT-READ", "name": "n", "scopes": ["trade"]}],
               "api_key_region_expiration_ts": NOW + 10 * H}
    got = asyncio.run(am.read_attestation_ts_async(_FakeClient(payload)))
    assert got == NOW + 10 * H
    assert isinstance(got, int)  # just the int, nothing from api_keys[*]


def test_read_attestation_ts_absent_field_is_none():
    payload = {"api_keys": [{"api_key_id": "SECRET"}]}  # never attested -> field absent
    assert asyncio.run(am.read_attestation_ts_async(_FakeClient(payload))) is None


def test_snapshot_once_failed_read_is_unknown_and_no_key_material(monkeypatch):
    captured = {}

    def _fake_write(account_id, verdict, *, read_ts, legacy_db_path=None):
        captured["account_id"] = account_id
        captured["json"] = verdict.to_json(read_ts=read_ts)

    monkeypatch.setattr(am, "_write_snapshot", _fake_write)
    client = _FakeClient(None, raise_exc=RuntimeError("403 boom KALSHI-ACCESS-KEY leaked?"))
    v = asyncio.run(am.snapshot_once("kalshi_jack", client, now_ts=NOW))
    assert v.status == "unknown" and v.band == "grey"
    blob = json.dumps(captured["json"]).lower()
    for forbidden in ("api_key_id", "private", "pem", "secret-key-id", "access-key"):
        assert forbidden not in blob


def test_snapshot_once_persists_verdict(monkeypatch):
    captured = {}
    monkeypatch.setattr(am, "_write_snapshot",
                        lambda aid, v, *, read_ts, legacy_db_path=None: captured.update(v=v, read_ts=read_ts))
    payload = {"api_key_region_expiration_ts": NOW + 5 * H}
    v = asyncio.run(am.snapshot_once("kalshi_karen", _FakeClient(payload), now_ts=NOW))
    assert v.status == "error" and captured["v"].status == "error" and captured["read_ts"] == NOW


# ── rate-limited logging ─────────────────────────────────────────────────────────────────────────────────────
def test_should_log_ratelimit():
    am._LAST_LOG.clear()
    assert am._should_log("kalshi_jack", "red", NOW) is True            # first -> log
    assert am._should_log("kalshi_jack", "red", NOW + 60) is False      # within the hour -> suppressed
    assert am._should_log("kalshi_jack", "red", NOW + am.LOG_RATELIMIT_SEC + 1) is True   # after -> log again
    assert am._should_log("kalshi_jack", "amber", NOW + 60) is True     # different band -> independent


# ── mode=ro display + arm summary from a hand-built agent_state table ────────────────────────────────────────
def _mk_legacy_db(tmp_path, rows):
    """Create a minimal trading_corp.db with an agent_state table + rows; return its path. rows = [(agent,key,json)]."""
    p = tmp_path / "trading_corp.db"
    conn = sqlite3.connect(str(p))
    conn.execute("CREATE TABLE agent_state (agent TEXT, key TEXT, value_json TEXT, updated_ts INTEGER)")
    conn.executemany("INSERT INTO agent_state (agent, key, value_json) VALUES (?,?,?)", rows)
    conn.commit()
    conn.close()
    return str(p)


def test_display_fresh_and_stale_monitor(tmp_path):
    fresh = json.dumps({"status": "valid", "band": "green", "hours_remaining": 50.0,
                        "expiry_ts": NOW + 50 * H, "read_ok": True, "read_ts": NOW - 60})
    stale = json.dumps({"status": "valid", "band": "green", "hours_remaining": 50.0,
                        "expiry_ts": NOW + 50 * H, "read_ok": True, "read_ts": NOW - 8 * H})
    db = _mk_legacy_db(tmp_path, [("pm_live", "attest:kalshi_jack", fresh),
                                  ("pm_live", "attest:kalshi_karen", stale)])
    d = am.read_attestation_display(["kalshi_jack", "kalshi_karen", "kalshi_marc"], now_ts=NOW, legacy_db_path=db)
    assert d["kalshi_jack"].band == "green" and d["kalshi_jack"].monitor_stale is False
    # a stale monitor read must NOT show a confident green -> downgraded to amber + monitor_stale
    assert d["kalshi_karen"].monitor_stale is True and d["kalshi_karen"].band == "amber"
    # an account with no snapshot row reads 'unmonitored'/grey, never 'valid'
    assert d["kalshi_marc"].status == "unmonitored" and d["kalshi_marc"].band == "grey"


def test_arm_summary_counts_triggers_and_global(tmp_path):
    def arm_row(armed, latched, trig=None, ts=None):
        return json.dumps({"armed": armed, "latched": latched, "auto_trigger": trig, "ts": ts})
    rows = [
        ("pm_live", "arm:global", arm_row(True, False)),
        ("pm_live", "arm:kalshi_jack:nba", arm_row(True, False)),
        ("pm_live", "arm:kalshi_jack:mlb", arm_row(True, False)),
        ("pm_live", "arm:kalshi_marc:nba", arm_row(False, True, "auth_failure", "2026-10-28T09:01:29+00:00")),
        ("pm_live", "arm:kalshi_marc:mlb", arm_row(False, True, "auth_failure", "2026-10-28T09:01:29+00:00")),
    ]
    db = _mk_legacy_db(tmp_path, rows)
    summ, global_armed = am.read_arm_summary(["kalshi_jack", "kalshi_marc"], now_ts=NOW, legacy_db_path=db)
    assert global_armed is True
    assert summ["kalshi_jack"]["armed"] == 2 and summ["kalshi_jack"]["latched"] == 0
    assert summ["kalshi_marc"]["latched"] == 2 and summ["kalshi_marc"]["triggers"] == "auth_failure"
    assert summ["kalshi_marc"]["latch_age_sec"] is not None and summ["kalshi_marc"]["latch_age_sec"] > 0


# ── B2 silent-account alarm rules a / b / c + known_offline ───────────────────────────────────────────────────
def _attest(status, band="green", hours=50.0, read_age=60):
    return am.AttestDisplay("x", status, band, hours, NOW + int((hours or 0) * H), NOW - read_age, read_age, read_age > am.READ_STALE_SEC)


def test_alarm_ok_when_healthy():
    h = am.silent_account_alarm("kalshi_karen", global_armed=True, armed_count=22, latched_count=0, total_subs=22,
                                latch_triggers=None, latch_age_sec=None, any_signals=True, last_entry_ts=NOW - 600,
                                attest=_attest("valid"), now_ts=NOW)
    assert h.severity == "ok" and h.band == "green" and h.reasons == ()


def test_alarm_rule_a_latched_fresh_is_loud(tmp_path):
    # a fresh (recent) full latch on a normally-live account -> loud 'alarm' (NOT muted)
    h = am.silent_account_alarm("kalshi_jack", global_armed=True, armed_count=0, latched_count=26, total_subs=26,
                                latch_triggers="auth_failure", latch_age_sec=600, any_signals=True,
                                last_entry_ts=NOW - 600, attest=_attest("valid"), now_ts=NOW)
    assert h.severity == "alarm" and h.band == "red"
    assert any("latched" in r for r in h.reasons)


def test_alarm_known_offline_old_full_latch_is_muted():
    # marc/trey shape: fully latched for weeks -> 'known_offline' (amber), so a fresh break elsewhere stands out
    h = am.silent_account_alarm("kalshi_marc", global_armed=True, armed_count=0, latched_count=22, total_subs=22,
                                latch_triggers="auth_failure", latch_age_sec=40 * 24 * H, any_signals=False,
                                last_entry_ts=NOW - 40 * 24 * H, attest=_attest("unknown", "grey", None, 60), now_ts=NOW)
    assert h.severity == "known_offline" and h.band == "amber"


def test_alarm_rule_b_armed_signals_no_orders_24h():
    h = am.silent_account_alarm("kalshi_jack", global_armed=True, armed_count=26, latched_count=0, total_subs=26,
                                latch_triggers=None, latch_age_sec=None, any_signals=True,
                                last_entry_ts=NOW - 30 * H, attest=_attest("valid"), now_ts=NOW)
    assert h.severity == "alarm"
    assert any("0 orders placed in 24h" in r for r in h.reasons)


def test_alarm_rule_b_not_fired_when_global_disarmed():
    h = am.silent_account_alarm("kalshi_jack", global_armed=False, armed_count=26, latched_count=0, total_subs=26,
                                latch_triggers=None, latch_age_sec=None, any_signals=True,
                                last_entry_ts=NOW - 30 * H, attest=_attest("valid"), now_ts=NOW)
    assert h.severity == "ok"  # global off -> nothing could place -> no drought alarm


def test_alarm_rule_c_attestation_expired():
    h = am.silent_account_alarm("kalshi_jack", global_armed=True, armed_count=26, latched_count=0, total_subs=26,
                                latch_triggers=None, latch_age_sec=None, any_signals=False, last_entry_ts=NOW - 600,
                                attest=_attest("expired", "red", None, 60), now_ts=NOW)
    assert h.severity == "alarm"
    assert any("attestation expired" in r for r in h.reasons)


def test_alarm_rule_c_unknown_read_older_than_6h():
    h = am.silent_account_alarm("kalshi_jack", global_armed=True, armed_count=26, latched_count=0, total_subs=26,
                                latch_triggers=None, latch_age_sec=None, any_signals=False, last_entry_ts=NOW - 600,
                                attest=_attest("unknown", "grey", None, 7 * H), now_ts=NOW)
    assert h.severity == "alarm"
    assert any("UNKNOWN" in r for r in h.reasons)


# ── B1 Telegram alerts: transitions, throttle, muting, recovery, send-failure fail-soft, no secrets ──────────
class _FakeNotifier:
    def __init__(self, raise_exc=None, hang=False):
        self.sent = []
        self._raise = raise_exc
        self._hang = hang

    async def __call__(self, text):
        if self._hang:
            import asyncio as _a
            await _a.sleep(3600)
        if self._raise:
            raise self._raise
        self.sent.append(text)
        return True


def _reset_alert_state(summary_not_due_at=None):
    am._PREV_CONDS.clear()
    am._COND_LAST_ALERT.clear()
    am._TG_FAIL_LOG[0] = None
    am._LAST_SUMMARY_TS[0] = summary_not_due_at  # set to 'now' to suppress the summary during transition tests
    am.set_notifier(None)


def _state(conds, muted=False, attest=None, latch_triggers=None):
    return {"conds": set(conds), "muted": muted, "attest": attest, "latch_triggers": latch_triggers}


def _alerts(sent):  # only the per-condition lines (not the summary)
    return [t for t in sent if t.startswith(("[PM] ALARM", "[PM] RECOVERED", "[PM] STILL"))]


def test_alert_fires_on_entry_only_not_every_cycle():
    _reset_alert_state(summary_not_due_at=NOW)
    nf = _FakeNotifier(); am.set_notifier(nf)
    st = {"kalshi_jack": _state({"attest_lt12h"}, attest=_attest("error", "red", 9.0))}
    asyncio.run(am.evaluate_and_alert(st, now_ts=NOW, announce=False))
    assert len(_alerts(nf.sent)) == 1 and nf.sent[0].startswith("[PM] ALARM")
    # same condition next cycle, within 24h -> NO new alert (transition-only + reminder throttle)
    asyncio.run(am.evaluate_and_alert(st, now_ts=NOW + 3600, announce=False))
    assert len(_alerts(nf.sent)) == 1


def test_reminder_after_24h_then_recovery_on_clear():
    _reset_alert_state(summary_not_due_at=NOW)
    nf = _FakeNotifier(); am.set_notifier(nf)
    st = {"kalshi_jack": _state({"attest_expired"}, attest=_attest("expired", "red", None))}
    asyncio.run(am.evaluate_and_alert(st, now_ts=NOW, announce=False))                 # ALARM
    asyncio.run(am.evaluate_and_alert(st, now_ts=NOW + 25 * H, announce=False))        # STILL (>24h)
    cleared = {"kalshi_jack": _state(set(), attest=_attest("valid"))}
    asyncio.run(am.evaluate_and_alert(cleared, now_ts=NOW + 26 * H, announce=False))   # RECOVERED
    kinds = [t.split()[1] for t in _alerts(nf.sent)]
    assert kinds == ["ALARM", "STILL", "RECOVERED"]


def test_muted_account_fires_no_per_condition_alerts():
    _reset_alert_state(summary_not_due_at=NOW)
    nf = _FakeNotifier(); am.set_notifier(nf)
    st = {"kalshi_marc": _state({"latched", "attest_expired"}, muted=True,
                                attest=_attest("expired", "red", None), latch_triggers="auth_failure")}
    asyncio.run(am.evaluate_and_alert(st, now_ts=NOW, announce=False))
    assert _alerts(nf.sent) == []  # known_offline -> muted (summary only)


def test_startup_announce_sends_one_summary_with_expiries():
    _reset_alert_state(summary_not_due_at=None)
    nf = _FakeNotifier(); am.set_notifier(nf)
    st = {"kalshi_jack": _state(set(), attest=_attest("valid")),
          "kalshi_marc": _state({"latched"}, muted=True, attest=_attest("expired", "red", None))}
    asyncio.run(am.evaluate_and_alert(st, now_ts=NOW, announce=True))
    summary = [t for t in nf.sent if "monitor live" in t]
    assert len(summary) == 1
    assert "kalshi_jack valid" in summary[0] and "kalshi_marc latched(known)" in summary[0]


def test_send_failure_is_fail_soft(caplog):
    _reset_alert_state(summary_not_due_at=NOW)
    nf = _FakeNotifier(raise_exc=RuntimeError("telegram 500"))
    am.set_notifier(nf)
    st = {"kalshi_jack": _state({"attest_expired"}, attest=_attest("expired", "red", None))}
    # must NOT raise even though every send throws
    asyncio.run(am.evaluate_and_alert(st, now_ts=NOW, announce=True))
    assert nf.sent == []  # nothing recorded (all raised), but no exception propagated


def test_send_timeout_is_bounded(monkeypatch):
    _reset_alert_state(summary_not_due_at=NOW)
    monkeypatch.setattr(am, "TG_SEND_TIMEOUT_SEC", 0.05)
    am.set_notifier(_FakeNotifier(hang=True))  # would await forever
    # _send must return False within the timeout, never hang
    assert asyncio.run(am._send("x")) is False


def test_cond_text_has_no_secret_material():
    txt = am._cond_text("kalshi_jack", "attest_lt12h", _attest("error", "red", 9.0), None, NOW)
    low = txt.lower()
    for bad in ("token", "chat_id", "chat id", "api_key_id", "private", "pem", "bot"):
        assert bad not in low
    assert "kalshi_jack" in txt and "Kalshi UI" in txt


def test_account_conditions_keys_and_mute():
    # fresh full latch + <12h attest + silent -> loud (not muted); conds reflect each
    conds, muted = am.account_conditions(
        _attest("error", "red", 9.0), global_armed=True, armed_count=0, latched_count=26, total_subs=26,
        latch_triggers="auth_failure", latch_age_sec=600, any_signals=True, last_entry_ts=NOW - 30 * H, now_ts=NOW)
    assert "latched" in conds and "attest_lt12h" in conds and muted is False
    # old full latch -> muted
    _, muted2 = am.account_conditions(
        _attest("expired", "red", None), global_armed=True, armed_count=0, latched_count=22, total_subs=22,
        latch_triggers="auth_failure", latch_age_sec=40 * 24 * H, any_signals=False, last_entry_ts=None, now_ts=NOW)
    assert muted2 is True


# ── isolation invariant: the module must stay pm_web-safe (NO engine/broker/fastapi at MODULE TOP LEVEL) ──────
def test_module_top_level_imports_are_engine_free():
    """pm_web imports this module; it MUST pull no engine/broker/fastapi/persistence at import. The engine writer
    (set_agent_state) is allowed ONLY lazily inside a function. AST-check the top-level imports: stdlib + '.arm'
    (and 'trading_corp.prediction_markets.arm') only. Guards the invariant the dead `test_pm_web_imports_no_engine`
    comment claimed but never enforced."""
    import ast
    import pathlib
    src = pathlib.Path(am.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_substr = ("broker", "fastapi", "starlette", "uvicorn", ".main", "persistence", "pykalshi",
                        "robin_stocks", "ccxt", "web3", "agents")
    top_imports = []
    for node in tree.body:  # TOP LEVEL only -- lazy imports inside functions are allowed
        if isinstance(node, ast.Import):
            top_imports += [n.name for n in node.names]
        elif isinstance(node, ast.ImportFrom):
            top_imports.append("%s (from, level=%d)" % (node.module or "", node.level))
            top_imports += [n.name for n in node.names]   # capture 'from . import arm' -> the name 'arm'
    joined = " ".join(top_imports).lower()
    for bad in forbidden_substr:
        assert bad not in joined, "top-level import pulls forbidden '%s': %s" % (bad, top_imports)
    # positive: the only non-stdlib top-level import is the sibling arm module
    assert any("arm" in t.lower() for t in top_imports)
