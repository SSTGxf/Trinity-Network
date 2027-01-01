"""Division III Trinity Nexus core.

Synthetic, offline, single process prototype. No sockets are opened here.
No custom cryptography is implemented. Hashing uses hashlib from the Python
standard library and secret generation uses the secrets module. A real
deployment must terminate transport security with an established TLS library,
for example Python ssl backed by OpenSSL, or an equivalent maintained stack,
with certificate verification enabled. See DESIGN.md.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import struct
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Iterable, Optional


class TrinityError(Exception):
    pass


class IdempotencyConflict(TrinityError):
    pass


class StaleFencingToken(TrinityError):
    pass


class RevokedNode(TrinityError):
    pass


class PairingError(TrinityError):
    pass


class ArtifactError(TrinityError):
    pass


class TransportError(TrinityError):
    pass


# ---------------------------------------------------------------- capability

@dataclass(frozen=True)
class Capability:
    gpu_arch: frozenset = frozenset()
    vram_mb: int = 0
    features: frozenset = frozenset()
    os_name: str = ""
    cpu_cores: int = 0
    ram_mb: int = 0


@dataclass(frozen=True)
class Requirement:
    gpu_arch_any: frozenset = frozenset()   # empty means any arch
    min_vram_mb: int = 0
    features_all: frozenset = frozenset()
    os_name: str = ""                        # empty means any OS
    min_cpu_cores: int = 0
    min_ram_mb: int = 0


def capability_matches(cap: Capability, req: Requirement) -> bool:
    if req.gpu_arch_any and not (cap.gpu_arch & req.gpu_arch_any):
        return False
    if cap.vram_mb < req.min_vram_mb:
        return False
    if not req.features_all.issubset(cap.features):
        return False
    if req.os_name and cap.os_name != req.os_name:
        return False
    if cap.cpu_cores < req.min_cpu_cores:
        return False
    if cap.ram_mb < req.min_ram_mb:
        return False
    return True


def capability_surplus(cap: Capability, req: Requirement) -> float:
    """Lower is a tighter fit, so big nodes stay free for big jobs."""
    score = 0.0
    if req.min_vram_mb:
        score += (cap.vram_mb - req.min_vram_mb) / max(req.min_vram_mb, 1)
    if req.min_ram_mb:
        score += (cap.ram_mb - req.min_ram_mb) / max(req.min_ram_mb, 1)
    score += 0.05 * max(0, cap.cpu_cores - req.min_cpu_cores)
    score += 0.02 * len(cap.features - req.features_all)
    return score


# ---------------------------------------------------------------- route quality

@dataclass
class RouteStats:
    route_id: str
    ewma_rtt_ms: Optional[float] = None
    ewma_loss: float = 0.0
    ewma_throughput_mbps: Optional[float] = None
    samples: int = 0
    last_seen: float = 0.0

    def quality(self) -> float:
        """Score in the range 0 to 1. Higher is better."""
        if self.samples == 0 or self.ewma_rtt_ms is None:
            return 0.5  # unknown routes get a neutral prior
        rtt_term = 1.0 / (1.0 + self.ewma_rtt_ms / 50.0)
        loss_term = 1.0 - min(max(self.ewma_loss, 0.0), 1.0)
        if self.ewma_throughput_mbps is None:
            tp_term = 0.5
        else:
            tp_term = min(1.0, self.ewma_throughput_mbps / 1000.0)
        return 0.45 * rtt_term + 0.35 * loss_term + 0.20 * tp_term


class RouteQuality:
    """EWMA route scoring with a pinned route and threshold failover."""

    def __init__(self, alpha: float = 0.3, failover_threshold: float = 0.35,
                 clock: Callable[[], float] = time.monotonic):
        if not 0.0 < alpha <= 1.0:
            raise ValueError("alpha must be in (0, 1]")
        self.alpha = alpha
        self.failover_threshold = failover_threshold
        self.clock = clock
        self.routes: dict[str, RouteStats] = {}
        self.pinned: Optional[str] = None
        self.events: list[tuple] = []

    def pin(self, route_id: str) -> None:
        self.pinned = route_id
        self.routes.setdefault(route_id, RouteStats(route_id))

    def record(self, route_id: str, rtt_ms: float, loss: float = 0.0,
               throughput_mbps: Optional[float] = None) -> RouteStats:
        if rtt_ms < 0 or not 0.0 <= loss <= 1.0:
            raise ValueError("rtt_ms must be >= 0 and loss in [0, 1]")
        st = self.routes.setdefault(route_id, RouteStats(route_id))
        a = self.alpha
        st.ewma_rtt_ms = rtt_ms if st.ewma_rtt_ms is None else (
            (1 - a) * st.ewma_rtt_ms + a * rtt_ms)
        st.ewma_loss = loss if st.samples == 0 else (1 - a) * st.ewma_loss + a * loss
        if throughput_mbps is not None:
            st.ewma_throughput_mbps = throughput_mbps if (
                st.ewma_throughput_mbps is None) else (
                (1 - a) * st.ewma_throughput_mbps + a * throughput_mbps)
        st.samples += 1
        st.last_seen = self.clock()
        return st

    def quality(self, route_id: str) -> float:
        st = self.routes.get(route_id)
        return 0.5 if st is None else st.quality()

    def select(self, candidates: Iterable[str]) -> Optional[str]:
        cands = list(candidates)
        if not cands:
            return None
        if self.pinned in cands:
            q = self.quality(self.pinned)
            best_other = max((self.quality(c) for c in cands if c != self.pinned),
                             default=None)
            if q >= self.failover_threshold:
                return self.pinned
            if best_other is not None and best_other > q:
                chosen = max((c for c in cands if c != self.pinned),
                             key=self.quality)
                self.events.append(("failover", self.pinned, chosen, self.clock()))
                return chosen
            return self.pinned
        return max(cands, key=self.quality)


# ---------------------------------------------------------------- pairing

@dataclass
class _PairingCode:
    node_id: str
    code_hash: str
    expires_at: float
    attempts_left: int


@dataclass
class _DeviceToken:
    node_id: str
    token_hash: str
    revoked: bool = False


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class PairingManager:
    """Short lived pairing codes, hashed device tokens, and revocation.

    Tokens are generated with the secrets module and only their SHA-256 hash
    is stored. This is bookkeeping, not a transport security layer. The code
    and token must only ever travel inside an established TLS session.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 code_ttl_s: float = 300.0, max_attempts: int = 5):
        self.clock = clock
        self.code_ttl_s = code_ttl_s
        self.max_attempts = max_attempts
        self._codes: dict[str, _PairingCode] = {}
        self._tokens: dict[str, _DeviceToken] = {}   # token_hash -> record
        self.revoked_nodes: set[str] = set()
        self.revocation_epoch = 0

    def issue_code(self, node_id: str) -> str:
        if node_id in self.revoked_nodes:
            raise RevokedNode(node_id)
        code = "%06d" % secrets.randbelow(1_000_000)
        self._codes[node_id] = _PairingCode(
            node_id, _hash_secret(code), self.clock() + self.code_ttl_s,
            self.max_attempts)
        return code

    def redeem_code(self, node_id: str, code: str) -> str:
        """Return a fresh device token. The raw token is shown once."""
        if node_id in self.revoked_nodes:
            raise RevokedNode(node_id)
        rec = self._codes.get(node_id)
        if rec is None:
            raise PairingError("no pairing code pending")
        if self.clock() > rec.expires_at:
            del self._codes[node_id]
            raise PairingError("pairing code expired")
        if rec.attempts_left <= 0:
            del self._codes[node_id]
            raise PairingError("pairing attempts exhausted")
        if not hmac.compare_digest(_hash_secret(code), rec.code_hash):
            rec.attempts_left -= 1
            if rec.attempts_left <= 0:
                del self._codes[node_id]
            raise PairingError("pairing code mismatch")
        del self._codes[node_id]  # single use
        token = secrets.token_urlsafe(32)
        self._tokens[_hash_secret(token)] = _DeviceToken(node_id, _hash_secret(token))
        return token

    def verify_token(self, node_id: str, token: str) -> bool:
        if node_id in self.revoked_nodes:
            return False
        rec = self._tokens.get(_hash_secret(token))
        return bool(rec and rec.node_id == node_id and not rec.revoked)

    def revoke_token(self, token: str) -> bool:
        rec = self._tokens.get(_hash_secret(token))
        if rec is None or rec.revoked:
            return False
        rec.revoked = True
        self.revocation_epoch += 1
        return True

    def revoke_node(self, node_id: str) -> None:
        """Revoke every token for a node and block future pairing."""
        if node_id in self.revoked_nodes:
            return
        self.revoked_nodes.add(node_id)
        self._codes.pop(node_id, None)
        for rec in self._tokens.values():
            if rec.node_id == node_id:
                rec.revoked = True
        self.revocation_epoch += 1

    def unrevoke_node(self, node_id: str) -> None:
        """Clear the block. Old tokens stay revoked, the node must re-pair."""
        self.revoked_nodes.discard(node_id)

    def is_revoked(self, node_id: str) -> bool:
        return node_id in self.revoked_nodes


# ---------------------------------------------------------------- jobs, leases

class JobState(Enum):
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    SUCCEEDED = "succeeded"
    FAILED = "failed"

    @property
    def terminal(self) -> bool:
        return self in (JobState.CANCELLED, JobState.SUCCEEDED, JobState.FAILED)


@dataclass
class Job:
    job_id: str
    idempotency_key: str
    fingerprint: str
    requirement: Requirement
    priority: int = 0
    state: JobState = JobState.QUEUED
    attempts: int = 0
    result: Optional[bytes] = None
    error: Optional[str] = None
    created_at: float = 0.0


@dataclass
class Lease:
    job_id: str
    node_id: str
    fencing_token: int
    expires_at: float
    route_id: Optional[str] = None


@dataclass
class Node:
    node_id: str
    capability: Capability
    paired: bool = False
    last_heartbeat: float = 0.0
    online: bool = False
    routes: tuple = ()
    active_leases: int = 0


class TrinityNexus:
    """Scheduler plus leases, heartbeat, cancellation, idempotent submit.

    Single process and in memory. The lock makes each operation atomic for
    threads in this process only. It is not a distributed consensus layer.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 lease_ttl_s: float = 30.0, heartbeat_timeout_s: float = 15.0):
        self.clock = clock
        self.lease_ttl_s = lease_ttl_s
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.pairing = PairingManager(clock=clock)
        self.routes = RouteQuality(clock=clock)
        self.nodes: dict[str, Node] = {}
        self.jobs: dict[str, Job] = {}
        self.leases: dict[str, Lease] = {}          # job_id -> lease
        self._by_idempotency: dict[str, str] = {}   # key -> job_id
        self._fence_counter = 0
        self._job_counter = 0
        self._lock = threading.RLock()
        self.events: list[tuple] = []

    # ---- nodes and heartbeat ----

    def register_node(self, node_id: str, capability: Capability,
                      routes: Iterable[str] = ()) -> Node:
        with self._lock:
            node = Node(node_id, capability, routes=tuple(routes))
            self.nodes[node_id] = node
            return node

    def pair_node(self, node_id: str, code: str) -> str:
        with self._lock:
            token = self.pairing.redeem_code(node_id, code)
            node = self.nodes[node_id]
            node.paired = True
            node.last_heartbeat = self.clock()
            node.online = True
            return token

    def heartbeat(self, node_id: str, token: str) -> bool:
        with self._lock:
            node = self.nodes.get(node_id)
            if node is None or not node.paired:
                return False
            if not self.pairing.verify_token(node_id, token):
                return False
            node.last_heartbeat = self.clock()
            node.online = True
            return True

    def _node_alive(self, node: Node, now: float) -> bool:
        return (node.paired and node.online
                and not self.pairing.is_revoked(node.node_id)
                and now - node.last_heartbeat <= self.heartbeat_timeout_s)

    def revoke_node(self, node_id: str) -> None:
        """Revoke pairing and reclaim every lease the node holds."""
        with self._lock:
            self.pairing.revoke_node(node_id)
            node = self.nodes.get(node_id)
            if node is not None:
                node.paired = False
                node.online = False
            self._reclaim_leases_for(node_id, reason="revoked")
            self.events.append(("revoked", node_id, self.clock()))

    # ---- idempotent jobs ----

    @staticmethod
    def fingerprint(payload: bytes, requirement: Requirement, priority: int) -> str:
        h = hashlib.sha256()
        h.update(payload)
        h.update(repr((sorted(requirement.gpu_arch_any), requirement.min_vram_mb,
                       sorted(requirement.features_all), requirement.os_name,
                       requirement.min_cpu_cores, requirement.min_ram_mb,
                       priority)).encode("utf-8"))
        return h.hexdigest()

    def submit(self, idempotency_key: str, payload: bytes,
               requirement: Requirement = Requirement(),
               priority: int = 0) -> tuple[Job, bool]:
        """Return (job, created). Same key and same work returns the old job."""
        fp = self.fingerprint(payload, requirement, priority)
        with self._lock:
            existing_id = self._by_idempotency.get(idempotency_key)
            if existing_id is not None:
                job = self.jobs[existing_id]
                if job.fingerprint != fp:
                    raise IdempotencyConflict(idempotency_key)
                return job, False
            self._job_counter += 1
            job = Job(job_id="job-%d" % self._job_counter,
                      idempotency_key=idempotency_key, fingerprint=fp,
                      requirement=requirement, priority=priority,
                      created_at=self.clock())
            self.jobs[job.job_id] = job
            self._by_idempotency[idempotency_key] = job.job_id
            return job, True

    # ---- scheduling and leases ----

    def _score_node(self, node: Node, job: Job) -> float:
        route_q = max((self.routes.quality(r) for r in node.routes),
                      default=0.5)
        return (capability_surplus(node.capability, job.requirement)
                + 2.0 * node.active_leases
                - 1.5 * route_q)

    def schedule_next(self) -> Optional[Lease]:
        """Lease the highest priority queued job to the best matching node."""
        with self._lock:
            now = self.clock()
            queued = [j for j in self.jobs.values()
                      if j.state is JobState.QUEUED]
            queued.sort(key=lambda j: (-j.priority, j.created_at, j.job_id))
            for job in queued:
                candidates = [n for n in self.nodes.values()
                              if self._node_alive(n, now)
                              and capability_matches(n.capability,
                                                     job.requirement)]
                if not candidates:
                    continue
                node = min(candidates, key=lambda n: self._score_node(n, job))
                return self._grant_lease(job, node, now)
            return None

    def _grant_lease(self, job: Job, node: Node, now: float) -> Lease:
        self._fence_counter += 1
        route_id = self.routes.select(node.routes) if node.routes else None
        lease = Lease(job.job_id, node.node_id, self._fence_counter,
                      now + self.lease_ttl_s, route_id)
        self.leases[job.job_id] = lease
        node.active_leases += 1
        job.state = JobState.LEASED
        job.attempts += 1
        self.events.append(("leased", job.job_id, node.node_id,
                            lease.fencing_token, now))
        return lease

    def _check_lease(self, job_id: str, node_id: str,
                     fencing_token: int) -> tuple[Job, Lease]:
        job = self.jobs.get(job_id)
        lease = self.leases.get(job_id)
        if job is None or lease is None:
            raise StaleFencingToken(job_id)
        if lease.node_id != node_id or lease.fencing_token != fencing_token:
            raise StaleFencingToken(job_id)
        if self.clock() > lease.expires_at:
            raise StaleFencingToken(job_id)
        if self.pairing.is_revoked(node_id):
            raise RevokedNode(node_id)
        return job, lease

    def renew_lease(self, job_id: str, node_id: str, fencing_token: int) -> Lease:
        with self._lock:
            _, lease = self._check_lease(job_id, node_id, fencing_token)
            lease.expires_at = self.clock() + self.lease_ttl_s
            return lease

    def start(self, job_id: str, node_id: str, fencing_token: int) -> Job:
        with self._lock:
            job, _ = self._check_lease(job_id, node_id, fencing_token)
            if job.state is JobState.CANCEL_REQUESTED:
                return job  # worker should observe cancel, not start work
            if job.state is not JobState.LEASED:
                raise TrinityError("job not in leased state: %s" % job.state)
            job.state = JobState.RUNNING
            return job

    def _release_lease(self, job_id: str) -> None:
        lease = self.leases.pop(job_id, None)
        if lease is not None:
            node = self.nodes.get(lease.node_id)
            if node is not None and node.active_leases > 0:
                node.active_leases -= 1

    def complete(self, job_id: str, node_id: str, fencing_token: int,
                 result: bytes = b"") -> Job:
        with self._lock:
            job, _ = self._check_lease(job_id, node_id, fencing_token)
            if job.state is JobState.CANCEL_REQUESTED:
                job.state = JobState.CANCELLED
            else:
                job.state = JobState.SUCCEEDED
                job.result = result
            self._release_lease(job_id)
            return job

    def fail(self, job_id: str, node_id: str, fencing_token: int,
             error: str, retry: bool = True) -> Job:
        with self._lock:
            job, _ = self._check_lease(job_id, node_id, fencing_token)
            self._release_lease(job_id)
            job.error = error
            if job.state is JobState.CANCEL_REQUESTED:
                job.state = JobState.CANCELLED
            elif retry:
                job.state = JobState.QUEUED
            else:
                job.state = JobState.FAILED
            return job

    # ---- cancellation ----

    def cancel(self, job_id: str) -> Job:
        """Idempotent. Queued jobs cancel at once, leased jobs are asked."""
        with self._lock:
            job = self.jobs[job_id]
            if job.state.terminal or job.state is JobState.CANCEL_REQUESTED:
                return job
            if job.state is JobState.QUEUED:
                job.state = JobState.CANCELLED
            else:
                job.state = JobState.CANCEL_REQUESTED
            self.events.append(("cancel", job_id, job.state.value,
                                self.clock()))
            return job

    def ack_cancel(self, job_id: str, node_id: str, fencing_token: int) -> Job:
        with self._lock:
            job, _ = self._check_lease(job_id, node_id, fencing_token)
            job.state = JobState.CANCELLED
            self._release_lease(job_id)
            return job

    def cancel_requested(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        return bool(job and job.state is JobState.CANCEL_REQUESTED)

    # ---- expiry sweep ----

    def _reclaim_leases_for(self, node_id: str, reason: str) -> list[str]:
        reclaimed = []
        for job_id, lease in list(self.leases.items()):
            if lease.node_id != node_id:
                continue
            job = self.jobs[job_id]
            self._release_lease(job_id)
            job.state = (JobState.CANCELLED
                         if job.state is JobState.CANCEL_REQUESTED
                         else JobState.QUEUED)
            reclaimed.append(job_id)
            self.events.append(("reclaimed", job_id, node_id, reason,
                                self.clock()))
        return reclaimed

    def sweep(self) -> dict:
        """Expire stale heartbeats and leases. Returns what changed."""
        with self._lock:
            now = self.clock()
            stale_nodes = []
            for node in self.nodes.values():
                if node.online and now - node.last_heartbeat > self.heartbeat_timeout_s:
                    node.online = False
                    stale_nodes.append(node.node_id)
                    self._reclaim_leases_for(node.node_id, "heartbeat_timeout")
            expired = []
            for job_id, lease in list(self.leases.items()):
                if now > lease.expires_at:
                    job = self.jobs[job_id]
                    self._release_lease(job_id)
                    job.state = (JobState.CANCELLED
                                 if job.state is JobState.CANCEL_REQUESTED
                                 else JobState.QUEUED)
                    expired.append(job_id)
                    self.events.append(("lease_expired", job_id, now))
            return {"stale_nodes": stale_nodes, "expired_leases": expired}


# ---------------------------------------------------------------- artifacts

@dataclass(frozen=True)
class ArtifactManifest:
    chunk_size: int
    total_size: int
    chunk_hashes: tuple   # hex SHA-256 per chunk, in order
    root_hash: str        # SHA-256 over the concatenated chunk hash bytes

    @property
    def chunk_count(self) -> int:
        return len(self.chunk_hashes)


def _root_hash(chunk_hashes: Iterable[str]) -> str:
    h = hashlib.sha256()
    for digest in chunk_hashes:
        h.update(bytes.fromhex(digest))
    return h.hexdigest()


def chunk_artifact(data: bytes, chunk_size: int = 65536) -> tuple[ArtifactManifest, list[bytes]]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    chunks = [data[i:i + chunk_size] for i in range(0, len(data), chunk_size)]
    if not chunks:
        chunks = [b""]  # empty artifact still has one verifiable chunk
    hashes = tuple(hashlib.sha256(c).hexdigest() for c in chunks)
    manifest = ArtifactManifest(chunk_size, len(data), hashes, _root_hash(hashes))
    return manifest, chunks


def verify_manifest(manifest: ArtifactManifest) -> bool:
    return hmac.compare_digest(_root_hash(manifest.chunk_hashes),
                               manifest.root_hash)


def verify_chunk(manifest: ArtifactManifest, index: int, chunk: bytes) -> bool:
    if not 0 <= index < manifest.chunk_count:
        return False
    return hmac.compare_digest(hashlib.sha256(chunk).hexdigest(),
                               manifest.chunk_hashes[index])


def missing_chunks(manifest: ArtifactManifest, have: Iterable[int]) -> list[int]:
    have_set = set(have)
    return [i for i in range(manifest.chunk_count) if i not in have_set]


def assemble_artifact(manifest: ArtifactManifest,
                      chunks: dict[int, bytes]) -> bytes:
    if not verify_manifest(manifest):
        raise ArtifactError("manifest root hash mismatch")
    missing = missing_chunks(manifest, chunks.keys())
    if missing:
        raise ArtifactError("missing chunks: %r" % (missing,))
    for index in range(manifest.chunk_count):
        if not verify_chunk(manifest, index, chunks[index]):
            raise ArtifactError("chunk %d hash mismatch" % index)
    data = b"".join(chunks[i] for i in range(manifest.chunk_count))
    if len(data) != manifest.total_size:
        raise ArtifactError("assembled size mismatch")
    return data


# ---------------------------------------------------------------- transport

_FRAME = struct.Struct(">II")   # sequence, payload length
_TRAILER_LEN = 32               # SHA-256 of header plus payload
MAX_PAYLOAD = 16 * 1024 * 1024


@dataclass(frozen=True)
class Frame:
    seq: int
    payload: bytes


def encode_frame(frame: Frame) -> bytes:
    if len(frame.payload) > MAX_PAYLOAD:
        raise TransportError("payload too large")
    header = _FRAME.pack(frame.seq, len(frame.payload))
    trailer = hashlib.sha256(header + frame.payload).digest()
    return header + frame.payload + trailer


def decode_frame(wire: bytes) -> Frame:
    if len(wire) < _FRAME.size + _TRAILER_LEN:
        raise TransportError("frame too short")
    seq, length = _FRAME.unpack(wire[:_FRAME.size])
    if length > MAX_PAYLOAD:
        raise TransportError("payload too large")
    expected = _FRAME.size + length + _TRAILER_LEN
    if len(wire) != expected:
        raise TransportError("frame length mismatch")
    payload = wire[_FRAME.size:_FRAME.size + length]
    trailer = wire[_FRAME.size + length:]
    digest = hashlib.sha256(wire[:_FRAME.size] + payload).digest()
    if not hmac.compare_digest(digest, trailer):
        raise TransportError("frame hash mismatch")
    return Frame(seq, payload)


class OrderedReceiver:
    """In order delivery with duplicate suppression and gap buffering.

    This models the receive side of a reliable channel in memory. It does
    not open a socket and makes no claim about any real network path.
    """

    def __init__(self, first_seq: int = 0):
        self.next_seq = first_seq
        self._buffer: dict[int, bytes] = {}
        self.duplicates = 0

    def offer(self, frame: Frame) -> list[bytes]:
        if frame.seq < self.next_seq or frame.seq in self._buffer:
            self.duplicates += 1
            return []
        self._buffer[frame.seq] = frame.payload
        delivered = []
        while self.next_seq in self._buffer:
            delivered.append(self._buffer.pop(self.next_seq))
            self.next_seq += 1
        return delivered

    @property
    def pending_gaps(self) -> list[int]:
        if not self._buffer:
            return []
        return [s for s in range(self.next_seq, max(self._buffer))
                if s not in self._buffer]
