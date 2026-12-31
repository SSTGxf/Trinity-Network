# Changelog

## 0.3.0 — Nexus offline core (genesis-2027)

Added on top of the 0.2.1 baseline. No wire-protocol change: the
pinned-TLS host/worker transport, dashboard and job profiles are
unchanged, and nothing in this release contacts a device by itself.

- `trinity/nexus.py`: transport-free core, standard library only.
  - `PairingRegistry`: single-use expiring `TRN3` pairing codes with
    attempt limits, hashed device credentials, scopes, credential
    rotation and immediate revocation. Snapshots contain hashes only;
    pending codes do not survive a restart.
  - `SecureChannel` interface with `InMemorySecureChannel` reference
    implementation: ChaCha20 + HMAC-SHA256 encrypt-then-MAC, HKDF key
    separation per direction, replay and reflection rejection.
    `LoopbackTransport` delivers envelopes in-process for tests.
  - `Scheduler`: capability-aware placement (CPU/RAM/GPU VRAM/vendor/OS/
    approved profiles), priorities, per-device concurrency, idempotency
    keys, cancellation in every state, and stale-device / revocation /
    restart recovery that requeues only idempotent jobs with attempts
    left and marks the rest `lost`.
- `tests/test_nexus.py`: offline tests for all of the above, including
  RFC 8439 ChaCha20 and RFC 5869 HKDF test vectors.
- `docs/NEXUS.md`: design, security scope and validation notes.
- Version bumped to 0.3.0 in `pyproject.toml` and `trinity/__init__.py`.

Not included, deliberately: any new network listener, remote execution
path, or change to which devices may run which profiles. Physical-device
validation remains a hands-on step, as with 0.2.1.

## 0.2.1

Private LAN observations, multi-GPU reporting and pinned route failover.
See `docs/VALIDATION.md` for the validation record of the 0.1–0.2.1 line.
