# Third-party components in `ingest/`

| Component | Origin | License |
|---|---|---|
| `sls` (srt-live-server) | [OpenIRL/srt-live-server](https://github.com/OpenIRL/srt-live-server), binary from [srtla-server-docker](https://github.com/AlexanderWagnerDev/srtla-server-docker) | MIT |
| `srtla_rec` | [OpenIRL/srtla](https://github.com/OpenIRL/srtla), binary from srtla-server-docker | AGPL-3.0 |
| `libsrt` | [OpenIRL/srt](https://github.com/OpenIRL/srt) (fork of Haivision SRT) | MPL-2.0 |
| srtla-server-docker build | [AlexanderWagnerDev/srtla-server-docker](https://github.com/AlexanderWagnerDev/srtla-server-docker) | GPL-3.0 |
| nginx, nginx-mod-rtmp, ffmpeg, supervisor, SQLite, Alpine base | Alpine Linux packages | BSD-2-Clause / LGPL-2.1+ and GPL-2.0+ / BSD-style / Public Domain |
| `apikey.py` bootstrap logic | forked from [streamserver](https://github.com/exnfachjan/streamserver) | GPL-3.0-or-later |

This image ships GPL-3.0 and AGPL-3.0 binaries, so `ingest/` is
GPL-3.0-or-later. Anyone redistributing the image must offer the source of
those binaries (links above). `srtla_rec` is AGPL-3.0: a modified build run as
a public service must offer its modified source to the people using it.

The rest of the repository has its own license - see `LICENSE` and
`OPEN-SOURCE.md` in the repository root.
