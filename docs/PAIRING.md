# v0.2 physical device pairing

## Host (Ryzen)
1. Stop the existing loopback demo with Ctrl+C. In your updated checkout, run `ipconfig` and identify the Wi-Fi adapter's IPv4 address (e.g. 192.168.1.20). Use the actual address.
2. Run `start-lan.cmd --host-ip YOUR_WIFI_IPV4` from the repository root. The host creates a dedicated `trinity-config-lan` folder, generates its certificate and starts the host/worker. The operator UI is still loopback-only.
3. In another PowerShell window in the same directory, copy the token with `(Get-Content .\trinity-config-lan\control.json -Raw | ConvertFrom-Json).admin_token | Set-Clipboard`. Paste into http://127.0.0.1:8765. Keep the LAN host open.
4. Windows Firewall may require inbound TCP 8766 on the **Private** network profile and the Ryzen Wi-Fi interface. Restrict permitted remote addresses to the laptop or your private subnet; do not public-forward any port. The launcher does not change firewall settings. Verify from the laptop with `Test-NetConnection HOST_IP -Port 8766`.

## Download and run the agent
Use the Windows x64 EXE in the GitHub release after its build succeeds, or the Windows build artifact. The workflow runs the unit suite, packages a self-contained unsigned PyInstaller executable, smoke-tests its argument parser and publishes a SHA-256 checksum. Check the checksum with `Get-FileHash .\TrinityAgent.exe -Algorithm SHA256`. Unsigned previews may trigger Windows security prompts; verify the source and hash before deciding to run. Never disable security software.

Source alternative, if Python 3.10+ is installed:
```powershell
git clone https://github.com/SSTGxf/Trinity-Network.git
cd Trinity-Network
py -3 -m trinity agent
```

## Laptop gateway (GTX 1060)
- Click **Add device** on Ryzen and choose **Gateway**, generate the full invitation and copy it over your trusted RDP session. This is a long copyable code containing a random 256-bit secret, host address and TLS certificate pin; it is not a guessable six-digit PIN. Never paste it into public chat or GitHub.
- Run TrinityAgent and paste the invitation. Use the suggested hostname as device name or enter a label.
- If the laptop has direct connectivity to the host, leave route override empty. Enter the laptop's **direct Ethernet** IPv4 address in the gateway field if you want it to relay the desktop's traffic. This starts a relay listening only on that IP at TCP 8766 and forwarding to the specific invite host. No arbitrary proxy, URL routing or TLS termination.
- Click Connect / resume. A successful authenticated heartbeat appears on the host. For relay ingress, restrict the laptop firewall rule to the directly connected desktop on the Ethernet interface.
- To add the relay later, disconnect, enter the direct Ethernet address and resume. Clearing this field and reconnecting disables forwarding.

## Legacy desktop (GTX 570)
- Generate a separate **Worker** invitation on Ryzen. Copy it privately to the desktop using the laptop's existing Ethernet data-transfer link.
- Run the same agent there. If the desktop has no direct host reachability, enter `https://LAPTOP_ETHERNET_IP:8766` as route override. Replace the placeholder with the actual laptop Ethernet IP. Otherwise leave blank.
- Connect. The TLS certificate pin still belongs to the Ryzen host, not the laptop; the relay cannot decrypt the invitation or credential.
- Wait for all nodes to become online, then run inventory and CPU benchmarks per physical device. Use Displays to see the most recently detected active Windows display bounds and primary status. RDP sessions may report virtual displays; unplug/replug requires reconnect to refresh. No live screen capture, keyboard injection or remote desktop is included.

## Reconnect / startup
Each device receives an independent random bearer credential, which is saved in its current Windows user's LocalAppData TrinityNetwork folder. Host stores only hashed paired credentials in its SQLite database. Continue using the same identity after reconnecting. The agent retries transient network failure; if the address changes, disconnect and update the route override while preserving the certificate pin. A changed host certificate requires fresh trusted pairing. Optional Start agent when I sign in to Windows writes a current-user Run entry, not a service or a hidden system task; it is off by default. Keep the window running for the relay. Devices can be revoked from the Nodes tab. Forget Identity removes local credentials only—revoke them on the host first.

## Scope and caveats
- Invitation expiry is ten minutes, single use, in memory; host restart invalidates outstanding invites. Up to 16 invites and 64 nodes; clear outstanding invites from the Add Device dialog. Enrollment is authorized by possession of the private invitation and TLS fingerprint.
- No secrets cross plaintext LAN, operator API is loopback-only. Manual IP entry is the discovery fallback; network IPs and active displays are reported by Windows, not guessed. No cross-subnet broadcast discovery.
- Keep the config and database private. Fixed, locally approved job profiles only. No arbitrary remote shell or public internet exposure.
- Offline TLS/reconnect tests do not establish Ethernet/Wi-Fi reachability on your physical devices. The EXE is produced by CI on Windows, and its real GUI, firewall, startup, older GPU/monitor behavior still require hands-on testing.
