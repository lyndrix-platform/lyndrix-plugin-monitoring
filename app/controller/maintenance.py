"""Maintenance windows, overrides and the outage rule (1.7.0, core API >= 1.13).

Since 1.10.0 a service also follows the maintenance an operator set by hand at
its host (``HOST_MAINTENANCE_SOURCES``, ``MaintenanceCache.state_for``).

Three layers, all driven by ``MonitoringService``:

* :class:`MaintenanceStore` — the shared tables ``monitoring_maintenance_windows``,
  ``monitoring_overrides`` and ``monitoring_outages`` (READ COMMITTED sessions,
  1020/1205/1213 retries, idempotent writes).
* :class:`MaintenanceCache` — the per-instance in-memory view the probe hot path
  reads (``state_for``/``rule_for`` touch no database); reloaded after every
  write and when a peer announces ``monitoring:monitors_changed`` with
  ``reason == CHANGE_REASON``.
* :class:`MaintenanceManager` — the bus handlers, the manual-window/override
  operations of the API, the outage bookkeeping inside the heartbeat
  transaction and the 60 s outage evaluator.

Contract: ``lyndrix-core/features/maintenance-windows/00-ergebnis-p0.md`` §3/§4
and ``core.api.maintenance``. ``maintenance:*`` and ``monitoring:outage_*`` are
emitted **locally** (no ``cluster=True``); cache invalidation of the peers runs
over the plugin's own ``monitoring:monitors_changed`` broadcast.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, overload

from sqlalchemy.exc import IntegrityError

from core.api import maintenance as mw

from ..model.models import (
    MaintenanceOverrideRecord,
    MaintenanceWindowRecord,
    MonitorRecord,
    MonitorState,
    MonitorType,
    OutageEventRecord,
    OutageRecord,
    OverrideCreate,
    WindowCreate,
    _utc_now,
)

#: ``source`` of windows/overrides created in this plugin's UI/API.
MANUAL_SOURCE = "monitoring"
#: Sources whose maintenance AT A HOST also covers the services on that host
#: (see ``MaintenanceCache.state_for``). Only what an operator set here by hand:
#: windows a publisher plans for a host reach its services through that
#: publisher (the orchestrator unites them per service unless the host says
#: ``inherit: false``), and a deploy override of the orchestrator names the host
#: CI for every single service deploy — applying those to the whole host would
#: silence all its services each time one of them is deployed.
HOST_MAINTENANCE_SOURCES = frozenset({MANUAL_SOURCE})
#: ``reason`` of the ``monitoring:monitors_changed`` broadcast that tells the
#: peers to reload their maintenance cache (``"maintenance"`` already means
#: "destructive maintenance ran, reload your probe jobs").
CHANGE_REASON = "maintenance_windows"
# Floor for the cap on overrides that arrive over the bus (see on_override_started).
BUS_OVERRIDE_MIN_CAP_MINUTES = 24 * 60
#: Kinds with a dedicated on/off setting; every other kind is governed by
#: ``outage_rules_disabled_kinds`` (kinds are open, decision A).
SWITCHED_KINDS = ("hypervisor", "host", "service", "container")

OUTAGE_OPEN = "open"
OUTAGE_PERSISTED = "persisted"
OUTAGE_RECOVERED = "recovered"

#: ``reason`` of ``monitoring:outage_recovered`` (additive payload field): the
#: monitor answered again, or the reported outage was dropped for another cause
#: — a consumer must close its incident either way (MO-08).
RECOVERY_RECOVERED = "recovered"
RECOVERY_PAUSED = "paused"
RECOVERY_REMOVED = "monitor_removed"
RECOVERY_RESET = "reset"


# --------------------------------------------------------------------------- #
# Time helpers — tables hold naive UTC, core.api.maintenance wants aware UTC
# --------------------------------------------------------------------------- #


@overload
def aware(value: datetime) -> datetime: ...


@overload
def aware(value: None) -> None: ...


def aware(value: Optional[datetime]) -> Optional[datetime]:
    """Naive (UTC wall time) → aware UTC; aware → converted to UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@overload
def naive(value: datetime) -> datetime: ...


@overload
def naive(value: None) -> None: ...


def naive(value: Optional[datetime]) -> Optional[datetime]:
    """Aware → naive UTC wall time for storage; naive passes through."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0)


def _iso(value: Optional[datetime]) -> Optional[str]:
    return mw.iso(aware(value)) if value is not None else None


def _loads(raw: Optional[str], default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        number = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


# --------------------------------------------------------------------------- #
# Settings (manifest settings_schema, applied by MonitoringService.apply_settings)
# --------------------------------------------------------------------------- #


@dataclass
class MaintenanceSettings:
    outage_rules_enabled: bool = True
    kind_switches: Dict[str, bool] = field(
        default_factory=lambda: {
            "hypervisor": True,
            "host": True,
            "service": True,
            "container": False,
        }
    )
    disabled_kinds: frozenset = frozenset()
    default_offline_minutes: int = 10
    default_severity: str = "high"
    default_auto_resolve: bool = True
    override_default_minutes: int = 60
    override_max_minutes: int = mw.DEFAULT_MAX_OVERRIDE_MINUTES
    override_linger_minutes: int = mw.DEFAULT_LINGER_MINUTES

    @classmethod
    def from_values(cls, values: Dict[str, Any]) -> "MaintenanceSettings":
        base = cls()
        switches = {
            kind: _as_bool(
                values.get(f"outage_rules_enabled_{kind}"), base.kind_switches[kind]
            )
            for kind in SWITCHED_KINDS
        }
        raw_disabled = values.get("outage_rules_disabled_kinds") or ""
        if isinstance(raw_disabled, (list, tuple, set)):
            raw_disabled = ",".join(str(k) for k in raw_disabled)
        disabled = frozenset(
            k.strip().lower()
            for k in str(raw_disabled).split(",")
            if k.strip() and mw.is_valid_kind(k.strip().lower())
        )
        severity = (
            str(values.get("outage_default_severity") or base.default_severity)
            .strip()
            .lower()
        )
        if severity not in mw.SEVERITIES:
            severity = base.default_severity
        max_minutes = _as_int(
            values.get("override_max_minutes"),
            base.override_max_minutes,
            1,
            7 * 24 * 60,
        )
        return cls(
            outage_rules_enabled=_as_bool(values.get("outage_rules_enabled"), True),
            kind_switches=switches,
            disabled_kinds=disabled,
            default_offline_minutes=_as_int(
                values.get("outage_default_offline_minutes"), 10, 0, 7 * 24 * 60
            ),
            default_severity=severity,
            default_auto_resolve=_as_bool(
                values.get("outage_default_auto_resolve"), True
            ),
            override_default_minutes=min(
                max_minutes,
                _as_int(
                    values.get("override_default_minutes"),
                    base.override_default_minutes,
                    1,
                    7 * 24 * 60,
                ),
            ),
            override_max_minutes=max_minutes,
            override_linger_minutes=_as_int(
                values.get("override_linger_minutes"),
                base.override_linger_minutes,
                0,
                24 * 60,
            ),
        )

    def kind_enabled(self, kind: str) -> bool:
        """Emergency switches: known kinds have their own toggle, every other
        kind is silent only when listed in ``outage_rules_disabled_kinds``."""
        if not self.outage_rules_enabled:
            return False
        if kind in self.kind_switches:
            return self.kind_switches[kind]
        return kind not in self.disabled_kinds

    def default_rule(self) -> mw.IncidentRule:
        return mw.IncidentRule(
            enabled=self.default_offline_minutes > 0,
            offline_minutes=self.default_offline_minutes,
            severity=self.default_severity,
            auto_resolve=self.default_auto_resolve,
        )


# --------------------------------------------------------------------------- #
# Item normalisation (maintenance:windows_published)
# --------------------------------------------------------------------------- #


def normalize_item(item: Any, *, log=None) -> Optional[Dict[str, Any]]:
    """Validate one published item; returns the row values or None (logged).

    An item without ``ci_id`` or with an invalid kind/window is skipped — one bad
    item never fails the publish. Unknown fields are ignored (newer emitters).
    """
    if not isinstance(item, dict):
        return None
    ci_id = item.get("ci_id")
    if not isinstance(ci_id, str) or not ci_id.strip():
        return None
    ci_id = ci_id.strip()[:36]
    kind = str(item.get("kind") or "generic").strip().lower()
    if not mw.is_valid_kind(kind):
        if log:
            log.warning(
                f"State Monitoring: windows_published item {ci_id} has invalid kind {kind!r} — skipped."
            )
        return None
    try:
        windows = mw.to_dicts(mw.parse_windows(item.get("windows") or []))
    except mw.MaintenanceError as exc:
        if log:
            log.warning(
                f"State Monitoring: windows_published item {ci_id}: {exc} — skipped."
            )
        return None
    incidents = None
    raw_incidents = item.get("incidents")
    if raw_incidents is not None:
        try:
            rule = mw.parse_incident_rule(raw_incidents)
            incidents = mw.rule_to_dict(rule) if rule else None
        except mw.MaintenanceError as exc:
            if log:
                log.warning(
                    f"State Monitoring: windows_published item {ci_id}: incidents ignored ({exc})."
                )
    inherited = item.get("inherited_from")
    deploy_policy = item.get("deploy_policy")
    host_ci_id = item.get("host_ci_id")
    return {
        "ci_id": ci_id,
        "kind": kind,
        "name": str(item.get("name") or ci_id)[:255],
        "host_ci_id": str(host_ci_id)[:36] if host_ci_id else None,
        "windows": windows,
        "inherited_from": str(inherited)[:32] if inherited else None,
        "incidents": incidents,
        "deploy_policy": (
            str(deploy_policy)[:16] if deploy_policy in mw.DEPLOY_POLICIES else None
        ),
    }


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #


class MaintenanceStore:
    """Persistence for windows, overrides and outages. Every method opens its own
    READ COMMITTED session (``MonitoringService._rc_session``) and retries short
    write transactions on MariaDB 1020/1205/1213 (``MonitoringService._retrying``).
    An IntegrityError on insert means "a peer wrote the same row" and is accepted."""

    def __init__(self, service):
        self.svc = service

    # -- helpers ---------------------------------------------------------------

    def _session(self):
        return self.svc._rc_session()

    @staticmethod
    def window_to_dict(row: MaintenanceWindowRecord) -> Dict[str, Any]:
        return {
            "id": row.id,
            "ci_id": row.ci_id,
            "monitor_id": row.monitor_id,
            "source": row.source,
            "kind": row.kind,
            "name": row.name,
            "host_ci_id": row.host_ci_id,
            "windows": _loads(row.windows_json, []),
            "inherited_from": row.inherited_from,
            "incidents": _loads(row.incidents_json, None),
            "deploy_policy": row.deploy_policy,
            "note": row.note,
            "updated_at": _iso(row.updated_at),
        }

    @staticmethod
    def override_to_dict(row: MaintenanceOverrideRecord) -> Dict[str, Any]:
        return {
            "override_id": row.override_id,
            "source": row.source,
            "ci_ids": _loads(row.ci_ids_json, []),
            "monitor_ids": _loads(row.monitor_ids_json, []) or [],
            "until": _iso(row.until),
            "started_at": _iso(row.started_at),
            "ended_at": _iso(row.ended_at),
            "linger_minutes": int(row.linger_minutes or 0),
            "reason": row.reason or "",
        }

    @staticmethod
    def override_from_row(row: MaintenanceOverrideRecord) -> mw.Override:
        return mw.Override(
            override_id=row.override_id,
            ci_ids=tuple(str(c) for c in _loads(row.ci_ids_json, [])),
            until=aware(row.until),
            started_at=aware(row.started_at),
            ended_at=aware(row.ended_at),
            linger_minutes=int(row.linger_minutes or 0),
            reason=row.reason or "",
            source=row.source or "",
        )

    @staticmethod
    def outage_to_dict(row: OutageRecord) -> Dict[str, Any]:
        return {
            "monitor_id": row.monitor_id,
            "outage_id": row.outage_id,
            "ci_id": row.ci_id,
            "down_since": _iso(row.down_since),
            "suppressed_until": _iso(row.suppressed_until),
            "state": row.state,
            "persisted_at": _iso(row.persisted_at),
            "recovered_at": _iso(row.recovered_at),
            "rule": _loads(row.rule_json, None),
            "error": row.error,
        }

    # -- windows ---------------------------------------------------------------

    def replace_windows(self, source: str, items: Sequence[Dict[str, Any]]) -> int:
        """``replaces: true`` — drop every row of ``source`` and insert ``items``
        (already normalised) in ONE transaction. Duplicate ci_ids within one
        publish: the last item wins."""
        session = self._session()
        if session is None:
            return 0
        by_ci: Dict[str, Dict[str, Any]] = {it["ci_id"]: it for it in items}
        try:

            def _write() -> int:
                session.query(MaintenanceWindowRecord).filter(
                    MaintenanceWindowRecord.source == source
                ).delete(synchronize_session=False)
                now = naive(_utc_now())
                for it in by_ci.values():
                    session.add(self._row_from_item(source, it, now))
                session.commit()
                return len(by_ci)

            try:
                return self.svc._retrying(session, _write)
            except IntegrityError:
                session.rollback()  # a peer replaced the same source concurrently
                return 0
        finally:
            session.close()

    def upsert_items(self, source: str, items: Sequence[Dict[str, Any]]) -> int:
        """``replaces: false`` — update/insert per ci_id, keep the rest."""
        session = self._session()
        if session is None:
            return 0
        try:
            count = 0
            for it in items:

                def _write(it=it) -> None:
                    row = (
                        session.query(MaintenanceWindowRecord)
                        .filter(
                            MaintenanceWindowRecord.source == source,
                            MaintenanceWindowRecord.ci_id == it["ci_id"],
                            MaintenanceWindowRecord.monitor_id.is_(None),
                        )
                        .first()
                    )
                    now = naive(_utc_now())
                    if row is None:
                        session.add(self._row_from_item(source, it, now))
                    else:
                        self._apply_item(row, it, now)
                    session.commit()

                try:
                    self.svc._retrying(session, _write)
                    count += 1
                except IntegrityError:
                    session.rollback()
            return count
        finally:
            session.close()

    @staticmethod
    def _row_from_item(
        source: str, it: Dict[str, Any], now: datetime
    ) -> MaintenanceWindowRecord:
        row = MaintenanceWindowRecord(
            source=source, ci_id=it["ci_id"], monitor_id=it.get("monitor_id")
        )
        MaintenanceStore._apply_item(row, it, now)
        return row

    @staticmethod
    def _apply_item(
        row: MaintenanceWindowRecord, it: Dict[str, Any], now: datetime
    ) -> None:
        row.kind = it.get("kind") or "generic"
        row.name = it.get("name") or row.ci_id or row.monitor_id or ""
        row.host_ci_id = it.get("host_ci_id")
        row.windows_json = json.dumps(it.get("windows") or [], sort_keys=True)
        row.inherited_from = it.get("inherited_from")
        row.incidents_json = (
            json.dumps(it["incidents"], sort_keys=True) if it.get("incidents") else None
        )
        row.deploy_policy = it.get("deploy_policy")
        row.note = it.get("note")
        row.updated_at = now

    def add_manual_window(
        self,
        *,
        ci_id: Optional[str],
        monitor_id: Optional[str],
        windows: List[Dict[str, Any]],
        note: Optional[str],
        kind: str,
        name: str,
        host_ci_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """One manual row per target (``source="monitoring"``, ci_id/monitor_id);
        a second POST for the same target appends its windows to that row."""
        session = self._session()
        if session is None:
            raise RuntimeError("Database unavailable")
        try:
            result: Dict[str, Any] = {}

            def _write() -> None:
                nonlocal result
                row = (
                    session.query(MaintenanceWindowRecord)
                    .filter(
                        MaintenanceWindowRecord.source == MANUAL_SOURCE,
                        (
                            MaintenanceWindowRecord.ci_id.is_(None)
                            if ci_id is None
                            else MaintenanceWindowRecord.ci_id == ci_id
                        ),
                        (
                            MaintenanceWindowRecord.monitor_id.is_(None)
                            if monitor_id is None
                            else MaintenanceWindowRecord.monitor_id == monitor_id
                        ),
                    )
                    .first()
                )
                now = naive(_utc_now())
                if row is None:
                    row = MaintenanceWindowRecord(
                        source=MANUAL_SOURCE, ci_id=ci_id, monitor_id=monitor_id
                    )
                    session.add(row)
                    merged = list(windows)
                else:
                    existing = _loads(row.windows_json, [])
                    seen = {json.dumps(w, sort_keys=True) for w in existing}
                    merged = existing + [
                        w for w in windows if json.dumps(w, sort_keys=True) not in seen
                    ]
                self._apply_item(
                    row,
                    {
                        "kind": kind,
                        "name": name,
                        "host_ci_id": host_ci_id,
                        "windows": merged,
                        "note": note if note is not None else row.note,
                    },
                    now,
                )
                session.commit()
                session.refresh(row)
                result = self.window_to_dict(row)

            self.svc._retrying(session, _write)
            return result
        finally:
            session.close()

    def delete_window(self, window_id: int) -> str:
        """Returns ``deleted`` | ``missing`` | ``foreign`` (only manual rows may go)."""
        session = self._session()
        if session is None:
            raise RuntimeError("Database unavailable")
        try:
            row = session.get(MaintenanceWindowRecord, window_id)
            if row is None:
                return "missing"
            if row.source != MANUAL_SOURCE:
                return "foreign"

            def _write() -> None:
                session.query(MaintenanceWindowRecord).filter(
                    MaintenanceWindowRecord.id == window_id
                ).delete(synchronize_session=False)
                session.commit()

            self.svc._retrying(session, _write)
            return "deleted"
        finally:
            session.close()

    def list_windows(
        self,
        *,
        ci_id: Optional[str] = None,
        monitor_id: Optional[str] = None,
        source: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        session = self._session()
        if session is None:
            return []
        try:
            q = session.query(MaintenanceWindowRecord)
            if ci_id:
                q = q.filter(MaintenanceWindowRecord.ci_id == ci_id)
            if monitor_id:
                q = q.filter(MaintenanceWindowRecord.monitor_id == monitor_id)
            if source:
                q = q.filter(MaintenanceWindowRecord.source == source)
            rows = q.order_by(
                MaintenanceWindowRecord.source, MaintenanceWindowRecord.name
            ).all()
            return [self.window_to_dict(r) for r in rows]
        finally:
            session.close()

    # -- overrides -------------------------------------------------------------

    def upsert_override(
        self, override: mw.Override, monitor_ids: Sequence[str] = ()
    ) -> None:
        """Insert or update by ``override_id`` (idempotent for replayed events)."""
        session = self._session()
        if session is None:
            raise RuntimeError("Database unavailable")
        try:

            def _write() -> None:
                row = session.get(MaintenanceOverrideRecord, override.override_id)
                if row is None:
                    row = MaintenanceOverrideRecord(override_id=override.override_id)
                    session.add(row)
                row.source = override.source or ""
                row.ci_ids_json = json.dumps(list(override.ci_ids))
                if monitor_ids or row.monitor_ids_json is None:
                    row.monitor_ids_json = json.dumps(list(monitor_ids))
                row.until = naive(override.until)
                row.started_at = naive(override.started_at)
                if override.ended_at is not None:
                    row.ended_at = naive(override.ended_at)
                row.linger_minutes = int(override.linger_minutes)
                row.reason = override.reason or ""
                row.updated_at = naive(_utc_now())
                session.commit()

            try:
                self.svc._retrying(session, _write)
            except IntegrityError:
                session.rollback()
                self.svc._retrying(session, _write)  # the peer's insert won → update it
        finally:
            session.close()

    def end_override(
        self, override_id: str, ended_at: datetime, linger_minutes: Optional[int]
    ) -> bool:
        session = self._session()
        if session is None:
            raise RuntimeError("Database unavailable")
        try:
            row = session.get(MaintenanceOverrideRecord, override_id)
            if row is None:
                return False

            def _write() -> None:
                row.ended_at = naive(ended_at)
                if linger_minutes is not None:
                    row.linger_minutes = int(linger_minutes)
                row.updated_at = naive(_utc_now())
                session.commit()

            self.svc._retrying(session, _write)
            return True
        finally:
            session.close()

    def get_override(self, override_id: str) -> Optional[Dict[str, Any]]:
        session = self._session()
        if session is None:
            return None
        try:
            row = session.get(MaintenanceOverrideRecord, override_id)
            return self.override_to_dict(row) if row else None
        finally:
            session.close()

    def list_override_rows(self) -> List[MaintenanceOverrideRecord]:
        session = self._session()
        if session is None:
            return []
        try:
            rows = (
                session.query(MaintenanceOverrideRecord)
                .order_by(MaintenanceOverrideRecord.started_at.desc())
                .all()
            )
            session.expunge_all()
            return rows
        finally:
            session.close()

    def purge_expired(self, now: datetime, grace: timedelta = timedelta(days=1)) -> int:
        """Delete overrides whose effective end lies more than ``grace`` in the past."""
        session = self._session()
        if session is None:
            return 0
        try:
            cutoff = aware(now) - grace
            rows = session.query(MaintenanceOverrideRecord).all()
            stale = [
                r.override_id
                for r in rows
                if mw.override_until(self.override_from_row(r)) < cutoff
            ]
            if not stale:
                return 0

            def _write() -> None:
                session.query(MaintenanceOverrideRecord).filter(
                    MaintenanceOverrideRecord.override_id.in_(stale)
                ).delete(synchronize_session=False)
                session.commit()

            self.svc._retrying(session, _write)
            return len(stale)
        finally:
            session.close()

    # -- outages ---------------------------------------------------------------

    def outage_rows(
        self, states: Iterable[str] = (OUTAGE_OPEN, OUTAGE_PERSISTED)
    ) -> List[OutageRecord]:
        session = self._session()
        if session is None:
            return []
        try:
            rows = (
                session.query(OutageRecord)
                .filter(OutageRecord.state.in_(list(states)))
                .all()
            )
            session.expunge_all()
            return rows
        finally:
            session.close()

    def outage_map(self) -> Dict[str, Dict[str, Any]]:
        return {r.monitor_id: self.outage_to_dict(r) for r in self.outage_rows()}

    @staticmethod
    def delete_outages_in(session, monitor_ids: Optional[Sequence[str]]) -> int:
        """Delete outage rows inside the caller's transaction (``None`` = all)."""
        q = session.query(OutageRecord)
        if monitor_ids is not None:
            if not monitor_ids:
                return 0
            q = q.filter(OutageRecord.monitor_id.in_(list(monitor_ids)))
        return int(q.delete(synchronize_session=False) or 0)

    # -- snapshot for the cache --------------------------------------------------

    def load_snapshot(
        self,
    ) -> Tuple[
        List[MaintenanceWindowRecord],
        List[MaintenanceOverrideRecord],
        Dict[str, str],
        Dict[str, str],
    ]:
        """``(windows, overrides, host_ci, host_monitor_ci)`` — ``host_ci`` maps a
        host name, ``host_monitor_ci`` the id of a host (``server``) monitor to
        the CI of that host."""
        session = self._session()
        if session is None:
            return [], [], {}, {}
        try:
            windows = session.query(MaintenanceWindowRecord).all()
            overrides = session.query(MaintenanceOverrideRecord).all()
            hosts = (
                session.query(
                    MonitorRecord.monitor_id, MonitorRecord.host_name, MonitorRecord.ci_id
                )
                .filter(
                    MonitorRecord.monitor_type == MonitorType.SERVER.value,
                    MonitorRecord.ci_id.isnot(None),
                )
                .all()
            )
            host_ci = {host_name: ci_id for _mid, host_name, ci_id in hosts if host_name}
            host_monitor_ci = {monitor_id: ci_id for monitor_id, _host, ci_id in hosts}
            session.expunge_all()
            return windows, overrides, host_ci, host_monitor_ci
        finally:
            session.close()


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #


#: Memo key of one evaluated state: the monitor id (only when the monitor has
#: windows/overrides of its own), its ci_id, and the host ci_id when the host's
#: manual maintenance is part of the evaluation.
_MemoKey = Tuple[Optional[str], Optional[str], Optional[str]]


def _attrs(
    record: Any,
) -> Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str]]:
    """``(monitor_id, ci_id, host_ci_id, host_name, monitor_type)`` from an ORM
    record, a scheduler snapshot or a serialised dict."""
    if isinstance(record, dict):
        get = record.get
    else:

        def get(key, default=None):
            return getattr(record, key, default)

    return (
        str(get("monitor_id") or ""),
        get("ci_id") or None,
        get("host_ci_id") or None,
        get("host_name") or None,
        get("monitor_type") or None,
    )


class MaintenanceCache:
    """In-memory evaluation state of one instance. ``reload()`` reads the shared
    tables (off the loop); every lookup afterwards is pure Python."""

    def __init__(self, store: MaintenanceStore, log=None):
        self.store = store
        self.log = log
        self.settings = MaintenanceSettings()
        self._windows_by_ci: Dict[str, List[mw.Schedule]] = {}
        self._windows_by_monitor: Dict[str, List[mw.Schedule]] = {}
        self._overrides_by_ci: Dict[str, List[mw.Override]] = {}
        self._overrides_by_monitor: Dict[str, List[mw.Override]] = {}
        self._overrides: List[mw.Override] = []
        self._rules_by_ci: Dict[str, mw.IncidentRule] = {}
        self._kind_by_ci: Dict[str, str] = {}
        self._name_by_ci: Dict[str, str] = {}
        self._host_ci: Dict[str, str] = {}
        # Maintenance set by hand at a host itself (HOST_MAINTENANCE_SOURCES), by
        # host ci_id — what the services on that host follow; see state_for.
        self._host_windows_by_ci: Dict[str, List[mw.Schedule]] = {}
        self._host_overrides_by_ci: Dict[str, List[mw.Override]] = {}
        self.loaded_at: float = 0.0
        self.generation = 0
        # (monitor-level key, ci_id, host ci_id) → (computed_at, valid_until, state); see _evaluate.
        self._state_memo: Dict[_MemoKey, Tuple[datetime, datetime, mw.MaintenanceState]] = {}

    # -- loading -----------------------------------------------------------------

    def reload(self) -> None:
        windows, overrides, host_ci, host_monitor_ci = self.store.load_snapshot()
        by_ci: Dict[str, List[mw.Schedule]] = {}
        by_monitor: Dict[str, List[mw.Schedule]] = {}
        host_windows: Dict[str, List[mw.Schedule]] = {}
        host_overrides: Dict[str, List[mw.Override]] = {}

        def targets_host(ci_id: str, monitor_ids: Sequence[str]) -> bool:
            """A manual row names ``ci_id`` either directly (no monitor) or through
            the monitors it was created for. It is maintenance of the HOST only
            when one of those is the host monitor itself: a service without a CI
            of its own borrows the host's ci_id, and maintenance set for that one
            service must not spread to every other service on the host."""
            return not monitor_ids or any(
                host_monitor_ci.get(mid) == ci_id for mid in monitor_ids
            )

        rules: Dict[str, mw.IncidentRule] = {}
        kinds: Dict[str, str] = {}
        names: Dict[str, str] = {}
        # Published sources first so a manual row never overrides their kind/rule.
        for row in sorted(windows, key=lambda r: r.source == MANUAL_SOURCE):
            try:
                schedules = mw.parse_windows(_loads(row.windows_json, []))
            except mw.MaintenanceError as exc:
                if self.log:
                    self.log.warning(
                        f"State Monitoring: stored window row {row.id} unreadable ({exc}) — ignored."
                    )
                continue
            if row.ci_id:
                by_ci.setdefault(row.ci_id, []).extend(schedules)
                if row.source in HOST_MAINTENANCE_SOURCES and targets_host(
                    row.ci_id, [row.monitor_id] if row.monitor_id else []
                ):
                    host_windows.setdefault(row.ci_id, []).extend(schedules)
                if row.ci_id not in kinds or row.source != MANUAL_SOURCE:
                    kinds[row.ci_id] = row.kind or "generic"
                    names[row.ci_id] = row.name or row.ci_id
                if (
                    row.incidents_json
                    and row.source != MANUAL_SOURCE
                    and row.ci_id not in rules
                ):
                    try:
                        rule = mw.parse_incident_rule(_loads(row.incidents_json, None))
                        if rule is not None:
                            rules[row.ci_id] = rule
                    except mw.MaintenanceError:
                        pass
            if row.monitor_id:
                by_monitor.setdefault(row.monitor_id, []).extend(schedules)
        now = mw.utcnow()
        ov_all: List[mw.Override] = []
        ov_ci: Dict[str, List[mw.Override]] = {}
        ov_monitor: Dict[str, List[mw.Override]] = {}
        for row in overrides:
            try:
                ov = self.store.override_from_row(row)
            except Exception:  # defensive: never let one bad row poison the cache
                continue
            if mw.override_until(ov) <= now:
                continue  # expired — purge_expired removes it eventually
            ov_all.append(ov)
            monitor_ids = [str(mid) for mid in _loads(row.monitor_ids_json, []) or []]
            for ci in ov.ci_ids:
                ov_ci.setdefault(ci, []).append(ov)
                if ov.source in HOST_MAINTENANCE_SOURCES and targets_host(ci, monitor_ids):
                    host_overrides.setdefault(ci, []).append(ov)
            for mid in monitor_ids:
                ov_monitor.setdefault(mid, []).append(ov)
        # Swap atomically (plain attribute assignment; readers run under the GIL).
        self._windows_by_ci, self._windows_by_monitor = by_ci, by_monitor
        self._overrides, self._overrides_by_ci, self._overrides_by_monitor = (
            ov_all,
            ov_ci,
            ov_monitor,
        )
        self._rules_by_ci, self._kind_by_ci, self._name_by_ci = rules, kinds, names
        self._host_ci = dict(host_ci)
        self._host_windows_by_ci, self._host_overrides_by_ci = host_windows, host_overrides
        self._state_memo = {}  # everything below was computed from the old tables
        self.loaded_at = time.monotonic()
        self.generation += 1

    def reload_if_stale(self, max_age_seconds: float) -> bool:
        if time.monotonic() - self.loaded_at >= max_age_seconds:
            self.reload()
            return True
        return False

    def note_monitor(self, record: Any) -> None:
        """Keep the host → ci map current after a single upsert (no full reload)."""
        monitor_id, ci_id, _host_ci_id, host_name, monitor_type = _attrs(record)
        if monitor_type == MonitorType.SERVER.value and host_name:
            if ci_id:
                self._host_ci[host_name] = ci_id
            else:
                self._host_ci.pop(host_name, None)

    # -- lookups ---------------------------------------------------------------

    @property
    def active_overrides(self) -> List[mw.Override]:
        return list(self._overrides)

    def resolve_ci(self, record: Any) -> Tuple[Optional[str], Optional[str]]:
        """``(ci_id, host_ci_id)`` of a monitor. A service monitor without its own
        ci_id borrows the ci_id of its host monitor (``host:<host_name>``) — the
        pre-P2 bridge; its host_ci_id is then None (it IS the host)."""
        _monitor_id, ci_id, host_ci_id, host_name, monitor_type = _attrs(record)
        is_host = monitor_type == MonitorType.SERVER.value
        if is_host:
            return ci_id, None
        host_ci = host_ci_id or (self._host_ci.get(host_name) if host_name else None)
        if ci_id:
            return ci_id, host_ci
        return host_ci, None

    def kind_for(self, record: Any, ci_id: Optional[str] = None) -> str:
        """Kind from the published windows of the CI, else derived from the
        monitor type (``server`` → ``host``, anything else → ``service``)."""
        if ci_id is None:
            ci_id, _ = self.resolve_ci(record)
        if ci_id and ci_id in self._kind_by_ci:
            return self._kind_by_ci[ci_id]
        _mid, _ci, _hci, _host, monitor_type = _attrs(record)
        return "host" if monitor_type == MonitorType.SERVER.value else "service"

    def name_for_ci(self, ci_id: str) -> Optional[str]:
        return self._name_by_ci.get(ci_id)

    def kind_by_ci(self, ci_id: Optional[str]) -> Optional[str]:
        """Kind a publisher declared for the CI, None when nobody published it."""
        return self._kind_by_ci.get(ci_id) if ci_id else None

    def overrides_for_ci(self, ci_id: Optional[str]) -> List[mw.Override]:
        return list(self._overrides_by_ci.get(ci_id, [])) if ci_id else []

    def windows_for_ci(self, ci_id: Optional[str]) -> List[mw.Schedule]:
        return list(self._windows_by_ci.get(ci_id, [])) if ci_id else []

    #: How long one evaluated state is reused. ``mw.effective_state`` walks every
    #: window occurrence up to the horizon — 0.1 ms for a weekly window, ~200 ms
    #: for a dense cron — and used to run per monitor on every dashboard read,
    #: every DOWN heartbeat and every evaluator row (MO-12). Monitors sharing a
    #: CI now share one evaluation per TTL.
    STATE_TTL_SECONDS = 60

    def state_for(self, record: Any, now: datetime) -> mw.MaintenanceState:
        """Effective maintenance state of one monitor: its own manual windows and
        overrides (by monitor_id), those of its (effective) CI and — for a
        service — the maintenance an operator set by hand at its host
        (``_host_part``).

        Memoised, see ``_evaluate``."""
        key, schedules, overrides = self._own_part(record)
        host_ci_id, host_schedules, host_overrides = self._host_part(record)
        if host_ci_id:
            key = (key[0], key[1], host_ci_id)
            schedules = schedules + host_schedules
            overrides = overrides + host_overrides
        return self._evaluate(key, schedules, overrides, aware(now))

    def from_host(self, record: Any, now: datetime) -> bool:
        """True while the monitor is in maintenance ONLY because of its host:
        nothing of its own (monitor, CI) is active, the manual maintenance of the
        host is. Additive information for the read APIs — ``state_for`` keeps
        returning the plain ``window``/``override`` source."""
        host_ci_id, _schedules, _overrides = self._host_part(record)
        if not host_ci_id or not self.state_for(record, now).active:
            return False
        key, schedules, overrides = self._own_part(record)
        return not self._evaluate(key, schedules, overrides, aware(now)).active

    def _own_part(
        self, record: Any
    ) -> Tuple[_MemoKey, List[mw.Schedule], List[mw.Override]]:
        """Windows/overrides at the monitor itself and at its (effective) CI,
        with the memo key of exactly that set."""
        monitor_id, *_rest = _attrs(record)
        ci_id, _host_ci_id = self.resolve_ci(record)
        own_schedules = self._windows_by_monitor.get(monitor_id, ())
        own_overrides = self._overrides_by_monitor.get(monitor_id, ())
        schedules = list(own_schedules)
        overrides = list(own_overrides)
        if ci_id:
            schedules.extend(self._windows_by_ci.get(ci_id, ()))
            overrides.extend(self._overrides_by_ci.get(ci_id, ()))
        key = (monitor_id if (own_schedules or own_overrides) else None, ci_id, None)
        return key, schedules, overrides

    def _host_part(
        self, record: Any
    ) -> Tuple[Optional[str], List[mw.Schedule], List[mw.Override]]:
        """``(host_ci_id, schedules, overrides)`` a service takes over from its
        host: manual windows and manual overrides set at the host itself
        (``HOST_MAINTENANCE_SOURCES``). ``host_ci_id`` is None when there is
        nothing to take over — the monitor is the host, has no host CI apart from
        its own, or the host has no such maintenance.

        Deliberately NOT the windows a publisher stored for the host: the
        orchestrator hands a host's planned windows to its services itself, and
        only there a host can keep them to itself (``inherit: false``). A
        service WITHOUT a ci_id of its own is not handled here either — it
        borrows the host's ci_id and so follows everything stored for it."""
        ci_id, host_ci_id = self.resolve_ci(record)
        if not host_ci_id or host_ci_id == ci_id:
            return None, [], []
        schedules = self._host_windows_by_ci.get(host_ci_id)
        overrides = self._host_overrides_by_ci.get(host_ci_id)
        if not schedules and not overrides:
            return None, [], []
        return host_ci_id, list(schedules or ()), list(overrides or ())

    def _evaluate(
        self,
        key: _MemoKey,
        schedules: List[mw.Schedule],
        overrides: List[mw.Override],
        now: datetime,
    ) -> mw.MaintenanceState:
        """``mw.effective_state`` with a memo per ``key`` (monitors sharing a CI
        and a host share one evaluation). An entry is reused only for a later
        ``now`` that lies before both the TTL and the next known transition (end
        of the running window, start of the next one, start of a future
        override), so a reused state is never stale; ``reload()`` drops the memo
        when the tables changed."""
        if not schedules and not overrides:
            return mw.MaintenanceState(False, None, None, None, None)
        memo = self._state_memo
        hit = memo.get(key)
        if hit is not None and hit[0] <= now < hit[1]:
            return hit[2]
        state = mw.effective_state(schedules, overrides, now)
        valid_until = now + timedelta(seconds=self.STATE_TTL_SECONDS)
        transitions = [state.until if state.active else state.next_start]
        transitions.extend(o.started_at for o in overrides if o.started_at > now)
        for moment in transitions:
            if moment is not None and now < moment < valid_until:
                valid_until = moment
        memo[key] = (now, valid_until, state)
        return state

    def rule_for(self, record: Any) -> Optional[mw.IncidentRule]:
        """Incident rule cascade: rule published for the service CI → rule of the
        host CI → settings default of the kind. Emergency switches apply here.
        None = no outage events for this monitor."""
        ci_id, host_ci_id = self.resolve_ci(record)
        kind = self.kind_for(record, ci_id)
        if not self.settings.kind_enabled(kind):
            return None
        rule: Optional[mw.IncidentRule] = None
        if ci_id and ci_id in self._rules_by_ci:
            rule = self._rules_by_ci[ci_id]
        elif host_ci_id and host_ci_id in self._rules_by_ci:
            rule = self._rules_by_ci[host_ci_id]
        else:
            rule = self.settings.default_rule()
        if not rule.enabled or rule.offline_minutes <= 0:
            return None
        return rule


# --------------------------------------------------------------------------- #
# Manager — bus handlers, API operations, outage clock
# --------------------------------------------------------------------------- #


class MaintenanceManager:
    """Owns the store and the cache; called by ``MonitoringService``."""

    OUTAGE_JOB_ID = "monitoring:outages"
    OUTAGE_INTERVAL_SECONDS = 60
    #: Safety net: the cache re-reads the tables at least this often even when
    #: every change event was missed (e.g. the plugin was loaded late).
    CACHE_MAX_AGE_SECONDS = 300

    def __init__(self, service):
        self.svc = service
        self.store = MaintenanceStore(service)
        self.cache = MaintenanceCache(self.store, log=getattr(service.ctx, "log", None))
        self._warned_no_ci: set = set()

    @property
    def log(self):
        return self.svc.ctx.log

    @property
    def settings(self) -> MaintenanceSettings:
        return self.cache.settings

    def apply_settings(self, values: Dict[str, Any]) -> None:
        self.cache.settings = MaintenanceSettings.from_values(values or {})

    # -- cache invalidation ------------------------------------------------------

    def reload(self) -> None:
        """Sync: re-read the tables (call off the loop)."""
        self.cache.reload()
        self.svc._view_cache.clear()

    def after_local_change(self) -> None:
        """Something was written here: refresh the local cache and tell the peers
        (own cluster broadcast; the ``maintenance:*`` events themselves stay local)."""
        self.reload()
        try:
            # Windows/overrides just changed: bring the outage clocks in line now
            # (an override that ended early must not keep suppressing until its
            # original end — MO-02); the evaluator repeats this every minute.
            self.refresh_suppression()
        except Exception as exc:
            self.log.debug(f"State Monitoring: outage clock refresh skipped: {exc}")
        self.svc._emit_cluster(
            "monitoring:monitors_changed",
            {
                "reason": CHANGE_REASON,
                "count": None,
                "instance_id": getattr(self.svc.ctx, "instance_id", None),
            },
        )

    # -- bus handlers (run in to_thread workers) ------------------------------------

    def on_windows_published(self, payload: Optional[Dict[str, Any]]) -> int:
        payload = payload or {}
        source = payload.get("source")
        if not isinstance(source, str) or not source.strip():
            return 0
        source = source.strip()[:64]
        if source == MANUAL_SOURCE:
            return 0  # our own publish — already persisted
        items = [
            normalize_item(it, log=self.log) for it in (payload.get("items") or [])
        ]
        valid = [it for it in items if it is not None]
        # Replacing is opt-in: a publisher that forgets the flag (or a bug in an
        # unrelated plugin using someone else's source name) must not wipe that
        # source's earlier windows (MO-17).
        if payload.get("replaces") is True:
            n = self.store.replace_windows(source, valid)
        else:
            n = self.store.upsert_items(source, valid)
        self.after_local_change()
        self.log.info(
            f"State Monitoring: maintenance windows from '{source}' — {n} item(s) stored."
        )
        return n

    def on_override_started(self, payload: Optional[Dict[str, Any]]) -> bool:
        payload = payload or {}
        if payload.get("source") == MANUAL_SOURCE:
            return False
        override = mw.override_from_payload(payload)
        # Manual overrides are capped at override_max_minutes; bus overrides get a
        # generous cap of their own so a publisher bug (no end, until=2099) cannot
        # silence a CI's outages indefinitely (MO-17).
        cap = timedelta(minutes=max(self.settings.override_max_minutes, BUS_OVERRIDE_MIN_CAP_MINUTES))
        if override.until > override.started_at + cap:
            self.log.warning(
                f"State Monitoring: override '{override.override_id}' from "
                f"'{override.source or '?'}' ends after {cap} — capped."
            )
            override = replace(override, until=override.started_at + cap)
        self.store.upsert_override(override)
        self.after_local_change()
        return True

    def on_override_ended(self, payload: Optional[Dict[str, Any]]) -> bool:
        payload = payload or {}
        if payload.get("source") == MANUAL_SOURCE:
            return False
        override_id = payload.get("override_id")
        if not isinstance(override_id, str) or not override_id:
            return False
        ended_raw = payload.get("ended_at")
        ended_at = mw.parse_iso(ended_raw) if ended_raw else mw.utcnow()
        linger = payload.get("linger_minutes")
        linger_minutes = (
            int(linger)
            if isinstance(linger, (int, float, str)) and str(linger).strip()
            else None
        )
        changed = self.store.end_override(override_id, ended_at, linger_minutes)
        if changed:
            self.after_local_change()
        return changed

    def on_peer_change(self, payload: Optional[Dict[str, Any]]) -> bool:
        """``monitoring:monitors_changed`` from a peer with ``reason == CHANGE_REASON``."""
        if (payload or {}).get("reason") != CHANGE_REASON:
            return False
        self.reload()
        return True

    # -- manual windows (API) -------------------------------------------------------

    def _monitor_record(self, monitor_id: str) -> Optional[MonitorRecord]:
        session = self.svc._session()
        if session is None:
            raise RuntimeError("Database unavailable")
        try:
            row = self.svc._get_monitor(session, monitor_id)
            if row is not None:
                session.expunge(row)
            return row
        finally:
            session.close()

    def create_manual_window(self, data: WindowCreate) -> Dict[str, Any]:
        if not data.ci_id and not data.monitor_id:
            raise ValueError("ci_id or monitor_id is required")
        errors = mw.validate_windows(data.windows, default_tz="UTC")
        if errors:
            raise ValueError("; ".join(errors))
        schedules = mw.parse_windows(data.windows, default_tz="UTC")
        self._reject_endless_cron(schedules)
        windows = mw.to_dicts(schedules)
        ci_id = data.ci_id.strip() if data.ci_id else None
        monitor_id = data.monitor_id.strip() if data.monitor_id else None
        host_ci_id = None
        if monitor_id:
            record = self._monitor_record(monitor_id)
            if record is None:
                raise KeyError(monitor_id)
            resolved_ci, host_ci_id = self.cache.resolve_ci(record)
            ci_id = ci_id or resolved_ci
            kind = self.cache.kind_for(record, ci_id)
            name = record.name or monitor_id
        else:
            kind = self.cache.kind_by_ci(ci_id) or "generic"
            name = (self.cache.name_for_ci(ci_id) if ci_id else None) or ci_id or ""
        row = self.store.add_manual_window(
            ci_id=ci_id,
            monitor_id=monitor_id,
            windows=windows,
            note=data.note,
            kind=kind,
            name=name,
            host_ci_id=host_ci_id,
        )
        self.publish_manual_windows()
        self.after_local_change()
        return row

    #: A cron window that is still running this far ahead has no gap at all.
    ENDLESS_CRON_PROBE = timedelta(days=31)

    @classmethod
    def _reject_endless_cron(cls, schedules: Sequence[mw.Schedule]) -> None:
        """A cron window whose duration reaches the next firing (``*/15`` for 30
        minutes) never ends: it is a permanent pause that also makes every
        evaluation walk thousands of occurrences and report a made-up end 30
        days ahead (MO-12). Refused with a clear message; a pause is what the
        monitor's pause action or an override is for."""
        now = mw.utcnow()
        for schedule in schedules:
            if not isinstance(schedule, mw.CronSchedule):
                continue
            running = mw.next_window([schedule], now, horizon=cls.ENDLESS_CRON_PROBE)
            endless = running is not None and running.start <= now and running.end >= now + cls.ENDLESS_CRON_PROBE
            if not endless:
                # Cores with ``MaintenanceState.open_ended`` (≥ 1.12) stop
                # coalescing after a bounded chain, so ``running.end`` is only a
                # lower bound there and never reaches the probe horizon. The
                # flag is the authoritative "no gap" answer on those cores.
                endless = bool(getattr(mw.effective_state([schedule], [], now), "open_ended", False))
            if endless:
                raise ValueError(
                    f"cron window '{schedule.expr}' with duration_minutes={schedule.duration_minutes} never ends "
                    "(the duration reaches the next firing) — shorten the duration, or pause the monitor / "
                    "use an override instead"
                )

    def delete_manual_window(self, window_id: int) -> str:
        status = self.store.delete_window(window_id)
        if status == "deleted":
            self.publish_manual_windows()
            self.after_local_change()
        return status

    def publish_manual_windows(self) -> Dict[str, Any]:
        """Tell the registry/server manager about our manual windows (local emit,
        ``source: "monitoring"``; our own handler ignores it). Rows without a
        ci_id stay local — the contract has no item without one."""
        items: Dict[str, Dict[str, Any]] = {}
        for row in self.store.list_windows(source=MANUAL_SOURCE):
            ci_id = row.get("ci_id")
            if not ci_id:
                continue
            item = items.setdefault(
                ci_id,
                {
                    "ci_id": ci_id,
                    "kind": row.get("kind") or "generic",
                    "name": row.get("name") or ci_id,
                    "host_ci_id": row.get("host_ci_id"),
                    "windows": [],
                    "inherited_from": None,
                },
            )
            seen = {json.dumps(w, sort_keys=True) for w in item["windows"]}
            item["windows"].extend(
                w
                for w in row.get("windows") or []
                if json.dumps(w, sort_keys=True) not in seen
            )
        payload = {
            "source": MANUAL_SOURCE,
            "published_at": mw.iso(mw.utcnow()),
            "replaces": True,
            "items": list(items.values()),
        }
        self.svc._emit(mw.TOPIC_WINDOWS_PUBLISHED, payload)
        return payload

    def list_windows(
        self,
        *,
        ci_id: Optional[str] = None,
        monitor_id: Optional[str] = None,
        source: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        now = mw.utcnow()
        out = []
        for row in self.store.list_windows(
            ci_id=ci_id, monitor_id=monitor_id, source=source
        ):
            try:
                schedules = mw.parse_windows(row.get("windows") or [])
                state = mw.effective_state(
                    schedules, self.cache.overrides_for_ci(row.get("ci_id")), now
                )
                row["effective"] = self._state_dict(state)
            except mw.MaintenanceError as exc:
                row["effective"] = {"error": str(exc)}
            out.append(row)
        return out

    @staticmethod
    def _state_dict(state: mw.MaintenanceState) -> Dict[str, Any]:
        return {
            "active": state.active,
            "until": mw.iso(state.until) if state.until else None,
            "source": state.source,
            "next_start": mw.iso(state.next_start) if state.next_start else None,
            "note": state.note,
        }

    # -- manual overrides (API) ------------------------------------------------------

    def create_override(self, data: OverrideCreate) -> Dict[str, Any]:
        ci_ids = {c.strip() for c in data.ci_ids if isinstance(c, str) and c.strip()}
        monitor_ids = [
            m.strip() for m in data.monitor_ids if isinstance(m, str) and m.strip()
        ]
        if not ci_ids and not monitor_ids:
            raise ValueError("ci_ids or monitor_ids is required")
        for mid in monitor_ids:
            record = self._monitor_record(mid)
            if record is None:
                raise KeyError(mid)
            resolved, _host = self.cache.resolve_ci(record)
            if resolved:
                ci_ids.add(resolved)
        settings = self.settings
        minutes = data.minutes or settings.override_default_minutes
        minutes = max(1, min(int(minutes), settings.override_max_minutes))
        now = mw.utcnow()
        override = mw.Override(
            override_id=f"mon-{uuid.uuid4()}",
            ci_ids=tuple(sorted(ci_ids)),
            until=now + timedelta(minutes=minutes),
            started_at=now,
            ended_at=None,
            linger_minutes=settings.override_linger_minutes,
            reason=(data.reason or "").strip(),
            source=MANUAL_SOURCE,
        )
        self.store.upsert_override(override, monitor_ids=monitor_ids)
        self.svc._emit(
            mw.TOPIC_OVERRIDE_STARTED,
            {
                "override_id": override.override_id,
                "ci_ids": list(override.ci_ids),
                "until": mw.iso(override.until),
                "reason": override.reason,
                "source": MANUAL_SOURCE,
                "started_at": mw.iso(override.started_at),
                "linger_minutes": override.linger_minutes,
            },
        )
        self.after_local_change()
        result = self.store.get_override(override.override_id) or {}
        result["active"] = True
        result["until_effective"] = mw.iso(override.until)
        return result

    def end_manual_override(self, override_id: str) -> str:
        """Returns ``ended`` | ``missing`` | ``foreign``."""
        current = self.store.get_override(override_id)
        if current is None:
            return "missing"
        if current.get("source") != MANUAL_SOURCE:
            return "foreign"
        now = mw.utcnow()
        linger = self.settings.override_linger_minutes
        self.store.end_override(override_id, now, linger)
        self.svc._emit(
            mw.TOPIC_OVERRIDE_ENDED,
            {
                "override_id": override_id,
                "source": MANUAL_SOURCE,
                "ended_at": mw.iso(now),
                "linger_minutes": linger,
            },
        )
        self.after_local_change()
        return "ended"

    def list_overrides(self, *, active_only: bool = False) -> Dict[str, Any]:
        now = mw.utcnow()
        items = []
        for row in self.store.list_override_rows():
            ov = self.store.override_from_row(row)
            active = mw.override_active(ov, now)
            if active_only and not active:
                continue
            item = self.store.override_to_dict(row)
            item["active"] = active
            item["until_effective"] = mw.iso(mw.override_until(ov))
            item["own"] = row.source == MANUAL_SOURCE
            item["ci_names"] = [self.cache.name_for_ci(c) or c for c in item["ci_ids"]]
            items.append(item)
        s = self.settings
        return {
            "items": items,
            "defaults": {
                "default_minutes": s.override_default_minutes,
                "max_minutes": s.override_max_minutes,
                "linger_minutes": s.override_linger_minutes,
            },
        }

    # -- outage bookkeeping inside the heartbeat transaction ---------------------------

    def track_outage(
        self,
        session,
        record: MonitorRecord,
        effective: MonitorState,
        now: datetime,
        ms: Optional[mw.MaintenanceState],
        error_message: Optional[str],
    ) -> None:
        """Keep ``monitoring_outages`` consistent with the heartbeat being written
        (same transaction, no phantoms). Recovery events are queued on
        ``session.info["monitoring_events"]`` and emitted by the caller after
        ``commit()``."""
        now_naive = naive(aware(now))
        row = session.get(OutageRecord, record.monitor_id)
        if effective in (MonitorState.DOWN, MonitorState.MAINTENANCE):
            in_maintenance = ms is not None and ms.active
            suppressed = self.suppression_mark(ms, aware(now)) if in_maintenance else None
            if row is None or row.state == OUTAGE_RECOVERED:
                if row is not None:
                    session.delete(row)
                    session.flush()
                ci_id, _host_ci = self.cache.resolve_ci(record)
                session.add(
                    OutageRecord(
                        monitor_id=record.monitor_id,
                        ci_id=ci_id,
                        down_since=now_naive,
                        suppressed_until=suppressed,
                        state=OUTAGE_OPEN,
                        error=error_message,
                        updated_at=now_naive,
                    )
                )
                return
            if row.state == OUTAGE_OPEN:
                if in_maintenance:
                    # Always the CURRENT bound — it may move back when an override
                    # ended early or a window was shortened (MO-02).
                    row.suppressed_until = suppressed
                elif row.suppressed_until is not None and naive(row.suppressed_until) > now_naive:
                    # DOWN outside maintenance although the stored bound is still
                    # ahead: that maintenance is over, the clock counts from now.
                    row.suppressed_until = now_naive
            row.error = error_message
            row.updated_at = now_naive
            return
        if effective != MonitorState.UP or row is None:
            return  # UNKNOWN/PAUSED neither open nor close an outage here
        if row.state == OUTAGE_PERSISTED:
            # Conditional update = exactly-once recovery event even if two
            # instances store the same passive UP concurrently.
            n = (
                session.query(OutageRecord)
                .filter(
                    OutageRecord.monitor_id == record.monitor_id,
                    OutageRecord.state == OUTAGE_PERSISTED,
                )
                .update(
                    {
                        OutageRecord.state: OUTAGE_RECOVERED,
                        OutageRecord.recovered_at: now_naive,
                        OutageRecord.updated_at: now_naive,
                    },
                    synchronize_session=False,
                )
            )
            if n == 1 and row.outage_id and row.ci_id:
                self.queue_event(
                    session,
                    mw.TOPIC_OUTAGE_RECOVERED,
                    self.recovered_payload(row, aware(now), RECOVERY_RECOVERED),
                )
        session.query(OutageRecord).filter(
            OutageRecord.monitor_id == record.monitor_id
        ).delete(synchronize_session=False)

    @staticmethod
    def recovered_payload(row: OutageRecord, now: datetime, reason: str) -> Dict[str, Any]:
        since = aware(row.down_since)
        return {
            "outage_id": row.outage_id,
            "ci_id": row.ci_id,
            "since": mw.iso(since),
            "recovered_at": mw.iso(now),
            "duration_s": max(0, int((now - since).total_seconds())),
            "reason": reason,
        }

    @staticmethod
    def queue_event(session, topic: str, payload: Dict[str, Any]) -> None:
        """Write an outage event to the outbox inside the caller's transaction
        (it exists exactly when the state change committed) and remember it on
        the session; ``flush_session_events`` delivers it right after the commit."""
        session.add(
            OutageEventRecord(
                topic=topic,
                outage_id=str(payload.get("outage_id") or "")[:128],
                payload_json=json.dumps(payload, sort_keys=True),
                attempts=0,
                created_at=naive(mw.utcnow()),
            )
        )
        session.info.setdefault("monitoring_events", []).append((topic, payload))

    def close_outages(
        self,
        session,
        monitor_ids: Optional[Sequence[str]],
        reason: str,
        now: Optional[datetime] = None,
    ) -> int:
        """Drop the outage clocks of ``monitor_ids`` (``None`` = all) inside the
        caller's transaction. A REPORTED outage is closed with
        ``monitoring:outage_recovered`` (``reason`` says why) — pausing, deleting
        or resetting a monitor used to delete the row silently and the ITSM
        incident stayed open forever (MO-08). Returns the rows removed."""
        if monitor_ids is not None and not monitor_ids:
            return 0
        now_aware = aware(now) if now is not None else mw.utcnow()
        q = session.query(OutageRecord).filter(OutageRecord.state == OUTAGE_PERSISTED)
        if monitor_ids is not None:
            q = q.filter(OutageRecord.monitor_id.in_(list(monitor_ids)))
        for row in q.all():
            if row.outage_id and row.ci_id:
                self.queue_event(
                    session, mw.TOPIC_OUTAGE_RECOVERED, self.recovered_payload(row, now_aware, reason)
                )
        return self.store.delete_outages_in(session, monitor_ids)

    def flush_session_events(self, session, now: Optional[datetime] = None) -> int:
        """Deliver the events queued on ``session`` — call after ``commit()``.
        Whatever cannot be emitted now stays in the outbox for the evaluator."""
        events = session.info.pop("monitoring_events", None) or []
        if not events:
            return 0
        outage_ids = sorted({str(payload.get("outage_id") or "") for _topic, payload in events})
        try:
            return self.deliver_outbox(outage_ids=outage_ids, now=now)
        except Exception as exc:  # the state change is committed; delivery is retried
            self.log.warning(f"State Monitoring: outage event delivery deferred: {type(exc).__name__}: {exc}")
            return 0

    # -- outbox delivery ------------------------------------------------------------------

    #: How long a delivery attempt owns a row; a crashed or failed attempt is
    #: retried by the evaluator once this has passed.
    OUTBOX_CLAIM_SECONDS = 60
    OUTBOX_BATCH = 200
    #: An event that could not be emitted this often is dropped with an error
    #: log (a permanent fault, e.g. an undeclared topic) instead of looping forever.
    OUTBOX_MAX_ATTEMPTS = 60

    def deliver_outbox(self, outage_ids: Optional[Sequence[str]] = None, now: Optional[datetime] = None) -> int:
        """Emit pending outage events in the order they were written; returns the
        number delivered. Sync — call off the loop.

        Each row is claimed with a conditional UPDATE (one deliverer at a time),
        emitted, and deleted only after the emit succeeded. A row that cannot be
        claimed or emitted blocks the later events of the same outage in this
        run, so ``outage_recovered`` never overtakes its ``outage_persisted``."""
        now_naive = naive(aware(now) if now is not None else mw.utcnow())
        session = self.svc._rc_session()
        if session is None:
            return 0
        delivered = 0
        try:
            q = session.query(
                OutageEventRecord.id, OutageEventRecord.topic, OutageEventRecord.outage_id,
                OutageEventRecord.payload_json, OutageEventRecord.attempts,
            )
            if outage_ids is not None:
                if not outage_ids:
                    return 0
                q = q.filter(OutageEventRecord.outage_id.in_(list(outage_ids)))
            pending = q.order_by(OutageEventRecord.id).limit(self.OUTBOX_BATCH).all()
            session.commit()
            blocked: Set[str] = set()
            for event_id, topic, outage_id, payload_json, attempts in pending:
                if outage_id in blocked:
                    continue

                def _claim(event_id=event_id) -> int:
                    n = (
                        session.query(OutageEventRecord)
                        .filter(
                            OutageEventRecord.id == event_id,
                            OutageEventRecord.claimed_until.is_(None)
                            | (OutageEventRecord.claimed_until <= now_naive),
                        )
                        .update(
                            {
                                OutageEventRecord.claimed_until: now_naive
                                + timedelta(seconds=self.OUTBOX_CLAIM_SECONDS),
                                OutageEventRecord.attempts: OutageEventRecord.attempts + 1,
                            },
                            synchronize_session=False,
                        )
                    )
                    session.commit()
                    return int(n or 0)

                def _done(event_id=event_id) -> None:
                    session.query(OutageEventRecord).filter(OutageEventRecord.id == event_id).delete(
                        synchronize_session=False
                    )
                    session.commit()

                if self.svc._retrying(session, _claim) != 1:
                    blocked.add(outage_id)  # another instance delivers it right now
                    continue
                payload = _loads(payload_json, None)
                if not isinstance(payload, dict):
                    self.log.error(f"State Monitoring: outage event {event_id} unreadable — dropped.")
                    self.svc._retrying(session, _done)
                    continue
                if self.svc._emit_checked(topic, payload):
                    self.svc._retrying(session, _done)
                    delivered += 1
                elif int(attempts or 0) + 1 >= self.OUTBOX_MAX_ATTEMPTS:
                    self.log.error(
                        f"State Monitoring: {topic} for outage {outage_id} could not be emitted "
                        f"after {self.OUTBOX_MAX_ATTEMPTS} attempts — dropped."
                    )
                    self.svc._retrying(session, _done)
                else:
                    blocked.add(outage_id)  # keeps its claim as back-off; retried later
            return delivered
        finally:
            session.close()

    def outage_housekeeping(self, now: Optional[datetime] = None) -> None:
        """Once per evaluator pass on the housekeeping instance: deliver what is
        left in the outbox and purge long-expired overrides. Never raises."""
        if not self.svc.housekeeping_here():
            return
        now_aware = aware(now) if now is not None else mw.utcnow()
        try:
            self.deliver_outbox(now=now_aware)
        except Exception as exc:
            self.log.warning(f"State Monitoring: outbox delivery failed: {type(exc).__name__}: {exc}")
        try:
            self.store.purge_expired(now_aware)
        except Exception as exc:  # housekeeping only — never fail the evaluation
            self.log.debug(f"State Monitoring: override purge skipped: {exc}")

    # -- outage evaluator (60 s job on the probing instance) ----------------------------

    def _evaluates(self, monitor_id: str) -> bool:
        """Lease mode: the prober evaluates everything. Sharded: the owner of the
        monitor, plus the housekeeping worker for rows whose monitor is in no shard
        (left behind by a shard change or a deleted monitor)."""
        svc = self.svc
        if svc.owns(monitor_id):
            return True
        if svc.is_sharded and monitor_id not in svc._shard_universe:
            return svc.housekeeping_here()
        return False

    #: Fallback for cores without ``MaintenanceState.open_ended`` (≤ 1.11.1): an
    #: end further ahead than this is not stored as the suppression bound. Those
    #: cores report ``now + 30 d`` for a window without a gap — an invented end.
    #: No stored bound is needed for correctness: while the maintenance is active
    #: the clock is simply re-marked on every evaluation.
    SUPPRESS_STORE_HORIZON = timedelta(days=7)

    @classmethod
    def suppression_mark(cls, ms: mw.MaintenanceState, now: datetime) -> datetime:
        """Value of ``suppressed_until`` (naive UTC) while maintenance is active:
        its end when that is known and plausible, otherwise ``now`` — "still in
        maintenance at this instant, look again on the next evaluation".

        Newer cores flag a window that never pauses with ``open_ended`` (its
        ``until`` is then only a lower bound); never store such an end."""
        until = ms.until
        if (
            until is None
            or getattr(ms, "open_ended", False)
            or until - now > cls.SUPPRESS_STORE_HORIZON
        ):
            return naive(now)
        return naive(until)

    def _sync_suppression(
        self,
        session,
        monitor_id: str,
        ms: mw.MaintenanceState,
        suppressed_until: Optional[datetime],
        now_aware: datetime,
    ) -> Optional[datetime]:
        """Recompute ``suppressed_until`` of an OPEN outage from the CURRENT
        maintenance state and store it when it changed (it can shrink). Returns
        the value to use (aware UTC)."""
        if ms.active:
            target: Optional[datetime] = self.suppression_mark(ms, now_aware)
        elif suppressed_until is not None and suppressed_until > now_aware:
            # Not in maintenance, yet the stored bound lies ahead: the override
            # ended early or the window was shortened/deleted. Count from now.
            target = naive(now_aware)
        else:
            return suppressed_until
        return self._store_suppressed(session, monitor_id, target, suppressed_until, now_aware)

    def _store_suppressed(
        self,
        session,
        monitor_id: str,
        target: datetime,
        suppressed_until: Optional[datetime],
        now_aware: datetime,
    ) -> datetime:
        """Write ``suppressed_until = target`` (naive UTC) on an OPEN outage
        unless it already holds that value; returns it as aware UTC."""
        if suppressed_until is not None and naive(suppressed_until) == target:
            return suppressed_until

        def _write() -> None:
            session.query(OutageRecord).filter(
                OutageRecord.monitor_id == monitor_id,
                OutageRecord.state == OUTAGE_OPEN,
            ).update(
                {
                    OutageRecord.suppressed_until: target,
                    OutageRecord.updated_at: naive(now_aware),
                },
                synchronize_session=False,
            )
            session.commit()

        self.svc._retrying(session, _write)
        return aware(target)

    def refresh_suppression(self, now: Optional[datetime] = None) -> int:
        """Sync: re-derive ``suppressed_until`` of every open outage from the
        current windows/overrides. Called right after they changed (any
        instance) — idempotent, so it does not matter who else does it too."""
        now_aware = aware(now) if now is not None else mw.utcnow()
        session = self.svc._rc_session()
        if session is None:
            return 0
        changed = 0
        try:
            pending = [
                (r.monitor_id, aware(r.suppressed_until))
                for r in session.query(OutageRecord).filter(OutageRecord.state == OUTAGE_OPEN).all()
            ]
            session.expunge_all()
            for monitor_id, suppressed_until in pending:
                record = self.svc._get_monitor(session, monitor_id)
                if record is None:
                    continue
                ms = self.cache.state_for(record, now_aware)
                session.expunge(record)  # the write below commits; keep nothing to refresh
                if self._sync_suppression(session, monitor_id, ms, suppressed_until, now_aware) != suppressed_until:
                    changed += 1
            return changed
        finally:
            session.close()

    def evaluate_outages(
        self,
        now: Optional[datetime] = None,
        *,
        confirmed: Optional[Set[str]] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Sync (run off the loop). For every open outage outside maintenance whose
        effective downtime reached the rule's ``offline_minutes``: mark it
        ``persisted`` with a conditional UPDATE and emit ``monitoring:outage_persisted``
        exactly once (``rowcount == 1`` wins, also across a lease handover).

        ``dry_run`` reports the outages that are due as ``stats["due"]`` =
        ``[(monitor_id, probeable)]`` without reporting anything. ``confirmed``
        (the scheduled job passes it) restricts reporting to monitors whose DOWN
        was just confirmed by a fresh probe — the stored state may be stale when
        the host circuit breaker skipped probes (MO-03); ``None`` = no restriction
        (direct callers that know the state is current)."""
        now_aware = aware(now) if now is not None else mw.utcnow()
        self.cache.reload_if_stale(self.CACHE_MAX_AGE_SECONDS)
        stats: Dict[str, Any] = {
            "checked": 0, "persisted": 0, "suppressed": 0, "skipped": 0, "unconfirmed": 0, "held": 0,
        }
        due: List[Tuple[str, bool]] = []
        session = self.svc._rc_session()
        if session is None:
            return stats
        try:
            # Plain tuples, not ORM rows: every commit below expires the session
            # and a row another instance just recovered would raise on refresh.
            pending = [
                (r.monitor_id, aware(r.down_since), aware(r.suppressed_until), r.error)
                for r in session.query(OutageRecord)
                .filter(OutageRecord.state == OUTAGE_OPEN)
                .all()
            ]
            session.expunge_all()
            down_hosts, open_children = self._outage_topology(session, {p[0] for p in pending})
            for monitor_id, down_since, suppressed_until, error in pending:
                if not self._evaluates(monitor_id):
                    continue
                stats["checked"] += 1
                record = self.svc._get_monitor(session, monitor_id)
                if record is None:
                    session.query(OutageRecord).filter(
                        OutageRecord.monitor_id == monitor_id
                    ).delete(synchronize_session=False)
                    session.commit()
                    continue
                # Detached snapshot: the writes below commit and would expire it.
                session.expunge(record)
                ms = self.cache.state_for(record, now_aware)
                suppressed_until = self._sync_suppression(
                    session, monitor_id, ms, suppressed_until, now_aware
                )
                if ms.active:
                    stats["suppressed"] += 1
                    continue
                if self._held_by_host(record, down_hosts, now_aware):
                    # Parent down (MO-10): the host outage covers this service.
                    # Its own clock is re-marked like inside a maintenance window,
                    # so it only starts counting once the host is back.
                    stats["held"] += 1
                    self._store_suppressed(session, monitor_id, naive(now_aware), suppressed_until, now_aware)
                    continue
                rule = self.cache.rule_for(record)
                if rule is None:
                    stats["skipped"] += 1
                    continue
                effective_since = max(down_since, suppressed_until or down_since)
                if now_aware - effective_since < timedelta(
                    minutes=rule.offline_minutes
                ):
                    continue
                ci_id, host_ci_id = self.cache.resolve_ci(record)
                if not ci_id:
                    if monitor_id not in self._warned_no_ci:
                        self._warned_no_ci.add(monitor_id)
                        self.log.info(
                            f"State Monitoring: outage of '{monitor_id}' not reported — the monitor has no ci_id."
                        )
                    stats["skipped"] += 1
                    continue
                if record.latest_state not in (MonitorState.DOWN.value, MonitorState.MAINTENANCE.value):
                    # The monitor is not known to be down right now (UNKNOWN: this
                    # instance cannot probe it; PAUSED) — an outage is only ever
                    # reported for a confirmed DOWN.
                    stats["unconfirmed"] += 1
                    continue
                if dry_run:
                    due.append((monitor_id, bool(record.enabled and (record.target or record.address))))
                    continue
                if confirmed is not None and monitor_id not in confirmed:
                    stats["unconfirmed"] += 1
                    continue
                outage_id = mw.make_outage_id(ci_id, down_since)
                rule_dict = mw.rule_to_dict(rule)
                persisted_at = naive(now_aware)

                def _claim(
                    monitor_id=monitor_id,
                    outage_id=outage_id,
                    ci_id=ci_id,
                    rule_dict=rule_dict,
                ) -> int:
                    session.info.pop("monitoring_events", None)  # a retried attempt queues again
                    n = (
                        session.query(OutageRecord)
                        .filter(
                            OutageRecord.monitor_id == monitor_id,
                            OutageRecord.state == OUTAGE_OPEN,
                        )
                        .update(
                            {
                                OutageRecord.state: OUTAGE_PERSISTED,
                                OutageRecord.persisted_at: persisted_at,
                                OutageRecord.outage_id: outage_id,
                                OutageRecord.ci_id: ci_id,
                                OutageRecord.rule_json: json.dumps(
                                    rule_dict, sort_keys=True
                                ),
                                OutageRecord.updated_at: persisted_at,
                            },
                            synchronize_session=False,
                        )
                    )
                    if n == 1:
                        # Same transaction as the claim: the event exists exactly
                        # when this instance won it (MO-09).
                        self.queue_event(session, mw.TOPIC_OUTAGE_PERSISTED, payload)
                    session.commit()
                    return int(n or 0)

                payload: Dict[str, Any] = {
                    "outage_id": outage_id,
                    "ci_id": ci_id,
                    "kind": self.cache.kind_for(record, ci_id),
                    "name": record.name,
                    "host_ci_id": host_ci_id,
                    "monitor_id": monitor_id,
                    "since": mw.iso(down_since),
                    "persisted_at": mw.iso(now_aware),
                    "duration_s": int((now_aware - down_since).total_seconds()),
                    "rule": {
                        "offline_minutes": rule.offline_minutes,
                        "severity": rule.severity,
                        "auto_resolve": rule.auto_resolve,
                    },
                    "error": error or record.latest_error,
                    # Additive (MO-10): services of this host that are down with it
                    # and therefore get no outage of their own while it lasts.
                    "affected": (
                        open_children.get(record.host_name or "", [])
                        if record.monitor_type == MonitorType.SERVER.value
                        else []
                    ),
                }
                session.info.pop("monitoring_events", None)
                if self.svc._retrying(session, _claim) != 1:
                    session.info.pop("monitoring_events", None)
                    continue  # another instance reported it first
                stats["persisted"] += 1
                self._warned_no_ci.discard(monitor_id)
                self.flush_session_events(session, now=now_aware)
        finally:
            session.close()
        if dry_run:
            stats["due"] = due
            return stats
        self.outage_housekeeping(now_aware)
        if stats["persisted"]:
            self.svc._view_cache.clear()
        return stats

    def _outage_topology(
        self, session, open_ids: Set[str]
    ) -> Tuple[Dict[str, Any], Dict[str, List[Dict[str, Any]]]]:
        """For parent-down suppression: ``(down_hosts, open_children)``.

        ``down_hosts``: host_name → detached host (``server``) monitor that has an
        outage row (open or reported). ``open_children``: host_name → the
        non-host monitors on that host with an OPEN outage, as
        ``{monitor_id, name, ci_id}`` for the host event's ``affected`` list."""
        down_hosts: Dict[str, Any] = {}
        open_children: Dict[str, List[Dict[str, Any]]] = {}
        outage_states = dict(
            session.query(OutageRecord.monitor_id, OutageRecord.state)
            .filter(OutageRecord.state.in_([OUTAGE_OPEN, OUTAGE_PERSISTED]))
            .all()
        )
        if not outage_states:
            return down_hosts, open_children
        ids = list(outage_states)
        for start in range(0, len(ids), 500):
            rows = (
                session.query(MonitorRecord)
                .filter(MonitorRecord.monitor_id.in_(ids[start:start + 500]), MonitorRecord.host_name.isnot(None))
                .all()
            )
            for row in rows:
                session.expunge(row)
                if row.monitor_type == MonitorType.SERVER.value:
                    row.outage_state = outage_states[row.monitor_id]  # plain attribute on the detached copy
                    down_hosts[row.host_name] = row
                elif row.monitor_id in open_ids:
                    open_children.setdefault(row.host_name, []).append(
                        {"monitor_id": row.monitor_id, "name": row.name, "ci_id": self.cache.resolve_ci(row)[0]}
                    )
        for children in open_children.values():
            children.sort(key=lambda c: c["monitor_id"])
        return down_hosts, open_children

    def _held_by_host(self, record: MonitorRecord, down_hosts: Dict[str, Any], now_aware: datetime) -> bool:
        """True when ``record`` is a service whose host is down and that host
        outage is (or will be) the one reported: already reported, inside the
        host's maintenance, or covered by an enabled host rule. With host outages
        switched off the service keeps reporting on its own."""
        if record.monitor_type == MonitorType.SERVER.value or not record.host_name:
            return False
        host = down_hosts.get(record.host_name)
        if host is None or host.monitor_id == record.monitor_id:
            return False
        if getattr(host, "outage_state", None) == OUTAGE_PERSISTED:
            return True
        if self.cache.state_for(host, now_aware).active:
            return True
        return self.cache.rule_for(host) is not None and bool(self.cache.resolve_ci(host)[0])

    def list_outages(self) -> List[Dict[str, Any]]:
        now = mw.utcnow()
        session = self.svc._session()
        if session is None:
            return []
        try:
            out = []
            rows = (
                session.query(OutageRecord)
                .filter(OutageRecord.state.in_([OUTAGE_OPEN, OUTAGE_PERSISTED]))
                .all()
            )
            for row in rows:
                record = self.svc._get_monitor(session, row.monitor_id)
                item = self.store.outage_to_dict(row)
                down_since = aware(row.down_since)
                effective_since = max(
                    down_since, aware(row.suppressed_until) or down_since
                )
                item["name"] = record.name if record else row.monitor_id
                item["effective_since"] = mw.iso(effective_since)
                item["effective_duration_s"] = max(
                    0, int((now - effective_since).total_seconds())
                )
                item["duration_s"] = max(0, int((now - down_since).total_seconds()))
                if record is not None:
                    ms = self.cache.state_for(record, now)
                    item["in_maintenance"] = ms.active
                    item["maintenance_from_host"] = self.cache.from_host(record, now)
                    rule = self.cache.rule_for(record)
                    item["rule"] = item["rule"] or (
                        mw.rule_to_dict(rule) if rule else None
                    )
                    item["kind"] = self.cache.kind_for(record)
                out.append(item)
            out.sort(key=lambda i: i["down_since"] or "")
            return out
        finally:
            session.close()

    # -- read decoration (list_monitors / overview) --------------------------------------

    def decorate(
        self,
        payload: Dict[str, Any],
        record: Any,
        outages: Dict[str, Dict[str, Any]],
        now: datetime,
    ) -> None:
        """Add ``in_maintenance``, ``maintenance_until``, ``maintenance_source``,
        ``maintenance_from_host``, ``maintenance_next_start`` and ``outage_since``
        to a serialised monitor."""
        ms = self.cache.state_for(record, now)
        payload["in_maintenance"] = ms.active
        payload["maintenance_until"] = mw.iso(ms.until) if ms.until else None
        payload["maintenance_source"] = ms.source
        payload["maintenance_from_host"] = ms.active and self.cache.from_host(record, now)
        payload["maintenance_next_start"] = (
            mw.iso(ms.next_start) if ms.next_start else None
        )
        outage = outages.get(str(payload.get("monitor_id") or ""))
        payload["outage_since"] = outage["down_since"] if outage else None
        payload["outage_state"] = outage["state"] if outage else None
