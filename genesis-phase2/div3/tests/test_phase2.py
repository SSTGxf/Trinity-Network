"""Phase II tests: durable nexus + loopback TLS host/worker, simulated."""
import base64
import hashlib
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from div3.certs import find_openssl, generate_self_signed  # noqa: E402
from div3.durable import DurableNexus  # noqa: E402
from div3.host import make_host, manifest_dict, serve_in_thread  # noqa: E402
from div3.loader import core, load_hostworker_common  # noqa: E402
from div3.worker import SimulatedWorker  # noqa: E402

common = load_hostworker_common()
BIG = core.Capability(frozenset({"rdna1"}), 8192, frozenset({"fp16", "vulkan"}),
                      "windows", 8, 16384)
SMALL = core.Capability(frozenset({"fermi"}), 1536, frozenset({"fp32"}),
                        "windows", 8, 16384)


def b64(raw):
    return base64.b64encode(raw).decode("ascii")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class DurableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "div3.sqlite3"
        self.clock = FakeClock()

    def open(self):
        return DurableNexus(self.db, clock=self.clock, lease_ttl_s=30,
                            heartbeat_timeout_s=15)

    def paired(self, d, node="n1", cap=BIG, routes=("r1",)):
        d.register_node(node, cap, routes)
        token = d.pair_node(node, d.issue_pairing_code(node))
        d.heartbeat(node, token)
        return token

    def test_durable_job_idempotency_and_fence_across_restart(self):
        d = self.open()
        token = self.paired(d)
        job, created = d.submit("k1", b'{"op":"echo"}', priority=1)
        self.assertTrue(created)
        lease, claimed = d.claim_for("n1")
        self.assertEqual(claimed.job_id, job.job_id)
        fence = lease.fencing_token
        d.start(job.job_id, "n1", fence)
        d.close()

        d2 = self.open()  # recovery: running -> queued, lease not honoured
        restored = d2.nexus.jobs[job.job_id]
        self.assertEqual(restored.state, core.JobState.QUEUED)
        self.assertEqual(d2.payloads[job.job_id], b'{"op":"echo"}')
        self.assertTrue(d2.verify_token("n1", token))
        self.assertFalse(d2.nexus.nodes["n1"].online)
        again, created2 = d2.submit("k1", b'{"op":"echo"}', priority=1)
        self.assertFalse(created2)
        self.assertEqual(again.job_id, job.job_id)
        with self.assertRaises(core.IdempotencyConflict):
            d2.submit("k1", b"different", priority=1)
        d2.heartbeat("n1", token)
        lease2, _ = d2.claim_for("n1")
        self.assertGreater(lease2.fencing_token, fence)
        with self.assertRaises(core.StaleFencingToken):
            d2.complete(job.job_id, "n1", fence, b"stale")
        d2.complete(job.job_id, "n1", lease2.fencing_token, b"ok")
        d2.close()

        d3 = self.open()
        self.assertEqual(d3.nexus.jobs[job.job_id].state,
                         core.JobState.SUCCEEDED)
        self.assertEqual(d3.nexus.jobs[job.job_id].result, b"ok")
        d3.close()

    def test_cancel_requested_recovers_cancelled_never_requeues(self):
        d = self.open()
        self.paired(d)
        job, _ = d.submit("kc", b"{}")
        lease, _ = d.claim_for("n1")
        d.cancel(job.job_id)
        self.assertEqual(d.cancel_requested_for("n1"), [job.job_id])
        d.close()
        d2 = self.open()
        self.assertEqual(d2.nexus.jobs[job.job_id].state,
                         core.JobState.CANCELLED)
        d2.close()

    def test_pairing_code_attempts_and_revocation_persist(self):
        d = self.open()
        d.register_node("n1", BIG)
        code = d.issue_pairing_code("n1")
        wrong = "000000" if code != "000000" else "111111"
        with self.assertRaises(core.PairingError):
            d.pair_node("n1", wrong)
        d.close()
        d2 = self.open()
        rec = d2.nexus.pairing._codes["n1"]
        self.assertEqual(rec.attempts_left, 4)
        token = d2.pair_node("n1", code)
        self.assertTrue(d2.verify_token("n1", token))
        d2.revoke_node("n1")
        self.assertFalse(d2.verify_token("n1", token))
        epoch = d2.nexus.pairing.revocation_epoch
        d2.close()
        d3 = self.open()
        self.assertTrue(d3.nexus.pairing.is_revoked("n1"))
        self.assertEqual(d3.nexus.pairing.revocation_epoch, epoch)
        with self.assertRaises(core.RevokedNode):
            d3.issue_pairing_code("n1")
        d3.close()

    def test_capability_claim_best_node_and_route_persist(self):
        d = self.open()
        self.paired(d, "big", BIG, ("route-a", "route-b"))
        self.paired(d, "small", SMALL, ("route-a",))
        d.record_route("route-a", 2.0, 0.0, 900.0)
        d.record_route("route-b", 90.0, 0.3, 40.0)
        d.pin_route("route-a")
        self.assertEqual(d.select_route(["route-a", "route-b"]), "route-a")
        job, _ = d.submit("kcap", b"{}", core.Requirement(
            gpu_arch_any=frozenset({"rdna1"}), min_vram_mb=4096))
        lease, reason = d.claim_for("small")
        self.assertIsNone(lease)
        lease, claimed = d.claim_for("big")
        self.assertEqual(claimed.job_id, job.job_id)
        self.assertEqual(lease.route_id, "route-a")
        d.close()
        d2 = self.open()
        self.assertEqual(d2.nexus.routes.pinned, "route-a")
        self.assertGreater(d2.nexus.routes.quality("route-a"),
                           d2.nexus.routes.quality("route-b"))
        d2.close()

    def test_heartbeat_sweep_requeues_and_artifact_resume_durable(self):
        d = self.open()
        token = self.paired(d)
        data = b"x" * 5000 + b"y" * 3000
        manifest, chunks = core.chunk_artifact(data, chunk_size=2048)
        begin = d.artifact_begin(manifest)
        self.assertEqual(begin["missing"], list(range(manifest.chunk_count)))
        d.artifact_put_chunk(manifest.root_hash, 0, chunks[0])
        with self.assertRaises(core.ArtifactError):
            d.artifact_put_chunk(manifest.root_hash, 1, b"corrupt")
        job, _ = d.submit("kart", b"{}", artifact_root=manifest.root_hash)
        lease, _ = d.claim_for("n1")
        self.clock.now += 100  # heartbeat and lease both stale
        out = d.sweep()
        self.assertIn("n1", out["stale_nodes"])
        self.assertEqual(d.nexus.jobs[job.job_id].state, core.JobState.QUEUED)
        d.close()
        d2 = self.open()
        self.assertEqual(d2.artifact_missing(manifest.root_hash),
                         list(range(1, manifest.chunk_count)))
        for i in d2.artifact_missing(manifest.root_hash):
            d2.artifact_put_chunk(manifest.root_hash, i, chunks[i])
        self.assertEqual(d2.artifact_assemble(manifest.root_hash), data)
        d2.close()


@unittest.skipUnless(find_openssl(), "OpenSSL CLI required for TLS cert")
class LoopbackTlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cert, self.key, self.pin = generate_self_signed(root / "tls")
        self.operator = secrets.token_urlsafe(32)
        self.durable = DurableNexus(root / "div3.sqlite3")
        self.server = make_host(("127.0.0.1", 0), self.durable,
                                self.operator, self.cert, self.key)
        serve_in_thread(self.server)
        self.endpoint = "https://127.0.0.1:%d" % self.server.server_address[1]
        self.op = common.Client(self.endpoint, self.operator, self.pin)
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.durable.close()

    def worker(self, node, cap, routes=()):
        issued = self.op.post("/v2/pair/issue", {"node_id": node})
        w = SimulatedWorker(self.endpoint, self.pin, node, cap, routes)
        w.pair(issued["code"])
        w.heartbeat()
        return w

    def test_non_loopback_bind_refused(self):
        with self.assertRaises(core.TrinityError):
            make_host(("0.0.0.0", 0), self.durable, self.operator,
                      self.cert, self.key)

    def test_wrong_pin_rejected_and_plaintext_fails(self):
        bad = common.Client(self.endpoint, self.operator, "0" * 64)
        with self.assertRaises(Exception):
            bad.get("/v2/nodes")
        # Plain HTTP bytes to the TLS listener get no HTTP response.
        with socket.create_connection(
                ("127.0.0.1", self.server.server_address[1]), timeout=5) as s:
            s.sendall(b"GET /v2/nodes HTTP/1.0\r\nHost: x\r\n\r\n")
            s.settimeout(2)
            try:
                data = s.recv(1024)
            except (socket.timeout, ConnectionResetError):
                data = b""
            self.assertNotIn(b"200", data[:20])

    def test_end_to_end_capability_artifact_cancel(self):
        big = self.worker("sim-big", BIG, ("route-a",))
        small = self.worker("sim-small", SMALL, ("route-a",))
        data = b"artifact-bytes" * 3000
        manifest, chunks = core.chunk_artifact(data, chunk_size=8192)
        self.op.post("/v2/artifacts/begin", {"manifest": manifest_dict(manifest)})
        for i, chunk in enumerate(chunks):
            self.op.post("/v2/artifacts/chunk", {
                "root_hash": manifest.root_hash, "index": i,
                "data_b64": b64(chunk)})
        payload = json.dumps({"op": "artifact_verify"}).encode()
        job = self.op.post("/v2/jobs", {
            "idempotency_key": "e2e-1", "payload_b64": b64(payload),
            "requirement": {"gpu_arch_any": ["rdna1"], "min_vram_mb": 4096},
            "artifact_root": manifest.root_hash})["job"]
        self.assertIsNone(small.run_once())
        self.assertEqual(big.run_once(), "succeeded")
        done = self.op.get("/v2/jobs/" + job["job_id"])["job"]
        result = json.loads(base64.b64decode(done["result_b64"]))
        self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())

        cjob = self.op.post("/v2/jobs", {
            "idempotency_key": "e2e-cancel",
            "payload_b64": b64(json.dumps(
                {"op": "sleep_ms", "ms": 5000}).encode())})["job"]
        outcome = {}
        t = threading.Thread(
            target=lambda: outcome.__setitem__("s", small.run_once()))
        t.start()
        time.sleep(0.4)
        self.op.post("/v2/jobs/cancel", {"job_id": cjob["job_id"]})
        t.join(timeout=10)
        self.assertEqual(outcome.get("s"), "cancelled")

    def test_revoked_worker_token_rejected_over_tls(self):
        w = self.worker("sim-revoke", SMALL)
        self.op.post("/v2/nodes/revoke", {"node_id": "sim-revoke"})
        with self.assertRaises(Exception):
            w.heartbeat()


if __name__ == "__main__":
    unittest.main()
