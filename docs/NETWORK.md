# Trinity Network 0.2.1

Stop the old agent and host before upgrading. Keep the same checkout, LAN configuration directory and Windows user account. Run git pull --ff-only on the host, then restart start-lan.cmd with the same --host-ip argument. Resume with the updated agent on the laptop. Its LocalAppData identity remains valid. The old agent still works for jobs. New reports and role synchronization require the updated agent. Local demo mode still uses start.cmd.

## Find the Ethernet PC

Open Devices. The Windows collector automatically reads existing IPv4 neighbor entries on interfaces marked Private, including a bridge with a Private network profile. It reads cached DNS names when present. The laptop can report these as either Worker or Gateway. It sends IP, MAC, interface and cached names to the authenticated host. Use only on private networks where you have permission. No port sweep or ping sweep is involved.

The view merges repeated MAC observations and suppresses addresses reported by online agents. A MAC represents an interface. An unpaired computer with multiple interfaces may appear more than once. IP matches are hints, never credentials. Other devices may include routers, phones or stale records. Recently reachable refers to Windows neighbor state at the last sample, cached means reachability is uncertain. Audit records track transitions to reachable and unconfirmed. An unplugged cable may take time to affect the cache. A silent computer which never appears in the cache cannot be identified from the cable alone. Check that the laptop bridge has a Private profile and has exchanged normal traffic with the desktop.

## Enroll and route

Pair a discovered PC using Add Device and a private Worker invitation. For a bridged LAN, try the default direct invitation first. An invitation is still required before hardware reports or jobs are possible.

For a relay, edit the laptop in Devices and choose Gateway. Wait for the next authenticated heartbeat, disconnect the laptop agent, enter its local Ethernet or bridge IPv4 address, and resume. The laptop operator controls the listener. Restrict TCP 8766 to the intended peer. Once the gateway reports its listener, choose it in Add Device as the optional fallback for a new Worker. Only v0.2.1 agents can decode invitations carrying a fallback. Leave the selector at Direct for a v0.2 agent. Already paired desktops can enter the laptop HTTPS endpoint in Route override and resume. A gateway demoted to Worker stops forwarding when the updated agent syncs the change.

The agent checks the host first then any supplied relay with the same TLS pin. Direct access wins when both work. A background check repeats about every two minutes and retries sooner on heartbeat failures. LAN changes may require updating an IP if DHCP moves a host. Network shows authenticated HTTPS request time and 256 KiB payload rate per configured route. A relay measurement includes both hops. The separate network benchmark still runs on demand. The app cannot determine physical link speed or isolate a relay hop using these end-to-end tests.

## GPU reports

Each detected GPU gets its own card section. Only unique matching adapter names receive telemetry. NVIDIA data comes from nvidia-smi. Additional Windows graphics readings use driver registry data and performance counters where available. AMD and Intel temperature/clock sensors have no dedicated vendor backend in this build. Missing readings and ambiguous identical models show a dash. Physical measurements require validation on the target hardware.
