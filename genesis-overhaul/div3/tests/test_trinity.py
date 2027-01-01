"""Synthetic offline tests for Division III Trinity Nexus.

All time is driven by a fake clock. No sockets, no files, no network.
Run from the div3 directory:  python3 -m unittest discover -s tests -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from trinity import (  # noqa: E402
    ArtifactError, Capability, Frame, IdempotencyConflict, JobState,
    OrderedReceiver, PairingError, Requirement, RevokedNode, RouteQuality,
    StaleFencingToken, TransportError, TrinityNexus, assemble_artifact,
    chunk_artifact, decode_frame, encode_frame, missing_chunks, verify_chunk,
)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


RDNA1 = Capability(gpu_arch=frozenset({"rdna1"}), vram_mb=8192,
                   features=frozenset({"fp16", "vulkan"}), os_name="windows",
                   cpu_cores=8, ram_mb=16384)
FERMI = Capability(gpu_arch=frozenset({"fermi"}), vram_mb=1536,
                   features=frozenset({"fp32"}), os_name="windows",
                   cpu_cores=8, ram_mb=16384)


def paired_nexus(clock=None):
    clock = clock or FakeClock()
    nexus = TrinityNexus(clock=clock, lease_ttl_s=30.0,
                         heartbeat_timeout_s=15.0)
    tokens = {}
    for node_id, cap in (("node-rdna", RDNA1), ("node-fermi", FERMI)):
        nexus.register_node(node_id, cap, routes=("lan-a", "lan-b"))
        code = nexus.pairing.issue_code(node_id)
        tokens[node_id] = nexus.pair_node(node_id, code)
    return nexus, clock, tokens


class CapabilityMatchingTest(unittest.TestCase):
    def test_arch_and_vram_gate(self):
        nexus, _, _ = paired_nexus()
        req = Requirement(gpu_arch_any=frozenset({"rdna1"}), min_vram_mb=4096)
        nexus.submit("k1", b"train", req)
        lease = nexus.schedule_next()
        self.assertEqual(lease.node_id, "node-rdna")

    def test_no_matching_node_leaves_job_queued(self):
        nexus, _, _ = paired_nexus()
        req = Requirement(gpu_arch_any=frozenset({"rdna4"}))
        job, _ = nexus.submit("k1", b"train", req)
        self.assertIsNone(nexus.schedule_next())
        self.assertIs(job.state, JobState.QUEUED)

    def test_feature_and_os_requirements(self):
        nexus, _, _ = paired_nexus()
        req = Requirement(features_all=frozenset({"fp16"}), os_name="linux")
        nexus.submit("k1", b"x", req)
        self.assertIsNone(nexus.schedule_next())

    def test_priority_order(self):
        nexus, _, _ = paired_nexus()
        low, _ = nexus.submit("low", b"a", priority=1)
        high, _ = nexus.submit("high", b"b", priority=9)
        lease = nexus.schedule_next()
        self.assertEqual(lease.job_id, high.job_id)
        self.assertIs(low.state, JobState.QUEUED)

    def test_load_balancing_prefers_idle_node(self):
        nexus, _, _ = paired_nexus()
        nexus.submit("k1", b"a")
        first = nexus.schedule_next()
        nexus.submit("k2", b"b")
        second = nexus.schedule_next()
        self.assertNotEqual(first.node_id, second.node_id)


class IdempotencyTest(unittest.TestCase):
    def test_same_key_same_work_returns_existing(self):
        nexus, _, _ = paired_nexus()
        job1, created1 = nexus.submit("k1", b"payload")
        job2, created2 = nexus.submit("k1", b"payload")
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(job1.job_id, job2.job_id)
        self.assertEqual(len(nexus.jobs), 1)

    def test_same_key_different_work_conflicts(self):
        nexus, _, _ = paired_nexus()
        nexus.submit("k1", b"payload")
        with self.assertRaises(IdempotencyConflict):
            nexus.submit("k1", b"other")

    def test_resubmit_after_completion_still_dedupes(self):
        nexus, _, _ = paired_nexus()
        job, _ = nexus.submit("k1", b"payload")
        lease = nexus.schedule_next()
        nexus.complete(job.job_id, lease.node_id, lease.fencing_token, b"ok")
        again, created = nexus.submit("k1", b"payload")
        self.assertFalse(created)
        self.assertIs(again.state, JobState.SUCCEEDED)
        self.assertEqual(again.result, b"ok")


class LeaseAndHeartbeatTest(unittest.TestCase):
    def test_renew_extends_and_stale_token_rejected(self):
        nexus, clock, _ = paired_nexus()
        job, _ = nexus.submit("k1", b"a")
        lease = nexus.schedule_next()
        clock.advance(20)
        renewed = nexus.renew_lease(job.job_id, lease.node_id,
                                    lease.fencing_token)
        self.assertGreater(renewed.expires_at, clock.now + 29)
        with self.assertRaises(StaleFencingToken):
            nexus.renew_lease(job.job_id, lease.node_id,
                              lease.fencing_token + 99)

    def test_expired_lease_requeues_and_fences_old_worker(self):
        nexus, clock, tokens = paired_nexus()
        job, _ = nexus.submit("k1", b"a")
        lease = nexus.schedule_next()
        clock.advance(31)  # past lease ttl
        for node_id, token in tokens.items():
            nexus.heartbeat(node_id, token)
        outcome = nexus.sweep()
        self.assertIn(job.job_id, outcome["expired_leases"])
        self.assertIs(job.state, JobState.QUEUED)
        new_lease = nexus.schedule_next()
        self.assertGreater(new_lease.fencing_token, lease.fencing_token)
        with self.assertRaises(StaleFencingToken):
            nexus.complete(job.job_id, lease.node_id, lease.fencing_token)

    def test_heartbeat_timeout_reclaims_lease(self):
        nexus, clock, tokens = paired_nexus()
        job, _ = nexus.submit("k1", b"a",
                              Requirement(gpu_arch_any=frozenset({"rdna1"})))
        lease = nexus.schedule_next()
        self.assertEqual(lease.node_id, "node-rdna")
        clock.advance(16)  # past heartbeat timeout, inside lease ttl
        nexus.heartbeat("node-fermi", tokens["node-fermi"])
        outcome = nexus.sweep()
        self.assertIn("node-rdna", outcome["stale_nodes"])
        self.assertIs(job.state, JobState.QUEUED)
        # Fermi cannot take an RDNA job, so it stays queued.
        self.assertIsNone(nexus.schedule_next())

    def test_bad_token_heartbeat_rejected(self):
        nexus, _, _ = paired_nexus()
        self.assertFalse(nexus.heartbeat("node-rdna", "not-the-token"))

    def test_unpaired_node_gets_no_work(self):
        clock = FakeClock()
        nexus = TrinityNexus(clock=clock)
        nexus.register_node("lonely", RDNA1)
        nexus.submit("k1", b"a")
        self.assertIsNone(nexus.schedule_next())


class CancellationTest(unittest.TestCase):
    def test_cancel_queued_is_immediate_and_idempotent(self):
        nexus, _, _ = paired_nexus()
        job, _ = nexus.submit("k1", b"a")
        nexus.cancel(job.job_id)
        nexus.cancel(job.job_id)
        self.assertIs(job.state, JobState.CANCELLED)
        self.assertIsNone(nexus.schedule_next())

    def test_cancel_running_is_cooperative(self):
        nexus, _, _ = paired_nexus()
        job, _ = nexus.submit("k1", b"a")
        lease = nexus.schedule_next()
        nexus.start(job.job_id, lease.node_id, lease.fencing_token)
        nexus.cancel(job.job_id)
        self.assertTrue(nexus.cancel_requested(job.job_id))
        nexus.ack_cancel(job.job_id, lease.node_id, lease.fencing_token)
        self.assertIs(job.state, JobState.CANCELLED)
        self.assertEqual(nexus.nodes[lease.node_id].active_leases, 0)

    def test_complete_after_cancel_request_yields_cancelled(self):
        nexus, _, _ = paired_nexus()
        job, _ = nexus.submit("k1", b"a")
        lease = nexus.schedule_next()
        nexus.cancel(job.job_id)
        nexus.complete(job.job_id, lease.node_id, lease.fencing_token, b"x")
        self.assertIs(job.state, JobState.CANCELLED)
        self.assertIsNone(job.result)

    def test_cancel_terminal_job_is_noop(self):
        nexus, _, _ = paired_nexus()
        job, _ = nexus.submit("k1", b"a")
        lease = nexus.schedule_next()
        nexus.complete(job.job_id, lease.node_id, lease.fencing_token)
        nexus.cancel(job.job_id)
        self.assertIs(job.state, JobState.SUCCEEDED)

    def test_cancel_requested_job_not_requeued_on_expiry(self):
        nexus, clock, tokens = paired_nexus()
        job, _ = nexus.submit("k1", b"a")
        nexus.schedule_next()
        nexus.cancel(job.job_id)
        clock.advance(31)
        for node_id, token in tokens.items():
            nexus.heartbeat(node_id, token)
        nexus.sweep()
        self.assertIs(job.state, JobState.CANCELLED)


class PairingRevocationTest(unittest.TestCase):
    def test_code_is_single_use(self):
        nexus, _, _ = paired_nexus()
        code = nexus.pairing.issue_code("node-rdna")
        nexus.pairing.redeem_code("node-rdna", code)
        with self.assertRaises(PairingError):
            nexus.pairing.redeem_code("node-rdna", code)

    def test_code_expiry_and_attempt_limit(self):
        clock = FakeClock()
        nexus, _, _ = paired_nexus(clock)
        code = nexus.pairing.issue_code("node-rdna")
        clock.advance(301)
        with self.assertRaises(PairingError):
            nexus.pairing.redeem_code("node-rdna", code)
        nexus.pairing.issue_code("node-rdna")
        for _ in range(5):
            with self.assertRaises(PairingError):
                nexus.pairing.redeem_code("node-rdna", "000000-wrong")
        with self.assertRaises(PairingError):
            nexus.pairing.redeem_code("node-rdna", "000000-wrong")

    def test_revocation_blocks_heartbeat_pairing_and_leases(self):
        nexus, _, tokens = paired_nexus()
        job, _ = nexus.submit(
            "k1", b"a", Requirement(gpu_arch_any=frozenset({"rdna1"})))
        lease = nexus.schedule_next()
        self.assertEqual(lease.node_id, "node-rdna")
        nexus.revoke_node("node-rdna")
        self.assertIs(job.state, JobState.QUEUED)  # lease reclaimed
        self.assertFalse(nexus.heartbeat("node-rdna", tokens["node-rdna"]))
        self.assertFalse(nexus.pairing.verify_token(
            "node-rdna", tokens["node-rdna"]))
        with self.assertRaises(RevokedNode):
            nexus.pairing.issue_code("node-rdna")
        self.assertIsNone(nexus.schedule_next())  # no other RDNA node
        self.assertGreater(nexus.pairing.revocation_epoch, 0)

    def test_unrevoke_requires_fresh_pairing(self):
        nexus, _, tokens = paired_nexus()
        nexus.revoke_node("node-rdna")
        nexus.pairing.unrevoke_node("node-rdna")
        self.assertFalse(nexus.pairing.verify_token(
            "node-rdna", tokens["node-rdna"]))  # old token stays dead
        code = nexus.pairing.issue_code("node-rdna")
        fresh = nexus.pair_node("node-rdna", code)
        self.assertTrue(nexus.heartbeat("node-rdna", fresh))

    def test_single_token_revocation(self):
        nexus, _, tokens = paired_nexus()
        self.assertTrue(nexus.pairing.revoke_token(tokens["node-fermi"]))
        self.assertFalse(nexus.pairing.revoke_token(tokens["node-fermi"]))
        self.assertFalse(nexus.heartbeat("node-fermi", tokens["node-fermi"]))


class ArtifactTest(unittest.TestCase):
    def test_round_trip_and_resume(self):
        data = bytes(range(256)) * 40  # 10240 bytes
        manifest, chunks = chunk_artifact(data, chunk_size=1024)
        self.assertEqual(manifest.chunk_count, 10)
        have = {i: chunks[i] for i in range(10) if i not in (3, 7)}
        self.assertEqual(missing_chunks(manifest, have.keys()), [3, 7])
        with self.assertRaises(ArtifactError):
            assemble_artifact(manifest, have)
        have[3], have[7] = chunks[3], chunks[7]
        self.assertEqual(assemble_artifact(manifest, have), data)

    def test_corrupt_chunk_detected(self):
        manifest, chunks = chunk_artifact(b"hello world" * 100, 256)
        bad = bytearray(chunks[1])
        bad[0] ^= 0xFF
        self.assertFalse(verify_chunk(manifest, 1, bytes(bad)))
        store = {i: c for i, c in enumerate(chunks)}
        store[1] = bytes(bad)
        with self.assertRaises(ArtifactError):
            assemble_artifact(manifest, store)

    def test_empty_artifact(self):
        manifest, chunks = chunk_artifact(b"", 1024)
        self.assertEqual(assemble_artifact(manifest, {0: chunks[0]}), b"")

    def test_tampered_manifest_rejected(self):
        manifest, chunks = chunk_artifact(b"data" * 10, 8)
        forged = type(manifest)(manifest.chunk_size, manifest.total_size,
                                manifest.chunk_hashes, "0" * 64)
        with self.assertRaises(ArtifactError):
            assemble_artifact(forged, {i: c for i, c in enumerate(chunks)})


class TransportTest(unittest.TestCase):
    def test_frame_round_trip(self):
        wire = encode_frame(Frame(7, b"payload"))
        self.assertEqual(decode_frame(wire), Frame(7, b"payload"))

    def test_corrupt_and_truncated_frames_rejected(self):
        wire = bytearray(encode_frame(Frame(0, b"payload")))
        wire[9] ^= 0x01
        with self.assertRaises(TransportError):
            decode_frame(bytes(wire))
        with self.assertRaises(TransportError):
            decode_frame(encode_frame(Frame(0, b"payload"))[:-5])

    def test_ordered_receiver_buffers_and_dedupes(self):
        rx = OrderedReceiver()
        self.assertEqual(rx.offer(Frame(1, b"b")), [])
        self.assertEqual(rx.pending_gaps, [0])
        self.assertEqual(rx.offer(Frame(0, b"a")), [b"a", b"b"])
        self.assertEqual(rx.offer(Frame(0, b"a")), [])
        self.assertEqual(rx.duplicates, 1)
        self.assertEqual(rx.offer(Frame(2, b"c")), [b"c"])

    def test_artifact_over_synthetic_lossy_channel(self):
        # Deterministic loss and reorder, then retransmit of the gaps only.
        data = b"trinity" * 500
        manifest, chunks = chunk_artifact(data, chunk_size=512)
        frames = [Frame(i, c) for i, c in enumerate(chunks)]
        dropped = {2, 5}
        rx = OrderedReceiver()
        received = {}
        delivered = []
        for frame in reversed(frames):  # worst case reorder
            if frame.seq in dropped:
                continue
            received[frame.seq] = decode_frame(encode_frame(frame)).payload
            delivered.extend(rx.offer(frame))
        self.assertEqual(sorted(rx.pending_gaps), sorted(dropped))
        for seq in rx.pending_gaps:  # retransmit only what is missing
            frame = frames[seq]
            received[seq] = frame.payload
            delivered.extend(rx.offer(frame))
        self.assertEqual(b"".join(delivered), data)
        self.assertEqual(assemble_artifact(manifest, received), data)


class RouteQualityTest(unittest.TestCase):
    def test_ewma_and_quality_ordering(self):
        rq = RouteQuality(clock=FakeClock())
        for _ in range(10):
            rq.record("fast", rtt_ms=2.0, loss=0.0, throughput_mbps=900.0)
            rq.record("slow", rtt_ms=200.0, loss=0.2, throughput_mbps=50.0)
        self.assertGreater(rq.quality("fast"), rq.quality("slow"))
        self.assertEqual(rq.select(["slow", "fast"]), "fast")

    def test_pinned_route_held_until_quality_collapses(self):
        rq = RouteQuality(clock=FakeClock())
        rq.pin("lan-a")
        for _ in range(5):
            rq.record("lan-a", rtt_ms=5.0, loss=0.0, throughput_mbps=800.0)
            rq.record("lan-b", rtt_ms=3.0, loss=0.0, throughput_mbps=900.0)
        self.assertEqual(rq.select(["lan-a", "lan-b"]), "lan-a")  # pin held
        for _ in range(20):
            rq.record("lan-a", rtt_ms=500.0, loss=0.6, throughput_mbps=5.0)
        self.assertEqual(rq.select(["lan-a", "lan-b"]), "lan-b")  # failover
        self.assertEqual(rq.events[-1][0], "failover")

    def test_unknown_route_neutral_prior(self):
        rq = RouteQuality(clock=FakeClock())
        self.assertEqual(rq.quality("never-seen"), 0.5)
        self.assertIsNone(rq.select([]))


class EndToEndTest(unittest.TestCase):
    def test_full_job_lifecycle_with_artifact(self):
        nexus, clock, tokens = paired_nexus()
        manifest, chunks = chunk_artifact(b"weights" * 1000, 1024)
        job, created = nexus.submit(
            "train-1", manifest.root_hash.encode(),
            Requirement(gpu_arch_any=frozenset({"rdna1", "rdna2"}),
                        min_vram_mb=4096, features_all=frozenset({"fp16"})))
        self.assertTrue(created)
        lease = nexus.schedule_next()
        self.assertEqual(lease.node_id, "node-rdna")
        nexus.start(job.job_id, lease.node_id, lease.fencing_token)
        clock.advance(10)
        self.assertTrue(nexus.heartbeat("node-rdna", tokens["node-rdna"]))
        nexus.renew_lease(job.job_id, lease.node_id, lease.fencing_token)
        data = assemble_artifact(manifest,
                                 {i: c for i, c in enumerate(chunks)})
        nexus.complete(job.job_id, lease.node_id, lease.fencing_token,
                       str(len(data)).encode())
        self.assertIs(job.state, JobState.SUCCEEDED)
        self.assertEqual(nexus.nodes["node-rdna"].active_leases, 0)


if __name__ == "__main__":
    unittest.main()
