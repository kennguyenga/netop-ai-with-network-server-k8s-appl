"""
Seed the incident knowledge base with a handful of realistic past incidents.

In production, this would pull from your actual post-mortem / ticketing
system (Jira, PagerDuty, Statuspage). Here we hand-craft a small set
that cover each anomaly class.
"""
from __future__ import annotations

from src.incident_store import Incident, IncidentStore


SEED_INCIDENTS: list[Incident] = [
    Incident(
        id="INC-1042",
        label="ddos_syn",
        symptoms=(
            "Leaf uplink pps spiked from 4M to 26M over 90s, avg packet size "
            "dropped to ~280B, SYN share climbed past 0.6, src_ip_entropy "
            "rose to 12.5. No corresponding bytes_in_mbps spike."
        ),
        root_cause="Distributed SYN flood against customer VIP 203.0.113.42",
        fix=(
            "Applied 2M pps ingress policer on affected uplink. Coordinated "
            "with upstream transit to null-route the VIP at their edge for "
            "15 minutes. Permanent fix: enabled SYN cookies on load balancer."
        ),
        tags=["ddos", "syn_flood", "policer", "volumetric"],
    ),
    Incident(
        id="INC-1078",
        label="ddos_amp",
        symptoms=(
            "Sudden 200 Gbps ingress on a single leaf uplink. Avg packet "
            "size ~1200B. tcp_udp_ratio collapsed from 5.0 to 0.2. Only "
            "~12 distinct source IPs. Dest port 53 (DNS)."
        ),
        root_cause=(
            "DNS amplification attack using open resolvers as reflectors. "
            "Attacker spoofed victim IP, queried 12 open resolvers for "
            "ANY records."
        ),
        fix=(
            "Rate-limited UDP/53 inbound to affected prefix at 5 Gbps. "
            "Reported reflectors to their operators. Longer term: worked "
            "with transit to deploy BCP38 source-address-validation."
        ),
        tags=["ddos", "amplification", "dns", "reflection"],
    ),
    Incident(
        id="INC-1103",
        label="link_down",
        symptoms=(
            "Leaf3-spine1 went link_up=0 at 03:14 UTC. BGP session dropped. "
            "leaf3-spine2 queue depth climbed to 78% as traffic shifted. "
            "Customer latency on leaf3-attached services rose ~3ms."
        ),
        root_cause=(
            "Transceiver failure on spine1 port. Rx power dropped below "
            "-12 dBm threshold."
        ),
        fix=(
            "Drained leaf3-spine1 with local_pref adjustment to let ECMP "
            "converge cleanly onto spine2. Replaced optic during next "
            "maintenance window. BGP session re-established."
        ),
        tags=["link_failure", "optics", "ecmp", "sibling_congestion"],
    ),
    Incident(
        id="INC-1156",
        label="silent_loss",
        symptoms=(
            "Customer complaints about retransmits on leaf2-spine2. "
            "packet_loss_pct rose to 3.5% but bytes_in_mbps and packets_in_pps "
            "were normal. No queue buildup. CPU normal."
        ),
        root_cause=(
            "Marginal fiber splice losing ~3% of packets. Optical light "
            "levels borderline but above alarm threshold."
        ),
        fix=(
            "Swapped fiber patch cable. Loss returned to baseline. Added "
            "monitoring on rx_power with a tighter threshold."
        ),
        tags=["silent_packet_loss", "fiber", "optics", "physical_layer"],
    ),
    Incident(
        id="INC-1199",
        label="congestion",
        symptoms=(
            "leaf4-spine1 queue_depth_pct pegged at 90%+ for 20 minutes. "
            "RTT climbed from 0.4ms to 12ms. Loss 2%. No attack signature."
        ),
        root_cause=(
            "Backup job kicked off on tenant VMs attached to leaf4 at "
            "02:00. ECMP hashing placed both flows on spine1, oversubscribing "
            "that uplink."
        ),
        fix=(
            "Short term: enabled ECN marking on leaf4 uplinks. Long term: "
            "moved backup window to 04:00 and staggered tenant schedules. "
            "Considered resilient hashing to avoid flow polarization."
        ),
        tags=["congestion", "ecmp_polarization", "ecn", "oversubscription"],
    ),
    Incident(
        id="INC-1231",
        label="microburst",
        symptoms=(
            "leaf1-spine1 dropped ~400 packets in a 2s window. Mean "
            "utilization was under 40%. Queue briefly hit 85%. Customer "
            "trading app reported a 40ms stall."
        ),
        root_cause=(
            "Synchronized NTP-triggered snapshots across many VMs caused "
            "a 150 Gbps microburst exceeding switch buffer headroom."
        ),
        fix=(
            "Increased shared-buffer allocation on affected ASIC queue. "
            "Worked with app team to jitter snapshot timing. Added "
            "microburst-aware monitoring (per-1s counters)."
        ),
        tags=["microburst", "buffer", "elephant_flow", "snapshot_storm"],
    ),
    Incident(
        id="INC-1304",
        label="bgp_flap",
        symptoms=(
            "dc-east/edge1-transit-att shows bgp_updates_per_s climbing to "
            "180/s (baseline <1). bgp_flaps_5min = 12. Prefix reachability "
            "oscillating 75-95%. Traffic volume roughly normal."
        ),
        root_cause=(
            "BFD session between edge1 and upstream transit was "
            "misconfigured to a 50ms interval, hitting spurious timeouts "
            "during a period of elevated path-queue latency."
        ),
        fix=(
            "Raised BFD interval to 300ms with 3x multiplier. Sessions "
            "stabilized within 2 minutes. Added alarm on "
            "bgp_updates_per_s > 10 to catch flap storms early."
        ),
        tags=["bgp", "bfd", "flap_storm", "transit"],
    ),
    Incident(
        id="INC-1357",
        label="transit_blackhole",
        symptoms=(
            "dc-west/edge2-transit-tata accepting packets but returning "
            "almost none. loss_pct peaked at 22%. prefix_reachability_pct "
            "dropped to 58%. BGP session still up — classic blackhole."
        ),
        root_cause=(
            "Transit provider had a hardware failure in a regional PoP. "
            "BGP announcements continued (control plane healthy) but "
            "line cards dropping data plane traffic."
        ),
        fix=(
            "Manually prepended AS-path to shift traffic off tata and onto "
            "att transit via edge1. Filed provider ticket; they confirmed "
            "and rerouted internally within 40 minutes. Added automated "
            "reachability-vs-BGP mismatch alert."
        ),
        tags=["transit", "blackhole", "reachability", "bgp_stale"],
    ),
    Incident(
        id="INC-1402",
        label="wan_latency",
        symptoms=(
            "wan/dc-east-dc-west RTT jumped from 22ms to 65ms within 30 "
            "seconds. Packet loss stayed at ~0.02% (fine). Jitter doubled. "
            "Application teams reported database replication lag."
        ),
        root_cause=(
            "Fiber cut on the primary east-west path. Traffic automatically "
            "rerouted onto a longer southern backup path adding ~43ms. "
            "No packet loss because the backup path was healthy."
        ),
        fix=(
            "Coordinated with carrier on fiber repair (8-hour ETA). "
            "Temporarily shifted latency-sensitive DB replication to the "
            "east-eu path via dc-eu transit. Added alert on WAN RTT delta."
        ),
        tags=["wan", "fiber_cut", "reroute", "backup_path"],
    ),
    Incident(
        id="INC-1435",
        label="policer_drop",
        symptoms=(
            "dc-east/spine1-edge1 loss climbed to 6% but queue depth stayed "
            "at 8%. Byte rate capped suspiciously flat at 80 Gbps. "
            "Customers reported random API failures."
        ),
        root_cause=(
            "Edge ingress policer was set to 80 Gbps during a previous "
            "DDoS mitigation and never raised back. Organic traffic "
            "growth pushed legitimate peak past the cap."
        ),
        fix=(
            "Raised policer to 150 Gbps and added monitoring on "
            "policer-drop counters. Audit of other edges found two more "
            "stuck at temporary limits."
        ),
        tags=["policer", "qos", "ingress", "config_drift"],
    ),
    Incident(
        id="INC-1501",
        label="cpu_saturation",
        symptoms=(
            "HPE ProLiant DL380 running RHEL 9 showed cpu_util stuck above "
            "95% for 20 minutes with load_avg_1m around 180. Context switches "
            "elevated to ~80k/s. Java app service response times p99 went "
            "from 40ms to 2.4s. CPU distribution shows one process pegged."
        ),
        root_cause=(
            "JVM entered a GC death spiral — old generation was full, every "
            "allocation triggered full GC, G1 was spending ~85% of wall time "
            "collecting. Root cause was a memory leak in a 3rd-party "
            "logging library that accumulated MDC state per request."
        ),
        fix=(
            "Rolled the service to the previous version. Patched the logging "
            "library version pin in the Gradle file. Added a Prometheus "
            "alert on GC time > 200ms/s to catch the pattern earlier. "
            "Host CPU dropped back to ~25% within 90 seconds of the rollback."
        ),
        tags=["cpu", "jvm", "gc", "memory_leak", "hpe", "rhel"],
    ),
    Incident(
        id="INC-1534",
        label="memory_pressure",
        symptoms=(
            "Dell PowerEdge R750 on Ubuntu 22.04 — mem_used_pct climbed "
            "linearly from 45% to 96% over 6 hours. Swap usage hit 72% and "
            "OOM killer fired 8 times in 5 min, killing random worker "
            "processes. Disk I/O wait spiked to 80ms due to swap churn."
        ),
        root_cause=(
            "Memory leak in a long-running Python worker using a global "
            "cache without eviction. Cache grew unbounded as new customer "
            "records streamed in. The OOM killer targeted other processes "
            "first because the leaky worker had a lower oom_score_adj."
        ),
        fix=(
            "Restarted the worker (instant relief), then shipped a fix "
            "replacing the dict cache with cachetools.TTLCache(maxsize=10000). "
            "Set oom_score_adj=100 on the leaky process until the fix "
            "deployed, so it would die first if the issue recurred."
        ),
        tags=["memory", "leak", "oom", "python", "dell", "ubuntu"],
    ),
    Incident(
        id="INC-1567",
        label="disk_full",
        symptoms=(
            "IBM Power S1022 on RHEL 9 — /var filled from 62% to 99% in "
            "~40 minutes. disk_io_wait climbed to 180ms, TCP retransmits "
            "on the leaf uplink rose to 4% (app responses stalled). "
            "Leaf-level detector fired silent_loss; agent correctly "
            "correlated it to disk full on the host."
        ),
        root_cause=(
            "Runaway log file — application hit an infinite log loop due "
            "to a malformed config reload. ~180 GB written in 30 minutes. "
            "logrotate was configured but the size threshold was never "
            "hit because the rotation ran hourly."
        ),
        fix=(
            "Truncated the log with 'truncate -s 0', restarted the app "
            "with the corrected config. Tightened logrotate to size-based "
            "rotation (500M) instead of time-based. Added an alert on "
            "log directory growth > 10 GB/hr."
        ),
        tags=["disk", "logrotate", "runaway_log", "ibm", "power", "rhel"],
    ),
    Incident(
        id="INC-1602",
        label="nic_flap",
        symptoms=(
            "Dell PowerEdge R750 NIC0 showed 8 flaps in 5 minutes. RX/TX "
            "throughput dropped to near zero during each flap. Leaf switch "
            "port on the other end logged link-up/link-down events in sync. "
            "TCP connections on this host were failing with ECONNRESET."
        ),
        root_cause=(
            "Failing SFP+ optic on the server NIC. ethtool -m showed "
            "receiver power dropping below -12 dBm during flaps. Module "
            "was 3 years past its 5-year MTBF; temperature sensor reported "
            "intermittent threshold violations."
        ),
        fix=(
            "Hot-swapped the SFP module. Flaps stopped immediately. "
            "Audited all server NICs for SFP age > 4 years; identified "
            "27 more due for preventive replacement. Scheduled as "
            "rolling upgrade during maintenance windows."
        ),
        tags=["nic", "sfp", "optics", "hardware", "dell"],
    ),
    Incident(
        id="INC-1645",
        label="kernel_panic",
        symptoms=(
            "IBM Power S1022 on RHEL 9 went silent — no ICMP response from "
            "the leaf, no ssh, iDRAC/BMC console shows panic trace ending "
            "in __pagevec_lookup. Previously healthy for 40 days. All "
            "counters on the detector flatlined to zero at the panic time."
        ),
        root_cause=(
            "Known kernel bug in RHEL 9.2 (CVE-2023-52340) hit during "
            "heavy memory pressure on ppc64le. Tickled by a large memory "
            "allocation in a newly deployed service."
        ),
        fix=(
            "Power-cycled via eBMC — host came back clean. Upgraded "
            "kernel to 9.3 z-stream which includes the backported fix. "
            "Added a tripwire: if ppc64le hosts go silent for > 90s, "
            "automatically capture BMC console to the ticketing system."
        ),
        tags=["kernel", "panic", "ibm", "power", "rhel", "ppc64le"],
    ),
    # ----- Kubernetes infrastructure -----
    Incident(
        id="INC-1701",
        label="pod_oomkilled",
        symptoms=(
            "order-service pod was OOMKilled — kernel log showed "
            "'Memory cgroup out of memory: Killed process 1234'. Pod restart "
            "count jumped from 0 to 3 within 5 minutes. Every replica hitting "
            "the same limit in rotation. p99 latency on the api-gateway spiked "
            "to 800ms as timeouts cascaded upstream."
        ),
        root_cause=(
            "A change in request patterns (larger payloads from a new "
            "integration partner) pushed the per-request allocation above "
            "what the 512MB heap could hold. The container was sized for "
            "a 95th-percentile request, not the new 99th percentile."
        ),
        fix=(
            "Emergency: bumped limit to 1024MB to stop the bleeding. "
            "Follow-up: added a payload-size histogram metric, then tuned "
            "request limits in the service to reject oversized payloads "
            "at the edge (413 Payload Too Large) so they never hit backend. "
            "Limit reverted to 640MB after the change was safe."
        ),
        tags=["k8s", "oomkilled", "memory", "limit", "order-service"],
    ),
    Incident(
        id="INC-1712",
        label="pod_crashloop",
        symptoms=(
            "All pods of auth-service entered CrashLoopBackOff within 30 "
            "seconds of a deployment rollout. restartCount climbed to 7+ "
            "before kubelet backoff stretched past the HPA stabilization "
            "window. api-gateway started returning 503s."
        ),
        root_cause=(
            "New Helm chart referenced a ConfigMap key that didn't exist "
            "in the target namespace. Pod startup failed trying to read "
            "the missing key and exited with code 2. No preStop hook ran "
            "because the failure was pre-start."
        ),
        fix=(
            "Rolled back the deployment (kubectl rollout undo). Pods "
            "recovered in 45s. Root cause: CI pipeline doesn't validate "
            "ConfigMap references before rollout. Added a Helm test that "
            "runs kubectl diff in staging first."
        ),
        tags=["k8s", "crashloop", "configmap", "rollout", "auth-service"],
    ),
    Incident(
        id="INC-1725",
        label="image_pull_backoff",
        symptoms=(
            "Newly-rolled payment-service pods stuck in ImagePullBackOff. "
            "Old pods still running fine. Deployment partially progressed "
            "(2 of 4 replicas on new version) and then stalled."
        ),
        root_cause=(
            "Registry credential secret was rotated overnight but the "
            "secret in the payment-service namespace wasn't updated. Old "
            "pods had pulled before rotation so cached credentials held. "
            "New pods tried to pull and hit 401 Unauthorized."
        ),
        fix=(
            "kubectl create secret docker-registry regcred --from-file "
            "with the new creds, then kubectl rollout restart deployment/"
            "payment-service. Pods came up clean. Added a sealed-secret "
            "rotation check to the weekly audit."
        ),
        tags=["k8s", "imagepull", "registry", "auth", "secret_rotation"],
    ),
    Incident(
        id="INC-1734",
        label="db_connection_pool_exhausted",
        symptoms=(
            "inventory-db pod metrics showed 100/100 connections used for "
            "3+ minutes. payment-service callers started throwing 500s at "
            "~28% error rate. p99 latency on payment-service climbed to 2s "
            "as each request waited for a free connection."
        ),
        root_cause=(
            "A new endpoint in order-service was running a SELECT without "
            "a WHERE clause on a 40M-row table. Each query held a connection "
            "for 4+ seconds doing a sequential scan. Concurrent requests "
            "exhausted the pool."
        ),
        fix=(
            "Killed the runaway queries (pg_terminate_backend), added an "
            "index on the filter column that should have been there, deployed "
            "a fixed query with proper WHERE clause. Pool drained within 30s. "
            "Also added statement_timeout=10s at the postgres role level so "
            "rogue queries can't hold connections indefinitely."
        ),
        tags=["db", "connection_pool", "postgres", "slow_query", "payment"],
    ),
    Incident(
        id="INC-1745",
        label="slow_query",
        symptoms=(
            "inventory-db p99 climbed from 35ms to 380ms over 20 minutes, "
            "no error rate change. pg_stat_statements showed one query "
            "consuming 60% of total_time with mean_exec_time=412ms."
        ),
        root_cause=(
            "Autovacuum hadn't run on the inventory table in 14 days. "
            "Dead tuples accumulated to the point that every scan was "
            "reading 4x the needed pages. Table size on disk was 3.2x "
            "the live-row equivalent."
        ),
        fix=(
            "VACUUM ANALYZE on the hot table brought p99 back to 38ms "
            "within minutes. Root cause: autovacuum_vacuum_scale_factor=0.2 "
            "was too lax for this high-churn table. Set per-table override "
            "to 0.05 via ALTER TABLE ... SET (autovacuum_vacuum_scale_factor=0.05)."
        ),
        tags=["db", "slow_query", "postgres", "autovacuum", "inventory"],
    ),
    Incident(
        id="INC-1756",
        label="error_rate_spike",
        symptoms=(
            "payment-service error rate jumped from baseline 0.15% to 18% "
            "within 90 seconds of a deployment. All replicas affected. "
            "No corresponding latency increase — requests were failing fast."
        ),
        root_cause=(
            "New build introduced a null-check regression on an optional "
            "field. ~18% of incoming requests had that field unset (legacy "
            "clients). Each one threw NullPointerException and returned 500."
        ),
        fix=(
            "kubectl rollout undo deployment/payment-service — reverted in "
            "45s, error rate back to 0.2%. Root-caused the null check. "
            "Added a contract test that exercises all optional-field "
            "combinations. Release policy now requires that test to pass."
        ),
        tags=["app", "error_spike", "rollout", "regression", "payment"],
    ),
    Incident(
        id="INC-1767",
        label="pvc_full",
        symptoms=(
            "inventory-db writes started failing with 'ERROR: could not "
            "extend file: No space left on device'. PVC usage had climbed "
            "from 60% to 99% over 8 hours. No alert until writes broke."
        ),
        root_cause=(
            "WAL archiving had been silently failing for 3 days — the "
            "archive_command was pointing at a network share that had "
            "been renamed. WAL segments were accumulating on the data "
            "PVC instead of being shipped off."
        ),
        fix=(
            "Expanded PVC from 100GB to 200GB as emergency measure "
            "(storage class supported online expansion). Fixed the "
            "archive_command. Added alerts on pg_stat_archiver.last_failed_time "
            "and on PVC usage > 80%. Also fixed the monitoring gap."
        ),
        tags=["k8s", "pvc", "storage", "postgres", "wal", "monitoring_gap"],
    ),
    Incident(
        id="INC-1778",
        label="latency_spike",
        symptoms=(
            "order-service p99 latency climbed from 120ms baseline to "
            "900ms. Error rate unchanged at 0.08%. Affected all replicas "
            "but asymmetrically — one replica peaked at 1.4s, another "
            "stayed around 350ms."
        ),
        root_cause=(
            "Noisy-neighbor problem: a batch job pod was scheduled on "
            "the same node as 2 order-service replicas. The batch pod "
            "had no CPU limit and was running flat-out, starving the "
            "order-service pods of CPU time during GC."
        ),
        fix=(
            "Killed the batch pod, which had been scheduled by a one-off "
            "kubectl apply. p99 dropped to 140ms within a tick. Added "
            "pod anti-affinity rules: order-service cannot co-schedule "
            "with any pod in the 'batch' namespace. Also set a CPU limit "
            "on the batch pod template."
        ),
        tags=["k8s", "latency", "noisy_neighbor", "anti_affinity", "gc"],
    ),
    Incident(
        id="INC-1789",
        label="upstream_timeout_cascade",
        symptoms=(
            "api-gateway error rate jumped to 22%. Digging in, the 500s "
            "were all 'upstream timeout' with target=order-service. "
            "order-service itself showed 65% error rate, and its errors "
            "all pointed to payment-service. payment-service errors "
            "pointed to inventory-db. Four layers of cascading timeouts."
        ),
        root_cause=(
            "Root cause was at the DB layer — a single misbehaving query "
            "on inventory-db took its connection pool to saturation. "
            "Every layer above was waiting on the layer below, each with "
            "a different timeout, each generating its own error."
        ),
        fix=(
            "Fixed the query (it was the slow_query from INC-1745's "
            "pattern but different table). Lesson: during the incident, "
            "the api-gateway 500s were the noisiest signal but the "
            "least informative. The agent should have followed the "
            "call graph down to find the root. Added a 'root of cascade' "
            "heuristic to the diagnosis logic."
        ),
        tags=["app", "cascade", "call_graph", "timeout", "db_root_cause"],
    ),
    Incident(
        id="INC-1802",
        label="node_not_ready",
        symptoms=(
            "5 pods on dc-east/leaf2/srv02-ibm all went Unknown. kubelet "
            "stopped heartbeating to the control plane. Node showed "
            "NotReady in kubectl get nodes. Existing pods kept running "
            "(on the dead node's view of reality) but no new scheduling."
        ),
        root_cause=(
            "kubelet's disk I/O hung when the host's container runtime "
            "tried to write to a full journal partition. kubelet itself "
            "didn't crash — it just stopped making progress, so heartbeats "
            "stalled. After node-monitor-grace-period (40s), control "
            "plane marked the node NotReady."
        ),
        fix=(
            "SSH'd to the host, cleaned journal: journalctl --vacuum-size=500M. "
            "kubelet resumed heartbeats within 10s. Nodes marked Ready. "
            "Pods that had been evicted during the NotReady window "
            "reschedule-spread naturally. Follow-up: set journald "
            "SystemMaxUse in the node image to prevent recurrence."
        ),
        tags=["k8s", "node", "kubelet", "journal", "full_disk"],
    ),
]


def seed(path: str = "data/incidents.pkl") -> None:
    store = IncidentStore(path)
    store.items = list(SEED_INCIDENTS)
    store.build_index()
    store.save()
    print(f"Seeded {len(SEED_INCIDENTS)} incidents -> {path}")
    for inc in SEED_INCIDENTS:
        print(f"  {inc.id}  {inc.label:<12}  {inc.tags}")


if __name__ == "__main__":
    seed()
