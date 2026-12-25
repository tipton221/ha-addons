# Finance server (without Home Assistant)

Runs the same Finance container as the Home Assistant add-on on an ordinary Ubuntu 24.04 machine, such as a small cloud server. The app's code and behavior are the same; only the host changes.

## Setup

On a fresh server, as root:

```sh
curl -fsSL https://raw.githubusercontent.com/tipton221/ha-addons/main/server/setup.sh -o setup.sh && bash setup.sh
```

The script installs Docker and git, clones this repository to `/opt/finance-server/src`, asks for the app's options (the same ones the add-on has; secrets are not shown as you type), saves them to `/opt/finance-server/data/options.json` (readable by root only), builds the container, and starts it. It ends with a short status that has no secrets in it.

- No ports are opened. The container's bundled Cloudflare Tunnel is the only way in, as with the add-on.
- The database and options live in `/opt/finance-server/data`, which is kept across updates and reruns.
- If another app on the server already has an Anthropic API key (`ANTHROPIC_API_KEY` in `/opt/<app>/env`), `update.sh` copies it once to `/opt/finance-server/data/claude.key` (readable by root only). A key removed or replaced in the app stays that way.
- Running `setup.sh` again keeps the data. Each option shows what's saved; Enter keeps it and a single dash clears it. Changing options restarts the app with them.

## Updates

A systemd timer (`finance-update.timer`) runs `update.sh` every minute (a quick look at GitHub when nothing changed). When the `main` branch has a new commit, it builds that version and swaps the container. It also keeps `update.sh`, `status.sh`, and `restore.sh` in `/opt/finance-server` current. Only one update runs at a time. If the build fails, or the new container doesn't finish starting within about a minute, the previous version keeps running and that commit isn't tried again until there is a newer one. To retry by hand: `/opt/finance-server/update.sh force`. Each run writes `data/update.json` (the running version, and any update in progress or failed), which the app shows at the bottom of Settings.

## Moving an existing app here

1. In the running app, open Settings, choose Download a Full Backup and save the file. It holds the bank connections: keep it private and delete it afterward.
2. Stop the old copy (for the add-on: stop it and turn off "Start on boot"), so only one copy syncs and sends notifications.
3. Copy the file to the server, for example `scp finance-backup-YYYY-MM-DD.db root@SERVER:/root/`.
4. On the server: `/opt/finance-server/restore.sh /root/finance-backup-YYYY-MM-DD.db`. It waits for an update that is running, checks a copy of the file, stops the app, keeps the current database next to it (`finance.db.before-restore-<time>`), puts the copy in its place, starts the app, and prints the status. The app always has one whole database, the previous one or the restored one. If this is cut off, run it again.
5. Run `bash setup.sh` again to set the web address and the Plaid keys, keeping the rest.
6. Point the web address at this server's tunnel. Passkeys belong to the web address, so they keep working when the address stays the same.

## Push notifications for the native app

The app's push notifications go through Apple, signed with an APNs key (`.p8`) from the Apple Developer account. Copy the key file to the server as `/opt/finance-server/data/apns.p8` (for example with `scp`, then `chmod 600`), and enter its Key ID when `setup.sh` asks. The Team ID and bundle ID come from the native app ID option.

## Useful commands

```sh
/opt/finance-server/status.sh         # short status, no secrets
docker logs --tail 50 finance          # app and tunnel logs
systemctl list-timers finance-update   # next update check
/opt/finance-server/update.sh force    # rebuild and restart now
```
