# Pinned image versions — Wishlist

| Image | Tag | Digest | Notes |
|---|---|---|---|
| ghcr.io/cmintey/wishlist | v0.69.0 | sha256:a3c0482c5d55155a3aa96c4cbb63d2aa379f02ae3bbeb76909ffed2b15980f36 | Multi-arch index; amd64 manifest sha256:b15ec813f2d8f0ad1e51f4964eca02e1e76fa3b4c2fb6cf21f988227a6155e21 |

- Upstream release: v0.69.0, published 2026-10-23 (security fixes).
- Do not use `latest`.
- To verify the tag still points at the pinned index:
  `docker buildx imagetools inspect ghcr.io/cmintey/wishlist:v0.69.0`

## GHCR pull note (2026-11-01)

GHCR blob downloads from this host were throttled to roughly 11 KB/s
(`unexpected EOF` retries). The Docker Hub tag `cmintey/wishlist:v0.69.0`
reports the **same multi-arch manifest digest**
`sha256:a3c0482c5d55155a3aa96c4cbb63d2aa379f02ae3bbeb76909ffed2b15980f36`.
The deployment was pre-seeded from Docker Hub, then tagged to the pinned GHCR
reference; no custom image was built and the digest is identical.

If a future pull from GHCR is slow, verify the Docker Hub digest matches and
pre-seed the same way:

```bash
docker pull cmintey/wishlist:v0.69.0
docker tag cmintey/wishlist:v0.69.0 ghcr.io/cmintey/wishlist:v0.69.0
docker pull ghcr.io/cmintey/wishlist:v0.69.0@sha256:a3c0482c5d55155a3aa96c4cbb63d2aa379f02ae3bbeb76909ffed2b15980f36
```
