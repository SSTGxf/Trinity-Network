# TRINITY NETWORK

<p align="center">
  <strong>THREE MACHINES. ONE CONTROL PLANE.</strong><br>
  Local-first distributed development, hardware validation, AI experiments and gaming research.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/VERSION-0.1.0-19b8a8?style=for-the-badge" alt="v0.1.0" />
  <img src="https://img.shields.io/badge/STATUS-FOUNDATION%20PREVIEW-475569?style=for-the-badge" alt="Foundation preview" />
  <img src="https://img.shields.io/badge/RUNTIME-PYTHON%203.10%2B-2563eb?style=for-the-badge" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/TRANSPORT-TLS%20%2B%20PINNING-0d9488?style=for-the-badge" alt="Pinned TLS" />
</p>

> [!IMPORTANT]
> **v0.1.0 foundation preview:** This is working source, not a production release. The scheduler, worker processes, TLS relay, artifact transport and MCP adapter are implemented and locally tested. Your physical Windows PCs, actual Ethernet link, GPU compatibility and external MCP clients have not been validated. This does not combine hardware into one GPU or improve existing game FPS automatically.

## The lab

| Node | CPU | GPU | Intended role |
| :--- | :--- | :--- | :--- |
| **Host** | Ryzen 7 3800X | RX 5700 XT · 8 GB | Gaming, orchestration, AMD compute |
| **Gateway** | Core i7-7700HQ | GTX 1060 · 3 GB | CUDA, remote access, forwarding |
| **Worker** | Core i7-4790 | GTX 570 · 1.25 GB | Legacy CUDA, Ferrox validation, CPU jobs |

```mermaid
flowchart TB
    AI["Claude / Codex · local MCP client"] --> MCP["Trinity MCP · stdio"]
    MCP --> HOST["Ryzen host · SQLite scheduler + dashboard"]
    HOST --> LOCAL["Local worker · RX 5700 XT"]
    GATEWAY["Laptop worker · GTX 1060"] -->|"Pinned TLS polling"| HOST
    LEGACY["Desktop worker · GTX 570"] -->|"Direct Ethernet · pinned TLS"| RELAY["Laptop · fixed TCP relay"]
    RELAY -->|"TLS remains end-to-end"| HOST
```

Your existing RDP connection is for management. Trinity's workers initiate their own authenticated connections. The relay forwards only to the configured host; it does not terminate TLS or act as a general proxy.

## Trinity Control

A desktop-first dark control panel, served by the runtime at **http://127.0.0.1:8765**. Six views: cluster overview, individual nodes, job orchestration, network diagnostics, local AI access, and audit log.

- Live heartbeats with online/offline state; configured hardware is separate from observed inventory.
- Queue and cancel locally approved tests; view results and captured stdout/stderr.
- Upload an artifact in verified 256 KiB chunks, attach it to a job, and verify it on the destination.
- Measure end-to-end request latency and application payload download throughput.
- CPU and memory usage through Windows CIM; NVIDIA GPU telemetry where `nvidia-smi` supports it. Unavailable readings show —, not mock values.

The interface is implemented in HTML/CSS/JavaScript, not a screenshot or static concept. Browser rendering could not be verified in the build environment; HTML serving and JavaScript state tests are included.

## Start from a fresh Windows clone

Requires Python **3.10+** and Git. No third-party Python packages or PowerShell execution-policy changes are required. Open a normal PowerShell window:

```powershell
git clone https://github.com/SSTGxf/Trinity-Network.git
cd Trinity-Network
.\start.cmd
```

The launcher creates a private loopback configuration, starts the host and three local worker processes, waits for **3/3 authenticated workers online**, then opens **http://127.0.0.1:8765**. Keep the terminal open; press Ctrl+C to stop the demo processes. Process logs are in `trinity-config/launcher-logs/`.

To copy the operator token privately from another terminal in the repo, run:

```powershell
(Get-Content .\trinity-config\control.json -Raw | ConvertFrom-Json).admin_token | Set-Clipboard
```

Paste into the dashboard login. Do not share the token or a screenshot containing it. The loopback banner identifies the three processes as a local simulation, not three tested physical computers.

Alternatively run `py -3 -m trinity demo` (or `python -m trinity demo` on systems without the Windows launcher). No PowerShell script is necessary. If the original installation left an incomplete configuration, use `.\start.cmd --config-dir trinity-config-fresh` and use that directory's token instead. If a previous host is still running, stop it before starting another.

To run an unattended launch self-check including one CPU benchmark on each simulated worker, use `.\start.cmd --check --config-dir trinity-config-check`. It starts the processes, waits for all three jobs to succeed, then shuts down.

## Deploy across three PCs

Read [the Windows LAN setup guide](docs/LAN-SETUP.md) before deploying. It covers the laptop relay, firewall rules, certificate pinning, pre-approved job profiles, and MCP configuration. Generate a separate LAN config; do not reuse the loopback directory.

## Command line

```powershell
py -3 -m trinity nodes --config trinity-config/control.json
py -3 -m trinity submit --config trinity-config/control.json gateway cpu_benchmark
py -3 -m trinity jobs --config trinity-config/control.json
py -3 -m trinity result --config trinity-config/control.json JOB_ID
py -3 -m trinity cancel --config trinity-config/control.json JOB_ID
py -3 -m trinity upload --config trinity-config/control.json .\build.zip
py -3 -m trinity submit --config trinity-config/control.json worker artifact_verify --artifact SHA256
```

Built-in profiles: `inventory`, `cpu_benchmark` (single-thread SHA-256), `network_benchmark`, `artifact_verify`. Custom jobs require a machine owner's local approval of a fixed executable and fixed arguments. Uploaded files are stored as inert `artifact.bin` and never executed automatically.

### MCP tools

| Tool | Purpose |
| :--- | :--- |
| `list_nodes`, `get_hardware`, `get_telemetry` | Inspect actual worker state |
| `deploy_build` | Upload a pre-staged file from the operator's staging directory |
| `run_job`, `run_parallel` | Queue locally approved jobs |
| `list_jobs`, `get_results`, `stop_job` | Inspect, collect and cancel |
| `benchmark_network`, `audit_logs` | Diagnostics and audit history |

```powershell
py -3 -m trinity mcp --config trinity-config/control.json
```

This starts a standard local stdio adapter, not a public MCP endpoint. A compatible locally connected coding agent must explicitly configure and authorize it. ChatGPT web or Claude web does not automatically gain access.

## Validation

```powershell
py -3 -m unittest discover -s tests -v
node --test tests/ui.test.js
```

The integration suite exercises authenticated HTTP, pinned TLS through a fixed relay, simultaneous jobs on three separate worker processes, checksum-verified upload/download, rejection of invalid operations, cancellation and job recovery. All run on a single isolated test machine; see [validation log](docs/VALIDATION.md) for scope and limitations.

## Roadmap

| Stage | Scope |
| :--- | :--- |
| **0.1 · Foundation preview** | Local scheduler, worker, relay, dashboard, file staging, MCP adapter, diagnostics |
| **0.2 · Hardware validation** | Test actual Windows LAN, driver telemetry, real node performance, service management and packaging |
| **0.3 · Bench lab** | Catalyst experiments, Zero kernels, BioCompute and independent Sinclair training jobs |
| **0.5 · Advanced scheduling** | Capability-aware queues, resumable persistent downloads, stronger workload isolation |
| **1.0 · Gaming research** | Measure asynchronous offload in supported instrumented applications |

The initial runtime uses dependency-free Python and a browser-based dashboard to lower installation friction. The proposed Rust/Tauri native executable is a longer-term option, not an implemented component.

## Related projects

[BioCompute-RDNA](https://github.com/SSTGxf/BioCompute-RDNA) · [BioLLM](https://github.com/SSTGxf/BioLLM) · [Catalyst](https://github.com/SSTGxf/Catalyst) · [Ferrox GTX 570](https://github.com/SSTGxf/GTX-570-Driver)

---

<p align="center"><sub>TRINITY NETWORK · Real measurements. Reproducible experiments. Hardware that still has work to do.</sub></p>
