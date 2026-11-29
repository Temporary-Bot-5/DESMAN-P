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
   For an unattended install, the registry startup path requires an exact
   schema match before opening the HTTP listener. Stop the service before
   taking the backup so it contains all acknowledged writes up to shutdown.
4. The owner installs the first version with this verifier through the
   existing manual deployment procedure before enabling the timer again.
   The published signature is public. Only the owner uses the private key.
