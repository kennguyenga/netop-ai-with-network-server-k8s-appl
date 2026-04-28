# NetOps-AI — Workflow Guide

End-to-end operational procedures for using and maintaining NetOps-AI.
For architectural overview see [HIGH_LEVEL_ARCHITECTURE.md](HIGH_LEVEL_ARCHITECTURE.md).
For implementation details see [LLD.md](LLD.md).

---

## 1. First-time setup

### 1.1 Local development

```powershell
# Windows PowerShell
cd C:\path\to\netops-ai
python -m venv .venv
.venv\Scripts\Activate.ps1                    # PowerShell
# .venv\Scripts\activate.bat                  # cmd.exe
pip install -r requirements.txt
uvicorn src.api:app --host 127.0.0.1 --port 8000
```

```bash
# macOS / Linux
cd /path/to/netops-ai
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn src.api:app --host 127.0.0.1 --port 8000
```

**First boot takes ~90 seconds:**
1. Lifespan initializes orchestrator (instant)
2. Seeds RAG store from `scripts/seed_incidents.py` (if not cached) — 1s
3. Trains network classifier if `data/classifier.pkl` missing — ~30s
4. Starts active simulator immediately
5. Bootstraps IsolationForest after 30s of healthy baseline — ~5s

Subsequent boots reuse all pickle files; cold start ~15s.

After uvicorn says `Application startup complete`, open
[http://127.0.0.1:8000](http://127.0.0.1:8000) and **hard-refresh**
(`Ctrl+Shift+R` or `Cmd+Shift+R`) to bypass any cached HTML/JS.

### 1.2 Render free-tier deployment

The repo ships with `render.yaml`. Push to GitHub, connect the repo on
Render, deploy. Cold boot is the same ~90s. Free tier sleeps after
15 minutes of inactivity; first request after sleep takes 30-60s.

### 1.3 With real Claude (optional)

The agent runs in **fallback mode** by default. To enable real Claude:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
pip install anthropic
uvicorn src.api:app ...
```

The status bar shows `llm: claude` instead of `llm: fallback`. Diagnosis
quality improves on edge cases; fallback handles the 31 known patterns
deterministically.

---

## 2. Daily operator workflow

This is what an SRE-style user does to demo or stress-test the system.

```
┌─────────────────────────────────────────────────────────┐
│  1. Open dashboard, observe healthy baseline            │
│     status bar: links 45/45 · servers 24/24 · pods 12/12│
│     all green                                           │
└──────────────────┬──────────────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────────────┐
│  2. Pick an anomaly + target                            │
│     anomaly dropdown groups: Network / Server /         │
│       Kubernetes / Application                          │
│     target dropdown auto-switches based on category     │
│     severity slider (0-1)                               │
│     duration (default 120s)                             │
└──────────────────┬──────────────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────────────┐
│  3. Click INJECT                                        │
│     injection chip appears at top                       │
│     within 2-10s, telemetry starts diverging            │
│     within 10s, incident appears in Incidents panel     │
└──────────────────┬──────────────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────────────┐
│  4. Inspect the incident card                           │
│     - root_cause line (highlighted)                     │
│     - 3-5 evidence bullets (vendor/OS-aware)            │
│     - executed actions (green) + pending (yellow)       │
│     - RAG references (if past incidents matched)        │
│     - correlated_links (cross-layer attribution)        │
└──────────────────┬──────────────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────────────┐
│  5. Drill down (Infrastructure tab):                    │
│     Global → click DC → site view                       │
│     Site → "Expand fabric" → spine/leaf mesh            │
│     Fabric → click leaf → server cards                  │
│     Rack → click server → pod cards                     │
│     Pods → click pod → telemetry sparklines populate    │
│                                                         │
│  Or (Applications tab):                                 │
│     Service mesh shows OrderFlow call graph             │
│     Edges colored red where downstream degraded         │
│     Click service → drill into deployment cards         │
└──────────────────┬──────────────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────────────┐
│  6. Approve any pending actions (yellow buttons)        │
│     Or click "Clear All" to remove injection            │
│     System auto-resolves within ~10s                    │
│     Bandit credits all executed actions with success    │
└─────────────────────────────────────────────────────────┘
```

---

## 3. Demo scenarios (recommended order)

Run each scenario for 30-60 seconds, observe diagnosis, click "Clear All",
let it resolve, then move to the next.

### Scenario 1 — WAN latency (warm-up)
```
anomaly: wan_latency
target: wan/dc-east-dc-west
severity: 0.8
```
Yellow WAN link in global view. Single incident. Demonstrates baseline flow.

### Scenario 2 — Sibling correlation
```
anomaly: link_down
target: dc-eu/leaf3-spine2
severity: 1.0
```
**Two incidents** appear: the failed link plus a sibling congestion
event. The agent's diagnosis on the congestion incident attributes the
cause to the failed sibling: *"Traffic shift from failed link
dc-eu/leaf3-spine2"* with action pointing at the sibling.

### Scenario 3 — DDoS
```
anomaly: ddos_syn
target: dc-east/leaf1-spine2
severity: 0.85
```
Drill: Global → dc-east → fabric. Telemetry sparklines on the affected
link show classic SYN-flood signature (pps spike, pkt size → 64B).

### Scenario 4 — Network ↔ Host correlation
```
1. anomaly: silent_loss
   target: dc-east/leaf1-spine2
   severity: 0.7

2. anomaly: disk_full          (in second injection panel)
   target: any server under dc-east/leaf1
   severity: 0.9
```
The network incident's diagnosis automatically picks up the disk-full
server: *"Network loss correlates with host-level issue on
dc-east/leaf1/srvXX-XXX"* with action pointing at the server.

### Scenario 5 — Pod OOMKilled (host-caused)
```
anomaly: memory_pressure
target: any server hosting an order-service pod
severity: 0.95
```
Within ~10s, the pod on that host enters OOMKilled state. Two correlated
incidents fire: the host's memory_pressure plus the pod's OOMKilled.
The pod incident's diagnosis attributes to the host:
*"Pod failure caused by host-level issue on node ..."*

### Scenario 6 — Service cascade (the marquee demo)
```
anomaly: slow_query
target: inventory-db
severity: 0.9
```
Three incidents:
- `slow_query` directly on inventory-db
- `upstream_timeout_cascade` on each payment-service pod (2 of them)

Each cascade incident's diagnosis traces the root cause:
*"Cascading failure from downstream service 'inventory-db'"* — and the
**first suggested action is `investigate → inventory-db`**, not the
symptom service. RAG pulls INC-1789 (the 4-layer cascade past incident).

### Scenario 7 — DB pool exhaustion
```
anomaly: db_connection_pool_exhausted
target: inventory-db
severity: 0.95
```
Pool 100/100 in use, error rate 32%, p99 climbs to 600ms+. RAG
pulls INC-1734 (the runaway query incident with the actual fix:
statement_timeout + missing index).

### Scenario 8 — Bad rollout
```
anomaly: error_rate_spike
target: payment-service          (deployment-wide injection)
severity: 0.85
```
All payment-service pods affected simultaneously. Diagnosis suggests
`rollback_deployment` as a **pending-approval** action. Click the yellow
button to approve. RAG pulls INC-1756 (null-check regression incident).

### Scenario 9 — k8s state-machine
```
anomaly: image_pull_backoff
target: any payment-service pod
severity: 0.9
```
Pod stuck in ImagePullBackOff. Demonstrates the k8s phase-based
detection. Diagnosis suggests checking `kubectl describe pod` for
ErrImagePull events. RAG pulls INC-1725 (registry credential rotation).

### Scenario 10 — IsolationForest catch
```
(no injection — just observe)
```
Wait ~1 minute after a major scenario clears. Occasional
`anomaly_iforest` incidents will fire from natural metric variance.
These are the IForest catching outliers no rule covers. Each shows
which features were unusual.

---

## 4. Maintenance workflows

### 4.1 Reset RAG store

If you want to add new past incidents:

```bash
# Edit scripts/seed_incidents.py — add new Incident(...) entries
rm data/incidents.pkl
python -m scripts.seed_incidents
# Restart uvicorn
```

### 4.2 Retrain network classifier

```bash
rm data/classifier.pkl
python -m scripts.train_classifier
# 45 seconds, generates 60k synthetic samples, fits RandomForest, saves pickle
```

### 4.3 Reset IsolationForest

```bash
rm data/iforest.pkl
# Restart uvicorn — lifespan re-bootstraps from 30s of healthy baseline
```

### 4.4 Reset bandit memory

```bash
rm data/bandit.json
# Bandit starts fresh; no re-ranking until contexts hit 10 pulls
```

### 4.5 Wipe everything

```bash
rm data/netops.db data/*.pkl data/*.json
# Restart uvicorn — full ~90s cold boot
```

### 4.6 Inspect database directly

```bash
# Install sqlite3 CLI (Windows: winget install --id=sqlite.sqlite)
sqlite3 data/netops.db
.tables
.schema pod_samples
SELECT label, COUNT(*) FROM incidents GROUP BY label;
SELECT pod_id, anomaly FROM pod_samples WHERE anomaly != 'normal' AND timestamp > datetime('now', '-1 minute');
.quit
```

Or via Python:

```python
import sqlite3
c = sqlite3.connect('data/netops.db')
c.row_factory = sqlite3.Row
for r in c.execute('SELECT * FROM incidents WHERE resolved_at IS NULL'):
    print(dict(r))
```

---

## 5. Adding new anomalies (extension workflow)

Adding a new anomaly type involves all 5 layers. Walkthrough for a
hypothetical `dns_resolution_failure`:

### 5.1 Simulator

```python
# src/simulator.py
ANOMALIES = (..., "dns_resolution_failure")

def apply_dns_resolution_failure(p: PodSample, sev: float) -> PodSample:
    p.error_rate_pct = 5 + 30 * sev
    p.errors_per_s = p.requests_per_s * p.error_rate_pct / 100
    p.p99_latency_ms = max(p.p99_latency_ms, 5000 * sev)   # DNS timeout
    p.anomaly, p.severity = "dns_resolution_failure", round(sev, 2)
    return p

POD_ANOMALY_FUNCS["dns_resolution_failure"] = apply_dns_resolution_failure
```

### 5.2 Detector rule

```python
# src/detector.py::detect_pods
# Add a branch where err_pct > 5 AND p99 > 4000 AND no upstream timeouts
if err_pct > 5 and p99 > 4000 and timeouts < 10:
    detections.append(Detection(
        link_id=pod_id, label="dns_resolution_failure",
        confidence=0.85, severity=min(1.0, p99/10000),
        source="rule", evidence={"p99_ms": p99, "err_pct": err_pct, ...}))
```

### 5.3 Agent diagnosis branch

```python
# src/llm_agent.py::_diagnose_fallback
elif detection.label == "dns_resolution_failure":
    evidence_bullets = [
        f"p99 latency {p99}ms with {err_pct}% errors",
        "Pattern matches DNS timeout (5s default resolver timeout)",
        "Check pod's resolv.conf and CoreDNS health",
    ]
    actions = [
        {"action": "investigate", "target": detection.link_id, ...},
    ]
```

### 5.4 RAG seed

```python
# scripts/seed_incidents.py
Incident(
    id="INC-2001", label="dns_resolution_failure",
    symptoms="Application errors at 30%, latency P99 5+ seconds...",
    root_cause="CoreDNS pod was OOMKilled, resolver fell back to slow path...",
    fix="Increased CoreDNS memory limit, added HPA, rolled out NodeLocal DNSCache",
    tags=["dns", "coredns", "k8s", "resolver"],
)
```

Then `rm data/incidents.pkl && python -m scripts.seed_incidents`.

### 5.5 Label-to-cause map

```python
# src/llm_agent.py::_label_to_cause
"dns_resolution_failure": "DNS resolution timing out — CoreDNS or resolver issue",
```

### 5.6 Test

```bash
# Direct Python test
python -c "
from src.orchestrator import Orchestrator
from src.active_sim import ActiveSimulator
orch = Orchestrator()
sim = ActiveSimulator(orch, 2.0, 1)
sim.inject('dns_resolution_failure', 'order-service', 0.9, 60)
for _ in range(3): sim._tick()
print(orch.store.open_incidents())
"
```

---

## 6. Adding actuators (extension workflow)

Example: add `restart_coredns`.

```python
# src/actuators.py
def restart_coredns(target: str) -> ActionResult:
    log.info(f"[MOCK] kubectl rollout restart deployment/coredns -n kube-system")
    return ActionResult("restart_coredns", target, "executed",
                        "CoreDNS rollout triggered")

ACTUATORS["restart_coredns"] = restart_coredns
```

Then in the agent's diagnosis branch for `dns_resolution_failure`:

```python
actions = [
    {"action": "investigate", "target": detection.link_id,
     "rationale": "Check CoreDNS logs", "requires_approval": False},
    {"action": "restart_coredns", "target": "kube-system",
     "rationale": "Force a fresh CoreDNS pool", "requires_approval": True},
]
```

The approval tier is decided by you per action. Reversible/safe → False;
modifies cluster state → True.

---

## 7. CI/CD workflow (suggested)

The repo doesn't yet ship a CI config, but the recommended pipeline:

```yaml
# .github/workflows/ci.yml (suggested)
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: '3.11' }
      - run: pip install -r requirements.txt
      - run: python -m scripts.train_classifier   # ensures sklearn pipeline works
      - run: python -m scripts.seed_incidents     # validates RAG seed format
      - run: python -c "from src.api import app"  # imports clean
      - run: python -m pytest tests/              # if you add tests
```

Suggested test files (not yet present):

- `tests/test_simulator.py` — verify all anomaly transforms produce valid samples
- `tests/test_detector.py` — feed each anomaly type through detector, assert correct label
- `tests/test_agent_fallback.py` — every label has a diagnosis branch
- `tests/test_cross_layer.py` — net→host, host→pod, service→upstream all fire correctly

---

## 8. Production deployment workflow

Out-of-scope for the demo, but sketched:

1. Replace `simulator.py` + `active_sim.py` with telemetry collectors:
   - gNMI gRPC client → samples table
   - Prometheus scraper → server_samples + pod_samples
   - kube-state-metrics watcher → pod phase transitions
2. Replace `storage.py` with TimescaleDB or ClickHouse adapter
3. Replace `actuators.py` mock functions with NETCONF / gNMI / kubectl calls
4. Add API auth (FastAPI dependency with JWT/OIDC)
5. Add metric purge job (`DELETE WHERE timestamp < now() - 2h`)
6. Push the orchestrator behind a queue (Celery, Temporal) so detection
   doesn't block on agent calls
7. Replace TF-IDF RAG with pgvector or Pinecone (better recall on real corpus)
8. Add observability: Prometheus metrics on the orchestrator itself
   (incidents/sec, agent latency, bandit hit rate, RAG cache hits)
9. Add audit log: every action proposed + executed + approver identity
10. Deploy as Helm chart with persistent volume for `data/`

The demo's architecture supports this entirely — every layer has a
clean swap-in interface. See [HIGH_LEVEL_ARCHITECTURE.md §8](HIGH_LEVEL_ARCHITECTURE.md).

---

## 9. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Status bar shows "warming up" forever | First-boot training stuck | Check uvicorn logs for sklearn errors |
| All endpoints return 503 | Lifespan failed | Check uvicorn logs; usually missing dep |
| "SERVERS 2" or wrong counts | Browser cache | Ctrl+Shift+R |
| Telemetry blank for selected target | Stale dropdown | Verify dropdown contains your target ID |
| Injection succeeds but no incident | Detector window too short | Wait 10s (5 ticks) for next detection cycle |
| Diagnosis says "Unknown" | Agent missing branch | Verify label spelled exactly; add fallback branch |
| RAG references empty | Past incident isn't seeded | Add to `seed_incidents.py` and reseed |
| Cascade scenarios don't cascade | Severity too low | Bump to ≥0.7 |
| Pod metrics show all zeros | Pod in non-Running phase | Expected — only Running pods serve traffic |
| Bandit `summary` returns empty | Below cold-start threshold | Run more incidents to same context |

---

## 10. Reading the dashboard

### Status bar
```
links 45/45 · servers 24/24 · pods 12/12 · open 0 · active 0 ·
llm fallback · ml on+if · rag 25 · uptime 3600s
```

- `links N/M` — N up of M total
- `servers N/M` — same for servers
- `pods N/M` — Running+ready of total
- `open` — currently open incidents
- `active` — active injections
- `llm` — `claude` or `fallback`
- `ml` — `on+if` means classifier loaded AND IsolationForest fitted
- `rag` — count of past incidents in retrieval store

### Incident card structure
```
┌─────────────────────────────────────────────┐
│ [LABEL]  link_id                  16:30:00  │
│           rule · 0.85                       │
│ → root_cause line (highlighted)             │
│   • evidence bullet 1                       │
│   • evidence bullet 2                       │
│   • evidence bullet 3                       │
│ [investigate target]  [⚠ rollback target]   │ ← yellow = approval needed
│ INC-1789  INC-1745                          │ ← RAG references
└─────────────────────────────────────────────┘
```

### Telemetry dropdown
Three optgroups:
- **Links (network)** — 45 entries
- **Servers (hosts)** — 24 entries
- **Pods (applications)** — 12 entries

Selecting any populates the sparkline grid with appropriate metrics
(8 metrics per type).

---

## 11. API workflow examples

### Inject + monitor + clear

```bash
# Inject
curl -X POST http://localhost:8000/api/inject \
    -H 'Content-Type: application/json' \
    -d '{"anomaly":"slow_query","link_id":"inventory-db","severity":0.9,"duration_s":60}'

# Wait 12s for detection cycle
sleep 12

# List incidents
curl http://localhost:8000/api/incidents | python -m json.tool

# Approve all pending actions on incident #5
curl -X POST http://localhost:8000/api/incidents/5/approve

# Clear injection
curl -X POST http://localhost:8000/api/clear

# Wait for resolution
sleep 12
curl http://localhost:8000/api/incidents | python -c "import json,sys;d=json.load(sys.stdin);print(f'open: {sum(1 for i in d if not i[\"resolved_at\"])}')"
```

### Inspect bandit learning

```bash
curl http://localhost:8000/api/bandit/summary | python -m json.tool

# Sample output:
# {
#   "slow_query:high": [
#     {"action": "investigate", "pulls": 3, "successes": 3, "success_rate": 0.8, "mean_ttr_s": 14.2}
#   ],
#   "upstream_timeout_cascade:high": [
#     {"action": "investigate", "pulls": 6, "successes": 6, "success_rate": 0.875, "mean_ttr_s": 18.5}
#   ]
# }
```
