# TRINITY NETWORK

<p align="center">
  <img src="https://img.shields.io/badge/STATUS-EARLY%20DEVELOPMENT-17b8a6?style=for-the-badge" alt="Early development" />
  <img src="https://img.shields.io/badge/NODES-3%20PLANNED-64748b?style=for-the-badge" alt="Three planned nodes" />
  <img src="https://img.shields.io/badge/PLATFORM-WINDOWS-2563eb?style=for-the-badge" alt="Windows" />
  <img src="https://img.shields.io/badge/BUDGET-%240-22c55e?style=for-the-badge" alt="No paid services required" />
</p>

<p align="center">
  <strong>Three machines. One control plane.</strong><br>
  A planned local-first orchestration platform for gaming experiments, heterogeneous GPU compute, AI training jobs and automated hardware testing.
</p>

> [!IMPORTANT]
> **Project status:** Trinity Network is currently a design and implementation starting point. The architecture below describes planned features—not verified running software, discovered devices or achieved FPS improvements.

## The lab

| Node | CPU | GPU | Proposed role |
| :--- | :--- | :--- | :--- |
| **TRINITY-01 · Host** | AMD Ryzen 7 3800X | Radeon RX 5700 XT · 8 GB | Gaming, dashboard, orchestration, AMD compute |
| **TRINITY-02 · Gateway** | Intel Core i7-7700HQ | GeForce GTX 1060 · 3 GB | Remote-access entry point, CUDA workloads, forwarding |
| **TRINITY-03 · Worker** | Intel Core i7-4790 | GeForce GTX 570 · 1.25 GB | Legacy CUDA, CPU experiments, hardware validation |

### Physical / access topology

```mermaid
flowchart TB
    A["TRINITY-01 • Ryzen 7 3800X / RX 5700 XT"]
    B["TRINITY-02 • i7-7700HQ / GTX 1060 3GB"]
    C["TRINITY-03 • i7-4790 / GTX 570"]
    A <-->|"RDP management access • existing network"| B
    B <-->|"Direct Ethernet data transfer"| C
    A -.->|"Direct reachability to be measured"| C
```

**Known setup:** The host connects to the laptop via RDP. The laptop and i7-4790 desktop have a direct Ethernet data-transfer link. Network addressing, link speeds, latency and whether the host can route directly to the worker have **not** been measured yet.

## Mission

Trinity should let an authorized developer or AI coding agent submit a job once, run it on a compatible machine, monitor its status, and retrieve structured results. Think of a small distributed test lab—not a magic way to merge three GPUs into one.

### Planned modules

| Module | Purpose | Stage |
| :--- | :--- | :--- |
| **Control** | Local Windows dashboard for node health, jobs and logs | Planned |
| **Agent** | Lightweight worker daemon on each machine | Planned |
| **Fabric** | Authenticated network transport and file transfer | Planned |
| **Scheduler** | Assign jobs by CPU/GPU capabilities and measured transfer cost | Planned |
| **Telemetry** | Record utilization, thermals, throughput and execution results | Planned |
| **MCP Gateway** | Restricted tools for Claude, Codex and other approved clients | Planned |
| **Bench Lab** | Reproducible compute and gaming benchmark runs | Planned |

## Proposed dashboard

A dark, desktop-first **Trinity Control** dashboard with restrained teal highlights:

- **Overview:** Three node cards, actual connection status, last heartbeat and recent activity.
- **Topology:** Visual links with measured latency, bandwidth and route information.
- **Jobs:** Queue, assign, cancel, retry and compare reproducible runs.
- **Hardware:** CPU, GPU, RAM, VRAM, temperatures and per-node capabilities.
- **Experiments:** Compare isolated Sinclair training runs, Zero kernels and Catalyst candidates.
- **Logs:** Searchable execution logs, exit codes and downloadable result bundles.

**Design rules:** Never paint an offline device green; don't substitute mock telemetry for real values; clearly distinguish simulated results, offline validation and physical hardware test results.

## Milestones

- [ ] **v0.1 — Foundation:** Node agent, authenticated handshake, basic system inventory, heartbeat and remote command allowlist.
- [ ] **v0.2 — Fabric:** Chunked transfers, checksum validation, reconnects and per-link bandwidth/latency benchmarking.
- [ ] **v0.3 — Control:** Functional Windows dashboard, job queue, logs and live status.
- [ ] **v0.4 — Agent tools:** Scoped MCP operations for deploy, start, stop, inspect and collect; audit log and confirmation for risky actions.
- [ ] **v0.5 — Compute lab:** Repeatable CPU, CUDA and AMD compute experiments, baseline comparisons and hardware-specific scheduling.
- [ ] **v1.0 — Supported gaming experiments:** Measured asynchronous offloading in instrumented applications where it actually improves throughput.

## Security model

Trinity is intended for a **trusted local network**, but still requires explicit authentication. Default-bind agents to the private LAN, use per-node credentials, allowlist commands and working directories, cap resource usage, and record an audit trail. Never expose RDP or job execution services directly to the public internet. A remote agent must not execute arbitrary shell commands without explicit authorization and suitable safeguards.

## Performance reality

- The three GPUs' VRAM is **distributed**, not a shared 12.25 GB allocation.
- Compute performance cannot simply be added to predict game FPS.
- Ethernet and Wi-Fi latency can overwhelm frame-by-frame GPU offloading.
- The best early workloads are independent training trials, build/test tasks, asset processing and asynchronous compute experiments.
- GTX 570 Fermi support requires legacy tooling and dedicated compatibility testing; modern CUDA stacks do not automatically support it.

## Related experiments

[Zero](https://github.com/SSTGxf) · [Catalyst](https://github.com/SSTGxf/Catalyst) · [BioCompute-RDNA](https://github.com/SSTGxf/BioCompute-RDNA) · [BioLLM](https://github.com/SSTGxf/BioLLM) · [Ferrox GTX 570](https://github.com/SSTGxf/GTX-570-Driver)

---

<p align="center"><sub>TRINITY NETWORK · Designed for real measurements, reproducible experiments and hardware that still has work to do.</sub></p>
