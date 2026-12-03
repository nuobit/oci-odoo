# Tools

This directory contains repository/operator/CI utilities for OCI Odoo image
workflows.

These scripts are not runtime image content and are not copied into production
containers by default. They are run from the base repository, from CI, or from a
derived image repository by pointing `OCI_ODOO_BASE_REPO` at this repository.

## Scripts

### `lock-repos`

Generates `repos.lock.yaml` from `repos.yaml`.

It is deliberately conservative:

- plain `lock-repos` preserves existing locked SHAs;
- new refs are resolved and added to the lock;
- deleted refs are removed from the lock;
- no branch is moved just because upstream advanced;
- it does not run `gitaggregate`;
- it does not materialize source trees;
- it does not generate or refresh `requirements.lock.txt`.

Refresh is always explicit:

```bash
tools/lock-repos
tools/lock-repos --refresh-merge ./odoo <remote> <ref>
tools/lock-repos --refresh ./odoo
tools/lock-repos --refresh-all
```

Use `--refresh-merge` for the surgical case: move exactly one selected merge.
Use `--refresh <dest>` to move every merge under one aggregate destination. Use
`--refresh-all` to move all selected sources in the repository.

If a merge is being added for the first time, plain `lock-repos` is enough.

### `odoo-enterprise-download`

Downloads an Odoo Enterprise source bundle from Odoo's official download
portal.

This is an acquisition tool only. It does not classify modules, does not import
Enterprise source into Git, and must never run inside Docker builds. The normal
flow is:

```text
odoo-enterprise-download -> source bundle + sha256
odoo-enterprise-import   -> private Enterprise Git mirror/cache
repos.yaml/repos.lock    -> normal image build
```

Example using a private subscription-code file:

```bash
tools/odoo-enterprise-download \
  --platform-version src_17e \
  --subscription-code-file ~/.config/oci-odoo/navalen/odoo-enterprise-subscription-code \
  --output-dir workdir/downloads \
  --report-json workdir/enterprise-download-report.json
```

The subscription code can be supplied in four ways:

- `--subscription-code-file`: recommended for automation. The file must be
  private (`chmod 600` or `chmod 400`).
- hidden interactive prompt: recommended for one-off manual runs.
- `ODOO_ENTERPRISE_SUBSCRIPTION_CODE`: acceptable for controlled CI/operator
  environments.
- `--subscription-code`: supported but not recommended because command-line
  arguments can leak through shell history and process listings.

The command prints and records:

- downloaded source bundle path;
- source bundle type;
- byte size;
- `sha256`;
- Odoo subscription-check result.

It does not write or print the subscription code. `--debug-http` redacts query
values from URLs before printing HTTP diagnostics.

Do not assume the source download is a ZIP. For `src_17e`, Odoo returned a
gzip-compressed TAR source bundle in May 2026. The downloader validates the payload as
a supported source bundle and records the detected type.

The tool sends `Accept-Encoding: identity`. Since September 2026 the portal
accepts but never answers a request whose `Accept-Encoding` is exactly
`gzip, deflate`, the Python `requests` default: the warm-up GET hits the read
timeout and nothing is checked or downloaded. Any other value is answered at
once, and transfer compression buys nothing for a gzip TAR and one small HTML
page. Keep the header if the session setup changes.

### `odoo-enterprise-import`

Inspects, imports or extracts an Odoo Enterprise source bundle or already
extracted source directory against a local Odoo Community checkout: the exact
one selected by `repos.lock.yaml`, or, in extract mode without a lock, the
checkout as it is.

This tool serves the Enterprise mirror import flow and, with `--extract-to`,
copies the Enterprise modules into a plain directory (extract mode, below). It
does not download from odoo.com. By default it is a dry-run and answers the
question: "given this Enterprise payload and this pinned official Community
source, which modules are Enterprise candidates and what would change in the
private Enterprise Git repo?" With `--apply`, it writes those changes into a
clean local Enterprise Git worktree.

Example:

```bash
tools/odoo-enterprise-import \
  --source-bundle /path/to/odoo-enterprise-17.tar.gz \
  --community-src /path/to/materialized/src/odoo \
  --repos-lock repos.lock.yaml \
  --current-src /path/to/private/odoo-enterprise \
  --report-json workdir/enterprise-import-report.json
```

If the Odoo Enterprise download has already been extracted, use
`--download-src` instead of `--source-bundle`:

```bash
tools/odoo-enterprise-import \
  --download-src /path/to/extracted/odoo-enterprise-download \
  --community-src /path/to/materialized/src/odoo \
  --repos-lock repos.lock.yaml \
  --current-src /path/to/private/odoo-enterprise
```

The report records three separate identities:

- `source_bundle_sha256`: the downloaded Enterprise source bundle identity;
- `source_bundle_identity`: the Odoo file name/date/size/SHA-256 that is safe
  to publish inside the private mirror README;
- `community_lock_revision`: the Community commit from `repos.lock.yaml`;
- `community_worktree_head`: the local Community checkout used for comparison.

Reports are execution artifacts, not source files for the Enterprise mirror.
Write them with `--report-json` to an operator workdir, task evidence folder, or
other private audit location outside the Enterprise source repository. They must
not store operator-local absolute paths such as laptop home directories,
temporary directories, or case workdirs. Source arguments such as
`--source-bundle`, `--download-src`, `--community-src`, `--current-src`, and
`--extract-to` are represented by stable hashes, commits, placeholders, and
module-relative paths instead.

The command fails when the Enterprise payload is not an exhaustive superset of
the Community source given with `--community-src`, or when that checkout is not
at the revision pinned by `--repos-lock`. Matching module names whose
Enterprise source bundle copy differs byte-for-byte from that Community source
are reported as Enterprise source bundle drift.

The normal safe Enterprise import workflow is to refresh the Community lock
first:

```bash
tools/lock-repos --refresh ./odoo
```

Then materialize/use that pinned Community source. The importer intentionally
trusts the Community source passed with `--community-src` as the source of
truth: every downloaded module absent from that Community checkout is treated
as Enterprise. No manual module-classification file is used.

The importer never asks interactive risk-confirmation questions. Risky states
fail with a clear error and require an explicit flag on the next run. Enterprise
source bundle drift aborts by default. If the operator has refreshed Community,
reviewed the listed modules, and accepts the drift, rerun with `--allow-drift`.

The tool still reads each Enterprise module manifest with `ast.literal_eval`
and reports the manifest license as useful metadata, but license is no longer
used to decide whether a module is Enterprise. Community membership decides.

If `--current-src` points to a checkout of the private Enterprise Git repo, the
report also contains an `import_plan` with actions. The plan compares with what
that checkout's `HEAD` stores, so `--current-src` must be inside a Git worktree:

- `add`: Enterprise modules not present in the current Enterprise source;
- `update`: Enterprise modules present in both places whose files differ from
  what `HEAD` stores: a path, a mode or the exact bytes;
- `remove`: current Enterprise source modules absent from the current Enterprise
  set;
- `unchanged`: Enterprise modules already identical in the current Enterprise
  source.

Default mode is review-only. To apply the plan, point `--current-src` at a
clean local checkout of the private Enterprise Git repo and pass `--apply`:

```bash
tools/odoo-enterprise-import \
  --source-bundle /path/to/odoo-enterprise-17.tar.gz \
  --community-src /path/to/materialized/src/odoo \
  --repos-lock repos.lock.yaml \
  --current-src /path/to/private/odoo-enterprise \
  --apply \
  --report-json workdir/enterprise-import-report.json
```

Apply mode creates:

- one commit per Enterprise module change, always.
- one README documentation commit when the source bundle identity block changes.

The per-module rule applies to additions, updates, removals, and any future
module-level import action. The Enterprise mirror tree is kept as source only:
no import-report directory is committed inside it.

The plan compares each Enterprise module of the bundle with what the mirror's
`HEAD` stores at the module's path, as Git tree entries: each file's path, its
mode (`100755` when the file's owner may execute it, else `100644`) and the
blob id of its exact bytes, hashed with `git hash-object --no-filters`. The
files on disk, the index and the operator's Git settings play no part, so a
module is an update exactly when one of its tree entries differs, a CRLF line
ending or an execute bit included. The plan reads every file of a bundle module
except bytecode and tool caches. A symbolic link in an Enterprise module of an extracted
download stops the import, the dry run included, with every such link named:
Git would store it as a link, not as its content, and Odoo's bundles hold
none. A TAR or ZIP bundle with link members is refused when it is extracted,
with each one named.

Apply mode stores the bundle's exact bytes through Git's plumbing, all or
nothing:

1. Before it writes anything, it stops on a submodule or a link at `addons`,
   `odoo` or `odoo/addons`, and on one that stands for a module inside `addons`
   or `odoo/addons`, since the plan cannot read modules through it; on a
   submodule at or inside a planned module's path; and on a `README.md` that
   Git holds as a link, a submodule or a folder, when the import records the
   bundle's identity in it. A link at the path of a module the import writes
   at the top level is replaced by the module's folder.
2. It writes the planned modules' blobs, stopping if a bundle file changed
   since the plan read it, then builds each module's commit in a temporary
   index (`git update-index --index-info`, `git write-tree`,
   `git commit-tree`): additions, updates, removals, then the README identity
   commit. The commits carry the operator's Git identity and are not signed,
   since `git commit-tree` signs none. Every planned action gets its commit, so
   the report's `apply_result.commits` matches the plan one to one. So far
   nothing the branch, the index or the worktree holds has changed.
3. Before the branch moves, it checks that each module's tree at the last
   commit equals the bundle's files and that no path outside the planned
   modules and `README.md` changed. It stops, with nothing changed, on a file
   the mirror's ignore rules hide where the import adds a path, since Git would
   overwrite it; and when Git's own dry run of the worktree update
   (`git read-tree -m -u -n`) refuses, for example over a local change that an
   assume-unchanged flag hides.
4. It moves the branch once, with `git update-ref` given the commit the plan
   read, so a branch that moved during the run is refused. The branch checked
   out at that moment takes the import: do not switch branches while it runs.
   From here on an interrupt waits until the import has ended.
5. It brings the index and the worktree to the new commit with
   `git read-tree -m -u`, then checks that the worktree holds every path the
   import changed as the new commit does: a removed file gone, an added or
   updated one there, as a file or a link, unless a sparse checkout keeps it
   out. Git only warns when it cannot delete a file, so this check, not Git's
   exit status, tells whether the step finished. If it did not (a full disk, a
   folder Git may not write), the branch already holds the import. The import
   then ends with an error that names the paths and the `git stash` command
   that finishes it once the cause is solved, and so does the clean-worktree
   check of the next run. Whatever differed from the import stays in that
   stash.

No hook runs during an import, nor does the operator's file-system monitor:
every Git command the importer runs in the mirror sets
`core.hooksPath=/dev/null` and turns `core.fsmonitor` off. It also turns
`core.ignoreStat` off, so no file is marked assume-unchanged, and never splits
its temporary indexes, which would leave their shared files in the
repository; the mirror's own index keeps the operator's `core.splitIndex`. The
clean-worktree check does not depend on the operator's
`status.showUntrackedFiles`.

The repository then holds the bundle's bytes, and Git writes the worktree
under the operator's own checkout settings. When the mirror's own attributes
or filters convert some of the imported files, such as `* text eol=lf` on a
file with CRLF line endings, Git reads them as modified when it compares their
content, and the next import would refuse to start. Apply mode then ends with a
`WARNING:` line that names those files and the attributes line that stops the
conversion, for the mirror's files alone. Under `core.autocrlf` alone no
warning comes: Git does not convert a file whose stored bytes already hold CRLF
line endings.

When `--source-bundle` is used, apply mode also updates the Enterprise mirror
README block delimited by:

```md
<!-- odoo-enterprise-source:start -->
...
<!-- odoo-enterprise-source:end -->
```

That block records only the Odoo source bundle file name, date, byte-size, and
SHA-256. It must not contain local paths, normalized operator filenames, command
lines, subscription codes, or import reports. This keeps human traceability in
the mirror without making operators copy hashes by hand. When `--download-src`
is used, the importer cannot know the original source bundle identity and does
not update that README block.

Removals require the explicit `--apply-removals` flag. This prevents accidental
deletion when a stale or incomplete Enterprise download is reviewed too quickly.
The command refuses to apply if `--current-src` is not a clean Git worktree.

Extract mode copies the Enterprise modules into a plain directory instead of a
Git mirror, for example the Enterprise addons folder of a local development
workspace. Each module becomes one directory directly inside the target, the
layout of Odoo's `enterprise` Git repository:

```bash
tools/odoo-enterprise-import \
  --source-bundle /path/to/odoo-enterprise-17.tar.gz \
  --community-src /path/to/workspace/odoo \
  --extract-to /path/to/workspace/addons/odoo-enterprise
```

The target must be missing or empty, and its parent an existing writable
directory; this is checked before the classification starts. Extract mode never
overwrites. Nothing is copied until the classification passes the same checks
as apply mode: a download that is not a superset of the Community source fails,
Enterprise source bundle drift fails unless `--allow-drift` is given, and with
`--repos-lock` a Community checkout HEAD that differs from the locked revision
fails unless `--allow-community-head-mismatch` is given. A download with no
module outside the Community source fails as well: there is nothing to extract.

The modules are first copied into a hidden staging directory next to the
target, which is renamed onto the target once every copy succeeded. A failed
extraction removes the staging directory, leaves the target exactly as it was,
and ends with a one-line error.

`--repos-lock` is optional in extract mode, and only there. Without it the
Community checkout is used as it is: its HEAD is not compared with any locked
revision, a warning in the human summary says so, and the report records
`community_lock_revision` and `community_dest` as `null`. The report's `mode` is
`extract`, and `extract_result.modules` lists the copied modules. `--extract-to`
cannot be combined with `--apply`, `--apply-removals`, or `--current-src`, and
without `--repos-lock` it cannot be combined with
`--allow-community-head-mismatch` either.

Enterprise source bundle drift requires the explicit `--allow-drift` flag. The
importer is an Enterprise tool, so the short flag name is enough; the error text
spells out that the drift is the source bundle's embedded Community copy differing
from the Community source: the freshly pinned official one with `--repos-lock`,
the checkout as it is without it.

When drift appears, the first response is to refresh Community and rerun. If
drift remains, review the affected module as embedded-Community drift, not as a
candidate Enterprise module. A strong review pattern is:

1. compare the source bundle module against the refreshed Community module;
2. list the files that differ;
3. inspect the latest official Community commit(s) touching those files;
4. compare source bundle file hashes against the parent of the latest Community
   commit.

The 2026-05-14 `l10n_jo_edi` drift validated this model. The Enterprise source bundle
files for `models/account_edi_xml_ubl_21_jo.py` and three XML test fixtures
matched the parent of Community commit `1601de2198ed...`, while refreshed
Community contained the newer fix. Therefore the module remained Community and
the import continued with `--allow-drift`.

When Community source has Git history, drift errors include a per-module
diagnosis block. The diagnostic is informational only; it never accepts drift
automatically. Possible diagnosis values:

- `source_bundle_lag_confirmed`: the source bundle copy matches the Community state
  immediately before a newer Community commit touching the drifted file(s);
- `unexplained_drift`: the source bundle copy does not match the checked recent
  Community ancestors;
- `limited_context`: the Community source has no Git history available, so the
  tool can list files and timestamps but cannot inspect commits.

All diagnostic timestamps are UTC ISO 8601 values ending in `Z`. The JSON report
stores this information under `enterprise_drift_details`.

By default, the command prints a short human summary followed by the full JSON
report. Use `--json-only` when stdout must be machine-parseable JSON only.

The download/acquisition step belongs in `odoo-enterprise-download`. Keep that
step separate from Docker builds and from this classification/import
validation.

The tests of this program live in `tools/tests/`. They run from the repository
root with the system Python and the `git` command; PyYAML is their only Python
dependency beyond the standard library:

```bash
python3 -m unittest discover -s tools/tests
```

### `update-base-image-digest`

Updates the pinned digest in `images/runtime/Dockerfile` for the selected
upstream base image.

Default target for the current Odoo 17 line:

```text
repository: library/python
tag:        3.10.20-slim-trixie
dockerfile: images/runtime/Dockerfile
```

Override with environment variables:

```bash
DOCKERFILE=images/runtime/Dockerfile \
BASE_IMAGE_REPOSITORY=library/python \
BASE_IMAGE_TAG=3.10.20-slim-trixie \
tools/update-base-image-digest
```

The script currently implements Docker Hub's registry API. If another registry
is needed later, add a dedicated resolver mode rather than partially
parameterizing Docker Hub URLs.

## Safety Rules

- Do not put credentials, tokens, private keys, kubeconfigs, or secret values
  in this directory.
- Do not make runtime containers depend on these scripts.
- Do not use these scripts to hide source generation inside a running Odoo
  container.
- Keep release materialization in the builder/source-build flow. In particular,
  `gitaggregate` must run only once for a release source-build.
- Keep operator-local paths out of committed examples. Use variables such as
  `OCI_ODOO_BASE_REPO` for transferable commands.
