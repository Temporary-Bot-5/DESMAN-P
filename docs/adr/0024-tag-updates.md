# 0024. Updates from root-signed release tags

Owner's decision (2026-12-03): `desman global update` must update an installed DESMAN to the
next test version. Until now it installed only registry releases (G.8), which exist only for
accepted Improvement Analyst proposals (one commit, ≤32 files). No version was ever published
that way, so every node answered "No release received yet" and the person had to run the
installer again.

Every `v*` tag is already an annotated tag whose message is the root's Ed25519 signature of
`DESMAN-REGISTRY-UPDATE-v1\n{tag}\n{commit}\n` (ADR 0020). That signature says "the root
releases this commit"; the node now trusts it the same way the registry updater does.

1. **Source.** With no release number, `global update` (CLI, chat window, page) looks at the
   checkout's `origin`: `git fetch --tags --force origin`, tags `v*` merged into
   `origin/master`, newest by version sort (`versionsort.suffix=-`, as the registry updater).
   The newest tag must carry a valid root signature over its tag name and full commit ID;
   otherwise nothing is offered (an unsigned newest tag is refused, not skipped). Git runs
   without hooks or replacement objects (as `registry/update.py`). The verification and the
   signed message move into `net/sign.py` (protected); the registry updater uses them from there.
   `--release N` keeps installing a registry release as before.
2. **No Global needed.** Fetching the tags is the person's own command, like the installer: it
   talks only to the checkout's git origin and sends nothing else. Nothing checks in the
   background; the browser page checks when the person opens the update window.
3. **Install.** The same plan and window as G.8: the checkout must be on a branch and clean in
   the changed files, HEAD an ancestor of the tag's commit (`merge --ff-only`); a checkout with
   its own commits is refused ("update it with git by hand"). The window shows tag, commits,
   files, protected files (approve after) and whether dependencies changed. In the CLI,
   `--apply TAG` installs only the commit an earlier `--show` saw (kept as the local ref
   `refs/desman/update-preview/TAG`); a moved tag is refused. Before moving, the tag is fetched
   and verified again.
4. **Dependencies.** When `pyproject.toml` changed, code reinstalls the package into the running
   interpreter's environment after the fast-forward (`uv pip install --python sys.executable -e
   REPO` if `uv` is found, else `sys.executable -m pip install -e REPO`), never a shell. A
   failure is reported with the advice to re-run the installer; the code update stays.
5. **Record and revert.** Each install or revert is a row of `applications` with the tag
   (new migration: column `tag`; a row names exactly one of proposal, release, tag).
   `--revert` returns to the recorded base with `reset --keep`, only if HEAD and the database
   schema still match, as for registry releases.
6. A node on a version without this code cannot update itself this way: the first version
   with it is installed by the installer once.
