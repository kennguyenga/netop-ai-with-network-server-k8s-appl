"""
LLM agent for network diagnosis.

Given a detection, the agent:
  1. Gathers evidence via tools (metrics, topology, neighbors, history)
  2. Forms a hypothesis
  3. Retrieves similar past incidents (RAG)
  4. Produces a structured diagnosis + suggested remediation

Works two ways:
  - If ANTHROPIC_API_KEY is set AND `anthropic` is installed, uses real
    Claude with tool use.
  - Otherwise, falls back to a rule-based "mock LLM" that produces the
    same JSON shape. Lets the whole pipeline run without API access.

Swap `_call_claude` for your preferred LLM client (Bedrock, vLLM, etc.).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .detector import Detection
from .incident_store import IncidentStore


# Labels we treat as pod/application-sourced (for cross-layer node check)
POD_DIAGNOSIS_LABELS = frozenset({
    "pod_oomkilled", "pod_crashloop", "image_pull_backoff",
    "node_not_ready", "pod_evicted", "hpa_thrashing", "pvc_full",
    "db_connection_pool_exhausted", "slow_query", "error_rate_spike",
    "latency_spike", "cache_miss_storm", "upstream_timeout_cascade",
    "anomaly_iforest",
})


# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """You are a senior network SRE diagnosing datacenter
telemetry. You have tools to pull more evidence. Your job:

  1. Form a hypothesis about root cause.
  2. Call tools to confirm or refute it (get_metrics, get_topology,
     get_neighbor_state, query_incident_history).
  3. Correlate across neighboring links — a link_up=0 on link X often
     causes congestion on its sibling link Y.
  4. Output a structured diagnosis.

Never recommend destructive actions (route changes, ACL deploys, device
reboots) as already-taken — only as suggestions that require human
approval.

Return JSON only, matching this schema:
{
  "root_cause": "brief phrase",
  "confidence": 0.0 to 1.0,
  "evidence": ["bullet", "bullet"],
  "correlated_links": ["link_id", ...],
  "suggested_actions": [
    {"action": "rate_limit | null_route | ecn_mark | bgp_drain | replace_optics | investigate",
     "target": "link_id or prefix",
     "rationale": "why this",
     "requires_approval": true}
  ],
  "references_past_incidents": ["incident_id", ...]
}
"""


# ---------------------------------------------------------------------------
# Tool definitions — these schemas go to the LLM
# ---------------------------------------------------------------------------
TOOL_SCHEMAS = [
    {
        "name": "get_metrics",
        "description": "Return per-link telemetry for a time window",
        "input_schema": {
            "type": "object",
            "properties": {
                "link_id": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
            },
            "required": ["link_id", "start", "end"],
        },
    },
    {
        "name": "get_topology",
        "description": "Return neighbors and redundant paths for a link",
        "input_schema": {
            "type": "object",
            "properties": {"link_id": {"type": "string"}},
            "required": ["link_id"],
        },
    },
    {
        "name": "get_neighbor_state",
        "description": "Return link_up + latest telemetry for all neighbors of a link",
        "input_schema": {
            "type": "object",
            "properties": {"link_id": {"type": "string"}},
            "required": ["link_id"],
        },
    },
    {
        "name": "query_incident_history",
        "description": "Retrieve similar past incidents (RAG)",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "k": {"type": "integer"}},
            "required": ["query"],
        },
    },
    {
        "name": "get_server_state",
        "description": "Return latest OS-level telemetry for one server (CPU/mem/disk/nic/reachable)",
        "input_schema": {
            "type": "object",
            "properties": {"server_id": {"type": "string"}},
            "required": ["server_id"],
        },
    },
    {
        "name": "get_rack_servers",
        "description": "Return all servers hanging off a leaf switch, with current state. Use this to correlate a leaf-level network anomaly with server issues in the same rack.",
        "input_schema": {
            "type": "object",
            "properties": {"link_id": {"type": "string",
                "description": "A fabric link_id like 'dc-east/leaf1-spine2' (leaf is inferred)"}},
            "required": ["link_id"],
        },
    },
    {
        "name": "get_pod_state",
        "description": "Return the latest telemetry snapshot for one pod: phase, restarts, cpu/mem, latency, error rate, which node it's on, which deployment it belongs to.",
        "input_schema": {
            "type": "object",
            "properties": {"pod_id": {"type": "string"}},
            "required": ["pod_id"],
        },
    },
    {
        "name": "get_service_deps",
        "description": "Return the service call graph around one deployment: which services call it (callers) and which services it calls (callees). Use this to trace cascading failures up or down the stack.",
        "input_schema": {
            "type": "object",
            "properties": {"deployment": {"type": "string",
                "description": "Deployment name like 'order-service'"}},
            "required": ["deployment"],
        },
    },
    {
        "name": "get_deployment_state",
        "description": "Return all pods of a deployment and its aggregate health (replicas_ready/desired, mean CPU, p99 across pods). Use this when a single pod's failure might be part of a larger deployment-wide issue.",
        "input_schema": {
            "type": "object",
            "properties": {"deployment": {"type": "string"}},
            "required": ["deployment"],
        },
    },
    {
        "name": "get_node_pods",
        "description": "Return all pods scheduled on a given server (node). Use when diagnosing a server-level issue to see which workloads are affected, or when a pod fails to check if other pods on the same node are also failing (node-level problem vs isolated pod).",
        "input_schema": {
            "type": "object",
            "properties": {"server_id": {"type": "string"}},
            "required": ["server_id"],
        },
    },
]


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------
@dataclass
class AgentContext:
    """Injected by the orchestrator: bound tool callables."""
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


class LLMAgent:
    def __init__(self, ctx: AgentContext, model: str = "claude-opus-4-5"):
        self.ctx = ctx
        self.model = model
        self._client = None
        if os.environ.get("ANTHROPIC_API_KEY"):
            try:
                import anthropic  # type: ignore
                self._client = anthropic.Anthropic()
            except ImportError:
                self._client = None

    def has_real_llm(self) -> bool:
        return self._client is not None

    # ----- public entry point ------------------------------------------------
    def diagnose(self, detection: Detection, prompt_summary: str) -> dict:
        user_msg = (
            f"Alert: {detection.label} on {detection.link_id} "
            f"(confidence {detection.confidence:.2f}, severity {detection.severity:.2f}, "
            f"source={detection.source}) at {detection.timestamp}.\n\n"
            f"Current window summary:\n{prompt_summary}\n\n"
            f"Evidence from detector: {json.dumps(detection.evidence)}\n\n"
            "Investigate and return the JSON diagnosis."
        )
        if self._client is not None:
            return self._call_claude(user_msg)
        return self._fallback_diagnosis(detection, prompt_summary)

    # ----- real LLM path -----------------------------------------------------
    def _call_claude(self, user_msg: str, max_iters: int = 6) -> dict:
        messages = [{"role": "user", "content": user_msg}]
        for _ in range(max_iters):
            resp = self._client.messages.create(
                model=self.model,
                max_tokens=2000,
                system=SYSTEM_PROMPT,
                tools=TOOL_SCHEMAS,
                messages=messages,
            )
            # Collect any tool_use blocks and handle them
            tool_calls = [b for b in resp.content if b.type == "tool_use"]
            if not tool_calls:
                # final answer — extract the JSON text
                text = "".join(b.text for b in resp.content if b.type == "text")
                return self._extract_json(text)

            # Append the assistant's turn exactly as returned
            messages.append({"role": "assistant", "content": resp.content})
            tool_results = []
            for call in tool_calls:
                result = self._dispatch_tool(call.name, call.input)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": json.dumps(result),
                })
            messages.append({"role": "user", "content": tool_results})
        return {"error": "max_iters_exceeded"}

    def _dispatch_tool(self, name: str, args: dict) -> Any:
        if name == "get_metrics":
            return self.ctx.get_metrics(args["link_id"], args["start"], args["end"])
        if name == "get_topology":
            return self.ctx.get_topology(args["link_id"])
        if name == "get_neighbor_state":
            return self.ctx.get_neighbor_state(args["link_id"])
        if name == "get_server_state":
            return self.ctx.get_server_state(args["server_id"])
        if name == "get_rack_servers":
            return self.ctx.get_rack_servers(args["link_id"])
        if name == "get_pod_state":
            return self.ctx.get_pod_state(args["pod_id"])
        if name == "get_service_deps":
            return self.ctx.get_service_deps(args["deployment"])
        if name == "get_deployment_state":
            return self.ctx.get_deployment_state(args["deployment"])
        if name == "get_node_pods":
            return self.ctx.get_node_pods(args["server_id"])
        if name == "query_incident_history":
            results = self.ctx.incident_store.topk(args["query"], args.get("k", 3))
            return [{"id": inc.id, "label": inc.label,
                     "symptoms": inc.symptoms, "root_cause": inc.root_cause,
                     "fix": inc.fix, "similarity": round(sim, 3)}
                    for inc, sim in results]
        return {"error": f"unknown tool {name}"}

    @staticmethod
    def _extract_json(text: str) -> dict:
        text = text.strip()
        # strip markdown fences if present
        if text.startswith("```"):
            text = text.split("```", 2)[1]
            if text.startswith("json"):
                text = text[4:]
            text = text.rsplit("```", 1)[0]
        try:
            return json.loads(text.strip())
        except json.JSONDecodeError:
            return {"raw_text": text}

    # ----- fallback path -----------------------------------------------------
    def _fallback_diagnosis(self, detection: Detection, summary: str) -> dict:
        """Rule-based diagnosis that mirrors what the LLM would do.
        Uses the real tools so the agent loop still exercises them."""
        topo = self.ctx.get_topology(detection.link_id)
        neighbors = self.ctx.get_neighbor_state(detection.link_id)

        # Pull fresh metrics via the tool — gives consistent evidence for
        # both rule- and ML-sourced detections. A real LLM does the same.
        from datetime import datetime, timedelta
        end = datetime.fromisoformat(detection.timestamp)
        start = end - timedelta(minutes=2)
        metrics = self.ctx.get_metrics(detection.link_id, start.isoformat(), end.isoformat())
        m = metrics.get("summary") or {}

        # RAG
        query = f"{detection.label} on {detection.link_id}: {json.dumps(detection.evidence)}"
        similar = self.ctx.incident_store.topk(query, k=2, filter_label=detection.label)

        actions: list[dict] = []
        correlated: list[str] = []
        evidence_bullets: list[str] = []

        if detection.label == "link_down":
            evidence_bullets = [
                "link_up=0 in latest sample",
                f"bgp_flaps_5min={detection.evidence.get('bgp_flaps_5min', 0)}",
            ]
            actions = [
                {"action": "bgp_drain", "target": detection.link_id,
                 "rationale": "Drain the failed link to let IGP reconverge cleanly",
                 "requires_approval": True},
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check optics / cable / neighbor session state",
                 "requires_approval": False},
            ]
            for sib in topo.get("siblings", []):
                ns = neighbors.get(sib, {})
                if ns.get("queue_depth_pct", 0) > 50:
                    correlated.append(sib)
                    evidence_bullets.append(
                        f"Sibling {sib} queue at {ns['queue_depth_pct']:.0f}% — absorbing failed traffic")

        elif detection.label == "ddos_syn":
            evidence_bullets = [
                f"Packet rate {m.get('packets_in_pps_mean', 0):.0f} pps mean"
                f" (peak {m.get('packets_in_pps_max', 0):.0f})",
                f"Avg packet size {m.get('avg_pkt_size_bytes_mean', 0):.0f}B — tiny, SYN-only",
                f"SYN rate {m.get('syn_rate_pps_mean', 0):.0f} pps",
                f"src_ip_entropy {m.get('src_ip_entropy_mean', 0):.2f} — distributed sources",
            ]
            actions = [
                {"action": "rate_limit", "target": detection.link_id,
                 "rationale": "Cap inbound pps at the edge while source analysis runs",
                 "requires_approval": True},
                {"action": "investigate", "target": "src_ip_distribution",
                 "rationale": "High src_ip_entropy suggests spoofed/distributed sources",
                 "requires_approval": False},
            ]

        elif detection.label == "ddos_amp":
            evidence_bullets = [
                f"Byte rate {m.get('bytes_in_mbps_mean', 0):.0f} Mbps",
                f"Avg packet size {m.get('avg_pkt_size_bytes_mean', 0):.0f}B — large, reflector payloads",
                f"src_ip_entropy {m.get('src_ip_entropy_mean', 0):.2f} — few reflectors",
            ]
            actions = [
                {"action": "rate_limit", "target": "udp_port_53_123",
                 "rationale": "Drop DNS/NTP amplification reflectors at ingress",
                 "requires_approval": True},
            ]

        elif detection.label == "silent_loss":
            evidence_bullets = [
                f"Loss {m.get('packet_loss_pct_mean', 0):.2f}% mean"
                f" (peak {m.get('packet_loss_pct_max', 0):.2f}%)",
                f"Volume normal: {m.get('bytes_in_mbps_mean', 0):.0f} Mbps, "
                f"{m.get('packets_in_pps_mean', 0):.0f} pps",
                "No queue buildup, no attack signature — physical layer suspect",
            ]
            actions = [
                {"action": "replace_optics", "target": detection.link_id,
                 "rationale": "Check transceiver light levels and swap if degraded",
                 "requires_approval": True},
            ]

        elif detection.label == "congestion":
            # Check if a sibling link is down — that's often the real cause
            sibling_down = False
            for sib in topo.get("siblings", []):
                ns = neighbors.get(sib, {})
                if ns.get("link_up", 1) == 0:
                    correlated.append(sib)
                    evidence_bullets.append(f"Sibling {sib} is DOWN — likely root cause")
                    actions.append({
                        "action": "investigate", "target": sib,
                        "rationale": "Fix the failed sibling; current congestion is a symptom",
                        "requires_approval": False,
                    })
                    sibling_down = True
                    break
            evidence_bullets.extend([
                f"Queue depth {m.get('queue_depth_pct_mean', 0):.0f}% mean"
                f" (peak {m.get('queue_depth_pct_max', 0):.0f}%)",
                f"RTT {m.get('rtt_ms_mean', 0):.2f}ms, loss {m.get('packet_loss_pct_mean', 0):.2f}%",
            ])
            if not sibling_down:
                actions.append({
                    "action": "ecn_mark", "target": detection.link_id,
                    "rationale": "Enable ECN to signal congestion to senders",
                    "requires_approval": True,
                })

        elif detection.label == "microburst":
            evidence_bullets = [
                f"Peak pps {m.get('packets_in_pps_max', 0):.0f} vs mean"
                f" {m.get('packets_in_pps_mean', 0):.0f}",
                f"Queue spiked to {m.get('queue_depth_pct_max', 0):.0f}%",
                "Short-lived — likely sub-second burst from synchronized flows",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check for synchronized sources (NTP, snapshot, cron)",
                 "requires_approval": False},
            ]

        elif detection.label == "bgp_flap":
            bgp_ups = m.get("bgp_updates_per_s_max", 0)
            evidence_bullets = [
                f"BGP updates/s peaked at {bgp_ups:.0f} (baseline <1)",
                f"bgp_flaps_5min = {int(m.get('bgp_flaps_5min_max', 0))}",
                f"Prefix reachability mean {m.get('prefix_reachability_pct_mean', 100):.0f}%",
                "Control-plane event — data plane may still be forwarding",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check BFD timers and route flap history on peer",
                 "requires_approval": False},
                {"action": "bgp_drain", "target": detection.link_id,
                 "rationale": "If sessions don't stabilize in 5 min, drain this peer",
                 "requires_approval": True},
            ]

        elif detection.label == "transit_blackhole":
            evidence_bullets = [
                f"Loss {m.get('packet_loss_pct_mean', 0):.1f}% mean (peak {m.get('packet_loss_pct_max', 0):.0f}%)",
                f"Prefix reachability {m.get('prefix_reachability_pct_mean', 100):.0f}%",
                "BGP session may still be established — classic silent blackhole",
                "Packets ingress, do not egress — likely provider hardware issue",
            ]
            actions = [
                {"action": "bgp_drain", "target": detection.link_id,
                 "rationale": "AS-path prepend to shift traffic to the sibling transit",
                 "requires_approval": True},
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Open ticket with transit provider; check their PoP health",
                 "requires_approval": False},
            ]

        elif detection.label == "wan_latency":
            rtt_peak = m.get("rtt_ms_max", 0)
            rtt_mean = m.get("rtt_ms_mean", 0)
            evidence_bullets = [
                f"RTT peaked at {rtt_peak:.1f}ms (mean {rtt_mean:.1f}ms)",
                "Packet loss stayed low — this is a path-length issue not a congestion issue",
                "Likely fiber cut or BGP reroute onto backup path",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check traceroute path; confirm with carrier if fiber fault",
                 "requires_approval": False},
            ]

        elif detection.label == "policer_drop":
            evidence_bullets = [
                f"Loss {m.get('packet_loss_pct_mean', 0):.1f}% but queue only {m.get('queue_depth_pct_max', 0):.0f}%",
                "Drops at ingress (queue didn't fill) — policer rather than congestion",
                f"Byte rate capped around {m.get('bytes_in_mbps_max', 0):.0f} mbps",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Audit policer config; may be left over from a past mitigation",
                 "requires_approval": False},
            ]

        elif detection.label == "asymmetric_routing":
            evidence_bullets = [
                "Forward and return path rates diverge",
                f"Retransmit rate {m.get('retransmit_rate_pct_mean', 0):.1f}%",
                "Stateful devices (firewalls, load balancers) may drop return traffic",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Verify BGP path selection for both directions",
                 "requires_approval": False},
            ]

        # ============= Server-level anomalies ===============
        elif detection.label == "cpu_saturation":
            ev = detection.evidence or {}
            cpu = ev.get("cpu_pct", 0)
            load = ev.get("load_1m", 0)
            ctx = ev.get("ctx_switches", 0)
            vendor = ev.get("vendor", "")
            evidence_bullets = [
                f"CPU sustained at {cpu:.0f}% on {vendor} hardware",
                f"Load average {load:.1f} (many processes queued)",
                f"Context switches {ctx:,.0f}/s — heavy scheduling",
                "Likely runaway process or thread-pool exhaustion",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Run 'top -H' or 'perf top' to identify the hot process/thread",
                 "requires_approval": False},
            ]

        elif detection.label == "memory_pressure":
            ev = detection.evidence or {}
            mem = ev.get("mem_pct", 0)
            swap = ev.get("swap_pct", 0)
            oom = ev.get("oom_kills", 0)
            os_family = ev.get("os_family", "")
            evidence_bullets = [
                f"Memory {mem:.0f}% used, swap {swap:.0f}% used",
                f"{oom} OOM kills in last 5 min" if oom else "No OOM kills yet — approaching the edge",
                f"OS: {os_family} — check 'dmesg | tail' for killed processes",
                "Likely memory leak or undersized application heap",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Review /proc/meminfo, check for largest processes with 'ps aux --sort=-rss | head'",
                 "requires_approval": False},
            ]

        elif detection.label == "disk_full":
            ev = detection.evidence or {}
            disk = ev.get("disk_pct", 0)
            wait = ev.get("io_wait_ms", 0)
            errors = ev.get("disk_errors", 0)
            evidence_bullets = [
                f"Disk at {disk:.0f}% capacity",
                f"I/O wait {wait:.0f}ms — writes are queuing",
                f"{errors} disk errors in last 5 min" if errors else "No disk errors (yet)",
                "Likely runaway log file, orphaned data, or filesystem near exhaustion",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Run 'df -h' then 'du -sh /var/log/* /tmp/* | sort -h' to find the offender",
                 "requires_approval": False},
            ]

        elif detection.label == "nic_flap":
            ev = detection.evidence or {}
            flaps = ev.get("flaps_5min", 0)
            errors = ev.get("errors_5min", 0)
            evidence_bullets = [
                f"{flaps} NIC flaps in last 5 min",
                f"{errors} interface errors",
                "Classic signs: bad SFP, damaged cable, or autoneg mismatch",
                "Throughput drops during each flap; TCP retransmits follow",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check 'ethtool <iface>' for link flap counter and SFP diagnostics",
                 "requires_approval": False},
                {"action": "replace_optics", "target": detection.link_id,
                 "rationale": "If ethtool confirms dying optic, hot-swap the SFP module",
                 "requires_approval": True},
            ]

        elif detection.label == "kernel_panic":
            ev = detection.evidence or {}
            vendor = ev.get("vendor", "")
            os_family = ev.get("os_family", "")
            evidence_bullets = [
                f"Host silent — not responding to ICMP from leaf",
                f"All counters zero, previously healthy",
                f"Hardware: {vendor}, OS: {os_family}",
                "Likely kernel panic, hardware fault, or power failure",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check iDRAC/iLO/eBMC console for panic trace; power-cycle if confirmed dead",
                 "requires_approval": False},
            ]

        elif detection.label == "high_context_switches":
            ev = detection.evidence or {}
            ctx = ev.get("ctx_switches", 0)
            cpu = ev.get("cpu_pct", 0)
            evidence_bullets = [
                f"Context switches {ctx:,.0f}/s but CPU only {cpu:.0f}%",
                "Box is busy doing nothing useful — lots of scheduling, little work",
                "Typical causes: thread pool too large, thundering herd, lock contention",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Run 'perf sched record' to find the ping-pong",
                 "requires_approval": False},
            ]

        elif detection.label == "security_denial_storm":
            ev = detection.evidence or {}
            denials = ev.get("denials_5min", 0)
            os_family = ev.get("os_family", "")
            mac = "SELinux" if os_family == "rhel" else "AppArmor"
            evidence_bullets = [
                f"{denials} {mac} denials in last 5 min",
                "Either a misconfigured deployment tripping the policy, or a compromise attempt",
                f"Check audit log: {'ausearch -m AVC' if os_family == 'rhel' else 'journalctl -xe | grep apparmor'}",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": f"Review {mac} audit log and decide: temporary permissive, new policy, or incident response",
                 "requires_approval": False},
            ]

        # ============= Kubernetes infrastructure anomalies ===============
        elif detection.label == "pod_oomkilled":
            ev = detection.evidence or {}
            dep = ev.get("deployment", "")
            mem_used = ev.get("mem_mb_used", 0)
            mem_limit = ev.get("mem_mb_limit", 0)
            node = ev.get("node", "")
            restarts = ev.get("restart_count", 0)
            evidence_bullets = [
                f"Pod killed by kernel OOM: mem was {mem_used:.0f}MB (limit {mem_limit}MB)",
                f"Deployment: {dep} · Node: {node}",
                f"Restart count: {restarts}",
                "Likely causes: memory leak, undersized limit, traffic spike exhausting heap",
            ]
            actions = [
                {"action": "restart_pod", "target": detection.link_id,
                 "rationale": "Quick relief — new pod comes up clean. If issue recurs in < 5min, it's a leak not a spike.",
                 "requires_approval": False},    # safe-tier: restart is auto
                {"action": "increase_memory_limit", "target": dep,
                 "rationale": f"If this is a consistent load issue, bump limit above {mem_limit}MB",
                 "requires_approval": True},
            ]

        elif detection.label == "pod_crashloop":
            ev = detection.evidence or {}
            dep = ev.get("deployment", "")
            restarts = ev.get("restart_count", 0)
            evidence_bullets = [
                f"Pod crashing repeatedly: {restarts} restarts, kubelet in backoff",
                f"Deployment: {dep}",
                "Typical causes: bad config (ConfigMap/Secret), missing dependency (DB unreachable), "
                "application bug in startup path, or image regression",
                "Check logs of the most recent terminated container: kubectl logs <pod> --previous",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Pull container logs from the failed instances to find the startup error",
                 "requires_approval": False},
                {"action": "rollback_deployment", "target": dep,
                 "rationale": "If the last deploy is the trigger, rolling back is the fastest remediation",
                 "requires_approval": True},    # risky-tier: rollback needs approval
            ]

        elif detection.label == "image_pull_backoff":
            ev = detection.evidence or {}
            dep = ev.get("deployment", "")
            evidence_bullets = [
                "Pod can't pull its container image",
                f"Deployment: {dep}",
                "Common causes: wrong image tag, registry auth failed, registry down, network ACL",
                "Check imagePullSecrets and the deployment's image: spec.template.spec.containers[].image",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check events: kubectl describe pod <pod> — look for ErrImagePull events",
                 "requires_approval": False},
            ]

        elif detection.label == "node_not_ready":
            ev = detection.evidence or {}
            node = ev.get("node", "")
            same_failed = ev.get("same_node_failed", 0)
            evidence_bullets = [
                f"Node {node} is NotReady — {same_failed} pods on this node are all Failed",
                "kubelet likely lost connectivity to the control plane or the node crashed",
                "Pods should be reschedule-able onto other nodes after pod-eviction-timeout",
            ]
            actions = [
                {"action": "investigate", "target": node,
                 "rationale": f"Check kubelet logs and host health on {node}",
                 "requires_approval": False},
                {"action": "drain_node", "target": node,
                 "rationale": "If node is confirmed dead, drain to force-evict any stuck pods",
                 "requires_approval": True},    # risky: drain affects scheduling
            ]

        elif detection.label == "pod_evicted":
            ev = detection.evidence or {}
            node = ev.get("node", "")
            dep = ev.get("deployment", "")
            evidence_bullets = [
                f"Pod evicted from {node} — usually node resource pressure",
                f"Deployment: {dep}",
                "kubelet evicts under memory/disk pressure, starting with low-QoS pods",
                "Check node's allocatable resources and other pods' requests",
            ]
            actions = [
                {"action": "investigate", "target": node,
                 "rationale": "Check node pressure conditions and current resource allocation",
                 "requires_approval": False},
            ]

        elif detection.label == "hpa_thrashing":
            ev = detection.evidence or {}
            dep = ev.get("deployment", "")
            cv = ev.get("cv", 0)
            mean_cpu = ev.get("mean_cpu_m", 0)
            evidence_bullets = [
                f"HPA for {dep} is scaling up and down rapidly (CV={cv})",
                f"Mean CPU {mean_cpu}m — flapping around the scale-up threshold",
                "Common causes: target utilization too tight, scale-down stabilization too short, "
                "noisy workload, or CPU requests set too low",
            ]
            actions = [
                {"action": "investigate", "target": dep,
                 "rationale": "Tune HPA: widen target range, increase stabilization window, "
                              "or revisit resource requests",
                 "requires_approval": False},
            ]

        elif detection.label == "pvc_full":
            ev = detection.evidence or {}
            dep = ev.get("deployment", "")
            evidence_bullets = [
                f"PVC near capacity for {dep}",
                "Stateful pod writes are failing — likely db, logs, or working set overflow",
                "Check PVC usage: kubectl exec <pod> -- df -h",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Identify what's filling the volume; evict old data if safe",
                 "requires_approval": False},
                {"action": "expand_pvc", "target": dep,
                 "rationale": "If storage class supports expansion, grow the PVC",
                 "requires_approval": True},
            ]

        # ============= Application-layer anomalies ===============
        elif detection.label == "db_connection_pool_exhausted":
            ev = detection.evidence or {}
            used = ev.get("db_used", 0)
            mx = ev.get("db_max", 0)
            err = ev.get("error_pct", 0)
            p99 = ev.get("p99_ms", 0)
            evidence_bullets = [
                f"DB connection pool saturated: {used}/{mx} in use",
                f"Error rate {err:.1f}%, p99 {p99:.0f}ms",
                "Callers are waiting on connections that never free — "
                "likely a slow query holding connections, or a leak in the pool client",
                "Check pg_stat_activity for long-running queries",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Identify slow or stuck queries; check pool configuration for leaks",
                 "requires_approval": False},
                {"action": "increase_pool_size", "target": detection.link_id,
                 "rationale": "Temporary relief if load has outgrown the configured pool",
                 "requires_approval": True},
            ]

        elif detection.label == "slow_query":
            ev = detection.evidence or {}
            slow_q = ev.get("slow_queries_5min", 0)
            p99 = ev.get("p99_ms", 0)
            evidence_bullets = [
                f"{slow_q} slow queries in last 5 min",
                f"p99 latency {p99:.0f}ms",
                "Usually: missing index, stale stats, locking contention, or a new expensive query",
                "Check pg_stat_statements / slow query log to identify the offending SQL",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Pull the top queries from pg_stat_statements and EXPLAIN them",
                 "requires_approval": False},
            ]

        elif detection.label == "error_rate_spike":
            ev = detection.evidence or {}
            err = ev.get("error_pct", 0)
            baseline = ev.get("baseline_err_pct", 0)
            dep = ev.get("deployment", "")
            evidence_bullets = [
                f"Error rate {err:.1f}% (baseline {baseline:.2f}%)",
                f"Deployment: {dep}",
                "Could be: recent deploy introduced a bug, upstream dependency failing, "
                "or a specific customer/endpoint triggering an edge case",
                "Check recent deployments and error log patterns (error_type, endpoint)",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Pull error log samples; check deployment history",
                 "requires_approval": False},
                {"action": "rollback_deployment", "target": dep,
                 "rationale": "If this correlates with a recent deploy, roll back",
                 "requires_approval": True},
            ]

        elif detection.label == "latency_spike":
            ev = detection.evidence or {}
            p99 = ev.get("p99_ms", 0)
            baseline_p99 = ev.get("baseline_p99_ms", 0)
            p95 = ev.get("p95_ms", 0)
            dep = ev.get("deployment", "")
            evidence_bullets = [
                f"p99 {p99:.0f}ms (baseline {baseline_p99:.0f}ms), p95 {p95:.0f}ms",
                f"Deployment: {dep}, errors remain low",
                "Latency-only issues usually mean: GC pauses, slow downstream, noisy neighbor on the node, "
                "or a cold cache. Error rate stayed normal so not a bug",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check JVM/runtime GC, downstream latency, and node contention",
                 "requires_approval": False},
            ]

        elif detection.label == "cache_miss_storm":
            ev = detection.evidence or {}
            dep = ev.get("deployment", "")
            evidence_bullets = [
                f"Cache miss rate spiked on {dep}",
                "Downstream request rate rising + latency up",
                "Usually a cache eviction event, a flush, or a schema change that invalidated keys",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Check cache stats (redis INFO, memcached stats) and recent invalidation events",
                 "requires_approval": False},
            ]

        elif detection.label == "upstream_timeout_cascade":
            ev = detection.evidence or {}
            timeouts = ev.get("upstream_timeouts_5min", 0)
            dep = ev.get("deployment", "")
            evidence_bullets = [
                f"{timeouts} upstream timeouts in 5 min on {dep}",
                "Downstream service is slow or failing; this service's clients are retrying",
                "Fix the root cause upstream first, then this service should recover",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Trace the call graph to find the slow/failing downstream service",
                 "requires_approval": False},
            ]

        elif detection.label == "anomaly_iforest":
            # IForest flagged an outlier that no rule caught — agent has to
            # look at which features stuck out to figure out what's happening
            ev = detection.evidence or {}
            score = ev.get("iforest_score", 0)
            feats = ev.get("top_outlier_features", [])
            dep = ev.get("deployment", "")
            feat_str = ", ".join(f['name'] for f in feats[:3]) if feats else "unknown"
            evidence_bullets = [
                f"IsolationForest flagged this pod as an outlier (score {score})",
                f"Top unusual features: {feat_str}",
                f"Deployment: {dep}",
                "No rule matched — pattern doesn't fit any known anomaly type",
                "This is the kind of thing that often precedes a new failure mode",
            ]
            actions = [
                {"action": "investigate", "target": detection.link_id,
                 "rationale": "Pull recent metrics and compare to baseline; may need a new detection rule",
                 "requires_approval": False},
            ]

        else:
            evidence_bullets = ["Anomaly detected but root cause not yet determined"]
            actions = [{"action": "investigate", "target": detection.link_id,
                        "rationale": "Pull longer history to characterize pattern",
                        "requires_approval": False}]

        # ============= Cross-layer correlation =============
        # If we detected a network symptom, check if any server in the same
        # rack is the root cause.
        if detection.label in ("silent_loss", "congestion") and hasattr(self.ctx, "get_rack_servers"):
            try:
                rack_servers = self.ctx.get_rack_servers(detection.link_id)
                bad_servers = [s for s in rack_servers
                               if s.get("anomaly", "normal") != "normal"
                               or s.get("disk_used_pct", 0) > 90
                               or s.get("mem_used_pct", 0) > 90
                               or not s.get("reachable", 1)]
                if bad_servers:
                    sv = bad_servers[0]
                    server_anomaly = sv.get("anomaly", "unknown-issue")
                    evidence_bullets.insert(
                        0,
                        f"Server {sv['server_id']} ({sv.get('vendor', '?')}) is unhealthy — "
                        f"{server_anomaly}, disk {sv.get('disk_used_pct', 0):.0f}%, mem {sv.get('mem_used_pct', 0):.0f}%"
                    )
                    correlated = [sv["server_id"]] + correlated
                    actions.insert(0, {
                        "action": "investigate",
                        "target": sv["server_id"],
                        "rationale": f"Network symptom may be caused by host-level issue on {sv['server_id']}",
                        "requires_approval": False,
                    })
            except Exception:
                pass

        # If we detected a pod anomaly, check the node — maybe it's an infra issue
        # affecting multiple pods on the same host
        if detection.label in POD_DIAGNOSIS_LABELS and hasattr(self.ctx, "get_pod_state"):
            try:
                pod_state = self.ctx.get_pod_state(detection.link_id)
                if pod_state.get("found") and pod_state.get("node"):
                    node = pod_state["node"]
                    server_state = self.ctx.get_server_state(node)
                    if server_state.get("found") and server_state.get("anomaly", "normal") != "normal":
                        srv_anom = server_state.get("anomaly")
                        evidence_bullets.insert(0,
                            f"Node {node} has server-level anomaly '{srv_anom}' — "
                            f"the pod failure is likely caused by the host, not the app")
                        correlated = [node] + correlated
                        actions.insert(0, {
                            "action": "investigate",
                            "target": node,
                            "rationale": f"Pod failure likely caused by host-level {srv_anom}. "
                                         f"Fix the node first — pods will stabilize.",
                            "requires_approval": False,
                        })
            except Exception:
                pass

        # If a pod has upstream_timeout_cascade, find which downstream is the culprit
        if detection.label == "upstream_timeout_cascade" and hasattr(self.ctx, "get_pod_state"):
            try:
                pod_state = self.ctx.get_pod_state(detection.link_id)
                if pod_state.get("found"):
                    deployment = pod_state.get("deployment", "")
                    deps_info = self.ctx.get_service_deps(deployment)
                    callees = deps_info.get("callees", [])
                    for callee in callees:
                        callee_state = self.ctx.get_deployment_state(callee)
                        if callee_state.get("replicas_ready", 999) < callee_state.get("replicas_desired", 0):
                            evidence_bullets.insert(0,
                                f"Downstream service '{callee}' has "
                                f"{callee_state['replicas_ready']}/{callee_state['replicas_desired']} "
                                f"replicas ready — this is the root cause")
                            correlated = [callee] + correlated
                            actions.insert(0, {
                                "action": "investigate",
                                "target": callee,
                                "rationale": f"Fix {callee} first — this service will recover automatically",
                                "requires_approval": False,
                            })
                            break
                        if callee_state.get("p99_max_ms", 0) > 500:
                            evidence_bullets.insert(0,
                                f"Downstream '{callee}' has p99={callee_state['p99_max_ms']:.0f}ms "
                                f"— that's the source of the cascade")
                            correlated = [callee] + correlated
                            actions.insert(0, {
                                "action": "investigate",
                                "target": callee,
                                "rationale": f"Fix latency on {callee}; upstream services will recover",
                                "requires_approval": False,
                            })
                            break
            except Exception:
                pass

        return {
            "root_cause": self._label_to_cause(detection.label, correlated),
            "confidence": detection.confidence,
            "evidence": evidence_bullets,
            "correlated_links": correlated,
            "suggested_actions": actions,
            "references_past_incidents": [inc.id for inc, _ in similar],
        }

    @staticmethod
    def _label_to_cause(label: str, correlated: list[str]) -> str:
        if label == "congestion" and correlated:
            if "/srv" in correlated[0]:
                return f"Network symptom caused by server-level issue on {correlated[0]}"
            return f"Traffic shift from failed link {correlated[0]} (not originated locally)"
        if label == "silent_loss" and correlated and "/srv" in correlated[0]:
            return f"Network loss correlates with host-level issue on {correlated[0]}"
        if label == "upstream_timeout_cascade" and correlated:
            return f"Cascading failure from downstream service '{correlated[0]}'"
        # Pod anomaly with a node in its correlated list means node-caused
        if label in POD_DIAGNOSIS_LABELS and correlated:
            for c in correlated:
                if "/srv" in c:
                    return f"Pod failure caused by host-level issue on node {c}"
        return {
            "ddos_syn": "Distributed SYN flood targeting hosted services",
            "ddos_amp": "Reflection/amplification DDoS (likely DNS/NTP)",
            "link_down": "Physical link failure or neighbor device issue",
            "silent_loss": "Physical-layer degradation (optics or cable)",
            "congestion": "Sustained oversubscription",
            "microburst": "Transient burst exceeding switch buffer",
            "bgp_flap": "BGP session instability — check BFD timers or peer health",
            "transit_blackhole": "Transit provider announcing but silently dropping traffic",
            "wan_latency": "WAN path degradation — likely fiber cut or reroute onto backup",
            "policer_drop": "Edge policer dropping legitimate traffic at ingress",
            "asymmetric_routing": "Forward and return paths diverge — BGP path selection issue",
            "cpu_saturation": "CPU sustained at saturation — runaway process or undersized capacity",
            "memory_pressure": "Memory exhausted — leak, undersized heap, or OOM kill storm",
            "disk_full": "Filesystem nearly full — runaway log, orphaned data, or capacity planning miss",
            "nic_flap": "Network interface flapping — bad SFP, cable, or autoneg mismatch",
            "kernel_panic": "Host went silent — kernel panic, hardware fault, or power failure",
            "high_context_switches": "Runaway context switching without CPU load — lock contention or thread-pool misconfig",
            "security_denial_storm": "SELinux/AppArmor denying syscalls en masse — misconfigured deploy or compromise attempt",
            "pod_oomkilled": "Pod exceeded its memory limit and was OOM-killed by the kernel",
            "pod_crashloop": "Pod is repeatedly crashing on startup — bad config, missing dependency, or image regression",
            "image_pull_backoff": "Pod can't pull its container image — bad tag, auth, or registry issue",
            "node_not_ready": "Kubernetes node is NotReady — kubelet or host-level problem",
            "pod_evicted": "Pod evicted due to node resource pressure",
            "hpa_thrashing": "Horizontal Pod Autoscaler rapidly scaling up and down",
            "pvc_full": "Persistent volume nearly full — stateful writes failing",
            "db_connection_pool_exhausted": "Database connection pool saturated — queries stuck or connection leak",
            "slow_query": "One or more queries running far longer than baseline",
            "error_rate_spike": "Application error rate jumped — new bug, bad deploy, or downstream failure",
            "latency_spike": "Application latency climbing with errors normal — GC, slow downstream, or noisy neighbor",
            "cache_miss_storm": "Cache invalidated en masse — downstream seeing unexpected load",
            "upstream_timeout_cascade": "Service timeouts cascading from a downstream dependency",
            "anomaly_iforest": "Statistical outlier flagged by IsolationForest — no rule matched",
        }.get(label, "Unknown")
