import hashlib
import json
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
from trinity.common import Client, TrinityError
from trinity.host import make_server
from trinity.store import Store
from trinity.pairing import Pairing, parse_invite, redeem
from trinity.relay import make_relay
from trinity.agent import pair_device, relay_config

@unittest.skipUnless(shutil.which("openssl"),"OpenSSL required for TLS integration")
class PairingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        cert=self.root/"cert.pem";key=self.root/"key.pem"
        subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1","-subj","/CN=Trinity Pair","-keyout",str(key),"-out",str(cert)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        self.conf={"admin_token":secrets.token_urlsafe(32),"nodes":{"host":{"token":secrets.token_urlsafe(32),"label":"Local","role":"Host"}},"tls":{"cert":str(cert),"key":str(key)},"worker_bind":"127.0.0.1","worker_port":8766,"pairing_enabled":True}
        self.store=Store(self.root/"data",self.conf["nodes"]);self.addCleanup(self.store.db.close)
        self.pair=Pairing(self.store,self.conf)
        self.worker=make_server(("127.0.0.1",0),self.store,self.conf,True,self.conf["tls"],self.pair)
        self.pair.endpoint=f"https://127.0.0.1:{self.worker.server_port}"
        self.control=make_server(("127.0.0.1",0),self.store,self.conf,pairing=self.pair)
        self.servers=[self.worker,self.control]
        for s in self.servers:threading.Thread(target=s.serve_forever,daemon=True).start()
        self.addCleanup(self.stop)
        self.admin=Client(f"http://127.0.0.1:{self.control.server_port}",self.conf["admin_token"])
    def stop(self):
        for server in reversed(self.servers):server.shutdown();server.server_close()
    def issue(self,role="Worker"):
        return self.admin.post("/api/pair/invite",{"role":role})["code"]
    def test_invitation_single_use_restart_and_revoke(self):
        code=self.issue()
        conf=pair_device(self.root/"agent.json",code,"Legacy PC")
        self.assertEqual(conf["role"],"Worker")
        self.assertEqual(json.loads((self.root/"agent.json").read_text())["node"],conf["node"])
        with self.assertRaises(TrinityError):redeem(code,"Replay")
        c=Client(conf["endpoint"],conf["token"],conf["tls_pin"])
        c.post("/v1/heartbeat",{"inventory":{"monitors":[{"name":"Display 1","width":1920,"height":1080}]},"telemetry":{},"profiles":["inventory"]})
        node=next(n for n in self.admin.get("/api/nodes") if n["id"]==conf["node"])
        self.assertTrue(node["online"]);self.assertTrue(node["paired"])
        self.assertNotIn("token",node)
        reopened=Store(self.root/"data",self.conf["nodes"])
        try:self.assertEqual(reopened.authenticate(conf["token"]),conf["node"])
        finally:reopened.db.close()
        self.admin.post("/api/pair/revoke",{"node":conf["node"]})
        with self.assertRaises(TrinityError):c.get("/v1/ping")
    def test_expiry_clear_wrong_pin_and_auth(self):
        code=self.issue(); parsed=parse_invite(code)
        wrong=Client(parsed["endpoint"],parsed["secret"],"0"*64)
        with self.assertRaises(TrinityError):wrong.post("/v2/pair",{"label":"Wrong pin"})
        key=hashlib.sha256(parsed["secret"].encode()).hexdigest()
        self.pair.invites[key]=(time.monotonic()-1,"Worker")
        with self.assertRaises(TrinityError):redeem(code,"Expired")
        code=self.issue();self.admin.post("/api/pair/clear",{})
        with self.assertRaises(TrinityError):redeem(code,"Cleared")
        with self.assertRaises(TrinityError):Client(self.admin.url.geturl(),"bad").post("/api/pair/invite",{"role":"Worker"})
    def test_relay_pair_and_role(self):
        gate=redeem(self.issue("Gateway"),"Laptop")
        relay=make_relay({"bind":"127.0.0.1","port":0,"upstream":"127.0.0.1","upstream_port":self.worker.server_port})
        self.servers.append(relay);threading.Thread(target=relay.serve_forever,daemon=True).start()
        endpoint=f"https://127.0.0.1:{relay.server_address[1]}"
        conf=redeem(self.issue(),"Ethernet desktop",endpoint)
        self.assertEqual(conf["endpoint"],endpoint)
        self.assertEqual(conf["tls_pin"],gate["tls_pin"])
        Client(endpoint,conf["token"],conf["tls_pin"]).get("/v1/ping")
        with self.assertRaises(TrinityError):relay_config(conf,"192.168.2.1")
        self.assertEqual(relay_config(gate,"192.168.2.1")["bind"],"192.168.2.1")
    def test_paired_worker_executes_job_over_relay(self):
        relay=make_relay({"bind":"127.0.0.1","port":0,"upstream":"127.0.0.1","upstream_port":self.worker.server_port})
        self.servers.append(relay);threading.Thread(target=relay.serve_forever,daemon=True).start()
        endpoint=f"https://127.0.0.1:{relay.server_address[1]}"
        path=self.root/"paired.json"
        conf=pair_device(path,self.issue(),"Paired job worker",endpoint)
        def wait_for(fn):
            deadline=time.monotonic()+90
            while time.monotonic()<deadline:
                result=fn()
                if result:return result
                time.sleep(.2)
            self.fail("Timed out waiting for paired worker")
        proc=subprocess.Popen([sys.executable,"-m","trinity","worker","--config",str(path)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            wait_for(lambda:any(n["id"]==conf["node"] and n["online"] for n in self.admin.get("/api/nodes")))
            jid=self.admin.post("/api/jobs",{"node":conf["node"],"profile":"cpu_benchmark"})["id"]
            wait_for(lambda:self.admin.get("/api/jobs/"+jid)["state"]=="succeeded")
            proc.terminate();proc.wait(timeout=10)
            # Same saved identity reconnects, not a new node.
            previous=next(n["last_seen"] for n in self.admin.get("/api/nodes") if n["id"]==conf["node"])
            proc=subprocess.Popen([sys.executable,"-m","trinity","worker","--config",str(path)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            wait_for(lambda:any(n["id"]==conf["node"] and n["last_seen"]>previous for n in self.admin.get("/api/nodes")))
        finally:
            if proc.poll() is None:proc.terminate();proc.wait(timeout=10)
    def test_role_and_invite_fallback(self):
        from trinity.network import choose
        self.pair.endpoint="https://127.0.0.1:1"
        route=f"https://127.0.0.1:{self.worker.server_port}"
        code=self.admin.post("/api/pair/invite",{"role":"Worker","relay":route})["code"]
        conf=redeem(code,"Desktop")
        self.assertEqual(choose(conf)[0],route)
        self.admin.post("/api/pair/configure",{"node":conf["node"],"label":"Laptop","role":"Gateway"})
        c=Client(route,conf["token"],conf["tls_pin"])
        response=c.post("/v1/heartbeat",{"inventory":{},"telemetry":{},"profiles":[]})
        self.assertEqual(response["role"],"Gateway")
        self.assertTrue(any(n["label"]=="Laptop" for n in self.admin.get("/api/nodes")))
        with self.assertRaises(TrinityError):
            self.admin.post("/api/pair/configure",{"node":"host","label":"x","role":"Worker"})
    def test_loopback_demo_cannot_issue(self):
        self.assertFalse(Pairing(self.store,{"loopback_demo":True}).enabled)
        with self.assertRaises(TrinityError):Pairing(self.store,{"loopback_demo":True}).issue("Worker")

if __name__=="__main__":unittest.main()
