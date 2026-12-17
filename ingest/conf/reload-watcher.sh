#!/bin/sh
# Reloads nginx when the dashboard changes a streamer's restream file
# (restream.d/tenant-<id>.conf: added, changed or removed). Polls names,
# mtimes and sizes every 3 s instead of using inotify - one package less, and
# a few seconds before a new Twitch channel goes live do not matter.
DIR=/etc/nginx/restream.d
last=""

while true; do
    cur=$(stat -c '%n %Y %s' "$DIR"/*.conf 2>/dev/null | md5sum)
    if [ "$cur" != "$last" ]; then
        if [ -n "$last" ]; then
            echo "[reload-watcher] restream config changed, reloading nginx"
            nginx -s reload -c /etc/nginx/nginx.conf 2>&1 || \
                echo "[reload-watcher] reload failed (nginx not up yet?)"
        fi
        last="$cur"
    fi
    sleep 3
done
