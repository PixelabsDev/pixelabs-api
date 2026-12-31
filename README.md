# PixelAbs Tools API

Server-side processing API for [tools.pixelabs.in](https://tools.pixelabs.in).
Users choose **Local (private, in-browser)** or **Cloud** — this is the cloud side.

## Where it runs

Self-hosted on an Azure VM (`backend-vm`, Ubuntu 24.04) — no managed platform
any more. The request path, in order:

```
visitor
  → Cloudflare (TLS for tools.pixelabs.in)
  → Cloudflare Worker  (/api/* proxied to the backend)
  → Caddy on the VM    (api.pixelabs.in, Let's Encrypt cert, Full-strict TLS)
  → 127.0.0.1:10000    (this container, loopback only)
```

**Keep this shape when changing anything deployment-related:**

- The container is published on the **loopback interface only**
  (`-p 127.0.0.1:10000:10000`). Caddy owns the public ports (80/443) — binding
  port 80 in the container fails with *address already in use*.
- `/etc/caddy/Caddyfile` points the upstream at **`localhost:10000`**, never at a
  container IP: Docker assigns a new IP every time the container is recreated,
  which happens on every deploy (a hardcoded `172.17.x.x` gives 502s).
- `portainer.pixelabs.in` sits behind Cloudflare Access (Zero Trust, admin-only).
- The VM's **public** address is IPv6 (Azure charges for public IPv4 addresses, so the
  public IPv4 was dropped and IPv4 is used privately only). Cloudflare reaches the
  origin over IPv6, so `api.pixelabs.in` is unaffected — but anything that needs to
  open an inbound connection to the VM (SSH from CI, for example) must be able to
  speak IPv6.
- The VM has 2 GB of swap (`/swapfile`, persisted in `/etc/fstab`) so a burst of
  big jobs cannot OOM-kill the API.

## Deploy (pull-based — the VM fetches, nothing connects in)

The VM's public address is IPv6-only, and GitHub-hosted runners have no IPv6
egress, so a CI job cannot SSH into it (`.github/workflows/deploy.yml` is kept
for manual use only). Instead the VM deploys itself:

- `scripts/pull-deploy.sh`, installed at `/usr/local/bin/pixelabs-deploy`, fetches
  `main`, and only when there is something new to run does it rebuild the image,
  restart the container (`--restart=always`) and wait for `/health` on
  `127.0.0.1:10000` before reporting success.
- The image itself is **built by GitHub Actions** (`.github/workflows/image.yml`)
  and published to `ghcr.io/pixelabsdev/pixelabs-api`. The deploy script
  pulls that image, and only falls back to building locally when the pull
  fails. This matters: building here means running
  `apt-get install ghostscript ffmpeg` (~200 packages) inside Docker on an
  887 MB VM — slow, and it can be killed halfway through. After the first
  workflow run, set the package to **Public** (Packages → pixelabs-api →
  Package settings → Change visibility) so the VM can pull it without a token.
- "Already deployed" is tracked in `/var/lib/pixelabs-deploy/deployed` (the SHA
  recorded after a *successful* deploy) — **not** the working tree's HEAD. A
  manual `git pull` on the box used to advance HEAD and make the script believe
  the new code was live while the old container kept running.
- `pixelabs-deploy.timer` runs it every few minutes, so a push is live within
  ~3 minutes.
- The installed script keeps itself current: it pulls `scripts/pull-deploy.sh`
  out of the ref it just fetched and, if that differs from the copy it is
  running, installs it and re-execs — so a fix to the deploy script reaches the
  VM without re-running the installer.
- Because nothing connects *in*, the SSH port can stay closed entirely.

Install it once on the VM — one line, as root:

```sh
curl -fsSL https://raw.githubusercontent.com/Vishalkumar-acad/pixelabs-api/main/scripts/install-pull-deploy.sh | sudo bash
```

(or, to do it by hand:)

```sh
sudo install -m 755 scripts/pull-deploy.sh /usr/local/bin/pixelabs-deploy
sudo tee /etc/systemd/system/pixelabs-deploy.service >/dev/null <<'EOF'
[Unit]
Description=PixelAbs API pull-deploy (rebuild when main changes)
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/pixelabs-deploy
EOF
sudo tee /etc/systemd/system/pixelabs-deploy.timer >/dev/null <<'EOF'
[Unit]
Description=Run the PixelAbs pull-deploy every 3 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=3min
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now pixelabs-deploy.timer
sudo systemctl start pixelabs-deploy.service     # first run now
systemctl list-timers pixelabs-deploy.timer      # check it is scheduled
journalctl -u pixelabs-deploy -n 20              # see what it did
```

## Endpoints

- `GET /health` — liveness. Also reports the binaries the cloud tools need
  (`deps`: ghostscript, ffmpeg, heic) plus a `degraded` flag, `uptime_s`
  (seconds since this container started) and `commit` (the SHA the running
  container was built from). Between them you can confirm from outside that a
  deploy landed: `commit` should be the new SHA and `uptime_s` should be small.
- `POST /compress` — PDF compression (Ghostscript). Form: `file`, `level`
  (`high`/`medium`/`low`). Headers: `X-Original-Size`, `X-Result-Size`, `X-Kept`.
- `POST /image/compress` — image compression. Form: `file`, `level`, optional
  `target_kb` (binary-search JPEG quality to hit a size).
- `POST /image/convert` — form: `file`, `format` (`jpg`/`png`/`webp`). Decodes
  JPG, PNG, WEBP, TIFF, BMP, GIF and HEIC (iPhone photos).
- `POST /image/resize` — form: `file`, `width` and/or `height`, optional `format`.
- `POST /pdf/merge` — form: multiple `files` fields. Returns merged PDF.
- `POST /pdf/split` — form: `file`, `pages` (`all` or `1-3,5`).
- `POST /pdf/from-images` — form: multiple `files`, `page_size`
  (`a4`/`letter`/`fit`), `fit` (`contain`/`cover`).
- `POST /pdf/to-images` — form: `file`, `format` (`jpg`/`png`), `level`,
  `pages` (`all` or `1-3,5`). Renders each page with Ghostscript and returns a
  ZIP of images; the upload and the ZIP both go via disk, so it never holds a
  big PDF in memory.
- `POST /pdf/remove-annotations` — form: `file`, `mode` (`links` or `all`).
  Strips the clickable hyperlinks (`/Link` annotation objects) — or, with
  `mode=all`, every annotation: comments, highlights, stamps, form widgets.
  Only annotation objects are touched; the page content stream is never
  rewritten, so text, fonts, vector art and images stay exactly as they were
  and the layout cannot shift. Headers: `X-Removed`, `X-Pages-Affected`.
  Metadata (title/author) is carried over, and a provenance marker is
  written into `/Producer` and `/Creator` — `PixelAbs Tools - PDF Link
  Remover (cloud)`. It is ordinary metadata, so a metadata remover
  strips it again.
- `POST /audio/trim`, `POST /audio/speed`, `POST /audio/join` — ffmpeg (MP3).
- `POST /video/gif` — video to GIF (ffmpeg).
- `GET /asr/languages` — lists supported Telegram TinyASR language codes,
  model pack filenames, download sizes, and server limits.
- `POST /asr/transcribe` — form: `file` (audio/video), `language` (single code
  from `/asr/languages`). Fetches the ~34 MB model pack on demand from GitHub
  into `TINYASR_CACHE_DIR` (single-flight dedup), converts audio with `ffmpeg`
  to **16 kHz mono float32 PCM clamped to `[-1, 1]`**, runs transcription via
  `libtinyasr.so`, deletes uploaded/decoded audio immediately, keeps at most
  one model in RAM at a time, and removes idle `/tmp` model files after
  `TINYASR_IDLE_TIMEOUT_SECS`.

## Environment Variables

All optional — sensible defaults are built into the container:

| Variable | Default | Purpose |
| --- | --- | --- |
| `CORS_ORIGINS` | `*` | Comma-separated allowed CORS origins (e.g. `https://tools.pixelabs.in`). |
| `TINYASR_IDLE_TIMEOUT_SECS` | `600` | Unload model from RAM and delete temp files in `TINYASR_CACHE_DIR` after idle seconds. |
| `TINYASR_CLEANUP_INTERVAL_SECS` | `60` | How often the background idle cleanup check runs. |
| `TINYASR_CACHE_DIR` | `/tmp/pixelabs-tinyasr` | Temporary directory for on-demand downloaded models. |
| `TINYASR_MODEL_BASE_URL` | Pinned `dkaraush/tinyasr` raw GitHub URL | Override base URL (e.g. your own GitHub Release mirror). |
| `TINYASR_DOWNLOAD_TIMEOUT_SECS` | `120` | HTTP timeout for fetching a model pack. |
| `TINYASR_MAX_AUDIO_BYTES` | `26214400` | Max upload size for `/asr/transcribe` (25 MB). |
| `TINYASR_MAX_AUDIO_SECS` | `900` | Max decoded audio duration (15 min). |
| `TINYASR_INFERENCE_TIMEOUT_SECS` | `180` | Timeout for ffmpeg decode and transcription. |
| `TINYASR_THREADS` | `2` | Worker threads inside TinyASR. |
| `TINYASR_BEAM` | `4` | Full-context beam width (`1` = greedy/faster, `4` = default accuracy). |
| `TINYASR_USE_PARA` | `1` | Download optional 700 KB `tinypar` paragraph splitter (`0` to disable). |
| `TINYASR_LIB_PATH` | `/usr/local/lib/libtinyasr.so` | Path to compiled `libtinyasr.so`. |

On the VM, `scripts/pull-deploy.sh` automatically passes `/etc/pixelabs-api.env` to `docker run --env-file` if that file exists.

Limits: 50 MB per file (25 MB for `/asr/transcribe`), 20 files per request, **150 MB in total per request**.
`/compress` (PDF) is the exception: it streams the upload to disk and the result
back, never holding the file in memory, so it accepts up to **90 MB** per PDF.
Files are processed in memory or in temporary directories that are deleted
immediately — nothing is stored or logged.

## Privacy

Files stream through Cloudflare and Caddy to this container, are processed, and
are discarded right away. No file contents, names, or IP addresses are stored or
logged by the application.
