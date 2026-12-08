# bluebubbles

BlueBubbles iMessage relay running inside a macOS VM (Docker-OSX).

**Lifecycle state:** Draft / internal testing (pending ARB review of exceptions).

## Overview

- Purpose: expose iMessage to non-Apple clients via the BlueBubbles server.
- Important: BlueBubbles **cannot run natively in a Linux container**. It needs
  macOS, the Messages app, `chat.db` and AppleScript. This stack therefore runs
  a full macOS guest under QEMU/KVM inside `sickcodes/docker-osx`.
- Repository SoT: `services/bluebubbles/`
- Persistent data: `/mnt/monarch/appdata/bluebubbles/`
- Ingress: Traefik `blue.fatherfankscloud.uk` → container `1234/tcp`
- VNC (one-time install): `ssh -L`-style tunnel or direct `mochas-host:5999`

## Required host resources

| Resource | Value |
|---|---|
| Device | `/dev/kvm` (host virtualization enabled) |
| Networks | `proxy` (external) |
| Disk | ~40 GB free on `/mnt/monarch/appdata` (qcow2 grows) |
| RAM | 8 GB guest + host headroom |

## Files

| File | Purpose |
|---|---|
| `compose.yaml` | VM definition, Traefik labels, KVM passthrough |
| `.env.example` | Template; copy to `.env` |
| `README.md` | This document |
| `Versions.md` | Pinned image digest and change log |

## Deploy

```bash
cd services/bluebubbles
cp -n .env.example .env
# edit .env: set BLUEBUBBLES_VNC_PASSWORD
docker compose config
docker compose up -d
docker compose logs -f
```

The main disk image must exist as a **file** before `up`; Docker creates a
directory otherwise. The boot disk is generated on first boot inside the
mounted `bootdisks/` directory (guestfish refuses to overwrite an existing
image). If `maindisk.qcow2` is missing:

```bash
qemu-img create -f qcow2 /mnt/monarch/appdata/bluebubbles/maindisk.qcow2 128G
mkdir -p /mnt/monarch/appdata/bluebubbles/bootdisks
```

## First-time install (headless via VNC)

The first boot downloads the macOS installer and opens the installer UI.
Connect to the VNC server and complete the GUI steps:

1. Connect a VNC viewer to `<host>:5999` (LAN or Tailscale IP) with the
   password from `.env`.
2. Disk Utility → erase the large disk (APFS).
3. Reinstall macOS (Sonoma) onto it.
4. Sign into your Apple ID and confirm **Messages** can send an iMessage
   (send one to yourself).
5. Install the BlueBubbles Server app inside macOS, grant it Full Disk Access,
   and finish its setup wizard.
6. Set `BLUEBUBBLES_GENERATE_UNIQUE=false` and `BLUEBUBBLES_NOPICKER=true` in
   `.env`, then `docker compose up -d` to recreate the VM.
   This keeps the generated Mac serial stable, which iMessage needs.

Until step 5 is done, `https://blue.fatherfankscloud.uk` returns 502 from
Traefik (nothing listening on 1234 inside the guest).

## Connecting a client (work laptop)

The server is reachable on the LAN and over Tailscale only. Public DNS is
currently a dead wildcard (`0.0.0.9`), so a Tailscale/WireGuard client uses
the LAN hostname or IP.

For devices that cannot join the tailnet, the BlueBubbles Server app can run
its built-in **Cloudflare Quick Tunnel** (Settings → Connection → Cloudflare).
That yields a public `https://<words>.trycloudflare.com` URL protected only by
the BlueBubbles server password. The URL changes whenever the tunnel restarts.
Use the BlueBubbles client or a browser at that URL and enter the server
password from the setup wizard.

A stable alternative is a named Cloudflare Tunnel on
`blue.fatherfankscloud.uk`; it is not implemented yet.

## Backup & restore

Back up the VM disk and the generated boot disk while the container is stopped:

```bash
docker compose stop
cp /mnt/monarch/appdata/bluebubbles/maindisk.qcow2 /path/to/backup/
cp -a /mnt/monarch/appdata/bluebubbles/bootdisks /path/to/backup/
docker compose start
```

## Upgrade

Docker-OSX has no versioned tags beyond `latest`/`master`, so upgrades are
digest bumps in `compose.yaml`. Re-pull, record the new digest in
`Versions.md`, and `docker compose up -d`. Guest macOS upgrades happen inside
the VM, not via the image.

## Known limitations

- No SMS/MMS without an iPhone linked to the same Apple ID.
- iMessage activation inside a VM is not guaranteed by Apple; if activation
  fails, the VM's identity (serial/board serial/UUID) must be regenerated.
- VNC is unencrypted; only expose it on LAN/Tailscale. Never port-forward 5999.
- The guest is x86_64 only.

## Documented exceptions (DockerStandard §19)

| # | Exception | Reason | Risk | Mitigation | Rollback | Human approval |
|---|---|---|---|---|---|---|
| 1 | `/dev/kvm` device passthrough | QEMU needs hardware virtualization | Host kernel/virtualization surface shared with guest | Device is the only passthrough; no `privileged: true`, no host PID/IPC | Remove `devices:` and stop stack | Pending ARB |
| 2 | Published host port `5999` | VNC is not HTTP and cannot use Traefik | LAN-exposed, unencrypted remote console | Password-protected; no WAN forward; documented as LAN/Tailscale-only | Remove `ports:` and reach VNC via a temporary `socat`/SSH tunnel | Pending ARB |
| 3 | Container runs as root | Docker-OSX bootstrap uses passwordless sudo | Larger blast radius inside container | `no-new-privileges` would block the bootstrap; no host mounts beyond the two qcow2 files | Not removable without a custom image | Pending ARB |
| 4 | No file-level config bind-mounts | All state is inside the qcow2 VM disk | Opaque, large backup unit | Documented backup procedure; qcow2 files on SSD | n/a | Pending ARB |
| 5 | Public Cloudflare Quick Tunnel | Work laptop cannot join the tailnet | Public URL protected only by the BlueBubbles password; URL changes on restart | Random unguessable hostname; server password required; disable when not needed | Settings → Connection → None | Pending ARB |
