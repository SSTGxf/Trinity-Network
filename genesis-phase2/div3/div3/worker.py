"""Simulated worker: pull model, synthetic ops only.

Reuses the existing host/worker Client, which pins the TLS certificate
(SHA-256 of DER) and checks the pin before sending any credential, and
refuses plain HTTP to non-loopback endpoints. This worker never spawns
processes, never runs profiles, and never touches real hardware: the
only ops are sha256, echo, and a bounded sleep that observes cancel.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time

from .durable import cap_to_dict
from .host import manifest_from_dict
from .loader import core, load_hostworker_common

common = load_hostworker_common()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text) -> bytes:
    return base64.b64decode(str(text).encode("ascii"), validate=True)


class SimulatedWorker:
    def __init__(self, endpoint: str, pin: str, node_id: str, capability,
                 routes=()):
        # Placeholder token until pairing; Client requires a pin for https.
        self.endpoint = endpoint
        self.pin = pin
        self.node_id = node_id
        self.capability = capability
        self.routes = tuple(routes)
        self.token = None
        self.client = common.Client(endpoint, "unpaired", pin)

    def pair(self, code: str) -> str:
        result = self.client.post("/v2/pair/redeem", {
            "node_id": self.node_id, "code": code,
            "capability": cap_to_dict(self.capability),
            "routes": list(self.routes)})
        self.token = result["token"]
        self.client = common.Client(self.endpoint, self.token, self.pin)
        return self.token

    def heartbeat(self) -> dict:
        return self.client.post("/v2/heartbeat", {
            "node_id": self.node_id,
            "capability": cap_to_dict(self.capability),
            "routes": list(self.routes)})

    def sample_route(self, route_id, rtt_ms, loss=0.0, throughput_mbps=None):
        return self.client.post("/v2/routes/sample", {
            "node_id": self.node_id, "route_id": route_id,
            "rtt_ms": rtt_ms, "loss": loss,
            "throughput_mbps": throughput_mbps})

    def claim(self):
        return self.client.post("/v2/lease/claim", {"node_id": self.node_id})

    def download_artifact(self, root_hash, have=None) -> bytes:
        """Fetch only missing chunks, verify each, assemble verified."""
        have = dict(have or {})
        info = self.client.post("/v2/artifacts/missing", {
            "node_id": self.node_id, "root_hash": root_hash})
        manifest = manifest_from_dict(info["manifest"])
        for index in core.missing_chunks(manifest, have.keys()):
            got = self.client.post("/v2/artifacts/read", {
                "node_id": self.node_id, "root_hash": root_hash,
                "index": index})
            chunk = _unb64(got["data_b64"])
            if not core.verify_chunk(manifest, index, chunk):
                raise core.ArtifactError("downloaded chunk %d corrupt" % index)
            have[index] = chunk
        return core.assemble_artifact(manifest, have)

    def run_once(self, poll_cancel_s: float = 0.05):
        """Claim one job and execute its synthetic op. Returns state/None."""
        self.heartbeat()
        claimed = self.claim()
        if not claimed.get("lease"):
            return None
        lease = claimed["lease"]
        job = claimed["job"]
        fence = lease["fencing_token"]
        started = self.client.post("/v2/jobs/start", {
            "node_id": self.node_id, "job_id": job["job_id"],
            "fencing_token": fence})["job"]
        if started["state"] == "cancel_requested":
            ack = self.client.post("/v2/jobs/ack-cancel", {
                "node_id": self.node_id, "job_id": job["job_id"],
                "fencing_token": fence})["job"]
            return ack["state"]
        try:
            payload = json.loads(_unb64(job["payload_b64"]) or b"{}")
            op = payload.get("op", "echo")
            if job.get("artifact_root"):
                data = self.download_artifact(job["artifact_root"])
                result = {"op": "artifact_verify",
                          "sha256": hashlib.sha256(data).hexdigest(),
                          "bytes": len(data)}
            elif op == "sha256":
                data = _unb64(payload.get("data_b64", ""))
                result = {"op": "sha256",
                          "sha256": hashlib.sha256(data).hexdigest()}
            elif op == "sleep_ms":
                total = min(int(payload.get("ms", 0)), 10000) / 1000.0
                deadline = time.monotonic() + total
                while time.monotonic() < deadline:
                    beat = self.heartbeat()
                    if job["job_id"] in beat.get("cancel_requested", []):
                        ack = self.client.post("/v2/jobs/ack-cancel", {
                            "node_id": self.node_id, "job_id": job["job_id"],
                            "fencing_token": fence})["job"]
                        return ack["state"]
                    self.client.post("/v2/lease/renew", {
                        "node_id": self.node_id, "job_id": job["job_id"],
                        "fencing_token": fence})
                    time.sleep(poll_cancel_s)
                result = {"op": "sleep_ms", "ms": payload.get("ms", 0)}
            elif op == "echo":
                result = {"op": "echo", "value": payload.get("value")}
            else:
                raise core.TrinityError("unknown simulated op %r" % (op,))
        except Exception as exc:
            failed = self.client.post("/v2/jobs/fail", {
                "node_id": self.node_id, "job_id": job["job_id"],
                "fencing_token": fence,
                "error": "%s: %s" % (type(exc).__name__, exc),
                "retry": False})["job"]
            return failed["state"]
        done = self.client.post("/v2/jobs/complete", {
            "node_id": self.node_id, "job_id": job["job_id"],
            "fencing_token": fence,
            "result_b64": _b64(json.dumps(result).encode("utf-8"))})["job"]
        return done["state"]
