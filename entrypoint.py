"""
entrypoint.py — pure wiring layer for lyndrix-plugin-monitoring.

Contains only: manifest, plugin_state singleton, thin UI wrappers,
setup() lifecycle hook, and teardown() lifecycle hook.
All business logic, models, and UI code live under app/.
"""

import asyncio
import time

from nicegui import app as nicegui_app
from nicegui import ui

from core.api import ModuleManifest, PluginHealthStatus, db_instance

from .app.controller.api import build_plugin_router
from .app.model.models import AdminOverride, MonitorUpsert, PassiveResult, safe_error_text
from .app.controller.service import MonitoringService
from .app.ui.overview import render_overview_ui as _render_overview_ui
from .app.ui.settings import render_settings_ui as _render_settings_ui
from .app.ui.widget import render_dashboard_widget as _render_dashboard_widget
from .app.ui.page import render_monitoring_page

# TODO(agent): canonical-anatomy move deferred to a dedicated refactor PR
#   (PLUGIN-MONITORING-007): src/ui -> app/ui/react, app/ui/*.py -> app/ui/nicegui,
#   app/controller -> app/logic, Vite outDir -> app/ui/static. Large mechanical
#   change requiring a bundle rebuild; staged separately to keep this diff reviewable.
# TODO(agent): main_layout is not yet exported from core.api (PLUGIN-MONITORING-012);
#   switch to the stable surface once it exists. Fallback below keeps the plugin loadable.
try:
    from ui.layout import main_layout
except ImportError:

    def main_layout(title, *, wide: bool = False):  # type: ignore
        def decorator(fn):
            return fn

        return decorator


# ---------------------------------------------------------------------------
# Plugin manifest
# ---------------------------------------------------------------------------

manifest = ModuleManifest(
    id="lyndrix.plugin.state_monitoring",
    name="State Monitoring",
    version="1.10.0",
    description="Native infrastructure and service monitoring for Lyndrix.",
    author="Lyndrix",
    icon="monitor_heart",
    type="PLUGIN",
    # core.api.maintenance (windows/overrides/outage contract) ships with core 1.11 (API 1.13).
    min_core_version="1.13.0",   # core.api.maintenance (core API 1.13 = core 1.11.0)
    auto_enable_on_install=False,
    repo_url="https://github.com/lyndrix-platform/lyndrix-plugin-monitoring",
    i18n_namespace="monitoring",
    ui_route="/monitoring",
    react_ui=True,
    react_routes=[
        {
            "path": "/monitoring",
            "label": "State Monitoring",
            "icon": "monitor_heart",
            "sidebar_visible": True,
        }
    ],
    # Operator settings — core's schema-driven settings dialog, stored in Vault
    # under plugins/<id>/settings, applied on vault:ready_for_data.
    settings_schema=[
        {"key": "heartbeat_retention_days", "label": "Heartbeat retention (days)", "kind": "int",
         "category": "Storage", "default": "7",
         "description": "Raw probe results older than this are pruned (hourly, in batches). Uptime beyond this window comes from daily aggregates."},
        {"key": "initial_probe_workers", "label": "Startup sweep workers", "kind": "int",
         "category": "Probing", "default": "8",
         "description": "Concurrent probes during the initial sweep after a (re)start."},
        {"key": "overview_cache_seconds", "label": "Overview cache (seconds)", "kind": "int",
         "category": "Dashboard", "default": "10",
         "description": "How long a computed overview is served to concurrent viewers before it is recomputed (0 = always recompute)."},
        {"key": "probe_roles", "label": "Probe roles", "kind": "str",
         "category": "Probing", "default": "",
         "description": "Cluster only: comma-separated instance roles (LYNDRIX_INSTANCE_ROLES) allowed to probe, e.g. 'runner' for hosts with ICMP/NET_RAW. Empty = any instance. Single prober: narrowing takes effect after a plugin reload; sharded probing: applies at once."},
        {"key": "probe_nodes", "label": "Probe nodes", "kind": "int",
         "category": "Probing", "default": "1",
         "description": "Cluster only (core API >= 1.8): number of instances that share the probing (rendezvous sharding, each monitor has one owner). 1 = single prober via lease. Changing between 1 and >1 takes effect after a plugin reload; other changes apply at once."},
        {"key": "inventory_max_stale_percent", "label": "Inventory: max. removed monitors (%)", "kind": "int",
         "category": "Inventory", "default": "30",
         "description": "An inventory import that would remove more than this share of the IaC-managed monitors (or that arrives empty) removes nothing; it is logged and raises a notification instead. The publisher can confirm an intended mass removal with allow_mass_delete=true. 0 = never remove without that confirmation, 100 = only an empty inventory is refused."},
        # Outage rule (1.7.0): a monitor DOWN for offline_minutes outside any
        # maintenance window/override emits monitoring:outage_persisted (→ ITSM).
        # Kinds are the Entity-Registry kinds and open — the known ones get a
        # switch, every other kind is silenced via outage_rules_disabled_kinds.
        {"key": "outage_rules_enabled", "label": "Outage rules enabled", "kind": "bool",
         "category": "Incidents", "default": "true",
         "description": "Master switch: emit monitoring:outage_persisted / outage_recovered for monitors that are down outside maintenance. Off = no outage events at all."},
        {"key": "outage_rules_enabled_hypervisor", "label": "Outage rules: hypervisors", "kind": "bool",
         "category": "Incidents", "default": "true", "description": "Report outages of CIs of kind 'hypervisor'."},
        {"key": "outage_rules_enabled_host", "label": "Outage rules: hosts", "kind": "bool",
         "category": "Incidents", "default": "true", "description": "Report outages of CIs of kind 'host' (VMs, LXCs)."},
        {"key": "outage_rules_enabled_service", "label": "Outage rules: services", "kind": "bool",
         "category": "Incidents", "default": "true", "description": "Report outages of CIs of kind 'service'."},
        {"key": "outage_rules_enabled_container", "label": "Outage rules: containers", "kind": "bool",
         "category": "Incidents", "default": "false", "description": "Report outages of CIs of kind 'container'."},
        {"key": "outage_rules_disabled_kinds", "label": "Silent kinds", "kind": "str",
         "category": "Incidents", "default": "",
         "description": "Comma-separated Entity-Registry kinds WITHOUT a switch above that must not report outages, e.g. 'network,generic'. Unknown kinds not listed here are reported."},
        {"key": "outage_default_offline_minutes", "label": "Default offline minutes", "kind": "int",
         "category": "Incidents", "default": "10",
         "description": "Minutes a monitor must be down outside maintenance before its outage is reported — when neither the CI nor its host published an incidents rule. 0 disables the default rule."},
        {"key": "outage_default_severity", "label": "Default severity", "kind": "select",
         "options": ["critical", "high", "medium", "low"], "category": "Incidents", "default": "high",
         "description": "Severity carried in outage_persisted when no rule was published for the CI."},
        {"key": "outage_default_auto_resolve", "label": "Default auto-resolve", "kind": "bool",
         "category": "Incidents", "default": "true",
         "description": "Whether a consumer (ITSM) may resolve the incident automatically on outage_recovered — default rule only."},
        {"key": "override_default_minutes", "label": "Manual override: default minutes", "kind": "int",
         "category": "Maintenance windows", "default": "60",
         "description": "Duration preselected in the maintenance dialog for a manual override."},
        {"key": "override_max_minutes", "label": "Manual override: maximum minutes", "kind": "int",
         "category": "Maintenance windows", "default": "240",
         "description": "Upper bound of a manual override (longer requests are capped)."},
        {"key": "override_linger_minutes", "label": "Override linger minutes", "kind": "int",
         "category": "Maintenance windows", "default": "15",
         "description": "After an override ends, probes settle for this many minutes before DOWN counts again (manual overrides emitted by this plugin)."},
        # Maintenance jobs (core API >= 1.6, kind="action"): buttons in the same
        # dialog that call the write-gated /maintenance/* routes in app/controller/api.py.
        {"key": "action_prune", "label": "Prune old heartbeats now", "kind": "action",
         "action": "/maintenance/prune", "category": "Maintenance",
         "description": "Runs the hourly retention job right away (raw probe results older than the retention)."},
        {"key": "action_rebuild_stats", "label": "Rebuild statistics", "kind": "action",
         "action": "/maintenance/rebuild-stats", "category": "Maintenance",
         "description": "Recomputes the daily aggregates from the raw heartbeats and refreshes the uptime windows."},
        {"key": "action_probe_all", "label": "Probe all monitors now", "kind": "action",
         "action": "/maintenance/probe-all", "category": "Maintenance",
         "description": "Queues a sweep over every enabled monitor (not only stale or unknown ones). Progress shows in the plugin banner."},
        {"key": "action_reset_stats", "label": "Delete statistics", "kind": "action",
         "action": "/maintenance/reset-stats", "category": "Maintenance", "confirm": True, "danger": True,
         "description": "Deletes all heartbeats and daily aggregates and resets uptime to 100 %. Monitor states are kept."},
        {"key": "action_clear_states", "label": "Reset states and statistics", "kind": "action",
         "action": "/clear-states", "category": "Maintenance", "confirm": True, "danger": True,
         "description": "Like 'Delete statistics', plus every monitor goes back to UNKNOWN and is re-probed in a blocking startup sweep."},
        {"key": "action_delete_managed", "label": "Delete IaC-managed monitors", "kind": "action",
         "action": "/maintenance/delete-monitors/managed", "category": "Maintenance", "confirm": True, "danger": True,
         "description": "Removes every monitor the IaC orchestrator created from the inventory, with its history. The orchestrator recreates them on its next inventory publish; manually created monitors are kept."},
        {"key": "action_delete_all", "label": "Delete ALL monitors", "kind": "action",
         "action": "/maintenance/delete-monitors/all", "category": "Maintenance", "confirm": True, "danger": True,
         "description": "Removes every monitor including manually created ones, with all history."},
    ],
    notification_endpoints=[
        {"name": "inventory_guard",
         "description": "An inventory import was implausible (empty or shrank beyond the limit) and removed no monitors",
         "default_active": True, "internal_toast": True, "internal_persist": True},
    ],
    permissions={
        "subscribe": [
            "db:connected",
            "vault:ready_for_data",
            "monitoring:config_upsert",
            "monitoring:passive_result",
            "monitoring:admin_override",
            # Cluster: a peer changed the monitor set → the prober reloads its jobs.
            "monitoring:monitors_changed",
            # Cluster: a peer runs destructive maintenance → the prober pauses probes.
            "monitoring:quiesce",
            # Core >= 1.5.1 (bridged): the operator saved this plugin's settings.
            "plugin:settings_changed",
            # Core >= 1.6 (API 1.8): membership changed → recompute the probe shard.
            "cluster:changed",
            # Core >= 1.11 (API 1.13): maintenance windows/overrides from the
            # orchestrator (and later ITSM); emitted locally, persisted here.
            "maintenance:windows_published",
            "maintenance:override_started",
            "maintenance:override_ended",
        ],
        "emit": [
            "monitoring:state_changed",
            "monitoring:monitors_changed",
            "monitoring:quiesce",
            # Manual windows/overrides from this UI (source "monitoring") …
            "maintenance:windows_published",
            "maintenance:override_started",
            "maintenance:override_ended",
            # … and the outage rule (once per outage, after offline_minutes outside maintenance).
            "monitoring:outage_persisted",
            "monitoring:outage_recovered",
        ],
    },
    # Identity 2.0: roles auto-mapped onto groups. Permissions are written
    # FULLY QUALIFIED (plugin:<id>:api:read / :api:write) rather than the bare
    # "api:read" / "api:write" strings the router itself checks — a bare
    # entry here would be passed through verbatim by the role registry's
    # ``_qualify`` (anything already prefixed with "api:" is treated as
    # already-qualified) and land as the GLOBAL api:read/write permission,
    # granting access to every other plugin's bare-permission-gated routes
    # too. This plugin has no custom_permissions, so operator and admin share
    # the same permission set; only auto_map_groups differs.
    roles=[
        {
            "id": "viewer",
            "label": "State Monitoring Viewer",
            "permissions": ["plugin:lyndrix.plugin.state_monitoring:api:read"],
            "auto_map_groups": [],
            "description": "Read-only access to monitors, history, and dashboards.",
        },
        {
            "id": "operator",
            "label": "State Monitoring Operator",
            "permissions": [
                "plugin:lyndrix.plugin.state_monitoring:api:read",
                "plugin:lyndrix.plugin.state_monitoring:api:write",
            ],
            "auto_map_groups": [],
            "description": "Read/write access: configure monitors, submit results, apply overrides.",
        },
        {
            "id": "admin",
            "label": "State Monitoring Administrator",
            "permissions": [
                "plugin:lyndrix.plugin.state_monitoring:api:read",
                "plugin:lyndrix.plugin.state_monitoring:api:write",
            ],
            "auto_map_groups": ["INT_ADMIN"],
            "description": "Full control, auto-granted to internal administrators.",
        },
    ],
)

# ---------------------------------------------------------------------------
# Plugin state (singleton per process)
# ---------------------------------------------------------------------------

plugin_state: dict = {"service": None}

# ---------------------------------------------------------------------------
# Public plugin API — thin wrappers required by lyndrix-core
# ---------------------------------------------------------------------------


async def render_overview_ui(ctx):
    svc = plugin_state.get("service")
    if svc is None:
        ui.label("Monitoring service not ready.").classes("text-xs text-red-400")
        return
    await _render_overview_ui(ctx, svc)


def render_settings_ui(ctx):
    svc = plugin_state.get("service")
    if svc is None:
        ui.label("Monitoring service not ready.").classes("text-xs text-red-400")
        return
    _render_settings_ui(ctx, svc)


async def render_dashboard_widget(ctx):
    await _render_dashboard_widget(ctx, plugin_state.get("service"))


# ---------------------------------------------------------------------------
# Health — functional liveness probe
# ---------------------------------------------------------------------------


async def health(ctx) -> PluginHealthStatus:
    """Functional health probe.

    A monitoring plugin is only "healthy" if it is actually *monitoring*. So we
    verify the live runtime, not just that ``setup()`` ran:

    * the service singleton exists and its scheduler was started,
    * the scheduler still holds jobs — ``start()`` always registers the daily
      maintenance jobs, so an empty job table while "started" means the loop is
      dead,
    * the DB (where probe results are persisted) is reachable, and
    * the monitor table is queryable.

    The sync DB read is offloaded so the probe never blocks the event loop, and
    it is deliberately cheap (one GROUP BY on the monitor table): the core polls
    health() from every dashboard, so it must never touch the heartbeat table.
    """
    start = time.perf_counter()

    svc = plugin_state.get("service")
    if svc is None:
        return PluginHealthStatus(status="error", details={"reason": "service_not_initialized"})

    prober = bool(getattr(svc, "is_prober", True))
    jobs: list = []
    if prober:
        if not getattr(svc, "_scheduler_started", False):
            return PluginHealthStatus(status="error", details={"reason": "scheduler_not_started"})

        try:
            jobs = list(svc.scheduler.get_jobs())
        except Exception as exc:
            return PluginHealthStatus(
                status="error",
                details={"reason": "scheduler_unavailable", "error": str(exc)},
            )
        if not jobs:
            # Started but no jobs at all → the scheduler loop is not alive.
            return PluginHealthStatus(
                status="error",
                details={"reason": "scheduler_no_jobs", "scheduler_started": True},
            )
    # Standby instance (cluster): no scheduler by design — another instance holds
    # the prober lease. Serving the API from the shared DB is this instance's job.

    if not db_instance.is_connected:
        return PluginHealthStatus(
            status="error",
            details={"reason": "db_unavailable", "scheduler_started": True, "scheduler_jobs": len(jobs)},
        )

    try:
        # Both are single narrow reads of the monitor table (never heartbeats).
        counts, freshness = await asyncio.to_thread(lambda: (svc.status_counts(), svc.probe_freshness()))
    except Exception as exc:
        return PluginHealthStatus(
            status="error",
            details={"reason": "db_query_failed", "error": str(exc)},
            latency_ms=round((time.perf_counter() - start) * 1000, 1),
        )

    latency = round((time.perf_counter() - start) * 1000, 1)
    details = {
        "db_connected": True,
        "prober": prober,
        "probe_eligible": bool(getattr(svc, "may_probe", lambda: True)()),
        "probe_mode": getattr(svc, "_probe_mode", None) or "lease",
        "probe_nodes": getattr(svc, "_probe_nodes", 1),
        "shard_size": svc.shard_size() if hasattr(svc, "shard_size") else None,
        "scheduler_started": bool(getattr(svc, "_scheduler_started", False)),
        "scheduler_jobs": len(jobs),
        "monitors_configured": counts.get("monitor_count", 0),
        "monitors_up": counts.get("up_count", 0),
        "monitors_down": counts.get("down_count", 0),
        "monitors_maintenance": counts.get("maintenance_count", 0),
        "last_probe_at": freshness.get("last_probe_at"),
        "last_probe_age_s": freshness.get("last_probe_age_s"),
        "monitors_stale": freshness.get("stale", 0),
    }
    # Loop alive + DB reachable, but nothing is being watched yet.
    if not counts.get("monitor_count"):
        return PluginHealthStatus(
            status="degraded",
            details={**details, "reason": "no_monitors_configured"},
            latency_ms=latency,
        )
    if freshness.get("probes_stale"):
        # Read from the shared DB, so a standby reports it too: nobody (or not
        # everybody) is probing — no live prober, probe_roles matching no
        # instance, a dead shard owner or a wedged prober. States shown are old.
        return PluginHealthStatus(
            status="degraded",
            details={**details, "reason": "probes_stale",
                     "hint": "no recent probe results — check the prober instance / probe_roles"},
            latency_ms=latency,
        )
    if getattr(svc, "icmp_unavailable", False):
        # The prober cannot ping: host monitors run on the TCP fallback, ping
        # monitors read UNKNOWN. Working, but with reduced function.
        return PluginHealthStatus(
            status="degraded",
            details={**details, "reason": "icmp_unavailable",
                     "hint": "allow unprivileged ICMP on this instance or set probe_roles"},
            latency_ms=latency,
        )
    return PluginHealthStatus(status="ok", details=details, latency_ms=latency)


# ---------------------------------------------------------------------------
# Setup — called once by lyndrix-core on plugin load
# ---------------------------------------------------------------------------


def setup(ctx):
    ctx.log.info("State Monitoring: starting setup...")

    service = MonitoringService(ctx)
    plugin_state["service"] = service

    # Mount the single authenticated router through core's registry so every
    # route inherits require_api_auth (and the per-route api:read/api:write
    # permission checks). The previous anonymous /api/monitoring mount via
    # `from main import app` has been removed — it exposed mutating routes
    # unauthenticated. Routes run on EVERY instance (reads from the shared DB).
    ctx.register_routes(build_plugin_router(service))

    # Cluster placement (core API ≥ 1.7): exactly one instance probes, under the
    # "monitoring:prober" lease (granted immediately in single mode). Settings are
    # loaded first — ``probe_roles`` decides whether this instance contends at
    # all. Older cores: probe directly.
    service.queue_bootstrap()  # tables for the API; sweeps wait for the lease
    create_task = getattr(ctx, "create_task", None) or asyncio.create_task
    create_task(service.init_placement(), name="monitoring:placement")

    @nicegui_app.on_shutdown
    async def _on_shutdown():
        svc = plugin_state.get("service")
        if svc is not None:
            ctx.log.info("State Monitoring: shutdown hook triggered, stopping background tasks...")
            await svc.stop()
            plugin_state["service"] = None

    @ctx.subscribe("db:connected")
    async def on_db_connected(payload):
        service.queue_bootstrap()

    @ctx.subscribe("monitoring:monitors_changed")
    async def on_monitors_changed(payload):
        service.on_monitors_changed(payload)  # peers only (``_origin``)

    @ctx.subscribe("monitoring:quiesce")
    async def on_quiesce(payload):
        service.on_quiesce(payload)  # peers only (``_origin``)

    @ctx.subscribe("vault:ready_for_data")
    async def on_vault_ready(payload):
        await service.reload_settings()

    @ctx.subscribe("cluster:changed")
    async def on_cluster_changed(payload):
        service.on_cluster_changed(payload)  # sharded mode only

    @ctx.subscribe("plugin:settings_changed")
    async def on_settings_changed(payload):
        if (payload or {}).get("plugin_id") == manifest.id:
            await service.reload_settings()

    @ctx.subscribe("monitoring:config_upsert")
    async def on_config_upsert(payload):
        try:
            await asyncio.to_thread(service.upsert_monitor, MonitorUpsert(**payload))
        except Exception as exc:
            ctx.log.error(f"State Monitoring: config upsert failed: {safe_error_text(exc)}")

    @ctx.subscribe("monitoring:passive_result")
    async def on_passive_result(payload):
        try:
            await asyncio.to_thread(service.ingest_passive_result, PassiveResult(**payload))
        except Exception as exc:
            ctx.log.error(f"State Monitoring: passive result failed: {safe_error_text(exc)}")

    @ctx.subscribe("monitoring:admin_override")
    async def on_admin_override(payload):
        try:
            await asyncio.to_thread(service.apply_admin_override, AdminOverride(**payload))
        except Exception as exc:
            ctx.log.error(f"State Monitoring: admin override failed: {safe_error_text(exc)}")

    # Maintenance windows (core API >= 1.13). Emitted LOCALLY by the publisher, so
    # exactly one instance stores them; our own source ("monitoring") is skipped
    # inside the handlers. DB work runs off the loop; the manager then reloads
    # the local cache and tells the peers via monitoring:monitors_changed.
    @ctx.subscribe("maintenance:windows_published")
    async def on_windows_published(payload):
        try:
            await asyncio.to_thread(service.maintenance.on_windows_published, payload or {})
        except Exception as exc:
            ctx.log.error(f"State Monitoring: windows_published failed: {exc}")

    @ctx.subscribe("maintenance:override_started")
    async def on_override_started(payload):
        try:
            await asyncio.to_thread(service.maintenance.on_override_started, payload or {})
        except Exception as exc:
            ctx.log.error(f"State Monitoring: override_started failed: {exc}")

    @ctx.subscribe("maintenance:override_ended")
    async def on_override_ended(payload):
        try:
            await asyncio.to_thread(service.maintenance.on_override_ended, payload or {})
        except Exception as exc:
            ctx.log.error(f"State Monitoring: override_ended failed: {exc}")

    @ui.page("/monitoring")
    @main_layout("State Monitoring", wide=True)
    async def _page():
        svc = plugin_state.get("service")
        if svc is None:
            ui.label("Monitoring service not ready.").classes("text-xs text-red-400")
            return
        await render_monitoring_page(ctx, svc)

    ctx.log.info("State Monitoring: setup complete.")


# ---------------------------------------------------------------------------
# Teardown — called by lyndrix-core on plugin unload
# ---------------------------------------------------------------------------


async def teardown(ctx):
    svc = plugin_state.get("service")
    if svc is not None:
        ctx.log.info("State Monitoring: teardown called, stopping background tasks...")
        await svc.stop()
        plugin_state["service"] = None
    ctx.log.info("State Monitoring: teardown complete.")
