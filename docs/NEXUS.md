# Trinity Nexus v0.3 (offline core)

Nexus is the transport-free core added in v0.3 on top of the v0.2.1
baseline. It lives in `trinity/nexus.py`, uses only the standard library,
opens no sockets, and executes nothing. The existing pinned-TLS
host/worker path remains the wire transport; Nexus supplies the state
machines that path (or a future one) drives. Nothing here contacts a
device, and no job runs anywhere except through a worker executing a
locally approved profile, exactly as in v0.2.1.

## Pairing and revocation (`PairingRegistry`)

- `issue(device_id, label, capability, scopes, ttl)` returns a
  `TRN3.<device>.<secret>` code, shown once. Only its SHA-256 hash is
  kept. Codes expire (default 10 minutes), are single-use, and are
  invalidated after 5 wrong attempts or when a fresh code is issued for
  the same device.
- `redeem(code)` exchanges the code for a device credential. Only the
  credential hash is stored; snapshots (`to_dict` / `from_dict`) contain
  hashes only, and pending codes never survive a restart.
- Scopes (`heartbeat`, `claim`, `report`, `relay`, `operator`) bound what
  a paired device may ask for; `require_scope` enforces them.
- `rotate(device_id)` replaces a credential and kills the old one
  immediately. `revoke(device_id)` drops the credential hash, cancels any
  pending code, and blocks authentication at once. Re-pairing a revoked
  id needs a fresh operator-issued code; the old credential stays dead.

## Authenticated encrypted envelope (`SecureChannel`)

`SecureChannel` is the interface: `seal(plaintext, aad)` produces an
envelope dict, `open(envelope, aad)` verifies and decrypts it.
`InMemorySecureChannel` is the reference implementation:

- ChaCha20 encryption with HMAC-SHA256 encrypt-then-MAC, keys derived by
  HKDF-SHA256 and separated per direction, so an envelope cannot be
  reflected back to its sender.
- The tag covers session, sender, recipient, sequence number, nonce and
  caller-supplied additional data. It is verified before any plaintext
  is produced and before the sequence number is consumed, so a forgery
  cannot burn a sequence.
- Sequence numbers must strictly increase: replays and reordered old
  envelopes are rejected. Plaintext is capped at 256 KiB.
- ChaCha20 and HKDF are checked against the RFC 8439 and RFC 5869 test
  vectors in `tests/test_nexus.py`.

This envelope is for offline/message use and tests. The production wire
transport stays pinned TLS, which already provides confidentiality and
peer authentication; do not expose this envelope as a network protocol
without an independent cryptographic review. `LoopbackTransport` delivers
envelopes in-process for simulation and tests. It opens no sockets.

## Capability-aware scheduling (`Scheduler`)

- Devices register a self-reported `Capability` (CPU cores, RAM, GPU
  VRAM/vendor, OS, approved profiles). Capabilities guide placement
  only; they never grant authorization.
- `submit(profile, requirement, priority, idempotency_key, idempotent,
  max_attempts)` queues a job. A repeated idempotency key returns the
  original job instead of duplicating work.
- `schedule()` places queued jobs highest-priority first onto online,
  heartbeat-fresh devices that satisfy the requirement, preferring the
  least-loaded, tightest-fitting device, and respecting each device's
  concurrency limit. Unplaceable jobs stay queued.
- Cancellation: queued/assigned jobs cancel immediately. A running job
  is flagged and becomes `cancelled` when the worker acknowledges
  (`ack_cancel`) or reports completion/failure, whichever comes first.
  Only the assigned device may start, complete, fail or ack a job.
- Recovery: when a device goes stale, is revoked, or the coordinator
  restarts (`recover()` / `Scheduler.restore(snapshot())`), in-flight
  jobs are requeued only if they are idempotent with attempts left.
  Anything else becomes `lost` and must be resubmitted deliberately.
  Non-idempotent work is never silently replayed.

## Validation

```powershell
py -3 -m unittest discover -s tests -v
```

`tests/test_nexus.py` covers pairing expiry/single-use/attempt limits,
revocation and rotation, snapshot secrecy, envelope tamper/replay/
reflection/wrong-secret rejection, capability placement, priority and
capacity, cancellation in every state, stale-device and restart
recovery, and idempotency. All of it runs offline on one machine with an
injected clock. It does not validate physical devices, LAN reachability,
firewall rules or GPU telemetry; those remain hands-on checks as in
[VALIDATION.md](VALIDATION.md).
