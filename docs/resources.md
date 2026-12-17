# What runs, and what it costs

The question that comes up: *"When nobody has the remote desktop open, can it
be switched off to save resources?"*

## The remote desktop is the screen OBS draws on

`Xkasmvnc` in the obs container is not a viewer bolted onto OBS - it **is**
the X server (display `:99`) OBS runs on. Stopping it takes OBS down with it,
and OBS is what sends your stream. So it has to run.

But it costs almost nothing while nobody watches: KasmVNC only encodes
pictures (WebP/JPEG) for connected browsers. With the tab closed it is an idle
X server.

## What actually costs CPU when nobody watches

**The OBS preview.** Without an iGPU, OBS composites on the CPU (Mesa
llvmpipe); with the iGPU overlay it draws on the GPU when the "render check"
in the live log says so. On top of rendering the program output for the stream, OBS renders
its preview into the window every frame - for nobody, while the remote desktop
is closed.

`OBS_PREVIEW=0` (the default) turns the preview off at every container start.
The stream is unaffected: the encoder renders from the program output, not
from the preview. When you open Remote OBS to arrange scenes, right-click the
grey preview area → **Enable Preview**. The next restart turns it off again.
Set `OBS_PREVIEW=1` in `.env` to keep it on.

**Sunshine.** It used to start in every obs container, although
`docker-compose.yml` publishes none of its ports - unreachable, using memory.
Now it only starts with `ENABLE_SUNSHINE=1`.

## Switching a whole OBS off

When a streamer is not streaming at all for a while,
`docker compose stop obs watchdog` (or `obs-<id> watchdog-<id>` in multi mode)
frees nearly everything that OBS uses. The dashboard then shows "OBS not
reachable" for that streamer, and **Start stream** does not work until
`docker compose start ...` brings it back (about 10-20 s until OBS answers).

## Rough budget per streamer

| Part | Memory | CPU |
|---|---|---|
| OBS (1080p60, software compositing) | 1-2 GB | the largest share; preview off saves a noticeable part of it |
| watchdog | ~30 MB | negligible |
| ingest, dashboard, Caddy, cloudflared | shared by all streamers | small |

Encoding (x264, or VAAPI with the iGPU overlay) comes on top while streaming.
