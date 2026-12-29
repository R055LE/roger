# Deploying roger

Pull-based continuous deployment, built for a host with **no inbound path from the internet**.
Nothing pushes *in* — the host only ever reaches *out*, so no ports are exposed and no deploy
credential lives off-box.

```
push to main ──▶ GitHub Actions ──▶ ghcr.io/r055le/roger:main
                                              │
                        deploy host: roger-deploy.timer (every 5 min)
                                              │
                     docker compose pull + up -d  (secrets via sops)
```

- **`release.yml`** builds the image on every push to `main`, scans it with **Trivy** (build → scan →
  push, so a vulnerable image never reaches GHCR), publishes it (public, no secrets baked in — SBOM +
  provenance attestations), and **signs it keyless with cosign** (Fulcio/Rekor, no private key).
- **`roger-deploy.timer`** on the host polls that tag every 5 minutes, **verifies the cosign
  signature** against the release workflow's OIDC identity, and redeploys only when the image digest
  changed. A bad or missing signature fails the deploy closed. Docker's `restart: unless-stopped`
  keeps roger running across reboots; the timer keeps it *current*.

## Pieces

| File | Role |
|---|---|
| `bootstrap.sh` | Install Docker + compose + age + sops + cosign on the host. Idempotent. |
| `roger-deploy.sh` | Pull + **cosign verify** + `up -d`. Installed as `/usr/local/bin/roger-deploy`. |
| `roger-deploy.service` / `.timer` | systemd oneshot + 5-minute poll timer. |
| `install-systemd.sh` | Install the above and enable the timer (runs the deploy as the invoking user). |

## Inviting the bot

Roger needs a Discord application + bot user (Developer Portal → your app). Two things must be set
correctly, both in service of least privilege (ARCHITECTURE §2.4):

**Gateway intents — Message Content and Presence stay OFF, always.** Roger asserts this at startup
(against what its own gateway connection requests) and refuses to run if either is on.

**Optional private history review.** With explicit operator approval, enable Message
Content for the application in the Developer Portal. Leave gateway subscriptions
unchanged. Roger checks the application flag on each review and both parties need
View Channel and Read Message History. Test with a harmless message and verify
that removing access stops pagination. Revoke the app flag to disable review.

**Optional member moderation.** Moderate Members (Timeout Members in Discord)
requires explicit approval. Grant it only if timeouts are wanted, and check
Roger's position relative to the intended targets. The invite permissions
below omit it. `/status` shows whether it is available. Revoking the permission
blocks changes. Discord continues to enforce existing expiries.

**Server Members — off by default, optional.** Leave it disabled unless you want `delete_role`'s
confirm dialog and the `list_role_members` tool to show who currently holds a role (ADR-0008).
Flipping this portal toggle does **not** give Roger a live member cache or member-change events —
those stay off regardless, since Roger's gateway connection never requests the Members intent
(`Intents.default()`, §2.1). It only unlocks the on-demand REST lookup in `roger/tools/members.py`;
leave it off and both tools fall back to "Roger cannot see who currently holds it" / "unavailable."

**Invite with only the permissions the tools use — never Administrator.** Use OAuth2 → URL Generator
with scopes `bot` and `applications.commands`, and tick exactly:

| Permission | Why |
|---|---|
| View Channels | read the structure it manages |
| Manage Channels | create and edit channels |
| Manage Roles | create (zero-perm) roles and set channel overwrites |
| Send Messages | post curated stories, `post_message`, and the forum-post tools |
| Embed Links | support links and other bot features |
| Add Reactions | the `add_reaction` tool |
| Read Message History | Discord requires it to react to a message, and to remove its own reaction |
| Change Nickname | the `set_nickname` tool (its own nick only) |
| View Audit Log | the `list_audit_log` tool |
| Manage Guild | the `list_invites` tool |
| Manage Webhooks | the `list_webhooks` tool |

That full checklist is permission integer **`872500464`**. The last six are for tools that fail with
a clear message rather than break anything if their permission is missing — drop any of them and
only that one tool goes dark; grant it to Roger's role later without a re-invite if you'd rather.
`Manage Roles` is the broad one — but Roger only ever creates
zero-permission roles and applies overwrites from a fixed allowlist, so the tool surface is far
narrower than the gateway grant (ARCHITECTURE §2.6, §2.7). `Manage Guild` is broader still for what
it's used for — Discord has no narrower bit for "list a server's invites," so this is a case of
granting a wide-sounding permission for a single narrow read, the same tradeoff as `Manage Roles`.
Do **not** grant Administrator; nothing Roger does needs it. (`list_scheduled_events` needs none of
these — scheduled events aren't privileged data.)

**`/gigabrain` needs no additional scopes.** It only ever calls the read-only tools above — View
Audit Log, Manage Guild, and Manage Webhooks are the only entries in that set that need anything
beyond View Channels, and they're already in this checklist.

**Role hierarchy — matters now that Roger assigns roles.** Hierarchy governs *role and member*
actions, not channel edits: a bot can only assign/remove roles positioned below its own top role.
`edit_channel` is still gated by Manage Channels, not by hierarchy, and role *creation* still
sidesteps this entirely (a newly created role lands at the bottom of the list automatically). But
`add_member_role`/`remove_member_role` act on *existing* roles, which can sit anywhere — if the
target role is above Roger's own role, Discord returns 403 and the tool fails with a clear message
pointing back here rather than a raw error. Put Roger's role reasonably high in the list (above
whatever roles the owner actually wants to hand out) if that failure mode gets in the way.

## First-time provision

Run from a checkout, against a host you can reach over SSH. Set `HOST` to that host.

```bash
HOST=your-deploy-host

# 1. Host prep: Docker, compose, age, sops.
ssh "$HOST" 'sudo bash -s' < deploy/bootstrap.sh

# 2. Generate the age key ON the host and print only its PUBLIC recipient.
ssh "$HOST" 'mkdir -p ~/.config/sops/age && \
  test -f ~/.config/sops/age/keys.txt || age-keygen -o ~/.config/sops/age/keys.txt; \
  chmod 600 ~/.config/sops/age/keys.txt; age-keygen -y ~/.config/sops/age/keys.txt'
#    -> put the age1... line into .sops.yaml (replace the placeholder), commit it.
#    -> keep an offline backup of the private key file. It is the only thing that can decrypt
#       roger.env, and it is never committed.

# 3. Provision the deploy dir and the encrypted env.
ssh "$HOST" 'sudo install -d -o "$USER" -g "$USER" /opt/roger && \
             sudo install -d /opt/roger/data && sudo chown 10001:10001 /opt/roger/data'
scp compose.yaml .sops.yaml "$HOST":/opt/roger/
scp roger.env "$HOST":/opt/roger/roger.env        # plaintext, transits SSH only
ssh "$HOST" 'cd /opt/roger && sops -e -i roger.env'  # encrypt in place; never committed

# 4. Install the deploy timer (must run via sudo so it picks up the deploy user).
scp -r deploy "$HOST":/tmp/roger-src
ssh "$HOST" 'sudo bash /tmp/roger-src/install-systemd.sh'

# 5. First deploy (the timer also fires within ~2 min of boot / install).
ssh "$HOST" 'sudo systemctl start roger-deploy.service'
ssh "$HOST" 'docker logs --tail 20 "$(docker ps -q --filter name=roger)"'
```

> **One-time GHCR step:** the first `release.yml` run publishes the package **private** by
> default. Make it public once in the package's settings → *Change visibility → Public*, so the
> host can pull without a token. After that, nothing else is manual.

The `/opt/roger/data` chown to `10001` matches the image's runtime uid (see `Dockerfile`), so the
read-only container can write the SQLite DB into the bind mount.

## Day-to-day

- **Ship a change:** push to `main`. CI gates it, the image builds, the host redeploys within
  ~5 minutes. Nothing else to do.
- **Deploy now:** `ssh "$HOST" 'sudo systemctl start roger-deploy.service'`.
- **Watch logs:** `journalctl -u roger-deploy.service -f` (deploys) or
  `docker logs -f "$(docker ps -q --filter name=roger)"` (the bot). Use plain `docker`, not
  `docker compose` — any compose subcommand re-interpolates the file and needs the decrypted
  env, so wrap those as `sops exec-env /opt/roger/roger.env 'docker compose … <cmd>'`.
- **Change config/secrets:** `cd /opt/roger && sops roger.env`, save, then trigger a deploy.
  `up -d` recreates the container with the new env.
- **Smoke-test the live deployment:** `docker exec "$(docker ps -q --filter name=roger)" python -m
  roger.smoke_test` — runs real requests against the real Discord API and prints pass/fail per
  check plus token spend. On-demand only, not part of CI or the deploy timer; see the module
  docstring for exactly what it does and deliberately doesn't cover.
- **Preview a curated story:** as the owner, ask `/roger preview the curated post`. The
  `preview_curated` tool returns a draft with its exact supporting source excerpts, or a
  no-post result. It uses the curated model budget but does not send to the news channel
  or mark any Scout item seen. Leave `CURATED_CHANNEL_ID` blank during preview review.
- **Public cutover:** reuse the existing public Digest channel ID as `CURATED_CHANNEL_ID`.
  Stop `roger-deploy.timer` before merging the cutover PR so its five-minute poll cannot
  deploy the new image ahead of the config. After the signed image is ready, stage that
  encrypted setting with the cutover Compose file, start `roger-deploy.service` once, verify
  the bot, and restart the timer. The old Digest schedules then leave with the same deploy
  that enables curated posting.

## Metrics exposure

Compose publishes Roger's unauthenticated Prometheus endpoint on `127.0.0.1:9108` by default. A
Prometheus process on the Docker host can scrape `localhost:9108` without exposing operational
metrics to the LAN. `METRICS_HOST_PORT` changes the host-side port.

If Prometheus runs on another host, set `METRICS_BIND_ADDRESS` in `roger.env` to one trusted private
host interface and point the scrape target at it. Do not use `0.0.0.0` or expose this port to an
untrusted network: the endpoint has no authentication or TLS and includes build, spend, feed and
audit-tally information.

`METRICS_PORT=0` disables Roger's metrics server. Compose keeps a valid loopback mapping to the fixed
container port, but no process listens behind it.

## Notes

- **Pinning vs. tracking.** Third-party deps (base image, Python packages, sops) are pinned.
  roger's *own* image tracks the `:main` channel on purpose — that's what continuous deploy is.
  For release-gated prod, point `compose.yaml` at a `:sha-<...>` tag and bump it deliberately.
- **Why not watchtower.** It needs the Docker socket (root-equivalent) and nudges toward
  auto-`latest`. A plain `compose pull` on a timer is a smaller attack surface and keeps the
  version story honest.
- **Signature gate.** `roger-deploy.sh` runs `cosign verify` between pull and `up`, pinned to the
  release workflow's identity (`…/release.yml@refs/heads/main`) and the GitHub OIDC issuer. The gate
  fails **closed**: no cosign, or an unsigned/tampered image, aborts the deploy and the last-good
  container keeps running. `bootstrap.sh` installs cosign; if you enabled the gate on an already-
  provisioned host, install cosign to `/usr/local/bin` first or the timer's deploys will (safely) halt.
- **Image cleanup.** Pruning belongs in coordinated host maintenance. On a shared Docker daemon,
  cleanup must hold every image consumer's project lock so it cannot overlap a pull or run. Updating
  this repository does not update the installed host-side deploy script; install the approved script
  explicitly before relying on the change.
- **Later, over a private overlay.** If the host joins a mesh VPN, a push-on-merge deploy
  (Actions → SSH over the overlay) becomes possible without exposing the host. The pull timer is
  a fine permanent fallback either way.
