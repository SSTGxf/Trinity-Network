"""Loopback-only TLS host integrating Phase I into the host/worker shape.

Shape follows the existing architecture: pull-based workers, Bearer
device tokens, heartbeat carries cancellation, operator token for
control. Differences Phase II adds: capability-matched leasing with
fencing tokens, idempotent durable jobs, chunk-hash artifact transfer
with resume, EWMA route selection, durable pairing/revocation.

Hard bounds: binds loopback only (non-loopback is refused, not warned),
TLS is mandatory (no plaintext listener exists in this module), workers
are simulated. No firewall, routing, or network configuration is touched.
"""
from __future__ import annotations

import base64
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .certs import server_context
from .durable import DurableNexus, cap_from_dict, cap_to_dict, req_from_dict, req_to_dict
from .loader import core, load_hostworker_common

common = load_hostworker_common()
MAX_BODY = 2 * 1024 * 1024


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text) -> bytes:
    return base64.b64decode(str(text).encode("ascii"), validate=True)


def job_dict(durable: DurableNexus, job) -> dict:
    lease = durable.nexus.leases.get(job.job_id)
    return {
        "job_id": job.job_id,
        "idempotency_key": job.idempotency_key,
        "state": job.state.value,
        "priority": job.priority,
        "attempts": job.attempts,
        "requirement": req_to_dict(job.requirement),
        "payload_b64": _b64(durable.payloads.get(job.job_id, b"")),
        "artifact_root": durable.artifact_ref.get(job.job_id),
        "result_b64": _b64(job.result) if job.result is not None else None,
        "error": job.error,
        "lease": None if lease is None else {
            "node_id": lease.node_id,
            "fencing_token": lease.fencing_token,
            "expires_at": lease.expires_at,
            "route_id": lease.route_id,
        },
    }


def manifest_dict(manifest) -> dict:
    return {
        "chunk_size": manifest.chunk_size,
        "total_size": manifest.total_size,
        "chunk_hashes": list(manifest.chunk_hashes),
        "root_hash": manifest.root_hash,
    }


def manifest_from_dict(d: dict):
    return core.ArtifactManifest(
        int(d["chunk_size"]), int(d["total_size"]),
        tuple(d["chunk_hashes"]), str(d["root_hash"]))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, tls_ctx):
        self.tls_ctx = tls_ctx
        super().__init__(address, handler)

    def process_request_thread(self, request, address):
        try:
            try:
                request = self.tls_ctx.wrap_socket(request, server_side=True)
            except Exception:
                request.close()
                return
            super().process_request_thread(request, address)
        except Exception:
            pass


def make_host(address, durable: DurableNexus, operator_token: str,
              cert: str, key: str):
    """address must be loopback; cert/key are mandatory."""
    if not common.loopback(address[0]):
        raise core.TrinityError(
            "loopback simulated only: refusing non-loopback bind %r"
            % (address[0],))
    if not cert or not key:
        raise core.TrinityError("TLS cert/key required; no plaintext mode")
    if not isinstance(operator_token, str) or len(operator_token) < 32:
        raise core.TrinityError("operator token must be at least 32 chars")

    class Handler(BaseHTTPRequestHandler):
        server_version = "TrinityDiv3/2"

        def log_message(self, *args):
            return

        def reply(self, status, result):
            raw = json.dumps(result).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def body(self):
            if self.headers.get("Transfer-Encoding"):
                raise core.TrinityError("unsupported transfer encoding")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= MAX_BODY:
                raise core.TrinityError("body too large")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise core.TrinityError("JSON object required")
            return data

        def bearer(self):
            header = self.headers.get("Authorization", "")
            return header[7:] if header.startswith("Bearer ") else ""

        def is_operator(self):
            return hmac.compare_digest(operator_token, self.bearer())

        def worker_ok(self, node_id):
            return bool(node_id) and durable.verify_token(node_id, self.bearer())

        def handle_api(self, method):
            p = urlsplit(self.path).path.rstrip("/") or "/"
            try:
                d = self.body() if method == "POST" else {}
                # Pairing redeem: single-use code inside pinned TLS.
                if method == "POST" and p == "/v2/pair/redeem":
                    node_id = str(d["node_id"])
                    if node_id not in durable.nexus.nodes:
                        durable.register_node(
                            node_id, cap_from_dict(d.get("capability") or {}),
                            d.get("routes") or ())
                    token = durable.pair_node(node_id, str(d["code"]))
                    self.reply(200, {"node_id": node_id, "token": token})
                    return
                if self.is_operator():
                    result = self.operator_api(method, p, d)
                elif method == "POST":
                    result = self.worker_api(p, d)
                else:
                    self.reply(401, {"error": "unauthorized"})
                    return
                if result is None:
                    self.reply(404, {"error": "unknown endpoint"})
                else:
                    self.reply(200, result)
            except (core.TrinityError, KeyError, TypeError, ValueError) as exc:
                self.reply(400, {"error": "%s: %s" % (type(exc).__name__, exc)})

        def operator_api(self, method, p, d):
            if method == "POST" and p == "/v2/pair/issue":
                node_id = str(d["node_id"])
                durable.register_node(
                    node_id, cap_from_dict(d.get("capability") or {}),
                    d.get("routes") or ())
                return {"node_id": node_id,
                        "code": durable.issue_pairing_code(node_id)}
            if method == "POST" and p == "/v2/nodes/revoke":
                durable.revoke_node(str(d["node_id"]))
                return {"revoked": d["node_id"],
                        "revocation_epoch": durable.nexus.pairing.revocation_epoch}
            if method == "GET" and p == "/v2/nodes":
                return {"nodes": [
                    {"node_id": n.node_id, "paired": n.paired,
                     "online": n.online, "routes": list(n.routes),
                     "capability": cap_to_dict(n.capability),
                     "active_leases": n.active_leases}
                    for n in durable.nexus.nodes.values()]}
            if method == "POST" and p == "/v2/jobs":
                job, created = durable.submit(
                    str(d["idempotency_key"]), _unb64(d.get("payload_b64", "")),
                    req_from_dict(d.get("requirement")),
                    int(d.get("priority", 0)), d.get("artifact_root"))
                return {"created": created, "job": job_dict(durable, job)}
            if method == "POST" and p == "/v2/jobs/cancel":
                job = durable.cancel(str(d["job_id"]))
                return {"job": job_dict(durable, job)}
            if method == "GET" and p.startswith("/v2/jobs/"):
                job = durable.nexus.jobs[p.split("/")[-1]]
                return {"job": job_dict(durable, job)}
            if method == "POST" and p == "/v2/sweep":
                return durable.sweep()
            if method == "POST" and p == "/v2/routes/pin":
                durable.pin_route(str(d["route_id"]))
                return {"pinned": d["route_id"]}
            if method == "POST" and p == "/v2/routes/select":
                return {"selected": durable.select_route(d["candidates"])}
            if method == "POST" and p == "/v2/artifacts/begin":
                return durable.artifact_begin(manifest_from_dict(d["manifest"]))
            if method == "POST" and p == "/v2/artifacts/chunk":
                return durable.artifact_put_chunk(
                    str(d["root_hash"]), int(d["index"]), _unb64(d["data_b64"]))
            return None

        def worker_api(self, p, d):
            node_id = str(d.get("node_id", ""))
            if not self.worker_ok(node_id):
                raise core.TrinityError("worker token rejected")
            if p == "/v2/heartbeat":
                cap = cap_from_dict(d["capability"]) if d.get("capability") else None
                ok = durable.heartbeat(node_id, self.bearer(), cap,
                                       d.get("routes"))
                return {"ok": ok,
                        "cancel_requested": durable.cancel_requested_for(node_id)}
            if p == "/v2/routes/sample":
                st = durable.record_route(
                    str(d["route_id"]), float(d["rtt_ms"]),
                    float(d.get("loss", 0.0)), d.get("throughput_mbps"))
                return {"route_id": st.route_id, "quality": st.quality()}
            if p == "/v2/lease/claim":
                lease, job_or_reason = durable.claim_for(node_id)
                if lease is None:
                    return {"lease": None, "reason": job_or_reason}
                return {"lease": {
                            "job_id": lease.job_id, "node_id": lease.node_id,
                            "fencing_token": lease.fencing_token,
                            "expires_at": lease.expires_at,
                            "route_id": lease.route_id},
                        "job": job_dict(durable, job_or_reason)}
            if p == "/v2/lease/renew":
                lease = durable.renew_lease(
                    str(d["job_id"]), node_id, int(d["fencing_token"]))
                return {"expires_at": lease.expires_at}
            if p == "/v2/jobs/start":
                job = durable.start(str(d["job_id"]), node_id,
                                    int(d["fencing_token"]))
                return {"job": job_dict(durable, job)}
            if p == "/v2/jobs/complete":
                job = durable.complete(
                    str(d["job_id"]), node_id, int(d["fencing_token"]),
                    _unb64(d.get("result_b64", "")))
                return {"job": job_dict(durable, job)}
            if p == "/v2/jobs/fail":
                job = durable.fail(
                    str(d["job_id"]), node_id, int(d["fencing_token"]),
                    str(d.get("error", "failed")), bool(d.get("retry", True)))
                return {"job": job_dict(durable, job)}
            if p == "/v2/jobs/ack-cancel":
                job = durable.ack_cancel(str(d["job_id"]), node_id,
                                         int(d["fencing_token"]))
                return {"job": job_dict(durable, job)}
            if p == "/v2/artifacts/missing":
                return {"missing": durable.artifact_missing(str(d["root_hash"])),
                        "manifest": manifest_dict(
                            durable.artifact_manifest(str(d["root_hash"])))}
            if p == "/v2/artifacts/read":
                chunk = durable.artifact_get_chunk(
                    str(d["root_hash"]), int(d["index"]))
                return {"index": int(d["index"]), "data_b64": _b64(chunk)}
            return None

        do_GET = lambda self: self.handle_api("GET")    # noqa: E731
        do_POST = lambda self: self.handle_api("POST")  # noqa: E731

    return _Server(address, Handler, server_context(cert, key))


def serve_in_thread(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread
