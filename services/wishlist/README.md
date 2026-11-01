---
title: Wishlist Service README
document_type: README
service: wishlist
owner: Homelab
status: Active
version: 1.0.0
last_reviewed: 2026-11-01
related_documents:
  - Documentation/services/wishlist/wishlist.md
---

# Wishlist

Self-hosted wishlist / registry application. One deployment serves two
independent Registry groups: one owned by Trevor, one owned by Tracy. Each
Registry has its own share link; visitors do not need an account to view or
claim items.

## Status

- Deployed: 2026-11-01
- Access: **LAN and Tailscale only**
- Public Cloudflare access: **not enabled** (explicit decision, 2026-11-01).
  The hostname resolves publicly to the existing `0.0.0.0`-style blackhole
  `0.0.0.9`; no WAN port-forward or tunnel is configured.
  Public Registry links therefore work only from LAN/Tailscale until WAN
  ingress is added.

## Deployment

```bash
cd services/wishlist
cp -n .env.example .env      # first deployment only
docker compose -f compose.yaml config
docker compose -f compose.yaml pull
docker compose -f compose.yaml up -d
```

Access: `https://wishlist.fatherfankscloud.uk` (LAN/Tailscale).

## Topology

```text
LAN / Tailscale
  wishlist.fatherfankscloud.uk
        │ Technitium CNAME -> mocha.fatherfankscloud.uk (split horizon)
        ▼
  Traefik :443 (websecure, *.fatherfankscloud.uk wildcard)
        │ proxy network
        ▼
  wishlist :3280 (Caddy -> Node :3000)
        ├── /mnt/monarch/appdata/wishlist/data     -> /usr/src/app/data
        └── /mnt/monarch/appdata/wishlist/uploads  -> /usr/src/app/uploads
```

No host ports are published. Traefik is the only reverse proxy.

## Image

- `ghcr.io/cmintey/wishlist:v0.69.0@sha256:a3c0482c5d55155a3aa96c4cbb63d2aa379f02ae3bbeb76909ffed2b15980f36`
- Upstream release v0.69.0 (2026-10-23). See `Versions.md`.
- Do not switch to `latest`.

## Storage

| Host path | Container path | Purpose |
|---|---|---|
| `/mnt/monarch/appdata/wishlist/data` | `/usr/src/app/data` | SQLite database (`prod.db`) |
| `/mnt/monarch/appdata/wishlist/uploads` | `/usr/src/app/uploads` | Uploaded item images |

Both directories are bind mounts. The SQLite database and uploads are not
exposed as host ports or separate file services.

### Permissions

The upstream image has **no `USER` directive** and runs as **root (0:0)**.
This is verified from the image config, not assumed. The bind-mount
directories are owned by `1000:1000` mode `0750`; root can write them and the
host backup user (`fatherfrank`, UID 1000) can read them.

This is a documented Docker Standard §9 exception: the upstream image does not
declare or document non-root support.

## Environment

`.env` is gitignored; `.env.example` is the committed template.

| Variable | Value | Purpose |
|---|---|---|
| `ORIGIN` | `https://wishlist.fatherfankscloud.uk` | Canonical URL used for links/cookies |
| `DEFAULT_CURRENCY` | `JPY` | Default currency for items |
| `TOKEN_TIME` | `72` | Hours until signup/password-reset tokens expire |
| `TZ` | `Asia/Tokyo` | Container timezone |

`ALLOWED_IPS` is deliberately **unset**. Upstream `safeurl.ts` blocks
non-unicast addresses, preventing product URL scraping from reaching LAN/private
services. Do not weaken this without a demonstrated requirement.

## Traefik

Docker labels only; no Traefik config change. Router `wishlist` uses the
`websecure` entrypoint and the existing `*.fatherfankscloud.uk` wildcard
certificate. No middleware is attached, because public Registry links must be
viewable without authentication.

## DNS

Internal Technitium record:

| Type | Name | Value |
|---|---|---|
| CNAME | `wishlist.fatherfankscloud.uk` | `mocha.fatherfankscloud.uk` |

The `mocha` split-horizon record resolves to `192.168.50.44` on LAN and
`100.102.139.115` on Tailscale.

No public Cloudflare record was added. The public wildcard remains the
intentional blackhole `0.0.0.9`.

## Account provisioning

Do not modify SQLite or use undocumented APIs. Use the web UI.

The invite dialog requires a group, and Registry mode permits only one member.
Use a temporary group so Trevor's Registry never gains a second member:

1. Open `https://wishlist.fatherfankscloud.uk/setup-wizard` directly on LAN or
   Tailscale. The root URL redirects to `/login` until the first account exists.
   The first account created is **Trevor** (ADMIN).
2. Complete the setup wizard. Do not invite Tracy yet.
3. Create Trevor's group and list; add items.
4. Convert Trevor's group to **Registry** (one member, one list).
5. As admin, create a temporary group `Tracy Invite`.
6. **Admin → Users → Invite User**, select `Tracy Invite`, generate a link.
   SMTP is not required.
7. Tracy opens the link and creates her account.
8. Tracy creates her own group, switches to it, creates her list, adds items.
9. Convert Tracy's group to **Registry**.
10. Remove Tracy from `Tracy Invite`; delete that temporary group.
11. Confirm each Registry group has exactly one member and one public list.
12. Copy each list's public URL (`/lists/<id>`) and exchange them.
13. **Admin → Settings → disable public signup.** Verify `/signup` without an
    invite token is rejected; public list links still work.

## Registry operation

- Each Registry group is independent; items and lists are scoped by `groupId`.
- Each Registry owner can add/edit their own items.
- Each owner opens the other's public `/lists/<id>` URL like any visitor.
- Public visitors do not need an account and can claim items.
- Public claims cannot currently be unclaimed by the person who made the claim.
  There is no upstream UI for a claimant to undo a claim. This is a known
  upstream limitation.
- Keep public signup disabled after provisioning. Invite links continue to work
  when signup is disabled.

## Security notes

- No host ports; Traefik is the only ingress.
- SQLite and uploads are not separately exposed.
- No OIDC, SMTP, or authentication bypass is configured.
- Admin routes use the application's own authentication.
- Public Registry access grants view/claim only, not administration.
- Backups contain personal data; keep them mode-restricted.
- Public access is currently absent by design. Do not add a public DNS record
  or WAN forward without a separate approved design.

## Backup

The homelab has no automated backup system at present. Wishlist ships a
consistent backup script, but **no schedule is installed** yet.

Manual run:

```bash
services/wishlist/scripts/backup.sh
```

- Destination: `/hive/backups/wishlist/<UTC timestamp>/`
- Contents: `prod.db` (SQLite online backup), `uploads/`, `manifest.txt`
- Retention: 14 days (script prunes older backup directories)
- The database backup uses SQLite's `.backup` API, so it is consistent while
  the container is running.
- Script requires host `sqlite3`; no container stop is needed.

To schedule it, add a user-crontab entry only after approval:

```cron
15 3 * * * /home/fatherfrank/projects/homelab/services/wishlist/scripts/backup.sh >> /hive/backups/wishlist/backup.log 2>&1
```

## Restore

1. Stop only Wishlist:
   `docker compose -f services/wishlist/compose.yaml down`
2. Preserve current data:
   `mv /mnt/monarch/appdata/wishlist/data /mnt/monarch/appdata/wishlist/data.pre-restore-$(date -u +%Y%m%dT%H%M%SZ)`
3. Restore the backup's `prod.db` into `.../wishlist/data/` and the backup's
   `uploads/` into `.../wishlist/uploads/`.
4. Ensure ownership `1000:1000`, directories `0750`.
5. Start:
   `docker compose -f services/wishlist/compose.yaml up -d`
6. Verify health, logs, login, and item visibility.
7. If validation fails, stop the container and move the preserved
   `data.pre-restore-*` directory back.

Never delete the preserved production data until the restore is verified.

### Safe recovery test

Restore the latest backup into an isolated temp directory (for example
`/tmp/opencode/wishlist-restore-<timestamp>`), run a throwaway container on
`127.0.0.1:13281` with temp mounts, run `PRAGMA integrity_check`, compare item
counts, and confirm HTTP 200. Production paths must not be touched.

## Upgrade

1. Review upstream release notes.
2. Update the image tag/digest in `compose.yaml` and `Versions.md`.
3. `docker compose -f compose.yaml pull`
4. `docker compose -f compose.yaml up -d`
5. Verify health and application login.

## Rollback

```bash
docker compose -f services/wishlist/compose.yaml down
```

This removes only the container; bind-mounted data remains. Remove the
Technitium CNAME only if retiring the service. Never use `down -v`.

## Validation checklist

- [x] Pinned image exists for `linux/amd64`
- [x] Image digest recorded
- [ ] Container healthy after deployment
- [ ] LAN DNS resolution
- [ ] Tailscale DNS resolution
- [ ] Valid HTTPS certificate
- [ ] Traefik routing
- [ ] Both Registry groups created (manual)
- [ ] Public signup disabled (manual)
- [ ] Public links work from LAN/Tailscale (manual)
- [ ] Public links work from the internet — **not possible until WAN ingress**
- [ ] Claiming works (manual)
- [ ] Persistence after container recreate (manual item test)
- [ ] Backup + isolated restore test
- [ ] Mobile PWA (manual)

## Known limitations

- Public internet access is not configured. Links are shareable only on
  LAN/Tailscale.
- Public claims cannot be undone by the claimant.
- Upstream image runs as root; documented exception above.
- No SMTP; invitations use manual links.
- The repository's global backup tooling is absent, so Wishlist's backup is
  service-local and currently unscheduled.

## Version history

| Date | Version | Change |
|---|---|---|
| 2026-11-01 | 1.0.0 | Initial deployment (LAN/Tailscale only) |
