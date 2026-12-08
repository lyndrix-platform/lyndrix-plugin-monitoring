"""Outage lifecycle — MO-08: every path that drops a REPORTED outage emits
``monitoring:outage_recovered`` with a ``reason``. Fake clock, real service
against in-memory SQLite."""

from __future__ import annotations

import importlib.util
import pathlib

import pytest

_spec = importlib.util.spec_from_file_location(
    "_outage_base", pathlib.Path(__file__).with_name("test_outage_rule.py")
)
_o = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_o)
svc = _o.svc  # pytest fixtures
clock = _o.clock
NOW, MIN, HOST_CI, SVC_CI = _o.NOW, _o.MIN, _o.HOST_CI, _o.SVC_CI
_host, _service, _down, _up = _o._host, _o._service, _o._down, _o._up
_persisted, _recovered = _o._persisted, _o._recovered


def _reported(svc, clock, mid="host:b", **extra):
    """A host with a reported (persisted) outage; returns its outage_id."""
    _host(svc, mid, ci_id=HOST_CI, **extra)
    _down(svc, mid)
    svc.maintenance.evaluate_outages(now=NOW + 11 * MIN)
    assert len(_persisted(svc)) == 1
    clock["now"] = NOW + 20 * MIN
    return _persisted(svc)[0]["outage_id"]


def _drop(svc, how, mid):
    from app.model.models import AdminOverride, InventorySyncPayload, MonitorType, MonitorUpsert

    if how == "pause":
        svc.apply_admin_override(AdminOverride(monitor_id=mid, action="pause"))
    elif how == "disable":
        svc.upsert_monitor(MonitorUpsert(
            monitor_id=mid, name=mid, monitor_type=MonitorType.SERVER, target="10.0.0.1", address="10.0.0.1",
            host_name="b", ci_id=HOST_CI, owner_source="orchestrator_service", enabled=False,
        ), sync_scheduler=False)
    elif how == "delete":
        svc.delete_monitors("all")
    elif how == "reset":
        svc.clear_states_db()
    elif how == "inventory":
        svc.ingest_inventory_snapshot(InventorySyncPayload(
            owner_source="orchestrator_service", hosts=[{"host_name": "other", "address": "10.0.0.2"}],
        ))


@pytest.mark.parametrize("how,reason", [
    ("pause", "paused"), ("disable", "paused"), ("delete", "monitor_removed"),
    ("inventory", "monitor_removed"), ("reset", "reset"),
])
def test_dropping_a_reported_outage_emits_recovered_with_reason(svc, clock, how, reason):
    outage_id = _reported(svc, clock, owner_source="orchestrator_service")
    _drop(svc, how, "host:b")
    assert _recovered(svc) == [{
        "outage_id": outage_id,
        "ci_id": HOST_CI,
        "since": "2026-10-20T12:00:00Z",
        "recovered_at": "2026-10-20T12:20:00Z",
        "duration_s": 20 * 60,
        "reason": reason,
    }]
    assert svc.maintenance.list_outages() == []
    # emitted locally like every outage event — never bridged
    assert [c for t, _, c in svc.ctx.emits if t == "monitoring:outage_recovered"] == [False]


@pytest.mark.parametrize("how", ["pause", "disable", "delete", "reset"])
def test_an_unreported_outage_is_dropped_silently(svc, clock, how):
    _host(svc, "host:b", ci_id=HOST_CI, owner_source="orchestrator_service")
    _down(svc, "host:b")  # open, not yet reported
    _drop(svc, how, "host:b")
    assert _recovered(svc) == [] and svc.maintenance.list_outages() == []


def test_only_the_affected_monitor_is_closed(svc, clock):
    from app.model.models import AdminOverride

    outage_id = _reported(svc, clock)
    _host(svc, "host:other", ci_id=SVC_CI)
    _down(svc, "host:other")
    svc.maintenance.evaluate_outages(now=NOW + 40 * MIN)
    assert len(_persisted(svc)) == 2
    svc.apply_admin_override(AdminOverride(monitor_id="host:b", action="pause"))
    assert [r["outage_id"] for r in _recovered(svc)] == [outage_id]
    assert [o["monitor_id"] for o in svc.maintenance.list_outages()] == ["host:other"]


def test_retried_delete_emits_exactly_one_recovered(svc, clock):
    """A 1020 retry of the delete transaction must not duplicate the event."""
    _reported(svc, clock)

    class _Conflict(Exception):
        orig = type("E", (), {"args": (1213, "Deadlock found")})()

    real, state = svc._retrying, {"armed": True}

    def flaky(session, fn, *a, **kw):
        def attempt():
            result = fn()  # queues the event, commits …
            if state["armed"] and session.info.get("monitoring_events"):
                state["armed"] = False
                raise _Conflict()  # … pretend the commit lost a deadlock
            return result

        return real(session, attempt, *a, **kw)

    # the first attempt must not have committed: make the commit a no-op once
    from sqlalchemy.orm import Session

    real_commit = Session.commit
    calls = {"n": 0}

    def commit_once_lost(self):
        if state["armed"] and self.info.get("monitoring_events"):
            calls["n"] += 1
            return None
        return real_commit(self)

    Session.commit = commit_once_lost
    svc._retrying = flaky
    try:
        svc.delete_monitors("all")
    finally:
        svc._retrying = real
        Session.commit = real_commit
    assert calls["n"] == 1 and len(_recovered(svc)) == 1


# ── MO-09: outbox — an outage event survives a failed emit or a crash ─────────


def _outbox(svc):
    from app.model.models import OutageEventRecord

    with svc._session() as s:
        return [(r.topic.split(":")[1], r.attempts) for r in s.query(OutageEventRecord).order_by(OutageEventRecord.id)]


def _failing_emit(svc, failures):
    """Make ``ctx.emit`` raise for the next ``failures`` outage events."""
    real = svc.ctx.emit
    left = {"n": failures}

    def emit(topic, payload, cluster=False):
        if topic.startswith("monitoring:outage_") and left["n"] > 0:
            left["n"] -= 1
            raise RuntimeError("bus unavailable")
        return real(topic, payload, cluster=cluster)

    svc.ctx.emit = emit
    return left


def test_failed_emit_is_redelivered_on_a_later_evaluator_pass(svc, clock):
    mid = _host(svc, "host:o", ci_id=HOST_CI)
    _down(svc, mid)
    _failing_emit(svc, 1)
    mnt = svc.maintenance
    assert mnt.evaluate_outages(now=NOW + 10 * MIN)["persisted"] == 1
    assert _persisted(svc) == [] and _outbox(svc) == [("outage_persisted", 1)]
    assert mnt.list_outages()[0]["state"] == "persisted"  # the state change itself is durable

    mnt.evaluate_outages(now=NOW + 10 * MIN)  # same instant: the failed attempt still holds its claim
    assert _persisted(svc) == []
    mnt.evaluate_outages(now=NOW + 12 * MIN)
    assert len(_persisted(svc)) == 1 and _outbox(svc) == []
    mnt.evaluate_outages(now=NOW + 14 * MIN)
    assert len(_persisted(svc)) == 1  # delivered once, not again


def test_event_of_a_process_that_died_after_the_commit_is_delivered_by_the_evaluator(svc, clock, monkeypatch):
    outage_id = _reported(svc, clock)
    mnt = svc.maintenance
    with monkeypatch.context() as died:  # the process "dies" before emitting
        died.setattr(mnt, "flush_session_events", lambda session, now=None: 0)
        _up(svc, "host:b")
    assert _recovered(svc) == [] and _outbox(svc) == [("outage_recovered", 0)]
    clock["now"] = NOW + 21 * MIN
    mnt.outage_housekeeping()
    assert [r["outage_id"] for r in _recovered(svc)] == [outage_id] and _outbox(svc) == []


def test_recovered_never_overtakes_its_undelivered_persisted(svc, clock):
    mid = _host(svc, "host:p", ci_id=HOST_CI)
    _down(svc, mid)
    left = _failing_emit(svc, 1)
    mnt = svc.maintenance
    mnt.evaluate_outages(now=NOW + 10 * MIN)  # persisted: emit fails, stays in the outbox
    clock["now"] = NOW + 10 * MIN
    _up(svc, mid)  # recovery right behind it
    assert left["n"] == 0 and _persisted(svc) == [] and _recovered(svc) == []
    assert [t for t, _ in _outbox(svc)] == ["outage_persisted", "outage_recovered"]

    mnt.outage_housekeeping(NOW + 12 * MIN)
    order = [t for t, _ in svc.ctx.events if t.startswith("monitoring:outage_")]
    assert order == ["monitoring:outage_persisted", "monitoring:outage_recovered"] and _outbox(svc) == []


def test_a_row_claimed_by_another_instance_is_left_alone_until_the_claim_expires(svc, clock):
    from app.model.models import OutageEventRecord

    mid = _host(svc, "host:q", ci_id=HOST_CI)
    _down(svc, mid)
    _failing_emit(svc, 1)
    mnt = svc.maintenance
    mnt.evaluate_outages(now=NOW + 10 * MIN)
    with svc._session() as s:  # a peer is delivering it right now
        s.query(OutageEventRecord).update({OutageEventRecord.claimed_until: (NOW + 30 * MIN).replace(tzinfo=None)})
        s.commit()
    assert mnt.deliver_outbox(now=NOW + 20 * MIN) == 0 and _persisted(svc) == []
    assert mnt.deliver_outbox(now=NOW + 31 * MIN) == 1 and len(_persisted(svc)) == 1


def test_rolled_back_state_change_leaves_no_outbox_row(svc, clock):
    from app.model.models import MonitorRecord, MonitorState

    _reported(svc, clock)
    session = svc._rc_session()
    try:
        svc._store_heartbeat(session, session.get(MonitorRecord, "host:b"), MonitorState.UP, 1.0, None, "active_probe")
        session.rollback()
    finally:
        session.close()
    assert _outbox(svc) == [] and _recovered(svc) == []


def test_scheduled_job_delivers_the_outbox_even_when_nothing_is_due(svc, clock, monkeypatch):
    import asyncio

    outage_id = _reported(svc, clock)
    with monkeypatch.context() as died:
        died.setattr(svc.maintenance, "flush_session_events", lambda session, now=None: 0)
        _up(svc, "host:b")
    svc._probing = True
    clock["now"] = NOW + 25 * MIN
    asyncio.run(svc.evaluate_outages())  # emits from a worker thread, marshalled onto the loop
    assert [r["outage_id"] for r in _recovered(svc)] == [outage_id] and _outbox(svc) == []


def test_permanently_failing_event_is_dropped_after_the_attempt_limit(svc, clock):
    mid = _host(svc, "host:x", ci_id=HOST_CI)
    _down(svc, mid)
    _failing_emit(svc, 10 ** 6)
    mnt = svc.maintenance
    mnt.OUTBOX_MAX_ATTEMPTS = 3
    mnt.evaluate_outages(now=NOW + 10 * MIN)
    for minute in (12, 14, 16):
        mnt.deliver_outbox(now=NOW + minute * MIN)
    assert _outbox(svc) == [] and _persisted(svc) == []


# ── MO-10: parent-down suppression ────────────────────────────────────────────

WEB_CI = "44444444-4444-4444-8444-444444444444"
DB_CI = "55555555-5555-4555-8555-555555555555"


def _host_with_services(svc):
    host = _host(svc, "host:h", ci_id=HOST_CI)
    web = _service(svc, "service:h:web", "h", ci_id=WEB_CI, host_ci_id=HOST_CI)
    db = _service(svc, "service:h:db", "h", ci_id=DB_CI, host_ci_id=HOST_CI)
    shared = _service(svc, "service:h:legacy", "h")  # no own CI: borrows the host's
    svc.maintenance.reload()
    return host, [web, db, shared]


def test_host_down_opens_one_outage_and_lists_its_services(svc, clock):
    host, services = _host_with_services(svc)
    for mid in [host, *services]:
        _down(svc, mid)
    stats = svc.maintenance.evaluate_outages(now=NOW + 10 * MIN)
    assert stats["persisted"] == 1 and stats["held"] == 3
    persisted = _persisted(svc)
    assert [p["monitor_id"] for p in persisted] == [host]
    assert persisted[0]["affected"] == [
        {"monitor_id": "service:h:db", "name": "service:h:db", "ci_id": DB_CI},
        {"monitor_id": "service:h:legacy", "name": "service:h:legacy", "ci_id": HOST_CI},
        {"monitor_id": "service:h:web", "name": "service:h:web", "ci_id": WEB_CI},
    ]
    # still held on later passes while the host outage lasts
    assert svc.maintenance.evaluate_outages(now=NOW + 40 * MIN)["persisted"] == 0
    assert len(_persisted(svc)) == 1


def test_service_still_down_after_the_host_recovered_reports_on_its_own(svc, clock):
    host, services = _host_with_services(svc)
    web = services[0]
    for mid in [host, *services]:
        _down(svc, mid)
    mnt = svc.maintenance
    mnt.evaluate_outages(now=NOW + 10 * MIN)
    mnt.evaluate_outages(now=NOW + 30 * MIN)  # the evaluator keeps ticking while the host is down
    clock["now"] = NOW + 30 * MIN
    _up(svc, host)
    for mid in services[1:]:
        _up(svc, mid)  # db and legacy come back with the host, web does not
    assert len(_recovered(svc)) == 1  # the host's; held services never reported anything
    assert mnt.evaluate_outages(now=NOW + 39 * MIN)["persisted"] == 0  # clock restarted at host recovery
    assert mnt.evaluate_outages(now=NOW + 40 * MIN)["persisted"] == 1
    own = _persisted(svc)[-1]
    assert own["monitor_id"] == web and own["ci_id"] == WEB_CI and own["host_ci_id"] == HOST_CI
    assert own["since"] == "2026-10-20T12:00:00Z" and own["affected"] == []


def test_service_down_on_a_healthy_host_is_not_held(svc, clock):
    host, services = _host_with_services(svc)
    _up(svc, host)
    _down(svc, services[0])
    stats = svc.maintenance.evaluate_outages(now=NOW + 10 * MIN)
    assert stats["held"] == 0 and [p["monitor_id"] for p in _persisted(svc)] == [services[0]]


def test_services_are_not_held_when_host_outages_are_switched_off(svc, clock):
    host, services = _host_with_services(svc)
    svc.apply_settings({"outage_rules_enabled_host": "false"})
    for mid in [host, services[0]]:
        _down(svc, mid)
    stats = svc.maintenance.evaluate_outages(now=NOW + 10 * MIN)
    assert stats["held"] == 0 and [p["monitor_id"] for p in _persisted(svc)] == [services[0]]


def test_services_are_held_while_the_host_is_in_maintenance(svc, clock):
    host, services = _host_with_services(svc)
    _o._publish(svc, _o._item(HOST_CI, windows=[_o._once(NOW - MIN, NOW + 60 * MIN)]))
    for mid in [host, services[0]]:
        _down(svc, mid)  # the service CI itself has no window
    stats = svc.maintenance.evaluate_outages(now=NOW + 30 * MIN)
    assert stats["held"] == 1 and stats["suppressed"] == 1 and _persisted(svc) == []


# ── Windows a service inherits from its host ─────────────────────────────────


def test_service_on_a_healthy_host_is_silent_inside_the_windows_inherited_from_its_host(svc, clock):
    """The orchestrator (≥ 1.10) publishes a service with its own windows united
    with those of its host (``inherited_from: "host+own"``). The service CI's item
    is what counts here: inside the host's window no incident is created for the
    service although the host itself is up (so the parent-down rule does not hold
    it), and the same goes for its own window. A service whose item carries no
    host window (the host said ``inherit: false``) reports as usual."""
    host, services = _host_with_services(svc)
    web, db = services[0], services[1]
    host_window = _o._once(NOW - MIN, NOW + 30 * MIN)  # e.g. the nightly backup of the host
    own_window = _o._once(NOW + 60 * MIN, NOW + 90 * MIN)
    _o._publish(
        svc,
        _o._item(HOST_CI, windows=[host_window]),
        _o._item(
            WEB_CI, kind="service", windows=[own_window, host_window], inherited_from="host+own", host_ci_id=HOST_CI
        ),
        _o._item(DB_CI, kind="service", windows=[own_window], host_ci_id=HOST_CI),
    )
    mnt = svc.maintenance
    stored = {row["ci_id"]: row["inherited_from"] for row in mnt.store.list_windows(source="iac-orchestrator")}
    assert stored[WEB_CI] == "host+own" and stored[DB_CI] is None

    _up(svc, host)
    for mid in (web, db):
        _down(svc, mid)
    stats = mnt.evaluate_outages(now=NOW + 20 * MIN)  # inside the host's window
    assert stats["suppressed"] == 1 and stats["held"] == 0
    assert [p["monitor_id"] for p in _persisted(svc)] == [db], "only the service without the host's window reports"

    # The web service's clock starts when the window ends: silent until ten minutes after it.
    assert mnt.evaluate_outages(now=NOW + 39 * MIN)["persisted"] == 0
    assert mnt.evaluate_outages(now=NOW + 40 * MIN)["persisted"] == 1
    assert [p["monitor_id"] for p in _persisted(svc)] == [db, web]

    # Its own window counts as well.
    record = mnt._monitor_record(web)
    assert mnt.cache.state_for(record, NOW + 70 * MIN).active
    assert not mnt.cache.state_for(record, NOW + 50 * MIN).active


# ── Maintenance set by hand at the host covers its services (1.10.0) ─────────


def _states(svc, *mids):
    return {m["monitor_id"]: m["latest_state"] for m in svc.list_monitors() if m["monitor_id"] in mids}


def _decorated(svc, mid, now):
    record = svc.maintenance._monitor_record(mid)
    payload = {"monitor_id": mid}
    svc.maintenance.decorate(payload, record, {}, now)
    return payload


def test_manual_override_at_the_host_silences_its_services_while_the_host_is_up(svc, clock):
    """An operator starts maintenance for the host CI only (API, no monitor list)
    and restarts something on it: the host answers, its services do not. No
    incident for them while the override runs; their clock starts when it ends."""
    from app.model.models import OverrideCreate

    host, (web, db, legacy) = _host_with_services(svc)
    mnt = svc.maintenance
    mnt.create_override(OverrideCreate(ci_ids=[HOST_CI], minutes=30, reason="docker restart"))
    _up(svc, host)
    for mid in (web, db, legacy):
        _down(svc, mid)
    assert _states(svc, web, db, legacy) == {web: "MAINTENANCE", db: "MAINTENANCE", legacy: "MAINTENANCE"}

    stats = mnt.evaluate_outages(now=NOW + 20 * MIN)
    assert stats["suppressed"] == 3 and stats["held"] == 0 and _persisted(svc) == []

    shown = _decorated(svc, web, NOW + 20 * MIN)
    assert shown["in_maintenance"] is True and shown["maintenance_source"] == "override"
    assert shown["maintenance_from_host"] is True
    assert shown["maintenance_until"] == "2026-10-20T12:30:00Z"
    assert _decorated(svc, host, NOW + 20 * MIN)["maintenance_from_host"] is False
    assert [o["maintenance_from_host"] for o in mnt.list_outages()] == [True, True, False]  # db, web, legacy (host CI)

    # Ten minutes after the override ended, not ten minutes after the service went down.
    assert mnt.evaluate_outages(now=NOW + 39 * MIN)["persisted"] == 0
    assert mnt.evaluate_outages(now=NOW + 40 * MIN)["persisted"] == 3
    assert sorted(p["monitor_id"] for p in _persisted(svc)) == [db, legacy, web]
    assert _decorated(svc, web, NOW + 40 * MIN)["maintenance_from_host"] is False


def test_manual_host_override_ended_early_restarts_the_service_clock_after_the_linger(svc, clock):
    from app.model.models import OverrideCreate

    host, (web, _db, _legacy) = _host_with_services(svc)
    mnt = svc.maintenance
    created = mnt.create_override(OverrideCreate(ci_ids=[HOST_CI], minutes=120))
    _up(svc, host)
    _down(svc, web)
    clock["now"] = NOW + 10 * MIN
    assert mnt.end_manual_override(created["override_id"]) == "ended"  # lingers 15 min → 12:25
    assert mnt.evaluate_outages(now=NOW + 20 * MIN)["suppressed"] == 1
    assert mnt.evaluate_outages(now=NOW + 34 * MIN)["persisted"] == 0
    assert mnt.evaluate_outages(now=NOW + 35 * MIN)["persisted"] == 1
    assert [p["monitor_id"] for p in _persisted(svc)] == [web]


@pytest.mark.parametrize("target", ["ci", "host_monitor"])
def test_manual_window_at_the_host_silences_its_services_while_the_host_is_up(svc, clock, target):
    from app.model.models import WindowCreate

    host, (web, db, _legacy) = _host_with_services(svc)
    mnt = svc.maintenance
    window = _o._once(NOW - MIN, NOW + 30 * MIN)
    data = WindowCreate(ci_id=HOST_CI, windows=[window]) if target == "ci" else WindowCreate(monitor_id=host, windows=[window])
    mnt.create_manual_window(data)
    _up(svc, host)
    for mid in (web, db):
        _down(svc, mid)
    stats = mnt.evaluate_outages(now=NOW + 20 * MIN)
    assert stats["suppressed"] == 2 and stats["held"] == 0 and _persisted(svc) == []
    shown = _decorated(svc, web, NOW + 20 * MIN)
    assert shown["maintenance_source"] == "window" and shown["maintenance_from_host"] is True
    assert mnt.evaluate_outages(now=NOW + 39 * MIN)["persisted"] == 0
    assert mnt.evaluate_outages(now=NOW + 40 * MIN)["persisted"] == 2


def test_window_published_for_the_host_alone_does_not_silence_its_services(svc, clock):
    """Planned host windows come from a publisher. The orchestrator hands them to
    the services itself (``host+own``) — unless the host keeps them to itself
    (``inherit: false``). Monitoring must not undo that: a window stored for the
    host CI by a publisher leaves a service with its own CI reporting."""
    host, (web, _db, _legacy) = _host_with_services(svc)
    _o._publish(
        svc,
        _o._item(HOST_CI, windows=[_o._once(NOW - MIN, NOW + 60 * MIN)]),
        _o._item(WEB_CI, kind="service", windows=[], host_ci_id=HOST_CI),
    )
    mnt = svc.maintenance
    _up(svc, host)
    _down(svc, web)
    assert _states(svc, web) == {web: "DOWN"}
    stats = mnt.evaluate_outages(now=NOW + 10 * MIN)
    assert stats["suppressed"] == 0 and [p["monitor_id"] for p in _persisted(svc)] == [web]
    assert _decorated(svc, web, NOW + 10 * MIN)["maintenance_from_host"] is False


def test_published_override_naming_the_host_does_not_silence_its_other_services(svc, clock):
    """The orchestrator's deploy override lists the deployed service AND its host.
    Only that service (and the host itself) is in maintenance — the other
    services on the host keep reporting."""
    from core.api import maintenance as mw

    host, (web, db, _legacy) = _host_with_services(svc)
    mnt = svc.maintenance
    mnt.on_override_started({
        "override_id": "iac-job-7", "ci_ids": [DB_CI, HOST_CI], "until": mw.iso(NOW + 30 * MIN),
        "source": "iac-orchestrator", "started_at": mw.iso(NOW), "linger_minutes": 0,
    })
    _up(svc, host)
    for mid in (web, db):
        _down(svc, mid)
    stats = mnt.evaluate_outages(now=NOW + 10 * MIN)
    assert stats["suppressed"] == 1 and [p["monitor_id"] for p in _persisted(svc)] == [web]


def test_manual_maintenance_of_one_service_that_borrows_the_host_ci_stays_off_the_other_services(svc, clock):
    """A service without a CI of its own is stored under the host's ci_id. An
    override or window created for THAT monitor is not maintenance of the host:
    the services with their own CI keep reporting."""
    from app.model.models import OverrideCreate, WindowCreate

    host, (web, db, legacy) = _host_with_services(svc)
    mnt = svc.maintenance
    mnt.create_override(OverrideCreate(monitor_ids=[legacy], minutes=30))
    mnt.create_manual_window(WindowCreate(monitor_id=legacy, windows=[_o._once(NOW - MIN, NOW + 30 * MIN)]))
    _up(svc, host)
    for mid in (web, db, legacy):
        _down(svc, mid)
    stats = mnt.evaluate_outages(now=NOW + 10 * MIN)
    assert stats["suppressed"] == 1
    assert sorted(p["monitor_id"] for p in _persisted(svc)) == [db, web]


def test_manual_host_maintenance_reaches_a_service_added_afterwards(svc, clock):
    """The UI lists the host's monitors when the override is created; a service
    that appears later is covered through the host CI all the same."""
    from app.model.models import OverrideCreate

    host, (web, db, legacy) = _host_with_services(svc)
    mnt = svc.maintenance
    mnt.create_override(OverrideCreate(monitor_ids=[host, web, db, legacy], ci_ids=[HOST_CI, WEB_CI, DB_CI], minutes=30))
    late = _service(svc, "service:h:late", "h", ci_id=SVC_CI, host_ci_id=HOST_CI)
    _up(svc, host)
    _down(svc, late)
    assert _states(svc, late) == {late: "MAINTENANCE"}
    assert mnt.evaluate_outages(now=NOW + 20 * MIN)["suppressed"] == 1 and _persisted(svc) == []


def test_own_maintenance_of_a_service_is_not_reported_as_from_the_host(svc, clock):
    from app.model.models import OverrideCreate

    host, (web, _db, _legacy) = _host_with_services(svc)
    mnt = svc.maintenance
    mnt.create_override(OverrideCreate(ci_ids=[HOST_CI], minutes=30))
    mnt.create_override(OverrideCreate(ci_ids=[WEB_CI], minutes=60))
    shown = _decorated(svc, web, NOW + 10 * MIN)
    assert shown["in_maintenance"] is True and shown["maintenance_from_host"] is False
    assert shown["maintenance_until"] == "2026-10-20T13:00:00Z"
