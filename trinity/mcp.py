"""Local stdio MCP server. Operators configure a control token out of band."""
import json
import sys
from pathlib import Path
from .common import Client, TrinityError, upload_file

def obj(properties=None,required=None):
    return {"type":"object","properties":properties or {},"required":required or [],"additionalProperties":False}
S={"type":"string"}
TOOLS={
 "list_nodes":("List actual registered nodes, online state, telemetry and approved profiles.",obj()),
 "get_hardware":("Get one node's reported hardware inventory.",obj({"node":S},["node"])),
 "get_telemetry":("Get one node's last reported telemetry (may be stale).",obj({"node":S},["node"])),
 "deploy_build":("Upload a file already placed by the operator in the approved staging directory. Returns a verified artifact ID; does not execute it.",obj({"filename":S},["filename"])),
 "list_jobs":("List recent job states.",obj()),
 "run_job":("Queue a locally approved profile on one online node. No arbitrary commands.",obj({"node":S,"profile":S,"artifact":S},["node","profile"])),
 "run_parallel":("Queue up to 16 independent approved jobs; reports per-job errors.",obj({"jobs":{"type":"array","minItems":1,"maxItems":16,"items":obj({"node":S,"profile":S,"artifact":S},["node","profile"])}},["jobs"])),
 "get_results":("Read one result including bounded stdout/stderr.",obj({"id":S},["id"])),
 "stop_job":("Request cancellation of a queued or running job.",obj({"id":S},["id"])),
 "benchmark_network":("Queue an authenticated application-level network benchmark.",obj({"node":S},["node"])),
 "audit_logs":("Read recent audit events.",obj()),
}
def invoke(client,name,args,staging=None):
    if name not in TOOLS: raise TrinityError("Unknown tool")
    schema=TOOLS[name][1]
    if not isinstance(args,dict) or set(args)-set(schema["properties"]) or not set(schema["required"])<=set(args): raise TrinityError("Invalid tool arguments")
    if name=="deploy_build":
        if not staging: raise TrinityError("No operator staging directory configured")
        name=args["filename"]
        if not isinstance(name,str) or not name or name in (".","..") or any(c in name for c in "/\\:"):
            raise TrinityError("Use a staging-directory filename, not a path")
        root=Path(staging).resolve()
        path=root/name
        if not path.is_file() or path.is_symlink() or path.resolve().parent!=root: raise TrinityError("File not in approved staging directory")
        return upload_file(client,path)
    if name=="list_nodes": return client.get("/api/nodes")
    if name in ("get_hardware","get_telemetry"):
        for n in client.get("/api/nodes"):
            if n["id"]==args["node"]:
                return {"node":n["id"],"online":n["online"],"last_seen":n["last_seen"],"data":n["inventory" if name=="get_hardware" else "telemetry"]}
        raise TrinityError("Unknown node")
    if name=="list_jobs": return client.get("/api/jobs")
    if name=="run_job": return client.post("/api/jobs",args)
    if name=="run_parallel":
        jobs=args["jobs"]
        if not isinstance(jobs,list) or not 1<=len(jobs)<=16: raise TrinityError("Expected 1–16 jobs")
        result=[]
        for item in jobs:
            try: result.append(invoke(client,"run_job",item,staging))
            except Exception as exc: result.append({"error":str(exc)})
        return result
    if name=="get_results":
        from .common import valid_id
        return client.get("/api/jobs/"+valid_id(args["id"]))
    if name=="stop_job": return client.post("/api/jobs/cancel",args)
    if name=="benchmark_network": return client.post("/api/jobs",{"node":args["node"],"profile":"network_benchmark"})
    if name=="audit_logs": return client.get("/api/logs")

def dispatch(client,message,staging=None):
    if not isinstance(message,dict): return {"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":"Invalid request"}}
    if "id" not in message: return None # initialized / notifications
    mid=message["id"]; method=message.get("method"); params=message.get("params") or {}
    response={"jsonrpc":"2.0","id":mid}
    try:
        if method=="initialize":
            version=params.get("protocolVersion")
            result={"protocolVersion":version if version in ("2024-11-05","2025-03-26","2025-06-18","2025-11-25") else "2024-11-05","capabilities":{"tools":{"listChanged":False}},"serverInfo":{"name":"trinity-network","version":"0.1.0"}}
        elif method=="ping": result={}
        elif method=="tools/list": result={"tools":[{"name":n,"description":v[0],"inputSchema":v[1]} for n,v in TOOLS.items()]}
        elif method=="tools/call":
            try: result={"content":[{"type":"text","text":json.dumps(invoke(client,params.get("name"),params.get("arguments",{}),staging),ensure_ascii=False)}]}
            except Exception as exc: result={"isError":True,"content":[{"type":"text","text":str(exc)}]}
        else:
            response["error"]={"code":-32601,"message":"Method not found"}; return response
        response["result"]=result
    except Exception: response["error"]={"code":-32602,"message":"Invalid params"}
    return response
def serve(config):
    client=Client(config.get("control_endpoint","http://127.0.0.1:8765"),config["admin_token"])
    for line in sys.stdin:
        try: response=dispatch(client,json.loads(line),config.get("staging_dir"))
        except ValueError: response={"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":"Parse error"}}
        if response is not None: print(json.dumps(response,ensure_ascii=False),flush=True)
