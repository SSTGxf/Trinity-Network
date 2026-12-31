"""Trinity Nexus v0.3: offline pairing, secure-channel and scheduling core.

This module is deliberately transport-free. It performs no network I/O, opens
no sockets and executes no jobs. It provides the state machines that a
transport (the existing pinned-TLS host/worker path) can drive:

* ``PairingRegistry`` -- single-use, expiring pairing codes, hashed device
  credentials, scopes, rotation and immediate revocation.
* ``SecureChannel`` / ``InMemorySecureChannel`` -- an authenticated,
  encrypted message-envelope interface (ChaCha20 + HMAC-SHA256
  encrypt-then-MAC, HKDF key separation, replay rejection). This is a
  reference envelope for offline use and tests; the production wire
  transport remains pinned TLS, which already provides confidentiality and
  peer authentication. Do not expose this envelope as a network protocol
  without an independent cryptographic review.
* ``Scheduler`` -- capability-aware job placement with priorities,
  idempotency keys, cancellation and crash/stale-device recovery policy.

All clocks are injectable so behaviour is deterministic under test.
Only the Python standard library is used.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, FrozenSet, List, Optional, Protocol, Tuple

__all__ = [
    "NexusError",
    "Capability",
    "Requirement",
    "PairingRegistry",
    "SecureChannel",
    "InMemorySecureChannel",
    "LoopbackTransport",
    "Scheduler",
    "chacha20_xor",
    "hkdf",
]

MAX_PLAINTEXT = 256 * 1024
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PROFILE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SCOPES = frozenset({"heartbeat", "claim", "report", "relay", "operator"})


class NexusError(Exception):
    """Raised for every rejected Nexus operation."""


def _valid_id(value, what="identifier"):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise NexusError(f"Invalid {what}")
    return value


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _check_int(name, value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise NexusError(f"{name} must be an integer between {low} and {high}")
    return value


# --------------------------------------------------------------------------
# Capabilities and requirements
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Capability:
    """What a paired device says it can do. Self-reported, never trusted
    for authorization -- only for placement."""

    cpu_cores: int = 1
    ram_mb: int = 0
    gpu_vram_mb: int = 0
    gpu_vendor: str = ""
    os_name: str = ""
    profiles: FrozenSet[str] = frozenset()

    def __post_init__(self):
        _check_int("cpu_cores", self.cpu_cores, 1, 1024)
        _check_int("ram_mb", self.ram_mb, 0, 16 * 1024 * 1024)
        _check_int("gpu_vram_mb", self.gpu_vram_mb, 0, 1024 * 1024)
        for name in ("gpu_vendor", "os_name"):
            value = getattr(self, name)
            if not isinstance(value, str) or len(value) > 64:
                raise NexusError(f"Invalid {name}")
            object.__setattr__(self, name, value.strip().lower())
        profiles = frozenset(self.profiles)
        if len(profiles) > 64 or any(
            not isinstance(p, str) or not _PROFILE.fullmatch(p) for p in profiles
        ):
            raise NexusError("Invalid profile list")
        object.__setattr__(self, "profiles", profiles)

    def satisfies(self, req: "Requirement") -> bool:
        return (
            self.cpu_cores >= req.min_cpu_cores
            and self.ram_mb >= req.min_ram_mb
            and self.gpu_vram_mb >= req.min_gpu_vram_mb
            and (not req.gpu_vendor or self.gpu_vendor == req.gpu_vendor)
            and (not req.os_name or self.os_name == req.os_name)
            and (not req.profile or req.profile in self.profiles)
        )

    def surplus(self, req: "Requirement") -> int:
        """Best-fit score: smaller is a tighter fit."""
        return (
            (self.gpu_vram_mb - req.min_gpu_vram_mb) * 4
            + (self.ram_mb - req.min_ram_mb)
            + (self.cpu_cores - req.min_cpu_cores) * 1024
        )

    def to_dict(self):
        return {
            "cpu_cores": self.cpu_cores,
            "ram_mb": self.ram_mb,
            "gpu_vram_mb": self.gpu_vram_mb,
            "gpu_vendor": self.gpu_vendor,
            "os_name": self.os_name,
            "profiles": sorted(self.profiles),
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise NexusError("Invalid capability")
        return cls(
            cpu_cores=data.get("cpu_cores", 1),
            ram_mb=data.get("ram_mb", 0),
            gpu_vram_mb=data.get("gpu_vram_mb", 0),
            gpu_vendor=data.get("gpu_vendor", ""),
            os_name=data.get("os_name", ""),
            profiles=frozenset(data.get("profiles", [])),
        )


@dataclass(frozen=True)
class Requirement:
    min_cpu_cores: int = 1
    min_ram_mb: int = 0
    min_gpu_vram_mb: int = 0
    gpu_vendor: str = ""
    os_name: str = ""
    profile: str = ""

    def __post_init__(self):
        _check_int("min_cpu_cores", self.min_cpu_cores, 1, 1024)
        _check_int("min_ram_mb", self.min_ram_mb, 0, 16 * 1024 * 1024)
        _check_int("min_gpu_vram_mb", self.min_gpu_vram_mb, 0, 1024 * 1024)
        for name in ("gpu_vendor", "os_name"):
            value = getattr(self, name)
            if not isinstance(value, str) or len(value) > 64:
                raise NexusError(f"Invalid {name}")
            object.__setattr__(self, name, value.strip().lower())
        if self.profile and not _PROFILE.fullmatch(self.profile):
            raise NexusError("Invalid profile")

    def to_dict(self):
        return {
            "min_cpu_cores": self.min_cpu_cores,
            "min_ram_mb": self.min_ram_mb,
            "min_gpu_vram_mb": self.min_gpu_vram_mb,
            "gpu_vendor": self.gpu_vendor,
            "os_name": self.os_name,
            "profile": self.profile,
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise NexusError("Invalid requirement")
        return cls(
            min_cpu_cores=data.get("min_cpu_cores", 1),
            min_ram_mb=data.get("min_ram_mb", 0),
            min_gpu_vram_mb=data.get("min_gpu_vram_mb", 0),
            gpu_vendor=data.get("gpu_vendor", ""),
            os_name=data.get("os_name", ""),
            profile=data.get("profile", ""),
        )


# --------------------------------------------------------------------------
# Pairing and revocation
# --------------------------------------------------------------------------

@dataclass
class _Pending:
    label: str
    capability: Capability
    scopes: FrozenSet[str]
    secret_hash: str
    expires_at: float
    attempts: int = 0


@dataclass
class _Device:
    device_id: str
    label: str
    capability: Capability
    scopes: FrozenSet[str]
    credential_hash: Optional[str]
    paired_at: float
    revoked: bool = False
    last_seen: float = 0.0


class PairingRegistry:
    """Single-use pairing codes and hashed, revocable device credentials.

    Plaintext codes and credentials are returned exactly once, to the
    caller that requested them. Only SHA-256 hashes are retained, so a
    snapshot (``to_dict``) never contains a usable secret.
    """

    MAX_ATTEMPTS = 5
    MAX_DEVICES = 64

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.RLock()
        self._pending: Dict[str, _Pending] = {}
        self._devices: Dict[str, _Device] = {}

    # -- pairing -----------------------------------------------------------
    def issue(self, device_id, label, capability=None, scopes=("heartbeat", "claim", "report"), ttl=600):
        _valid_id(device_id, "device id")
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 80:
            raise NexusError("Invalid device label")
        _check_int("ttl", ttl, 30, 3600)
        scopes = frozenset(scopes)
        if not scopes or not scopes <= _SCOPES:
            raise NexusError("Invalid scopes")
        capability = capability or Capability()
        if not isinstance(capability, Capability):
            raise NexusError("Invalid capability")
        with self._lock:
            existing = self._devices.get(device_id)
            if existing is not None and not existing.revoked:
                raise NexusError("Device is already paired; revoke it first")
            if len([d for d in self._devices.values() if not d.revoked]) >= self.MAX_DEVICES:
                raise NexusError("Device limit reached")
            secret = secrets.token_urlsafe(32)
            # Re-issuing replaces (and thereby invalidates) any older code.
            self._pending[device_id] = _Pending(
                label=label.strip(),
                capability=capability,
                scopes=scopes,
                secret_hash=_hash_secret(secret),
                expires_at=self._clock() + ttl,
            )
            return f"TRN3.{device_id}.{secret}"

    def redeem(self, code) -> Tuple[str, str]:
        """Exchange a pairing code for a device credential. Single use."""
        if not isinstance(code, str) or len(code) > 512:
            raise NexusError("Invalid or expired pairing code")
        parts = code.strip().split(".", 2)
        if len(parts) != 3 or parts[0] != "TRN3":
            raise NexusError("Invalid or expired pairing code")
        device_id, secret = parts[1], parts[2]
        with self._lock:
            pending = self._pending.get(device_id)
            if pending is None:
                raise NexusError("Invalid or expired pairing code")
            if self._clock() >= pending.expires_at:
                del self._pending[device_id]
                raise NexusError("Invalid or expired pairing code")
            if not hmac.compare_digest(pending.secret_hash, _hash_secret(secret)):
                pending.attempts += 1
                if pending.attempts >= self.MAX_ATTEMPTS:
                    del self._pending[device_id]
                raise NexusError("Invalid or expired pairing code")
            del self._pending[device_id]
            credential_secret = secrets.token_urlsafe(32)
            self._devices[device_id] = _Device(
                device_id=device_id,
                label=pending.label,
                capability=pending.capability,
                scopes=pending.scopes,
                credential_hash=_hash_secret(credential_secret),
                paired_at=self._clock(),
                last_seen=self._clock(),
            )
            return device_id, f"{device_id}.{credential_secret}"

    def clear_pending(self, device_id=None):
        with self._lock:
            if device_id is None:
                count = len(self._pending)
                self._pending.clear()
                return count
            return 1 if self._pending.pop(device_id, None) is not None else 0

    # -- authentication ----------------------------------------------------
    def authenticate(self, credential) -> Optional[str]:
        """Return the device id for a valid credential, else ``None``."""
        if not isinstance(credential, str) or len(credential) > 512:
            return None
        device_id, dot, secret = credential.partition(".")
        if not dot or not secret:
            return None
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or device.revoked or not device.credential_hash:
                return None
            if not hmac.compare_digest(device.credential_hash, _hash_secret(secret)):
                return None
            device.last_seen = self._clock()
            return device_id

    def require_scope(self, device_id, scope):
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or device.revoked or scope not in device.scopes:
                raise NexusError("Device is not authorized for this operation")

    def capability(self, device_id) -> Capability:
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or device.revoked:
                raise NexusError("Unknown or revoked device")
            return device.capability

    def is_active(self, device_id) -> bool:
        with self._lock:
            device = self._devices.get(device_id)
            return device is not None and not device.revoked

    def rotate(self, device_id) -> str:
        """Replace a device credential; the old one stops working at once."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or device.revoked:
                raise NexusError("Unknown or revoked device")
            secret = secrets.token_urlsafe(32)
            device.credential_hash = _hash_secret(secret)
            return f"{device_id}.{secret}"

    def revoke(self, device_id):
        """Revoke a device immediately and permanently for this identity.

        The credential hash is dropped, any pending pairing code is
        cancelled, and the id cannot authenticate again. Re-pairing the
        same id requires a fresh code issued by the operator.
        """
        _valid_id(device_id, "device id")
        with self._lock:
            self._pending.pop(device_id, None)
            device = self._devices.get(device_id)
            if device is None:
                raise NexusError("Unknown device")
            device.revoked = True
            device.credential_hash = None
            return {"revoked": device_id}

    def devices(self):
        with self._lock:
            return [
                {
                    "device_id": d.device_id,
                    "label": d.label,
                    "scopes": sorted(d.scopes),
                    "capability": d.capability.to_dict(),
                    "paired_at": d.paired_at,
                    "last_seen": d.last_seen,
                    "revoked": d.revoked,
                }
                for d in sorted(self._devices.values(), key=lambda d: d.device_id)
            ]

    # -- persistence (hashes only) -----------------------------------------
    def to_dict(self):
        with self._lock:
            return {
                "version": 3,
                "devices": [
                    {
                        "device_id": d.device_id,
                        "label": d.label,
                        "scopes": sorted(d.scopes),
                        "capability": d.capability.to_dict(),
                        "credential_hash": d.credential_hash,
                        "paired_at": d.paired_at,
                        "last_seen": d.last_seen,
                        "revoked": d.revoked,
                    }
                    for d in self._devices.values()
                ],
                # Pending codes are intentionally not persisted: a restart
                # invalidates outstanding invitations, as in v0.2.
            }

    @classmethod
    def from_dict(cls, data, clock: Callable[[], float] = time.time):
        if not isinstance(data, dict) or data.get("version") != 3:
            raise NexusError("Unsupported pairing snapshot")
        registry = cls(clock=clock)
        for row in data.get("devices", []):
            device_id = _valid_id(row.get("device_id"), "device id")
            scopes = frozenset(row.get("scopes", []))
            if not scopes <= _SCOPES:
                raise NexusError("Invalid scopes in snapshot")
            credential_hash = row.get("credential_hash")
            if credential_hash is not None and not re.fullmatch(r"[0-9a-f]{64}", credential_hash):
                raise NexusError("Invalid credential hash in snapshot")
            registry._devices[device_id] = _Device(
                device_id=device_id,
                label=str(row.get("label", ""))[:80],
                capability=Capability.from_dict(row.get("capability", {})),
                scopes=scopes,
                credential_hash=credential_hash,
                paired_at=float(row.get("paired_at", 0)),
                revoked=bool(row.get("revoked", False)),
                last_seen=float(row.get("last_seen", 0)),
            )
        return registry


# --------------------------------------------------------------------------
# Authenticated encrypted envelope
# --------------------------------------------------------------------------

def _rotl32(value, count):
    return ((value << count) | (value >> (32 - count))) & 0xFFFFFFFF


def _quarter_round(state, a, b, c, d):
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl32(state[b] ^ state[c], 7)


def chacha20_xor(key: bytes, nonce: bytes, counter: int, data: bytes) -> bytes:
    """ChaCha20 stream cipher (RFC 8439). Verified against its test vector."""
    if len(key) != 32 or len(nonce) != 12:
        raise NexusError("ChaCha20 requires a 32-byte key and 12-byte nonce")
    constants = b"expand 32-byte k"
    out = bytearray()
    for offset in range(0, len(data), 64):
        state = list(struct.unpack("<4I", constants))
        state += list(struct.unpack("<8I", key))
        state.append(counter & 0xFFFFFFFF)
        state += list(struct.unpack("<3I", nonce))
        working = list(state)
        for _ in range(10):
            _quarter_round(working, 0, 4, 8, 12)
            _quarter_round(working, 1, 5, 9, 13)
            _quarter_round(working, 2, 6, 10, 14)
            _quarter_round(working, 3, 7, 11, 15)
            _quarter_round(working, 0, 5, 10, 15)
            _quarter_round(working, 1, 6, 11, 12)
            _quarter_round(working, 2, 7, 8, 13)
            _quarter_round(working, 3, 4, 9, 14)
        block = struct.pack(
            "<16I", *[((w + s) & 0xFFFFFFFF) for w, s in zip(working, state)]
        )
        chunk = data[offset : offset + 64]
        out.extend(a ^ b for a, b in zip(chunk, block))
        counter += 1
    return bytes(out)


def hkdf(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """HKDF-SHA256 (RFC 5869)."""
    if not 1 <= length <= 255 * 32:
        raise NexusError("Invalid HKDF length")
    prk = hmac.new(salt or b"\x00" * 32, ikm, hashlib.sha256).digest()
    okm, previous, counter = b"", b"", 1
    while len(okm) < length:
        previous = hmac.new(prk, previous + info + bytes([counter]), hashlib.sha256).digest()
        okm += previous
        counter += 1
    return okm[:length]


class SecureChannel(Protocol):
    """Authenticated, encrypted, replay-resistant message envelope."""

    def seal(self, plaintext: bytes, aad: bytes = b"") -> dict:
        ...

    def open(self, envelope: dict, aad: bytes = b"") -> bytes:
        ...


class InMemorySecureChannel:
    """Reference ``SecureChannel`` for one direction-aware session.

    Keys are separated per direction, so an envelope cannot be reflected
    back to its sender. Sequence numbers must strictly increase; replays
    and reordered old envelopes are rejected. The tag is verified before
    any plaintext is produced and before the sequence is consumed, so a
    forged envelope cannot burn a sequence number.
    """

    def __init__(self, shared_secret: bytes, local_id: str, peer_id: str, session_id: str):
        if not isinstance(shared_secret, (bytes, bytearray)) or len(shared_secret) < 32:
            raise NexusError("Shared secret must be at least 32 bytes")
        _valid_id(local_id, "device id")
        _valid_id(peer_id, "device id")
        _valid_id(session_id, "session id")
        if local_id == peer_id:
            raise NexusError("A channel needs two distinct devices")
        self.local_id, self.peer_id, self.session_id = local_id, peer_id, session_id
        salt = hashlib.sha256(f"trinity-nexus-v3:{session_id}".encode()).digest()
        self._send_key = hkdf(bytes(shared_secret), salt, f"{local_id}->{peer_id}".encode(), 64)
        self._recv_key = hkdf(bytes(shared_secret), salt, f"{peer_id}->{local_id}".encode(), 64)
        self._send_seq = 0
        self._recv_seq = 0
        self._lock = threading.Lock()

    @staticmethod
    def _header(session_id, sender, recipient, seq, nonce, aad):
        return b"\x00".join(
            [b"TRN3", session_id.encode(), sender.encode(), recipient.encode(),
             str(seq).encode(), nonce, aad]
        )

    def seal(self, plaintext: bytes, aad: bytes = b"") -> dict:
        if not isinstance(plaintext, (bytes, bytearray)) or len(plaintext) > MAX_PLAINTEXT:
            raise NexusError("Plaintext must be bytes no larger than 256 KiB")
        if not isinstance(aad, (bytes, bytearray)) or len(aad) > 4096:
            raise NexusError("Invalid additional data")
        with self._lock:
            self._send_seq += 1
            seq = self._send_seq
        nonce = secrets.token_bytes(12)
        enc_key, mac_key = self._send_key[:32], self._send_key[32:]
        ciphertext = chacha20_xor(enc_key, nonce, 1, bytes(plaintext))
        header = self._header(self.session_id, self.local_id, self.peer_id, seq, nonce, bytes(aad))
        tag = hmac.new(mac_key, header + b"\x00" + ciphertext, hashlib.sha256).digest()
        return {
            "v": 3,
            "session": self.session_id,
            "from": self.local_id,
            "to": self.peer_id,
            "seq": seq,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
            "tag": base64.b64encode(tag).decode("ascii"),
        }

    def open(self, envelope: dict, aad: bytes = b"") -> bytes:
        try:
            if not isinstance(envelope, dict) or envelope.get("v") != 3:
                raise ValueError
            if envelope["session"] != self.session_id:
                raise ValueError
            if envelope["from"] != self.peer_id or envelope["to"] != self.local_id:
                raise ValueError
            seq = envelope["seq"]
            if type(seq) is not int or seq < 1:
                raise ValueError
            nonce = base64.b64decode(envelope["nonce"], validate=True)
            ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
            tag = base64.b64decode(envelope["tag"], validate=True)
            if len(nonce) != 12 or len(tag) != 32 or len(ciphertext) > MAX_PLAINTEXT:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise NexusError("Invalid envelope")
        with self._lock:
            if seq <= self._recv_seq:
                raise NexusError("Replayed or out-of-order envelope")
            enc_key, mac_key = self._recv_key[:32], self._recv_key[32:]
            header = self._header(
                self.session_id, self.peer_id, self.local_id, seq, nonce, bytes(aad)
            )
            expected = hmac.new(mac_key, header + b"\x00" + ciphertext, hashlib.sha256).digest()
            if not hmac.compare_digest(expected, tag):
                raise NexusError("Envelope authentication failed")
            self._recv_seq = seq
            return chacha20_xor(enc_key, nonce, 1, ciphertext)


class LoopbackTransport:
    """In-process envelope delivery for tests and offline simulation.

    No sockets, no threads, no execution: ``send`` hands an envelope to the
    peer channel and returns the decrypted plaintext, exactly as a real
    transport would after delivering the bytes.
    """

    def __init__(self, left: InMemorySecureChannel, right: InMemorySecureChannel):
        if left.local_id != right.peer_id or right.local_id != left.peer_id:
            raise NexusError("Channels are not peers of each other")
        if left.session_id != right.session_id:
            raise NexusError("Channels do not share a session")
        self._channels = {left.local_id: left, right.local_id: right}

    def send(self, sender_id: str, plaintext: bytes, aad: bytes = b"") -> bytes:
        channel = self._channels.get(sender_id)
        if channel is None:
            raise NexusError("Unknown sender")
        envelope = channel.seal(plaintext, aad)
        return self._channels[channel.peer_id].open(envelope, aad)


# --------------------------------------------------------------------------
# Capability-aware scheduling with cancellation and recovery
# --------------------------------------------------------------------------

TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "lost"})


@dataclass
class _Job:
    job_id: str
    profile: str
    requirement: Requirement
    priority: int
    idempotency_key: str
    idempotent: bool
    max_attempts: int
    created_at: float
    state: str = "queued"
    device_id: Optional[str] = None
    attempts: int = 0
    cancel_requested: bool = False
    result: Optional[dict] = None
    error: Optional[str] = None


@dataclass
class _SchedDevice:
    device_id: str
    capability: Capability
    online: bool = False
    last_heartbeat: float = 0.0
    max_concurrent: int = 1


class Scheduler:
    """Placement and lifecycle policy. It never runs a job itself; a
    worker claims an assignment, executes a locally approved profile, and
    reports back. Recovery never silently replays a non-idempotent job.
    """

    def __init__(self, clock: Callable[[], float] = time.time, stale_after: float = 35.0):
        if stale_after <= 0:
            raise NexusError("stale_after must be positive")
        self._clock = clock
        self.stale_after = float(stale_after)
        self._lock = threading.RLock()
        self._devices: Dict[str, _SchedDevice] = {}
        self._jobs: Dict[str, _Job] = {}
        self._by_idempotency: Dict[str, str] = {}
        self._counter = 0

    # -- devices -----------------------------------------------------------
    def register_device(self, device_id, capability, max_concurrent=1):
        _valid_id(device_id, "device id")
        if not isinstance(capability, Capability):
            raise NexusError("Invalid capability")
        _check_int("max_concurrent", max_concurrent, 1, 64)
        with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                self._devices[device_id] = _SchedDevice(device_id, capability, max_concurrent=max_concurrent)
            else:
                device.capability = capability
                device.max_concurrent = max_concurrent

    def heartbeat(self, device_id):
        with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                raise NexusError("Unknown device")
            device.online = True
            device.last_heartbeat = self._clock()

    def set_offline(self, device_id):
        with self._lock:
            device = self._devices.get(device_id)
            if device is not None:
                device.online = False

    def revoke_device(self, device_id):
        """Remove a device and settle its in-flight jobs by recovery policy."""
        with self._lock:
            self._devices.pop(device_id, None)
            settled = []
            for job in self._jobs.values():
                if job.device_id == device_id and job.state in ("assigned", "running"):
                    settled.append((job.job_id, self._recover_job(job)))
            return settled

    # -- jobs --------------------------------------------------------------
    def submit(self, profile, requirement=None, priority=0, idempotency_key=None,
               idempotent=False, max_attempts=1, job_id=None):
        if not isinstance(profile, str) or not _PROFILE.fullmatch(profile):
            raise NexusError("Invalid profile")
        _check_int("priority", priority, -100, 100)
        _check_int("max_attempts", max_attempts, 1, 10)
        requirement = requirement or Requirement(profile=profile)
        if not isinstance(requirement, Requirement):
            raise NexusError("Invalid requirement")
        if requirement.profile and requirement.profile != profile:
            raise NexusError("Requirement profile does not match job profile")
        with self._lock:
            if idempotency_key is not None:
                if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
                    raise NexusError("Invalid idempotency key")
                existing = self._by_idempotency.get(idempotency_key)
                if existing is not None:
                    return self._view(self._jobs[existing])
            if job_id is None:
                self._counter += 1
                job_id = f"job-{self._counter:06d}"
            _valid_id(job_id, "job id")
            if job_id in self._jobs:
                raise NexusError("Job id already exists")
            job = _Job(
                job_id=job_id,
                profile=profile,
                requirement=requirement,
                priority=priority,
                idempotency_key=idempotency_key or "",
                idempotent=bool(idempotent),
                max_attempts=max_attempts,
                created_at=self._clock(),
            )
            self._jobs[job_id] = job
            if idempotency_key is not None:
                self._by_idempotency[idempotency_key] = job_id
            return self._view(job)

    def _load(self, device_id):
        return sum(
            1 for j in self._jobs.values()
            if j.device_id == device_id and j.state in ("assigned", "running")
        )

    def schedule(self):
        """Assign queued jobs to the best-fitting eligible devices."""
        with self._lock:
            self.expire_stale()
            assignments = []
            queued = sorted(
                (j for j in self._jobs.values() if j.state == "queued"),
                key=lambda j: (-j.priority, j.created_at, j.job_id),
            )
            for job in queued:
                eligible = [
                    d for d in self._devices.values()
                    if d.online
                    and self._clock() - d.last_heartbeat < self.stale_after
                    and d.capability.satisfies(job.requirement)
                    and self._load(d.device_id) < d.max_concurrent
                ]
                if not eligible:
                    continue
                eligible.sort(
                    key=lambda d: (
                        self._load(d.device_id),
                        d.capability.surplus(job.requirement),
                        d.device_id,
                    )
                )
                chosen = eligible[0]
                job.state = "assigned"
                job.device_id = chosen.device_id
                assignments.append({"job_id": job.job_id, "device_id": chosen.device_id})
            return assignments

    def _owned_job(self, job_id, device_id):
        job = self._jobs.get(job_id)
        if job is None:
            raise NexusError("Unknown job")
        if job.device_id != device_id:
            raise NexusError("Job is not assigned to this device")
        return job

    def start(self, job_id, device_id):
        with self._lock:
            job = self._owned_job(job_id, device_id)
            if job.state != "assigned":
                raise NexusError("Job is not assigned")
            if job.cancel_requested:
                job.state = "cancelled"
                return self._view(job)
            job.state = "running"
            job.attempts += 1
            return self._view(job)

    def complete(self, job_id, device_id, result=None):
        with self._lock:
            job = self._owned_job(job_id, device_id)
            if job.state in TERMINAL_STATES:
                return self._view(job)
            if job.state != "running":
                raise NexusError("Job is not running")
            job.result = dict(result) if isinstance(result, dict) else {}
            job.state = "cancelled" if job.cancel_requested else "succeeded"
            return self._view(job)

    def fail(self, job_id, device_id, error=""):
        with self._lock:
            job = self._owned_job(job_id, device_id)
            if job.state in TERMINAL_STATES:
                return self._view(job)
            if job.state != "running":
                raise NexusError("Job is not running")
            job.error = str(error)[:512]
            if job.cancel_requested:
                job.state = "cancelled"
            elif job.idempotent and job.attempts < job.max_attempts:
                job.state = "queued"
                job.device_id = None
            else:
                job.state = "failed"
            return self._view(job)

    def cancel(self, job_id):
        """Queued/assigned jobs cancel at once. A running job is flagged;
        it becomes ``cancelled`` when the worker acknowledges via
        ``ack_cancel`` or reports completion/failure."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise NexusError("Unknown job")
            if job.state in TERMINAL_STATES:
                return self._view(job)
            job.cancel_requested = True
            if job.state in ("queued", "assigned"):
                job.state = "cancelled"
            return self._view(job)

    def ack_cancel(self, job_id, device_id):
        with self._lock:
            job = self._owned_job(job_id, device_id)
            if job.state == "running" and job.cancel_requested:
                job.state = "cancelled"
            return self._view(job)

    # -- recovery ----------------------------------------------------------
    def _recover_job(self, job) -> str:
        if job.cancel_requested:
            job.state = "cancelled"
        elif job.idempotent and job.attempts < job.max_attempts:
            job.state = "queued"
            job.device_id = None
        else:
            job.state = "lost"
        return job.state

    def expire_stale(self):
        """Mark silent devices offline and settle their in-flight jobs."""
        with self._lock:
            now = self._clock()
            settled = []
            for device in self._devices.values():
                if device.online and now - device.last_heartbeat >= self.stale_after:
                    device.online = False
                    for job in self._jobs.values():
                        if job.device_id == device.device_id and job.state in ("assigned", "running"):
                            settled.append((job.job_id, self._recover_job(job)))
            return settled

    def recover(self):
        """Coordinator-restart policy: queued work survives; in-flight work
        is requeued only when the job is idempotent with attempts left,
        otherwise it is ``lost`` and must be resubmitted deliberately."""
        with self._lock:
            settled = []
            for device in self._devices.values():
                device.online = False
            for job in self._jobs.values():
                if job.state in ("assigned", "running"):
                    settled.append((job.job_id, self._recover_job(job)))
            return settled

    # -- views and persistence ---------------------------------------------
    def _view(self, job):
        return {
            "job_id": job.job_id,
            "profile": job.profile,
            "state": job.state,
            "device_id": job.device_id,
            "priority": job.priority,
            "attempts": job.attempts,
            "max_attempts": job.max_attempts,
            "idempotent": job.idempotent,
            "cancel_requested": job.cancel_requested,
            "created_at": job.created_at,
            "result": job.result,
            "error": job.error,
        }

    def job(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise NexusError("Unknown job")
            return self._view(job)

    def jobs(self):
        with self._lock:
            return [self._view(j) for j in sorted(self._jobs.values(), key=lambda j: j.job_id)]

    def snapshot(self):
        with self._lock:
            return {
                "version": 3,
                "counter": self._counter,
                "devices": [
                    {
                        "device_id": d.device_id,
                        "capability": d.capability.to_dict(),
                        "max_concurrent": d.max_concurrent,
                    }
                    for d in self._devices.values()
                ],
                "jobs": [
                    {
                        "job_id": j.job_id,
                        "profile": j.profile,
                        "requirement": j.requirement.to_dict(),
                        "priority": j.priority,
                        "idempotency_key": j.idempotency_key,
                        "idempotent": j.idempotent,
                        "max_attempts": j.max_attempts,
                        "created_at": j.created_at,
                        "state": j.state,
                        "device_id": j.device_id,
                        "attempts": j.attempts,
                        "cancel_requested": j.cancel_requested,
                        "result": j.result,
                        "error": j.error,
                    }
                    for j in self._jobs.values()
                ],
            }

    @classmethod
    def restore(cls, data, clock: Callable[[], float] = time.time, stale_after: float = 35.0):
        """Rebuild from a snapshot, applying restart recovery to any job
        that was in flight when the snapshot was taken."""
        if not isinstance(data, dict) or data.get("version") != 3:
            raise NexusError("Unsupported scheduler snapshot")
        scheduler = cls(clock=clock, stale_after=stale_after)
        scheduler._counter = int(data.get("counter", 0))
        for row in data.get("devices", []):
            scheduler.register_device(
                row["device_id"],
                Capability.from_dict(row.get("capability", {})),
                max_concurrent=row.get("max_concurrent", 1),
            )
        for row in data.get("jobs", []):
            job = _Job(
                job_id=_valid_id(row.get("job_id"), "job id"),
                profile=row["profile"],
                requirement=Requirement.from_dict(row.get("requirement", {})),
                priority=row.get("priority", 0),
                idempotency_key=row.get("idempotency_key", ""),
                idempotent=bool(row.get("idempotent", False)),
                max_attempts=row.get("max_attempts", 1),
                created_at=float(row.get("created_at", 0)),
                state=row.get("state", "queued"),
                device_id=row.get("device_id"),
                attempts=int(row.get("attempts", 0)),
                cancel_requested=bool(row.get("cancel_requested", False)),
                result=row.get("result"),
                error=row.get("error"),
            )
            if job.state not in ("queued", "assigned", "running") + tuple(TERMINAL_STATES):
                raise NexusError("Invalid job state in snapshot")
            scheduler._jobs[job.job_id] = job
            if job.idempotency_key:
                scheduler._by_idempotency[job.idempotency_key] = job.job_id
        scheduler.recover()
        return scheduler
