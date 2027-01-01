# Division III Trinity Nexus design notes

## TLS note, established libraries only

This prototype implements no cryptography of its own and must never grow
any. Hashing uses hashlib, secret generation uses secrets, and comparisons
of secrets use hmac.compare_digest. Those are standard library primitives,
used as bookkeeping, not as a transport security layer.

A real deployment must run every pairing code, device token, heartbeat,
lease and artifact chunk inside a session provided by an established TLS
library, for example Python ssl backed by OpenSSL, or an equivalent
maintained stack in the host language. Requirements for that layer:

- TLS 1.3 where both ends support it, with certificate verification on.
- A pinned private CA or pinned node certificates for paired nodes, so a
  node identity is bound to its certificate, not only to a bearer token.
- No plaintext fallback, no custom cipher suites, no hand rolled handshake,
  no custom key exchange, no custom record encryption.
- Pairing codes and tokens are secrets in transit and at rest. Only token
  hashes are stored here, and raw tokens are returned exactly once.

The frame trailer hash in the transport module is an integrity check for
synthetic corruption tests. It is not authentication and not a substitute
for TLS. Anyone can recompute it.

## Trust and state model

- Single process, in memory, one lock. Atomicity holds for threads in this
  process only. There is no consensus, no persistence and no recovery after
  a restart. Jobs, leases, pairing state and revocations are lost on exit.
- Fencing tokens are monotonic inside one process lifetime. A restart must
  either persist the counter or start a new epoch, or an old worker could
  collide with a new token.
- Revocation takes effect at the next heartbeat, lease operation or sweep
  in this process. Propagating revocation to other processes is future
  work and is not claimed here.
- Capability data is self reported by nodes. Nothing here verifies that a
  node really has the GPU, VRAM or features it claims.
- Route quality is computed from samples fed in by the caller. Nothing here
  measures a real path, and no claim is made about any real network.

## Classification

Synthetic offline prototype for Genesis 2027 Division III. Suitable for
validating scheduler, lease, cancellation, idempotency, pairing, revocation
and artifact logic against a fake clock. Not suitable for production, not
deployed, not exposed on any network, and not validated on real hardware.

## Blockers before any real deployment

1. Real transport. An established TLS stack with certificate based node
   identity, plus a decision on the wire protocol and versioning.
2. Persistence. Durable job, lease, pairing and revocation state with a
   recovery story, including the fencing counter.
3. Multi process coordination. One scheduler authority or a consensus
   backed lease store. The in process lock does not scale past one host.
4. Capability attestation. A way to check claimed GPU and VRAM against
   reality before trusting a match.
5. Artifact storage. A content addressed store for chunks with retention
   and garbage collection. Only hashing and assembly exist here.
6. Worker runtime. A real executor that observes cancel requested, renews
   leases, and reports results. Only the control plane states exist here.
7. Hardware validation. No run on the RX 5700 XT or the GTX 570 has
   happened, and none is claimed. One test at a time, on Seth say so.
8. Security review. Pairing code entropy, rate limiting across processes,
   token rotation, and audit logging all need a dedicated pass.
