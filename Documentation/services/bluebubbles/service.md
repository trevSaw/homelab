---
title: BlueBubbles Service Governance
document_type: README
service: bluebubbles
owner: Homelab
status: Draft
version: 0.1.0
last_reviewed: 2026-12-07
related_documents:
  - services/bluebubbles/README.md
  - services/bluebubbles/compose.yaml
  - https://docs.bluebubbles.app/server/advanced/macos-virtualization/running-bluebubbles-in-docker-osx
---

# bluebubbles

## Overview

- Purpose: BlueBubbles iMessage relay for non-Apple clients
- Category: Messaging
- Domain (Docker): `productivity`
- Current lifecycle state: **Draft / internal testing**
- Importance level: Low (personal messaging bridge)
- Repository SoT: `services/bluebubbles/`
- Persistent data: `/mnt/monarch/appdata/bluebubbles/`

## Constraint

BlueBubbles requires macOS (Messages.app, `chat.db`, AppleScript). This stack
runs a macOS VM in `sickcodes/docker-osx`; it is not a native Linux service.
The one-time macOS and BlueBubbles installation happens over VNC.

## Repository location

| Artifact | Path |
|---|---|
| Compose | `services/bluebubbles/compose.yaml` |
| Env template | `services/bluebubbles/.env.example` |
| Versions | `services/bluebubbles/Versions.md` |
| Service README | `services/bluebubbles/README.md` |
| Catalog JSON | `Documentation/services/bluebubbles/service.json` |
| This document | `Documentation/services/bluebubbles/service.md` |

## Runtime information

| Field | Value |
|---|---|
| Container name | `bluebubbles` |
| Hostname | `bluebubbles` |
| Image | `sickcodes/docker-osx@sha256:3a3c82c79bc4e73531f819ccdfa4053b3084efd7c1f645678dbf8b4b3a24369c` |
| Restart policy | `unless-stopped` |
| Networks | `proxy` (external) |
| Published ports | `5999/tcp` (VNC, exception) |
| Listen port (container) | `1234` (BlueBubbles guest, hostfwd) |
| Traefik Host | `blue.fatherfankscloud.uk` |
| Healthcheck | TCP connect to `127.0.0.1:5999` |
| Resource limits | `cpus: 3.0`, `memory: 12G` |
| Devices | `/dev/kvm` (exception) |

## Operations

```bash
cd services/bluebubbles
cp -n .env.example .env   # set BLUEBUBBLES_VNC_PASSWORD
docker compose config
docker compose up -d
```

## Exceptions

Recorded in `services/bluebubbles/README.md` (KVM passthrough, published VNC
port, root container, no file-level bind mounts). ARB approval is **pending**;
none of these exceptions is signed off. This service is therefore Draft and
must not be treated as production-validated.
