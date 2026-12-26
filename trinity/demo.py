"""One-command loopback launch; Python manages the subprocess arguments."""
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from .common import Client, TrinityError, read_json

NODES = ("host", "gateway", "worker")


def prepare(directory):
    directory = Path(directory).resolve()
    required = ("host.json", "control.json", *(f"{n}-worker.json" for n in NODES))
    if not directory.exists() or not any(directory.iterdir()):
        subprocess.run(
            [sys.executable, "-m", "trinity", "init", str(directory), "--loopback"],
            check=True,
        )
    if not all((directory / name).is_file() for name in required):
        raise TrinityError(f"Incomplete config at {directory}. Use --config-dir with a new empty directory.")
    host = read_json(directory / "host.json")
    control = read_json(directory / "control.json")
    if not host.get("loopback_demo") or host.get("worker_bind") != "127.0.0.1" or host.get("tls"):
        raise TrinityError("The demo only accepts loopback configs, not LAN configs.")
    if Path(host["data_dir"]).resolve() != directory / "data":
        raise TrinityError("Config was moved from another checkout. Use --config-dir with a new empty directory.")
    control_url = f"http://127.0.0.1:{host['control_port']}"
    worker_url = f"http://127.0.0.1:{host['worker_port']}"
    if control["control_endpoint"] != control_url or control["admin_token"] != host["admin_token"]:
        raise TrinityError("Control config does not match the local demo host.")
    if set(host["nodes"]) != set(NODES):
        raise TrinityError("Expected the three demo nodes.")
    for node in NODES:
        worker = read_json(directory / f"{node}-worker.json")
        if worker["node"] != node or worker["endpoint"] != worker_url or worker["token"] != host["nodes"][node]["token"] or worker.get("profiles"):
            raise TrinityError("Demo requires matching loopback workers with only built-in profiles.")
    for port in (host["control_port"], host["worker_port"]):
        with socket.socket() as probe:
            probe.settimeout(.4)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                raise TrinityError(f"Port {port} is already in use. Stop any previous Trinity host before launching.")
    return directory, control_url, control["admin_token"]


def launch(args):
    if sys.version_info < (3, 10):
        raise TrinityError("Python 3.10 or newer is required.")
    if not 10 <= args.timeout <= 300:
        raise TrinityError("Startup timeout must be 10–300 seconds.")
    directory, url, token = prepare(args.config_dir)
    logs = directory / "launcher-logs"
    logs.mkdir(exist_ok=True)
    client = Client(url, token, timeout=2)
    children = []
    handles = []

    def spawn(name, role, config):
        logfile = logs / f"{name}.log"
        handle = logfile.open("wb")
        handles.append(handle)
        child = subprocess.Popen(
            [sys.executable, "-u", "-m", "trinity", role, "--config", str(config)],
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        children.append((name, child, logfile))

    def assert_alive():
        for name, child, logfile in children:
            if child.poll() is not None:
                raise TrinityError(f"{name} exited with code {child.returncode}. See {logfile}")

    def wait_for(description, ready, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            assert_alive()
            try:
                if ready():
                    return
            except (OSError, ValueError, TrinityError):
                pass
            time.sleep(.25)
        raise TrinityError(f"Timed out waiting for {description}. Logs: {logs}")

    try:
        print("Starting Trinity Network (local simulation)...", flush=True)
        spawn("host-server", "host", directory / "host.json")
        wait_for("host", lambda: client.get("/api/status").get("loopback_demo"), args.timeout)
        print("Host ready. Starting three local workers...", flush=True)
        for node in NODES:
            spawn(node, "worker", directory / f"{node}-worker.json")

        def all_online():
            online = {n["id"] for n in client.get("/api/nodes") if n["online"]}
            return set(NODES) == online

        wait_for("all three workers", all_online, args.timeout)
        print("3/3 workers online (all simulated on this computer).", flush=True)
        print(f"Dashboard: {url}", flush=True)
        print(f"Operator token: open {directory / 'control.json'} and copy admin_token privately.", flush=True)
        print(f"Process logs: {logs}", flush=True)
        if args.check:
            job_ids = [
                client.post("/api/jobs", {"node": node, "profile": "cpu_benchmark"})["id"]
                for node in NODES
            ]

            def jobs_done():
                return all(client.get("/api/jobs/" + jid)["state"] == "succeeded" for jid in job_ids)

            wait_for("three successful CPU benchmark jobs", jobs_done, args.timeout)
            print("Self-check PASS: 3/3 CPU benchmark jobs completed.", flush=True)
            return 0

        if not args.no_browser:
            try:
                webbrowser.open(url)
            except (OSError, webbrowser.Error):
                print("Could not open a browser automatically; open the URL manually.", flush=True)
        print("Keep this terminal open. Press Ctrl+C to stop all four demo processes.", flush=True)
        while True:
            assert_alive()
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping Trinity...", flush=True)
        return 0
    finally:
        # Terminate only subprocesses created by this launcher.
        for _, child, _ in reversed(children):
            if child.poll() is None:
                child.terminate()
        for _, child, _ in reversed(children):
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        for handle in handles:
            handle.close()
