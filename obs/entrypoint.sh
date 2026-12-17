#!/bin/bash
set -e

CONF="$HOME/.config/obs-studio"
mkdir -p "$CONF/basic/profiles/IRL" "$CONF/basic/scenes"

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

# Hardware encoding when the iGPU is passed in (docker-compose.igpu.yml) and
# its VA driver can encode H.264 with the full EncSlice path; x264 otherwise.
# OBS_ENCODER=x264 or vaapi in .env overrides the detection.
ENCODER="${OBS_ENCODER:-auto}"
if [ "$ENCODER" = auto ]; then
    ENCODER=x264
    if [ -e /dev/dri/renderD128 ] && command -v vainfo >/dev/null \
        && vainfo --display drm --device /dev/dri/renderD128 2>/dev/null \
           | grep -qE 'VAProfileH264(High|Main)[[:space:]]*:[[:space:]]*VAEntrypointEncSlice$'; then
        ENCODER=vaapi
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
    printf '{"vaapi_device": "/dev/dri/renderD128", "profile": 100, "level": 40, "rate_control": "CBR", "bitrate": %s, "maxrate": 0, "bf": 0, "keyint_sec": 2}\n' \
        "$VBITRATE" > "$PROFILE/streamEncoder.json"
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
Xkasmvnc :99 -geometry 1920x1080 -depth 24 \
    -websocketPort 6080 -interface 0.0.0.0 \
    -httpd /usr/share/kasmvnc/www \
    -SecurityTypes None -DisableBasicAuth -FrameRate 60 &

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
