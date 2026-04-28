# NetOps-AI — High-Level Architecture

This document is the architecture overview. For full design rationale see
[HLD.md](HLD.md). For implementation details see [LLD.md](LLD.md). For
runtime behavior see [MESSAGE_FLOW.md](MESSAGE_FLOW.md). For operational
procedures see [WORKFLOW.md](WORKFLOW.md).

---

## 1. System purpose

NetOps-AI is a reference platform for **LLM-assisted incident management
across a multi-datacenter network, server fleet, and Kubernetes-hosted
microservice application**. It demonstrates the
**observe → detect → diagnose → act** loop with cross-layer correlation,
RAG-grounded reasoning, and human-in-the-loop remediation.

The system simulates a realistic production environment, injects controlled
faults, and observes how an LLM agent diagnoses them and proposes actions.
Every layer is replaceable with a real production equivalent.

---

## 2. Architectural layers

```
┌────────────────────────────────────────────────────────────────────┐
│                       PRESENTATION                                 │
│  Web Dashboard (HTML/SVG)                                          │
│  · Infrastructure tab (5-level drill-down)                         │
│  · Applications tab (service mesh)                                 │
│  · Telemetry sparklines                                            │
└──────────────────────────────┬─────────────────────────────────────┘
                               │ HTTP / JSON
┌──────────────────────────────▼─────────────────────────────────────┐
│                       API LAYER                                    │
│  FastAPI · 17 endpoints · Pydantic validation                      │
└──────────────────────────────┬─────────────────────────────────────┘
                               │
┌──────────────────────────────▼─────────────────────────────────────┐
│                       ORCHESTRATION                                │
│  Orchestrator · 10-second tick · dedupe · cooldown · resolution    │
└──┬──────────────┬──────────────┬──────────────┬───────────────┬────┘
   │              │              │              │               │
┌──▼──┐      ┌────▼────┐    ┌────▼────┐    ┌────▼─────┐    ┌────▼────┐
│ SIM │      │DETECT   │    │  AGENT  │    │ ACTUATE  │    │ BANDIT  │
│     │      │         │    │         │    │          │    │         │
│Live │      │Rules    │    │9 tools  │    │13 actions│    │UCB      │
│tick │      │MLClass  │    │31 fall- │    │auto-tier │    │ranking  │
│81/s │      │IForest  │    │backs    │    │approve   │    │         │
└──┬──┘      └────┬────┘    └────┬────┘    └─────┬────┘    └────┬────┘
   │              │              │               │              │
┌──▼──────────────▼──────────────▼───────────────▼──────────────▼────┐
│                       STORAGE                                      │
│  SQLite · 4 tables (samples, server_samples, pod_samples, incidents)│
│  Pickle · classifier.pkl, iforest.pkl, incidents.pkl               │
│  JSON · bandit.json                                                 │
└────────────────────────────────────────────────────────────────────┘
```

---

## 3. Component responsibilities

| Component | Role | Source | LOC |
|---|---|---|---|
| **Web dashboard** | Visualization, injection control, incident review | `templates/dashboard.html` | 1900 |
| **REST API** | Endpoint surface, lifespan, validation | `src/api.py` | 670 |
| **Orchestrator** | Tick loop, detector dispatch, agent invocation, action execution | `src/orchestrator.py` | 490 |
| **Active simulator** | Live telemetry generation, injection queue, request-flow propagation | `src/active_sim.py` | 380 |
| **Telemetry generator** | Baseline + anomaly transforms for links/servers/pods | `src/simulator.py` | 1200 |
| **Storage** | SQLite tables, indexes, thread-safe writes | `src/storage.py` | 360 |
| **Rule detector** | 31 hand-coded patterns | `src/detector.py::RuleDetector` | 250 |
| **ML detector** | Random forest classifier (network) | `src/detector.py::MLDetector` | 100 |
| **IsolationForest** | Per-service anomaly detection | `src/detector.py::IsolationForestDetector` | 130 |
| **LLM agent** | Tool-using diagnosis with fallback | `src/llm_agent.py` | 1020 |
| **Incident store** | TF-IDF RAG over past incidents | `src/incident_store.py` | 95 |
| **Actuators** | Mock action execution + approval gate | `src/actuators.py` | 175 |
| **Bandit** | Adaptive action re-ranking (NOT full RL) | `src/bandit.py` | 165 |

Total: **~5,300 lines source + 1,900 lines UI**.

---

## 4. Simulated topology

```
                           [transit-att]   [transit-tata]
                              │   │           │   │
                ┌─────────────┘   │           │   └────────────┐
                │      ┌──────────┘           └──────────┐     │
                │      │                                 │     │
            ┌───▼──────▼───┐    ┌────────────┐    ┌──────▼─────▼┐
            │   dc-east    │◄──►│   dc-west  │◄──►│    dc-eu    │
            │              │WAN │            │WAN │             │
            │ edge1, edge2 │    │ ...        │    │ ...         │
            │ spine1, sp2  │    │            │    │             │
            │ leaf1...4    │    │            │    │             │
            └──────┬───────┘    └────────────┘    └─────────────┘
                   │
              ┌────┴────────┬────────┬────────┐
            leaf1         leaf2    leaf3    leaf4
              │             │        │        │
        ┌─────┴─────┐       :        :        :
        │           │
     srv01-ibm  srv02-hpe  ← servers (Dell/HPE/IBM, RHEL/Ubuntu)
        │           │
   ┌────┴────┐  ┌───┴────┐
   pod-A     pod-B   ...   ← OrderFlow microservice pods
```

**Inventory totals:**

- 3 datacenters × (8 fabric + 4 edge + 2 transit) + 3 WAN = **45 links**
- 4 leaves × 2 servers × 3 DCs = **24 servers** (Dell/HPE/IBM, RHEL/Ubuntu)
- 5 deployments × replica counts = **12 pods** (OrderFlow application)

**OrderFlow service call graph:**

```
api-gateway (3) ─┬─► order-service (4) ─┬─► auth-service (2)
                 │                      └─► payment-service (2) ─► inventory-db (1, IBM Power)
                 └─► auth-service
```

---

## 5. Telemetry pipeline

Every 2 seconds, the active simulator emits **81 samples per tick**:

| Source | Count | Table | Schema columns |
|---|---|---|---|
| Network links | 45 | `samples` | 33 |
| Servers | 24 | `server_samples` | 26 |
| Pods | 12 | `pod_samples` | 25 |

Detection runs every 5 ticks (= every 10 seconds). The orchestrator
queries the last 60 seconds of data per tick.

---

## 6. Anomaly catalog (31 types)

| Tier | Count | Examples |
|---|---|---|
| Network | 11 | ddos_syn, link_down, silent_loss, transit_blackhole |
| Server | 7 | cpu_saturation, memory_pressure, disk_full, kernel_panic |
| Kubernetes | 7 | pod_oomkilled, pod_crashloop, image_pull_backoff, node_not_ready |
| Application | 6 | slow_query, db_connection_pool_exhausted, error_rate_spike, upstream_timeout_cascade |

See [HLD.md §3](HLD.md) for full catalog with detection signatures.

---

## 7. Cross-layer correlation

Three correlation paths fire in the agent's diagnosis pipeline:

1. **Network → Host**: `silent_loss` / `congestion` on a leaf uplink + any
   unhealthy server in that rack ⇒ diagnosis attributes to host
2. **Host → Pod**: pod anomaly + node has server-level anomaly ⇒
   diagnosis attributes to host
3. **Service → Upstream**: `upstream_timeout_cascade` ⇒ walks call graph
   to find degraded callee ⇒ first action points at root cause, not symptom

These paths are implemented via runtime tool calls, not static lookups.
The agent calls `get_rack_servers`, `get_pod_state`, `get_service_deps`,
`get_deployment_state` as needed.

---

## 8. Production swap-in path

Each layer is built so a real implementation drops in cleanly.

| Layer | Demo build | Production swap |
|---|---|---|
| Telemetry | Active simulator | gNMI, sFlow, IPFIX, kube-state-metrics, Prometheus |
| Storage | SQLite | TimescaleDB, Postgres + TSDB, ClickHouse |
| Detection rules | Python branches | Same code (rules port directly) |
| Detection ML | sklearn RF + IForest | Same approach, fit on production data |
| Reasoning | Anthropic API or fallback | Bedrock, vLLM, Ollama (any tool-calling LLM) |
| RAG | TF-IDF over pickled list | pgvector, Weaviate, Pinecone |
| Action selection | UCB bandit | Same module, larger corpus |
| Actuation | MOCK log lines | NETCONF/gNMI, BGP, kubectl, ArgoCD, PagerDuty |

The `Sample` and `PodSample` schemas use field names that map directly to
gNMI / kube-state-metrics conventions. The agent's tool schema is
LLM-vendor-agnostic.

---

## 9. External dependencies

| Dependency | Purpose | Required? |
|---|---|---|
| Python 3.11+ | Runtime | Yes |
| FastAPI + uvicorn | HTTP server | Yes |
| sqlite3 | Time-series storage | stdlib |
| scikit-learn | Random forest + IForest | Yes |
| numpy, scipy | Feature math | Yes |
| anthropic | Real Claude calls (optional) | No (falls back) |
| Jinja2 | Template rendering | Yes |

Install: `pip install -r requirements.txt` (~150 MB venv).

---

## 10. Deployment surfaces

- **Local**: `uvicorn src.api:app --host 127.0.0.1 --port 8000`
- **Render free tier**: 512 MB / 0.1 CPU. Cold boot ~90s
  (seed RAG + train classifier + bootstrap IsolationForest).
  Warm boot ~15s.
- **Docker** (not yet built): single image, mount `data/` for persistence

The system is single-process, single-machine. Horizontal scaling would
require pulling SQLite out into a real DB and pushing the simulator
behind a queue — not in scope for the demo.

---

## 11. Security posture

| Concern | Stance |
|---|---|
| LLM prompt injection | Tool calls are constrained to known IDs; agent cannot exfiltrate |
| Destructive actions | All gated behind tiered approval (auto-safe vs requires-approval) |
| API auth | None in demo. Add via FastAPI dependency for production |
| Secrets | `ANTHROPIC_API_KEY` via env var only; never logged |
| Mock actuators | All `[MOCK]`-prefixed log lines, no actual changes possible |

---

## 12. Quality gates

- **Detection**: 31 rule branches with hand-tuned thresholds; test injections
  in `scripts/run_demo.py` exercise each path
- **Agent**: Has both real-LLM and fallback modes; fallback is deterministic
  for testing
- **Bandit**: Cold-start safe (no re-rank below 10 pulls per context)
- **Cross-layer**: Verified end-to-end with `slow_query → cascade` scenario

For the operational quality story see [WORKFLOW.md](WORKFLOW.md).
