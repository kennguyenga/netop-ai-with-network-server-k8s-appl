"""
Active simulator for interactive demos.

Replaces the playback worker. Instead of pre-generating a 4-hour sim and
playing it back, this runs in wall-clock time and applies anomalies ONLY
when the user injects them through the UI.

Design:
  - Background thread ticks every `sample_interval_s` wall-seconds
  - Each tick, produces one baseline Sample per link, then applies any
    active injections that target that link
  - Injections are held in a thread-safe dict, removable via clear()
  - Paused state freezes sample generation

Injection schema:
    {
        "id": "inj_7",                   # server-assigned
        "anomaly": "ddos_syn",           # one of ANOMALIES
        "link_id": "leaf1-spine2",
        "severity": 0.8,                 # 0.0 - 1.0
        "started_at": "2026-04-21T...",  # wall-clock ISO
        "duration_s": 120,               # 0 = until cleared
        "sibling_link": "leaf1-spine1",  # auto-set for link_down
    }
"""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .simulator import (
    ANOMALY_FUNCS, ANOMALIES, LEAVES, SPINES,
    Sample, ServerSample, Server, Pod, PodSample,
    apply_sibling_shift, baseline_sample, baseline_server_sample,
    baseline_pod_sample,
    build_links, build_servers, build_application,
    SERVER_ANOMALY_FUNCS, POD_ANOMALY_FUNCS, SERVICE_PROFILES,
)
from .orchestrator import Orchestrator


log = logging.getLogger(__name__)


@dataclass
class Injection:
    id: str
    anomaly: str
    link_id: str             # kept for backward compat; for server anomalies, holds the server_id
    severity: float
    started_at: str
    duration_s: int            # 0 = indefinite
    sibling_link: Optional[str] = None
    target_type: str = "link"  # "link" | "server"

    def is_active(self, now: datetime) -> bool:
        if self.duration_s == 0:
            return True
        started = datetime.fromisoformat(self.started_at)
        if started.tzinfo is None:
            started = started.replace(tzinfo=now.tzinfo) if now.tzinfo else started
        return (now - started).total_seconds() < self.duration_s


class ActiveSimulator:
    def __init__(
        self,
        orch: Orchestrator,
        sample_interval_s: float = 2.0,
        detect_every_n_ticks: int = 5,
        seed: int = 42,
    ):
        self.orch = orch
        self.rng = random.Random(seed)
        self.sample_interval_s = sample_interval_s
        self.detect_every_n_ticks = detect_every_n_ticks
        self.links = build_links(self.rng)
        self.servers = build_servers(self.rng)
        self._server_ids = {s.server_id for s in self.servers}

        # Build k8s/application layer
        self.deployments, self.services, self.pods, self.application = \
            build_application(self.servers)
        self._pod_ids = {p.pod_id for p in self.pods}
        self._pods_by_id = {p.pod_id: p for p in self.pods}
        self._pods_by_deployment: dict[str, list[Pod]] = {}
        for p in self.pods:
            self._pods_by_deployment.setdefault(p.deployment, []).append(p)

        self._injections: dict[str, Injection] = {}
        self._inj_lock = threading.Lock()
        self._inj_counter = 0
        self._paused = False
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._tick_counter = 0

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="active-sim")
        self._thread.start()
        log.info(f"[sim] started, {self.sample_interval_s}s interval, "
                 f"detect every {self.detect_every_n_ticks} ticks")

    def stop(self) -> None:
        self._stop.set()

    # -- control -----------------------------------------------------------
    def link_ids(self) -> list[str]:
        return [l["link_id"] for l in self.links]

    def server_ids(self) -> list[str]:
        return [s.server_id for s in self.servers]

    def pod_ids(self) -> list[str]:
        return [p.pod_id for p in self.pods]

    def deployment_names(self) -> list[str]:
        return [d.name for d in self.deployments]

    def inject(
        self, anomaly: str, link_id: str, severity: float, duration_s: int,
    ) -> Injection:
        """Inject an anomaly. `link_id` may be a link_id, server_id, pod_id,
        or deployment_name — we auto-detect.

        If a deployment name is given, the injection affects ALL pods in that
        deployment (useful for simulating "the whole service is broken").
        """
        if anomaly not in ANOMALIES:
            raise ValueError(f"unknown anomaly: {anomaly}")

        is_server = link_id in self._server_ids
        is_link = link_id in self.link_ids()
        is_pod = link_id in self._pod_ids
        is_deployment = link_id in {d.name for d in self.deployments}

        if not (is_server or is_link or is_pod or is_deployment):
            raise ValueError(f"unknown target (not a link, server, pod, or deployment): {link_id}")

        if is_pod or is_deployment:
            target_type = "pod"
        elif is_server:
            target_type = "server"
        else:
            target_type = "link"

        # Validate anomaly category matches target type
        if target_type == "server" and anomaly not in SERVER_ANOMALY_FUNCS:
            raise ValueError(f"anomaly '{anomaly}' is not a server-level anomaly")
        if target_type == "link" and (anomaly in SERVER_ANOMALY_FUNCS or anomaly in POD_ANOMALY_FUNCS):
            raise ValueError(f"anomaly '{anomaly}' is not a network anomaly; target a server or pod")
        if target_type == "pod" and anomaly not in POD_ANOMALY_FUNCS:
            raise ValueError(f"anomaly '{anomaly}' is not a pod/application anomaly")

        severity = max(0.0, min(1.0, severity))

        sibling = None
        if anomaly == "link_down":
            if "/" in link_id and "-" in link_id.split("/", 1)[1]:
                site, leaf_spine = link_id.split("/", 1)
                leaf_name = leaf_spine.split("-")[0]
                for s in SPINES:
                    candidate = f"{site}/{leaf_name}-{s}"
                    if candidate != link_id and candidate in self.link_ids():
                        sibling = candidate
                        break

        with self._inj_lock:
            self._inj_counter += 1
            inj = Injection(
                id=f"inj_{self._inj_counter}",
                anomaly=anomaly,
                link_id=link_id,
                severity=severity,
                started_at=datetime.now(timezone.utc).isoformat(),
                duration_s=duration_s,
                sibling_link=sibling,
                target_type=target_type,
            )
            self._injections[inj.id] = inj
        log.info(f"[sim] inject {inj.id}: {anomaly} on {link_id} "
                 f"sev={severity:.2f} dur={duration_s}s ({target_type})")
        return inj

    def clear(self, injection_id: Optional[str] = None) -> int:
        with self._inj_lock:
            if injection_id:
                removed = 1 if self._injections.pop(injection_id, None) else 0
            else:
                removed = len(self._injections)
                self._injections.clear()
        log.info(f"[sim] cleared {removed} injection(s)")
        return removed

    def active_injections(self) -> list[Injection]:
        now = datetime.now(timezone.utc)
        with self._inj_lock:
            # also prune expired
            expired = [i.id for i in self._injections.values() if not i.is_active(now)]
            for i in expired:
                self._injections.pop(i, None)
            return list(self._injections.values())

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    @property
    def is_paused(self) -> bool:
        return self._paused

    # -- main loop ---------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            time.sleep(self.sample_interval_s)
            if self._paused:
                continue
            try:
                self._tick()
            except Exception as e:
                log.exception(f"[sim] tick error: {e}")

    def _tick(self) -> None:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        active = self.active_injections()

        # Split injections by target type
        link_target_inj: dict[str, Injection] = {}
        link_sibling_inj: dict[str, Injection] = {}
        server_target_inj: dict[str, Injection] = {}
        pod_target_inj: dict[str, Injection] = {}      # by pod_id
        deployment_target_inj: dict[str, Injection] = {}  # by deployment name

        for inj in active:
            if inj.target_type == "server":
                server_target_inj[inj.link_id] = inj
            elif inj.target_type == "pod":
                # Distinguish pod-id vs deployment-name targets
                if inj.link_id in self._pod_ids:
                    pod_target_inj[inj.link_id] = inj
                else:
                    deployment_target_inj[inj.link_id] = inj
            else:
                link_target_inj[inj.link_id] = inj
                if inj.anomaly == "link_down" and inj.sibling_link:
                    link_sibling_inj[inj.sibling_link] = inj

        # 1. Link samples (45 per tick)
        samples: list[Sample] = []
        for link in self.links:
            s = baseline_sample(now, link, self.rng)
            s.timestamp = now_iso
            if link["link_id"] in link_target_inj:
                inj = link_target_inj[link["link_id"]]
                transform = ANOMALY_FUNCS.get(inj.anomaly)
                if transform:
                    s = transform(s, inj.severity)
            elif link["link_id"] in link_sibling_inj:
                inj = link_sibling_inj[link["link_id"]]
                s = apply_sibling_shift(s, inj.severity)
            samples.append(s)

        self.orch.store.insert_many(samples)

        # 2. Server samples (24 per tick). Also check if any host is in
        # kernel_panic — if so, the pods on that host must also show as failed.
        server_samples: list[ServerSample] = []
        unhealthy_nodes: set[str] = set()   # nodes in kernel_panic
        for srv in self.servers:
            ss = baseline_server_sample(now, srv, self.rng)
            ss.timestamp = now_iso
            if srv.server_id in server_target_inj:
                inj = server_target_inj[srv.server_id]
                transform = SERVER_ANOMALY_FUNCS.get(inj.anomaly)
                if transform:
                    ss = transform(ss, inj.severity)
                    if inj.anomaly == "kernel_panic":
                        unhealthy_nodes.add(srv.server_id)
            server_samples.append(ss)
        self.orch.store.insert_server_samples(server_samples)

        # 3. Pod samples (12 per tick) — with injection + downstream propagation
        pod_samples: list[PodSample] = []
        # First pass: generate baselines + apply direct injections + node-level failures
        pod_sample_by_id: dict[str, PodSample] = {}
        for pod in self.pods:
            ps = baseline_pod_sample(now, pod, self.rng)
            ps.timestamp = now_iso

            # Node went down — all pods on it are Failed
            if pod.node in unhealthy_nodes:
                from .simulator import apply_node_not_ready
                ps = apply_node_not_ready(ps, 1.0)
            # Direct pod-id injection
            elif pod.pod_id in pod_target_inj:
                inj = pod_target_inj[pod.pod_id]
                transform = POD_ANOMALY_FUNCS.get(inj.anomaly)
                if transform:
                    ps = transform(ps, inj.severity)
            # Deployment-wide injection affects all its pods
            elif pod.deployment in deployment_target_inj:
                inj = deployment_target_inj[pod.deployment]
                transform = POD_ANOMALY_FUNCS.get(inj.anomaly)
                if transform:
                    ps = transform(ps, inj.severity)

            pod_sample_by_id[pod.pod_id] = ps

        # 4. Downstream propagation — request flow engine
        # If a deployment is degraded (low ready replicas or high error rate),
        # its callers see timeouts + latency.
        self._propagate_downstream(pod_sample_by_id)
        pod_samples = list(pod_sample_by_id.values())
        self.orch.store.insert_pod_samples(pod_samples)

        # Trigger detection every N ticks
        self._tick_counter += 1
        if self._tick_counter % self.detect_every_n_ticks == 0:
            self.orch.tick(now_iso)

    def _propagate_downstream(self, samples: dict[str, PodSample]) -> None:
        """If a downstream service is degraded, its callers see latency +
        timeouts. This is how a DB issue manifests as an error-rate spike in
        api-gateway two hops up.

        Algorithm: for each upstream→downstream edge in the dep graph, check
        the downstream deployment's health. If degraded, bump the caller's
        p99 latency, error rate, and timeout counter.
        """
        # Compute per-deployment health from the current samples
        deployment_health: dict[str, dict] = {}
        for pod in self.pods:
            ps = samples.get(pod.pod_id)
            if not ps:
                continue
            d = deployment_health.setdefault(pod.deployment, {
                "healthy_replicas": 0, "total_replicas": 0,
                "p99_max": 0, "err_max": 0,
            })
            d["total_replicas"] += 1
            if ps.ready == 1 and ps.phase == "Running":
                d["healthy_replicas"] += 1
            d["p99_max"] = max(d["p99_max"], ps.p99_latency_ms)
            d["err_max"] = max(d["err_max"], ps.error_rate_pct)

        # For each caller deployment, check its callees' health and apply
        # the cascade if any callee is degraded.
        deps = self.application.dependencies
        # Baseline p99 per service (to compute relative degradation)
        baseline_p99 = {k: v["p99"] for k, v in SERVICE_PROFILES.items()}
        for caller, callees in deps.items():
            degraded_severity = 0.0
            for callee in callees:
                h = deployment_health.get(callee, {})
                total = h.get("total_replicas", 1)
                healthy = h.get("healthy_replicas", total)
                err_pct = h.get("err_max", 0)
                p99_max = h.get("p99_max", 0)
                # Severity proxy: worst of replica loss, error rate, latency spike
                replica_loss = 1 - (healthy / total) if total else 0
                err_contribution = min(1.0, err_pct / 50)
                baseline = baseline_p99.get(callee, 100)
                latency_contribution = min(1.0, max(0.0, (p99_max - baseline * 2) / (baseline * 5)))
                sev = max(replica_loss, err_contribution, latency_contribution)
                degraded_severity = max(degraded_severity, sev)

            if degraded_severity > 0.15:
                for pod in self._pods_by_deployment.get(caller, []):
                    ps = samples.get(pod.pod_id)
                    if not ps or ps.phase != "Running":
                        continue
                    if ps.anomaly == "normal":
                        from .simulator import apply_upstream_timeout_cascade
                        apply_upstream_timeout_cascade(ps, degraded_severity * 0.7)
