# NetOps-AI — Low-Level Design

Implementation details for engineers who will read, modify, or extend the
code. For the architectural overview see [HIGH_LEVEL_ARCHITECTURE.md](HIGH_LEVEL_ARCHITECTURE.md).
For runtime call flow see [MESSAGE_FLOW.md](MESSAGE_FLOW.md).

---

## 1. Module map

```
src/
├── api.py                ← FastAPI app, lifespan, 17 endpoints
├── orchestrator.py       ← Tick loop, detector dispatch, agent invocation
├── active_sim.py         ← Live simulator thread, injection queue, propagation
├── simulator.py          ← Telemetry generators, anomaly transforms, dataclasses
├── storage.py            ← SQLite wrapper with thread-safe writes
├── detector.py           ← RuleDetector + MLDetector + IsolationForestDetector
├── llm_agent.py          ← Tool-using agent + 31 fallback diagnosis branches
├── incident_store.py     ← TF-IDF RAG over past incidents
├── actuators.py          ← Mock actuators + tiered approval
├── bandit.py             ← UCB contextual bandit for action ranking
└── features.py           ← Window-aggregation feature extraction
```

---

## 2. Data model

### 2.1 Network link sample (`simulator.Sample`)

33 fields. Primary key: `(timestamp, link_id)`.

| Field | Type | Purpose |
|---|---|---|
| `timestamp` | str (ISO) | UTC timestamp |
| `link_id` | str | "dc-east/leaf1-spine2" |
| `leaf, spine` | str | Endpoint identifiers |
| `bytes_in_mbps, bytes_out_mbps` | float | Link throughput |
| `packets_in_pps, packets_out_pps` | float | Packet rate |
| `avg_pkt_size_bytes, flow_count` | float, int | Volumetric features |
| `syn_rate_pps, ack_rate_pps, fin_rate_pps` | float | TCP flag rates (DDoS signal) |
| `src_ip_entropy, dst_port_entropy` | float | Spread metrics (DDoS amp signal) |
| `tcp_udp_ratio` | float | Protocol distribution |
| `rtt_ms, jitter_ms` | float | Latency metrics |
| `packet_loss_pct, retransmit_rate_pct` | float | Loss metrics |
| `cpu_util_pct, mem_util_pct, queue_depth_pct` | float | Switch resource state |
| `link_up` | int | 1=up, 0=down |
| `bgp_flaps_5min, icmp_unreach_pps` | int, float | Routing health |
| `anomaly, severity` | str, float | Ground truth label |
| `site, link_type, endpoint_a, endpoint_b` | str | Topology metadata |
| `bgp_updates_per_s, prefix_reachability_pct` | float | BGP health |

### 2.2 Server sample (`simulator.ServerSample`)

26 fields. Primary key: `(timestamp, server_id)`.

| Field | Type | Purpose |
|---|---|---|
| `cpu_util_pct, load_avg_1m, context_switches_per_s` | float | CPU state |
| `mem_used_pct, swap_used_pct, oom_kills_5min` | float, int | Memory pressure |
| `disk_used_pct, disk_io_wait_ms, disk_errors_5min` | float, int | Disk state |
| `nic_rx_mbps, nic_tx_mbps, nic_errors_5min, nic_flaps_5min` | float, int | NIC state |
| `tcp_retrans_rate, tcp_listen_drops` | float, int | TCP health |
| `process_count, zombie_count` | int | Workload |
| `reachable` | int | 1=ICMP reachable, 0=panic/down |
| `security_denials_5min` | int | SELinux/AppArmor counter |
| `site, leaf, vendor, os_family` | str | Inventory metadata |
| `anomaly, severity` | str, float | Ground truth label |

### 2.3 Pod sample (`simulator.PodSample`)

25 fields. Primary key: `(timestamp, pod_id)`.

| Field | Type | Purpose |
|---|---|---|
| `pod_id, deployment, namespace, node` | str | Identity + scheduling |
| `phase` | str | Running, OOMKilled, CrashLoopBackOff, ImagePullBackOff, Failed, Terminating, Pending |
| `restart_count, ready` | int | k8s lifecycle state |
| `cpu_m_used, mem_mb_used` | float | Current usage |
| `cpu_m_limit, mem_mb_limit` | int | k8s resource limits |
| `requests_per_s, errors_per_s, error_rate_pct` | float | Application metrics |
| `p50_latency_ms, p95_latency_ms, p99_latency_ms` | float | Latency histogram |
| `active_connections` | int | TCP connection count |
| `db_connections_used, db_connections_max` | int | DB pool (db pods only) |
| `db_slow_queries_5min` | int | Slow-query counter (db pods only) |
| `upstream_timeouts_5min` | int | Cascade signal |
| `anomaly, severity` | str, float | Ground truth label |

### 2.4 Inventory entities

```python
@dataclass class Pod:
    pod_id: str          # "order-svc-7b4f9-x2k1"
    deployment: str
    namespace: str
    node: str            # server_id where scheduled
    image: str
    cpu_request_m: int
    mem_request_mb: int
    phase: str = "Running"
    restart_count: int = 0
    ready: bool = True

@dataclass class Deployment:
    name: str
    namespace: str
    image: str
    replicas_desired: int
    replicas_ready: int
    hpa_min, hpa_max: int
    hpa_target_cpu_pct: int
    strategy: str = "RollingUpdate"

@dataclass class Service:
    name: str
    namespace: str
    deployment: str
    port: int = 80

@dataclass class Application:
    name: str            # "orderflow"
    namespace: str
    services: list[str]  # deployment names
    dependencies: dict   # caller → list[callee]
    entry_rps: int
```

### 2.5 Detection output (`detector.Detection`)

```python
@dataclass class Detection:
    link_id: str                  # link_id, server_id, or pod_id
    timestamp: str
    label: str                    # one of 31 anomaly types
    confidence: float
    severity: float
    source: str                   # "rule" | "ml" | "iforest"
    evidence: dict                # type-specific evidence dict
```

### 2.6 Incident DB row (`storage.incidents` table)

Composite of detection + diagnosis + actions:

```sql
CREATE TABLE incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    detected_at TEXT NOT NULL,
    resolved_at TEXT,             -- nullable; set on resolve
    link_id TEXT NOT NULL,        -- link_id OR server_id OR pod_id
    label TEXT NOT NULL,
    confidence REAL,
    severity REAL,
    detector TEXT,                -- "rule" | "ml" | "iforest"
    evidence_json TEXT,           -- raw evidence
    diagnosis_json TEXT,          -- agent's full output
    actions_json TEXT,            -- proposed + executed
    source_type TEXT DEFAULT 'link'
);
```

---

## 3. Storage layer (`src/storage.py`)

`Store` class wraps a single SQLite connection with `check_same_thread=False`
and a `threading.Lock` on writes.

### 3.1 Connection setup

```python
self.conn = sqlite3.connect(db_path, check_same_thread=False)
self.conn.row_factory = sqlite3.Row    # dict-like access
self.conn.executescript(SCHEMA)        # all tables + indexes
self._write_lock = threading.Lock()
```

### 3.2 Public API

```python
# Link samples
insert_many(samples: Iterable[Sample]) -> int
window(start_ts, end_ts) -> list[dict]
latest_per_link() -> list[dict]
metrics(link_id, n=60) -> list[dict]

# Server samples
insert_server_samples(samples: Iterable[ServerSample]) -> int
all_server_samples_window(start_ts, end_ts) -> dict[server_id, list[dict]]
latest_per_server() -> list[dict]

# Pod samples
insert_pod_samples(samples: Iterable[PodSample]) -> int
all_pod_samples_window(start_ts, end_ts) -> dict[pod_id, list[dict]]
latest_per_pod() -> list[dict]
pods_by_deployment(deployment, as_of=None) -> list[dict]

# Incidents
create_incident(...) -> int                  # returns incident id
update_incident(id, **fields) -> None
open_incidents() -> list[dict]
recent_incidents(limit=50) -> list[dict]
```

### 3.3 Indexes

```sql
CREATE INDEX idx_samples_link_ts    ON samples(link_id, timestamp);
CREATE INDEX idx_samples_anomaly    ON samples(anomaly);
CREATE INDEX idx_samples_site       ON samples(site);
CREATE INDEX idx_srv_ts             ON server_samples(server_id, timestamp);
CREATE INDEX idx_srv_leaf           ON server_samples(leaf);
CREATE INDEX idx_srv_anom           ON server_samples(anomaly);
CREATE INDEX idx_pod_ts             ON pod_samples(pod_id, timestamp);
CREATE INDEX idx_pod_deploy         ON pod_samples(deployment);
CREATE INDEX idx_pod_node           ON pod_samples(node);
CREATE INDEX idx_pod_anom           ON pod_samples(anomaly);
CREATE INDEX idx_incidents_link     ON incidents(link_id);
```

---

## 4. Simulator (`src/simulator.py`, `src/active_sim.py`)

### 4.1 Topology builders (deterministic)

```python
build_links(rng) -> list[dict]               # 45 link dicts
build_servers(rng) -> list[Server]           # 24 servers
build_application(servers) -> tuple[
    list[Deployment], list[Service], list[Pod], Application
]                                             # 5 deps, 5 svcs, 12 pods
```

Pod scheduling uses zlib.crc32-based hashing for stability across runs:

```python
leaf_seed = zlib.crc32(f"{site}/{leaf}".encode()) & 0xFFFFFFFF
node_idx = (zlib.crc32(f"{name}-{replica_idx}".encode()) + replica_idx * 7) % len(pool)
```

DB pods scheduled to `affinity="ibm"` pool (IBM Power servers only).

### 4.2 Baseline generators

```python
baseline_sample(t, link, rng)        -> Sample          # healthy network
baseline_server_sample(t, srv, rng)  -> ServerSample    # healthy host
baseline_pod_sample(t, pod, rng)     -> PodSample       # healthy pod
```

`SERVICE_PROFILES` dict keyed by deployment name provides per-service
baseline metrics (rps, latencies, error rate, CPU/RAM scaling factors):

```python
SERVICE_PROFILES = {
    "api-gateway":     {"rps_per_pod": 150, "p50": 3,  "p95": 18,  "p99": 45,  ...},
    "order-service":   {"rps_per_pod": 100, "p50": 12, "p95": 55,  "p99": 120, ...},
    "auth-service":    {"rps_per_pod": 200, "p50": 5,  "p95": 18,  "p99": 40,  ...},
    "payment-service": {"rps_per_pod": 50,  "p50": 25, "p95": 80,  "p99": 180, ...},
    "inventory-db":    {"rps_per_pod": 400, "p50": 2,  "p95": 10,  "p99": 35,  ...},
}
```

### 4.3 Anomaly transforms

Three registries map anomaly label → transform function:

```python
ANOMALY_FUNCS:        dict[str, Callable[[Sample, float], Sample]]        # 11 entries
SERVER_ANOMALY_FUNCS: dict[str, Callable[[ServerSample, float], ServerSample]]  # 7
POD_ANOMALY_FUNCS:    dict[str, Callable[[PodSample, float], PodSample]]  # 13
```

Each transform mutates and returns the sample with realistic feature
combinations. Example:

```python
def apply_pod_oomkilled(p: PodSample, sev: float) -> PodSample:
    p.phase = "OOMKilled"
    p.ready = 0
    p.restart_count += 1
    p.mem_mb_used = p.mem_mb_limit       # was at limit when killed
    p.requests_per_s = 0
    p.cpu_m_used = 0
    p.anomaly, p.severity = "pod_oomkilled", round(sev, 2)
    return p
```

### 4.4 Active simulator (`active_sim.py`)

Runs as a background daemon thread. Each tick:

```python
def _tick(self) -> None:
    now = datetime.now(timezone.utc)
    active = self.active_injections()

    # Split injections by target type
    link_target_inj, link_sibling_inj = {}, {}
    server_target_inj, pod_target_inj = {}, {}
    deployment_target_inj = {}
    for inj in active:
        ... dispatch to correct dict ...

    # Emit 45 link samples
    for link in self.links:
        s = baseline_sample(now, link, self.rng)
        if link_id in link_target_inj:
            s = ANOMALY_FUNCS[anomaly](s, sev)
        samples.append(s)
    self.orch.store.insert_many(samples)

    # Emit 24 server samples + track unhealthy_nodes for kernel_panic
    unhealthy_nodes = set()
    for srv in self.servers:
        ss = baseline_server_sample(now, srv, self.rng)
        if srv.server_id in server_target_inj:
            ss = SERVER_ANOMALY_FUNCS[anomaly](ss, sev)
            if anomaly == "kernel_panic":
                unhealthy_nodes.add(srv.server_id)
    self.orch.store.insert_server_samples(server_samples)

    # Emit 12 pod samples
    pod_sample_by_id = {}
    for pod in self.pods:
        ps = baseline_pod_sample(now, pod, self.rng)
        if pod.node in unhealthy_nodes:
            ps = apply_node_not_ready(ps, 1.0)        # cascade host → pod
        elif pod.pod_id in pod_target_inj:
            ps = POD_ANOMALY_FUNCS[anomaly](ps, sev)
        elif pod.deployment in deployment_target_inj:
            ps = POD_ANOMALY_FUNCS[anomaly](ps, sev)
        pod_sample_by_id[pod.pod_id] = ps

    # Cross-layer cascade: degraded callee → caller gets upstream_timeout_cascade
    self._propagate_downstream(pod_sample_by_id)

    self.orch.store.insert_pod_samples(pod_sample_by_id.values())

    # Detection every N ticks
    if self._tick_counter % self.detect_every_n_ticks == 0:
        self.orch.tick(now_iso)
```

### 4.5 Request-flow propagation

```python
def _propagate_downstream(self, samples: dict[str, PodSample]) -> None:
    # Aggregate health per deployment
    deployment_health = {}
    for pod in self.pods:
        ps = samples[pod.pod_id]
        d = deployment_health.setdefault(pod.deployment, {...})
        d["healthy_replicas"] += int(ps.ready and ps.phase == "Running")
        d["p99_max"] = max(d["p99_max"], ps.p99_latency_ms)
        d["err_max"] = max(d["err_max"], ps.error_rate_pct)

    # For each caller: if any callee is degraded, apply cascade
    for caller, callees in self.application.dependencies.items():
        sev = max(
            replica_loss(callee), err_pct(callee)/50, latency_excess(callee)
            for callee in callees
        )
        if sev > 0.15:
            for pod in self._pods_by_deployment[caller]:
                if samples[pod.pod_id].anomaly == "normal":
                    apply_upstream_timeout_cascade(samples[pod.pod_id], sev * 0.7)
```

---

## 5. Detection (`src/detector.py`)

Three classes, all returning `list[Detection]`.

### 5.1 RuleDetector

Three methods, one per tier:

```python
def detect(self, samples_by_link: dict[str, list[dict]]) -> list[Detection]:
    """11 network anomaly branches."""

def detect_servers(self, samples_by_server: dict[str, list[dict]]) -> list[Detection]:
    """7 server anomaly branches."""

def detect_pods(self, samples_by_pod: dict[str, list[dict]]) -> list[Detection]:
    """13 pod/app anomaly branches.
    Each branch checks the latest sample's (phase, metrics) tuple
    against tuned thresholds. Some branches are deployment-aggregate
    (hpa_thrashing computes CV across pod CPU samples)."""
```

Threshold examples (from actual code):

| Anomaly | Trigger condition |
|---|---|
| `pod_oomkilled` | `phase == "OOMKilled"` |
| `pod_crashloop` | `phase == "CrashLoopBackOff"` |
| `db_connection_pool_exhausted` | `db_used >= 0.95 * db_max AND err_pct > 4` |
| `slow_query` | `slow_queries_5min > 20` |
| `error_rate_spike` | `err_pct > max(3, baseline_err * 20)` |
| `latency_spike` | `p99 > baseline_p99 * 4 AND err_pct < 3` |
| `upstream_timeout_cascade` | `timeouts > 30 AND err_pct > 8` |
| `hpa_thrashing` | `CV(cpu_m) > 0.6 AND mean_cpu_m > 200` |

### 5.2 MLDetector

Random forest over 75-dim window features (15 base × 5 stats). Trained
offline by `scripts/train_classifier.py`. Trained on the 6 original
network anomalies only — **does not know server/pod anomalies**.

```python
def detect(self, samples_by_link: dict[str, list[dict]]) -> list[Detection]:
    """Window each link's samples → feature vector → predict_proba.
    Returns Detection only if max class confidence > 0.5 and label != normal."""
```

### 5.3 IsolationForestDetector

One forest per service. Bootstrapped on 30s of healthy baseline at first
boot. Skips pods that rules already labeled.

```python
FEATURES = ["cpu_m_used", "mem_mb_used", "requests_per_s",
            "error_rate_pct", "p50_latency_ms", "p95_latency_ms",
            "p99_latency_ms", "active_connections", "db_connections_used"]

def fit_from_samples(self, samples_by_deployment, contamination=0.05):
    for deployment, samples in samples_by_deployment.items():
        X = np.array([[float(s.get(f, 0)) for f in self.FEATURES] for s in samples])
        scaler = StandardScaler().fit(X)
        clf = IsolationForest(n_estimators=50, contamination=contamination, ...)
        clf.fit(scaler.transform(X))
        self.models[deployment] = clf
        self.scalers[deployment] = scaler

def detect_pods(self, samples_by_pod) -> list[Detection]:
    # Skip if rules already fired (anomaly != "normal")
    # Score: clf.decision_function returns negative for outliers
    # Output label: "anomaly_iforest" with top_outlier_features evidence
```

---

## 6. LLM agent (`src/llm_agent.py`)

### 6.1 Tool schema (9 tools)

```python
TOOL_SCHEMAS = [
    {"name": "get_metrics",          ...},   # link or server time-series
    {"name": "get_topology",         ...},
    {"name": "get_neighbor_state",   ...},
    {"name": "get_server_state",     ...},
    {"name": "get_rack_servers",     ...},   # for net→host correlation
    {"name": "get_pod_state",        ...},
    {"name": "get_service_deps",     ...},   # for service→upstream correlation
    {"name": "get_deployment_state", ...},
    {"name": "get_node_pods",        ...},   # for host→pod correlation
    {"name": "query_incident_history", ...}, # RAG
]
```

### 6.2 AgentContext

The orchestrator builds this and passes to the agent:

```python
@dataclass class AgentContext:
    get_metrics: Callable[[str, str, str], dict]
    get_topology: Callable[[str], dict]
    get_neighbor_state: Callable[[str], dict]
    get_server_state: Callable[[str], dict]
    get_rack_servers: Callable[[str], list]
    get_pod_state: Callable[[str], dict]
    get_service_deps: Callable[[str], dict]
    get_deployment_state: Callable[[str], dict]
    get_node_pods: Callable[[str], list]
    incident_store: IncidentStore
```

### 6.3 Diagnose entry point

```python
def diagnose(self, detection: Detection, summary: dict) -> dict:
    """Returns:
       {
         "root_cause": str,
         "confidence": float,
         "evidence": list[str],
         "correlated_links": list[str],
         "suggested_actions": [
           {"action": str, "target": str, "rationale": str, "requires_approval": bool},
           ...
         ],
         "references_past_incidents": list[str],   # RAG hits
       }
    """
    if self.has_real_llm():
        return self._diagnose_with_claude(detection, summary)
    return self._diagnose_fallback(detection, summary)
```

### 6.4 Fallback decision tree

31 elif branches, one per anomaly label. Each branch:

1. Pulls anomaly-specific evidence from `detection.evidence`
2. Builds 3-5 evidence bullets with vendor/OS-aware language
3. Builds 1-3 actions with `requires_approval` flag set per action type
4. Optionally queries cross-layer tools to add correlation evidence

After the per-label branch, three correlation passes run:

```python
# Pass 1 — Network → host
if detection.label in {"silent_loss", "congestion"}:
    rack_servers = ctx.get_rack_servers(link_id)
    bad = [s for s in rack_servers if s.anomaly != "normal" or ...]
    if bad:
        evidence.insert(0, f"Server {bad[0].server_id} unhealthy")
        correlated.insert(0, bad[0].server_id)
        actions.insert(0, investigate(bad[0].server_id))

# Pass 2 — Host → pod
if detection.label in POD_DIAGNOSIS_LABELS:
    pod = ctx.get_pod_state(detection.link_id)
    if pod.found:
        srv = ctx.get_server_state(pod.node)
        if srv.found and srv.anomaly != "normal":
            evidence.insert(0, f"Node {pod.node} has anomaly {srv.anomaly}")
            ...

# Pass 3 — Service → upstream
if detection.label == "upstream_timeout_cascade":
    pod = ctx.get_pod_state(detection.link_id)
    deps = ctx.get_service_deps(pod.deployment)
    for callee in deps.callees:
        state = ctx.get_deployment_state(callee)
        if state.replicas_ready < state.replicas_desired or state.p99_max > 500:
            evidence.insert(0, f"Downstream '{callee}' degraded")
            actions.insert(0, investigate(callee))
            break
```

### 6.5 Real LLM mode

When `ANTHROPIC_API_KEY` is set and `anthropic` package is installed,
`_diagnose_with_claude` runs a tool-calling loop:

1. Build system prompt with detection details + summary
2. Pass `TOOL_SCHEMAS` + tools to Claude API
3. Loop: receive tool calls, dispatch to AgentContext, return results
4. When Claude returns text without tool_use blocks, parse as final diagnosis
5. Schema-validate response against the diagnose return contract

Max 8 iterations to prevent runaway. Returns the same dict shape as fallback.

---

## 7. Orchestrator (`src/orchestrator.py`)

### 7.1 Tick

```python
def tick(self, end_ts: str) -> list[dict]:
    """Single detection pass over the last `window_seconds`."""
    end = datetime.fromisoformat(end_ts)
    start = end - timedelta(seconds=self.window_seconds)

    # 1. Load samples from all 3 tiers
    by_link    = self._group_by_link(self.store.window(start_ts, end_ts))
    by_server  = self.store.all_server_samples_window(start_ts, end_ts)
    by_pod     = self.store.all_pod_samples_window(start_ts, end_ts)

    # 2. Run all detectors in parallel
    rule_dets         = self.rules.detect(by_link)
    ml_dets           = self.ml.detect(by_link)               if self.ml.is_ready() else []
    server_rule_dets  = self.rules.detect_servers(by_server)
    pod_rule_dets     = self.rules.detect_pods(by_pod)
    iforest_dets      = self.iforest.detect_pods(by_pod)      if self.iforest.is_ready() else []

    # 3. Dedupe (keep highest-confidence per link/server/pod)
    all_dets = self._dedupe(rule + ml + server + pod + iforest)

    # 4. Cooldown filter (skip if same anomaly was diagnosed in last N seconds)
    ...

    # 5. For each new detection: diagnose + execute actions + persist
    for det in new_detections:
        if self._open_by_link.get(det.link_id):
            continue   # already have an open incident
        summary = prompt_summary(rows)
        diagnosis = self.agent.diagnose(det, summary)

        # Bandit re-rank
        actions = self.bandit.rank_actions(det.label, det.severity,
                                            diagnosis["suggested_actions"])
        diagnosis["suggested_actions"] = actions

        # Execute actions through approval gate
        executed = []
        for spec in actions:
            result = approve_and_execute(spec, self.approver)
            executed.append(result)
            if result.status == "executed":
                self.bandit.record_pull(det.label, det.severity, spec["action"])

        # Persist incident
        incident_id = self.store.create_incident(
            det.timestamp, det.link_id, det.label, det.confidence,
            det.severity, det.source, det.evidence,
            diagnosis_json=json.dumps(diagnosis),
            actions_json=json.dumps([asdict(r) for r in executed])
        )
        self._open_by_link[det.link_id] = incident_id

    # 6. Auto-resolve if telemetry returned to normal
    self._resolve_if_cleared(by_link, end_ts)
```

### 7.2 Tool dispatchers

```python
def _tool_get_pod_state(self, pod_id) -> dict:
    latest = self.store.latest_per_pod(as_of=self._now)
    r = next((row for row in latest if row["pod_id"] == pod_id), None)
    if not r: return {"pod_id": pod_id, "found": False}
    return {"pod_id": pod_id, "found": True, "deployment": r["deployment"],
            "node": r["node"], "phase": r["phase"], ...}

def _tool_get_service_deps(self, deployment) -> dict:
    deps = APPLICATION["dependencies"]
    return {"deployment": deployment,
            "callees": deps.get(deployment, []),
            "callers": [c for c, callees in deps.items() if deployment in callees]}

def _tool_get_deployment_state(self, deployment) -> dict:
    rows = self.store.pods_by_deployment(deployment, as_of=self._now)
    return {"deployment": deployment, "found": bool(rows),
            "replicas_desired": len(rows),
            "replicas_ready": sum(1 for r in rows if r["ready"] and r["phase"] == "Running"),
            "p99_max_ms": max(r["p99_latency_ms"] for r in rows),
            "error_rate_max_pct": max(r["error_rate_pct"] for r in rows),
            ...}
```

### 7.3 Resolution + bandit credit

```python
def _resolve_if_cleared(self, by_link, end_ts):
    for link_id, rows in by_link.items():
        if link_id not in self._open_by_link: continue
        if rows[-1]["anomaly"] == "normal" and rows[-1]["link_up"] == 1:
            inc_id = self._open_by_link.pop(link_id)
            self.store.update_incident(inc_id, resolved_at=end_ts)
            self._record_bandit_outcome(inc_id, end_ts, success=True)

def _record_bandit_outcome(self, incident_id, end_ts, success):
    row = self.store.conn.execute(
        "SELECT detected_at, label, severity, actions_json FROM incidents WHERE id = ?",
        [incident_id]
    ).fetchone()
    actions = json.loads(row["actions_json"])
    ttr = (parse(end_ts) - parse(row["detected_at"])).total_seconds()
    for a in actions:
        if a["status"] == "executed":
            self.bandit.record_outcome(row["label"], row["severity"],
                                        a["action"], success, ttr)
```

---

## 8. Bandit (`src/bandit.py`)

### 8.1 Algorithm

UCB (Upper Confidence Bound) with Laplace-smoothed success rate:

```python
class ArmStats:
    pulls: int = 0
    successes: int = 0
    total_seconds_to_resolve: float = 0.0

    @property
    def success_rate(self) -> float:
        return (self.successes + 1) / (self.pulls + 2)   # Laplace smoothing

    def ucb_score(self, total_pulls) -> float:
        if self.pulls == 0: return 1.0          # untried gets optimism
        explore = sqrt(2 * log(total_pulls) / self.pulls)
        return self.success_rate + 0.3 * explore
```

### 8.2 Context

`(anomaly_label, severity_bucket)` where bucket is `"low" | "medium" | "high"`
based on severity threshold 0.33 / 0.66.

### 8.3 Cold-start guard

`rank_actions` only re-sorts when `total_pulls >= 10` for the context.
Below that threshold, the agent's original action order passes through
unchanged.

### 8.4 Persistence

`data/bandit.json` written after every outcome update. Format:
`{"<context>||<action>": {"pulls": N, "successes": K, "total_seconds_to_resolve": T}}`

### 8.5 Honest limitations (documented in module docstring)

- Not full RL — fixed action space, no policy gradient
- Coarse reward signal (incident resolved yes/no, not partial credit)
- All executed actions share equal credit for resolution
- Exploration only via UCB optimism, no epsilon-greedy or Thompson sampling

---

## 9. Actuators (`src/actuators.py`)

### 9.1 Action registry (13 entries)

| Action | Tier | Function |
|---|---|---|
| `investigate` | Auto | `investigate(target)` |
| `restart_pod` | Auto | `restart_pod(target)` |
| `scale_hpa` | Auto | `scale_hpa(target)` |
| `rate_limit` | Approve | `rate_limit(target)` |
| `null_route` | Approve | `null_route(target)` |
| `ecn_mark` | Approve | `ecn_mark(target)` |
| `bgp_drain` | Approve | `bgp_drain(target)` |
| `replace_optics` | Approve | `replace_optics(target)` |
| `rollback_deployment` | Approve | `rollback_deployment(target)` |
| `drain_node` | Approve | `drain_node(target)` |
| `expand_pvc` | Approve | `expand_pvc(target)` |
| `increase_memory_limit` | Approve | `increase_memory_limit(target)` |
| `increase_pool_size` | Approve | `increase_pool_size(target)` |

All emit `[MOCK]` log lines. Production swap: replace function bodies
with NETCONF/gNMI/kubectl calls.

### 9.2 Approval gate

```python
def approve_and_execute(spec: dict, approver: Callable[[dict], bool]) -> ActionResult:
    if not spec.get("requires_approval", False):
        return ACTUATORS[spec["action"]](spec["target"])    # auto-execute
    if approver and approver(spec):
        return ACTUATORS[spec["action"]](spec["target"])    # approved
    return ActionResult(spec["action"], spec["target"],
                        status="pending_approval", detail="awaiting human")
```

`auto_approve_readonly` is the default approver: returns True for
`requires_approval=False` actions, False otherwise.

### 9.3 Approval API

```python
POST /api/incidents/{id}/approve
```

When clicked, this iterates over the incident's pending actions and
runs them through the actuator with an "approved" flag.

---

## 10. RAG (`src/incident_store.py`)

### 10.1 Index

TF-IDF over a synthesized document per past incident:

```python
def to_doc(self) -> str:
    return f"{self.label} {self.symptoms} {self.root_cause} {self.fix} {' '.join(self.tags)}"
```

Vectorizer: `sklearn.TfidfVectorizer(ngram_range=(1,2), max_features=2000)`.

### 10.2 Retrieval

```python
def topk(self, query: str, k: int = 3) -> list[tuple[Incident, float]]:
    """Returns top-k (incident, similarity) pairs by cosine."""
    qv = self.vectorizer.transform([query])
    scores = (self.matrix @ qv.T).toarray().flatten()
    idx = scores.argsort()[::-1][:k]
    return [(self.items[i], scores[i]) for i in idx if scores[i] > 0.05]
```

### 10.3 Persistence

`data/incidents.pkl` — pickled list of dataclasses. Reseeded by
`scripts/seed_incidents.py`. **25 incidents** across all 31 anomaly
labels.

---

## 11. API (`src/api.py`)

### 11.1 Lifespan startup sequence

```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Build orchestrator (creates store, agent, RAG, bandit)
    # 2. Train classifier if missing (~30s, 75-feature RandomForest)
    # 3. Start active simulator
    # 4. Bootstrap IsolationForest:
    #    await asyncio.sleep(30)
    #    fit on 30s of healthy baseline
    #    save to data/iforest.pkl
    yield
    # Shutdown: stop sim, close DB
```

### 11.2 Endpoint list

```
GET  /                              dashboard.html
GET  /api/status                    ready, counts, mode
GET  /api/topology                  links + servers + pods + anomaly catalog
GET  /api/topology/global           level 0 — DCs + WAN
GET  /api/topology/site/{site}      level 1 — one DC
GET  /api/topology/fabric/{site}    level 2 — spine/leaf
GET  /api/topology/rack/{site}/{leaf}   level 3 — servers under leaf
GET  /api/topology/pods/{server}    level 4 — pods on server
GET  /api/servers/inventory         all 24 servers
GET  /api/servers/latest            latest sample per server
GET  /api/servers/{id}/metrics?n=60 server time-series
GET  /api/application               OrderFlow spec + dependencies
GET  /api/deployments               5 deployments, aggregated
GET  /api/pods                      all 12 pods
GET  /api/pods/{id}/metrics?n=60    pod time-series
GET  /api/links/latest              latest sample per link
GET  /api/metrics/{id}?n=60         link time-series
GET  /api/incidents?limit=20        incident list
GET  /api/incidents/{id}            single incident detail
POST /api/incidents/{id}/approve    execute pending actions
POST /api/inject                    create injection
GET  /api/injections                active injections
DELETE /api/injections/{id}         clear specific injection
POST /api/clear                     clear all injections
POST /api/pause                     pause simulator
POST /api/resume                    resume simulator
GET  /api/bandit/summary            bandit learned state
```

### 11.3 Request/response shapes

`POST /api/inject`:
```json
{ "anomaly": "slow_query",
  "link_id": "inventory-db",
  "severity": 0.9,
  "duration_s": 60 }
```

`GET /api/incidents/{id}` response:
```json
{
  "id": 42,
  "detected_at": "2026-04-27T16:30:00.000Z",
  "resolved_at": null,
  "link_id": "payment-service-c0efd-a1b2",
  "label": "upstream_timeout_cascade",
  "confidence": 0.85,
  "severity": 0.95,
  "detector": "rule",
  "diagnosis": {
    "root_cause": "Cascading failure from downstream service 'inventory-db'",
    "confidence": 0.85,
    "evidence": ["Downstream 'inventory-db' has p99=564ms ...", "..."],
    "correlated_links": ["inventory-db"],
    "suggested_actions": [
      {"action": "investigate", "target": "inventory-db",
       "rationale": "...", "requires_approval": false}
    ],
    "references_past_incidents": ["INC-1789"]
  },
  "actions": [
    {"action": "investigate", "target": "inventory-db",
     "status": "executed", "detail": "Deep-dive opened on inventory-db"}
  ]
}
```

---

## 12. Frontend (`templates/dashboard.html`)

Single-file HTML with embedded CSS + vanilla JavaScript. ~1900 lines.

### 12.1 Tab system

```javascript
let activeTab = 'infrastructure';
function switchTab(tab) {
    activeTab = tab;
    $('main-infra').style.display = tab === 'infrastructure' ? '' : 'none';
    $('main-apps').style.display  = tab === 'applications' ? '' : 'none';
    if (tab === 'applications') { renderServiceMesh(); renderDeployments(); }
}
```

### 12.2 Drill-down state

```javascript
let view = { level: 'global', site: null, leaf: null, server: null };
//                global → site → fabric → rack → pods
```

Each level has a renderer:
- `renderGlobal(svg, data)` — DCs as boxes, WAN edges
- `renderSite(svg, data)` — transit/edge/spine/leaf hierarchy
- `renderFabric(svg, data)` — spine/leaf mesh with health colors
- `renderRack(svg, data)` — server cards with vendor stripe + metric bars
- `renderNodePods(svg, data)` — pod cards with phase badges + bars

### 12.3 Telemetry dispatch

```javascript
async function refreshMetrics() {
    if (!selectedLink) return;
    if (selectedLink.includes('/srv'))      return refreshServerMetrics(selectedLink);
    if (window._podSet.has(selectedLink))   return refreshPodMetrics(selectedLink);
    // else: link metrics
    fetchJSON(`/api/metrics/${selectedLink}?n=60`).then(...);
}
```

### 12.4 Polling

```javascript
setInterval(refresh, 2500);  // 2.5s polling interval
```

Refresh sequence: status → incidents → injections → topology → telemetry.

---

## 13. Test entry points

```
scripts/run_demo.py        ← interactive: injects scenario, prints incidents
scripts/seed_incidents.py  ← rebuilds RAG store from 25 hand-written cases
scripts/train_classifier.py ← retrains network classifier (45s)
```

Direct Python integration test (no uvicorn):

```python
from src.orchestrator import Orchestrator
from src.active_sim import ActiveSimulator
orch = Orchestrator()
sim = ActiveSimulator(orch, sample_interval_s=2.0, detect_every_n_ticks=1)
sim.inject("slow_query", "inventory-db", 0.9, 60)
for _ in range(3): sim._tick()
print(orch.store.open_incidents())   # ← 3 incidents (1 direct + 2 cascade)
```

---

## 14. Configuration

| Setting | Default | Where |
|---|---|---|
| `sample_interval_s` | 2.0 | `ActiveSimulator.__init__` |
| `detect_every_n_ticks` | 5 | `ActiveSimulator.__init__` |
| `window_seconds` | 60 | `Orchestrator.__init__` |
| `iforest contamination` | 0.03 | `api.py::lifespan` |
| `bandit cold-start threshold` | 10 pulls | `bandit.py::rank_actions` |
| `polling interval (UI)` | 2500 ms | `dashboard.html::setInterval` |

---

## 15. Known limits + future work

- **Network classifier** trained only on 6 original anomalies, doesn't
  recognize server/pod ones. Acceptable since rules cover the others.
- **Single-process design** — sim, API, detector all in one PID
- **No persistent telemetry purge** — DB grows unbounded; acceptable for
  short demos but a real deployment needs a `DELETE WHERE timestamp < ...`
- **Bandit is not RL** — see §8.5
- **Fallback diagnosis is deterministic** — no learned dispatch. If you
  want a richer prior, swap in a small LLM with `ANTHROPIC_API_KEY`.
