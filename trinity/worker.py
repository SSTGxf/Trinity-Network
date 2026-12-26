"""Pull-based worker. Local profiles are trusted policy, not remotely supplied code."""
import hashlib
import json
import os
import signal
import statistics
import subprocess
import threading
import time
from pathlib import Path
from .common import Client, CHUNK, MAX_OUTPUT, TrinityError, decode, digest, valid_id
from .hardware import inventory,telemetry

BUILTINS=("inventory","cpu_benchmark","network_benchmark","artifact_verify")
def stop_process(proc):
    if proc.poll() is not None: return
    try:
        if os.name=="nt":
            subprocess.run(["taskkill","/PID",str(proc.pid),"/T","/F"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=5)
            if proc.poll() is None: proc.kill()
        else: os.killpg(proc.pid,signal.SIGKILL)
    except (OSError,subprocess.SubprocessError):
        if proc.poll() is None: proc.kill()

def execute_profile(profile, workdir, cancel):
    argv=profile.get("argv")
    if not isinstance(argv,list) or not argv or any(not isinstance(a,str) for a in argv) or not Path(argv[0]).is_absolute():
        raise TrinityError("Profile requires fixed absolute executable and argv")
    # Windows cmd/batch and arbitrary shell command strings are deliberately excluded.
    if Path(argv[0]).suffix.lower() in (".bat",".cmd") or Path(argv[0]).name.lower() in ("cmd.exe","cmd","bash","sh","zsh","powershell.exe","pwsh.exe","powershell","pwsh"):
        raise TrinityError("Shell profiles are not supported; approve a specific executable")
    timeout=profile.get("timeout",60)
    if type(timeout) is not int or not 1<=timeout<=3600: raise TrinityError("Profile timeout must be 1–3600 seconds")
    # Do not pass node tokens via environment to approved jobs.
    env={k:v for k,v in os.environ.items() if not k.upper().startswith("TRINITY_")}
    proc=subprocess.Popen(argv,cwd=workdir,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env,start_new_session=os.name!="nt",creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name=="nt" else 0,shell=False)
    bufs=[bytearray(),bytearray()]
    truncated=[False,False]
    def drain(pipe,index):
        try:
            while True:
                block=pipe.read(4096)
                if not block: break
                remaining=MAX_OUTPUT//2-len(bufs[index])
                if len(block)>remaining: truncated[index]=True
                bufs[index].extend(block[:max(0,remaining)])
        finally: pipe.close()
    threads=[threading.Thread(target=drain,args=(p,i),daemon=True) for i,p in enumerate((proc.stdout,proc.stderr))]
    for t in threads: t.start()
    deadline=time.monotonic()+timeout
    reason=None
    try:
        while proc.poll() is None:
            if cancel.is_set() or time.monotonic()>deadline:
                reason="cancelled" if cancel.is_set() else "timeout"
                stop_process(proc); break
            time.sleep(.1)
        proc.wait(timeout=6)
    finally:
        if proc.poll() is None: stop_process(proc)
    for t in threads: t.join(timeout=1)
    return {"exit_code":proc.returncode,"stdout":bufs[0].decode(errors="replace"),"stderr":bufs[1].decode(errors="replace"),"truncated":any(truncated),"reason":reason}

class Worker:
    def __init__(self,conf):
        self.conf=conf
        self.node=valid_id(conf["node"])
        self.client=Client(conf["endpoint"],conf["token"],conf.get("tls_pin"))
        self.root=Path(conf["work_dir"]).resolve()
        self.root.mkdir(parents=True,exist_ok=True)
        self.custom=conf.get("profiles",{})
        for name in self.custom:
            valid_id(name)
            if name in BUILTINS: raise TrinityError("Cannot override built-ins")
        self.inventory=inventory()
        self.tel={}
        self.lock=threading.Lock()
        self.active=None
        self.cancel=threading.Event()
        self.stop=threading.Event()
        self.last_ok=time.monotonic()
        self.connected=False
        self.lan={}
        self.role=conf.get("role")
    def network_loop(self):
        from .network import snapshot,choose
        next_probe=0
        while not self.stop.is_set():
            try:
                scan=snapshot()
                if scan is not None: self.lan.update(scan)
                else: self.lan.update(local=[],peers=[],sampled=0)
                if self.conf.get("tls_pin") and (time.monotonic()>=next_probe or not self.connected):
                    url,paths=choose(self.conf)
                    self.lan["paths"]=paths
                    if url:
                        self.client=Client(url,self.conf["token"],self.conf["tls_pin"])
                        self.lan["active"]=url
                    else: self.lan.pop("active",None)
                    next_probe=time.monotonic()+120
            except Exception as exc: print("Network inventory:",exc)
            self.stop.wait(10)
    def beat(self):
        with self.lock: active=self.active
        data=self.client.post("/v1/heartbeat",{"inventory":dict(self.inventory,lan=dict(self.lan),relay=self.conf.get("relay")),"telemetry":self.tel,"profiles":[*BUILTINS,*self.custom],"active":active})
        self.last_ok=time.monotonic()
        self.role=data.get("role",self.role)
        self.connected=True
        with self.lock:
            if data["cancel"] and self.active==active: self.cancel.set()
    def heartbeat_loop(self):
        while not self.stop.is_set():
            try: self.beat()
            except Exception as exc:
                self.connected=False
                print(f"Heartbeat: {exc}",flush=True)
                if time.monotonic()-self.last_ok>25: self.cancel.set()
            self.stop.wait(3)
    def telemetry_loop(self):
        while not self.stop.is_set():
            try: self.tel=telemetry()
            except Exception: pass
            self.stop.wait(10)
    def artifact(self,job,folder):
        target=folder/"artifact.bin"
        offset=0
        with target.open("wb") as f:
            while True:
                if self.cancel.is_set(): raise TrinityError("Cancelled")
                res=self.client.post("/v1/artifact/read",{"job":job["id"],"offset":offset})
                if res["offset"]!=offset or res["sha256"]!=job["artifact"]: raise TrinityError("Artifact mismatch")
                raw=decode(res["data"])
                f.write(raw); offset+=len(raw)
                if offset==res["size"]: break
                if not raw or offset>res["size"]: raise TrinityError("Invalid artifact length")
        if digest(target)!=job["artifact"]: raise TrinityError("Artifact SHA-256 mismatch")
        return {"sha256":job["artifact"],"bytes":offset,"name":res["name"],"local_filename":"artifact.bin"}
    def benchmark_network(self):
        samples=[]; failures=0
        for _ in range(6):
            if self.cancel.is_set(): raise TrinityError("Cancelled")
            start=time.perf_counter()
            try: self.client.get("/v1/ping"); samples.append((time.perf_counter()-start)*1000)
            except Exception: failures+=1
        start=time.perf_counter(); transferred=0
        for _ in range(4):
            if self.cancel.is_set(): raise TrinityError("Cancelled")
            data=decode(self.client.get("/v1/probe")["data"]); transferred+=len(data)
        elapsed=time.perf_counter()-start
        return {"median_request_ms":statistics.median(samples) if samples else None,"request_failures":failures,"requests":6,"download_mbps":round(transferred*8/elapsed/1e6,3),"bytes":transferred,"endpoint":self.lan.get("active",self.conf["endpoint"]),"measurement":"Authenticated HTTP(S) round trips and application payload; not ICMP packet loss or raw link rate"}
    def execute(self,job):
        folder=self.root/valid_id(job["id"])
        folder.mkdir(exist_ok=False)
        started=time.monotonic()
        result={}
        try:
            if job.get("artifact"): result["artifact"]=self.artifact(job,folder)
            p=job["profile"]
            if p=="inventory": result["inventory"]=self.inventory; result["telemetry"]=self.tel
            elif p=="cpu_benchmark":
                block=b"trinity"*8192; n=0; start=time.perf_counter()
                while time.perf_counter()-start<2 and not self.cancel.is_set():
                    hashlib.sha256(block).digest(); n+=len(block)
                result["sha256_mib_per_second"]=round(n/max(.001,time.perf_counter()-start)/1024**2,2)
                result["benchmark"]="Single-thread SHA-256, 2 seconds"
            elif p=="network_benchmark": result.update(self.benchmark_network())
            elif p=="artifact_verify":
                if not job.get("artifact"): raise TrinityError("Attach a verified artifact")
            elif p in self.custom: result.update(execute_profile(self.custom[p],folder,self.cancel))
            else: raise TrinityError("Profile no longer approved locally")
            state="cancelled" if self.cancel.is_set() else "failed" if result.get("reason") or result.get("exit_code",0)!=0 else "succeeded"
        except Exception as exc:
            result["error"]=str(exc); state="cancelled" if self.cancel.is_set() else "failed"
        result["duration_seconds"]=round(time.monotonic()-started,3)
        return {"id":job["id"],"state":state,"result":result}
    def run(self):
        print(f"Worker {self.node} connected via {self.conf['endpoint']} (awaiting heartbeat)",flush=True)
        threads=[threading.Thread(target=self.network_loop,daemon=True),threading.Thread(target=self.heartbeat_loop,daemon=True),threading.Thread(target=self.telemetry_loop,daemon=True)]
        for t in threads: t.start()
        try:
            # One live worker per credential. Recover interrupted jobs once at startup.
            while not self.stop.is_set():
                try: self.client.post("/v1/recover",{}); break
                except Exception: self.stop.wait(3)
            while not self.stop.is_set():
                try:
                    self.beat()
                    job=self.client.post("/v1/claim",{})["job"]
                    if not job: self.stop.wait(1); continue
                    with self.lock: self.cancel.clear(); self.active=job["id"]
                    result=self.execute(job)
                    # Never re-execute a job after a lost acknowledgement.
                    pending=self.root/job["id"]/"result.json"
                    pending.write_text(json.dumps(result),encoding="utf-8")
                    while not self.stop.is_set():
                        try: self.client.post("/v1/finish",result); break
                        except Exception: self.stop.wait(2)
                    with self.lock: self.active=None
                except Exception as exc:
                    print(f"Worker waiting: {exc}",flush=True); self.stop.wait(3)
        except KeyboardInterrupt: pass
        finally: self.cancel.set(); self.stop.set()
