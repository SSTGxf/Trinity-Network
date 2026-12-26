"""Single-use, short-lived invitations bound to an explicitly trusted TLS pin."""
import base64
import hashlib
import ipaddress
import json
import secrets
import ssl
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from .common import Client, TrinityError, token_ok, valid_sha

ROLES = {"Gateway", "Worker"}

def private_endpoint(value):
    try:
        u = urlsplit(value)
        ip = ipaddress.IPv4Address(u.hostname)
        port = u.port
        if (u.scheme != "https" or not (ip.is_private or ip.is_link_local) or
            ip.is_unspecified or ip.is_multicast or ip.is_reserved or not port or
            u.username or u.password or u.path not in ("", "/") or u.query or u.fragment):
            raise ValueError
        return f"https://{ip}:{port}"
    except (TypeError, ValueError):
        raise TrinityError("Enter a private IPv4 HTTPS endpoint with port (e.g. https://192.168.1.20:8766)")

def encode_invite(payload):
    return "TRN2-" + base64.urlsafe_b64encode(json.dumps(payload,separators=(",",":")).encode()).decode().rstrip("=")

def parse_invite(code):
    try:
        code=code.strip()
        if not code.startswith("TRN2-") or len(code)>2048: raise ValueError
        raw=code[5:]
        p=json.loads(base64.urlsafe_b64decode(raw+"="*((-len(raw))%4)))
        if not isinstance(p,dict) or set(p)-{"relay"}!={"endpoint","pin","secret"}: raise ValueError
        p["endpoint"]=private_endpoint(p["endpoint"])
        if "relay" in p: p["relay"]=private_endpoint(p["relay"])
        valid_sha(p["pin"])
        if not isinstance(p["secret"],str) or len(p["secret"])<32 or len(p["secret"])>128: raise ValueError
        return p
    except (ValueError,TypeError,KeyError,TrinityError):
        raise TrinityError("Invalid Trinity invitation; copy the complete TRN2 code.")

def redeem(code, label, endpoint=None):
    p=parse_invite(code)
    route=private_endpoint(endpoint) if endpoint else p["endpoint"]
    if p.get("relay") and not endpoint:
        # Probe the pinned certificate before sending the one-use secret.
        import socket
        u=urlsplit(route)
        try:
            ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname=False
            ctx.verify_mode=ssl.CERT_NONE
            with socket.create_connection((u.hostname,u.port),timeout=2) as sock:
                with ctx.wrap_socket(sock,server_hostname=u.hostname) as tls:
                    if not token_ok(hashlib.sha256(tls.getpeercert(True)).hexdigest(),p["pin"]):
                        raise OSError("Unexpected certificate")
        except OSError:
            route=private_endpoint(p["relay"])
    client=Client(route,p["secret"],p["pin"],timeout=12)
    result=client.post("/v2/pair",{"label":label})
    return {"node":result["node"],"role":result["role"],"endpoint":route,"host_endpoint":p["endpoint"],
            "fallback":p.get("relay"),"token":result["token"],"tls_pin":p["pin"],"profiles":{}}

class Pairing:
    def __init__(self,store,config):
        self.store=store
        self.lock=threading.RLock()
        self.invites={}
        self.enabled=bool(config.get("pairing_enabled") and config.get("tls") and not config.get("loopback_demo"))
        if self.enabled:
            self.endpoint=private_endpoint(f"https://{config['worker_bind']}:{config.get('worker_port',8766)}")
            self.pin=hashlib.sha256(ssl.PEM_cert_to_DER_cert(Path(config["tls"]["cert"]).read_text())).hexdigest()
    def prune(self):
        now=time.monotonic()
        self.invites={k:v for k,v in self.invites.items() if v[0]>now}
    def issue(self,role,relay=None):
        if not self.enabled: raise TrinityError("Pairing requires a TLS-enabled LAN host; see LAN setup.")
        if role not in ROLES: raise TrinityError("Choose Gateway or Worker")
        with self.lock:
            self.prune()
            if len(self.invites)>=16: raise TrinityError("Too many active invitations; wait or clear them.")
            extra={"relay":private_endpoint(relay)} if relay and role=="Worker" else {}
            secret=secrets.token_urlsafe(32)
            self.invites[hashlib.sha256(secret.encode()).hexdigest()]=(time.monotonic()+600,role)
            return {"code":encode_invite({"endpoint":self.endpoint,"pin":self.pin,"secret":secret,**extra}),"expires_in":600,"role":role}
    def clear(self):
        with self.lock:
            self.invites.clear()
            return {"cleared":True}
    def redeem(self,secret,label):
        if not self.enabled: raise TrinityError("Pairing unavailable")
        if not isinstance(secret,str) or not 32<=len(secret)<=128: raise TrinityError("Invalid or expired invitation")
        if not isinstance(label,str) or not 1<=len(label.strip())<=80 or any(ord(c)<32 for c in label): raise TrinityError("Invalid device label")
        key=hashlib.sha256(secret.encode()).hexdigest()
        with self.lock:
            self.prune()
            v=self.invites.get(key)
            if not v: raise TrinityError("Invalid or expired invitation")
            node="device-"+uuid.uuid4().hex[:16]
            token=secrets.token_urlsafe(32)
            self.store.register(node,label.strip(),v[1],token)
            del self.invites[key]
            return {"node":node,"role":v[1],"token":token}
