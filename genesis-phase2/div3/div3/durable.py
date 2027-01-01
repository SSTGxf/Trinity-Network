"""Durable Trinity nexus: Phase I logic + SQLite persistence (stdlib).

Persistence model: the whole nexus state (jobs, leases, nodes, pairing
token/code hashes, revocations, route stats, fencing and job counters,
job payloads, artifact manifests and chunks) is written in one SQLite
transaction after every mutation, WAL journal, synchronous=FULL. This is
a prototype-scale snapshot store, not a multi-host consensus layer: one
host process owns the database file.

Recovery semantics on reopen:
- Nodes come back offline and must heartbeat again (same rule as the
  existing host/worker Store).
- Leases from the previous process are not honoured: leased/running jobs
  requeue, cancel-requested jobs finish cancelled. Execution is therefore
  at-least-once; the idempotency key and the monotonic fencing token
  (persisted, never reused) are what make retries and stale workers safe.
- Pairing codes keep hash, expiry and attempts left; expired codes are
  purged. Device tokens stay hashed; revocations and the revocation
  epoch persist.
- Capability data remains self-reported. Nothing here attests hardware.
"""
from __future__ import annotations

import base64
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from .loader import core

SCHEMA_VERSION = 1


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def cap_to_dict(cap) -> dict:
    return {
        "gpu_arch": sorted(cap.gpu_arch),
        "vram_mb": cap.vram_mb,
        "features": sorted(cap.features),
        "os_name": cap.os_name,
        "cpu_cores": cap.cpu_cores,
        "ram_mb": cap.ram_mb,
    }


def cap_from_dict(d: dict):
    return core.Capability(
        gpu_arch=frozenset(d.get("gpu_arch", [])),
        vram_mb=int(d.get("vram_mb", 0)),
        features=frozenset(d.get("features", [])),
        os_name=str(d.get("os_name", "")),
        cpu_cores=int(d.get("cpu_cores", 0)),
        ram_mb=int(d.get("ram_mb", 0)),
    )


def req_to_dict(req) -> dict:
    return {
        "gpu_arch_any": sorted(req.gpu_arch_any),
        "min_vram_mb": req.min_vram_mb,
        "features_all": sorted(req.features_all),
        "os_name": req.os_name,
        "min_cpu_cores": req.min_cpu_cores,
        "min_ram_mb": req.min_ram_mb,
    }


def req_from_dict(d: Optional[dict]):
    d = d or {}
    return core.Requirement(
        gpu_arch_any=frozenset(d.get("gpu_arch_any", [])),
        min_vram_mb=int(d.get("min_vram_mb", 0)),
        features_all=frozenset(d.get("features_all", [])),
        os_name=str(d.get("os_name", "")),
        min_cpu_cores=int(d.get("min_cpu_cores", 0)),
        min_ram_mb=int(d.get("min_ram_mb", 0)),
    )


class DurableNexus:
    """Wraps a Phase I TrinityNexus and persists every mutation."""

    def __init__(self, db_path, clock: Callable[[], float] = time.time,
                 lease_ttl_s: float = 30.0, heartbeat_timeout_s: float = 15.0):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.nexus = core.TrinityNexus(
            clock=clock, lease_ttl_s=lease_ttl_s,
            heartbeat_timeout_s=heartbeat_timeout_s)
        self.payloads: dict[str, bytes] = {}
        self.artifact_ref: dict[str, Optional[str]] = {}  # job_id -> root hash
        self.artifacts: dict[str, dict] = {}  # root -> {manifest, chunks{idx:bytes}}
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS state("
            "id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,"
            " json TEXT NOT NULL)")
        self.db.commit()
        self._load()

    # ------------------------------------------------------------ persist

    def _snapshot(self) -> dict:
        n = self.nexus
        return {
            "fence_counter": n._fence_counter,
            "job_counter": n._job_counter,
            "events": [list(e) for e in n.events[-200:]],
            "nodes": {
                nid: {
                    "capability": cap_to_dict(node.capability),
                    "paired": node.paired,
                    "routes": list(node.routes),
                } for nid, node in n.nodes.items()
            },
            "jobs": {
                jid: {
                    "idempotency_key": job.idempotency_key,
                    "fingerprint": job.fingerprint,
                    "requirement": req_to_dict(job.requirement),
                    "priority": job.priority,
                    "state": job.state.value,
                    "attempts": job.attempts,
                    "result_b64": _b64(job.result) if job.result is not None else None,
                    "error": job.error,
                    "created_at": job.created_at,
                    "payload_b64": _b64(self.payloads.get(jid, b"")),
                    "artifact_root": self.artifact_ref.get(jid),
                } for jid, job in n.jobs.items()
            },
            "pairing": {
                "codes": {
                    nid: {"code_hash": rec.code_hash,
                          "expires_at": rec.expires_at,
                          "attempts_left": rec.attempts_left}
                    for nid, rec in n.pairing._codes.items()
                },
                "tokens": [
                    {"node_id": rec.node_id, "token_hash": rec.token_hash,
                     "revoked": rec.revoked}
                    for rec in n.pairing._tokens.values()
                ],
                "revoked_nodes": sorted(n.pairing.revoked_nodes),
                "revocation_epoch": n.pairing.revocation_epoch,
            },
            "routes": {
                "pinned": n.routes.pinned,
                "alpha": n.routes.alpha,
                "failover_threshold": n.routes.failover_threshold,
                "events": [list(e) for e in n.routes.events[-200:]],
                "stats": {
                    rid: {
                        "ewma_rtt_ms": st.ewma_rtt_ms,
                        "ewma_loss": st.ewma_loss,
                        "ewma_throughput_mbps": st.ewma_throughput_mbps,
                        "samples": st.samples,
                        "last_seen": st.last_seen,
                    } for rid, st in n.routes.routes.items()
                },
            },
            "artifacts": {
                root: {
                    "chunk_size": a["manifest"].chunk_size,
                    "total_size": a["manifest"].total_size,
                    "chunk_hashes": list(a["manifest"].chunk_hashes),
                    "root_hash": a["manifest"].root_hash,
                    "chunks": {str(i): _b64(c) for i, c in a["chunks"].items()},
                } for root, a in self.artifacts.items()
            },
        }

    def _persist(self) -> None:
        blob = json.dumps(self._snapshot(), separators=(",", ":"))
        with self.db:
            self.db.execute(
                "INSERT INTO state(id,version,json) VALUES(1,?,?) "
                "ON CONFLICT(id) DO UPDATE SET version=excluded.version,"
                " json=excluded.json",
                (SCHEMA_VERSION, blob))

    def _load(self) -> None:
        row = self.db.execute("SELECT version,json FROM state WHERE id=1").fetchone()
        if row is None:
            self._persist()
            return
        version, blob = row
        if version != SCHEMA_VERSION:
            raise core.TrinityError(
                "unsupported durable schema version %r" % (version,))
        s = json.loads(blob)
        n = self.nexus
        now = self.clock()
        n._fence_counter = int(s["fence_counter"])
        n._job_counter = int(s["job_counter"])
        n.events = [tuple(e) for e in s.get("events", [])]
        for nid, nd in s["nodes"].items():
            node = core.Node(nid, cap_from_dict(nd["capability"]),
                             paired=bool(nd["paired"]), last_heartbeat=0.0,
                             online=False, routes=tuple(nd["routes"]),
                             active_leases=0)
            n.nodes[nid] = node
        for jid, jd in s["jobs"].items():
            state = core.JobState(jd["state"])
            # Recovery: previous-process leases are not honoured.
            if state in (core.JobState.LEASED, core.JobState.RUNNING):
                state = core.JobState.QUEUED
            elif state is core.JobState.CANCEL_REQUESTED:
                state = core.JobState.CANCELLED
            job = core.Job(
                job_id=jid, idempotency_key=jd["idempotency_key"],
                fingerprint=jd["fingerprint"],
                requirement=req_from_dict(jd["requirement"]),
                priority=int(jd["priority"]), state=state,
                attempts=int(jd["attempts"]),
                result=_unb64(jd["result_b64"]) if jd["result_b64"] is not None else None,
                error=jd["error"], created_at=float(jd["created_at"]))
            n.jobs[jid] = job
            n._by_idempotency[job.idempotency_key] = jid
            self.payloads[jid] = _unb64(jd["payload_b64"])
            self.artifact_ref[jid] = jd.get("artifact_root")
        p = s["pairing"]
        for nid, cd in p["codes"].items():
            if cd["expires_at"] >= now:
                n.pairing._codes[nid] = core._PairingCode(
                    nid, cd["code_hash"], float(cd["expires_at"]),
                    int(cd["attempts_left"]))
        for td in p["tokens"]:
            n.pairing._tokens[td["token_hash"]] = core._DeviceToken(
                td["node_id"], td["token_hash"], bool(td["revoked"]))
        n.pairing.revoked_nodes = set(p["revoked_nodes"])
        n.pairing.revocation_epoch = int(p["revocation_epoch"])
        r = s["routes"]
        n.routes.pinned = r["pinned"]
        n.routes.alpha = float(r["alpha"])
        n.routes.failover_threshold = float(r["failover_threshold"])
        n.routes.events = [tuple(e) for e in r.get("events", [])]
        for rid, sd in r["stats"].items():
            st = core.RouteStats(rid)
            st.ewma_rtt_ms = sd["ewma_rtt_ms"]
            st.ewma_loss = float(sd["ewma_loss"])
            st.ewma_throughput_mbps = sd["ewma_throughput_mbps"]
            st.samples = int(sd["samples"])
            st.last_seen = float(sd["last_seen"])
            n.routes.routes[rid] = st
        for root, ad in s["artifacts"].items():
            manifest = core.ArtifactManifest(
                int(ad["chunk_size"]), int(ad["total_size"]),
                tuple(ad["chunk_hashes"]), ad["root_hash"])
            if not core.verify_manifest(manifest):
                raise core.ArtifactError("durable artifact manifest corrupt: %s" % root)
            self.artifacts[root] = {
                "manifest": manifest,
                "chunks": {int(i): _unb64(c) for i, c in ad["chunks"].items()},
            }
        self._persist()  # write back recovery transitions

    def close(self) -> None:
        with self._lock:
            self.db.close()

    # ------------------------------------------------------------ nodes

    def register_node(self, node_id, capability, routes: Iterable[str] = ()):
        with self._lock:
            node = self.nexus.register_node(node_id, capability, routes)
            self._persist()
            return node

    def issue_pairing_code(self, node_id) -> str:
        with self._lock:
            code = self.nexus.pairing.issue_code(node_id)
            self._persist()
            return code

    def pair_node(self, node_id, code) -> str:
        with self._lock:
            try:
                return self.nexus.pair_node(node_id, code)
            finally:
                # A failed attempt decrements attempts_left; that must
                # survive restart or the attempt limit is resettable.
                self._persist()

    def verify_token(self, node_id, token) -> bool:
        return self.nexus.pairing.verify_token(node_id, token)

    def heartbeat(self, node_id, token, capability=None, routes=None) -> bool:
        with self._lock:
            ok = self.nexus.heartbeat(node_id, token)
            if ok and (capability is not None or routes is not None):
                node = self.nexus.nodes[node_id]
                if capability is not None:
                    node.capability = capability
                if routes is not None:
                    node.routes = tuple(routes)
            if ok:
                self._persist()
            return ok

    def revoke_node(self, node_id) -> None:
        with self._lock:
            self.nexus.revoke_node(node_id)
            self._persist()

    def sweep(self) -> dict:
        with self._lock:
            out = self.nexus.sweep()
            self._persist()
            return out

    # ------------------------------------------------------------ jobs

    def submit(self, idempotency_key, payload: bytes, requirement=None,
               priority: int = 0, artifact_root: Optional[str] = None):
        with self._lock:
            if artifact_root is not None and artifact_root not in self.artifacts:
                raise core.ArtifactError("unknown artifact root")
            job, created = self.nexus.submit(
                idempotency_key, payload, requirement or core.Requirement(),
                priority)
            if created:
                self.payloads[job.job_id] = payload
                self.artifact_ref[job.job_id] = artifact_root
            self._persist()
            return job, created

    def claim_for(self, node_id):
        """Pull-model claim: grant only if this node is the best alive match.

        Reuses Phase I capability matching, surplus scoring and route
        quality. Returns (lease, job) or (None, reason).
        """
        with self._lock:
            n = self.nexus
            now = self.clock()
            node = n.nodes.get(node_id)
            if node is None or not n._node_alive(node, now):
                return None, "node_not_alive"
            queued = [j for j in n.jobs.values()
                      if j.state is core.JobState.QUEUED]
            queued.sort(key=lambda j: (-j.priority, j.created_at, j.job_id))
            for job in queued:
                if not core.capability_matches(node.capability, job.requirement):
                    continue
                candidates = [c for c in n.nodes.values()
                              if n._node_alive(c, now)
                              and core.capability_matches(c.capability,
                                                          job.requirement)]
                best = min(candidates, key=lambda c: n._score_node(c, job))
                if best.node_id != node_id:
                    return None, "better_node:%s" % best.node_id
                lease = n._grant_lease(job, node, now)
                self._persist()
                return lease, job
            return None, "no_matching_job"

    def renew_lease(self, job_id, node_id, fencing_token):
        with self._lock:
            lease = self.nexus.renew_lease(job_id, node_id, fencing_token)
            self._persist()
            return lease

    def start(self, job_id, node_id, fencing_token):
        with self._lock:
            job = self.nexus.start(job_id, node_id, fencing_token)
            self._persist()
            return job

    def complete(self, job_id, node_id, fencing_token, result: bytes = b""):
        with self._lock:
            job = self.nexus.complete(job_id, node_id, fencing_token, result)
            self._persist()
            return job

    def fail(self, job_id, node_id, fencing_token, error, retry=True):
        with self._lock:
            job = self.nexus.fail(job_id, node_id, fencing_token, error, retry)
            self._persist()
            return job

    def cancel(self, job_id):
        with self._lock:
            job = self.nexus.cancel(job_id)
            self._persist()
            return job

    def ack_cancel(self, job_id, node_id, fencing_token):
        with self._lock:
            job = self.nexus.ack_cancel(job_id, node_id, fencing_token)
            self._persist()
            return job

    def cancel_requested_for(self, node_id) -> list:
        n = self.nexus
        return [jid for jid, lease in n.leases.items()
                if lease.node_id == node_id
                and n.jobs[jid].state is core.JobState.CANCEL_REQUESTED]

    # ------------------------------------------------------------ routes

    def record_route(self, route_id, rtt_ms, loss=0.0, throughput_mbps=None):
        with self._lock:
            st = self.nexus.routes.record(route_id, rtt_ms, loss, throughput_mbps)
            self._persist()
            return st

    def pin_route(self, route_id):
        with self._lock:
            self.nexus.routes.pin(route_id)
            self._persist()

    def select_route(self, candidates):
        with self._lock:
            chosen = self.nexus.routes.select(candidates)
            self._persist()  # failover events are state too
            return chosen

    # ------------------------------------------------------------ artifacts

    def artifact_begin(self, manifest) -> dict:
        with self._lock:
            if not core.verify_manifest(manifest):
                raise core.ArtifactError("manifest root hash mismatch")
            entry = self.artifacts.setdefault(
                manifest.root_hash, {"manifest": manifest, "chunks": {}})
            if entry["manifest"] != manifest:
                raise core.ArtifactError("artifact manifest conflict")
            self._persist()
            return {"root_hash": manifest.root_hash,
                    "missing": core.missing_chunks(manifest, entry["chunks"].keys())}

    def artifact_put_chunk(self, root_hash, index, chunk: bytes) -> dict:
        with self._lock:
            entry = self.artifacts.get(root_hash)
            if entry is None:
                raise core.ArtifactError("unknown artifact root")
            if not core.verify_chunk(entry["manifest"], index, chunk):
                raise core.ArtifactError("chunk %d hash mismatch" % index)
            entry["chunks"][int(index)] = chunk
            self._persist()
            return {"missing": core.missing_chunks(
                entry["manifest"], entry["chunks"].keys())}

    def artifact_missing(self, root_hash) -> list:
        entry = self.artifacts.get(root_hash)
        if entry is None:
            raise core.ArtifactError("unknown artifact root")
        return core.missing_chunks(entry["manifest"], entry["chunks"].keys())

    def artifact_get_chunk(self, root_hash, index) -> bytes:
        entry = self.artifacts.get(root_hash)
        if entry is None or int(index) not in entry["chunks"]:
            raise core.ArtifactError("chunk not present")
        return entry["chunks"][int(index)]

    def artifact_manifest(self, root_hash):
        entry = self.artifacts.get(root_hash)
        if entry is None:
            raise core.ArtifactError("unknown artifact root")
        return entry["manifest"]

    def artifact_assemble(self, root_hash) -> bytes:
        entry = self.artifacts.get(root_hash)
        if entry is None:
            raise core.ArtifactError("unknown artifact root")
        return core.assemble_artifact(entry["manifest"], entry["chunks"])
