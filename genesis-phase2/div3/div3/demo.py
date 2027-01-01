"""Loopback simulated end-to-end demo. No physical workload, no LAN.

Run: python -m div3.demo [workdir]
Prints RESULT lines; exits non-zero on any failed check.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import socket
import ssl
import sys
import tempfile
import threading
import time
from pathlib import Path

from .certs import generate_self_signed
from .durable import DurableNexus
from .host import make_host, manifest_dict, serve_in_thread
from .loader import core, load_hostworker_common
from .worker import SimulatedWorker

common = load_hostworker_common()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    workdir = Path(argv[0]) if argv else Path(tempfile.mkdtemp(prefix="div3-"))
    workdir.mkdir(parents=True, exist_ok=True)
    cert, key, pin = generate_self_signed(workdir / "tls")
    operator = secrets.token_urlsafe(32)
    db = workdir / "trinity-div3.sqlite3"

    durable = DurableNexus(db)
    server = make_host(("127.0.0.1", 0), durable, operator, cert, key)
    serve_in_thread(server)
    port = server.server_address[1]
    endpoint = "https://127.0.0.1:%d" % port
    print("host=loopback_tls endpoint=%s pin=%s" % (endpoint, pin[:16] + "..."))

    # Negotiated TLS version, raw socket, no credentials sent.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        with ctx.wrap_socket(sock, server_hostname="127.0.0.1") as tls:
            print("tls_version=%s cipher=%s" % (tls.version(), tls.cipher()[0]))
            assert tls.version() == "TLSv1.3", tls.version()
            actual_pin = hashlib.sha256(tls.getpeercert(True)).hexdigest()
            assert actual_pin == pin

    op = common.Client(endpoint, operator, pin)
    big = core.Capability(frozenset({"rdna1"}), 8192,
                          frozenset({"fp16", "vulkan"}), "windows", 8, 16384)
    small = core.Capability(frozenset({"fermi"}), 1536,
                            frozenset({"fp32"}), "windows", 8, 16384)
    workers = {}
    for node_id, cap, routes in (("sim-big", big, ("route-a", "route-b")),
                                 ("sim-small", small, ("route-a",))):
        issued = op.post("/v2/pair/issue", {"node_id": node_id})
        worker = SimulatedWorker(endpoint, pin, node_id, cap, routes)
        worker.pair(issued["code"])
        worker.heartbeat()
        workers[node_id] = worker
    print("paired=sim-big,sim-small")

    workers["sim-big"].sample_route("route-a", 2.0, 0.0, 900.0)
    workers["sim-big"].sample_route("route-b", 80.0, 0.2, 50.0)
    op.post("/v2/routes/pin", {"route_id": "route-a"})
    selected = op.post("/v2/routes/select",
                       {"candidates": ["route-a", "route-b"]})["selected"]
    print("route_selected=%s" % selected)
    assert selected == "route-a"

    # Artifact: chunked upload with resume, then a job that verifies it.
    data = (b"trinity-div3-artifact-" * 5000)[:100000]
    manifest, chunks = core.chunk_artifact(data, chunk_size=16384)
    begin = op.post("/v2/artifacts/begin", {"manifest": manifest_dict(manifest)})
    for index in begin["missing"][:-1]:  # leave one chunk for resume
        op.post("/v2/artifacts/chunk", {
            "root_hash": manifest.root_hash, "index": index,
            "data_b64": _b64(chunks[index])})
    missing = workers["sim-big"].client.post("/v2/artifacts/missing", {
        "node_id": "sim-big", "root_hash": manifest.root_hash})["missing"]
    assert missing == [manifest.chunk_count - 1], missing
    op.post("/v2/artifacts/chunk", {
        "root_hash": manifest.root_hash, "index": missing[0],
        "data_b64": _b64(chunks[missing[0]])})
    print("artifact_chunks=%d resume_missing=%s" % (manifest.chunk_count, missing))

    payload = json.dumps({"op": "artifact_verify"}).encode()
    submitted = op.post("/v2/jobs", {
        "idempotency_key": "demo-artifact-1", "payload_b64": _b64(payload),
        "requirement": {"gpu_arch_any": ["rdna1"], "min_vram_mb": 4096,
                        "features_all": ["fp16"]},
        "priority": 5, "artifact_root": manifest.root_hash})
    job_id = submitted["job"]["job_id"]
    again = op.post("/v2/jobs", {
        "idempotency_key": "demo-artifact-1", "payload_b64": _b64(payload),
        "requirement": {"gpu_arch_any": ["rdna1"], "min_vram_mb": 4096,
                        "features_all": ["fp16"]},
        "priority": 5, "artifact_root": manifest.root_hash})
    assert again["created"] is False and again["job"]["job_id"] == job_id
    # Wrong-capability worker cannot claim it; the matching one completes it.
    assert workers["sim-small"].run_once() is None
    assert workers["sim-big"].run_once() == "succeeded"
    done = op.get("/v2/jobs/" + job_id)["job"]
    result = json.loads(base64.b64decode(done["result_b64"]))
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    fence_before = durable.nexus._fence_counter
    print("job=%s state=succeeded artifact_sha256=verified fence=%d"
          % (job_id, fence_before))

    # Cancellation observed through heartbeat during a simulated sleep.
    cancel_payload = json.dumps({"op": "sleep_ms", "ms": 5000}).encode()
    cjob = op.post("/v2/jobs", {
        "idempotency_key": "demo-cancel-1",
        "payload_b64": _b64(cancel_payload)})["job"]["job_id"]
    outcome = {}

    def run_cancel():
        outcome["state"] = workers["sim-small"].run_once()

    thread = threading.Thread(target=run_cancel)
    thread.start()
    time.sleep(0.4)
    op.post("/v2/jobs/cancel", {"job_id": cjob})
    thread.join(timeout=10)
    assert outcome.get("state") == "cancelled", outcome
    print("cancel_job=%s state=cancelled" % cjob)

    # Durable restart: same DB, new host process objects.
    server.shutdown()
    server.server_close()
    durable.close()
    durable2 = DurableNexus(db)
    server2 = make_host(("127.0.0.1", 0), durable2, operator, cert, key)
    serve_in_thread(server2)
    endpoint2 = "https://127.0.0.1:%d" % server2.server_address[1]
    op2 = common.Client(endpoint2, operator, pin)
    restored = op2.get("/v2/jobs/" + job_id)["job"]
    assert restored["state"] == "succeeded"
    assert durable2.nexus._fence_counter >= fence_before
    # Old device token still verifies after restart; node must heartbeat.
    worker2 = SimulatedWorker(endpoint2, pin, "sim-big", big, ("route-a",))
    worker2.token = workers["sim-big"].token
    worker2.client = common.Client(endpoint2, worker2.token, pin)
    assert worker2.heartbeat()["ok"] is True
    print("restart=ok job_state=succeeded token=verified fence_monotonic=yes")
    server2.shutdown()
    server2.server_close()
    durable2.close()
    print("RESULT div3_loopback_simulated=ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
