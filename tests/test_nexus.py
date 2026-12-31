"""Offline tests for the Trinity Nexus v0.3 core.

No sockets, no subprocesses, no physical devices: pairing, the secure
envelope and the scheduler are exercised as pure state machines with an
injected clock.
"""
import unittest

from trinity.nexus import (
    Capability,
    InMemorySecureChannel,
    LoopbackTransport,
    NexusError,
    PairingRegistry,
    Requirement,
    Scheduler,
    chacha20_xor,
    hkdf,
)


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


GPU = Capability(cpu_cores=8, ram_mb=16384, gpu_vram_mb=8192,
                 gpu_vendor="AMD", os_name="Windows",
                 profiles=frozenset({"inventory", "cpu_benchmark", "gpu_bench"}))
LEGACY = Capability(cpu_cores=4, ram_mb=8192, gpu_vram_mb=1280,
                    gpu_vendor="NVIDIA", os_name="Windows",
                    profiles=frozenset({"inventory", "cpu_benchmark"}))


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.registry = PairingRegistry(clock=self.clock)

    def pair(self, device="worker-1", **kwargs):
        code = self.registry.issue(device, "Worker One", capability=GPU, **kwargs)
        return self.registry.redeem(code)

    def test_pair_authenticate_and_scope(self):
        device_id, credential = self.pair()
        self.assertEqual(self.registry.authenticate(credential), device_id)
        self.registry.require_scope(device_id, "claim")
        with self.assertRaises(NexusError):
            self.registry.require_scope(device_id, "operator")
        self.assertEqual(self.registry.capability(device_id), GPU)

    def test_code_is_single_use(self):
        code = self.registry.issue("worker-1", "Worker One")
        self.registry.redeem(code)
        with self.assertRaises(NexusError):
            self.registry.redeem(code)

    def test_code_expires(self):
        code = self.registry.issue("worker-1", "Worker One", ttl=60)
        self.clock.advance(61)
        with self.assertRaises(NexusError):
            self.registry.redeem(code)

    def test_wrong_code_attempts_invalidate(self):
        code = self.registry.issue("worker-1", "Worker One")
        for _ in range(PairingRegistry.MAX_ATTEMPTS):
            with self.assertRaises(NexusError):
                self.registry.redeem("TRN3.worker-1.wrong-secret-value")
        with self.assertRaises(NexusError):
            self.registry.redeem(code)

    def test_reissue_invalidates_old_code(self):
        old = self.registry.issue("worker-1", "Worker One")
        new = self.registry.issue("worker-1", "Worker One")
        with self.assertRaises(NexusError):
            self.registry.redeem(old)
        # The failed attempt counts against the new code but does not kill it.
        self.assertEqual(self.registry.redeem(new)[0], "worker-1")

    def test_revoke_is_immediate_and_blocks_replay(self):
        device_id, credential = self.pair()
        self.registry.revoke(device_id)
        self.assertIsNone(self.registry.authenticate(credential))
        self.assertFalse(self.registry.is_active(device_id))
        with self.assertRaises(NexusError):
            self.registry.require_scope(device_id, "heartbeat")
        with self.assertRaises(NexusError):
            self.registry.rotate(device_id)

    def test_repair_after_revoke_needs_fresh_code(self):
        device_id, old_credential = self.pair()
        self.registry.revoke(device_id)
        _, new_credential = self.pair()
        self.assertIsNone(self.registry.authenticate(old_credential))
        self.assertEqual(self.registry.authenticate(new_credential), device_id)

    def test_rotate_invalidates_old_credential(self):
        device_id, old = self.pair()
        new = self.registry.rotate(device_id)
        self.assertIsNone(self.registry.authenticate(old))
        self.assertEqual(self.registry.authenticate(new), device_id)

    def test_snapshot_contains_no_usable_secret(self):
        device_id, credential = self.pair()
        code = self.registry.issue("worker-2", "Worker Two")
        snapshot = self.registry.to_dict()
        text = repr(snapshot)
        self.assertNotIn(credential.split(".", 1)[1], text)
        self.assertNotIn(code.split(".", 2)[2], text)
        restored = PairingRegistry.from_dict(snapshot, clock=self.clock)
        self.assertEqual(restored.authenticate(credential), device_id)
        # Pending invitations do not survive a restart.
        with self.assertRaises(NexusError):
            restored.redeem(code)

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(NexusError):
            self.registry.issue("bad id!", "Label")
        with self.assertRaises(NexusError):
            self.registry.issue("worker-1", "Label", scopes=("root",))
        with self.assertRaises(NexusError):
            self.registry.redeem("not-a-code")
        self.assertIsNone(self.registry.authenticate("worker-1.nope"))
        self.assertIsNone(self.registry.authenticate(None))


class SecureChannelTests(unittest.TestCase):
    SECRET = bytes(range(32))

    def channels(self, secret=SECRET, session="session-1"):
        left = InMemorySecureChannel(secret, "host", "worker-1", session)
        right = InMemorySecureChannel(secret, "worker-1", "host", session)
        return left, right

    def test_chacha20_rfc8439_vector(self):
        key = bytes(range(32))
        nonce = bytes.fromhex("000000000000004a00000000")
        plaintext = (
            b"Ladies and Gentlemen of the class of '99: If I could offer you "
            b"only one tip for the future, sunscreen would be it."
        )
        ciphertext = chacha20_xor(key, nonce, 1, plaintext)
        # RFC 8439 section 2.4.2 expected ciphertext prefix.
        self.assertEqual(ciphertext[:16].hex(), "6e2e359a2568f98041ba0728dd0d6981")
        self.assertEqual(chacha20_xor(key, nonce, 1, ciphertext), plaintext)

    def test_hkdf_rfc5869_vector(self):
        okm = hkdf(
            bytes.fromhex("0b" * 22),
            bytes.fromhex("000102030405060708090a0b0c"),
            bytes.fromhex("f0f1f2f3f4f5f6f7f8f9"),
            42,
        )
        self.assertEqual(
            okm.hex(),
            "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5"
            "bf34007208d5b887185865",
        )

    def test_round_trip_both_directions(self):
        host, worker = self.channels()
        transport = LoopbackTransport(host, worker)
        self.assertEqual(transport.send("host", b"claim job-1"), b"claim job-1")
        self.assertEqual(transport.send("worker-1", b"done"), b"done")
        self.assertEqual(transport.send("host", b"", aad=b"v3"), b"")

    def test_tamper_and_wrong_aad_rejected(self):
        host, worker = self.channels()
        envelope = host.seal(b"payload", aad=b"ctx")
        forged = dict(envelope)
        raw = bytearray(__import__("base64").b64decode(forged["ciphertext"]))
        raw[0] ^= 1
        forged["ciphertext"] = __import__("base64").b64encode(bytes(raw)).decode()
        with self.assertRaises(NexusError):
            worker.open(forged, aad=b"ctx")
        with self.assertRaises(NexusError):
            worker.open(envelope, aad=b"other")
        # A rejected forgery must not burn the sequence number.
        self.assertEqual(worker.open(envelope, aad=b"ctx"), b"payload")

    def test_replay_and_reflection_rejected(self):
        host, worker = self.channels()
        envelope = host.seal(b"once")
        self.assertEqual(worker.open(envelope), b"once")
        with self.assertRaises(NexusError):
            worker.open(envelope)
        with self.assertRaises(NexusError):
            host.open(host.seal(b"reflect me"))

    def test_wrong_secret_and_session_rejected(self):
        host, _ = self.channels()
        _, stranger = self.channels(secret=b"x" * 32)
        with self.assertRaises(NexusError):
            stranger.open(host.seal(b"secret"))
        _, other_session = self.channels(session="session-2")
        with self.assertRaises(NexusError):
            other_session.open(host.seal(b"secret"))

    def test_bounds(self):
        host, worker = self.channels()
        with self.assertRaises(NexusError):
            host.seal(b"x" * (256 * 1024 + 1))
        with self.assertRaises(NexusError):
            InMemorySecureChannel(b"short", "host", "worker-1", "s1")
        with self.assertRaises(NexusError):
            worker.open({"v": 3})


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.scheduler = Scheduler(clock=self.clock, stale_after=35)
        self.scheduler.register_device("host", GPU)
        self.scheduler.register_device("legacy", LEGACY)
        self.scheduler.heartbeat("host")
        self.scheduler.heartbeat("legacy")

    def test_capability_placement_best_fit(self):
        # Fits both: the tighter-fitting legacy device wins.
        small = self.scheduler.submit("cpu_benchmark")
        # Needs the big GPU: only the host qualifies.
        big = self.scheduler.submit(
            "gpu_bench",
            requirement=Requirement(min_gpu_vram_mb=4096, gpu_vendor="amd",
                                    profile="gpu_bench"),
        )
        assignments = {a["job_id"]: a["device_id"] for a in self.scheduler.schedule()}
        self.assertEqual(assignments[small["job_id"]], "legacy")
        self.assertEqual(assignments[big["job_id"]], "host")

    def test_unplaceable_job_stays_queued(self):
        job = self.scheduler.submit(
            "gpu_bench",
            requirement=Requirement(min_gpu_vram_mb=999999, profile="gpu_bench"),
        )
        self.assertEqual(self.scheduler.schedule(), [])
        self.assertEqual(self.scheduler.job(job["job_id"])["state"], "queued")

    def test_priority_order_and_capacity(self):
        low = self.scheduler.submit("inventory", priority=-1)
        high = self.scheduler.submit("inventory", priority=10)
        assignments = self.scheduler.schedule()
        self.assertEqual(assignments[0]["job_id"], high["job_id"])
        self.assertEqual(len(assignments), 2)
        third = self.scheduler.submit("inventory")
        self.assertEqual(self.scheduler.schedule(), [])  # both devices busy
        self.scheduler.start(high["job_id"], assignments[0]["device_id"])
        self.scheduler.complete(high["job_id"], assignments[0]["device_id"], {"ok": True})
        self.assertEqual(self.scheduler.schedule()[0]["job_id"], third["job_id"])
        self.assertEqual(self.scheduler.job(low["job_id"])["state"], "assigned")

    def test_idempotency_key_dedupes(self):
        first = self.scheduler.submit("inventory", idempotency_key="req-1")
        second = self.scheduler.submit("inventory", idempotency_key="req-1")
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertEqual(len(self.scheduler.jobs()), 1)

    def test_cancel_queued_and_assigned(self):
        queued = self.scheduler.submit("inventory")
        self.assertEqual(self.scheduler.cancel(queued["job_id"])["state"], "cancelled")
        assigned = self.scheduler.submit("inventory")
        self.scheduler.schedule()
        self.assertEqual(self.scheduler.cancel(assigned["job_id"])["state"], "cancelled")

    def test_cancel_running_needs_ack_or_report(self):
        job = self.scheduler.submit("cpu_benchmark")
        device = self.scheduler.schedule()[0]["device_id"]
        self.scheduler.start(job["job_id"], device)
        view = self.scheduler.cancel(job["job_id"])
        self.assertEqual(view["state"], "running")
        self.assertTrue(view["cancel_requested"])
        self.assertEqual(
            self.scheduler.ack_cancel(job["job_id"], device)["state"], "cancelled"
        )
        # A completion racing the cancel still lands as cancelled.
        job2 = self.scheduler.submit("cpu_benchmark")
        device2 = self.scheduler.schedule()[0]["device_id"]
        self.scheduler.start(job2["job_id"], device2)
        self.scheduler.cancel(job2["job_id"])
        self.assertEqual(
            self.scheduler.complete(job2["job_id"], device2, {})["state"], "cancelled"
        )

    def test_wrong_device_cannot_drive_job(self):
        job = self.scheduler.submit("cpu_benchmark")
        device = self.scheduler.schedule()[0]["device_id"]
        other = "host" if device == "legacy" else "legacy"
        with self.assertRaises(NexusError):
            self.scheduler.start(job["job_id"], other)

    def test_stale_device_recovery_idempotent_vs_not(self):
        retry = self.scheduler.submit("cpu_benchmark", idempotent=True, max_attempts=2)
        once = self.scheduler.submit("cpu_benchmark")
        assignments = {a["job_id"]: a["device_id"] for a in self.scheduler.schedule()}
        for job in (retry, once):
            self.scheduler.start(job["job_id"], assignments[job["job_id"]])
        self.clock.advance(36)
        settled = dict(self.scheduler.expire_stale())
        self.assertEqual(settled[retry["job_id"]], "queued")
        self.assertEqual(settled[once["job_id"]], "lost")
        # The requeued job can be placed again once a device beats.
        self.scheduler.heartbeat("host")
        placed = self.scheduler.schedule()
        self.assertEqual([a["job_id"] for a in placed], [retry["job_id"]])

    def test_failure_retry_budget(self):
        job = self.scheduler.submit("cpu_benchmark", idempotent=True, max_attempts=2)
        device = self.scheduler.schedule()[0]["device_id"]
        self.scheduler.start(job["job_id"], device)
        self.assertEqual(self.scheduler.fail(job["job_id"], device, "boom")["state"], "queued")
        device = self.scheduler.schedule()[0]["device_id"]
        self.scheduler.start(job["job_id"], device)
        self.assertEqual(self.scheduler.fail(job["job_id"], device, "boom")["state"], "failed")

    def test_revoke_device_settles_jobs(self):
        job = self.scheduler.submit("gpu_bench",
                                    requirement=Requirement(min_gpu_vram_mb=4096,
                                                            profile="gpu_bench"))
        self.scheduler.schedule()
        self.scheduler.start(job["job_id"], "host")
        settled = dict(self.scheduler.revoke_device("host"))
        self.assertEqual(settled[job["job_id"]], "lost")
        self.assertEqual(self.scheduler.schedule(), [])

    def test_snapshot_restore_recovers_in_flight(self):
        queued = self.scheduler.submit("inventory")
        running = self.scheduler.submit("cpu_benchmark", priority=5,
                                        idempotent=True, max_attempts=3)
        lost = self.scheduler.submit("gpu_bench", priority=10,
                                     requirement=Requirement(min_gpu_vram_mb=4096,
                                                             profile="gpu_bench"))
        assignments = {a["job_id"]: a["device_id"] for a in self.scheduler.schedule()}
        self.assertNotIn(queued["job_id"], assignments)
        self.scheduler.start(running["job_id"], assignments[running["job_id"]])
        self.scheduler.start(lost["job_id"], assignments[lost["job_id"]])
        restored = Scheduler.restore(self.scheduler.snapshot(), clock=self.clock)
        self.assertEqual(restored.job(queued["job_id"])["state"], "queued")
        self.assertEqual(restored.job(running["job_id"])["state"], "queued")
        self.assertEqual(restored.job(lost["job_id"])["state"], "lost")
        # Idempotency survives the restart too.
        again = restored.submit("cpu_benchmark", idempotency_key=None)
        self.assertNotEqual(again["job_id"], running["job_id"])

    def test_offline_device_gets_no_work(self):
        self.scheduler.set_offline("host")
        self.scheduler.set_offline("legacy")
        self.scheduler.submit("inventory")
        self.assertEqual(self.scheduler.schedule(), [])


if __name__ == "__main__":
    unittest.main()
