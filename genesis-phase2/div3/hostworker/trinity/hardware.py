"""Measured inventory. Unsupported readings are null, not invented."""
import json
import os
import platform
import shutil
import subprocess
import socket

def run(args,timeout=8):
    try:
        return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace", timeout=timeout, check=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0).stdout.strip()
    except (OSError,subprocess.SubprocessError): return None

def ps_json(script):
    result=run(["powershell.exe","-NoProfile","-NonInteractive","-Command",script])
    try: return json.loads(result) if result else None
    except ValueError: return None

def inventory():
    info={"hostname":socket.gethostname(),"os":platform.platform(),"cpu":platform.processor() or platform.machine(),"logical_cpus":os.cpu_count(),"physical_cores":None,"ram_bytes":None,"gpus":[],"monitors":None,"interfaces":None}
    if os.name=="nt":
        w=ps_json("$p=@(Get-CimInstance Win32_Processor); $c=Get-CimInstance Win32_ComputerSystem; $g=@(Get-CimInstance Win32_VideoController | Select-Object Name,DriverVersion,PNPDeviceID); @{cpu=($p.Name -join '; '); cores=($p | Measure-Object NumberOfCores -Sum).Sum; ram=$c.TotalPhysicalMemory; gpu=$g} | ConvertTo-Json -Compress -Depth 4")
        if isinstance(w,dict):
            info.update(cpu=w.get("cpu") or info["cpu"],physical_cores=w.get("cores"),ram_bytes=w.get("ram"))
            info["gpus"]=[{"name":g.get("Name"),"driver":g.get("DriverVersion"),"device_id":g.get("PNPDeviceID"),"vram_bytes":None} for g in (w.get("gpu") or []) if isinstance(g,dict)]
    else:
        try:
            rows=open("/proc/cpuinfo",encoding="utf-8").read().splitlines()
            info["cpu"]=next((r.split(":",1)[1].strip() for r in rows if r.startswith("model name")),info["cpu"])
            mem=open("/proc/meminfo",encoding="utf-8").read().splitlines()
            info["ram_bytes"]=int(next(r.split()[1] for r in mem if r.startswith("MemTotal:")))*1024
        except (OSError,StopIteration,ValueError): pass
    if os.name=="nt":
        displays=ps_json("Add-Type -AssemblyName System.Windows.Forms; @([System.Windows.Forms.Screen]::AllScreens | ForEach-Object { @{name=$_.DeviceName; primary=$_.Primary; width=$_.Bounds.Width; height=$_.Bounds.Height; x=$_.Bounds.X; y=$_.Bounds.Y} }) | ConvertTo-Json -Compress")
        if isinstance(displays,dict): displays=[displays]
        if isinstance(displays,list): info["monitors"]=displays
        net=ps_json("@(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {$_.IPAddress -ne '127.0.0.1'} | Select-Object InterfaceAlias,IPAddress,PrefixLength) | ConvertTo-Json -Compress")
        if isinstance(net,dict): net=[net]
        if isinstance(net,list): info["interfaces"]=net
    nvidia=run(["nvidia-smi","--query-gpu=name,memory.total,driver_version","--format=csv,noheader,nounits"])
    if nvidia:
        for row in nvidia.splitlines():
            parts=[x.strip() for x in row.split(",")]
            if len(parts)!=3: continue
            name,mem,driver=parts
            try: vram=int(mem)*1024*1024
            except ValueError: vram=None
            match=next((g for g in info["gpus"] if g["name"] and name.lower() in g["name"].lower()),None)
            if match: match.update(vram_bytes=vram,driver=driver)
            else: info["gpus"].append({"name":name,"vram_bytes":vram,"driver":driver})
    if os.name=="nt":
        cards=windows_adapters()
        for gpu in info["gpus"]:
            matches=[c for c in cards if c["name"]==gpu["name"]]
            if len(matches)==1 and not gpu.get("vram_bytes"):
                gpu["vram_bytes"]=matches[0].get("vram_bytes")
    return info

def telemetry():
    tel={"cpu_percent":None,"memory_percent":None,"gpus":[]}
    if os.name=="nt":
        w=ps_json("$p=Get-CimInstance Win32_Processor; $o=Get-CimInstance Win32_OperatingSystem; @{cpu=($p | Measure-Object LoadPercentage -Average).Average; mem=100*(1-$o.FreePhysicalMemory/$o.TotalVisibleMemorySize)} | ConvertTo-Json -Compress")
        if isinstance(w,dict): tel.update(cpu_percent=w.get("cpu"),memory_percent=w.get("mem"))
    nvidia=run(["nvidia-smi","--query-gpu=name,utilization.gpu,temperature.gpu,clocks.gr,memory.used","--format=csv,noheader,nounits"],timeout=5)
    if nvidia:
        for row in nvidia.splitlines():
            fields=[x.strip() for x in row.split(",")]
            if len(fields)!=5: continue
            values=[]
            for v in fields[1:]:
                try: values.append(float(v))
                except ValueError: values.append(None)
            tel["gpus"].append(dict(zip(("name","utilization","temperature_c","clock_mhz","memory_used_mib"),[fields[0],*values])))
    if os.name=="nt":
        names={g["name"] for g in tel["gpus"]}
        tel["gpus"].extend(g for g in windows_adapters() if g.get("name") not in names)
    return tel

def windows_adapters():
    # Match Windows performance counters to PCI inventory via adapter LUID.
    script=r"""
    $engines=Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine -ErrorAction SilentlyContinue
    $mem=Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUAdapterMemory -ErrorAction SilentlyContinue
    $cards=foreach($d in Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}' -ErrorAction SilentlyContinue) {
      $a=Get-ItemProperty $d.PSPath -ErrorAction SilentlyContinue
      if(!$a.DriverDesc){continue}
      $usage=$null
      $used=$null
      if($a.AdapterLuid -is [byte[]] -and $a.AdapterLuid.Length -eq 8){
        $key='luid_0x{0:x8}_0x{1:x8}' -f [BitConverter]::ToUInt32($a.AdapterLuid,4),[BitConverter]::ToUInt32($a.AdapterLuid,0)
        $loads=$engines | Where-Object {$_.Name -like "*$key*"} | Group-Object {$_.Name -replace '^pid_[0-9]+_',''} | ForEach-Object {($_.Group | Measure-Object UtilizationPercentage -Sum).Sum}
        if($null -ne $loads){$usage=[Math]::Min(100.0,[double](($loads|Measure-Object -Maximum).Maximum))}
        $m=$mem|Where-Object {$_.Name -like "*$key*"}|Select-Object -First 1
        if($m){$used=$m.DedicatedUsage/1MB}
      }
      @{name=$a.DriverDesc; vram_bytes=$a.'HardwareInformation.qwMemorySize'; utilization=$usage; memory_used_mib=$used}
    }
    ConvertTo-Json -InputObject @($cards) -Compress
    """
    rows=ps_json(script)
    return rows if isinstance(rows,list) else []
