"""Declarative monitoring opt-out (1.9.0): ``monitoring_enabled: false`` in the
inventory-sync service entry creates/keeps the monitor disabled and an admin
pause is not lifted by a later sync. Real service on in-memory SQLite."""

from __future__ import annotations

import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location(
    "_perf_base", pathlib.Path(__file__).with_name("test_perf_and_status.py")
)
_base = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_base)
svc = _base.svc  # pytest fixture

MID = "service:cicd-core:aac-renovate"


def _payload(rev, **extra):
    from app.model.models import InventorySyncPayload

    entry = {"host_name": "cicd-core", "service_name": "aac-renovate", "address": "10.0.0.7", **extra}
    return InventorySyncPayload(owner_source="orchestrator_service", source_revision=rev, hosts=[], services=[entry])


def _record(svc, mid=MID):
    from app.model.models import MonitorRecord

    with svc._session() as s:
        return s.get(MonitorRecord, mid)


def test_opt_out_creates_disabled_monitor(svc):
    svc.ingest_inventory_snapshot(_payload("r1", url="http://10.0.0.7:8080", monitoring_enabled=False))
    rec = _record(svc)
    assert rec.enabled is False and rec.latest_state == "PAUSED"


def test_absent_or_true_flag_keeps_monitoring_on(svc):
    svc.ingest_inventory_snapshot(_payload("r1", url="http://10.0.0.7:8080"))
    assert _record(svc).enabled is True
    svc.ingest_inventory_snapshot(_payload("r2", url="http://10.0.0.7:8080", monitoring_enabled=True))
    assert _record(svc).enabled is True


def test_flag_flip_disables_and_reenables(svc):
    svc.ingest_inventory_snapshot(_payload("r1", url="http://10.0.0.7:8080"))
    svc.ingest_inventory_snapshot(_payload("r2", url="http://10.0.0.7:8080", monitoring_enabled=False))
    assert _record(svc).enabled is False
    svc.ingest_inventory_snapshot(_payload("r3", url="http://10.0.0.7:8080"))
    assert _record(svc).enabled is True


def test_sync_does_not_lift_admin_pause_while_opted_out(svc):
    from app.model.models import AdminOverride

    svc.ingest_inventory_snapshot(_payload("r1", url="http://10.0.0.7:8080", monitoring_enabled=False))
    svc.apply_admin_override(AdminOverride(monitor_id=MID, action="pause"))
    svc.ingest_inventory_snapshot(_payload("r2", url="http://10.0.0.7:8080", monitoring_enabled=False))
    rec = _record(svc)
    assert rec.enabled is False and rec.is_admin_overridden is True


def test_without_flag_sync_still_resets_override(svc):
    """Unchanged legacy behaviour: no declarative flag → the sync owns the monitor."""
    from app.model.models import AdminOverride

    svc.ingest_inventory_snapshot(_payload("r1", url="http://10.0.0.7:8080"))
    svc.apply_admin_override(AdminOverride(monitor_id=MID, action="pause"))
    svc.ingest_inventory_snapshot(_payload("r2", url="http://10.0.0.7:8080"))
    rec = _record(svc)
    assert rec.is_admin_overridden is False and rec.enabled is True
