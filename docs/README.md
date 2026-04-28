# NetOps-AI Documentation

This folder contains all design and operational documentation for the
NetOps-AI reference platform.

## Reading order

For new readers, in order of increasing detail:

| Doc | Audience | Time | Purpose |
|---|---|---|---|
| [HIGH_LEVEL_ARCHITECTURE.md](HIGH_LEVEL_ARCHITECTURE.md) | Anyone | 10 min | System overview, layers, components, swap-in path |
| [HLD.md](HLD.md) | Architects, reviewers | 25 min | Design rationale, problem framing, anomaly catalog, cross-layer correlation theory |
| [LLD.md](LLD.md) | Engineers extending the code | 40 min | Module-by-module APIs, schemas, signatures |
| [MESSAGE_FLOW.md](MESSAGE_FLOW.md) | Engineers debugging behavior | 20 min | Runtime call flow, request tracing, cascade scenarios |
| [WORKFLOW.md](WORKFLOW.md) | Operators, demo presenters | 15 min | Operator procedures, demo scenarios, troubleshooting |

## Diagrams

[`diagrams/`](diagrams/) contains Mermaid sources plus rendered SVG and PNG:

- **topology.{mmd,svg,png}** — Physical + logical topology (DCs, fabric, servers, pods)
- **architecture.{mmd,svg,png}** — Layered software architecture
- **message-flow.{mmd,svg,png}** — Runtime sequence diagram (cascade scenario)

To regenerate after editing `.mmd`:

```bash
npm install -g @mermaid-js/mermaid-cli
cd docs/diagrams
mmdc -i topology.mmd -o topology.svg -t dark -b transparent
mmdc -i topology.mmd -o topology.png -t dark -b transparent --width 1400
# Same for architecture.mmd and message-flow.mmd
```

## Screenshots

[`screenshots/`](screenshots/) holds dashboard captures referenced from
the README. Add new ones as `NN-name.png` (zero-padded ordering).

## Common search targets

| Question | Where to look |
|---|---|
| "What anomalies does the system detect?" | [HLD.md §3](HLD.md), [HIGH_LEVEL_ARCHITECTURE.md §6](HIGH_LEVEL_ARCHITECTURE.md) |
| "What does the database look like?" | [LLD.md §2 + §3](LLD.md) |
| "How does cross-layer correlation work?" | [HLD.md](HLD.md) §11.4, [MESSAGE_FLOW.md](MESSAGE_FLOW.md) |
| "How do I add a new anomaly type?" | [WORKFLOW.md §5](WORKFLOW.md) |
| "How do I run the demo?" | [WORKFLOW.md §3](WORKFLOW.md) |
| "What's the agent's tool schema?" | [LLD.md §6.1](LLD.md) |
| "Is the bandit really RL?" | [HLD.md §11.5](HLD.md), [LLD.md §8.5](LLD.md) — no |
| "What's the API surface?" | [LLD.md §11](LLD.md) |
| "How do I deploy to production?" | [WORKFLOW.md §8](WORKFLOW.md), [HIGH_LEVEL_ARCHITECTURE.md §8](HIGH_LEVEL_ARCHITECTURE.md) |
