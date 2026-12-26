"""Trinity command line and safe configuration generator."""
import argparse
import hashlib
import json
import os
import secrets
import shutil
import ssl
import subprocess
import sys
from pathlib import Path
from . import __version__
from .common import Client, CHUNK, MAX_ARTIFACT, TrinityError, digest, encode, read_json, valid_id

def write(path,data):
    with path.open("x",encoding="utf-8") as f: json.dump(data,f,indent=2)
    try: path.chmod(0o600)
    except OSError: pass

def init(args):
    if not args.loopback and (not args.host_ip or (not args.gateway_ip and not args.pairing)): raise TrinityError("LAN setup requires --host-ip and --gateway-ip")
    dest=Path(args.directory).resolve()
    dest.mkdir(parents=True,exist_ok=True)
    if any(dest.iterdir()): raise TrinityError("Use a new empty configuration directory")
    names={"host":{"label":"Ryzen 7 3800X / RX 5700 XT","role":"Host"},"gateway":{"label":"i7-7700HQ / GTX 1060 3GB","role":"Gateway"},"worker":{"label":"i7-4790 / GTX 570","role":"Worker"}}
    if args.pairing:
        if args.loopback: raise TrinityError("Pairing is LAN TLS only")
        from .pairing import private_endpoint
        private_endpoint(f"https://{args.host_ip}:8766")
        names={"host":names["host"]}
    for conf in names.values(): conf["token"]=secrets.token_urlsafe(32)
    admin=secrets.token_urlsafe(32)
    cert=dest/"host-cert.pem"; key=dest/"host-key.pem"; tls=None; pin=None
    if not args.loopback:
        openssl=shutil.which("openssl")
        if not openssl and os.name=="nt":
            candidates=[Path(os.environ.get("ProgramFiles",r"C:\Program Files"))/"Git"/"usr"/"bin"/"openssl.exe",Path(os.environ.get("LOCALAPPDATA",""))/"Programs"/"Git"/"usr"/"bin"/"openssl.exe"]
            openssl=next((str(p) for p in candidates if p.is_file()),None)
        if not openssl: raise TrinityError("OpenSSL required for LAN setup (Git for Windows includes it). Use --loopback for local simulation.")
        subprocess.run([openssl,"req","-x509","-newkey","rsa:2048","-sha256","-days","365","-nodes","-subj","/CN=Trinity Network","-keyout",str(key),"-out",str(cert)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        key.chmod(0o600)
        pin=hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
        tls={"cert":str(cert),"key":str(key)}
    host_ip="127.0.0.1" if args.loopback else args.host_ip
    if not host_ip: raise TrinityError("Provide --host-ip for LAN setup")
    if not args.loopback and not args.gateway_ip and not args.pairing: raise TrinityError("Provide --gateway-ip (laptop Ethernet address)")
    protocol="http" if args.loopback else "https"
    cfg={"admin_token":admin,"nodes":names,"data_dir":str(dest/"data"),"control_port":8765,"worker_bind":host_ip,"worker_port":8766,"tls":tls,"loopback_demo":args.loopback,"pairing_enabled":args.pairing}
    write(dest/"host.json",cfg)
    for node,c in names.items():
        ip=(args.gateway_ip if node=="worker" and not args.loopback else host_ip)
        write(dest/f"{node}-worker.json",{"node":node,"endpoint":f"{protocol}://{ip}:8766","token":c["token"],"tls_pin":pin,"work_dir":f"trinity-runs-{node}","profiles":{}})
    if not args.loopback and not args.pairing: write(dest/"gateway-relay.json",{"bind":args.gateway_ip,"port":8766,"upstream":host_ip,"upstream_port":8766})
    (dest/"staging").mkdir()
    write(dest/"control.json",{"admin_token":admin,"control_endpoint":"http://127.0.0.1:8765","staging_dir":str(dest/"staging")})
    print(f"Configuration generated in {dest}. Keep credentials private. Start host and each worker from repository root.")
    print("Dashboard token is in control.json; do not copy host.json, control.json or host-key.pem to workers.")
from .common import upload_file as upload

def main():
    p=argparse.ArgumentParser(prog="trinity"); p.add_argument("--version",action="version",version=__version__)
    sub=p.add_subparsers(dest="command",required=True)
    q=sub.add_parser("demo",help="Start the host and all three local simulated workers"); q.add_argument("--config-dir",default="trinity-config"); q.add_argument("--timeout",type=int,default=90); q.add_argument("--no-browser",action="store_true"); q.add_argument("--check",action="store_true",help="Run a benchmark on each worker and exit")
    q=sub.add_parser("init"); q.add_argument("directory"); q.add_argument("--loopback",action="store_true"); q.add_argument("--host-ip"); q.add_argument("--gateway-ip"); q.add_argument("--pairing",action="store_true")
    q=sub.add_parser("lan",help="Start the local host and enable LAN pairing"); q.add_argument("--host-ip",required=True); q.add_argument("--config-dir",default="trinity-config-lan"); q.add_argument("--no-browser",action="store_true"); q.add_argument("--timeout",type=int,default=90)
    sub.add_parser("agent",help="Open the pairing agent")
    for name in ("host","worker","relay","mcp","nodes","jobs","logs","submit","result","cancel","upload"):
        q=sub.add_parser(name); q.add_argument("--config",required=True)
        if name=="submit": q.add_argument("node"); q.add_argument("profile"); q.add_argument("--artifact")
        if name in ("result","cancel"): q.add_argument("id")
        if name=="upload": q.add_argument("file")
    args=p.parse_args()
    try:
        if args.command=="init": return init(args)
        if args.command=="demo":
            from .demo import launch
            return launch(args)
        if args.command=="lan":
            from .lan import launch
            return launch(args)
        if args.command=="agent":
            from .agent import main as agent_main
            return agent_main([])
        conf=read_json(args.config)
        if args.command=="host":
            from .host import serve
            return serve(conf)
        if args.command=="worker":
            from .worker import Worker
            return Worker(conf).run()
        if args.command=="relay":
            from .relay import serve
            return serve(conf)
        if args.command=="mcp":
            from .mcp import serve
            return serve(conf)
        client=Client(conf.get("control_endpoint","http://127.0.0.1:8765"),conf["admin_token"])
        action=args.command
        if action in ("nodes","jobs","logs"): result=client.get("/api/"+action)
        elif action=="submit": result=client.post("/api/jobs",{"node":args.node,"profile":args.profile,"artifact":args.artifact})
        elif action=="result": result=client.get("/api/jobs/"+valid_id(args.id))
        elif action=="cancel": result=client.post("/api/jobs/cancel",{"id":args.id})
        elif action=="upload": result=upload(client,args.file)
        print(json.dumps(result,indent=2,ensure_ascii=False))
    except (TrinityError,OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        print(f"Trinity: {exc}",file=sys.stderr); return 1
if __name__=="__main__": sys.exit(main())
