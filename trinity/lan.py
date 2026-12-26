"""Interactive LAN host launcher; never opens firewall rules automatically."""
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from .common import Client, TrinityError, read_json
from .pairing import private_endpoint

def launch(args):
    private_endpoint(f"https://{args.host_ip}:8766")
    root=Path(args.config_dir).resolve()
    if not root.exists() or not any(root.iterdir()):
        subprocess.run([sys.executable,"-m","trinity","init",str(root),"--pairing","--host-ip",args.host_ip],check=True)
    host=read_json(root/"host.json")
    control=read_json(root/"control.json")
    if not host.get("pairing_enabled") or host["worker_bind"]!=args.host_ip or host.get("loopback_demo"):
        raise TrinityError("Use a fresh LAN config folder; existing configuration does not match this address.")
    p=[]
    client=Client(control["control_endpoint"],control["admin_token"],timeout=2)
    def start(role,path):
        p.append(subprocess.Popen([sys.executable,"-u","-m","trinity",role,"--config",str(path)],
            stdin=subprocess.DEVNULL,start_new_session=os.name!="nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name=="nt" else 0))
    def ready(check):
        end=time.monotonic()+args.timeout
        while time.monotonic()<end:
            if any(x.poll() is not None for x in p): raise TrinityError("A Trinity process exited; see console output.")
            try:
                if check(): return
            except (OSError,ValueError,TrinityError): pass
            time.sleep(.5)
        raise TrinityError("Timed out starting LAN host. Check the address and whether demo is still running.")
    try:
        start("host",root/"host.json")
        ready(lambda: client.get("/api/status").get("pairing_enabled"))
        start("worker",root/"host-worker.json")
        ready(lambda: any(n["id"]=="host" and n["online"] for n in client.get("/api/nodes")))
        print(f"LAN pairing ready! Open {control['control_endpoint']}. Token is in {root/'control.json'}.",flush=True)
        print("Allow inbound TCP 8766 on the private host network only; never forward it publicly. Ctrl+C stops the host.",flush=True)
        if not args.no_browser: webbrowser.open(control["control_endpoint"])
        while True:
            if any(x.poll() is not None for x in p): raise TrinityError("A Trinity process exited.")
            time.sleep(1)
    except KeyboardInterrupt: return 0
    finally:
        for x in reversed(p):
            if x.poll() is None: x.terminate()
        for x in p:
            try: x.wait(timeout=5)
            except subprocess.TimeoutExpired: x.kill();x.wait()
