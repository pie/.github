# GitHub Workflows for PIE.co.de

This repository contains reusable workflows and composite actions for managing repository deployment.

## Workflows

### Prepare Releases Directory

Creates and protects `releases/` — `.htaccess` (`Require all denied`) plus `chmod 700` — before anything is uploaded into it. Must run as the first job in the deploy pipeline, before the plugin/theme/migrations rsync jobs and before Atomic Deploy: those all upload content to `releases/` independently, and each does so before `swap.sh` (which repeats this same protection, but too late to matter if a rsync job or an early migration failure means `swap.sh` never gets that far) ever runs. Protecting an empty directory before anything lands in it, rather than a populated one after the fact, is what actually closes that gap.

**Inputs:**

- `ssh-host`: SSH host. Required.
- `wp-root`: Absolute path to the WordPress root on the server. Required. Must start with `/`.
- `ssh-port`: SSH port. Optional, default is `22`.
- `ssh-user`: SSH user. Optional, default is `piecode`.
- `releases-dir`: Absolute path to the releases directory on the server. Optional, defaults to a `releases` subdirectory inside `wp-root` — must match whatever `releases-dir` Atomic Deploy is given, if that's overridden.

**Secrets:**

- `SSH_PRIVATE_KEY`: SSH private key. Required — the same one used for Atomic Deploy.

**Example:** see Atomic Deploy's example below — `prepare_releases_dir` is the job every upload job (and, transitively, `atomic_deploy`) depends on.

---

### Atomic Deploy

Deploys components to a release directory keyed by the short (8-character) git commit SHA, then atomically swaps them into place and runs any pending database migrations directly against the live tables. When migrations are pending, the database work and component swap are performed inside a maintenance window. When there are no pending migrations, components are swapped with no downtime. Migrations run with no table clone or automated backup — the only pre-flight check is a dry run against a disposable structure-only clone. Take a full site backup and confirm migrations against staging before deploying; see **Migrations run against live tables** below.

**How it works:**

The **Prepare Releases Directory** workflow (see below) must run first, before anything is rsynced anywhere — it creates and protects `releases/` while it's still empty, so the protection in step 4 below isn't the first time it's applied. Rsync jobs then deploy each component to a release directory keyed by the short SHA (see the `setup` workflow's `short-sha` output). Each of those jobs calls **Deploy via Rsync** with `deploy-type: atomic`, which creates the release directory with `mkdir -p` before uploading (it doesn't exist yet) and passes the inputs to rsync as quoted environment variables; without it, the upload fails, because the release directory doesn't exist yet and a standard deploy doesn't create it. Once all jobs complete, the `atomic_deploy` job uploads `swap.sh` and `components.txt` to the release directory, checks `releases/` isn't publicly reachable (when `site-url` is set; see below), then SSH's in and runs `swap.sh`, which:

1. Verifies WP-CLI can reach the database
2. Checks for pending SQL migrations
3. If any: enables maintenance mode → dry-runs the pending migrations against structure-only clones of the live tables (no data, dropped immediately after) and bails out with maintenance mode deactivated if any fail → runs migrations directly against the live tables
4. Creates `releases/.htaccess` and tightens `releases/` to `chmod 700` if they aren't already there (see **Requirements** below — a defensive, idempotent repeat of what Prepare Releases Directory already did before any upload happened, not the first application of it), then rsyncs each component from the release directory to a hidden staging path and atomically renames it into place. If a component's live directory is missing but its `.previous` copy exists (an earlier run stopped between its two renames), that copy is moved back to live first, with a warning in the log
5. Prunes releases older than 1 prior

If `site-url` is set, `atomic_deploy` fetches this release's `components.txt` under `releases/` over real HTTP after uploading it and before running `swap.sh`:

- **HTTP 200 (exposed):** the deploy stops there, before maintenance mode, migrations or any change to a live directory. Every deploy stops there until `releases/` is protected, usually by adding the **Prepare Releases Directory** job: `swap.sh`'s own `.htaccess` never gets to run.
- **No response (unknown)**, e.g. a curl, DNS or TLS failure, or no answer within 30 seconds: a warning is logged and the deploy carries on, so a fix can still go out to a site that's having trouble. A separate `verify_releases_protected` job then fails the run once the deploy has succeeded, so the unconfirmed check isn't missed; it's its own job so the deploy itself still shows as succeeded.
- **Any other status (safe):** the deploy carries on.

Failures are handled based on how far the deploy got:

- **Before anything changes** (`releases/` is publicly reachable) — the deploy stops before `swap.sh` runs; add the **Prepare Releases Directory** job, or fix the host-side protection (see **Requirements**), and re-run.
- **Before migrations start** (dry run failed) — maintenance mode is deactivated automatically and the site recovers on the previous version, *unless* it was already active before this run started (e.g. left on by an earlier failed deploy still awaiting manual recovery) — in that case it's left as-is rather than clearing a state this run didn't set, and the log says so.
- **After migrations start** — maintenance mode stays on; there is no clone or backup to recover from automatically. Manual verification instructions are printed in the run's log output.

No email notification is sent — GitHub's own workflow-failure notifications (to whoever triggered the run, per their notification settings) cover that; check the Actions log for which case applies and what to do next.

**Concurrency:**

`atomic_deploy` and **Rollback Migrations** share a `concurrency` group keyed on `ssh-host`+`wp-root` — queued, never cancelled, so a rollback and a deploy to the same site never touch the live tables or migrations tracking table at the same time.

That alone doesn't cover the rsync jobs, which upload independently of that lock. Two overlapping deploys to the same site could otherwise race: one's release-pruning step (Step 5 above) could delete the other's freshly-uploaded release directory before its own `atomic_deploy` gets to use it — the second deploy fails cleanly (its release directory goes missing), but confusingly, for a deploy that actually uploaded fine. Close this by adding a workflow-level `concurrency` block to your own calling workflow, so the whole run — rsync jobs included — queues behind any other run of it:

```yaml
concurrency:
  group: ${{ github.workflow }}
  cancel-in-progress: false
```

This doesn't need to match the group key above — that pair already handles deploy-vs-rollback DB safety independently of this.

**Hosts that limit SSH connections:**

Every upload job opens its own SSH connections (a `mkdir -p` for the release path, then the rsync), and GitHub starts jobs with the same `needs:` at the same time. Some hosts cap concurrent SSH connections per user: WP Engine allows 5, and a deploy with six upload jobs goes over it, failing an upload with:

```
The concurrent connection limit of 5 connections per user has been reached.
```

Nothing live changes when this happens (the swap never starts), but the run fails. Put components of the same type into one matrix job and cap it with `max-parallel`, so the number of uploads running at once stays under the host's limit. Here the theme's job plus two plugins at a time makes at most 3:

```yaml
  deploy_theme:
    needs: [setup, prepare_releases_dir]
    uses: pie/.github/.github/workflows/deploy.yaml@main
    with:
      ssh-host: example.com
      destination-path: /home/piecode/site/public_html/releases/${{ needs.setup.outputs.short-sha }}/themes/my-theme
      deploy-type: atomic
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}

  deploy_plugins:
    needs: [setup, prepare_releases_dir]
    name: Deploy ${{ matrix.plugin.name }}
    strategy:
      max-parallel: 2     # with deploy_theme, at most 3 uploads at once
      fail-fast: false    # let the others finish; atomic_deploy won't run anyway
      matrix:
        plugin:
          - name: "My Plugin"
            slug: my-plugin
          - name: "My Other Plugin"
            slug: my-other-plugin
          - name: "A Third Plugin"
            slug: a-third-plugin
    uses: pie/.github/.github/workflows/deploy.yaml@main
    with:
      ssh-host: example.com
      source-path: ./plugins/${{ matrix.plugin.slug }}/
      destination-path: /home/piecode/site/public_html/releases/${{ needs.setup.outputs.short-sha }}/plugins/${{ matrix.plugin.slug }}
      deploy-type: atomic
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}

  atomic_deploy:
    needs: [deploy_theme, deploy_plugins]   # waits for every matrix entry
    uses: pie/.github/.github/workflows/atomic-deploy.yaml@main
    with:
      ssh-host: example.com
      wp-root: /home/piecode/site/public_html
      site-url: https://example.com
      components: |
        themes:my-theme
        plugins:my-plugin
        plugins:my-other-plugin
        plugins:a-third-plugin
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}
```

- `components` still lists every component by hand: it must match what the upload jobs put in the release, one line per matrix entry.
- `max-parallel` only limits the matrix job itself. Count every other upload job with the same `needs:` (here the theme) towards the host's limit, and keep at least one connection spare for anything else using the same SSH user.

**Migrations run against live tables:**

Earlier versions of this workflow cloned every table to a new prefix, migrated the copy, then switched `wp-config.php` over — giving an instant fallback if something went wrong, at the cost of a lot of moving parts (full DB export, foreign key/trigger reconstruction, prefix bookkeeping) for a safety net that MySQL's non-transactional DDL couldn't fully honour anyway. Mainstream migration tools (Laravel, Rails, Django) don't clone either — they migrate live tables directly, for the same reason. This workflow now does the same:

- **Confirm migrations against a staging copy of the site first.** The dry run here only checks that the SQL is syntactically valid against the live schema — it can't tell you whether the migration does the right thing.
- **Take a full site backup before deploying migrations.** Nothing in this workflow backs up the database. If a migration fails partway through, the affected tables are left in whatever state that migration reached, and the deploy stops with the site in maintenance mode for manual recovery — there's no automatic revert.

**Server directory structure:**

`releases/` is created inside `wp-root` — not a sibling of it — because some hosts don't grant the deploy user write access above the web root. See **Requirements** below for the access rule this requires.

```
/home/piecode/site/public_html/     ← WordPress root
├── releases/
│   ├── {current-sha}/          ← new deploy lands here via rsync
│   │   ├── plugins/
│   │   │   └── my-plugin/
│   │   ├── themes/
│   │   │   └── my-theme/
│   │   └── migrations/
│   └── {previous-sha}/         ← kept for rollback
└── wp-content/
    ├── plugins/
    │   └── my-plugin/      ← files copied from releases/{sha}/plugins/my-plugin/
    └── themes/
        └── my-theme/       ← files copied from releases/{sha}/themes/my-theme/
```

**Requirements:**

`releases/` lives inside `wp-root` — not a sibling of it — because some hosts (confirmed on at least two we've deployed to) don't grant the deploy user write access above the web root. That means it's web-reachable by default unless blocked, and no single mechanism guarantees that across every host, so this uses three layers together rather than relying on any one of them:

1. **Automatic, before anything is uploaded:** the **Prepare Releases Directory** workflow creates `releases/.htaccess` (`Require all denied`) and tightens the directory to `chmod 700` — required as the first job in the deploy pipeline (see its own section below), so `releases/` is protected before the plugin/theme/migrations rsync jobs or `swap-and-migrate`'s own upload ever put anything in it. `swap.sh` repeats the same thing, idempotently, as a defensive fallback — but that runs after this deploy's own dry run and live migrations, which is too late to matter if either of those fails first; the workflow running first is what actually closes the gap. Neither is a guarantee on its own regardless of timing — `.htaccess` only takes effect on Apache with `AllowOverride` enabled for that path, and the permission tightening only blocks the web server where it runs as a *different* OS user than the deploy user, which isn't true on most per-site shared hosting (PHP-FPM-per-user, `suexec`, etc. — the same architecture that forces `releases/` inside `wp-root` in the first place).
2. **Manual, one-time, per host — do this before your first deploy:** add the actual server-level deny rule, since (1) can't be relied on alone:
   - **Apache** (if `AllowOverride` isn't already enabled for `wp-root`) — add to the vhost config:
     ```apache
     <Directory "/path/to/wp-root/releases">
       Require all denied
     </Directory>
     ```
   - **Nginx** — add to the site's server block:
     ```nginx
     location ~ ^/releases/ { deny all; }
     ```
3. **Automatic, every deploy, if `site-url` is set:** before `swap.sh` runs, `atomic_deploy` fetches a known file under `releases/` over real HTTP and stops the deploy if it's actually reachable; if the site can't be reached at all, the deploy carries on and the run is marked failed at the end (see **How it works** above and **Inputs** below). This is what actually confirms (1) and (2) are working, rather than trusting either blindly.

**Inputs:**

- `ssh-host`: SSH host. Required.
- `wp-root`: Absolute path to the WordPress root on the server. Required. Must start with `/`.
- `components`: Newline-separated list of components in `type:name` format. Required. The rsync job for each one must deploy to `releases/{sha}/{type}/{name}` (not just `{name}`) — otherwise a plugin and a theme sharing the same name would resolve to the same release path and clobber each other.
- `ssh-port`: SSH port. Optional, default is `22`.
- `ssh-user`: SSH user. Optional, default is `piecode`.
- `site-url`: Public URL of the site (e.g. `https://example.com`). Optional, but strongly recommended — enables the pre-swap `releases/` exposure check described above. The check is skipped entirely when this is omitted.

**Secrets:**

- `SSH_PRIVATE_KEY`: SSH private key. Required.

**Example:**

```yaml
name: Deploy to Production
on:
  push:
    branches:
      - production
jobs:
  setup:
    uses: pie/.github/.github/workflows/setup.yaml@main

  prepare_releases_dir:
    needs: setup
    uses: pie/.github/.github/workflows/prepare-releases-dir.yaml@main
    with:
      ssh-host: example.com
      wp-root: /home/piecode/site/public_html
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}

  deploy_plugin:
    needs: [setup, prepare_releases_dir]
    uses: pie/.github/.github/workflows/deploy.yaml@main
    with:
      ssh-host: example.com
      destination-path: /home/piecode/site/public_html/releases/${{ needs.setup.outputs.short-sha }}/plugins/my-plugin
      deploy-type: atomic
      npm: true
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}

  deploy_theme:
    needs: [setup, prepare_releases_dir]
    uses: pie/.github/.github/workflows/deploy.yaml@main
    with:
      ssh-host: example.com
      destination-path: /home/piecode/site/public_html/releases/${{ needs.setup.outputs.short-sha }}/themes/my-theme
      deploy-type: atomic
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}

  deploy_migrations:
    needs: [setup, prepare_releases_dir]
    uses: pie/.github/.github/workflows/deploy.yaml@main
    with:
      ssh-host: example.com
      source-path: migrations/
      destination-path: /home/piecode/site/public_html/releases/${{ needs.setup.outputs.short-sha }}/migrations
      deploy-type: atomic
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}

  atomic_deploy:
    needs: [deploy_plugin, deploy_theme, deploy_migrations]
    uses: pie/.github/.github/workflows/atomic-deploy.yaml@main
    with:
      ssh-host: example.com
      wp-root: /home/piecode/site/public_html
      site-url: https://example.com
      components: |
        plugins:my-plugin
        themes:my-theme
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}
```

**Rollback:**

To undo the most recent deploy as a whole — files and any migrations it applied, together — use the [Rollback Deploy](#rollback-deploy) workflow instead of doing this by hand; it performs the same steps below with the strict verification described in its own section, and only ever targets the single most recent release. What follows is the manual process it automates, plus what to do for cases it doesn't cover: rolling back further than one release, or recovering from a deploy that failed partway through (Rollback Deploy's checks will refuse to run against a site in that state, by design).

If no migrations ran, resync each component from the prior release back to the live directory:

```bash
WP_ROOT=/home/piecode/site/public_html
RELEASES=/home/piecode/site/public_html/releases
PRIOR=$(ls -dt "$RELEASES"/*/  | sed -n '2p')

rsync -a --delete "${PRIOR}plugins/my-plugin/" "$WP_ROOT/wp-content/plugins/my-plugin/"
rsync -a --delete "${PRIOR}themes/my-theme/"  "$WP_ROOT/wp-content/themes/my-theme/"

wp cache flush --path="$WP_ROOT"
```

If migrations ran, rolling back the code alone leaves it running against the migrated schema, which may or may not be compatible. Two options, in order of preference:

1. **Run the [Rollback Migrations](#rollback-migrations) workflow**, if the migrations that ran define a `-- +migrate Down` section — see **SQL Migrations** below. It only reverses schema shape, not data a migration deleted or transformed.
2. **Restore from your own pre-deploy backup** — required for anything the rollback can't undo (a migration with no Down section, or one that changed data). See **Migrations run against live tables** above — this workflow doesn't take a backup for you.

If the workflow run's log shows the site is still in maintenance mode, the deploy failed after migrations had already started. Before deactivating maintenance mode, verify which migrations were recorded as applied and that component directories are in a consistent state — the log output includes the exact commands to run.

**Cleaning up after a manual recovery:** the `releases/{sha}/` directory for a failed deploy (its component copies, `swap.sh`, `migrate.sh`, `queries/`) is only pruned by a *later successful* deploy's own pruning step (Step 6) — a run that stops for manual recovery never reaches it. In practice this self-heals within a deploy or two once you're back to shipping normally: pruning only ever keeps a release as "prior" once it has `deploy-complete.txt` (written only on full success, and removed again by Rollback Deploy from a release it rolls back), so a failed release is pruned away the same as any older one rather than occupying that slot. If you're not deploying again soon and want it gone immediately, it's safe to `rm -rf releases/{sha}/` yourself.

---

### Rollback Migrations

Reverts the most recently applied batch of database migrations, directly against the live tables. Triggered manually from the Actions tab (`workflow_dispatch`) — no SSH access to the deploy user is needed, since it reuses the same `SSH_PRIVATE_KEY` secret the deploy pipeline already has.

**How it works:**

Checks out the repo, connects over SSH (same as Atomic Deploy), uploads a fresh copy of `rollback.sh` plus the local `migrations/queries/` directory to a temporary directory on the server, runs it, then deletes that temporary directory regardless of outcome — nothing is left behind on the server.

`rollback.sh` derives the same `table_prefix` and migrations tracking table `swap.sh` would have used (from `wp-root` and the repository name — no need to look either up yourself), finds the most recently applied batch (the migrations from one specific deploy, identified by its short SHA), and reverts them **in reverse order**:

- A migration with a `-- +migrate Down` section: its Down SQL runs, then its tracking row is removed — only once the Down SQL actually succeeds, so a failure partway through a batch leaves an accurate record of what's still applied, and re-running the workflow picks up from there.
- A migration with no Down section: left as-is, logged clearly, not treated as an error — this is deliberate so a mixed batch (some migrations revertible, some not) doesn't fail outright partway through.

Down only reverses schema shape, not data a migration deleted or transformed — restore from your own backup for that (see **Migrations run against live tables** under Atomic Deploy).

If the batch fails partway through (one migration's Down section or tracking-row update fails after an earlier one in the same batch already succeeded), maintenance mode is deliberately left on rather than cleared automatically — the schema may be in a mix of reverted and un-reverted state, and bringing the site back online then would serve traffic against that inconsistency. The log names the exact query to check which migrations in the batch are still applied before deactivating it manually.

**Inputs:**

- `ssh-host`: SSH host. Required.
- `wp-root`: Absolute path to the WordPress root on the server. Required. Must start with `/`.
- `ssh-port`: SSH port. Optional, default is `22`.
- `ssh-user`: SSH user. Optional, default is `piecode`.
- `releases-dir`: Absolute path to a writable directory used only to stage this run's temporary working directory. Optional, defaults to a `releases` subdirectory inside `wp-root`.
- `migrations-path`: Local path (relative to the checked-out repo) containing the `migrations` directory. Optional, default is `migrations`.

**Secrets:**

- `SSH_PRIVATE_KEY`: SSH private key. Required — the same one used for Atomic Deploy.

**Example:**

```yaml
name: Rollback Migrations
on:
  workflow_dispatch:
jobs:
  rollback_migrations:
    uses: pie/.github/.github/workflows/rollback-migrations.yaml@main
    with:
      ssh-host: example.com
      wp-root: /home/piecode/site/public_html
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}
```

---

### Rollback Deploy

Fully reverts the most recent release — component files **and** any database migrations that specific deploy applied — directly against the live tables. Triggered manually from the Actions tab (`workflow_dispatch`), reusing the same `SSH_PRIVATE_KEY` secret. Scoped strictly to the single most recent release: there is no "go back N releases" mode, since `releases/` only ever keeps the current release plus one prior (see **Atomic Deploy**'s pruning step).

This is a different, narrower tool than **Rollback Migrations**: that one reverts whatever the DB's most recent migration batch happens to be, which can be several deploys behind if the deploys in between were code-only. Rollback Deploy always targets the exact deploy currently live, verified rather than inferred (see below) — use it when you want to undo the last deploy as a whole, not just undo a schema change.

**How it works:**

Connects over SSH and uploads a fresh copy of `rollback-deploy.sh` to a temporary directory on the server, runs it, then deletes that temporary directory regardless of outcome. Unlike Rollback Migrations, there's no repo checkout and nothing else to upload — `rollback-deploy.sh` reads the current release's own `components.txt`, `queries/`, and `full-sha.txt` directly from `releases/{sha}/migrations/` on the server, the exact files that release actually deployed, not whatever a fresh checkout of some branch happens to have.

Only release directories containing `deploy-complete.txt` are considered when identifying "current" and "prior" — not just `components.txt`, which is written before `swap.sh` even runs and so only proves a release's files were uploaded, not that it ever actually went live. `deploy-complete.txt` is written by `swap.sh` only once that deploy's migrations (if any) and component swap have both fully succeeded; a release whose dry run or swap failed partway never gets one, so it's skipped entirely rather than risk restoring to (or computing a migrations batch from) a release that was never actually live. Once the files are restored, Rollback Deploy removes `deploy-complete.txt` from the release it rolled back, which is no longer live: the next deploy's pruning then keeps the restored release as "prior" (and removes the rolled-back one), and a later rollback targets the restored release.

If a component's live directory is missing but its `.previous` copy exists (an earlier deploy or rollback stopped between its two renames), that copy is moved back to live first, with a warning in the log, so the checks below see it.

Before touching anything else live, it runs two further strict checks and refuses to proceed if either fails, rather than guessing:

- **Directory check:** the live `wp-content/{type}/{name}` for every component is compared (full recursive content diff, not just a file listing) against that same component's copy inside the current release directory. Any mismatch — a manual edit, a previous rollback that failed partway — means the recorded "current release" can't be trusted, so it refuses rather than risk reverting the wrong thing.
- **Database check:** the current release's exact full (40-character) git SHA — recorded in `full-sha.txt` at deploy time — is matched against the migrations table's `batch` column exactly. Release directories are named by the short SHA, which isn't matched by prefix against the full-SHA batch column — the same short-SHA collision risk `full-git-sha` exists to avoid elsewhere in this pipeline.

Once both pass, it proceeds in the order you'd expect for an "undo the last deploy" operation:

1. Enables maintenance mode — always, even if this release had no migrations, since live files are being swapped either way.
2. Restores every component from the prior release directory, using the same two-pass stage-then-atomic-swap `swap.sh` uses for a forward deploy.
3. If the current release applied any migrations (matched by its exact batch above), reverts them in reverse order — same Up/Down convention and partial-failure handling as Rollback Migrations.
4. Disables maintenance mode.

If a component exists in the current release but has no corresponding directory in the prior one (e.g. it was newly added in the deploy being undone), it refuses outright — there's nothing to automatically revert that component to. The same partial-failure safety as Rollback Migrations applies throughout: a failure after live changes begin leaves maintenance mode on for manual inspection rather than bringing the site back up mid-revert.

**Inputs:**

- `ssh-host`: SSH host. Required.
- `wp-root`: Absolute path to the WordPress root on the server. Required. Must start with `/`.
- `ssh-port`: SSH port. Optional, default is `22`.
- `ssh-user`: SSH user. Optional, default is `piecode`.
- `releases-dir`: Absolute path to the releases directory, used both to find the current/prior release and to stage this run's temporary working directory. Optional, defaults to a `releases` subdirectory inside `wp-root`.

**Secrets:**

- `SSH_PRIVATE_KEY`: SSH private key. Required — the same one used for Atomic Deploy.

**Example:**

```yaml
name: Rollback Deploy
on:
  workflow_dispatch:
jobs:
  rollback_deploy:
    uses: pie/.github/.github/workflows/rollback-deploy.yaml@main
    with:
      ssh-host: example.com
      wp-root: /home/piecode/site/public_html
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}
```

---

### Deploy via Rsync

Deploys to a remote server using rsync, supporting both SSH key and password-based authentication.

**Setup:**

- Generate an SSH keypair for your repository if you haven't already — [GitHub docs](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/generating-a-new-ssh-key-and-adding-it-to-the-ssh-agent#generating-a-new-ssh-key)
- Add `SSH_PRIVATE_KEY` to your repository secrets (used as the SSH password when `sshpass: true`).
- Add `SSH_PUBLIC_KEY` to your repository variables.
- Add an `.rsyncignore` file to the root of your repo listing files that should not be deployed.

**Inputs:**

- `ssh-host`: The SSH host. Required.
- `destination-path`: The path on the remote server to deploy to. Required.
- `source-path`: The path within the repo to deploy files from. Optional, default is `.`.
- `working-directory`: Working directory to run commands in. Optional, default is `.`.
- `ssh-port`: The SSH port. Optional, default is `22`.
- `ssh-user`: The SSH user. Optional, default is `piecode`.
- `sshpass`: Use password-based auth (sshpass) instead of an SSH key. Optional, default is `false`. When `true`, `SSH_PRIVATE_KEY` is used as the password.
- `rsync-args`: Additional arguments to pass to rsync. Optional, default is `--no-perms --no-times --no-owner --delete-after --delete-excluded`.
- `composer`: Run `composer install` before deploying. Optional, default is `false`.
- `composer-args`: Additional arguments to pass to composer. Optional, default is `--no-dev --no-interaction --no-progress --optimize-autoloader --prefer-dist`.
- `php-version`: PHP version to run `composer install` with. Optional, default is `8.5`.
- `php-extensions`: PHP extensions to install for `composer install`, comma-separated. Optional, default is `mbstring`.
- `npm`: Run `npm install` and build before deploying. Optional, default is `false`.
- `node_version`: Node.js version for the build. Optional, default is `18`.
- `npm-run-command`: Command to run after `npm install`. Optional, default is `npm run build`.
- `deploy-type`: `standard` or `atomic`. Optional, default is `standard`, which deploys exactly as this workflow always has. `atomic` is for the upload jobs of **Atomic Deploy**: it creates `destination-path` with `mkdir -p` before uploading and passes the inputs to npm and rsync as quoted environment variables, so `source-path` is a single path (no glob expansion) and `npm-run-command` is a single command (no `&&` chaining). Any other value fails the job before anything is built or uploaded.

**Secrets:**

- `SSH_PRIVATE_KEY`: SSH private key (or password when `sshpass: true`). Required.

**Example:**

```yaml
name: Deploy to WP Engine
on:
  workflow_dispatch:
jobs:
  deploy:
    uses: pie/.github/.github/workflows/deploy.yaml@main
    with:
      ssh-host: some_site.ssh.wpengine.net
      ssh-user: some_site
      destination-path: /home/wpe-user/sites/anysite/wp-content/plugins/some-plugin
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}
```

---

### Deploy via FTP

Deploys to a remote server over FTP with optional Composer and npm build steps.

**Inputs:**

- `ftp-host`: The FTP server host. Required.
- `ftp-username`: The FTP username. Required.
- `destination-path`: The destination path on the remote server. Required.
- `ftp-port`: The FTP port. Optional, default is `21`.
- `ftp-exclude`: Glob patterns of files to exclude. Optional, default excludes `.git*` and `node_modules`.
- `composer`: Run `composer install` before deploying. Optional, default is `false`.
- `php-version`: PHP version to run `composer install` with. Optional, default is `8.5`.
- `php-extensions`: PHP extensions to install for `composer install`, comma-separated. Optional, default is `mbstring`.
- `npm`: Run `npm install` and build before deploying. Optional, default is `false`.
- `node_version`: Node.js version for the build. Optional, default is `18`.

**Secrets:**

- `FTP_PASSWORD`: FTP password. Required.

**Example:**

```yaml
name: Deploy via FTP
on:
  workflow_dispatch:
jobs:
  deploy:
    uses: pie/.github/.github/workflows/deploy-via-ftp.yaml@main
    with:
      ftp-host: ftp.example.com
      ftp-username: myuser
      destination-path: /public_html/my-plugin
    secrets:
      FTP_PASSWORD: ${{secrets.FTP_PASSWORD}}
```

---

### Synchronise Environments

Logs into a remote server over SSH and runs a script to copy one environment into another.

**Inputs:**

- `ssh-host`: The SSH host. Required.
- `synchronisation-script`: Remote path to the synchronisation script. Required.
- `ssh-port`: The SSH port. Optional, default is `22`.
- `ssh-user`: The SSH user. Optional, default is `piecode`.

**Secrets:**

- `SSH_PRIVATE_KEY`: SSH private key. Required.

**Example:**

```yaml
name: Synchronise Development Server
on: workflow_dispatch
jobs:
  run-synchronisation-workflow:
    uses: pie/.github/.github/workflows/synchronise.yaml@main
    with:
      ssh-host: 100.12.34.56
      synchronisation-script: ~/sync_live_to_dev.sh
    secrets:
      SSH_PRIVATE_KEY: ${{secrets.SSH_PRIVATE_KEY}}
```

---

### Create Release

Checks whether a release is required based on PR labels, bumps version numbers across key files, packages a zip artifact, and publishes a GitHub release.

**Trigger:** Label a pull request with `release:major`, `release:minor`, or `release:patch` before merging to `main`.

**What it does:**

1. Uses [release-on-push-action](https://github.com/rymndhng/release-on-push-action) in dry-run mode to determine whether a release is needed and what the next version should be.
2. If a release is required, checks out `main` and bumps the version string via `sed` in:
   - `package.json`
   - `update.json` (version field and download URL)
   - `{repository-name}.php` (Version header comment)
   - `changelog.md` (Unreleased section)
3. Commits and pushes the version bump.
4. Creates a zip of the repository root, respecting `.zipignore` if present.
5. Publishes a GitHub release with the version tag, auto-generated release notes, and the zip as a downloadable artifact.

**Example:**

```yaml
name: Release
on:
  push:
    branches:
      - main
jobs:
  release:
    uses: pie/.github/.github/workflows/release.yaml@main
```

---

## Actions

These composite actions are used internally by the workflows above but can also be referenced directly.

| Action | Description |
|---|---|
| `add-ssh-config` | Adds an SSH private key to the runner and creates a `server` host alias for key-based auth |
| `add-ssh-pass` | Installs sshpass and configures password-based SSH authentication |
| `deploy-via-rsync` | Runs an optional Composer/npm build then deploys files via rsync |
| `deploy-via-ftp` | Runs an optional Composer/npm build then deploys files via FTP |
| `prepare-releases-dir` | Creates and protects the releases directory before anything is uploaded into it |
| `reset-release-branches` | After `next-release` is merged into the default branch, recreates `next-release` and `review` from it. See below |
| `rollback-deploy` | Fully reverts the most recent release — component files and any migrations it applied — over SSH |
| `rollback-migrations` | Reverts the most recently applied batch of database migrations over SSH |
| `swap-and-migrate` | Runs DB migrations and atomic component swap in a single SSH session |
| `synchronise-remote` | Executes a synchronisation script on a remote server over SSH |
| `verify-branch-is-correct` | Fails the job if the current branch does not match the expected branch (default: `production`) |
| `verify-branch-is-up-to-date` | Fails the job if the current branch is behind the target branch (default: `main`) |

### Reset Release Branches

Runs when `next-release` is merged into the repo's default branch (`production` or `main`). It:

1. Waits for GitHub to delete `next-release` (the repo's "Automatically delete head branches" setting), then recreates it from the default branch. If `next-release` is still there, it is left alone.
2. Points open pull requests back at `next-release`. GitHub moves them to the default branch when `next-release` is deleted; only the ones moved by this release are touched.
3. Deletes `review` and recreates it from the default branch, if the repo has one or names a review deploy. **Commits that are only on `review` are dropped**; the old commit and the command to restore it are in the run's summary.
4. Starts the review deploy, if one is named, even if `review` hadn't changed. Running it again repairs a failed deploy. GitHub doesn't start workflows for branches that a workflow creates.

**Inputs:**

- `github-token`: Required. The job needs `contents`, `pull-requests` and `actions` write permission.
- `merged-at`, `merge-sha`: Required. From the pull request, as below.
- `review-deploy-workflow`: Workflow file that deploys `review`. It must allow `workflow_dispatch`. Optional.
- `wait-for-workflow`: Workflow file that pushes a version bump to the default branch after a release, so the branches start from the bump. Optional.

**Example:** `.github/workflows/reset_release_branches.yaml`

```yaml
name: Reset release branches
# When next-release is merged into the default branch, recreate next-release and review from it.
on:
  pull_request:
    types: [closed]
permissions:
  contents: write
  pull-requests: write
  actions: write
concurrency:
  group: reset-release-branches
  cancel-in-progress: false
jobs:
  reset:
    if: >
      github.event.pull_request.merged &&
      github.event.pull_request.head.ref == 'next-release' &&
      github.event.pull_request.head.repo.full_name == github.repository &&
      github.event.pull_request.base.ref == github.event.repository.default_branch
    runs-on: ubuntu-latest
    steps:
      - uses: pie/.github/actions/reset-release-branches@main
        with:
          github-token: ${{ github.token }}
          merged-at: ${{ github.event.pull_request.merged_at }}
          merge-sha: ${{ github.event.pull_request.merge_commit_sha }}
          review-deploy-workflow: dev_deploy.yaml
```

---

## Templates

### SQL Migrations

Copy `templates/migrations/` into your project to get the `migrations/queries/` directory structure. No scripts are needed per-project — `swap.sh` and `migrate.sh` are bundled with the action and uploaded to the server automatically on each deploy; `rollback.sh` is bundled separately and only uploaded when the **Rollback Migrations** workflow runs.

The calling workflow should rsync `migrations/` to `releases/${{ needs.setup.outputs.short-sha }}/migrations` (see the Atomic Deploy example below) and pass the component list to the `atomic-deploy` workflow. Using `github.sha` (the full 40-character SHA) here instead would put `queries/` under a directory `swap.sh` never looks in — it always resolves the release directory from the short SHA — so migrations would silently never be found and the deploy would proceed as if none were pending:

```yaml
components: |
  plugins:my-plugin
  themes:my-theme
```

**Naming convention:** `{four-digit-number}_{description}.sql` — the number controls execution order. Gaps are fine. Never renumber or delete a migration once committed.

```
migrations/queries/
├── 0001_add_source_column.sql
└── 0002_backfill_source_column.sql
```

**Table prefix placeholder:** Use `__WP_PREFIX__` in migration files wherever a table prefix is needed. It is replaced with the correct prefix at deploy time. Never hardcode `wp_` or any other prefix — a global string replacement would risk corrupting string literals or comments that happen to contain the prefix.

```sql
-- 0001_add_source_column.sql
ALTER TABLE __WP_PREFIX__posts ADD COLUMN source VARCHAR(255) DEFAULT NULL;
```

**Rollback (optional):** split a file into `-- +migrate Up` and `-- +migrate Down` sections to make it revertible via the **Rollback Migrations** workflow (see above). A file with no markers — like the plain example above — is treated as Up-only; rollback leaves its change in place and logs that it has nothing to revert, rather than guessing or failing. `Down` should reverse the schema shape `Up` created — it can't recover data `Up` deleted or transformed unless you explicitly write logic to preserve it first.

```sql
-- 0001_add_source_column.sql

-- +migrate Up
ALTER TABLE __WP_PREFIX__posts ADD COLUMN source VARCHAR(255) DEFAULT NULL;

-- +migrate Down
ALTER TABLE __WP_PREFIX__posts DROP COLUMN source;
```

Migrations are tracked per-project in a table named `{repo_name}_migrations` (derived automatically), including which deploy (`batch`) applied each one — the **Rollback Migrations** workflow uses this to undo one deploy's migrations at a time, most-recently-applied first. The table is created on first run if it does not exist.
