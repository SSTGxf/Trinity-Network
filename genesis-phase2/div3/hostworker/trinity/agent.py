"""Interactive local agent: explicit pairing, optional gateway and user startup."""
import argparse
import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit
from .common import Client, TrinityError, read_json
from .pairing import redeem, private_endpoint
from .relay import make_relay
from .worker import Worker

def state_path():
    return Path(os.environ.get("LOCALAPPDATA",str(Path.home()/".local"/"share")))/"TrinityNetwork"/"agent.json"

def save(path, conf):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix(".tmp")
    with temp.open("w",encoding="utf-8") as f: json.dump(conf,f,indent=2)
    try: temp.chmod(0o600)
    except OSError: pass
    os.replace(temp,path)

def pair_device(path,code,label,endpoint=None):
    if path.exists(): raise TrinityError("An identity is already saved. Revoke and remove it before pairing again.")
    conf=redeem(code,label,endpoint)
    conf["work_dir"]=str(path.parent/"runs")
    save(path,conf)
    return conf

def relay_config(conf,bind):
    if conf.get("role")!="Gateway": raise TrinityError("Only a Gateway invitation can enable forwarding.")
    upstream=urlsplit(private_endpoint(conf["host_endpoint"]))
    local=ipaddress.IPv4Address(bind)
    if (not (local.is_private or local.is_link_local) or local.is_loopback or
        local.is_unspecified or local.is_reserved or local.is_multicast or str(local)==upstream.hostname):
        raise TrinityError("Enter the laptop's private Ethernet IPv4 address.")
    return {"bind":str(local),"port":8766,"upstream":upstream.hostname,"upstream_port":upstream.port}

def startup(enable):
    if os.name!="nt": raise TrinityError("User startup is Windows-only")
    import winreg
    key=r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,key,0,winreg.KEY_SET_VALUE) as reg:
        if enable:
            entry=Path(__file__).resolve().parents[1]/"agent_entry.py"
            argv=[sys.executable] if getattr(sys,"frozen",False) else ([sys.executable,str(entry)] if entry.is_file() else [sys.executable,"-m","trinity.agent"])
            winreg.SetValueEx(reg,"TrinityNetworkAgent",0,winreg.REG_SZ,subprocess.list2cmdline(argv+["--autostart"]))
        else:
            try: winreg.DeleteValue(reg,"TrinityNetworkAgent")
            except FileNotFoundError: pass

def main(argv=None):
    p=argparse.ArgumentParser(prog="TrinityAgent")
    p.add_argument("--autostart",action="store_true")
    args=p.parse_args(argv)
    import tkinter as tk
    from tkinter import ttk,messagebox
    path=state_path()
    root=tk.Tk(); root.title("Trinity Agent • 0.2.1"); root.geometry("690x540"); root.minsize(620,510)
    root.configure(bg="#091018")
    style=ttk.Style(root); style.theme_use("clam")
    style.configure("TFrame",background="#101c28")
    style.configure("TLabel",background="#101c28",foreground="#e8eff6",font=("Segoe UI",11))
    style.configure("Title.TLabel",font=("Segoe UI",20,"bold"),foreground="#43dec8")
    style.configure("TButton",font=("Segoe UI",10),padding=9)
    style.configure("TCheckbutton",background="#101c28",foreground="#e8eff6")
    frame=ttk.Frame(root,padding=22);frame.pack(fill="both",expand=True,padx=12,pady=12)
    ttk.Label(frame,text="TRINITY / AGENT",style="Title.TLabel").pack(anchor="w")
    ttk.Label(frame,text="Connect this PC to your private Trinity host.").pack(anchor="w",pady=(0,15))
    code=tk.StringVar(); label=tk.StringVar(value=socket.gethostname()); endpoint=tk.StringVar(); bind=tk.StringVar()
    status=tk.StringVar(value="Not connected"); startup_var=tk.BooleanVar(value=False)
    if os.name=="nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
                startup_var.set(bool(winreg.QueryValueEx(k,"TrinityNetworkAgent")[0]))
        except OSError: pass
    def field(title,var,secret=False):
        ttk.Label(frame,text=title).pack(anchor="w")
        e=ttk.Entry(frame,textvariable=var,show="*" if secret else "")
        e.pack(fill="x",pady=(2,10));return e
    code_entry=field("Invitation code (paste complete TRN2 code)",code,True)
    label_entry=field("Device name",label)
    endpoint_entry=field("Route override (optional, https://IP:8766)",endpoint)
    bind_entry=field("Gateway only: laptop Ethernet IPv4 (optional)",bind)
    buttons=ttk.Frame(frame);buttons.pack(fill="x",pady=4)
    ttk.Label(frame,textvariable=status,wraplength=610).pack(anchor="w",pady=(8,0))
    agent=None; relay=None; thread=None; busy=False; closing=False
    def set_busy(v):
        nonlocal busy
        busy=v
        connect_btn.configure(state="disabled" if v else "normal")
        disconnect_btn.configure(state="normal" if v else "disabled")
    def stop_agent():
        nonlocal agent,relay
        if agent: agent.cancel.set();agent.stop.set()
        if relay: relay.shutdown();relay.server_close();relay=None
    def finished(message):
        nonlocal agent
        agent=None
        set_busy(False);status.set(message)
    def work(values):
        nonlocal agent,relay
        try:
            invite,name,route,eth=values
            if path.exists():
                conf=read_json(path)
                if route: conf["endpoint"]=private_endpoint(route)
            else:
                conf=pair_device(path,invite,name,route or None)
            if path.exists() and conf.get("role") and eth and conf["role"]!="Gateway":
                raise TrinityError("Promote in Nodes, resume without Ethernet first to sync, then disconnect and set Ethernet.")
            if eth:
                conf["relay"]=relay_config(conf,eth)
            elif conf.get("role")=="Gateway":
                conf.pop("relay",None)
            save(path,conf)
            if closing: return
            if conf.get("relay"):
                relay=make_relay(conf["relay"])
                threading.Thread(target=relay.serve_forever,daemon=True).start()
            agent=Worker(conf)
            if closing: return
            root.after(0,lambda: status.set("Agent running • waiting for authenticated heartbeat; reconnects automatically."))
            agent.run()
            root.after(0,lambda:finished("Stopped. Saved identity can reconnect."))
        except Exception as exc:
            msg=str(exc)
            root.after(0,lambda:finished("Connection error: "+msg))
        finally:
            if relay:
                relay.shutdown();relay.server_close();relay=None
    def connect():
        nonlocal thread
        if busy:return
        if not path.exists() and not code.get().strip():
            status.set("Paste an invitation from Trinity Control first.");return
        values=(code.get(),label.get(),endpoint.get().strip(),bind.get().strip())
        code.set("");set_busy(True);status.set("Connecting — TLS verification and hardware detection...")
        thread=threading.Thread(target=work,args=(values,),daemon=True);thread.start()
    def disconnect():
        if agent:
            agent.cancel.set();agent.stop.set();status.set("Stopping...")
        else: status.set("Connection is still starting; wait or close the window.")
    def forget():
        if busy:return
        if path.exists() and messagebox.askyesno("Forget identity","Revoke this device in Trinity Control first. Remove its locally saved credentials?"):
            path.unlink();status.set("Identity removed. Paste a new invitation.");code_entry.configure(state="normal")
    def update_startup():
        try:startup(startup_var.get())
        except Exception as exc:status.set(str(exc))
    connect_btn=ttk.Button(buttons,text="Connect / resume",command=connect);connect_btn.pack(side="left")
    disconnect_btn=ttk.Button(buttons,text="Disconnect",command=disconnect,state="disabled");disconnect_btn.pack(side="left",padx=8)
    ttk.Button(buttons,text="Forget identity",command=forget).pack(side="left")
    ttk.Checkbutton(frame,text="Start agent when I sign in to Windows",variable=startup_var,command=update_startup).pack(anchor="w",pady=8)
    def show_saved():
        if path.exists():
            try:
                conf=read_json(path);endpoint.set(conf["endpoint"]);bind.set(conf.get("relay",{}).get("bind",""))
                status.set("Saved "+conf.get("role","Worker")+" identity • ready to resume")
            except Exception as exc:status.set("Invalid saved configuration: "+str(exc))
    def poll_status():
        if agent and busy:
            if agent.connected and agent.role in ("Gateway","Worker") and agent.role!=agent.conf.get("role"):
                agent.conf["role"]=agent.role
                if agent.role=="Worker":
                    agent.conf.pop("relay",None)
                    bind.set("")
                    if relay: disconnect()
                save(path,agent.conf)
            age=__import__("time").monotonic()-agent.last_ok
            status.set(("Connected • " if agent.connected and age<15 else "Reconnecting • ")+agent.node)
        root.after(1500,poll_status)
    def close():
        nonlocal closing
        closing=True
        if busy and agent and agent.active and not messagebox.askyesno("Stop active job","A job is running. Cancel it and close the agent?"):
            closing=False;return
        if agent:agent.cancel.set();agent.stop.set()
        root.destroy()
    root.protocol("WM_DELETE_WINDOW",close)
    show_saved();root.after(1500,poll_status)
    if args.autostart and path.exists():root.after(200,connect)
    root.mainloop()
    return 0

if __name__=="__main__":sys.exit(main())
