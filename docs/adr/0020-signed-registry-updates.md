# 0020. Root-signed registry updates

The registry updater runs with access to the network root key. A Git branch
or release tag alone cannot authorize installation.

1. The owner signs the release tag name and full commit ID with the existing
   Ed25519 root key, using a registry-update-specific message prefix. The
   signature is the message of an annotated tag. The updater verifies it
   against its installed root public key. The signed commit identifies the
   complete Git tree, including all files and parents.
2. Keep the release-tag ordering, origin/master requirement and forward-only
   check. An unsigned or invalid selected tag stops the update. Disable Git
   replacement objects and hooks for updater commands.
3. Read the registry migration tuple from the signed commit as source and
   count its entries with Python's AST parser. An unrecognized format waits
   for explicit schema consent. Checking a release never imports candidate code.
   The reader is best effort (T.5d): `store.py` may import only a fixed list of
   modules and use no reflection or dunder attribute, else its schema counts as
   unknown; code it imports could still rebind the tuple, so the guard is the
   root signature plus the schema check after installation, which rolls back.
   For an unattended install, the registry startup path requires an exact
   schema match before opening the HTTP listener. Stop the service before
   taking the backup so it contains all acknowledged writes up to shutdown.
4. The owner installs the first version with this verifier through the
   existing manual deployment procedure before enabling the timer again.
   The published signature is public. Only the owner uses the private key.

| State | Registry service | Database and maintenance |
| --- | --- | --- |
| Check or wait for consent | Continues serving | Read the schema version and signed source |
| Release signature refused | Continues serving | Nothing changes. A real attempt journals the refusal once per tag, so health warns |
| Prepare installation | Stop it before taking the backup; write the update marker only after the backup, so an interruption before that leaves nothing to recover (the updater, interrupted by Ctrl+C or SIGTERM, starts the old service again) | Stop timers and the active daily writer |
| Verify the installation | Serve health checks while the update marker exists | Migrate only with consent |
| Verify rollback | Stop the candidate before restoring. Start the previous release after restoring it, even if reinstalling its packages failed (editable install; its health check decides) | Restore the backup if the schema changed |
| Verified installation or rollback | Clear the marker and resume normal traffic | Start maintenance timers. A timer failure keeps the warning; every later run retries them without blocking the update |
| Interrupted update or failed rollback | Keep the marker and report manual recovery as a health failure (a running update, holding `update.lock`, is only a warning) | Leave daily maintenance paused; the health timer keeps running |
