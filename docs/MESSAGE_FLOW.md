# NetOps-AI — Message Flow

> **Documentation index:**
> - [HIGH_LEVEL_ARCHITECTURE.md](HIGH_LEVEL_ARCHITECTURE.md) — system architecture overview
> - [HLD.md](HLD.md) — design rationale, problem framing, anomaly catalog
> - [LLD.md](LLD.md) — module-by-module implementation details
> - **MESSAGE_FLOW.md** (this document) — runtime call flow, sequences
> - [WORKFLOW.md](WORKFLOW.md) — operator procedures, demo scenarios

End-to-end request tracing from "user clicks Inject" to "incident visible
in UI with diagnosis and suggested actions."

## 1. Inject → detect → diagnose → act

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant UI as Dashboard
    participant API as FastAPI
    participant SIM as Active Sim
    participant ORCH as Orchestrator
    participant DET as Detectors
    participant AGENT as LLM Agent
    participant RAG as Incident KB
    participant ACT as Actuators
    participant DB as SQLite

    User->>UI: click "Inject"
    UI->>API: POST /api/inject
    API->>SIM: sim.inject(anomaly, link, severity, dur)
    SIM-->>API: {injection_id, ...}
    API-->>UI: 200 OK
    UI-->>User: chip appears in control bar

    loop every 2s (sim tick)
        SIM->>SIM: sample 45 links<br/>apply active injections
        SIM->>DB: insert_many(samples)
    end

    loop every 10s (orchestrator tick)
        ORCH->>DB: read last 30s window
        DB-->>ORCH: samples_by_link
        ORCH->>DET: detect(samples)
        DET-->>ORCH: [Detection(...)]
        ORCH->>ORCH: dedupe + cooldown

        loop for each new detection
            ORCH->>AGENT: diagnose(detection)

            Note over AGENT: Tool-use loop<br/>(2-3 rounds typical)

            AGENT->>ORCH: tool call: get_metrics(link_id)
            ORCH->>DB: SELECT window
            DB-->>ORCH: stats
            ORCH-->>AGENT: metrics

            AGENT->>ORCH: tool call: get_neighbor_state(link_id)
            ORCH->>DB: SELECT latest per sibling
            DB-->>ORCH: sibling states
            ORCH-->>AGENT: neighbors

            AGENT->>RAG: query_incident_history("syn flood")
            RAG-->>AGENT: top-3 past incidents

            AGENT-->>ORCH: Diagnosis {<br/>  root_cause,<br/>  evidence,<br/>  correlated_links,<br/>  suggested_actions,<br/>  references<br/>}

            ORCH->>DB: save incident + actions

            loop for each suggested action
                alt action is read-only (investigate)
                    ORCH->>ACT: execute
                    ACT-->>ORCH: ActionResult(executed)
                else action is destructive
                    ORCH->>ORCH: mark pending_approval
                end
            end
        end
    end

    loop every 2.5s (UI poll)
        UI->>API: GET /api/status
        UI->>API: GET /api/incidents
        UI->>API: GET /api/links/latest
        UI->>API: GET /api/injections
        API->>DB: SELECT ...
        DB-->>API: rows
        API-->>UI: JSON
        UI-->>User: re-render topology + incidents
    end

    User->>UI: click yellow "rate_limit" action
    UI->>API: POST /api/incidents/{id}/approve
    API->>ACT: execute pending actions
    ACT->>DB: update action.status = executed
    API-->>UI: 200 OK
```

## 2. Key timings

| Event | Latency |
|---|---|
| Sim tick interval | 2s |
| Orchestrator tick interval | 10s |
| UI poll interval | 2.5s |
| First incident visible after injection | 12-15s |
| LLM diagnosis (rule-based fallback) | ~100ms |
| LLM diagnosis (real Claude with tool loop) | 2-5s |

## 3. Drill-down navigation flow

```mermaid
stateDiagram-v2
    [*] --> Global

    Global: Global view<br/>3 DC boxes + WAN ring + transits
    Site: Site view (e.g. dc-east)<br/>transits → edges → spines → fabric summary
    Fabric: Fabric view<br/>2 spines × 4 leaves with 8 links

    Global --> Site: click a DC box
    Site --> Fabric: click "Expand Fabric"
    Site --> Global: click "Global" in breadcrumb
    Fabric --> Site: click site name in breadcrumb
    Fabric --> Global: click "Global" in breadcrumb

    note right of Site
        Level 1 shows all tiers above the fabric.
        Individual links clickable (edge-to-spine,
        transit uplinks, etc.)
    end note

    note right of Fabric
        Level 2 shows the full spine/leaf mesh.
        Click any link to see its 60s telemetry
        in the sparklines panel.
    end note
```

## 4. The sibling-correlation scenario

The canonical demo. When a fabric link fails, its sibling absorbs the
shifted traffic and becomes congested. A naive pipeline would diagnose
them as two independent incidents. The agent correlates.

```mermaid
sequenceDiagram
    autonumber
    User->>SIM: inject link_down on dc-eu/leaf3-spine2

    par Both symptoms manifest simultaneously
        SIM->>DB: leaf3-spine2: link_up=0, BGP flaps
    and
        SIM->>DB: leaf3-spine1: queue↑, rtt↑, loss↑<br/>(absorbing shifted traffic)
    end

    Note over DET: Orchestrator tick fires

    DET->>ORCH: Detection A: link_down on leaf3-spine2
    DET->>ORCH: Detection B: congestion on leaf3-spine1

    par Two diagnoses in parallel
        ORCH->>AGENT: diagnose(A: link_down)
        AGENT->>AGENT: RAG → INC-1103
        AGENT-->>ORCH: "Physical link failure"<br/>actions: [bgp_drain, investigate]
    and
        ORCH->>AGENT: diagnose(B: congestion)
        AGENT->>ORCH: get_neighbor_state(leaf3-spine1)
        ORCH-->>AGENT: {leaf3-spine2: {link_up: 0}}
        Note over AGENT: Sees sibling is DOWN!<br/>Reframes diagnosis
        AGENT-->>ORCH: "Traffic shift from failed link<br/>dc-eu/leaf3-spine2 (not originated locally)"<br/>correlated: [leaf3-spine2]<br/>actions: [investigate dc-eu/leaf3-spine2]
    end

    Note over UI: UI shows 2 incidents.<br/>Incident B's action points at Incident A's link —<br/>the real culprit, not the symptom.
```

**Without the agent**, the recommended action for incident B would be
`ecn_mark` (treat the congestion). **With the agent**, the action is
`investigate leaf3-spine2` (fix the real problem). Different diagnosis,
different action — that's what the LLM contributes.

## 5. Error paths

**Agent timeout / API error:** The agent's `_call_claude()` method has
a 6-iteration cap on the tool-use loop. If that's exceeded, or the
Anthropic API fails, the orchestrator falls through to `_fallback_diagnosis()`
which produces the same JSON schema using deterministic rules. This is
why the system works identically with or without an API key — the UI
status bar just shows `llm: claude` vs `llm: fallback`.

**Detector divergence:** If the rule detector and ML detector disagree,
the rule detector wins (it's the source of truth for known signatures).
`_dedupe()` keeps whichever fired first within a 60-second cooldown
window per (link_id, label) pair.

**Duplicate injections:** The injection queue is keyed by injection ID,
not link ID. Multiple injections on the same link compose additively
in severity, with the most-recent winning for the `anomaly` label. The
"Clear all" button removes every active injection; the × on each chip
removes one.

**Database contention:** SQLite with `check_same_thread=False` plus a
module-level lock on writes. The sim thread writes ~45 rows every 2s.
The orchestrator and API read. No conflicts observed in testing.

---

## Kubernetes + application flow (extension)

The message flow for pod/app anomalies follows the same
**observation → detection → diagnosis → action** pattern as network
anomalies, with two new wrinkles: the cross-layer correlation tool calls,
and the contextual bandit re-ranking the agent's action list.

### Sample emission

Each 2-second tick now emits three parallel streams, inserted into three
separate SQLite tables:

| Stream | Table | Rows/tick | Owned by |
|---|---|---|---|
| Link samples | `samples` | 45 | `simulator.baseline_sample()` + anomaly transforms |
| Server samples | `server_samples` | 24 | `simulator.baseline_server_sample()` + transforms |
| Pod samples | `pod_samples` | 12 | `simulator.baseline_pod_sample()` + transforms |

Pod samples go through an extra step before insertion: the request-flow
engine (`active_sim.py::_propagate_downstream`) walks the application's
call graph and applies `upstream_timeout_cascade` to callers of degraded
downstream services. This is how a single DB injection produces 3+
incidents (the DB itself plus every upstream pod).

### Detection dispatch

Each tick, `Orchestrator.tick()` queries all three tables over its
60-second window and runs five detectors in parallel:

```
by_link    = store.window(start, end)
by_server  = store.all_server_samples_window(start, end)
by_pod     = store.all_pod_samples_window(start, end)

rule_dets         = rules.detect(by_link)
ml_dets           = ml.detect(by_link)            # random forest
server_rule_dets  = rules.detect_servers(by_server)
pod_rule_dets     = rules.detect_pods(by_pod)
iforest_dets      = iforest.detect_pods(by_pod)   # per-service IForest

all_dets = dedupe(rule_dets + ml_dets + server_rule_dets + pod_rule_dets + iforest_dets)
```

The IForest detector only fires on pods where no rule has already matched
(`anomaly != "normal"` in the pod sample, meaning an injected label is
live). This prevents double-firing.

### Agent diagnosis — cross-layer correlation

After detection, the agent's fallback diagnosis runs its 31-branch
decision tree, then applies three correlation passes that make tool calls
to check across layers:

**Pass 1 — Network to host:**
```
if label in {silent_loss, congestion}:
    servers = get_rack_servers(link_id)
    bad = [s for s in servers if s.anomaly != "normal" or mem/disk > 90% or !reachable]
    if bad:
        correlated.insert(0, bad[0].server_id)
        evidence.insert(0, f"Server {bad[0]} unhealthy — {anomaly}")
        actions.insert(0, investigate(bad[0]))
```

**Pass 2 — Pod to host:**
```
if label in POD_DIAGNOSIS_LABELS:
    pod = get_pod_state(pod_id)
    srv = get_server_state(pod.node)
    if srv.anomaly != "normal":
        correlated.insert(0, pod.node)
        evidence.insert(0, f"Node {pod.node} has server-level anomaly '{srv.anomaly}'")
        actions.insert(0, investigate(pod.node))
```

**Pass 3 — Upstream cascade to root cause:**
```
if label == upstream_timeout_cascade:
    pod = get_pod_state(pod_id)
    deps = get_service_deps(pod.deployment)   # returns callees + callers
    for callee in deps.callees:
        state = get_deployment_state(callee)
        if state.replicas_ready < state.replicas_desired or state.p99_max > 500:
            correlated.insert(0, callee)
            evidence.insert(0, f"Downstream '{callee}' has {state.replicas_ready}/{state.replicas_desired} ready")
            actions.insert(0, investigate(callee))
            break
```

The consequence: the first suggested action always points at the root,
not the symptom. For a slow_query on the DB cascading up to api-gateway,
api-gateway's diagnosis suggests `investigate → inventory-db` as action #1,
even though the alert itself is on api-gateway.

### Contextual bandit — adaptive action selection

Between the agent's diagnosis and the actuator call, `Orchestrator.tick()`
hands the action list to the bandit:

```
actions = diagnosis["suggested_actions"]
actions = self.bandit.rank_actions(det.label, det.severity, actions)
```

The bandit keeps stats per `(context, action)` where
`context = f"{anomaly_label}:{severity_bucket}"` (buckets: low < 0.33,
medium < 0.66, high). Each arm tracks pulls, successes, and
mean-time-to-resolve. Re-ranking uses UCB:

```
score = success_rate + 0.3 * sqrt(2 * ln(total_pulls) / arm_pulls)
```

Re-ranking is **gated on total_pulls >= 10 per context** — below that
threshold the agent's original order passes through. This avoids the
bandit pretending to have learned something from 2 data points.

When an action executes successfully (`result.status == "executed"`),
the orchestrator calls `bandit.record_pull()`. When the incident
resolves, `_record_bandit_outcome()` credits every executed action with
equal share of the wall-clock time-to-resolve.

**Honest limit**: this is not reinforcement learning. The bandit can't
learn new actions, can't assign partial credit, and uses a very noisy
"incident resolved" signal. It's a useful re-ranker, not a policy.
The bandit's state is exposed at `/api/bandit/summary` so you can watch
it learn (or not).

### Tiered approval gate

Actions carry a `requires_approval` flag set by the diagnosis branch:

- **Auto-execute** (reversible, low blast-radius): `investigate`,
  `restart_pod`, `scale_hpa`
- **Approval required** (persistent state change or scheduling impact):
  `rollback_deployment`, `drain_node`, `expand_pvc`,
  `increase_memory_limit`, `increase_pool_size`,
  `null_route`, `replace_optics`, `rate_limit`, `ecn_mark`, `bgp_drain`

`actuators.approve_and_execute()` checks the flag: auto actions run
immediately, approval-required actions return `status=pending_approval`
and wait for a click on the incident card's yellow button.

### Full cascade walkthrough

Inject `slow_query` on `inventory-db` (deployment) at severity 0.9:

```
t=0    sim applies slow_query transform to 1 pod sample
       p99: 43ms → 498ms, slow_queries_5min: 0 → 95

t=0    propagate_downstream: inventory-db's p99 now > 2x baseline (35 * 2 = 70ms)
       payment-service depends on inventory-db → apply upstream_timeout_cascade
       to both payment-service pods

t=2    tick #1: detector runs
       rules.detect_pods sees:
         - inventory-db pod: slow_queries > 20 → slow_query detection
         - 2 payment-service pods: timeouts > 30 + err > 8 → upstream_timeout_cascade
       3 detections dedupe to 3 incidents

t=2    agent.diagnose runs for each:
         slow_query  → branch 9: "95 slow queries in 5 min, p99 603ms"
                        RAG: INC-1745 (autovacuum fix)
                        actions: [investigate]
         upstream_timeout_cascade → branch 13 + Pass 3:
                        get_service_deps("payment-service") → callees=["inventory-db"]
                        get_deployment_state("inventory-db") → p99_max=603ms
                        correlated: ["inventory-db"]
                        actions: [investigate→inventory-db, investigate→own_pod]

t=2    bandit.rank_actions — no history for these contexts yet → no re-rank
       actuator executes 5 investigate() calls (all auto-tier)
       bandit.record_pull fires 5 times

t=N    operator fixes the DB (VACUUM ANALYZE, or in demo: Clear All)
       next tick: pod samples back to normal
       _resolve_if_cleared closes 3 incidents
       _record_bandit_outcome credits all 5 pulls as successful
       bandit summary at /api/bandit/summary now shows:
         "slow_query:high": [{investigate, pulls=1, successes=1}]
         "upstream_timeout_cascade:high": [{investigate, pulls=4, successes=4}]
```

Over many such cycles, if `rollback_deployment` consistently resolves
`error_rate_spike` faster than `investigate`, the bandit will start
surfacing `rollback_deployment` as action #1.
