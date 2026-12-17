#!/usr/bin/env bash
# Shared helpers for install.sh and the host profiles.
#
# Sourced, never executed. Everything here is deliberately chatty: this script
# edits boot configuration and installs a Docker daemon on someone's server,
# and the person running it should be able to see what changed and undo it.

set -euo pipefail

# ------------------------------------------------------------------ look ---
# Colours and box-drawing only on a real terminal; piped into a file or a CI
# log the output stays plain ASCII.
TTY=0; [ -t 1 ] && TTY=1
UTF=0; case "$(locale charmap 2>/dev/null)" in UTF-8|utf8) UTF=1 ;; esac

if [ "$TTY" = 1 ]; then
    RED=$'\033[31m'; GRN=$'\033[32m'; YLW=$'\033[33m'; DIM=$'\033[2m'; BLD=$'\033[1m'; RST=$'\033[0m'
    ACC=$'\033[38;5;111m'   # the panel's accent blue, #7cb7ff, nearest of 256
else
    RED=; GRN=; YLW=; DIM=; BLD=; RST=; ACC=
fi
if [ "$UTF" = 1 ] && [ "$TTY" = 1 ]; then
    G_STEP='▍'; G_OK='✓'; G_WARN='!'; G_SKIP='·'; G_ASK='›'
    G_FULL='━'; G_EMPTY='─'; G_RULE='─'; G_SPIN='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
else
    G_STEP='=='; G_OK='+'; G_WARN='!'; G_SKIP='-'; G_ASK='>'
    G_FULL='#'; G_EMPTY='-'; G_RULE='-'; G_SPIN='|/-\'
fi

# Width of everything we draw: the terminal, but never wider than 72 columns.
ui_width() { local c; c=$(tput cols 2>/dev/null || echo 80); [ "$c" -gt 72 ] && c=72; echo "$c"; }
repeat()   { local i out=""; for ((i = 0; i < $2; i++)); do out+="$1"; done; printf '%s' "$out"; }

# mm:ss, or h:mm:ss past an hour.
fmt_dur() {
    local s=$1
    if [ "$s" -ge 3600 ]; then printf '%d:%02d:%02d' $((s / 3600)) $((s % 3600 / 60)) $((s % 60))
    else printf '%02d:%02d' $((s / 60)) $((s % 60)); fi
}
clock_at() { date -d "@$1" +%H:%M; }

# Started once per run; every step header shows the time since then.
UI_T0="${UI_T0:-$(date +%s)}"

banner() {
    local title="$1" sub="${2-}" w
    w=$(ui_width)
    printf '\n  %s%sexnfachstreamen%s  %s%s%s\n' "$BLD" "$ACC" "$RST" "$BLD" "$title" "$RST"
    [ -n "$sub" ] && printf '  %s%s%s\n' "$DIM" "$sub" "$RST"
    printf '  %s%s%s\n' "$DIM" "$(repeat "$G_RULE" $((w - 4)))" "$RST"
}

step() {
    local title="$*" w el pad
    w=$(ui_width); el=$(fmt_dur $(( $(date +%s) - UI_T0 )))
    pad=$(( w - 6 - ${#title} - ${#el} )); [ "$pad" -lt 1 ] && pad=1
    printf '\n  %s%s%s %s%s%s%*s%s%s%s\n' "$ACC" "$G_STEP" "$RST" "$BLD" "$title" "$RST" \
        "$pad" '' "$DIM" "$el" "$RST"
}
info()  { printf '    %s\n' "$*"; }
ok()    { printf '    %s%s%s %s\n' "$GRN" "$G_OK" "$RST" "$*"; }
warn()  { printf '    %s%s%s %s\n' "$YLW" "$G_WARN" "$RST" "$*"; }
die()   { printf '\n  %serror%s %s\n' "$RED$BLD" "$RST" "$*" >&2; exit 1; }
skip()  { printf '    %s%s %s%s\n' "$DIM" "$G_SKIP" "$*" "$RST"; }

# Every prompt has a default that is safe to accept, so a distracted operator
# holding Enter ends up with a working install rather than a broken one.
ask() {
    local prompt="$1" default="${2-}" reply
    if [ "${ASSUME_YES:-0}" = 1 ]; then printf '%s' "$default"; return; fi
    if [ -n "$default" ]; then
        read -r -p "    $ACC$G_ASK$RST $prompt $DIM[$default]$RST " reply </dev/tty || true
        printf '%s' "${reply:-$default}"
    else
        read -r -p "    $ACC$G_ASK$RST $prompt: " reply </dev/tty || true
        printf '%s' "$reply"
    fi
}

confirm() {
    local prompt="$1" default="${2:-y}" reply
    if [ "${ASSUME_YES:-0}" = 1 ]; then [ "$default" = y ]; return; fi
    read -r -p "    $ACC$G_ASK$RST $prompt $DIM[$([ "$default" = y ] && echo 'Y/n' || echo 'y/N')]$RST " reply </dev/tty || true
    reply="${reply:-$default}"
    [[ "$reply" =~ ^[YyJj] ]]
}

# ------------------------------------------------------------ long jobs ---
# How long the last run of each long job took, so the next estimate is this
# machine's own number instead of a guess. Git-ignored, root-owned is fine.
TIMES_FILE=.install-times
times_get() { { grep -E "^$1=" "$TIMES_FILE" 2>/dev/null || true; } | tail -1 | cut -d= -f2; }
times_set() {
    local tmp; tmp="$(mktemp)"
    { grep -vE "^$1=" "$TIMES_FILE" 2>/dev/null || true; printf '%s=%s\n' "$1" "$2"; } > "$tmp"
    cat "$tmp" > "$TIMES_FILE"; rm -f "$tmp"
}

# Seconds the image build will probably take. The OBS compile dominates and
# scales with cores; the ~300 MB CEF download adds a fixed part. A previous
# run on this machine beats any formula.
build_estimate() {
    local last cores
    last="$(times_get build)"
    if [ -n "$last" ]; then echo $(( last + last / 10 )); return; fi
    if docker image inspect exnfachstreamen-obs:local >/dev/null 2>&1; then echo 180; return; fi
    cores=$(nproc 2>/dev/null || echo 4)
    echo $(( 300 + 6000 / cores ))
}

# run_long NAME LABEL ESTIMATE_SECONDS cmd...
#
# Runs cmd with its output in a log file and draws one progress line instead:
# a bar against the estimate, elapsed time, the clock time it should be done
# by, and the build stage BuildKit is on. On failure the end of the log is
# printed. Without a terminal it just runs cmd in the open.
run_long() {
    local name="$1" label="$2" est="${3:-60}"; shift 3
    local log="/tmp/exnfachstreamen-$name.log" start pid rc=0 i=0 el pct fill w barw detail eta
    start=$(date +%s)

    if [ "$TTY" = 0 ]; then
        info "$label (estimate $(fmt_dur "$est"), log: $log)"
        "$@" 2>&1 | tee "$log" || rc=${PIPESTATUS[0]}
    else
        info "$label"
        info "${DIM}estimate ~$(( (est + 59) / 60 )) min, done around $(clock_at $((start + est)))  -  full log: $log$RST"
        "$@" >"$log" 2>&1 &
        pid=$!
        # Background jobs of a script ignore Ctrl-C, so pass it on ourselves.
        trap 'kill -TERM "$pid" 2>/dev/null; printf "\n"; die "interrupted - run the script again to continue"' INT TERM
        w=$(ui_width); barw=24
        printf '\n'
        while kill -0 "$pid" 2>/dev/null; do
            el=$(( $(date +%s) - start ))
            pct=$(( el * 100 / (est > 0 ? est : 1) )); [ "$pct" -gt 99 ] && pct=99
            fill=$(( pct * barw / 100 ))
            if [ "$el" -le "$est" ]; then
                eta="~$(fmt_dur $((est - el))) left, done ~$(clock_at $((start + est)))"
            else
                eta="taking longer than estimated"
            fi
            detail="$(tail -c 20000 "$log" 2>/dev/null | grep -aE '^#[0-9]+ \[' | tail -1 \
                      | sed -E 's/^#[0-9]+ //' | cut -c1-$((w - 8)))" || detail=""
            printf '\033[1A\r\033[2K    %s%s%s %s%s%s%s%s  %s  %s%s%s\n\033[2K      %s%s%s' \
                "$ACC" "${G_SPIN:$((i % ${#G_SPIN})):1}" "$RST" \
                "$ACC" "$(repeat "$G_FULL" "$fill")" "$DIM" "$(repeat "$G_EMPTY" $((barw - fill)))" "$RST" \
                "$(fmt_dur "$el")" "$DIM" "$eta" "$RST" \
                "$DIM" "${detail:-starting...}" "$RST"
            i=$((i + 1)); sleep 1
        done
        wait "$pid" || rc=$?
        trap - INT TERM
        printf '\033[1A\r\033[2K\033[1B\r\033[2K\033[1A\r'
    fi

    el=$(( $(date +%s) - start ))
    if [ "$rc" -ne 0 ]; then
        warn "$label failed after $(fmt_dur "$el") - last lines of $log:"
        tail -n 40 "$log" | sed 's/^/      /'
        die "$label failed (exit $rc). Fix the cause, then run the script again."
    fi
    times_set "$name" "$el"
    ok "$label done in $(fmt_dur "$el")"
}

# A boxed summary: title, then "label  value" rows. Values may hold colours.
summary_box() {
    local title="$1" w line; shift
    w=$(ui_width)
    line="$(repeat "$G_RULE" $((w - 4)))"
    printf '\n  %s%s%s\n' "$DIM" "$line" "$RST"
    printf '  %s%s%s\n\n' "$BLD" "$title" "$RST"
    while [ $# -ge 2 ]; do
        printf '    %s%-11s%s %s\n' "$DIM" "$1" "$RST" "$2"
        shift 2
    done
    printf '\n  %s%s%s\n' "$DIM" "$line" "$RST"
}

# Timestamped backup before touching anything the OS owns. Not .bak alone:
# re-running the installer must never overwrite the pristine original with an
# already-modified copy.
backup_file() {
    local f="$1"
    [ -f "$f" ] || return 0
    local b
    b="${f}.pre-exnfachstreamen.$(date +%Y%m%d-%H%M%S)"
    cp -a "$f" "$b"
    info "backup: $b"
}

need_root() { [ "$(id -u)" -eq 0 ] || die "run this as root (or with sudo)"; }

have() { command -v "$1" >/dev/null 2>&1; }

# The address the outside world reaches this machine on. Used to check the A
# record before Caddy ever talks to Let's Encrypt, because a wrong record there
# costs an hour of rate-limit rather than an error message.
public_ipv4() {
    local ip
    ip="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)"
    # Behind NAT (a VM at home, some clouds) the route source is a private
    # address nobody outside can reach. Ask Cloudflare, which the stack
    # depends on anyway, what address it sees instead.
    case "$ip" in
        ""|10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*)
            ip="$(curl -4 -fsS --max-time 4 https://1.1.1.1/cdn-cgi/trace 2>/dev/null \
                  | sed -n 's/^ip=//p')" || true ;;
    esac
    printf '%s' "$ip"
}

# What the ingest hostname resolves to right now, asked at Cloudflare's
# resolver so a stale local cache does not lie.
# Minimal Ubuntu has no dig, so DNS-over-HTTPS at 1.1.1.1 via curl comes
# next. Always succeeds (prints nothing when unresolved): callers assign it
# under set -e.
resolve_a() {
    local out=""
    if have dig; then
        out="$(dig +short A "$1" @1.1.1.1 2>/dev/null | grep -E '^[0-9.]+$' | tail -1)" || true
    else
        out="$(curl -fsS --max-time 4 -H 'accept: application/dns-json' \
                 "https://1.1.1.1/dns-query?name=$1&type=A" 2>/dev/null \
               | grep -oE '"data":"[0-9.]+"' | tail -1 | cut -d'"' -f4)" || true
        [ -n "$out" ] || out="$(getent ahostsv4 "$1" 2>/dev/null | awk '{print $1; exit}')" || true
    fi
    printf '%s' "$out"
}

# Show the exact DNS record the ingest hostname needs, then offer to wait
# until it resolves to this server - so the camera connects on the first try.
ingest_dns_help() {
    local host="$1" myip got
    myip="$(public_ipv4)"
    [ -n "$myip" ] || { warn "could not find this server's public IPv4"; return 0; }
    printf '\n    %sCreate this record at your DNS provider:%s\n\n' "$BLD" "$RST"
    printf '      %sType%s     A\n'      "$DIM" "$RST"
    printf '      %sName%s     %s%s%s\n' "$DIM" "$RST" "$BLD" "$host" "$RST"
    printf '      %sValue%s    %s%s%s%s\n' "$DIM" "$RST" "$BLD$ACC" "$myip" "$RST" "  ${DIM}(this server)$RST"
    printf '      %sProxy%s    DNS only - grey cloud on Cloudflare\n' "$DIM" "$RST"
    printf '      %sTTL%s      Auto\n\n' "$DIM" "$RST"
    info "${DIM}On Cloudflare the name field only needs the part before your domain.$RST"
    info "${DIM}The orange cloud would block SRT/SRTLA: its proxy carries no UDP.$RST"

    while :; do
        got="$(resolve_a "$host")"
        if [ "$got" = "$myip" ]; then ok "$host -> $myip"; return 0; fi
        [ -n "$got" ] && warn "$host currently points at $got, not $myip" \
                      || info "$host does not resolve yet"
        # Unattended runs check once; waiting needs someone to set the record.
        [ "${ASSUME_YES:-0}" = 1 ] && return 0
        confirm "Set it now and press Enter to check again? (n = later)" y || {
            skip "continuing - the camera cannot connect until the record is right"
            return 0
        }
    done
}

# ---------------------------------------------------------------- .env ---
# Prints nothing (and still succeeds) for a missing key: callers use it in
# assignments, where a failing grep would end the script silently under
# set -e -o pipefail.
env_get() { { grep -E "^$1=" .env 2>/dev/null || true; } | tail -1 | cut -d= -f2-; }

# Set KEY=VALUE in .env, replacing an existing line or appending a new one.
# VALUE goes through awk -v, not sed, so a token full of / + = cannot break it.
env_set() {
    local key="$1" val="$2" tmp
    tmp="$(mktemp)"
    if grep -qE "^$key=" .env; then
        awk -v k="$key" -v v="$val" 'index($0, k"=")==1 {print k"="v; next} {print}' .env > "$tmp"
    else
        cat .env > "$tmp"; printf '%s=%s\n' "$key" "$val" >> "$tmp"
    fi
    cat "$tmp" > .env; rm -f "$tmp"   # cat, not mv: keeps .env's mode 600
}

# Fill in the Cloudflare-tunnel keys on an .env written before they existed
# (or with the template's placeholder still in it). Shared by install.sh and
# update.sh, so an existing server migrates on its next update.
ensure_tunnel_env() {
    local cur
    cur="$(env_get TUNNEL_TOKEN)"
    if [ -z "$cur" ] || [ "$cur" = change-me ]; then
        info "Cloudflare Tunnel token: Zero Trust -> Networks -> Tunnels ->"
        info "Create a tunnel (Cloudflared) -> copy the string after --token"
        cur="$(ask 'Tunnel token')"
        [ -n "$cur" ] || die "TUNNEL_TOKEN is required - cloudflared is the only way to reach the panel"
        env_set TUNNEL_TOKEN "$cur"
        ok "TUNNEL_TOKEN saved"
    else
        skip "TUNNEL_TOKEN already set"
    fi

    cur="$(env_get INGEST_HOST)"
    if [ -z "$cur" ] || [ "$cur" = ingest.example.com ]; then
        info "Cameras need a separate DNS-only (grey cloud) hostname for SRT/SRTLA -"
        info "UDP does not go through the tunnel."
        info "This server's address for that record: $BLD$ACC$(public_ipv4)$RST"
        cur="$(ask 'Ingest hostname (A record -> this server, grey cloud)' "ingest.$(env_get DOMAIN)")"
        env_set INGEST_HOST "$cur"
        ok "INGEST_HOST=$cur"
        ingest_dns_help "$cur"
    else
        skip "INGEST_HOST=$cur"
    fi
}

# ------------------------------------------------------------------ mode ---
# single: one login (DASH_USER), one streamer - the classic setup.
# multi:  several streamers, each with an own stream key, OBS, watchdog, BRB
#         and Twitch list, plus team accounts with roles. Needs the
#         provisioner service (compose profile "multi"), which holds the Docker
#         socket to create per-streamer containers.
#
# Asked once and remembered in .env as STACK_MODE; MODE_OVERRIDE (install.sh
# --mode) changes it. Existing installs from before this option default to
# single, which is exactly what they were.
ensure_mode_env() {
    local mode
    mode="${MODE_OVERRIDE:-$(env_get STACK_MODE)}"
    if [ -z "$mode" ]; then
        info "single = one login, one streamer."
        info "multi  = several streamers (each its own OBS, ~1-2 GB RAM each)"
        info "         and team accounts with roles (viewer / operator / owner)."
        mode="$(ask 'Users - single or multi' single)"
    fi
    case "$mode" in
        single|multi) ;;
        *) die "mode must be single or multi" ;;
    esac
    env_set STACK_MODE "$mode"

    if [ "$mode" = multi ]; then
        [ -n "$(env_get PROVISION_TOKEN)" ] || env_set PROVISION_TOKEN "$(openssl rand -hex 24)"
        env_set STACK_DIR "$PWD"
        env_set COMPOSE_PROJECT_NAME exnfachstreamen
        env_set COMPOSE_PROFILES multi
        [ -f docker-compose.tenants.yml ] || printf '{"services": {}}\n' > docker-compose.tenants.yml
    else
        env_set COMPOSE_PROFILES ""
    fi
    sync_compose_file
    ok "mode: $mode"
}

# Keep docker-compose.tenants.yml in COMPOSE_FILE exactly when in multi mode,
# so a plain `docker compose up -d` (update.sh) manages every streamer's
# containers too.
sync_compose_file() {
    local cur mode
    cur="$(env_get COMPOSE_FILE)"; mode="$(env_get STACK_MODE)"
    [ -n "$cur" ] || return 0
    cur="$(printf '%s' "$cur" | tr ':' '\n' | grep -vx 'docker-compose.tenants.yml' | paste -sd: -)"
    [ "$mode" = multi ] && cur="$cur:docker-compose.tenants.yml"
    env_set COMPOSE_FILE "$cur"
}

# ----------------------------------------------------------- resolution ---
# Canvas size lives in the OBS profile seed, a tracked file install.sh edits in
# place. That edit is a local modification as far as git is concerned, so
# update.sh reads it out first, resets the file, pulls, and writes it back.
# (The watchdog asks OBS for the canvas size itself.)
current_resolution() {
    sed -n 's/^BaseCY=\([0-9]*\).*/\1/p' obs/config/profile-basic.ini | head -1
}

apply_resolution() {
    # 1080 is the quality preset: 60 fps at 7000 kbps. Above Twitch's
    # published 6000 recommendation, but accepted by its ingest; check the
    # stream health in Twitch Inspector after changing it.
    local cw ch fps vb
    case "$1" in
        720)  cw=1280; ch=720;  fps=30; vb=4500 ;;
        1080) cw=1920; ch=1080; fps=60; vb=7000 ;;
        *) die "resolution must be 720 or 1080" ;;
    esac
    sed -i -E "s/^BaseCX=.*/BaseCX=$cw/;   s/^BaseCY=.*/BaseCY=$ch/;
               s/^OutputCX=.*/OutputCX=$cw/; s/^OutputCY=.*/OutputCY=$ch/;
               s/^FPSCommon=.*/FPSCommon=$fps/;
               s/^VBitrate=.*/VBitrate=$vb/" obs/config/profile-basic.ini
    ok "${cw}x${ch}@${fps} @ ${vb} kbps, written to the OBS profile seed"
}

# nginx resolves the dashboard hostname for its on_publish callback once, at
# config load, and caches the container IP. If the dashboard was recreated
# after ingest, RTMP publishes get rejected with nothing in any log to show it.
restart_ingest_after_up() {
    sleep 5
    docker compose restart ingest >/dev/null
}

# --------------------------------------------------------------- app user ---
# The stack gets its own system account: it owns the checkout, .env and
# data/, has no password and no login shell, and is in the docker group so
# `sudo -u <user> docker compose ...` works without root. Created by
# install.sh, remembered in .env as APP_USER for update.sh and uninstall.sh.
#
# The containers themselves are still started by the Docker daemon, as
# before - this account separates the files, not the container processes.
APP_USER_COMMENT="exnfachstreamen app user"
APP_USER_DEFAULT=exnfachstreamen

ensure_app_user() {
    local u="$1" home="/var/lib/$1"
    if id "$u" >/dev/null 2>&1; then
        skip "user $u exists"
    else
        useradd --system --user-group --create-home --home-dir "$home" \
                --shell /usr/sbin/nologin --comment "$APP_USER_COMMENT" "$u"
        ok "created system user $u (no password, no login shell)"
    fi
    getent group docker >/dev/null && usermod -aG docker "$u"
    # The checkout now belongs to $u, so a plain `git pull` as root would hit
    # "dubious ownership". Mark this one directory safe system-wide.
    if ! git config --system --get-all safe.directory 2>/dev/null | grep -qxF "$PWD"; then
        git config --system --add safe.directory "$PWD"
        ok "git may be used as root in $PWD (safe.directory)"
    fi
}

# Everything in the checkout back to the app user. Re-run after anything that
# writes as root: git pulls, the installer's edits, and the containers, which
# create files under data/ as root.
chown_app() {
    local u="${1:-}"
    [ -n "$u" ] && id "$u" >/dev/null 2>&1 || return 0
    chown -R "$u:$u" .
    [ -f .env ] && chmod 600 .env
    return 0
}

# git run as root on a checkout owned by the app user: git refuses that
# ("dubious ownership") unless the directory is marked safe for this call.
# Root, not the app user, so a deploy key in /root/.ssh keeps working.
g() { git -c safe.directory="$PWD" "$@"; }
