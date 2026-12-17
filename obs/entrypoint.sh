#!/bin/bash
set -e

CONF="$HOME/.config/obs-studio"
mkdir -p "$CONF/basic/profiles/IRL" "$CONF/basic/scenes" "$CONF/logs"

# Everything this script and OBS print also goes to logs/console.log, which
# is data/logs/obs-<id>/ on the host: the dashboard's live log shows it.
# OBS's own log file ends without a word when OBS crashes; this one does not.
CONSOLE="$CONF/logs/console.log"
[ -f "$CONSOLE" ] && [ "$(stat -c %s "$CONSOLE")" -gt 2000000 ] && : > "$CONSOLE"
exec > >(tee -a "$CONSOLE") 2>&1

# A crash report from the previous run (OBS writes one per crash) goes into
# the console once, then is removed, so the live log shows why OBS died.
for f in "$CONF"/crashes/*.txt; do
    [ -f "$f" ] || continue
    echo "obs: the previous run crashed - report $(basename "$f"):"
    head -n 40 "$f" | sed 's/^/obs crash: /'
    rm -f "$f"
done

PROFILE="$CONF/basic/profiles/IRL"
SEED=/opt/obs-config-seed/profile-basic.ini

# Seed profile + service config on first run only (the dashboard sets the
# stream target via obs-websocket; service.json is never clobbered).
if [ ! -f "$PROFILE/basic.ini" ]; then
    cp "$SEED"                           "$PROFILE/basic.ini"
    cp /opt/obs-config-seed/service.json "$PROFILE/service.json"
fi

# ---- fixed video and encoder settings, enforced on every start ----------
# Canvas, frame rate, encoder and bitrates are not meant to be tuned in the
# OBS UI: a wrong encoder silently overloads the CPU and the stream buffers
# for every viewer. They come from the seed (written by install.sh) and are
# put back on every start, whatever was changed in OBS since.
seed() { sed -n "s/^$1=//p" "$SEED" | head -1; }

# set_ini FILE SECTION KEY VALUE - replace or add one key, keep the rest.
set_ini() {
    awk -v sec="[$2]" -v k="$3" -v v="$4" '
        /^\[.*\]$/ { if (in_sec && !done) { print k "=" v; done = 1 }
                     in_sec = ($0 == sec); print; next }
        in_sec && index($0, k "=") == 1 { if (!done) { print k "=" v; done = 1 }; next }
        { print }
        END { if (!done) { if (!in_sec) print sec; print k "=" v } }
    ' "$1" > "$1.tmp" && mv "$1.tmp" "$1"
}

CX=$(seed BaseCX); CY=$(seed BaseCY); FPS=$(seed FPSCommon)
VBITRATE=$(seed VBitrate); ABITRATE=$(seed ABitrate)
VBITRATE=${VBITRATE:-6000}; ABITRATE=${ABITRATE:-160}

# ---- hardware encoder: tested, not assumed ----------------------------
# With the iGPU passed in (docker-compose.igpu.yml), the container encodes a
# short test clip on it before OBS starts - same size, frame rate and
# bitrate as the stream - once per VA driver variant, and OBS gets the first
# one that really works:
#   iHD          full encoder (intel-media-va-driver-non-free)
#   i965         the older driver for Gen9 and earlier (Kaby Lake)
#   iHD + LP     low-power VDENC path, needs HuC firmware on Gen9
# VA_DRIVER=iHD|i965|iHD-lp in .env skips the search.
# OBS_ENCODER=x264 opts out of the iGPU entirely; vaapi insists on it.
va_try() {   # va_try DRIVER LOWPOWER -> 0 if a real encode works
    local out rc=0
    out=$(LIBVA_DRIVER_NAME="$1" timeout 30 ffmpeg -hide_banner -nostdin -loglevel error \
            -init_hw_device vaapi=va:/dev/dri/renderD128 -filter_hw_device va \
            -f lavfi -i "testsrc2=size=${CX}x${CY}:rate=${FPS}" -frames:v $((FPS * 2)) \
            -vf format=nv12,hwupload -c:v h264_vaapi -profile:v high -low_power "$2" \
            -b:v "${VBITRATE}k" -maxrate "${VBITRATE}k" -f null - 2>&1) || rc=$?
    if [ "$rc" = 0 ]; then
        echo "gpu check: $1$([ "$2" = 1 ] && echo ' low-power') encodes ${CX}x${CY}@${FPS} - ok"
    else
        echo "gpu check: $1$([ "$2" = 1 ] && echo ' low-power') failed (exit $rc): $(printf '%s' "$out" | tail -n 2 | tr '\n' ' ')"
    fi
    return "$rc"
}

ENCODER="${OBS_ENCODER:-auto}"
VA_DRV=""; VA_LP=0
if [ "$ENCODER" != x264 ]; then
    if [ ! -e /dev/dri/renderD128 ]; then
        echo "gpu check: no /dev/dri/renderD128 in this container - is docker-compose.igpu.yml in COMPOSE_FILE?"
    elif ! command -v ffmpeg >/dev/null; then
        echo "gpu check: ffmpeg missing in the image, cannot test the iGPU"
    else
        case "${VA_DRIVER:-auto}" in
            iHD)    candidates="iHD:0" ;;
            i965)   candidates="i965:0" ;;
            iHD-lp) candidates="iHD:1" ;;
            *)      candidates="iHD:0 i965:0 iHD:1" ;;
        esac
        for c in $candidates; do
            if va_try "${c%%:*}" "${c#*:}"; then VA_DRV="${c%%:*}"; VA_LP="${c#*:}"; break; fi
        done
    fi
    if [ -n "$VA_DRV" ]; then
        ENCODER=vaapi
        export LIBVA_DRIVER_NAME="$VA_DRV"
    elif [ "$ENCODER" = vaapi ]; then
        echo "gpu check: OBS_ENCODER=vaapi but no driver variant could encode - the stream will not start"
        export LIBVA_DRIVER_NAME="${VA_DRIVER%-lp}"
        [ "$LIBVA_DRIVER_NAME" = auto ] && unset LIBVA_DRIVER_NAME
    else
        echo "gpu check: no working iGPU encoder - falling back to x264 on the CPU"
        ENCODER=x264
    fi
fi

B="$PROFILE/basic.ini"
for kv in "BaseCX=$CX" "BaseCY=$CY" "OutputCX=$CX" "OutputCY=$CY" "FPSType=0" "FPSCommon=$FPS"; do
    set_ini "$B" Video "${kv%%=*}" "${kv#*=}"
done
set_ini "$B" Output Mode Advanced
set_ini "$B" AdvOut TrackIndex 1
set_ini "$B" AdvOut Rescale false
set_ini "$B" AdvOut ApplyServiceSettings false
set_ini "$B" AdvOut AudioEncoder ffmpeg_aac
set_ini "$B" AdvOut Track1Bitrate "$ABITRATE"

# keyint_sec 2: Twitch never flips a stream to live with longer keyframe
# spacing, and rtmp_custom (see profile-basic.ini) does not enforce it.
if [ "$ENCODER" = vaapi ]; then
    # ffmpeg_vaapi_tex: the id OBS lists as "FFmpeg VAAPI H.264". The plain
    # ffmpeg_vaapi is registered as internal next to it and crashed OBS at
    # stream start here; the tex encoder picks its own frame path.
    set_ini "$B" AdvOut Encoder ffmpeg_vaapi_tex
    OPTS=""; [ "$VA_LP" = 1 ] && OPTS="low_power=1"
    printf '{"vaapi_device": "/dev/dri/renderD128", "profile": 100, "level": 40, "rate_control": "CBR", "bitrate": %s, "maxrate": 0, "bf": 0, "keyint_sec": 2, "ffmpeg_opts": "%s"}\n' \
        "$VBITRATE" "$OPTS" > "$PROFILE/streamEncoder.json"
    ENCODER="vaapi (${LIBVA_DRIVER_NAME:-default driver}${OPTS:+, $OPTS})"
else
    set_ini "$B" AdvOut Encoder obs_x264
    # OBS_X264_PRESET: veryfast is the quality default; superfast or
    # ultrafast when the CPU cannot keep up (live log: speed below 1.0x).
    case "${OBS_X264_PRESET:-veryfast}" in
        ultrafast|superfast|veryfast|faster|fast|medium) PRESET="${OBS_X264_PRESET:-veryfast}" ;;
        *) PRESET=veryfast ;;
    esac
    printf '{"rate_control": "CBR", "bitrate": %s, "preset": "%s", "profile": "high", "tune": "", "x264opts": "", "keyint_sec": 2}\n' \
        "$VBITRATE" "$PRESET" > "$PROFILE/streamEncoder.json"
    ENCODER="x264 ($PRESET)"
fi
echo "obs: ${CX}x${CY}@${FPS}, $ENCODER at ${VBITRATE} kbps, audio ${ABITRATE} kbps (fixed, set on every start)"

# OBS 31 split its config: global.ini holds only the migration marker (without
# it, OBS shows a blocking "unable to migrate" dialog on startup); user prefs
# live in user.ini; obs-websocket reads plugin_config/obs-websocket/config.json.
# All rewritten every start so OBS_WS_PASSWORD from .env always wins.
#
# That rewrite is also why global.ini.tmpl sets FirstRun=true. The key reads
# backwards: it means "the first run has already happened", and OBS offers its
# auto-configuration wizard when it is false. OBS flips it to true itself right
# after showing the wizard, but rewriting user.ini on every start put false
# back, so the wizard returned after every restart and rebuild.
printf '[General]\nPre31Migrated=true\n' > "$CONF/global.ini"
# OBS_PREVIEW=0 (default): OBS does not draw its preview. Compositing runs on
# the CPU here (llvmpipe), and the preview is a second full render of the
# canvas every frame that nobody sees while no one has the remote desktop
# open. The stream itself is unaffected. Right-click the preview area in the
# remote desktop -> "Enable Preview" to see it while arranging scenes; the
# next container start turns it off again.
case "${OBS_PREVIEW:-0}" in 1|true|yes) OBS_PREVIEW_ENABLED=true ;; *) OBS_PREVIEW_ENABLED=false ;; esac
export OBS_PREVIEW_ENABLED
envsubst '$OBS_PREVIEW_ENABLED' < /opt/obs-config-seed/global.ini.tmpl > "$CONF/user.ini"
mkdir -p "$CONF/plugin_config/obs-websocket"
cat > "$CONF/plugin_config/obs-websocket/config.json" <<EOF
{
    "alerts_enabled": false,
    "auth_required": true,
    "first_load": false,
    "server_enabled": true,
    "server_password": "${OBS_WS_PASSWORD}",
    "server_port": 4455
}
EOF

# Clear a stale X lock before starting the display server.
#
# `docker compose stop obs` (or any SIGTERM/SIGKILL) kills Xkasmvnc without
# letting it clean up, and `docker compose up -d obs` afterwards restarts the
# SAME container with its writable layer - /tmp included. The leftover lock
# then makes the X server refuse to start with "Server is already active for
# display 99", OBS finds no display, Qt aborts, and the container dies on
# loop with exit 139. Nothing in OBS's own log explains it, because OBS never
# gets far enough to open one - the only trace is on container stdout.
#
# Safe unconditionally: this runs as PID 1's child in a fresh container
# process tree, so any :99 server the lock refers to is already gone.
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99

# Same story for the browser engine: a crashed OBS leaves CEF's Singleton*
# lock files in its profile, and every later start then fails with
# "CEF failed to initialize. Exit code: 21" (profile in use) - every
# browser source (Testbild, BRB player, alerts) stays blank until removed.
find "$CONF/plugin_config/obs-browser" -maxdepth 2 -name 'Singleton*' -exec rm -f {} + 2>/dev/null || true

# KasmVNC is both the virtual display and the browser remote desktop
# (server-side WebP/JPEG encode, web client on :6080). Auth is disabled here
# because caddy's forward_auth gates /obs/* with the dashboard login.
#
# Rendering: with the iGPU passed in, KasmVNC offers DRI3 (-hw3d), so OBS
# composes every frame on the GPU and hands the texture straight to the
# VAAPI encoder. Without it OBS draws with llvmpipe on the CPU - at 1080p60
# that alone fills all cores and the stream stutters every few seconds.
# OBS_RENDER=software forces the CPU path.
start_x() {
    Xkasmvnc :99 -geometry 1920x1080 -depth 24 \
        -websocketPort 6080 -interface 0.0.0.0 \
        -httpd /usr/share/kasmvnc/www \
        -SecurityTypes None -DisableBasicAuth -FrameRate 60 "$@" &
    XPID=$!
    for _ in $(seq 1 50); do [ -e /tmp/.X11-unix/X99 ] && return 0; sleep 0.1; done
}
gl_renderer() { timeout 10 glxinfo -B 2>/dev/null | sed -n 's/^OpenGL renderer string: //p'; }

# A virtual display has no real vertical blank. With GPU OpenGL every buffer
# swap would wait for the fake one KasmVNC's X server reports, and OBS's
# render loop - which also produces the stream's frames - drops to ~10 fps.
# OBS paces its frames itself; swaps must not wait.
export vblank_mode=0 __GL_SYNC_TO_VBLANK=0

RENDER=software
if [ "${OBS_RENDER:-auto}" != software ] && [ -e /dev/dri/renderD128 ]; then
    unset LIBGL_ALWAYS_SOFTWARE
    start_x -hw3d -drinode /dev/dri/renderD128
    GL="$(gl_renderer)"
    case "$GL" in
        ""|*llvmpipe*|*softpipe*|*Software*)
            echo "render check: the iGPU gives no OpenGL here (${GL:-no answer}) - drawing on the CPU"
            kill "$XPID" 2>/dev/null || true; wait "$XPID" 2>/dev/null || true
            rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
            ;;
        *)  RENDER=gpu
            echo "render check: OBS draws on the iGPU ($GL)" ;;
    esac
fi
if [ "$RENDER" = software ]; then
    export LIBGL_ALWAYS_SOFTWARE=1
    [ -e /tmp/.X11-unix/X99 ] || start_x
    echo "render check: software OpenGL ($(gl_renderer)) - expect high CPU at 1080p60"
fi

# Dummy audio server so OBS's mixer has somewhere to live.
pulseaudio --daemonize=yes --exit-idle-time=-1 --disallow-exit || true

# Sunshine (Moonlight remote desktop): off unless ENABLE_SUNSHINE=1. Its
# ports are not published by docker-compose.yml, so unless you opened them
# yourself it was unreachable anyway - a process holding memory for nothing.
# Web UI (pairing) on :47990, credentials admin / $OBS_WS_PASSWORD unless
# SUNSHINE_PASSWORD is set.
case "${ENABLE_SUNSHINE:-0}" in
    1|true|yes)
        mkdir -p "$HOME/.config/sunshine"
        if [ ! -f "$HOME/.config/sunshine/sunshine.conf" ]; then
            printf 'capture = x11\nencoder = software\n' > "$HOME/.config/sunshine/sunshine.conf"
        fi
        sunshine --creds admin "${SUNSHINE_PASSWORD:-$OBS_WS_PASSWORD}" >/dev/null 2>&1 || true
        sunshine >/var/log/sunshine.log 2>&1 &
        ;;
esac

# Give Xvfb a moment before OBS attaches to it.
sleep 2

# Window manager (see obs/Dockerfile): title bars, close buttons, moving and
# resizing dialogs. Started after the X server is up, before OBS maps its
# first window.
openbox --sm-disable >/var/log/openbox.log 2>&1 &
sleep 0.5

exec obs --collection IRL --profile IRL \
     --disable-shutdown-check --disable-missing-files-check
