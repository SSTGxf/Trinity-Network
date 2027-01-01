# Genesis Phase II Division III Trinity

Loopback simulated integration of the Phase I Trinity nexus into the
existing Trinity-Network host/worker architecture, with durable state
and pinned TLS. No GitHub writes, no physical distributed workload, no
networking changes: the host refuses non-loopback binds, there is no
plaintext listener, and the worker executes synthetic ops only
(sha256, echo, bounded sleep observing cancel). It spawns no processes
and touches no real hardware.

## Layout

- `phase1/` Phase I exact vendored copy plus `MANIFEST.json` SHA256s.
  The original at `D:\SSTGxf\genesis-overhaul\div3` is unmodified.
- `hostworker/` Trinity-Network `trinity/` package exact vendored copy
  plus manifest. Its pinned-TLS `Client` is reused unchanged.
- `div3/loader.py` loads Phase I core by file path (both trees name
  their package `trinity`) and imports the host/worker package.
- `div3/durable.py` `DurableNexus`: Phase I logic plus SQLite
  persistence (WAL, synchronous=FULL, one transaction per mutation).
  Jobs, payloads, leases, pairing hashes, revocations, route stats,
  artifact chunks, and the fencing counter all survive restart.
  Recovery: nodes offline until heartbeat, previous-process leases not
  honoured (leased/running requeue, cancel-requested cancels),
  at-least-once execution.
- `div3/certs.py` OpenSSL CLI certificate generation, TLS 1.3 minimum
  server context. Exact blocker raised if no OpenSSL CLI exists; no
  plaintext fallback.
- `div3/host.py` loopback-only TLS host: pair issue/redeem, heartbeat
  with cancel list, capability-matched lease claim, renew, start,
  complete, fail, ack-cancel, idempotent submit, cancel, sweep,
  route sample/pin/select, artifact begin/chunk/missing/read, revoke.
- `div3/worker.py` simulated pull worker reusing the host/worker
  pinned Client; artifact download fetches only missing chunks and
  verifies chunk and root hashes.
- `div3/demo.py` end-to-end loopback demo with durable restart check.
- `tests/test_phase2.py` Phase II tests. `INVENTORY.md` classification
  and gap analysis. `run_pc.ps1` serialized PC compile and test.

## Run

    python -m unittest discover -s tests -v
    python -m div3.demo
    cd phase1 && python -m unittest discover -s tests

## Honest status

Prototype, simulated, single host process owning one SQLite file. Not
multi-host consensus, capability is self-reported not attested, TLS
identity is a pinned self-signed certificate (pin checked before any
credential is sent, per the existing architecture), not a CA chain.
Physical nodes, LAN, relay, MCP, dashboard, and real profiles from
Trinity-Network were inventoried, not run in this phase.
