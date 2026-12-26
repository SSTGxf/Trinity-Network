# Trinity Network v0.1.0 — validation record

**Date:** 2026-12-26  
**Environment:** isolated Linux development workspace; Python 3.12 and Node 24. No access to the three physical PCs was used.

## Verified locally

| Check | Result |
| --- | --- |
| Python unit and integration suite | **15/15 passed** |
| JavaScript state/render-function tests | **3/3 passed** |
| Python compilation and JavaScript syntax | Passed |
| Separate host and worker authentication; unauthorized request rejection | Passed |
| Three independent worker subprocesses through direct TLS and a TCP relay | Passed |
| Concurrent CPU benchmark jobs on three logical nodes | Passed |
| One-command Python demo launcher; initial run and restart; three benchmark jobs per run | Passed |
| Coordinator restart invalidates prior heartbeat status | Passed |
| TLS pin mismatch rejected before credentials are transmitted | Passed |
| Multi-chunk artifact upload/download and SHA-256 verification | Passed |
| Wrong checksum rejected; different node cannot read another node's job artifact | Passed |
| Job cancellation, worker restart recovery, stale node expiry | Passed |
| MCP initialize/list/call dispatch; staging policy | Passed with an in-process MCP test client |
| Dashboard asset serving, DNS-rebinding Host check, escaped output | Passed |

Reproduce: `python -m unittest discover -s tests -v` and `node --test tests/ui.test.js`.

## Still requires validation

- Dashboard visual rendering and interactive browser QA. A browser smoke-test attempt was blocked because the isolated environment did not contain a working Chromium binary. No screenshot or visual certification is claimed.
- Windows batch launcher execution on a physical Windows machine; the launch self-check passed on Linux and is configured for Windows CI, not counted as a passed Windows run here.
- Real Ryzen, laptop and GTX 570 desktop registration and relay reachability.
- Actual physical link speed, GPU clocks, VRAM, temperatures and load reporting on all three devices.
- External Claude/Codex client configuration and interoperability; no live connection was made.
- Windows installer/EXE, background service management and hardened access control beyond the preview.
- GPU acceleration, distributed training and game performance (not implemented in this version).

The logical nodes in the integration run executed on the same machine. Their jobs measure test-environment throughput, not the user's hardware.

## v0.2 pairing preview — offline validation

- Python suite: **20/20 passed** on Linux, including 5 new TLS enrollment tests (single use, expiry/clear, wrong pin, authorization, persistence, revoke, TLS relay, dynamically paired worker benchmark and saved-identity reconnect).
- Dashboard JavaScript: **4/4 passed**, including per-monitor inventory and output escaping.
- Existing loopback demo: 3/3 workers and 3/3 CPU benchmarks passed.
- LAN pairing-mode configuration generation with self-signed certificate succeeded in a loopback test.
- Not verified here: Windows Tk GUI launch, actual PyInstaller executable build, sign-in startup, monitor enumeration on real Windows devices, physical routes/firewall, or external MCP clients. Windows CI builds and tests a standalone x64 agent and publishes a prerelease only after the Windows build succeeds.

## v0.2.1 Linux workspace

23 Python tests and 6 Node tests passed. The local demo completed three CPU jobs. Coverage includes filtered neighbor fixtures, duplicate MACs, discrete GPU attribution, direct path preference, simulated path failures, pinned TLS fallback enrollment and authenticated role sync. Physical Windows discovery, sensor readings, DHCP changes, actual bridge throughput and the packaged executable remain unverified.
