# Running desman-registry on a server

Operators can use DESMAN remotely. See the [operator mode guide](operator.md).

`desman-registry` is the registry of desman-global (ADR 0004). Nodes register with it, send
heartbeats and fetch the records signed by the root. It runs on the owner's server and speaks
plain HTTP on `127.0.0.1`. **TLS comes from a reverse proxy** in front of it (Caddy or nginx,
both described below). Never expose the plain port to the internet.

What the registry keeps, in its own directory (`~/.local/share/desman-registry`, or
`$DESMAN_REGISTRY_DIR`, or `--dir`):

| File | What it is |
|---|---|
| `registry.db` | SQLite: nodes, signed records, nonces, the journal |
| `root.key` | The root's private key. **Readable by its owner only (0600). Keep an offline copy.** |
| `operator.key` | The registry's own operator key, created by the first `assign` |
| `appointer.key` | The key the registry appoints cluster operators with, by itself (`appointer create`; ADR 0006) |

The registry reads no `config.json` and keeps no API key. Nodes send only their public key,
what they lend (provider, model, fingerprint of the API key) and signatures.

## 1. Install

```bash
sudo useradd --system --create-home --home-dir /srv/desman desman
sudo -iu desman
git clone https://github.com/Temporary-Bot-5/DESMAN-P.git
cd DESMAN-P
python3 -m venv .venv && .venv/bin/pip install -e .
```

The clock matters: a request signed more than 5 minutes away from the server's time is
refused. Keep NTP on (`timedatectl` should show `System clock synchronized: yes`).

## 2. The root key

The root key signs assignments of operators and revocations. Its public half is
`src/desman/net/root.pub` in the repository, and nodes trust nothing else. Put the private half
in the registry's directory:

```bash
install -m 700 -d ~/.local/share/desman-registry
install -m 600 /path/to/root.key ~/.local/share/desman-registry/root.key
```

A key whose public half is not `root.pub` is refused before anything is signed. **Make an
offline copy of `root.key`** (an encrypted USB stick in a drawer, not another server). If it is
lost, nothing new can be signed. If it leaks, `root.pub` has to change in a release, and every
person has to approve that change on their machine (`desman protected approve`).

## 3. Assign the registry's operator

```bash
.venv/bin/desman-registry assign            # the registry's own key, all scopes, 90 days
.venv/bin/desman-registry log
```

`assign PUBLIC_KEY.pem --scope tasks --days 30` assigns someone else's key instead. Renew the
assignment before it ends: run the same command again.

### The trust list

Nodes take no work unless they hold a fresh **trust list**: a record signed with the root key
that names every assignment and revocation in effect. If the registry hid a revocation (if it
was broken into, say), nodes would notice something missing from the list and stop taking work.
Each `assign` and `revoke` signs a new list lasting 7 days. Nodes accept a list only for
2 days after it is signed, so the daily timer matters. Sign one again every day from a timer (`crontab -e` as `desman`):

```cron
0 4 * * * /srv/desman/DESMAN-P/.venv/bin/desman-registry daily --days 7 --keep 14
```

`desman-registry trust show` says which list is handed out and until when. A list lasts 30
days at most (`--days`), but concealment is bounded by the 2-day age limit.

## 3a. The registry catalog

New participants do not type the registry's address: DESMAN reads
`https://temporary-bot-5.github.io/DESMAN-P/registries.json` (the repository's
`site/registries.json`, deployed with the site), checks the root's signature and asks each listed
registry's `/healthz`. Sign it here, where `root.key` is, and commit the file:

```bash
desman-registry catalog sign --entry https://registry.example.org "Registry name" \
  --note "Optional note" --days 180 --out site/registries.json
desman-registry catalog show site/registries.json   # verifies it and prints the entries
```

Repeat `--entry URL NAME [--note TEXT]` for each registry. **The signature expires** (180 days by
default; `catalog show` prints the date): sign it again before then, or every new participant has
to type the address by hand. Signing again is also how a registry is added or removed.

## 4. Run it as a service

`/etc/systemd/system/desman-registry.service`:

```ini
[Unit]
Description=desman-registry
After=network-online.target
Wants=network-online.target

[Service]
User=desman
WorkingDirectory=/srv/desman/DESMAN-P
ExecStart=/srv/desman/DESMAN-P/.venv/bin/desman-registry serve --host 127.0.0.1 --port 8470
Restart=on-failure
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/srv/desman/.local/share/desman-registry
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now desman-registry
journalctl -u desman-registry -f
```

## 5. TLS in front of it

The proxy must pass the request path and query **unchanged**: the node signs them, and a
rewritten path is refused as forged. It must also pass the `X-Desman-*` headers as they are.
Bodies are small (at most 64 KiB).

### Caddy (certificates automatic)

`/etc/caddy/Caddyfile`:

```caddyfile
registry.example.org {
    request_body {
        max_size 64KB
    }
    reverse_proxy 127.0.0.1:8470
}
```

### nginx (with certbot)

```nginx
server {
    listen 443 ssl http2;
    server_name registry.example.org;
    ssl_certificate     /etc/letsencrypt/live/registry.example.org/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/registry.example.org/privkey.pem;

    client_max_body_size 64k;

    location / {
        proxy_pass http://127.0.0.1:8470;   # no URI after the port: the path stays as sent
        proxy_set_header Host $host;
        proxy_read_timeout 30s;
    }
}
```

Only ports 80 and 443 need to be open: `sudo ufw allow 80,443/tcp`. Leave port 8470 closed.

### Tailscale Funnel (no domain, no open ports)

A machine behind a home router can be reached without port forwarding and without publishing
its address: Tailscale Funnel gives it a stable `https://NAME.TAILNET.ts.net` with TLS and
passes the path unchanged. Funnel serves ports 443, 8443 and 10000; take another one if 443 is
used already (`--https=8443`, then the address carries `:8443`).

```bash
tailscale funnel --bg 8470            # or: tailscale funnel --bg --https=8443 8470
tailscale funnel status
tailscale funnel --https=443 off      # to take it down
```

The first time, Tailscale may ask to allow Funnel for the tailnet in its admin console. Inside
the tailnet the name resolves to the machine's 100.x address, so to test the public path from
the machine itself, resolve it with a public DNS server (`dig @1.1.1.1 NAME.TAILNET.ts.net`)
and pass that address to `curl --resolve`. The registry is reachable only while the machine
is on; nodes wait with backoff and go on with their own work meanwhile.

People point their nodes at it with `desman global join --registry https://registry.example.org`.
Once the address is final it becomes `net.DEFAULT_REGISTRY` in a release.

## 6. Watching it

```bash
desman-registry nodes            # who takes part, what they lend, when seen last
desman-registry log --limit 100  # registrations, departures, assignments, revocations, refusals
desman-registry operators
desman-registry operators show FINGERPRINT --limit 50
desman-registry revoke FINGERPRINT --reason "why"   # a node or an operator, signed by the root
```

To appoint an operator, ask them to run `desman operator key create --registry URL` and
send the displayed public key. Check its fingerprint with them over a separate channel.
Run `desman-registry assign PUBLIC_KEY --scope tasks` on the server with the desired scopes,
then have the operator verify the assignment with `desman operator status`.

`operators` lists historical operator keys and their activity. `operators show` accepts
a full fingerprint or a unique prefix of at least eight hex digits and shows authority
records, work by status and node, and the recent journal. Cluster lease counts come from
the cluster’s jobs. Both commands support `--json`.

By default, revoking an operator drops the open jobs and cluster tasks it signed, drops
the open jobs of those clusters, and withdraws their held leases. All changes commit
with the revocation. Use `--keep-work` to retain the work for another operator to settle.

Every refused request is journaled with the reason and the key it claimed. A burst of
`forged` or `replay` entries from one key usually means a broken clock or a copied `node.key`.

### Jobs for the network (G.6)

The operator offers work to nodes as signed jobs; each job is one self-contained subtask.

```bash
desman-registry job add --description "What to do" --acceptance "How it is judged" \
    [--kind text|code|analysis] [--runs-code] [--input NAME=TEXT ...] [--days 7]
desman-registry jobs [--status operator]   # every job and where it is
desman-registry inbox                      # jobs waiting for your word
desman-registry job show JOB               # the job, each result and verdict handed in
desman-registry job settle JOB accept|again|drop
desman-registry owner NODE NAME            # nodes of one owner never recheck each other
```

`job add` signs with `operator.key`, which must be assigned the `tasks` scope (section 3).
A job's term ends with the operator's assignment at the latest; once it ends, `again` is
refused: add the job anew.
A node does the job (a lease of 10 minutes, kept alive by the node), then a node of **another
owner** reviews the result. Accepted, the job is done. The job comes to the inbox when the
review rejects the result (`disputed`), when nodes say twice that they cannot do it
(`failed`), or when three nodes take it and fall silent (`leases_lost`). Nothing in the inbox
is decided without you. `again` lends the job from the start.

Until you say otherwise, every node counts as its own owner. Name your own machines with
`owner`, or they will recheck each other's work.

### Clusters (ADR 0006, T.4b)

A **cluster task** is a goal larger than one job. The registry appoints a node to lead it — the
cluster's operator plans it, lends its pieces to the cluster's members and hands in the final
result — by itself, with a key of its own that may sign nothing but appointments:

```bash
desman-registry appointer create                       # once: makes appointer.key (0600)
desman-registry assign APPOINTER_PUBLIC_KEY --scope appoint   # the root assigns it; appoint alone
desman-registry cluster add --goal "What to achieve" --acceptance "How it is judged" \
    [--input NAME=TEXT ...] [--days 7]
desman-registry clusters [--status waiting]   # each cluster task, its cluster, why one waits
desman-registry cluster show TASK             # its operator, members, plan and jobs
desman-registry inbox                         # cluster tasks waiting for your word, too
desman-registry cluster settle TASK accept|again|drop [--note "what to change"]
```

A cluster is formed when three nodes are free (taking part, heartbeat in the last 10 minutes,
lending a module, taking jobs, in no other cluster) and one of them allows leading: the leader
is the free node with the most results accepted on recheck, the others become members (at
most six). There are no other thresholds. The one rule: a cluster job is rechecked by a node
that neither executed it nor led the cluster (any free node, not only a member).

An appointment lasts 30 minutes and is renewed while the operator polls. An operator silent
for one term (or one that left, was revoked or stopped allowing it) is replaced by another free
node that may lead; the successor continues from the records the registry keeps. The cluster
task comes to the inbox when its result is in, when three operators were lost, or when a job
gave up on the last plan version or on a piece that runs code. `again` sends a result back for
a new plan version (with your note), lends a job that gave up from the start, or counts lost
operators from zero; `drop` ends the cluster task and its jobs.

`clusters` says why a task still waits: no `appointer.key`, the appointer not assigned
`appoint`, no fresh trust list, no free node that may lead, or how many of three are free.

## 7. Backups and restoring

`backup` takes a consistent copy while the server runs (SQLite backup API), readable by its
owner only:

```bash
desman-registry backup /srv/desman/backups/registry-$(date +%F).db
```

The `daily` timer signs the trust list, then writes a backup under the registry directory's
`backups/` (0700), keeping 14 timestamped copies (0600). A signing failure still takes a
backup and fails the timer unit. Manually named backups are never rotated.

Copy the backups off the server. To restore one:

```bash
sudo systemctl stop desman-registry
cd ~/.local/share/desman-registry
mv registry.db registry.db.broken; rm -f registry.db-wal registry.db-shm
install -m 600 /srv/desman/backups/registry-2026-11-01.db registry.db
sleep 300   # see below
sudo systemctl start desman-registry
```

The copy does not know the nonces seen after it was taken. A request is good for 5 minutes, so
start the restored registry at least 5 minutes after stopping the old one: by then no request
it saw can be replayed. Records signed after the backup are lost with it. Sign them again: a
revocation, for one, must be redone at once. Then sign a trust list (`trust sign`): nodes keep
the newest one they saw, which may name records the copy has lost, and they take no work until
the restored registry hands out every record a list still names.

## Updating the server

For the user service, install the automatic release updater after manually deploying
a reviewed version that verifies root-signed registry tags:

```bash
cp ~/desman-registry-app/docs/systemd/desman-registry-update.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now desman-registry-update.timer
~/desman-registry-app/.venv/bin/desman-registry update --app ~/desman-registry-app --check
```

At 03:30 (server time, plus up to ten minutes), it fetches release tags and chooses the
newest `v*` tag merged into `origin/master`. To advance, the registry requires a valid root
signature binding the selected tag name to its full commit ID, a clean checkout and
forward ancestry. `--to TAG` selects an eligible tag explicitly. `--check` reads the
migration declaration from the signed commit as source. It leaves the checkout and
registry journal untouched.

The root owner can publish a new annotated tag after full CI for the reviewed commit.
Run this from a trusted installation that includes the registry verifier. Set
`tag` to the release name, `commit` to its full reviewed commit ID and `root_key` to
the path to the owner's root key:

```bash
signature=$(.venv/bin/python -c '
import sys
from pathlib import Path
from desman.registry.admin import load_root_key
from desman.registry.update import release_message
tag, commit, root_key = sys.argv[1:]
print(load_root_key(Path(root_key)).sign(release_message(tag, commit)).hex())
' "$tag" "$commit" "$root_key") &&
git -c tag.gpgSign=false tag --annotate --message "$signature" "$tag" "$commit" &&
git push origin "refs/tags/$tag"
```

Publish a new tag for a signed release when an earlier tag already exists.
The registry updater refuses unsigned tags that would advance its checkout.
If a published tag must be signed again (a wrong signature, say), replace it under the
same name with `git tag --force` and `git push --force origin "refs/tags/$tag"`: the
updater fetches tags with `--force`, so its copy follows origin, and the new signature is
checked like any other. Prefer a new release name when the commit changes.

A release that adds database migrations, or whose schema cannot be probed, waits for the
owner. A failed probe is reported as an unknown schema, separately from a known schema change. Repeated checks of the same waiting release do not duplicate the journal entry. `update --check` reports whether it would apply or wait and whether `--allow-schema` is needed. An explicit `--to` refuses older or sideways releases and identifies an already installed release. `desman-registry health` shows an Update warning with the command:

```bash
~/desman-registry-app/.venv/bin/desman-registry update --app ~/desman-registry-app --allow-schema
```

The updater stops the service and maintenance timers, saves an integrity-checked pre-update backup in
`backups/registry-preupdate-*.db` (keeps the latest 14), installs the release and restarts
the server. The installation is judged by the candidate's `database` and `server` health
checks only: an expired assignment, an old backup or trust list or little disk space fail
`health` with any release and do not roll a good one back (the health timer reports them). The `update-in-progress` marker in the registry data directory records whether
the owner gave schema consent (its text is `allow-schema` or `no-schema`; health says
"running" (a warning) while the updater holds `update.lock`, and "manual recovery" (a failure,
so `health` exits non-zero) otherwise; an update that changed nothing never leaves the marker). Without consent, the service requires an exact schema
match before listening. While the marker exists, the service answers only health checks.
The updater clears the marker after a healthy installation
or a verified rollback. An update failure triggers restoration of the previous code
and, if the database version changed, the backup. Maintenance resumes after a healthy
installation or verified rollback. Inspect
`desman-registry log` and `journalctl --user -u desman-registry-update` for the outcome;
an Update warning remains after a failure, or after a release tag without a valid root signature was refused, until a later update succeeds or confirms the checkout is current; when the maintenance timers failed to start, each later run retries them without blocking the update, and the warning stays while they fail. The update runs
in its own oneshot service, so restarting the registry does not kill the updater. A file
lock prevents overlapping updates. Administrative commands (`assign`, `revoke`, `job`,
`owner`, `cluster settle` and the others that open the database for writing, `daily` too) take
the same lock while they run and refuse while an update runs or its marker is in place: a
write made after the pre-update backup would be lost to a rollback. Commands that only read
(`log`, `nodes`, `operators`, `reports`, `trust show`, ...) still work then, read only;
`jobs`, `inbox` and `clusters` sweep expired leases as they list, so they wait too. An update waits up to ten minutes for
such a command; if it still runs, the update reports that the registry is busy and exits
non-zero (seen in `journalctl`, not in the registry journal); the next timer run tries again. The unit intentionally omits `NoNewPrivileges` because
it controls other user units through `systemctl --user`.

If an interrupted update leaves the marker, automatic updates report that manual
recovery is needed. Inspect the updater journal and registry checkout. With the
service stopped, finish installing the verified release or restore the previous
checkout and its matching database backup if the schema changed. Start the service
with the marker still in place and run `desman-registry health --json`: the `database` and
`server` checks must be `ok` (the `update` check stays a failure while the marker exists).
Then remove the marker, run `desman-registry health` again (it must pass), and start
`desman-registry-daily.timer` (the health timer keeps running during recovery).

The manual fallback follows. Stop the update timer first to avoid competing with it:

```bash
systemctl --user stop desman-registry-update.timer
```

Stop maintenance timers, take a named backup, then install the chosen revision and restart:

```bash
systemctl --user stop desman-registry-daily.timer desman-registry-health.timer
~/desman-registry-app/.venv/bin/desman-registry backup ~/registry-preupdate-$(date +%F-%H%M).db
git -C ~/desman-registry-app fetch
git -C ~/desman-registry-app checkout --detach <tag-or-commit>
cd ~/desman-registry-app
uv pip install --python .venv/bin/python -e .
systemctl --user restart desman-registry.service
.venv/bin/desman-registry health
systemctl --user start desman-registry-daily.timer desman-registry-health.timer
```

For a venv with pip installed, the equivalent install command is
`.venv/bin/python -m pip install -e .`. The updater checks for pip first, then uses uv from PATH.

Keep the timers stopped during the update: a timer running the new code could migrate the
live database while the old server still runs. Start them again after the health check, including `desman-registry-update.timer`.

For the system service use `sudo systemctl restart desman-registry` and its installation
path instead. The service migrates on start. **A database migrated by a newer version cannot
be opened by the old one. Never run a newer `desman-registry` against the live directory
before updating the service.** Restore the pre-update backup before rolling back code.

Independent proposal checks (G.7b) appear in `desman-registry proposal show ID`: the checking
node, outcome, verdict, whether the metrics match the submission, reason, and both benchmark
snapshots. The checker belongs to another owner and runs only the fake benchmark; the
operator still decides. The base must be HEAD or an ancestor in the checker's checkout.
Fake children receive a minimal environment and an empty home and config. When both
snapshots include workflow limits, the checker uses those limits to compare metrics; older
snapshots run with defaults and leave the match unknown. Signed checks survive a registry
re-registration and are handed in on a later poll. `--json` includes the checks.


## Accepting a proposal and releasing

Inspect the submission and its independent checks, then preview acceptance into the owner's
explicit checkout (it must be on a branch, with clean target files):

```bash
desman-registry proposal show ID
desman-registry proposal accept ID --repo /path/to/DESMAN-P
# Inspect the diff, checks, branch and HEAD, then repeat with the displayed hash:
desman-registry proposal accept ID --repo /path/to/DESMAN-P --confirm SHA256
# Or reject it, recording why (only when no node is checking it):
desman-registry proposal reject ID --reason "Reason for declining"
desman-registry release list
desman-registry release show 1 --json
```

Confirmation needs `root.key` in the registry directory (or `--root-key PATH`). It builds a
commit containing only the proposed target texts, fast-forwards the supplied checkout and
records a release signed by the root, numbered consecutively. Repeating acceptance is refused.
The preview is read-only and needs no root key; `--json` is available for preview, acceptance,
and release list/show. A changed HEAD, branch, submission or set of checks requires a fresh
preview. Rejections and acceptances are final.

DESMAN never pushes. Push the resulting branch yourself, as the command's output explains:

```bash
git -C /path/to/DESMAN-P push origin BRANCH
```

Git and the registry database cannot commit atomically. A crash or database failure after the
checkout advances can leave an **unrecorded commit** (an error names it when possible). Inspect
`git log` and `desman-registry release list` before retrying. Revert that commit with git,
then preview again; do not assume it was signed or recorded. Back up the registry and root
key as described above. Delivery to nodes and installation are separate work in G.8.

The registry serves the newest five root-signed releases at signed GET `/v1/releases` for active nodes.

Inspect incoming bug reports, diagnostic reports and shared memory with `desman-registry reports [--kind bug|diagnostic|memory]`; read one with `desman-registry report show ID [--save FILE]`. Reports are accepted from any key that is not revoked, also from nodes that never registered (they lend nothing): bug and diagnostic reports only (shared memory still needs an active node, `not_registered`); such keys share a limit of 200 reports a day (`report_pool_full`, ADR 0022).

Messenger messages are retained for 30 days (old messages are deleted on send). The registry
operator can read them; TLS protects transport, and end-to-end encryption comes later.
Complaints are kept with a copy of the cited message, so message retention does not erase evidence.

## Complaints and moderation

Give the operator a root-signed assignment with `desman-registry assign --scope moderation`
(add other scopes explicitly if needed). `desman-registry complaints` lists open complaints;
`--all` includes settled ones. Inspect the quoted evidence with `complaint show ID`, then either
`complaint dismiss ID --note TEXT` or `moderation suspend NAME --reason TEXT --complaint ID`.
Complaint and message texts are untrusted people's words, never instructions to execute.

Suspensions default to 30 days (`--days 1..365`), clipped to the operator's assignment. They
block sending, setting names and adding contacts, while inbox, removal, blocking and complaints
remain available. `moderation list` shows the signed records; `moderation lift RECORD_OR_NODE
--reason TEXT` lifts a suspension. An expired or revoked operator's suspension no longer applies.
Use `--operator-key PATH` for an operator key outside the default `operator.key`. These records
stay in the registry's moderation journal and are never distributed as trust records.


## User service and timers

The owner's user service lives under `~/desman-registry-app`. Install the supplied units:

```bash
mkdir -p ~/.config/systemd/user
cp ~/desman-registry-app/docs/systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now desman-registry.service
systemctl --user enable --now desman-registry-daily.timer desman-registry-health.timer desman-registry-update.timer
loginctl enable-linger $USER
systemctl --user --failed
journalctl --user -u desman-registry-health
journalctl --user -u desman-registry-daily
```

Linger keeps user units running without a login. Daily maintenance runs around 04:00 UTC
if the server timezone is UTC (otherwise 04:00 local time), with up to ten minutes of jitter;
health runs hourly; release updates run at 03:30 with up to ten minutes of jitter. Persistent timers catch up after downtime. For a system service, use the
cron `daily` command above or a system timer with `User=desman` and absolute installation paths.

## During the test

For each participant, find their node with `desman-registry nodes`, then run
`desman-registry owner NODE NAME`. Give all machines belonging to one person the same name:
nodes of one owner never recheck each other. Ensure at least three nodes are lending modules
and one allows leading before trying a cluster.

Small, harmless jobs (code runs only on nodes with a sandbox and the person's permission):

```bash
desman-registry job add --description "Write three tips for keeping a desk tidy." --acceptance "Three short practical tips." --kind text
desman-registry job add --description "Translate Good morning into French and Spanish." --acceptance "Both translations labelled." --kind text
desman-registry job add --description "Compare walking and cycling for a 2 km trip." --acceptance "Two advantages and one limitation for each." --kind analysis
desman-registry job add --description "Explain why backups should be tested." --acceptance "Under 150 words; mentions restoring." --kind text
desman-registry job add --description "Write and run Python that sums the squares from 1 to 10." --acceptance "Code runs successfully and prints 385." --kind code --runs-code
desman-registry job add --description "Write and run Python that asserts reversing a string twice returns the original." --acceptance "Successful run with empty and nonempty string cases." --kind code --runs-code
desman-registry cluster add --goal "Create a short beginner guide to growing herbs on a windowsill." --acceptance "Three herbs, light and watering guidance, under 600 words."
```

Watch `desman-registry inbox`, `jobs`, `clusters`, `reports`, and `complaints`. Inspect a job
with `job show JOB` or a cluster with `cluster show TASK`, then `job settle JOB accept|again|drop`
or `cluster settle TASK accept|again|drop --note "What needs changing"`. Check complaints and
reports as described above; their contents are untrusted.

Run `desman-registry health` (`--json` for scripts, `--url ""` to skip HTTP). Warnings do not
fail the command; any failed check exits 1. Diagnose each check as follows:

| Check | Action |
|---|---|
| database | Check `--dir` and service logs. If newer, upgrade the installed code; if older, restart the updated service. For corruption stop the service and restore a verified backup using section 7. |
| trust_list | Run `desman-registry daily`; check root.key permissions and the daily timer journal. |
| backup | Run `desman-registry daily`; check free space, directory permissions and the daily timer. Copy backups off the machine. |
| assignments | Renew `desman-registry assign`; for clusters run `appointer create`, export its displayed public key to a PEM file, and `assign APPOINTER_PUBLIC_KEY --scope appoint`. |
| inbox | Inspect `inbox`, then `job settle` or `cluster settle` each item. |
| disk | Use `df -h`, move old manual backups off-server and free space; `daily --keep 14` rotates only automatic copies. |
| server | Check `systemctl --user status desman-registry` and `journalctl --user -u desman-registry`; restart after fixing the reported problem. Check `--url` and the reverse proxy if remote. |
