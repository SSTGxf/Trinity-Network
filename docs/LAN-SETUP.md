# Physical LAN setup — Windows

## 1. Determine addresses
On the Ryzen host and laptop, run `ipconfig` in PowerShell. Identify:
- **HOST_IP:** Ryzen IP reachable by the laptop.
- **GATEWAY_ETHERNET_IP:** laptop IP on the direct Ethernet link to the i7-4790.

Do not assume RDP implies route reachability. On the laptop, `Test-NetConnection HOST_IP -Port 8766` should succeed after the host starts. On the desktop, test the laptop Ethernet IP similarly after the relay starts. Use static/reserved private IPs where possible. Do not expose TCP 8766 to the internet.

## 2. Generate a fresh configuration on Ryzen
Install Python 3.10+ and OpenSSL. Git for Windows includes OpenSSL in its installation's `usr/bin` directory; add that directory to your current PATH if needed. Confirm `openssl version`. From the Trinity repository root:

```powershell
py -3 -m trinity init trinity-config-lan --host-ip HOST_IP --gateway-ip GATEWAY_ETHERNET_IP
```

Replace the placeholders with actual IPv4 addresses. This creates a private TLS key, self-signed certificate, distinct random tokens, certificate pin, operator config and worker configs. Keep the host key and operator token private. If replacing the certificate, regenerate/update every worker pin manually via a trusted channel. Never push the generated configuration into GitHub.

Add your custom config directory to local Git ignore if necessary. Host configuration paths refer to where the files were generated; if moving the directory, update the absolute paths. Protect config directories with Windows filesystem permissions.

## 3. Copy only the correct files
Install Python and clone/copy the repository on the laptop and desktop. Transfer the files over your existing trusted RDP/Ethernet channel:

| Destination | Config files |
| --- | --- |
| Ryzen | All generated configs remain here |
| Laptop | `gateway-worker.json`, `gateway-relay.json` |
| i7-4790 desktop | `worker-worker.json` |

Do not copy `host.json`, `host-key.pem` or `control.json` to the secondary machines. Each node credential is independent. Run one worker process per credential. Keep job directories under a local least-privilege Windows account.

Start host on Ryzen:
```powershell
py -3 -m trinity host --config trinity-config-lan/host.json
py -3 -m trinity worker --config trinity-config-lan/host-worker.json
```
Use separate terminals. On laptop, from the repository root:
```powershell
py -3 -m trinity relay --config gateway-relay.json
py -3 -m trinity worker --config gateway-worker.json
```
On legacy desktop:
```powershell
py -3 -m trinity worker --config worker-worker.json
```

If Windows Firewall blocks the connection, allow inbound TCP 8766 only on the required private interface and restrict remote IPs to the relevant peers. Windows firewall configuration is deliberately not automated. The host operator API listens only on 127.0.0.1:8765. Do not create a public port forward. The relay binds the configured laptop Ethernet IP, forwards to exactly one host destination, and does not hold the TLS key.

## 4. Validate all three physical devices
Open the dashboard on Ryzen and confirm each node is marked online. Compare detected CPU, GPU and driver with Device Manager or your existing monitoring tools. Run the inventory, CPU and network benchmarks on each node. Network tests measure authenticated HTTP(S) round-trip latency and payload throughput, not raw wire speed or ICMP packet loss. Worker results include the selected endpoint.

If a connection is interrupted, heartbeat becomes stale after approximately 35 seconds. Pending jobs may wait for reconnect; running jobs become lost rather than silently replayed. Worker processes retry connections; restart recovery marks the previous running job lost. Results are written into the job directory. For a persistent job stuck due to a vanished coordinator, restart the worker (do not start a second instance with the same credential). To rerun a lost job, submit a new job after investigating.

## 5. Approve project-specific tests locally
The built-in profiles do not require shell access. For a custom training or validation program, install the trusted code on the destination first and configure its exact command in that worker's private JSON:

```json
{
  "profiles": {
    "ferrox_validation": {
      "argv": ["C:\\Python312\\python.exe", "C:\\Ferrox\\validate.py"],
      "timeout": 120
    }
  }
}
```

This is a fragment; merge into the existing worker config, adapt paths to your machine, then restart the worker. The executable must use an absolute path. The arguments are fixed and controlled by the local operator, not supplied by the remote agent. Shell executables and Windows batch files are rejected. Executables/scripts that implement their own shell or dynamic execution can only be approved if you trust them.

Run approved tests using a non-admin account. Custom subprocesses are not a security sandbox; they have the OS permissions of the worker. Timeouts and cancellation attempt to stop the process (and its process group/tree). Captured stdout/stderr is bounded, not a full log stream. Child process cleanup is best-effort; validate it on Windows before trusting long training runs. The working directory is a new job directory. Artifact bytes, if attached, are stored as `artifact.bin` without extracting or executing them. A locally approved test may read this file. Avoid running two workers that share a token/work directory.

## 6. Connect MCP on the host
A compatible local MCP client can launch the stdio server. Example configuration fragment (use actual absolute paths and adapt to your client):

```json
{
  "mcpServers": {
    "trinity": {
      "command": "C:\\Python312\\python.exe",
      "args": ["-m", "trinity", "mcp", "--config", "C:\\Trinity-Network\\trinity-config-lan\\control.json"]
    }
  }
}
```

Install Trinity first with `py -3 -m pip install .` from its source root or set the client's working directory to the repository root. Packaging may need setuptools already installed. The MCP subprocess must run on the host, where it can access the private operator config and loopback API. This does not authorize a cloud service or remote AI automatically. Your client must support local MCP features and the operator must approve use. MCP's deploy_build function can read only files already placed in the generated private staging directory and referred to by basename. The adapter cannot run a remotely supplied shell command.

## Limitations
Manual IP registration, fixed topology, no WAN access, no ready-made EXE/installer, no automatic GPU memory pooling, no synchronous cross-GPU training, no distributed game renderer. Windows GPU readings rely on CIM and legacy-compatible `nvidia-smi`; VRAM for AMD cards is deliberately not fabricated when WMI cannot reliably report it. Physical Windows setup and actual external MCP client interoperability still need testing.
