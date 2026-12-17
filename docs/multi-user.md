# Single or multi

`install.sh` asks once and stores the answer in `.env` as `STACK_MODE`.
Switch later with `./install.sh --mode multi` (or `--mode single`).

| | single | multi |
|---|---|---|
| Logins | one (`DASH_USER` in `.env`) | the built-in admin plus accounts made in the panel |
| Streamers | one | as many as the server carries (each its own OBS) |
| Extra service | - | `provisioner` (has the Docker socket) |

## Multi: streamers

A streamer is a complete pipeline of its own:

- an own **stream key** (SRT, SRTLA and RTMP, same as before)
- an own **OBS** (`obs-<id>`) and **watchdog** (`watchdog-<id>`) container
- own scenes, live scenes, Auto-BRB switch, BRB media and clip settings
- own **Twitch destinations** (nginx application `restream-<id>`)
- an own remote desktop at `/obs/<id>/...`

The streamer from before multi mode is `main`. It keeps its keys in `.env`
and its data in `data/config` and `data/media`, so switching an existing
install to multi changes nothing for it.

Add streamers under **Server → Streamers**. The dashboard generates the keys,
registers them in sls and writes the nginx config; the provisioner then
writes `docker-compose.tenants.yml` and starts the two containers. The first
start of a new OBS takes about a minute.

Deleting a streamer removes its containers and keys. Its files
(`data/tenants/<id>/`) and its OBS scene volume (`obs_config_<id>`) stay on
disk; remove them by hand once you are sure:

```bash
rm -rf data/tenants/<id>
docker volume rm exnfachstreamen_obs_config_<id>
```

## Multi: accounts and roles

The built-in admin from `.env` always exists and is always a server admin;
its password can only be changed in `.env`, so losing `data/users.json` can
never lock you out.

Further accounts are created under **Server → Accounts** (admin only).
An admin sees every streamer. Everyone else sees only the streamers whose
team they are in, with one role each:

| Role | May |
|---|---|
| viewer | see the control room: state, scenes, bitrate |
| operator | start/stop, switch scenes, Auto-BRB, live scenes, Fix A/V, mute, BRB media, clips, Remote OBS, see the encoder URLs (they contain the key) |
| owner | everything an operator may, plus Twitch destinations and the team |

Owners manage their team under **Team**; the accounts themselves are made by
an admin.

## The provisioner

The one container with `/var/run/docker.sock` - which is root on the host, so
it is kept narrow:

- no published port, not routed by Caddy, every request needs
  `PROVISION_TOKEN`
- it accepts a single instruction: "sync containers to `data/tenants.json`"
- ids are checked against the same pattern as in the dashboard before they
  appear in a compose file

It mounts the checkout at its real path (`STACK_DIR`), so `./data/...` in the
generated file means the same folder to the Docker daemon.

`update.sh` rebuilds the OBS and watchdog images once; every streamer's
containers use those same images (`exnfachstreamen-obs:local`,
`exnfachstreamen-watchdog:local`) and are restarted by the normal
`docker compose up -d`.
