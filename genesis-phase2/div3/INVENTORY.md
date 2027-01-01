# Division III Trinity inventory and classification

Date: 2026-12-31. No GitHub writes. No physical distributed workload, no
networking changes. Loopback simulated only.

## Trees inventoried

| Tree | Files | Classification |
|---|---|---|
| PC `D:\SSTGxf\genesis-overhaul\div3` = VM `~/workspace/genesis-overhaul/div3` | 5 source, hashes equal both sides | **Phase I, preserved unmodified.** In-memory nexus: capability matching, scheduler, leases with fencing, heartbeat sweep, cancellation, idempotent jobs, artifact chunk hashes, frame transport, pairing/revocation, EWMA route quality. No sockets, no persistence. 35 tests. |
| VM `~/workspace/genesis2027/Trinity-Network` @ `72cb83bd` | `trinity/` 14 py + web 3, tests 3 (23 tests) | **Existing host/worker architecture, vendored unmodified** into `hostworker/` with SHA256 manifest. Pull workers, SQLite Store, pinned-TLS Client, pairing invites, artifact sequential chunks, route choose-first-available, profiles. |
| VM `genesis2027/nexus-stage/trinity/nexus.py` = `nexus-test/...` (identical SHA256 `35a3589c...`) | 989 lines | **Rejected, not integrated.** Contains hand-rolled ChaCha20/HKDF (`chacha20_xor`, `hkdf`). Phase I DESIGN and this phase both require reviewed libraries only for transport security. |
| PC `D:\SSTGxf\genesis-phase2\div3` | did not exist before this phase | Created by this phase. Other divisions (div1/4/5/7) untouched. |

## Gap analysis: host/worker baseline vs Phase I

| Capability | Host/worker baseline | Phase I | Phase II integration |
|---|---|---|---|
| Pairing | Single-use invites, in-memory (lost on restart), TLS pin in invite, hashed paired tokens, static tokens plaintext in config | 6-digit codes, attempt limit, hashed tokens, revocation epoch | Phase I pairing made durable: code hash/expiry/attempts, token hashes, revocation and epoch persist in SQLite; redeem only inside pinned TLS on loopback |
| Leases | Claim sets running; finish checks node only; no fencing, no renewal | Time-bounded renewable leases, monotonic fencing token, stale worker rejected | Phase I leases over HTTP claim/renew/start/complete/fail; fencing counter persisted, never reused across restart |
| Routing | `network.choose` first reachable of host/fallback; passive LAN snapshot | EWMA RTT/loss/throughput, pinned route, threshold failover events | Route samples, pin and select endpoints; stats and failover events durable; lease carries selected route |
| Artifact transfer | Sequential offset chunks, whole-file SHA-256 at finish, no resume map | Per-chunk SHA-256, root hash, missing-chunk resume, corrupt rejection | Chunk-hash manifest begin/chunk/missing/read; chunks durable in SQLite; worker fetches only missing, verifies each chunk and the assembled root |
| Durable jobs | SQLite jobs, but node pinned at submit, no idempotency, running becomes lost on restart | Idempotent submit, priority scheduler, but in-memory only | Durable idempotent jobs with payload and artifact ref; recovery requeues leased/running, cancel-requested finishes cancelled; at-least-once stated |
| Heartbeat | Authenticated beat, stale 35 s, running job of stale node becomes lost | Beat with device token, sweep reclaims leases and requeues | Phase I heartbeat/sweep over TLS; heartbeat returns cancel-requested job ids; stale sweep requeues |
| Cancellation | Cancel flag, worker polls via heartbeat, finish coerces to cancelled; no ack state | Idempotent cancel, cancel-requested state, worker ack, never requeues | Full Phase I state machine over HTTP including ack-cancel |
| Capability | Profile name list + self-reported inventory; submit requires named node online with profile | GPU arch/VRAM/features/OS/CPU/RAM matching, tighter-fit surplus | Capability registered at pairing and refreshed on heartbeat; claim granted only to best alive matching node. Still self-reported, not attested |
| TLS | `ssl` server min TLS 1.2; client CERT_NONE + SHA-256 pin checked before credentials; cert via OpenSSL CLI | Design requirement only, no transport | Server min TLS 1.3, negotiated TLSv1.3 verified; client reuses host/worker pinned Client unchanged; cert via OpenSSL CLI (PATH or Git for Windows) |
| Persistence | SQLite WAL Store | None, listed as blocker | SQLite WAL, synchronous=FULL, one transaction per mutation, schema version checked |

## Reviewed libraries used

- Python `ssl` backed by OpenSSL (VM 3.0.13, PC 3.0.16): all transport security.
- OpenSSL CLI (VM `/usr/bin/openssl` 3.0.13; PC Git for Windows `openssl.exe`, not on PATH): certificate generation only.
- Python `sqlite3` (VM 3.45.1, PC 3.49.1): persistence.
- `hashlib`, `hmac`, `secrets`: hashing, constant-time compare, token/code generation, as in Phase I.
- No `cryptography` or `pyOpenSSL` package is installed on VM or PC; none was needed and none was installed. No hand-rolled crypto anywhere in Phase II.
