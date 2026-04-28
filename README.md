# NetOps-AI

**LLM-assisted incident diagnosis for multi-site datacenter networks.**

Simulates a 3-DC fabric with WAN backbone, injects 11 classes of realistic
anomalies through a web UI, detects them with rules + ML, diagnoses them
with an LLM agent grounded in past incidents via RAG, and proposes
mitigations through a human-in-the-loop approval gate.

Runs end-to-end on a laptop with zero external services. Drop in an
Anthropic API key to replace the rule-based fallback with real Claude.

![NetOps-AI global view showing three datacenters with alerts, WAN backbone, and live incidents panel](docs/screenshots/01-global.png)

---

## Why this exists

Network operators get paged and spend most of their time on three questions:
1. **What broke?** — detection
2. **Why?** — root cause, usually requires correlating across links and sites
3. **What do I do?** — remediation

Traditional monitoring answers #1. NetOps-AI uses classical ML for detection,
an LLM with tool access for #2 and #3, and keeps a human in the loop for
anything destructive.

The canonical example: when a fabric link fails, its sibling absorbs the
shifted traffic and looks "congested." A naive detector recommends ECN
marking (wrong). The agent calls `get_neighbor_state`, sees the sibling
is down, and correctly recommends investigating the real culprit.

## Architecture

![Architecture diagram](docs/diagrams/architecture.png)

Five loosely-coupled layers. Each has one job and one interface — you can
replace any layer without touching the others.

| Layer | Files | Swap with |
|---|---|---|
| **Observation** | `simulator.py`, `active_sim.py` | gNMI, sFlow, IPFIX, kube-state-metrics |
| **Storage** | `storage.py` | TimescaleDB, Postgres |
| **Detection** | `detector.py`, `features.py` | XGBoost, LSTM |
| **Reasoning** | `llm_agent.py`, `incident_store.py` | Bedrock, vLLM, Ollama |
| **Adaptive selection** | `bandit.py` | Contextual bandit / RL policy (honest note: bandit, not RL) |
| **Action** | `actuators.py` | NETCONF/gNMI + BGP · kubectl / ArgoCD |

Detectors stacked:
- **Rules** — 31 hand-coded patterns, one per anomaly type
- **Random forest** — network link multiclass, fills in when rules are ambiguous
- **IsolationForest** — per-service anomaly detection; catches unknowns rules miss

Agent tools (9): `get_metrics`, `get_topology`, `get_neighbor_state`,
`get_server_state`, `get_rack_servers`, `get_pod_state`, `get_service_deps`,
`get_deployment_state`, `get_node_pods`, plus `query_incident_history` (RAG).

Full design: **[docs/HLD.md](docs/HLD.md)** · message flow: **[docs/MESSAGE_FLOW.md](docs/MESSAGE_FLOW.md)**

## Topology

**Network**: 3 datacenters × (8 fabric + 4 core-edge + 2 transit) + 3 WAN backbone = **45 links**

**Compute**: 24 servers (2 per leaf × 4 leaves × 3 DCs) with mixed hardware
and OS for realism:

- **Dell PowerEdge R750** · **HPE ProLiant DL380** · **IBM Power S1022**
- **RHEL 9.3** · **Ubuntu 22.04**

**Kubernetes + OrderFlow application**: 5 microservices, 12 pods deployed
across the 24 servers:

- `api-gateway` (3 replicas) → `order-service` (4) → `auth-service` (2)
- `order-service` → `payment-service` (2) → `inventory-db` (1, pinned to IBM Power)

Each tier reports telemetry: **45 link samples + 24 server samples + 12 pod
samples per 2-second tick**. Anomalies at any layer flow through the same
detect → diagnose → act pipeline, and the agent correlates across layers —
a server-level `memory_pressure` can manifest as pods going OOMKilled, which
manifests as upstream services seeing an error-rate spike. The agent traces
the chain and points the fix at the root cause.

![Topology diagram](docs/diagrams/topology.png)

## Quick start

```bash
git clone https://github.com/YOUR-USERNAME/netops-ai
cd netops-ai
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn src.api:app --host 127.0.0.1 --port 8000
```

Wait ~60 seconds for first boot (seeds 15 RAG incidents, trains classifier),
then open [http://127.0.0.1:8000](http://127.0.0.1:8000).

**To enable real Claude** (optional — the rule-based fallback works without it):

```bash
export ANTHROPIC_API_KEY=sk-ant-...    # Windows PS: $env:ANTHROPIC_API_KEY = "..."
uvicorn src.api:app --host 127.0.0.1 --port 8000
```

## Deploy to Render.com

1. Push this repo to GitHub
2. In Render: **New** → **Blueprint**, connect the repo
3. Render reads `render.yaml` automatically
4. (Optional) Add `ANTHROPIC_API_KEY` as an environment variable in the dashboard

Free tier works fine for demo use. See **[RENDER.md](RENDER.md)** for details
and limitations (sleep-on-idle, no persistent disk).

## Demo scenarios

Try these in order to see the whole system light up. Scenarios 8-11 are the
new k8s + application layer.

| # | Anomaly | Target | Severity | What to watch for |
|---|---|---|---|---|
| 1 | `wan_latency` | `wan/dc-east-dc-west` | 0.8 | Yellow WAN link in global view |
| 2 | `transit_blackhole` | `dc-west/edge2-transit-tata` | 0.9 | dc-west alert count goes up; drill in to see the transit uplink |
| 3 | `link_down` | `dc-eu/leaf3-spine2` | 1.0 | **2 incidents** — agent correlates sibling congestion to the failed link |
| 4 | `ddos_syn` | `dc-east/leaf1-spine2` | 0.85 | Drill into dc-east → fabric; telemetry sparklines show SYN-flood signature |
| 5 | `kernel_panic` | any server | 1.0 | Servers count drops 24→23; **all pods on that host go Failed**; cascade to upstream services |
| 6 | `disk_full` | any server | 0.9 | Red card in rack view with 98% disk |
| 7 | **Network↔host correlation** — `silent_loss` on a leaf uplink + `disk_full` on a server under the same leaf | | | Network incident's diagnosis says *"Network loss correlates with host-level issue on &lt;server&gt;"* |
| 8 | `pod_oomkilled` | any `order-service` pod | 0.9 | **Applications tab**: order-service node turns red (3/4 replicas); api-gateway edges turn red; error_rate_spike + upstream_timeout_cascade cascade up |
| 9 | `slow_query` | `inventory-db` (deployment) | 0.9 | DB p99 spikes; payment-service gets upstream_timeout_cascade; agent diagnoses *"Cascading failure from downstream service 'inventory-db'"* with **action pointing at the DB**, not payment |
| 10 | `db_connection_pool_exhausted` | `inventory-db` | 0.95 | Pool 100/100 in use, p99 → 600ms, RAG pulls INC-1734 with the fix pattern |
| 11 | **Full stack cascade** — `memory_pressure` on a server hosting order-service pods | | | Server anomaly → pods on that node may die → order-service degraded → api-gateway cascade. **Agent traces the full chain** via tool calls (`get_node_pods` → `get_service_deps`) |

### The five drill-down levels (Infrastructure tab)

**Global → Site → Fabric → Rack → Pods**

Click a site → its spine/leaf fabric. Click a leaf → servers on that leaf
as vendor-colored cards (Dell blue, HPE green, IBM red). Click a server →
pods scheduled on that node, color-striped by microservice, with live CPU/mem
bars and phase badges.

### Applications tab

Shift perspective to the service layer:

- **Service mesh graph** — 5 OrderFlow services with the call graph drawn
  between them. Edge and node colors reflect health (error rate, replica
  readiness, p99 latency). A degraded downstream immediately shows as red
  edges flowing into the caller.
- **Deployments panel** — per-service health cards: replicas ready/desired,
  aggregate rps, p99, error rate, HPA range, and image tag.

## Anomaly catalog

**31 types** across the network, compute, k8s, and application tiers.
Each has a distinctive **combination** of features (not one threshold),
which is what makes detection work.

**Network (11)** · **Server (7)** · **Kubernetes (7)** · **Application (6)**

**Network anomalies (11)**

| Anomaly | Signature |
|---|---|
| `ddos_syn` | pps ↑↑↑, pkt size → 64B, syn rate ↑↑↑, src entropy ↑ |
| `ddos_amp` | bytes ↑↑↑, pkt size → 1200B, UDP-dominant, src entropy ↓ |
| `link_down` | all counters zero, BGP flaps |
| `congestion` | queue + rtt + loss rising together |
| `silent_loss` | loss + retransmits up, **volume normal** |
| `microburst` | brief 8× pps spike, self-resolves |
| `bgp_flap` | bgp_updates/s ↑↑, reachability oscillating |
| `transit_blackhole` | loss very high, **BGP still up** |
| `wan_latency` | rtt ↑↑, loss normal |
| `policer_drop` | loss high, **queue low** |
| `asymmetric_routing` | fwd/return rates diverge |

**Server anomalies (7)**

| Anomaly | Signature |
|---|---|
| `cpu_saturation` | cpu > 90% sustained, load_avg above cores, ctx-switches ↑↑ |
| `memory_pressure` | mem > 95%, swap > 50%, OOM kills > 0 |
| `disk_full` | disk > 95%, io_wait ↑↑, disk errors accumulating |
| `nic_flap` | flaps > 3 in 5min, throughput oscillating, TCP retransmits up |
| `kernel_panic` | host silent, all counters zero, ICMP unreachable |
| `high_context_switches` | ctx > 100k/s but CPU low — thundering herd |
| `security_denial_storm` | SELinux/AppArmor denying syscalls en masse |

**Kubernetes anomalies (7)**

| Anomaly | Signature |
|---|---|
| `pod_oomkilled` | Pod phase = OOMKilled, mem at limit, restart_count increments |
| `pod_crashloop` | Pod phase = CrashLoopBackOff, restart_count > 3 |
| `image_pull_backoff` | Pod phase = ImagePullBackOff |
| `node_not_ready` | 2+ pods on same node all Failed |
| `pod_evicted` | Pod phase = Terminating, node pressure |
| `hpa_thrashing` | CPU variance across deployment pods > 0.6 |
| `pvc_full` | Errors on stateful pod writes |

**Application anomalies (6)**

| Anomaly | Signature |
|---|---|
| `db_connection_pool_exhausted` | db connections at max, error rate > 4% |
| `slow_query` | pg_stat_statements slow-query count spikes |
| `error_rate_spike` | error_rate > 20× baseline, p99 unchanged |
| `latency_spike` | p99 > 4× baseline, error rate normal |
| `cache_miss_storm` | downstream rps ↑, latency ↑ |
| `upstream_timeout_cascade` | upstream_timeouts > 30/5min, error rate > 8% |

**Cross-layer correlation.** The agent uses tool calls to trace failures
across tiers. The three major correlation paths:

- **Network → host**: `silent_loss`/`congestion` → check rack servers →
  if any unhealthy, attribute to host (*"Network loss correlates with
  host-level issue on X"*)
- **Host → pod**: pod anomaly → check its node → if server anomaly, attribute
  to host (*"Pod failure caused by host-level issue on node X"*)
- **Service → upstream**: `upstream_timeout_cascade` → traverse call graph
  via `get_service_deps` → identify degraded downstream (*"Cascading failure
  from downstream service 'X'"* with **action pointing at X, not the symptom service**)

## Message flow

![Sequence diagram showing inject → detect → diagnose → act flow](docs/diagrams/message-flow.png)

Full detail and the sibling-correlation scenario: **[docs/MESSAGE_FLOW.md](docs/MESSAGE_FLOW.md)**

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Dashboard |
| GET | `/api/status` | Ready state, LLM mode, links/servers/pods counts |
| GET | `/api/topology` | Full anomaly + target catalog (links, servers, pods, deployments) |
| GET | `/api/topology/global` | Level 0 — DCs + WAN ring |
| GET | `/api/topology/site/{site}` | Level 1 — one DC |
| GET | `/api/topology/fabric/{site}` | Level 2 — spine/leaf mesh |
| GET | `/api/topology/rack/{site}/{leaf}` | Level 3 — servers under a leaf |
| GET | `/api/topology/pods/{server}` | Level 4 — pods scheduled on a server |
| GET | `/api/servers/inventory` | Static server inventory |
| GET | `/api/servers/latest` | Latest per-server telemetry |
| GET | `/api/servers/{id}/metrics?n=60` | Time-series for one server |
| GET | `/api/application` | OrderFlow spec + call graph |
| GET | `/api/deployments` | Per-deployment aggregated health |
| GET | `/api/pods` | All pods with latest state |
| GET | `/api/pods/{id}/metrics?n=60` | Time-series for one pod |
| GET | `/api/bandit/summary` | What the action-selection bandit has learned |
| GET | `/api/links/latest` | Latest sample per link |
| GET | `/api/metrics/{link_id}?n=60` | Time-series for one link |
| GET | `/api/incidents` | Incident list |
| POST | `/api/incidents/{id}/approve` | Approve pending actions |
| POST | `/api/inject` | `{anomaly, link_id, severity, duration_s}` |
| POST | `/api/clear` | Clear all injections (or one) |
| POST | `/api/pause` · `/api/resume` | Freeze / unfreeze simulator |

## Project layout

```
netops-ai/
├── src/
│   ├── simulator.py          # 45-link topology + 11 anomaly transforms
│   ├── active_sim.py         # wall-clock simulator + injection queue
│   ├── storage.py            # SQLite time-series + incidents
│   ├── features.py           # windowed feature engineering (75 features)
│   ├── detector.py           # RuleDetector + RandomForest MLDetector
│   ├── incident_store.py     # TF-IDF RAG over post-mortems
│   ├── llm_agent.py          # tool-using agent (Claude + rule fallback)
│   ├── actuators.py          # mocked mitigations + approval gate
│   ├── orchestrator.py       # tick loop + agent tool dispatch
│   └── api.py                # FastAPI endpoints + dashboard route
├── templates/dashboard.html  # 3-level drill-down UI
├── scripts/
│   ├── train_classifier.py   # generate labeled data, fit RF
│   ├── seed_incidents.py     # 10 post-mortems → data/incidents.pkl
│   └── run_demo.py           # CLI-only demo
├── docs/
│   ├── HLD.md                # high-level design
│   ├── MESSAGE_FLOW.md       # sequence diagrams + error paths
│   ├── diagrams/             # .mmd source + rendered SVG/PNG
│   └── screenshots/          # README screenshots
├── render.yaml               # Render.com blueprint
├── RENDER.md                 # deployment guide
└── requirements.txt
```

## What this deliberately does NOT do

- **No streaming/Kafka/pub-sub.** Direct SQLite writes are fast enough for
  this scale. Drop Kafka in front if you need 100K+ samples/sec.
- **No autonomous remediation.** The actuators propose; humans dispose.
  Destructive actions require explicit approval.
- **No agent-operated config changes.** The agent explains, it doesn't
  touch routing or ACLs. That's the right boundary for production today.

## Real-data paths

The `Sample` dataclass field names map cleanly to:

- **CIC-DDoS2019** — 13 labeled DDoS classes, matches the flow-feature schema
- **CAIDA 100G traces** — anonymized backbone packets
- **MAWI** — daily 15-min backbone samples since 2001
- **RouteViews / RIPE RIS** — BGP updates for link-failure studies
- **Google cluster-data / Alibaba clusterdata** — datacenter workload traces

## License
Ken Nguyen
@2026
