"""Durable scheduler. All state transitions are serialized and audited."""
import json
import hashlib
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from .common import CHUNK, MAX_ARTIFACT, MAX_OUTPUT, STALE, TrinityError, token_ok, decode, digest, encode, integer, valid_id, valid_sha

TERMINAL = ("succeeded", "failed", "cancelled", "lost")
class Store:
    def __init__(self, root, nodes):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.observed={}
        self.db = sqlite3.connect(self.root / "trinity.sqlite3", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY, label TEXT NOT NULL, role TEXT NOT NULL, last_seen REAL DEFAULT 0, inventory TEXT DEFAULT '{}', telemetry TEXT DEFAULT '{}', profiles TEXT DEFAULT '[]');
        CREATE TABLE IF NOT EXISTS paired_nodes(id TEXT PRIMARY KEY, label TEXT NOT NULL, role TEXT NOT NULL, token TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,node TEXT NOT NULL,profile TEXT NOT NULL,artifact TEXT,state TEXT NOT NULL,created REAL NOT NULL,started REAL,finished REAL,cancel INTEGER DEFAULT 0,result TEXT DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT,timestamp REAL NOT NULL,actor TEXT NOT NULL,event TEXT NOT NULL,detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS artifacts(id TEXT PRIMARY KEY,name TEXT NOT NULL,size INTEGER NOT NULL,received INTEGER DEFAULT 0,complete INTEGER DEFAULT 0);
        """)
        with self.lock, self.db:
            for node, conf in nodes.items():
                valid_id(node)
                self.db.execute("INSERT INTO nodes(id,label,role) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET label=excluded.label,role=excluded.role", (node,conf["label"],conf["role"]))
            self.static_tokens = {n:c["token"] for n,c in nodes.items()}
            self.allowed = set(nodes) | {r["id"] for r in self.db.execute("SELECT id FROM paired_nodes")}
            # A new coordinator must observe fresh heartbeats, even after a quick restart.
            self.db.execute("UPDATE nodes SET last_seen=0")
            self.db.execute("UPDATE jobs SET state='lost',finished=? WHERE state='running'", (time.time(),))
            self.audit("host", "startup", "Coordinator started; interrupted jobs are not replayed")
    def configure(self,node,label,role):
        valid_id(node)
        if role not in ("Gateway","Worker") or not isinstance(label,str) or not 1<=len(label.strip())<=80:
            raise TrinityError("Invalid label or role")
        with self.lock,self.db:
            if node not in self.allowed or node in self.static_tokens:
                raise TrinityError("Select a paired device")
            for table in ("nodes","paired_nodes"):
                self.db.execute(f"UPDATE {table} SET label=?,role=? WHERE id=?",(label.strip(),role,node))
            self.audit("operator","device_updated",node+" "+role)
            return {"role":role}
    def role(self,node):
        with self.lock:
            return self.db.execute("SELECT role FROM nodes WHERE id=?",(node,)).fetchone()[0]
    def register(self,node,label,role,token):
        with self.lock,self.db:
            if len(self.allowed)>=64: raise TrinityError("Node limit reached")
            self.db.execute("INSERT INTO paired_nodes VALUES(?,?,?,?)",(node,label,role,hashlib.sha256(token.encode()).hexdigest()))
            self.db.execute("INSERT INTO nodes(id,label,role) VALUES(?,?,?)",(node,label,role))
            self.allowed.add(node)
            self.audit("operator","device_paired",node)
    def authenticate(self,token):
        with self.lock:
            for node,secret in self.static_tokens.items():
                if token_ok(secret,token): return node
            for row in self.db.execute("SELECT id,token FROM paired_nodes"):
                if token_ok(row["token"],hashlib.sha256(token.encode()).hexdigest()): return row["id"]
        return None
    def revoke(self,node):
        valid_id(node)
        with self.lock,self.db:
            removed=self.db.execute("DELETE FROM paired_nodes WHERE id=?",(node,)).rowcount
            if not removed: raise TrinityError("Only dynamically paired devices can be revoked")
            self.allowed.discard(node)
            self.db.execute("UPDATE nodes SET last_seen=0 WHERE id=?",(node,))
            self.db.execute("UPDATE jobs SET state='lost',finished=? WHERE node=? AND state IN ('queued','running')",(time.time(),node))
            self.audit("operator","device_revoked",node)
            return {"revoked":node}
    def audit(self, actor, event, detail):
        self.db.execute("INSERT INTO audit(timestamp,actor,event,detail) VALUES(?,?,?,?)", (time.time(),actor,event,str(detail)[:1000]))
    def expire(self):
        now = time.time()
        cur = self.db.execute("UPDATE jobs SET state='lost',finished=? WHERE state='running' AND node IN (SELECT id FROM nodes WHERE last_seen < ?)", (now,now-STALE))
        if cur.rowcount:
            self.audit("host","timeout",f"{cur.rowcount} job(s) lost; retry manually")
    def heartbeat(self, node, data):
        inv, tel, profiles = data.get("inventory"), data.get("telemetry"), data.get("profiles")
        if not isinstance(inv,dict) or not isinstance(tel,dict) or not isinstance(profiles,list) or len(profiles)>64:
            raise TrinityError("Invalid heartbeat")
        if len(json.dumps(inv))>30000 or len(json.dumps(tel))>10000:
            raise TrinityError("Inventory too large")
        profiles = [valid_id(p) for p in profiles]
        with self.lock, self.db:
            if node not in self.allowed: raise TrinityError("Device revoked")
            self.expire()
            old = self.db.execute("SELECT last_seen FROM nodes WHERE id=?", (node,)).fetchone()
            if time.time()-old["last_seen"]>STALE:
                self.audit(node,"connected","Authenticated heartbeat")
            lan=inv.get("lan")
            if isinstance(lan,dict) and isinstance(lan.get("peers"),list):
                current={p["mac"] for p in lan["peers"] if isinstance(p,dict) and isinstance(p.get("mac"),str) and p.get("state")=="Reachable"}
                previous=self.observed.get(node,set())
                for mac in current-previous: self.audit(node,"neighbor_reachable",mac)
                for mac in previous-current: self.audit(node,"neighbor_unconfirmed",mac)
                self.observed[node]=current
            self.db.execute("UPDATE nodes SET last_seen=?,inventory=?,telemetry=?,profiles=? WHERE id=?", (time.time(),json.dumps(inv),json.dumps(tel),json.dumps(profiles),node))
            active = data.get("active")
            if active:
                row = self.db.execute("SELECT state,cancel FROM jobs WHERE node=? AND id=?", (node,active)).fetchone()
                return {"cancel":not row or row["state"]!="running" or bool(row["cancel"])}
            return {"cancel":False}
    def nodes(self):
        with self.lock, self.db:
            self.expire()
            result = []
            for row in self.db.execute("SELECT * FROM nodes ORDER BY id"):
                n=dict(row)
                if n["id"] not in self.allowed: continue
                for field in ("inventory","telemetry","profiles"):
                    n[field]=json.loads(n[field])
                n["paired"]=n["id"] not in self.static_tokens
                n["online"]=time.time()-n["last_seen"]<STALE
                result.append(n)
            return result
    def submit(self, data, actor="operator"):
        node, profile = valid_id(data.get("node")), valid_id(data.get("profile"))
        artifact = data.get("artifact")
        with self.lock, self.db:
            if node not in self.allowed: raise TrinityError("Unknown node")
            n=self.db.execute("SELECT profiles,last_seen FROM nodes WHERE id=?", (node,)).fetchone()
            if time.time()-n["last_seen"]>=STALE: raise TrinityError("Node offline")
            if profile not in json.loads(n["profiles"]): raise TrinityError("Profile not approved on node")
            if artifact:
                valid_sha(artifact)
                a=self.db.execute("SELECT complete FROM artifacts WHERE id=?", (artifact,)).fetchone()
                if not a or not a["complete"]: raise TrinityError("Artifact not ready")
            if self.db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]>=128:
                raise TrinityError("Queue full")
            job=uuid.uuid4().hex
            self.db.execute("INSERT INTO jobs(id,node,profile,artifact,state,created) VALUES(?,?,?,?,?,?)", (job,node,profile,artifact,"queued",time.time()))
            self.audit(actor,"queued",f"{job} {node}/{profile}")
            return {"id":job,"state":"queued"}
    def recover(self,node):
        with self.lock,self.db:
            cur=self.db.execute("UPDATE jobs SET state='lost',finished=? WHERE node=? AND state='running'", (time.time(),node))
            if cur.rowcount: self.audit(node,"recovery","Previous process interrupted; job not replayed")
            return {"recovered":cur.rowcount}
    def claim(self,node):
        with self.lock,self.db:
            self.expire()
            if self.db.execute("SELECT 1 FROM jobs WHERE node=? AND state='running'", (node,)).fetchone(): return {"job":None}
            row=self.db.execute("SELECT * FROM jobs WHERE node=? AND state='queued' ORDER BY created LIMIT 1", (node,)).fetchone()
            if not row: return {"job":None}
            self.db.execute("UPDATE jobs SET state='running',started=? WHERE id=?", (time.time(),row["id"]))
            self.audit(node,"started",row["id"])
            return {"job":dict(row)}
    def finish(self,node,data):
        job=valid_id(data.get("id"))
        state=data.get("state")
        if state not in ("succeeded","failed","cancelled"): raise TrinityError("Invalid state")
        result=data.get("result")
        if not isinstance(result,dict) or len(json.dumps(result,ensure_ascii=False).encode())>MAX_OUTPUT*5: raise TrinityError("Invalid result")
        with self.lock,self.db:
            row=self.db.execute("SELECT * FROM jobs WHERE id=? AND node=?", (job,node)).fetchone()
            if not row: raise TrinityError("Unknown job")
            if row["state"] in TERMINAL: return {"state":row["state"]}
            if row["state"]!="running": raise TrinityError("Job is not running")
            if row["cancel"]: state="cancelled"
            self.db.execute("UPDATE jobs SET state=?,finished=?,result=? WHERE id=?", (state,time.time(),json.dumps(result),job))
            self.audit(node,state,job)
            return {"state":state}
    def cancel(self,job):
        valid_id(job)
        with self.lock,self.db:
            row=self.db.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()
            if not row: raise TrinityError("Unknown job")
            if row["state"]=="queued":
                self.db.execute("UPDATE jobs SET state='cancelled',finished=?,cancel=1 WHERE id=?", (time.time(),job))
            elif row["state"]=="running":
                self.db.execute("UPDATE jobs SET cancel=1 WHERE id=?", (job,))
            self.audit("operator","cancel_requested",job)
            return {"id":job,"accepted":True}
    def jobs(self,job=None):
        with self.lock,self.db:
            self.expire()
            rows=self.db.execute("SELECT * FROM jobs WHERE id=?", (valid_id(job),)) if job else self.db.execute("SELECT * FROM jobs ORDER BY created DESC LIMIT 100")
            output=[]
            for row in rows:
                d=dict(row); d["result"]=json.loads(d["result"])
                if not job: d["result"]={k:v for k,v in d["result"].items() if k not in ("stdout","stderr")}
                output.append(d)
            if job:
                if not output: raise TrinityError("Unknown job")
                return output[0]
            return output
    def logs(self):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 150")]
    def artifact_begin(self,data):
        aid=valid_sha(data.get("sha256"))
        size=integer(data.get("size"),0,MAX_ARTIFACT)
        name=data.get("name")
        if not isinstance(name,str) or not name or len(name)>128 or name in (".","..") or any(c in name for c in '/\\:\x00') or name.rstrip(" .")!=name:
            raise TrinityError("Invalid artifact name")
        with self.lock,self.db:
            row=self.db.execute("SELECT * FROM artifacts WHERE id=?", (aid,)).fetchone()
            if row:
                if row["size"]!=size or row["name"]!=name: raise TrinityError("Artifact metadata conflict")
                return dict(row)
            if self.db.execute("SELECT COALESCE(SUM(size),0) FROM artifacts").fetchone()[0]+size>1024*1024*1024:
                raise TrinityError("Artifact storage quota reached")
            (self.artifacts/aid).write_bytes(b"")
            self.db.execute("INSERT INTO artifacts(id,name,size) VALUES(?,?,?)",(aid,name,size))
            return {"id":aid,"received":0,"complete":0}
    def artifact_chunk(self,aid,data):
        valid_sha(aid)
        offset=integer(data.get("offset"),0,MAX_ARTIFACT)
        raw=decode(data.get("data"))
        with self.lock,self.db:
            row=self.db.execute("SELECT * FROM artifacts WHERE id=?", (aid,)).fetchone()
            if not row or row["complete"]: raise TrinityError("Not an open upload")
            if offset!=row["received"] or not raw or offset+len(raw)>row["size"]: raise TrinityError("Invalid chunk offset or length")
            with open(self.artifacts/aid,"r+b") as f:
                f.seek(offset); f.write(raw); f.truncate()
            received=offset+len(raw)
            self.db.execute("UPDATE artifacts SET received=? WHERE id=?", (received,aid))
            return {"received":received}
    def artifact_finish(self,aid):
        valid_sha(aid)
        with self.lock,self.db:
            row=self.db.execute("SELECT * FROM artifacts WHERE id=?", (aid,)).fetchone()
            if not row or row["received"]!=row["size"]: raise TrinityError("Incomplete upload")
            if digest(self.artifacts/aid)!=aid:
                (self.artifacts/aid).unlink(missing_ok=True)
                self.db.execute("DELETE FROM artifacts WHERE id=?", (aid,))
                self.audit("operator","artifact_rejected",aid)
                # Commit the removal before reporting failure.
                self.db.commit()
                raise TrinityError("Checksum mismatch; upload cleared")
            self.db.execute("UPDATE artifacts SET complete=1 WHERE id=?", (aid,))
            self.audit("operator","artifact_verified",aid)
            return {"id":aid,"complete":1}
    def artifact_read(self,node,job,offset):
        valid_id(job); offset=integer(offset,0,MAX_ARTIFACT)
        with self.lock:
            row=self.db.execute("SELECT a.* FROM artifacts a JOIN jobs j ON j.artifact=a.id WHERE j.id=? AND j.node=? AND j.state='running' AND a.complete=1", (job,node)).fetchone()
            if not row or offset>row["size"]: raise TrinityError("Artifact unavailable")
            with open(self.artifacts/row["id"],"rb") as f:
                f.seek(offset); raw=f.read(CHUNK)
            return {"sha256":row["id"],"name":row["name"],"size":row["size"],"offset":offset,"data":encode(raw)}
