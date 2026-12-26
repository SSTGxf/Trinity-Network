"""Two HTTP surfaces: local operator UI and authenticated worker transport."""
import json
import logging
import sys
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from .common import CHUNK, MAX_BODY, TrinityError, encode, integer, loopback, token_ok, valid_id
from .store import Store
from .pairing import Pairing
from . import __version__

WEB = Path(__file__).parent / "web"
class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32
    def __init__(self,*args,**kwargs):
        self.slots=threading.BoundedSemaphore(32)
        self.tls_context=None
        super().__init__(*args,**kwargs)
    def process_request(self,request,address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request); return
        try: super().process_request(request,address)
        except BaseException:
            self.slots.release(); raise
    def process_request_thread(self,request,address):
        try:
            if self.tls_context:
                try: request=self.tls_context.wrap_socket(request,server_side=True)
                except (OSError,ssl.SSLError): request.close(); return
            super().process_request_thread(request,address)
        finally: self.slots.release()
    def handle_error(self,request,address):
        if isinstance(sys.exc_info()[1],(ConnectionError,TimeoutError,ssl.SSLError)): return
        super().handle_error(request,address)
    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(15)
        return sock,addr

def make_server(address, store, config, worker=False, tls=None, pairing=None):
    if not worker and not loopback(address[0]): raise TrinityError("Control must bind loopback")
    if worker and not loopback(address[0]) and not tls: raise TrinityError("TLS required for network workers")
    class Handler(BaseHTTPRequestHandler):
        server_version = "Trinity/0.1"
        def log_message(self,*args):
            return
        def reply(self, status, result, content_type="application/json"):
            raw = json.dumps(result,ensure_ascii=False).encode("utf-8") if content_type=="application/json" else result
            self.send_response(status)
            self.send_header("Content-Type",content_type)
            self.send_header("Content-Length",str(len(raw)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("X-Frame-Options","DENY")
            self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            try: self.wfile.write(raw)
            except (BrokenPipeError,ConnectionResetError): pass
        def body(self):
            if self.headers.get("Transfer-Encoding"): raise TrinityError("Unsupported transfer encoding")
            try: length=int(self.headers.get("Content-Length","0"))
            except ValueError as exc: raise TrinityError("Invalid body size") from exc
            if not 0<=length<=MAX_BODY: raise TrinityError("Body too large")
            if self.headers.get_content_type()!="application/json": raise TrinityError("JSON required")
            try: data=json.loads(self.rfile.read(length))
            except (ValueError,UnicodeError) as exc: raise TrinityError("Invalid JSON") from exc
            if not isinstance(data,dict): raise TrinityError("JSON object required")
            return data
        def auth(self):
            header=self.headers.get("Authorization","")
            if not header.startswith("Bearer "): return None
            actual=header[7:]
            if worker:
                return store.authenticate(actual)
            return "operator" if token_ok(config["admin_token"],actual) else None
        def handle_api(self,method):
            route=urlsplit(self.path); p=route.path.rstrip("/") or "/"
            # Reject DNS rebinding and cross-origin browser requests on control.
            if not worker:
                host=self.headers.get("Host","")
                port=self.server.server_address[1]
                allowed={f"127.0.0.1:{port}",f"localhost:{port}"} | ({"127.0.0.1","localhost"} if port==80 else set())
                origin=self.headers.get("Origin")
                if host not in allowed or (origin and origin!="http://"+host):
                    self.reply(403,{"error":"Untrusted origin"}); return
                if method=="GET" and p in ("/","/app.js","/style.css"):
                    filename={"/":"index.html","/app.js":"app.js","/style.css":"style.css"}[p]
                    kind={"/":"text/html; charset=utf-8","/app.js":"text/javascript; charset=utf-8","/style.css":"text/css; charset=utf-8"}[p]
                    self.reply(200,(WEB/filename).read_bytes(),kind); return
            if worker and method=="POST" and p=="/v2/pair":
                if not tls or not pairing or not pairing.enabled:
                    self.reply(403,{"error":"Pairing requires LAN TLS"}); return
                try:
                    header=self.headers.get("Authorization","")
                    if not header.startswith("Bearer "): raise TrinityError("Invitation required")
                    self.reply(200,pairing.redeem(header[7:],self.body().get("label")))
                except (TrinityError,ValueError,TypeError) as exc: self.reply(400,{"error":str(exc)})
                return
            actor=self.auth()
            if actor is None: self.reply(401,{"error":"Unauthorized"}); return
            try:
                d=self.body() if method=="POST" else {}
                if worker:
                    if method=="POST" and p=="/v1/heartbeat": result=dict(store.heartbeat(actor,d),role=store.role(actor))
                    elif method=="POST" and p=="/v1/recover": result=store.recover(actor)
                    elif method=="POST" and p=="/v1/claim": result=store.claim(actor)
                    elif method=="POST" and p=="/v1/finish": result=store.finish(actor,d)
                    elif method=="GET" and p=="/v1/ping": result={"time":time.time()}
                    elif method=="GET" and p=="/v1/probe": result={"data":encode(b"x"*CHUNK)}
                    elif method=="POST" and p=="/v1/artifact/read": result=store.artifact_read(actor,d.get("job"),d.get("offset"))
                    else: self.reply(404,{"error":"Unknown worker endpoint"}); return
                else:
                    if method=="GET" and p=="/api/status": result={"version":__version__,"loopback_demo":bool(config.get("loopback_demo")),"pairing_enabled":bool(pairing and pairing.enabled)}
                    elif method=="POST" and p=="/api/pair/invite":
                        if not pairing: raise TrinityError("Pairing unavailable")
                        result=pairing.issue(d.get("role"),d.get("relay"))
                    elif method=="POST" and p=="/api/pair/clear":
                        if not pairing: raise TrinityError("Pairing unavailable")
                        result=pairing.clear()
                    elif method=="POST" and p=="/api/pair/configure": result=store.configure(d.get("node"),d.get("label"),d.get("role"))
                    elif method=="POST" and p=="/api/pair/revoke": result=store.revoke(d.get("node"))
                    elif method=="GET" and p=="/api/nodes": result=store.nodes()
                    elif method=="GET" and p=="/api/jobs": result=store.jobs()
                    elif method=="GET" and p.startswith("/api/jobs/"): result=store.jobs(p.split("/")[-1])
                    elif method=="GET" and p=="/api/logs": result=store.logs()
                    elif method=="POST" and p=="/api/jobs": result=store.submit(d)
                    elif method=="POST" and p=="/api/jobs/cancel": result=store.cancel(d.get("id"))
                    elif method=="POST" and p=="/api/artifacts/begin": result=store.artifact_begin(d)
                    elif method=="POST" and p=="/api/artifacts/chunk": result=store.artifact_chunk(d.get("id"),d)
                    elif method=="POST" and p=="/api/artifacts/finish": result=store.artifact_finish(d.get("id"))
                    else: self.reply(404,{"error":"Unknown control endpoint"}); return
                self.reply(200,result)
            except (TrinityError,TypeError,KeyError,ValueError) as exc:
                self.reply(400,{"error":str(exc)})
            except Exception:
                logging.exception("Request failed")
                self.reply(500,{"error":"Internal error; see host console"})
        def do_GET(self): self.handle_api("GET")
        def do_POST(self): self.handle_api("POST")
    server=Server(address,Handler)
    if tls:
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version=ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(tls["cert"],tls["key"])
        server.tls_context=context
    return server

def serve(config):
    tokens=[config["admin_token"], *[n["token"] for n in config["nodes"].values()]]
    if any(not isinstance(t,str) or len(t)<32 for t in tokens) or len(set(tokens))!=len(tokens):
        raise TrinityError("Generate distinct random credentials of at least 32 characters")
    store=Store(config["data_dir"],config["nodes"])
    pairing=Pairing(store,config)
    control=make_server(("127.0.0.1",config.get("control_port",8765)),store,config,pairing=pairing)
    try:
        worker=make_server((config.get("worker_bind","127.0.0.1"),config.get("worker_port",8766)),store,config,True,config.get("tls"),pairing=pairing)
    except Exception:
        control.server_close(); raise
    thread=threading.Thread(target=worker.serve_forever,daemon=True)
    thread.start()
    print(f"Trinity Control: http://127.0.0.1:{control.server_address[1]} | Worker: {worker.server_address}",flush=True)
    try: control.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        worker.shutdown(); worker.server_close(); control.server_close()
