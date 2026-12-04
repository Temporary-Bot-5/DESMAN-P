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
   checkout's `origin`: `git fetch --no-tags --prune origin` of master and of origin's `v*`
   tags into `refs/desman/origin-tags/` (the person's own `refs/tags` are never touched), tags merged into
   `origin/master`, newest by version sort (`versionsort.suffix=-`, as the registry updater).
   The newest tag must carry a valid root signature over its tag name and full commit ID;
   otherwise nothing is offered (an unsigned newest tag is refused, not skipped). Git runs
   without hooks or replacement objects (as `registry/update.py`). The verification and the
   signed message move into `net/sign.py` (protected); the registry updater uses them from there.
   `--release N` keeps installing a registry release as before.
2. **No Global needed.** Fetching the tags happens when the person asks (a command, the page,
   or the chat asked about a new version), like the installer: it talks only to the checkout's
   git origin and sends nothing else; git never prompts for credentials. Tag updates are
   journaled in `operator_log`, not `network_log`. Nothing checks in the background. With no target and the
   newest tag already installed, the answer is "up to date", not an error. A tag recorded as
   installed whose checkout was moved back by hand is refused before anything moves (re-run
   the installer). Long file lists are checked in portions (Windows command-line limit).
3. **Install.** The same plan and window as G.8: the checkout must be on a branch and clean in
   the changed files, HEAD an ancestor of the tag's commit (`merge --ff-only`); a checkout with
   its own commits is refused ("update it with git by hand"). The window shows tag, commits,
   files, protected files (approve after) and whether dependencies changed. In the CLI,
   `--apply TAG` installs only the commit an earlier `--show` saw (kept as the local ref
   `refs/desman/update-preview/TAG`, deleted after the apply); a moved tag is refused. Before moving, the tag is fetched
   and verified again.
4. **Dependencies.** When `pyproject.toml` changed, code installs the new dependencies into the
   running interpreter's environment after the move is recorded: `uv pip install --no-config
   --python sys.executable -r REPO/pyproject.toml`, run in the checkout, so no `uv.toml` of
   wherever DESMAN was started picks the package index. Only
   the dependencies: the editable package stays, so its launcher — a running `desman.exe` on
   Windows cannot be replaced — is not rewritten. uv is looked up in the installer's place and
   absolute PATH entries, never the current directory. Without uv nothing runs (the
   installer's environment has no pip). On Windows a changed compiled dependency this process
   has loaded may be locked; that install fails. Any failure is journaled
   (`operator_update_dependencies_failed`) and the person is told to re-run the installer; the
   code update stays recorded. When the update changes the launchers pyproject.toml declares
   (scripts, entry points), the window says to re-run the installer afterwards.
5. **Record and revert.** Each install or revert is a row of `applications` with the tag
   (new migration: column `tag`; a row names exactly one of proposal, release, tag).
   `--revert` returns to the recorded base with `reset --keep`, only if HEAD and the database
   schema still match, as for registry releases.
6. A node on a version without this code cannot update itself this way: the first version
   with it is installed by the installer once.
