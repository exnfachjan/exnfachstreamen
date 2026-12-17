# Open-source components

exnfachstreamen stands on the work of these projects. Thank you.

The same list is shown in the panel under **License & open source**
(it is generated from `dashboard/static/opensource.json` - edit that file,
then regenerate this one).

| Component | Used for | License |
|---|---|---|
| [OBS Studio](https://github.com/obsproject/obs-studio) | Scenes, compositing and encoding, one instance per streamer | GPL-2.0-or-later |
| [obs-websocket](https://github.com/obsproject/obs-websocket) | Remote control of OBS (built into OBS) | GPL-2.0-or-later |
| [Chromium Embedded Framework](https://github.com/chromiumembedded/cef) | Browser sources in OBS, the BRB clip player | BSD-3-Clause |
| [KasmVNC](https://github.com/kasmtech/KasmVNC) | Virtual display and remote OBS in the browser | GPL-2.0 |
| [Sunshine](https://github.com/LizardByte/Sunshine) | Optional Moonlight remote desktop (off by default) | GPL-3.0 |
| [Openbox](https://github.com/danakj/openbox) | Window manager for the OBS desktop | GPL-2.0 |
| [Qt 6](https://www.qt.io/) | OBS user interface toolkit | LGPL-3.0 |
| [Mesa](https://mesa3d.org/) | Software OpenGL (llvmpipe) for OBS | MIT |
| [PulseAudio](https://www.freedesktop.org/wiki/Software/PulseAudio/) | Audio server for OBS's mixer | LGPL-2.1-or-later |
| [Intel Media Driver, libva](https://github.com/intel/media-driver) | Hardware encoding on Intel GPUs (Ubuntu's non-free build, which adds the full H.264 encoder) | MIT, BSD-3-Clause; the non-free build also carries Intel's redistributable binary parts |
| [FFmpeg](https://ffmpeg.org/) | RTMP bridge, Twitch relays, clip conversion, OBS media sources | LGPL-2.1-or-later, GPL-2.0-or-later parts |
| [x264](https://www.videolan.org/developers/x264.html) | H.264 software encoder | GPL-2.0-or-later |
| [srt-live-server (OpenIRL)](https://github.com/OpenIRL/srt-live-server) | SRT ingest, stream keys, statistics | MIT |
| [srtla (OpenIRL)](https://github.com/OpenIRL/srtla) | Receiver for bonded SRTLA connections from the phone | AGPL-3.0 |
| [SRT (Haivision, OpenIRL fork)](https://github.com/OpenIRL/srt) | Secure Reliable Transport library | MPL-2.0 |
| [srtla-server-docker](https://github.com/AlexanderWagnerDev/srtla-server-docker) | Prebuilt sls and srtla_rec binaries | GPL-3.0 |
| [nginx](https://nginx.org/) | RTMP ingest and restream | BSD-2-Clause |
| [nginx-rtmp-module](https://github.com/arut/nginx-rtmp-module) | RTMP for nginx | BSD-2-Clause |
| [Supervisor](https://github.com/Supervisor/supervisor) | Process manager in the ingest container | BSD-style (Repoze) |
| [Caddy](https://github.com/caddyserver/caddy) | Login gate in front of the panel | Apache-2.0 |
| [cloudflared](https://github.com/cloudflare/cloudflared) | Cloudflare Tunnel to the panel | Apache-2.0 |
| [Docker CLI, Docker Compose](https://github.com/docker/compose) | Creating per-streamer containers (provisioner) | Apache-2.0 |
| [Python](https://www.python.org/) | Dashboard, watchdog, provisioner | PSF-2.0 |
| [FastAPI](https://github.com/fastapi/fastapi) | Dashboard web API | MIT |
| [Starlette](https://github.com/Kludex/starlette) | Web toolkit under FastAPI | BSD-3-Clause |
| [Pydantic](https://github.com/pydantic/pydantic) | Request validation | MIT |
| [Uvicorn](https://github.com/Kludex/uvicorn) | Dashboard web server | BSD-3-Clause |
| [Requests](https://github.com/psf/requests) | HTTP calls to sls and the watchdogs | Apache-2.0 |
| [websocket-client](https://github.com/websocket-client/websocket-client) | Connection to obs-websocket | Apache-2.0 |
| [bcrypt](https://github.com/pyca/bcrypt) | Password hashes | Apache-2.0 |
| [python-multipart](https://github.com/Kludex/python-multipart) | BRB media uploads | Apache-2.0 |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) | Listing and downloading your Twitch clips | Unlicense |
| [Alpine Linux, Debian, Ubuntu](https://www.alpinelinux.org/) | Container base systems | various, per package |

## How the licenses fit together

- **This project's own code** - `dashboard/`, `watchdog/`, `provisioner/`,
  `shared/`, `caddy/`, `install/`, the install/update/uninstall scripts,
  compose files and docs - is © exnfachjan under the Apache License 2.0 with
  the Commons Clause (`LICENSE`): free to use, change and share, including for
  monetised streams, but not to sell.
- **`obs/` and `ingest/`** build images that contain GPL and AGPL programs
  (OBS Studio, KasmVNC, srtla, ...). These directories stay under
  GPL-3.0-or-later (`obs/LICENSE`, `ingest/LICENSE`). The programs run as
  separate processes in separate containers and talk to this project's code
  only over the network (obs-websocket, HTTP, RTMP/SRT) - that is aggregation,
  not a combined work, which is why the rest of the repository can carry its
  own license.
- **Python dependencies** of the dashboard and watchdog are all under
  permissive licenses (MIT, BSD, Apache-2.0, Unlicense). The obs-websocket
  client in `shared/obsws.py` was written for this project specifically so
  that no GPL library (obsws-python is GPL-3.0-only) is imported.
- **Redistributing the images**: anyone passing on built images must offer the
  source of the GPL/AGPL programs inside them, available at the links above.
  `srtla` is AGPL-3.0: if you modify it, users of your server are entitled to
  your modified source.
