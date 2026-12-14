# Upgrade

How to update an existing WAMS installation to a new release. For a fresh
installation see [INSTALL.md](INSTALL.md).

All commands run on the WAMS server, in a terminal as your normal user (with `sudo`).
The examples update to **0.26.0**; for another version change the `VERSION=` line.

## Before you start

1. **Check which version you run:**

   ```bash
   curl -fsS http://127.0.0.1:8080/health; echo
   ```

   The `"version"` field shows your current version. (If you set `WAMS_BIND_ADDRESS` to one
   specific address instead of `0.0.0.0`, use `http://<vm-ip>:8080` in this and all later
   checks.)

2. **Read the release notes** in [docs/releases/](docs/releases/) of **every** version
   between your version and the new one, not only the latest. They say whether the
   database schema changes and whether you have to do anything yourself.

3. **Let running work finish.** Do not update while a wallet discovery, "Recheck saved
   addresses", "Re-run all traces", an import or an export is running.

4. **Keep the archive of your current version** (`wams-public-<old>.tar.gz` and its
   `.sha256` file in `~/wherearemysats`). You need both if you ever have to go back.

## Step 1: Back up the database

Copies the database while WAMS keeps running (WAMS must be running for this). Also take a
VM snapshot if your hypervisor offers one.

```bash
cd ~/wherearemysats
VOL=wherearemysats_lineage-data
install -d -m 700 ~/wams-backups
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
sudo docker rm wams-backup 2>/dev/null
if sudo docker volume inspect "$VOL" > /dev/null &&
  sudo docker run --name wams-backup --user 10001:10001 -v "$VOL":/data:ro wherearemysats:local \
    python -c "import sqlite3, sys; s=sqlite3.connect('file:/data/lineage.db?mode=ro', uri=True); d=sqlite3.connect('/tmp/lineage-backup.db'); s.backup(d); d.execute('PRAGMA journal_mode=DELETE'); r=d.execute('PRAGMA integrity_check').fetchone()[0]; print('integrity', r, 'schema', d.execute('PRAGMA user_version').fetchone()[0]); d.close(); s.close(); sys.exit(0 if r=='ok' else 1)" &&
  sudo docker cp wams-backup:/tmp/lineage-backup.db ~/wams-backups/lineage-$STAMP.db &&
  sudo chown "$(id -u):$(id -g)" ~/wams-backups/lineage-$STAMP.db &&
  chmod 600 ~/wams-backups/lineage-$STAMP.db
then
  ls -l ~/wams-backups/lineage-$STAMP.db
else
  sudo rm -f ~/wams-backups/lineage-$STAMP.db
  echo "BACKUP FAILED: no backup was stored."
fi
sudo docker rm wams-backup
```

**Expected:** `integrity ok schema <n>` and one file listed. **Do not continue without
`integrity ok` or after `BACKUP FAILED`**; in that case no file was stored. The backup contains your complete history: protect it like
wallet data ([SECURITY.md](SECURITY.md#secrets-and-data-at-rest)).

**Automatic backup:** since 0.24.0, WAMS also copies the database itself right before an
update changes the database schema. The copy is stored inside the data volume
(`/app/data/backups/pre-migration-s….db`); the last 3 are kept. It is a safety net on the
same disk; the manual backup above stays the recommended way.

## Step 2: Update

```bash
VERSION=0.26.0        # the new version
BASE=https://github.com/dackelmann21/wherearemysats/releases/download/v$VERSION
cd ~/wherearemysats
curl -fsSLO $BASE/wams-public-$VERSION.tar.gz
curl -fsSLO $BASE/wams-public-$VERSION.tar.gz.sha256
sha256sum -c wams-public-$VERSION.tar.gz.sha256 && tar -xzf wams-public-$VERSION.tar.gz --strip-components=1
sudo docker compose -p wherearemysats up -d --build
curl -fsS --retry 12 --retry-delay 5 --retry-all-errors http://127.0.0.1:8080/health; echo
```

`sha256sum -c` must print `OK`; otherwise nothing is unpacked and nothing changes.

**Downloading manually instead?** Replace the two `curl -fsSLO` lines with steps 1 to 3 of
[Manual download in INSTALL.md](INSTALL.md#manual-download-alternative-to-step-2) and then
run `mv ~/wams-public-$VERSION.tar.gz* .` in `~/wherearemysats`.

**Installed with Git?** Replace the download and unpack lines (the `BASE=` line, both
`curl -fsSLO` lines and the `sha256sum` line) with
`git fetch --tags && git checkout v$VERSION`.

## Step 3: Check

1. `/health` at the end of step 2 shows `"status":"ok"` and the **new** version.
2. The database was migrated:

   ```bash
   cd ~/wherearemysats
   sudo docker compose -p wherearemysats logs bitcoin-lineage | grep -E 'database ready|schema version' | tail -1
   ```

   Expected: `database ready at /app/data/lineage.db (schema version <n>)` with the schema
   named in the release notes, and no `schema version mismatch`. If the schema changed, the
   log also contains a line `pre-migration backup written: backups/pre-migration-s….db`.
3. Reload the WAMS page in your browser with **Ctrl+F5**. Your wallets, acquisitions and
   exits are there as before.

Your `.env` and your data are not part of the archive and stay as they are.

## If something goes wrong

| Symptom | What to do |
|---|---|
| `sha256sum` does not print `OK` | Nothing was unpacked. Delete both downloaded files and download again. Never use an archive that fails the check. |
| Build fails (`up -d --build` stops with an error) | The old container keeps running. Check internet access of the server and run the `up -d --build` line again. |
| Container restarts repeatedly, log shows `pre-migration backup failed, database not migrated` | WAMS could not make its automatic backup and did not touch the database. The log line names the cause. [What to do](#the-automatic-backup-failed). |
| Container restarts repeatedly, log shows `schema version mismatch` | The database is newer than the program. Install the version that matches it, or go back as described below. |
| WAMS shows an empty installation | Compose was started without `-p wherearemysats`, so a new empty volume was created. Run `sudo docker compose -p wherearemysats up -d`. Do not delete any volume. |
| "Connection refused" from another computer after updating from a version before 0.19.3 | `.env` with `WAMS_BIND_ADDRESS` is missing; create it as in step 3 of the [Quick install](INSTALL.md#quick-install) and run `up -d`. |

More cases: [Troubleshooting in INSTALL.md](INSTALL.md#troubleshooting).

To see the log: `sudo docker compose -p wherearemysats logs --tail 50 bitcoin-lineage`
(in `~/wherearemysats`).

### The automatic backup failed

Your database is unchanged. Usually the disk is full: WAMS needs free space for a full copy
of the database plus a reserve (10 % and 50 MB). Check it and remove what you do not need,
for example old image layers:

```bash
df -h /var/lib/docker
sudo docker image prune -f
sudo docker builder prune -f
```

WAMS tries again at every restart of the container, at the latest after about a minute.
To start it at once:

```bash
cd ~/wherearemysats
sudo docker compose -p wherearemysats restart bitcoin-lineage
```

**Emergency exit, only if you have the manual backup from step 1 with `integrity ok`:**
start once without the automatic backup. WAMS writes a warning to the log and migrates.

```bash
cd ~/wherearemysats
echo 'WAMS_SKIP_PREMIGRATION_BACKUP=1' >> .env && chmod 600 .env
sudo docker compose -p wherearemysats up -d
```

When `/health` shows the new version, remove the line again so that the next update is
protected:

```bash
cd ~/wherearemysats
sed -i '/^WAMS_SKIP_PREMIGRATION_BACKUP=/d' .env
sudo docker compose -p wherearemysats up -d
```

### Going back to the previous version

Database migrations only go forward. An older WAMS refuses a database that a newer
version has migrated. If the update changed the schema, going back therefore means **old
program plus a backup from before the update**, and changes made after the update are lost.
If no release in between changed the schema (see the release notes), the old program works
with the current database and you need no backup.

1. Unpack the old version again and build it (replace `0.24.1` with your old version):

   ```bash
   OLD=0.24.1
   cd ~/wherearemysats
   sha256sum -c wams-public-$OLD.tar.gz.sha256 && tar -xzf wams-public-$OLD.tar.gz --strip-components=1
   grep '^APP_VERSION' backend/version.py      # must show the old version
   sudo docker compose -p wherearemysats build
   ```

   If `sha256sum` does not print `OK`, stop here: the archive is missing or damaged; download
   both files again as in step 2 with the old version number. WAMS keeps running in the new
   version until the next step. **Installed with Git?**
   Replace the `sha256sum` line with `git checkout v$OLD`.

2. Start the old version with the matching database. Choose **one** way:

   - **The schema did not change:** keep the database and start the old version.

     ```bash
     cd ~/wherearemysats
     sudo docker compose -p wherearemysats up -d
     ```

   - **With the manual backup from step 1 (recommended):** run the commands in
     [Restore in INSTALL.md](INSTALL.md#restore) with your file name in the `FILE=` line.
     They stop WAMS, keep the current database next to it as `.pre-restore-<time>`, copy the
     backup in and start the old version you just built.

   - **With the automatic backup:** first copy it out of the data volume. List the files:

     ```bash
     VOL=wherearemysats_lineage-data
     sudo docker run --rm --user 10001:10001 -v "$VOL":/data:ro wherearemysats:local ls -l /data/backups
     ```

     In `pre-migration-s29-s30-….db`, the first number is the schema before the update, the
     second the schema after it, followed by the time (UTC). Take the file from the time of
     your update whose first number is the schema of your old version (step 1 printed it as
     `schema <n>`). Set its name in the first line:

     ```bash
     FILE=pre-migration-s29-s30-20270101T120000Z.db     # your file name from the list
     VOL=wherearemysats_lineage-data
     install -d -m 700 ~/wams-backups
     sudo docker rm wams-fetch 2>/dev/null
     sudo docker create --name wams-fetch -v "$VOL":/data:ro wherearemysats:local
     sudo docker cp wams-fetch:/data/backups/$FILE ~/wams-backups/$FILE
     sudo docker rm wams-fetch
     sudo chown "$(id -u):$(id -g)" ~/wams-backups/$FILE
     chmod 600 ~/wams-backups/$FILE
     ls -l ~/wams-backups/$FILE
     ```

     Then run the same commands in [Restore in INSTALL.md](INSTALL.md#restore) with
     this file name in the `FILE=` line.

3. `/health` shows the old version.

## Good to know

- **Migrations run automatically at start**, only go forward and keep existing data. WAMS
  starts only if the database ends at exactly the schema version the program expects;
  otherwise it stops with `schema version mismatch`.
- **When the first automatic backup appears:** 0.26.0 has the same schema as 0.23.0,
  0.24.1, 0.25.0 and 0.25.1. Coming from one of them, the first automatic backup is made by the next release that changes the
  schema; coming from an older version, already by the update to 0.26.0.
- **Skipping versions is fine.** You can go straight from an old version to the newest;
  the migrations of all versions in between run one after another at the first start.
  Read all release notes in between (see "Before you start").
- **Removed files:** unpacking over the directory does not delete files that a new version
  no longer ships. For a clean tree, unpack into a new empty directory, copy `.env` over
  (`cp -p ~/wherearemysats/.env <new-directory>/`) and keep using `-p wherearemysats`; your
  data belongs to the project name, not to the directory.
- **umask:** unpack with your normal umask (usually `022`). Under `077` the container user
  cannot read the sources.
- **Clean up:** after a successful update you can delete older `wams-public-*.tar.gz`
  files and old backups in `~/wams-backups`; WAMS removes its own old automatic backups.
  Keep at least the archive and the backup of the version you came from until you are sure
  the new version works for you.
