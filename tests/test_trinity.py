import hashlib
import http.client
import json
import os
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from trinity.common import Client, TrinityError, CHUNK, encode
from trinity.host import make_server
from trinity.store import Store
from trinity.relay import make_relay
from trinity.worker import execute_profile
from trinity.mcp import dispatch
from trinity.__main__ import upload

ROOT=Path(__file__).resolve().parents[1]
def live(server):
    threading.Thread(target=server.serve_forever,daemon=True).start()
    return server
def wait_until(fn,seconds=30):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        res=fn()
        if res: return res
        time.sleep(.15)
    raise AssertionError("Timed out waiting for condition")
class Runtime(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.conf={"admin_token":secrets.token_urlsafe(32),"nodes":{n:{"token":secrets.token_urlsafe(32),"label":n,"role":n.title()} for n in ("host","gateway","worker")}}
        self.store=Store(self.root/"db",self.conf["nodes"]); self.addCleanup(self.store.db.close)
        self.servers=[]; self.processes=[]
        self.addCleanup(self.stop_all)
        self.control=self.server(("127.0.0.1",0))
        self.transport=self.server(("127.0.0.1",0),True)
        self.admin=Client(self.url(self.control),self.conf["admin_token"])
    def server(self,address,worker=False,tls=None):
        server=live(make_server(address,self.store,self.conf,worker,tls)); self.servers.append(server); return server
    def url(self,server,scheme="http"):
        return f"{scheme}://127.0.0.1:{server.server_address[1]}"
    def stop_all(self):
        for p in self.processes:
            p.terminate()
        for p in self.processes:
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired: p.kill(); p.wait()
        for s in reversed(self.servers): s.shutdown(); s.server_close()
    def worker(self,node,server=None,scheme="http",pin=None):
        return Client(self.url(server or self.transport,scheme),self.conf["nodes"][node]["token"],pin)
    def beat(self,node,client=None):
        (client or self.worker(node)).post("/v1/heartbeat",{"inventory":{"cpu":"test"},"telemetry":{},"profiles":["inventory","cpu_benchmark","network_benchmark","artifact_verify"],"active":None})
    def spawn(self,node,endpoint,pin=None,profiles=None):
        conf={"node":node,"endpoint":endpoint,"tls_pin":pin,"token":self.conf["nodes"][node]["token"],"work_dir":str(self.root/node),"profiles":profiles or {}}
        path=self.root/(node+".json");path.write_text(json.dumps(conf))
        p=subprocess.Popen([sys.executable,"-m","trinity","worker","--config",str(path)],cwd=ROOT,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        self.processes.append(p)
    def test_auth_and_separation(self):
        with self.assertRaises(TrinityError): Client(self.url(self.control),"wrong").get("/api/nodes")
        with self.assertRaises(TrinityError): self.worker("host").get("/api/nodes")
        with self.assertRaises(TrinityError): Client(self.url(self.transport),self.conf["admin_token"]).get("/v1/ping")
        with self.assertRaises(TrinityError): Client("http://192.168.1.2","test")
        with self.assertRaises(TrinityError): make_server(("0.0.0.0",0),self.store,self.conf,True)
        with self.assertRaises(TrinityError): make_server(("0.0.0.0",0),self.store,self.conf)
    def test_dashboard_assets_and_origin(self):
        conn=http.client.HTTPConnection("127.0.0.1",self.control.server_address[1]);conn.request("GET","/");res=conn.getresponse()
        self.assertEqual(res.status,200);self.assertIn(b"Trinity Control",res.read());conn.close()
        conn=http.client.HTTPConnection("127.0.0.1",self.control.server_address[1]);conn.request("GET","/api/nodes",headers={"Host":"evil.example","Authorization":"Bearer "+self.conf["admin_token"]});res=conn.getresponse()
        self.assertEqual(res.status,403);res.read();conn.close()
    def test_queue_and_cancel(self):
        self.beat("host")
        j=self.admin.post("/api/jobs",{"node":"host","profile":"inventory"})["id"]
        self.assertIsNone(self.worker("worker").post("/v1/claim",{})["job"])
        self.assertEqual(self.worker("host").post("/v1/claim",{})["job"]["id"],j)
        self.assertIsNone(self.worker("host").post("/v1/claim",{})["job"])
        self.admin.post("/api/jobs/cancel",{"id":j})
        r=self.worker("host").post("/v1/heartbeat",{"inventory":{},"telemetry":{},"profiles":[],"active":j})
        self.assertTrue(r["cancel"])
        self.worker("host").post("/v1/finish",{"id":j,"state":"succeeded","result":{}})
        self.assertEqual(self.admin.get("/api/jobs/"+j)["state"],"cancelled")
    def test_unapproved_and_offline(self):
        with self.assertRaises(TrinityError): self.admin.post("/api/jobs",{"node":"host","profile":"inventory"})
        self.beat("host")
        with self.assertRaises(TrinityError): self.admin.post("/api/jobs",{"node":"host","profile":"powershell"})
    def test_artifact_integrity_and_isolation(self):
        self.beat("host")
        raw=os.urandom(CHUNK+100); path=self.root/"payload.zip";path.write_bytes(raw)
        aid=upload(self.admin,path)["id"]; self.assertEqual(aid,hashlib.sha256(raw).hexdigest())
        j=self.admin.post("/api/jobs",{"node":"host","profile":"artifact_verify","artifact":aid})["id"]
        self.worker("host").post("/v1/claim",{})
        with self.assertRaises(TrinityError): self.worker("worker").post("/v1/artifact/read",{"job":j,"offset":0})
        from trinity.common import decode
        chunks=[decode(self.worker("host").post("/v1/artifact/read",{"job":j,"offset":i})["data"]) for i in (0,CHUNK)]
        self.assertEqual(b"".join(chunks),raw)
    def test_bad_checksum(self):
        aid=hashlib.sha256(b"correct").hexdigest()
        self.admin.post("/api/artifacts/begin",{"sha256":aid,"size":7,"name":"x"})
        with self.assertRaises(TrinityError): self.admin.post("/api/artifacts/chunk",{"id":aid,"offset":1,"data":encode(b"wrong")})
        self.admin.post("/api/artifacts/chunk",{"id":aid,"offset":0,"data":encode(b"wrong!!")})
        with self.assertRaises(TrinityError): self.admin.post("/api/artifacts/finish",{"id":aid})
        self.assertEqual(self.admin.post("/api/artifacts/begin",{"sha256":aid,"size":7,"name":"x"})["received"],0)
    def test_coordinator_restart_requires_fresh_heartbeat(self):
        self.beat("host")
        self.assertTrue(next(n for n in self.store.nodes() if n["id"] == "host")["online"])
        reopened=Store(self.root/"db",self.conf["nodes"])
        try:
            self.assertFalse(any(n["online"] for n in reopened.nodes()))
        finally:
            reopened.db.close()
    def test_recovery(self):
        self.beat("host")
        j=self.admin.post("/api/jobs",{"node":"host","profile":"inventory"})["id"]
        self.worker("host").post("/v1/claim",{})
        self.worker("host").post("/v1/recover",{})
        self.assertEqual(self.admin.get("/api/jobs/"+j)["state"],"lost")
    def test_mcp_calls(self):
        self.beat("host")
        self.assertEqual(dispatch(self.admin,{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}})["result"]["protocolVersion"],"2025-03-26")
        self.assertEqual(len(dispatch(self.admin,{"id":2,"method":"tools/list"})["result"]["tools"]),11)
        r=dispatch(self.admin,{"id":3,"method":"tools/call","params":{"name":"run_job","arguments":{"node":"host","profile":"inventory"}}})
        self.assertEqual(json.loads(r["result"]["content"][0]["text"])["state"],"queued")
        self.assertIsNone(dispatch(self.admin,{"method":"notifications/initialized"}))
    def test_mcp_deploy_policy(self):
        staging=self.root/"staging";staging.mkdir();(staging/"build.zip").write_bytes(b"test build")
        data=dispatch(self.admin,{"id":4,"method":"tools/call","params":{"name":"deploy_build","arguments":{"filename":"build.zip"}}},staging)
        self.assertTrue(json.loads(data["result"]["content"][0]["text"])["complete"])
        bad=dispatch(self.admin,{"id":5,"method":"tools/call","params":{"name":"deploy_build","arguments":{"filename":"../secret"}}},staging)
        self.assertTrue(bad["result"]["isError"])
    def test_stale_node(self):
        self.beat("host")
        j=self.admin.post("/api/jobs",{"node":"host","profile":"inventory"})["id"]
        self.worker("host").post("/v1/claim",{})
        with self.store.lock,self.store.db: self.store.db.execute("UPDATE nodes SET last_seen=0 WHERE id='host'")
        self.assertEqual(self.admin.get("/api/jobs/"+j)["state"],"lost")
    @unittest.skipUnless(shutil.which("openssl"),"OpenSSL required")
    def test_three_node_tls_relay_parallel_jobs(self):
        cert=self.root/"cert.pem"; key=self.root/"key.pem"
        subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1","-subj","/CN=Trinity test","-keyout",str(key),"-out",str(cert)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        pin=hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
        tls=self.server(("127.0.0.1",0),True,{"cert":str(cert),"key":str(key)})
        relay=live(make_relay({"bind":"127.0.0.1","port":0,"upstream":"127.0.0.1","upstream_port":tls.server_address[1]}));self.servers.append(relay)
        with self.assertRaises(TrinityError): self.worker("host",tls,"https","0"*64).get("/v1/ping")
        self.assertIn("time",self.worker("worker",relay,"https",pin).get("/v1/ping"))
        for node in ("host","gateway","worker"): self.spawn(node,self.url(relay if node=="worker" else tls,"https"),pin)
        wait_until(lambda: all(n["online"] for n in self.admin.get("/api/nodes")))
        ids=[self.admin.post("/api/jobs",{"node":node,"profile":"cpu_benchmark"})["id"] for node in ("host","gateway","worker")]
        wait_until(lambda: all(self.admin.get("/api/jobs/"+j)["state"]=="succeeded" for j in ids))
        for j in ids: self.assertGreater(self.admin.get("/api/jobs/"+j)["result"]["sha256_mib_per_second"],0)
        payload=self.root/"data.bin";payload.write_bytes(os.urandom(CHUNK+10))
        aid=upload(self.admin,payload)["id"]
        j=self.admin.post("/api/jobs",{"node":"worker","profile":"artifact_verify","artifact":aid})["id"]
        wait_until(lambda:self.admin.get("/api/jobs/"+j)["state"]=="succeeded")
        self.assertEqual(self.admin.get("/api/jobs/"+j)["result"]["artifact"]["sha256"],aid)
        j=self.admin.post("/api/jobs",{"node":"worker","profile":"network_benchmark"})["id"]
        wait_until(lambda:self.admin.get("/api/jobs/"+j)["state"]=="succeeded")
        self.assertGreater(self.admin.get("/api/jobs/"+j)["result"]["download_mbps"],0)
class Profiles(unittest.TestCase):
    def test_fixed_process(self):
        with tempfile.TemporaryDirectory() as d:
            r=execute_profile({"argv":[sys.executable,"-c","print('hello')"],"timeout":5},d,threading.Event())
            self.assertEqual(r["exit_code"],0);self.assertIn("hello",r["stdout"])
    def test_reject_shell_relative(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(TrinityError): execute_profile({"argv":["powershell"]},d,threading.Event())
    def test_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            r=execute_profile({"argv":[sys.executable,"-c","import time;time.sleep(10)"],"timeout":1},d,threading.Event())
            self.assertEqual(r["reason"],"timeout")
if __name__=="__main__": unittest.main()
