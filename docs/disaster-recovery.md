# Backup and disaster recovery

## Verified recovery boundary

The current release completed an encrypted off-host production PostgreSQL backup and restored it into a fresh isolated database on the source host. Source schema and business state remained unchanged. The restored schema and canonical contents of 11 business tables matched the same snapshot. This establishes artifact readability and database restore consistency; it does not establish recovery after loss of the host, storage, administrative access or model volume.

The full dump includes authentication records. Only fingerprint comparisons exclude volatile sessions, login attempts and worker heartbeats. These are not omissions from the backup. Treat encrypted artifacts, restore databases and recovery keys as sensitive; encryption does not remove their privacy obligations.

## Snapshot and encryption design

A repeatable-read read-only transaction exports one PostgreSQL snapshot. `pg_dump` consumes that snapshot while schema and business-row fingerprints are computed consistently. A custom archive and its metadata are placed in an authenticated Fernet envelope, then written off-host. No plaintext dump file is produced by the verified helper. Chunk/queue/size/deadline limits prevent unbounded transport accumulation.

Restore authenticates and decrypts the envelope, validates its bounds/format, creates a fresh uniquely owned database, restores into that destination and compares schema plus business rows. Tampering is rejected. The workflow does not overwrite the source database or delete original state. Tested restore databases remain retained for operator-controlled disposition; no automatic destructive cleanup is implied.

See [PostgreSQL pg_dump snapshot support](https://www.postgresql.org/docs/current/app-pgdump.html) and [Fernet authenticated encryption](https://cryptography.io/en/latest/fernet/). The implemented small bounded backup holds plaintext in process memory; it is not a streaming multi-terabyte design. Larger datasets require a separately assessed bounded streaming encryption/archive strategy and resource measurements.

## Deletions survive a restore

A document deletion (Phase 4) erases its text, source and chunks (the title stays, so version numbers are never reused), expires the workspace memory built from it, removes its commitments and writes a tombstone. A backup taken before that deletion still holds the text. To stop a restore from bringing it back:

- Each backup reads every tombstone inside the same snapshot and merges it into an encrypted, cumulative deletion ledger kept beside the backups (`tombstone-ledger.fernet`; ids, content hashes and times only, never text). A record never leaves the ledger.
- Each restore verifies the copy's fingerprints, then applies the newest ledger to the copy before it can be used: chunks go, text is emptied, derived memory expires, commitments go and the tombstone is recorded again. A restored schema that records deletions is refused when no ledger exists.
- `python -m praxis.tombstones export | apply FILE` does the same from inside the application image when a database is moved by other means.
- A release rollback that swaps in a copy taken before the upgrade first reads every tombstone from the database it replaces and applies them to the copy (same shared SQL, which handles the older schema). If those tombstones cannot be read, the swap is refused instead of bringing deleted text back.

Limit: a deletion made after the newest backup is not in any ledger yet. If the host is lost before the next backup, restoring the newest backup brings that document back. The deletion recovery point therefore equals the backup interval; re-delete such documents after a restore by checking the audit log (`document.deleted`) if it survived.

## Operator recovery procedure

1. Confirm the authorized source, exact Compose project/service and immutable configuration. Verify actual recovery key availability before exporting sensitive data. Use pinned authenticated transport; do not place passwords in arguments or logs.
2. Export one consistent snapshot, encrypt before off-host persistence, and record artifact size/hash plus source/restore parity metadata privately. Keep recovery keys separately accessible from the encrypted artifact, with documented ownership and access controls.
3. Test decryption and restore into a new isolated destination. Compare schema and relevant business fingerprints, including expected receipts/commitments/episodes. Validate source state is untouched. A successful backup command without restore evidence is insufficient.
4. Before promoting a restored service, reconcile tasks, approvals and receipts. Invalidate recovered sessions and rotate credentials where required. Confirm the deletion ledger was applied (the restore proof records `tombstones_applied`) so recovery does not reintroduce erased data.
5. Rebuild compatible application/configuration/model artifacts, verify actual identities, run health/security/business checks, then route traffic deliberately. Preserve the source and restore evidence until the recovery is accepted.

## Runnable procedure

The backup and restore helpers are the owner's private operating tools (`tests/manual/core_backup_restore.py` and its pgvector wrapper `tests/manual/backup_restore_pgvector.py`). They are not in the public repository. A handover recipient receives them from the owner together with the recovery key.

- **Which helper.** Schema 6 and later (pgvector) must use the wrapper. It creates the `vector` extension as the superuser before the restore, then runs the original helper unchanged.
- **Which Compose projects.** Only projects named `praxisforge-core` or `praxisforge-core-<suffix>` are accepted. The lab (`praxisforge-lab`) is refused: use the plain dump procedure in the [lab guide](lab.md#restore-in-the-lab).
- **Where files live.** The backup directory must be inside the ignored `memory/` folder, with the key file inside it. With `docker.exe` the compose and env files must be on a `/mnt/<drive>/` path; keep them in `memory/<drill>/` so they stay out of Git.
- **Recovery file.** The helper requires the Git-ignored `CREDENTIALS.md` at the repository root, beginning with a `# Last updated: YYYY-MM-DD` line. When it creates a new key, it records the key there. Without that file it stops with "Private recovery file is missing".
- **The key.** The Fernet key (`memory/backups/backup.key` on the owner's machine) is kept in the owner's private recovery store, never in the repository, and handed over in person.
- **Where to run it.** On Windows, run it from WSL with the WSL Python and `--docker-cli docker.exe`. Windows Python fails to decode the tool output.

Restore an existing archive into a fresh local destination (a throwaway database container whose project is named `praxisforge-core-<drill>`):

```sh
python3 tests/manual/backup_restore_pgvector.py --mode local --docker-cli docker.exe   --compose-file memory/<drill>/compose.yaml --env-file memory/<drill>/.env   --project praxisforge-core-<drill> --service db --timeout-seconds 600   --max-backup-bytes 67108864 --restore-prefix praxis_restore_<drill>   --backup-dir memory/backups --key-file memory/backups/backup.key   --archive memory/backups/<archive>.pgdump.fernet
```

Leave out `--archive` to take a new encrypted snapshot first. The helper prints counts and the path of its proof, `<stamp>.proof.json`, in the backup directory. The proof holds the per-table fingerprints and `tombstones_applied`. The drill on 6 December 2026 restored a live archive in 6 s, verified it in 3 s, and started the application on a restored copy in about a minute. Production backups use `--mode ssh` with the owner's SSH helper.

## Remaining work and objectives

Scheduled backups (so the recovery point is currently unbounded), enforced retention, independent notification, geographic/storage independence, WAL archiving/PITR and replacement-host drills remain further work. The tested off-host encrypted database artifact is not a complete image of the application host. Database roles/global objects, model weights, TLS configuration, source/image manifests and credential recovery must be included in a complete recovery inventory.

No measured host-failure RPO/RTO is claimed. The roadmap proposes RPO at most 24 hours and RTO at most four hours for a declared dataset; these become supported objectives only after a timed end-to-end drill including credentials, configuration, data, routing and reconciliation. Choose objectives from business requirements and verify affordable capacity rather than treating an aspiration as a guarantee.
