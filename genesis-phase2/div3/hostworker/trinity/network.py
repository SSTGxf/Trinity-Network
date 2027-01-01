"""Passive Windows LAN observations and authenticated route measurements."""
import ipaddress
import os
import re
import time
from .hardware import ps_json
from .common import Client, decode
from .pairing import private_endpoint

SCRIPT = r"""
$names=@{}
Get-DnsClientCache -ErrorAction SilentlyContinue | Where-Object {$_.Type -eq 1} | ForEach-Object {$names[[string]$_.Data]=$_.Entry}
$rows=foreach ($p in Get-NetConnectionProfile | Where-Object {$_.NetworkCategory -eq 'Private'}) {
  $idx=$p.InterfaceIndex
  $ips=@(Get-NetIPAddress -InterfaceIndex $idx -AddressFamily IPv4)
  foreach($ip in $ips) {
    $near=@(Get-NetNeighbor -InterfaceIndex $idx -AddressFamily IPv4 |
      Where-Object {$_.State -in 'Reachable','Stale','Delay','Probe'} |
      Select-Object -First 64 IPAddress,LinkLayerAddress,@{n='state';e={[string]$_.State}},@{n='name';e={$names[[string]$_.IPAddress]}})
    @{alias=$p.InterfaceAlias; ip=$ip.IPAddress; prefix=$ip.PrefixLength; peers=$near}
  }
}
ConvertTo-Json -InputObject @($rows) -Compress -Depth 5
"""

def neighbors(rows):
    result={}
    local={r.get("ip") for r in rows}
    for r in rows:
        try:
            net=ipaddress.IPv4Network(f"{r['ip']}/{r['prefix']}",strict=False)
        except (KeyError,ValueError):
            continue
        for peer in r.get("peers") or []:
            try:
                addr=ipaddress.IPv4Address(peer.get("IPAddress"))
            except ValueError:
                continue
            mac=str(peer.get("LinkLayerAddress")).upper().replace(":","-")
            if (not addr.is_private or addr.is_loopback or addr.is_multicast or addr not in net
                or addr in (net.network_address,net.broadcast_address) or str(addr) in local
                or not re.fullmatch(r"[0-9A-F]{2}(-[0-9A-F]{2}){5}",mac)
                or int(mac[:2],16)&1 or mac=="00-00-00-00-00-00"):
                continue
            if mac in result and result[mac]["state"]=="Reachable": continue
            result[mac]=dict(ip=str(addr),mac=mac,name=str(peer.get("name") or "")[:64],
                             interface=str(r.get("alias",""))[:48],state=peer.get("state"))
    return list(result.values())[:40]

def snapshot():
    rows=ps_json(SCRIPT) if os.name=="nt" else []
    if not isinstance(rows,list): return None
    return {"local":[r["ip"] for r in rows],"peers":neighbors(rows),"sampled":time.time()}

def measure(url,conf):
    client=Client(private_endpoint(url),conf["token"],conf["tls_pin"],timeout=3)
    start=time.perf_counter()
    client.get("/v1/ping")
    mid=time.perf_counter()
    size=len(decode(client.get("/v1/probe")["data"]))
    end=time.perf_counter()
    return {"url":url,"ms":round((mid-start)*1000,2),
            "mbps":round(size*8/max(end-mid,.000001)/1e6,2),"at":time.time()}

def choose(conf,probe=measure):
    paths=[]
    for url in dict.fromkeys([conf.get("host_endpoint"),conf["endpoint"],conf.get("fallback")]):
        if not url: continue
        try: paths.append(probe(url,conf))
        except Exception: paths.append({"url":url,"unavailable":True})
    return next((p["url"] for p in paths if not p.get("unavailable")),None),paths
