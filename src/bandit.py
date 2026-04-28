"""Contextual bandit for adaptive action selection.

This is NOT full reinforcement learning. It's a contextual multi-armed
bandit using a simple Thompson-sampling-like update. Given a context
(anomaly_label, severity_bucket), it biases action suggestions toward
actions that historically resolved that context quickly.

The bandit supplements the rule-based action list — it doesn't replace it.
The agent still proposes actions from its rule branches; the bandit
re-ranks them by expected success rate.

HONEST LIMITATIONS:
- No actual reward from production outcomes — we use "incident resolved"
  as a coarse success signal, which is noisy.
- Cold start: first ~50 incidents per context, the bandit is essentially
  random. In that regime, it makes no difference vs the rule order.
- No exploration policy beyond UCB-style upper confidence bound tie-breaking.
- Can't learn new action types — the action space is fixed.

What it DOES give you:
- Persistent memory of which actions have worked
- Adaptive re-ranking: if `rollback_deployment` consistently works for
  `error_rate_spike`, the bandit will surface it before `investigate`.
- A way to compare "bandit says" vs "agent says" over time — useful for
  evaluating whether the learning is helping.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional


@dataclass
class ArmStats:
    """Stats for one (context, action) arm."""
    pulls: int = 0           # how many times this action was taken
    successes: int = 0       # how many times it led to incident resolution
    total_seconds_to_resolve: float = 0.0  # sum for computing mean

    @property
    def success_rate(self) -> float:
        return (self.successes + 1) / (self.pulls + 2)  # Laplace smoothing

    @property
    def mean_ttr(self) -> float:
        return (self.total_seconds_to_resolve / self.successes) if self.successes else 9999.0

    def ucb_score(self, total_pulls: int) -> float:
        """Upper confidence bound — prefer high success rate, boost for
        under-explored actions."""
        if self.pulls == 0:
            return 1.0  # untried actions get a chance
        exploit = self.success_rate
        explore = math.sqrt(2 * math.log(max(total_pulls, 1)) / self.pulls)
        return exploit + 0.3 * explore


class ActionBandit:
    """Context = (anomaly_label, severity_bucket), action = action string."""

    SEVERITY_BUCKETS = ("low", "medium", "high")

    def __init__(self, path: str | Path = "data/bandit.json"):
        self.path = Path(path)
        # stats[(context_key, action)] = ArmStats
        self.stats: dict[tuple[str, str], ArmStats] = {}
        self._load()

    @staticmethod
    def _bucket(severity: float) -> str:
        if severity < 0.33: return "low"
        if severity < 0.66: return "medium"
        return "high"

    @staticmethod
    def _context_key(label: str, severity: float) -> str:
        return f"{label}:{ActionBandit._bucket(severity)}"

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path) as f:
                blob = json.load(f)
            for k, v in blob.items():
                ctx, action = k.split("||")
                self.stats[(ctx, action)] = ArmStats(**v)
        except Exception:
            self.stats = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w") as f:
            blob = {f"{ctx}||{action}": asdict(stats)
                    for (ctx, action), stats in self.stats.items()}
            json.dump(blob, f, indent=2)

    def rank_actions(self, label: str, severity: float,
                     actions: list[dict]) -> list[dict]:
        """Re-rank a list of action dicts in-place using bandit scores.
        Each dict must have an 'action' string. Adds 'bandit_score' field
        for transparency.

        If we have no data for this context yet, returns the original
        order — don't pretend to know what we don't.
        """
        if not actions:
            return actions

        ctx = self._context_key(label, severity)
        total_pulls = sum(s.pulls for (c, _), s in self.stats.items() if c == ctx)

        # Score each action. Untried actions get score 1.0 (UCB's optimism).
        for a in actions:
            stats = self.stats.get((ctx, a["action"]))
            if stats is None:
                a["bandit_score"] = None  # unknown
                a["bandit_pulls"] = 0
            else:
                a["bandit_score"] = round(stats.ucb_score(total_pulls), 3)
                a["bandit_pulls"] = stats.pulls

        # Only re-sort if we have enough data to trust the bandit.
        # Threshold: at least 10 pulls total in this context.
        if total_pulls >= 10:
            def sort_key(a):
                s = a.get("bandit_score")
                return -s if s is not None else 0.5
            actions.sort(key=sort_key)

        return actions

    def record_pull(self, label: str, severity: float, action: str) -> None:
        """Call when an action is actually executed."""
        ctx = self._context_key(label, severity)
        key = (ctx, action)
        if key not in self.stats:
            self.stats[key] = ArmStats()
        self.stats[key].pulls += 1

    def record_outcome(self, label: str, severity: float, action: str,
                       success: bool, seconds_to_resolve: float = 0.0) -> None:
        """Call when an incident resolves (or times out)."""
        ctx = self._context_key(label, severity)
        key = (ctx, action)
        if key not in self.stats:
            self.stats[key] = ArmStats()
        if success:
            self.stats[key].successes += 1
            self.stats[key].total_seconds_to_resolve += seconds_to_resolve
        self.save()

    def summary(self) -> dict:
        """Human-readable view of what the bandit has learned so far."""
        by_context: dict[str, list[dict]] = {}
        for (ctx, action), stats in self.stats.items():
            by_context.setdefault(ctx, []).append({
                "action": action, "pulls": stats.pulls,
                "successes": stats.successes,
                "success_rate": round(stats.success_rate, 3),
                "mean_ttr_s": round(stats.mean_ttr, 1) if stats.successes else None,
            })
        return by_context
