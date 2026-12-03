# SPDX-FileCopyrightText: 2026 NuoBiT Solutions, S.L.
# SPDX-License-Identifier: Apache-2.0

"""Command-line tests of tools/odoo-enterprise-import.

Run from the repository root with the system Python and the git command;
PyYAML is the only Python dependency beyond the standard library:

    python3 -m unittest discover -s tools/tests
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "odoo-enterprise-import"
# Git runs without the user's configuration (no hooks, templates or commit signing)
# and with a fixed identity for the commits of the tests and of --apply.
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def write_module(path: Path, *, manifest_license: str = "LGPL-3") -> None:
    (path / "models").mkdir(parents=True)
    (path / "__manifest__.py").write_text(
        f'{{"name": "{path.name}", "license": "{manifest_license}"}}\n', encoding="utf-8"
    )
    (path / "__init__.py").write_text("from . import models\n", encoding="utf-8")
    (path / "models" / "__init__.py").write_text(f"# {path.name} models\n", encoding="utf-8")


def git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    )
    return result.stdout.strip()


def git_commit(path: Path, message: str) -> str:
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", message)
    return git(path, "rev-parse", "HEAD")


def write_lock(path: Path, revision: str) -> None:
    path.write_text(f"./odoo:\n  merges:\n    - odoo {revision}\n", encoding="utf-8")


def stored_files(repo: Path, path: str) -> dict[str, tuple[str, bytes]]:
    """What HEAD stores under path: each file's path below it, with its mode and its bytes."""
    listing = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", f"HEAD:{path}"],
        check=True,
        capture_output=True,
        env=GIT_ENV,
    ).stdout.decode("utf-8")
    files = {}
    for record in listing.split("\0")[:-1]:
        info, name = record.split("\t", 1)
        mode, _kind, blob = info.split(" ")
        files[name] = (
            mode,
            subprocess.run(
                ["git", "-C", str(repo), "cat-file", "blob", blob],
                check=True,
                capture_output=True,
                env=GIT_ENV,
            ).stdout,
        )
    return files


def mirror_state(repo: Path) -> dict[str, object]:
    """The branch, the index with its flags, what git status says and the worktree: what «nothing changed» compares."""
    return {
        "branch": git(repo, "symbolic-ref", "HEAD"),
        "head": git(repo, "rev-parse", "HEAD"),
        "index": git(repo, "ls-files", "-v", "--stage"),
        "status": git(repo, "status", "--porcelain", "--untracked-files=all", "--ignored"),
        "files": {
            item.relative_to(repo).as_posix(): (
                stat.filemode(item.lstat().st_mode),
                os.readlink(item) if item.is_symlink() else item.read_bytes() if item.is_file() else None,
            )
            for item in sorted(repo.rglob("*"))
            if item.relative_to(repo).parts[0] != ".git"
        },
    }


def index_is_split(repo: Path) -> bool:
    """Whether the repository's index is split: its main file holds the id of one of its shared index files."""
    index = (repo / ".git" / "index").read_bytes()
    return any(
        bytes.fromhex(shared.name.removeprefix("sharedindex.")) in index for shared in (repo / ".git").glob("sharedindex.*")
    )


def object_count(repo: Path) -> str:
    """What `git count-objects -v` says: it changes when anything is written to the object database."""
    return git(repo, "count-objects", "-v")


class EnterpriseImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.community = self.tmp / "workspace" / "odoo"
        self.download = self.tmp / "download" / "odoo-18.0+e.20260930"
        self.extract_to = self.tmp / "workspace" / "addons" / "odoo-enterprise"

        # An Odoo Community clone keeps base in odoo/addons and the other modules in addons.
        write_module(self.community / "odoo" / "addons" / "base")
        write_module(self.community / "addons" / "sale")
        git(self.community, "init", "-q", "-b", "main")
        self.community_head = git_commit(self.community, "Community")

        # The source bundle carries the same Community modules plus the Enterprise ones.
        write_module(self.download / "odoo" / "addons" / "base")
        write_module(self.download / "odoo" / "addons" / "sale")
        write_module(self.download / "odoo" / "addons" / "account_accountant", manifest_license="OEEL-1")
        write_module(self.download / "odoo" / "addons" / "web_studio", manifest_license="OEEL-1")

        # The workspace's addons folder, where the Enterprise modules go.
        self.extract_to.parent.mkdir()

    def run_tool(self, *args: str, env: dict[str, str] = GIT_ENV) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(TOOL), *args],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )

    def make_bundle(self) -> Path:
        bundle = self.tmp / "odoo_18.0+e.20260930.tar.gz"
        with tarfile.open(bundle, "w:gz") as archive:
            archive.add(self.download, arcname=self.download.name)
        return bundle

    def make_mirror(self, name: str = "mirror") -> Path:
        """Private Enterprise mirror: web_studio outdated, gone_module no longer in the bundle."""
        mirror = self.tmp / name
        write_module(mirror / "web_studio", manifest_license="OEEL-1")
        (mirror / "web_studio" / "models" / "__init__.py").write_text("# web_studio models, old\n", encoding="utf-8")
        write_module(mirror / "gone_module", manifest_license="OEEL-1")
        (mirror / "README.md").write_text("# Odoo Enterprise Source\n", encoding="utf-8")
        git(mirror, "init", "-q", "-b", "main")
        git_commit(mirror, "Mirror")
        return mirror

    def assert_stores_the_bundle(self, mirror: Path) -> None:
        """HEAD stores the bundle's Enterprise modules: the same files, with the same bytes."""
        for name in ("account_accountant", "web_studio"):
            module = self.download / "odoo" / "addons" / name
            self.assertEqual(
                {relative: data for relative, (_mode, data) in stored_files(mirror, name).items()},
                {item.relative_to(module).as_posix(): item.read_bytes() for item in module.rglob("*") if item.is_file()},
            )

    def git_env_with_fake(self, case: str) -> dict[str, str]:
        """GIT_ENV with a git that first runs `case`, a branch of a sh case on its arguments."""
        fake_bin = self.tmp / "bin"
        fake_bin.mkdir()
        (fake_bin / "git").write_text(
            "#!/bin/sh\n"
            f'case " $* " in {case} esac\n'
            f'exec {shutil.which("git")} "$@"\n',
            encoding="utf-8",
        )
        (fake_bin / "git").chmod(0o755)
        return {**GIT_ENV, "PATH": f"{fake_bin}{os.pathsep}{GIT_ENV['PATH']}"}

    def commit_community_fix_after_the_bundle(self) -> str:
        """Make the bundle's sale copy match the Community commit before a newer fix; return the new HEAD."""
        bundle_file = self.download / "odoo" / "addons" / "sale" / "models" / "__init__.py"
        os.utime(bundle_file, (1577836800, 1577836800))  # 2020-01-01, before both commits
        (self.community / "addons" / "sale" / "models" / "__init__.py").write_text(
            "# sale models, fixed\n", encoding="utf-8"
        )
        return git_commit(self.community, "Fix sale")

    def extracted_names(self) -> list[str]:
        return sorted(path.name for path in self.extract_to.iterdir())

    # Mirror flow: dry-run and --apply.

    def test_dry_run_requires_repos_lock(self):
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("error: the following arguments are required: --repos-lock\n", result.stderr)
        self.assertNotIn("[--repos-lock", result.stderr)

    def test_dry_run_reports_the_enterprise_modules(self):
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Enterprise import dry-run summary\n", result.stdout)
        self.assertIn("Warnings: none\n", result.stdout)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["community_dest"], "./odoo")
        self.assertEqual(report["community_lock_revision"], self.community_head)
        self.assertEqual(report["enterprise_modules"], ["account_accountant", "web_studio"])
        self.assertNotIn("extract_result", report)

    def test_dry_run_fails_on_a_community_head_mismatch_and_says_so_in_the_summary(self):
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, "0" * 40)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        self.assertEqual(result.returncode, 4)
        self.assertIn("  - Community checkout HEAD differs from repos.lock.yaml revision\n", result.stdout)
        self.assertIn(
            "ERROR: Community worktree HEAD differs from repos.lock.yaml revision. "
            "Use --allow-community-head-mismatch only after review.\n",
            result.stderr,
        )

    def test_dry_run_fails_when_the_download_lacks_a_community_module(self):
        write_module(self.community / "addons" / "crm")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "ERROR: Enterprise download is not an exhaustive superset of the pinned official Community source. "
            "Refresh the Enterprise source bundle and/or run lock-repos --refresh ./odoo, then retry.\n",
            result.stderr,
        )

    def test_dry_run_drift_diagnosis_names_the_pinned_community_and_the_mirror(self):
        fixed_head = self.commit_community_fix_after_the_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, fixed_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        self.assertEqual(result.returncode, 3)
        self.assertIn("differ from the freshly\npinned official Odoo Community source.\n", result.stderr)
        self.assertIn("  diagnosis: source_bundle_lag_confirmed\n", result.stderr)
        self.assertIn("\n  pinned official Community:\n    current commit: ", result.stderr)
        self.assertIn("\n    drifted module will not be imported into the Enterprise mirror.\n", result.stderr)

    def test_apply_commits_one_change_per_module(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        subjects = git(mirror, "log", "--reverse", "--format=%s").splitlines()
        self.assertEqual(len(subjects), 5)
        self.assertEqual(subjects[0], "Mirror")
        self.assertRegex(subjects[1], r"^\[ADD\] account_accountant: import from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertRegex(subjects[2], r"^\[IMP\] web_studio: update from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertRegex(subjects[3], r"^\[REM\] gone_module: remove from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertEqual(subjects[4], "[DOC] README: update source bundle identity")
        self.assertEqual(
            sorted(path.name for path in mirror.iterdir()),
            [".git", "README.md", "account_accountant", "web_studio"],
        )
        self.assertEqual(
            (mirror / "web_studio" / "models" / "__init__.py").read_text(encoding="utf-8"),
            "# web_studio models\n",
        )
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_apply_stores_the_bundle_files_the_mirror_ignores(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("*.pot\n", encoding="utf-8")
        git_commit(mirror, "Ignore translation templates")
        # The added module and the updated one each bring a file the mirror's ignore rules match.
        (self.download / "odoo" / "addons" / "account_accountant" / "i18n").mkdir()
        (self.download / "odoo" / "addons" / "account_accountant" / "i18n" / "account_accountant.pot").write_text(
            'msgid ""\n', encoding="utf-8"
        )
        (self.download / "odoo" / "addons" / "web_studio" / "i18n").mkdir()
        (self.download / "odoo" / "addons" / "web_studio" / "i18n" / "web_studio.pot").write_text(
            'msgid ""\n', encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertEqual(
            git(mirror, "ls-files", "--", "*.pot").splitlines(),
            ["account_accountant/i18n/account_accountant.pot", "web_studio/i18n/web_studio.pot"],
        )
        self.assertEqual(git(mirror, "status", "--porcelain", "--ignored"), "")

    def test_apply_leaves_the_files_ignored_outside_the_modules_untracked(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("*.tar.gz\n", encoding="utf-8")
        git_commit(mirror, "Ignore downloaded archives")
        (mirror / "odoo_18.0+e.20260930.tar.gz").write_bytes(b"an archive\n")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "ls-files", "--", "*.tar.gz"), "")
        self.assertEqual(
            git(mirror, "ls-files", "--others", "--ignored", "--exclude-standard"), "odoo_18.0+e.20260930.tar.gz"
        )

    def test_apply_does_not_store_the_bytecode_and_tool_caches_a_bundle_holds(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
        git_commit(mirror, "Ignore bytecode")
        # The plan never compares bytecode or a tool's cache, so the mirror must not store them either:
        # bytecode in its own folder and beside the sources, and a cache folder without bytecode.
        models = self.download / "odoo" / "addons" / "web_studio" / "models"
        (models / "__pycache__").mkdir()
        (models / "__pycache__" / "__init__.cpython-313.pyc").write_bytes(b"bytecode\n")
        (models / "legacy.pyc").write_bytes(b"bytecode\n")
        (models.parent / ".mypy_cache").mkdir()
        (models.parent / ".mypy_cache" / "cache.json").write_text("{}\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "show", "HEAD:web_studio/models/__init__.py"), "# web_studio models")
        self.assertEqual(git(mirror, "ls-files", "--", "*.pyc"), "")
        self.assertEqual(git(mirror, "ls-files", "--", "web_studio/.mypy_cache"), "")
        self.assertFalse((mirror / "web_studio" / "models" / "__pycache__").exists())
        self.assertFalse((mirror / "web_studio" / "models" / "legacy.pyc").exists())
        self.assertFalse((mirror / "web_studio" / ".mypy_cache").exists())

    def test_apply_ignores_a_link_to_a_directory_in_a_folder_the_plan_skips(self):
        mirror = self.make_mirror()
        # The plan never reads a module's __pycache__, so nothing in it can make the plan and Git differ.
        cache = self.download / "odoo" / "addons" / "web_studio" / "__pycache__"
        cache.mkdir()
        (cache / "models").symlink_to("../models")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "ls-files", "--", "web_studio/__pycache__"), "")

    def test_apply_ignores_a_link_to_nothing_among_the_names_the_plan_skips(self):
        mirror = self.make_mirror()
        # The plan never reads bytecode or a module's __pycache__, so a broken link there stops nothing.
        studio = self.download / "odoo" / "addons" / "web_studio"
        (studio / "__pycache__").mkdir()
        (studio / "__pycache__" / "models.cpython-313.pyc").symlink_to("missing.pyc")
        (studio / "models" / "legacy.pyc").symlink_to("missing.pyc")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "ls-files", "--", "web_studio/__pycache__", "web_studio/models/legacy.pyc"), "")

    def test_apply_stops_before_any_write_on_an_untracked_file_whatever_the_status_config(self):
        mirror = self.make_mirror()
        mirror_head = git(mirror, "rev-parse", "HEAD")
        # This setting hides untracked files from `git status`; the import must see them anyway.
        git(mirror, "config", "status.showUntrackedFiles", "no")
        (mirror / "web_studio" / "notes.txt").write_text("notes\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("--apply requires a clean Enterprise Git worktree:\n?? web_studio/notes.txt", result.stderr)
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), mirror_head)
        self.assertEqual((mirror / "web_studio" / "notes.txt").read_text(encoding="utf-8"), "notes\n")

    def test_apply_stops_before_any_write_on_a_link_that_holds_the_modules(self):
        # The modules lie in a folder outside the mirror, which the mirror reaches through a link.
        outside = self.tmp / "enterprise modules"
        write_module(outside / "web_studio", manifest_license="OEEL-1")
        (outside / "web_studio" / "models" / "__init__.py").write_text("# web_studio models, old\n", encoding="utf-8")
        write_module(outside / "gone_module", manifest_license="OEEL-1")
        mirror = self.tmp / "mirror"
        mirror.mkdir()
        (mirror / "README.md").write_text("# Odoo Enterprise Source\n", encoding="utf-8")
        (mirror / "addons").symlink_to(outside)
        git(mirror, "init", "-q", "-b", "main")
        mirror_head = git_commit(mirror, "The modules through a link")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        arguments = (
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        result = self.run_tool(*arguments)

        # One line for the link, and none for the files behind it, which lie outside the mirror.
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "--apply stopped before writing anything: Git holds a submodule or a link where the import replaces "
            "or reads modules, and it can neither replace a submodule nor read modules through a link:\n"
            "  addons\nReplace each with a plain folder or remove it, then rerun.\n",
        )
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), mirror_head)
        self.assertEqual(git(mirror, "status", "--porcelain"), "")
        self.assertTrue((outside / "gone_module" / "__manifest__.py").is_file())

        # The operator replaces the link with the folder it points to, then commits that folder.
        (mirror / "addons").unlink()
        shutil.copytree(outside, mirror / "addons")
        git_commit(mirror, "The modules in the mirror")
        rerun = self.run_tool(*arguments)

        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertEqual(git(mirror, "ls-files", "--", "addons/gone_module"), "")

    def test_apply_stops_before_any_write_on_a_module_that_is_a_link(self):
        # The mirror keeps its modules under addons, where web_studio is a link to a module outside the
        # mirror: HEAD stores the link alone, so the plan cannot see the module.
        outside = self.tmp / "studio modules"
        write_module(outside / "web_studio", manifest_license="OEEL-1")
        mirror = self.tmp / "mirror"
        write_module(mirror / "addons" / "gone_module", manifest_license="OEEL-1")
        (mirror / "addons" / "web_studio").symlink_to(outside / "web_studio")
        (mirror / "README.md").write_text("# Odoo Enterprise Source\n", encoding="utf-8")
        git(mirror, "init", "-q", "-b", "main")
        mirror_head = git_commit(mirror, "web_studio through a link")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "--apply stopped before writing anything: Git holds a submodule or a link where the import replaces "
            "or reads modules, and it can neither replace a submodule nor read modules through a link:\n"
            "  addons/web_studio\nReplace each with a plain folder or remove it, then rerun.\n",
        )
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), mirror_head)
        self.assertTrue((outside / "web_studio" / "__manifest__.py").is_file())

    def test_apply_leaves_alone_a_submodule_outside_the_modules(self):
        mirror = self.make_mirror()
        tools = self.tmp / "tools_repository"
        tools.mkdir()
        (tools / "check.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        git(tools, "init", "-q", "-b", "main")
        git_commit(tools, "Tools")
        # Its name starts with a module's, which must not make it a folder of that module.
        git(mirror, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(tools), "web_studio_tools")
        git_commit(mirror, "A submodule of tools beside the modules")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "ls-files", "-s", "--", "web_studio_tools").split()[0], "160000")

    def test_apply_twice_under_core_ignore_stat_succeeds(self):
        mirror = self.make_mirror()
        # With this setting Git marks assume-unchanged every file it adds, unless the import turns it off.
        git(mirror, "config", "core.ignoreStat", "true")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        arguments = (
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        result = self.run_tool(*arguments)
        rerun = self.run_tool(*arguments)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertEqual([line for line in git(mirror, "ls-files", "-v").splitlines() if line[0].islower()], [])

    def test_apply_updates_and_removes_the_modules_where_the_mirror_keeps_them(self):
        mirror = self.tmp / "mirror"
        write_module(mirror / "addons" / "web_studio", manifest_license="OEEL-1")
        (mirror / "addons" / "web_studio" / "models" / "__init__.py").write_text(
            "# web_studio models, old\n", encoding="utf-8"
        )
        write_module(mirror / "addons" / "gone_module", manifest_license="OEEL-1")
        (mirror / "README.md").write_text("# Odoo Enterprise Source\n", encoding="utf-8")
        git(mirror, "init", "-q", "-b", "main")
        git_commit(mirror, "Mirror with its modules under addons")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "show", "HEAD:addons/web_studio/models/__init__.py"), "# web_studio models")
        self.assertEqual(git(mirror, "ls-files", "--", "addons/gone_module"), "")
        self.assertEqual(git(mirror, "ls-files", "--", "web_studio", "gone_module"), "")

    def test_apply_reads_a_mirror_that_tracks_a_path_with_a_tab(self):
        mirror = self.make_mirror()
        # Git lists the index one entry per record, and a tab separates the path from the rest.
        (mirror / "release\tnotes.md").write_text("notes\n", encoding="utf-8")
        git_commit(mirror, "Release notes")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "show", "HEAD:release\tnotes.md"), "notes")

    def test_apply_stores_the_bundle_modules_whose_own_gitignore_matches_their_files(self):
        mirror = self.make_mirror()
        # The updated module brings a .gitignore that matches a file it brings too...
        (self.download / "odoo" / "addons" / "web_studio" / ".gitignore").write_text("*.pot\n", encoding="utf-8")
        (self.download / "odoo" / "addons" / "web_studio" / "i18n").mkdir()
        (self.download / "odoo" / "addons" / "web_studio" / "i18n" / "web_studio.pot").write_text(
            'msgid ""\n', encoding="utf-8"
        )
        # ...and the added module brings one that matches all its files, itself included.
        (self.download / "odoo" / "addons" / "account_accountant" / ".gitignore").write_text("*\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertEqual(
            git(mirror, "ls-files", "--", "account_accountant", "web_studio").splitlines(),
            [
                "account_accountant/.gitignore",
                "account_accountant/__init__.py",
                "account_accountant/__manifest__.py",
                "account_accountant/models/__init__.py",
                "web_studio/.gitignore",
                "web_studio/__init__.py",
                "web_studio/__manifest__.py",
                "web_studio/i18n/web_studio.pot",
                "web_studio/models/__init__.py",
            ],
        )
        self.assertEqual(git(mirror, "status", "--porcelain", "--ignored"), "")

    def test_apply_imports_a_module_whose_gitignore_the_bundle_drops(self):
        mirror = self.make_mirror()
        (mirror / "web_studio" / ".gitignore").write_text("*.pot\n", encoding="utf-8")
        git_commit(mirror, "web_studio ignores its translation templates")
        # The bundle's web_studio has no .gitignore, and a file the mirror's one matches.
        (self.download / "odoo" / "addons" / "web_studio" / "i18n").mkdir()
        (self.download / "odoo" / "addons" / "web_studio" / "i18n" / "web_studio.pot").write_text(
            'msgid ""\n', encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            git(mirror, "ls-files", "--", "web_studio").splitlines(),
            [
                "web_studio/__init__.py",
                "web_studio/__manifest__.py",
                "web_studio/i18n/web_studio.pot",
                "web_studio/models/__init__.py",
            ],
        )

    def test_apply_replaces_a_tracked_symlink_with_the_bundles_directory(self):
        mirror = self.make_mirror()
        (mirror / "web_studio" / "static").mkdir()
        (mirror / "web_studio" / "static" / "lib").symlink_to("../models")
        git_commit(mirror, "web_studio links its static library")
        # The bundle's web_studio has a directory where the mirror has the link.
        (self.download / "odoo" / "addons" / "web_studio" / "static" / "lib").mkdir(parents=True)
        (self.download / "odoo" / "addons" / "web_studio" / "static" / "lib" / "lib.js").write_text(
            "// lib\n", encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "ls-files", "--", "web_studio/static"), "web_studio/static/lib/lib.js")

    def test_apply_stops_before_any_write_on_a_readme_that_is_a_link(self):
        mirror = self.make_mirror()
        # Writing the identity block through the link would change the file it points to.
        (mirror / "NOTES.md").write_text("# Notes\n", encoding="utf-8")
        (mirror / "README.md").unlink()
        (mirror / "README.md").symlink_to("NOTES.md")
        mirror_head = git_commit(mirror, "The README is a link to the notes")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped before writing anything: README.md is a link in Git, and the import records the "
            "source bundle's identity in it as a plain file; make it one, then rerun.",
            result.stderr,
        )
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), mirror_head)
        self.assertEqual((mirror / "NOTES.md").read_text(encoding="utf-8"), "# Notes\n")

    def test_apply_stops_before_any_write_on_a_readme_that_is_a_folder(self):
        mirror = self.make_mirror()
        (mirror / "README.md").unlink()
        (mirror / "README.md").mkdir()
        (mirror / "README.md" / "index.md").write_text("# Odoo Enterprise Source\n", encoding="utf-8")
        mirror_head = git_commit(mirror, "The README is a folder")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped before writing anything: README.md is a folder in Git, and the import records the "
            "source bundle's identity in it as a plain file; make it one, then rerun.",
            result.stderr,
        )
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), mirror_head)

    def test_apply_from_a_folder_leaves_a_readme_that_is_a_link_alone(self):
        mirror = self.make_mirror()
        (mirror / "NOTES.md").write_text("# Notes\n", encoding="utf-8")
        (mirror / "README.md").unlink()
        (mirror / "README.md").symlink_to("NOTES.md")
        git_commit(mirror, "The README is a link to the notes")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        # A folder brings no source bundle identity, so the import writes no README.
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((mirror / "README.md").is_symlink())
        self.assertEqual((mirror / "NOTES.md").read_text(encoding="utf-8"), "# Notes\n")

    def test_apply_stores_a_new_readme_the_mirror_ignores(self):
        mirror = self.make_mirror()
        git(mirror, "rm", "-q", "README.md")
        (mirror / ".gitignore").write_text("README.md\n", encoding="utf-8")
        git_commit(mirror, "Remove the README and ignore it")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "[DOC] README: update source bundle identity")
        self.assertIn("<!-- odoo-enterprise-source:start -->", git(mirror, "show", "HEAD:README.md"))
        self.assertEqual(git(mirror, "ls-tree", "--format=%(objectmode)", "HEAD", "README.md"), "100644")
        self.assertEqual(git(mirror, "status", "--porcelain", "--ignored"), "")

    def test_apply_stops_before_any_commit_on_a_missing_community_module(self):
        mirror = self.make_mirror()
        mirror_head = git(mirror, "rev-parse", "HEAD")
        write_module(self.community / "addons" / "crm")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("ERROR: Enterprise download is not an exhaustive superset", result.stderr)
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), mirror_head)
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_apply_stops_before_any_commit_on_drift(self):
        mirror = self.make_mirror()
        mirror_head = git(mirror, "rev-parse", "HEAD")
        (self.download / "odoo" / "addons" / "sale" / "models" / "__init__.py").write_text(
            "# sale models, patched\n", encoding="utf-8"
        )
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 3)
        self.assertIn("ERROR: Enterprise source bundle drift detected.", result.stderr)
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), mirror_head)
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_apply_stops_before_any_commit_on_a_community_head_mismatch(self):
        mirror = self.make_mirror()
        mirror_head = git(mirror, "rev-parse", "HEAD")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, "0" * 40)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 4)
        self.assertIn("ERROR: Community worktree HEAD differs from repos.lock.yaml revision.", result.stderr)
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), mirror_head)
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    # Extract mode.

    def test_extract_copies_only_the_enterprise_modules(self):
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.extracted_names(), ["account_accountant", "web_studio"])
        self.assertEqual(
            (self.extract_to / "web_studio" / "models" / "__init__.py").read_text(encoding="utf-8"),
            "# web_studio models\n",
        )
        self.assertEqual(sorted(path.name for path in self.extract_to.parent.iterdir()), ["odoo-enterprise"])

    def test_extract_from_a_source_bundle_archive(self):
        bundle = self.make_bundle()

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.extracted_names(), ["account_accountant", "web_studio"])
        self.assertEqual(
            (self.extract_to / "account_accountant" / "models" / "__init__.py").read_text(encoding="utf-8"),
            "# account_accountant models\n",
        )

    def test_extract_summary_reports_the_extracted_modules(self):
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Enterprise import extract summary\n", result.stdout)
        self.assertIn("\nExtracted modules:            2\n", result.stdout)

    def test_extract_without_repos_lock_says_the_head_check_was_skipped(self):
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        skipped = "Community checkout HEAD not compared with a repos.lock.yaml revision: no --repos-lock given"
        self.assertIn(f"  - {skipped}\n", result.stdout)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["mode"], "extract")
        self.assertIsNone(report["community_lock_revision"])
        self.assertIsNone(report["community_dest"])
        self.assertEqual(report["community_worktree_head"], self.community_head)
        self.assertEqual(report["human_summary"]["warnings"], [skipped])
        self.assertEqual(
            report["extract_result"],
            {"destination": "<extract-to>", "modules": ["account_accountant", "web_studio"]},
        )

    def test_extract_without_repos_lock_recommendation_names_the_community_checkout(self):
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
            "--json-only",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout)["recommendations"],
            ["All downloaded modules absent from the Community checkout are treated as Enterprise modules."],
        )

    def test_extract_json_only_prints_only_the_report(self):
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
            "--json-only",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "extract")
        self.assertEqual(report["extract_result"]["modules"], ["account_accountant", "web_studio"])

    def test_extract_without_enterprise_modules_fails_and_creates_nothing(self):
        community_only = self.tmp / "community-only" / "odoo-18.0+e.20260930"
        write_module(community_only / "odoo" / "addons" / "base")
        write_module(community_only / "odoo" / "addons" / "sale")

        result = self.run_tool(
            "--download-src", str(community_only),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr, "Nothing to extract: the download holds no module outside the Community source.\n"
        )
        self.assertFalse(self.extract_to.exists())

    def test_extract_accepts_an_existing_empty_directory(self):
        self.extract_to.mkdir()

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.extracted_names(), ["account_accountant", "web_studio"])

    def test_extract_refuses_a_non_empty_directory(self):
        self.extract_to.mkdir()
        (self.extract_to / "keep.txt").write_text("kept\n", encoding="utf-8")

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, f"Refusing to extract: --extract-to is not empty: {self.extract_to}\n")
        self.assertEqual(self.extracted_names(), ["keep.txt"])
        self.assertEqual((self.extract_to / "keep.txt").read_text(encoding="utf-8"), "kept\n")

    def test_extract_refuses_a_file(self):
        self.extract_to.write_text("a file\n", encoding="utf-8")

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, f"Refusing to extract: --extract-to is not a directory: {self.extract_to}\n")
        self.assertEqual(self.extract_to.read_text(encoding="utf-8"), "a file\n")

    def test_extract_refuses_a_missing_parent(self):
        extract_to = self.tmp / "nowhere" / "odoo-enterprise"

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(extract_to),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            f"Refusing to extract: the parent of --extract-to is not an existing directory: {self.tmp / 'nowhere'}\n",
        )
        self.assertFalse((self.tmp / "nowhere").exists())

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_extract_refuses_a_read_only_parent(self):
        self.extract_to.parent.chmod(0o555)
        self.addCleanup(self.extract_to.parent.chmod, 0o755)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            f"Refusing to extract: the parent of --extract-to is not writable: {self.extract_to.parent}\n",
        )
        self.assertFalse(self.extract_to.exists())

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_extract_failure_leaves_the_directory_as_it_was(self):
        unreadable = self.download / "odoo" / "addons" / "web_studio" / "private"
        unreadable.mkdir()
        (unreadable / "data.xml").write_text("<odoo/>\n", encoding="utf-8")
        unreadable.chmod(0o000)
        self.addCleanup(unreadable.chmod, 0o755)
        self.extract_to.mkdir()

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            f"Extraction into {self.extract_to} failed; nothing was extracted: "
            f"[Errno 13] Permission denied: '{unreadable}'\n",
        )
        self.assertEqual(self.extracted_names(), [])
        self.assertEqual(sorted(path.name for path in self.extract_to.parent.iterdir()), ["odoo-enterprise"])

    def test_extract_rejects_apply(self):
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
            "--apply",
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("error: --extract-to cannot be combined with --apply\n", result.stderr)
        self.assertFalse(self.extract_to.exists())

    def test_extract_rejects_apply_removals(self):
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("error: --extract-to cannot be combined with --apply-removals\n", result.stderr)
        self.assertFalse(self.extract_to.exists())

    def test_extract_rejects_current_src(self):
        mirror = self.make_mirror()

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
            "--current-src", str(mirror),
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("error: --extract-to cannot be combined with --current-src\n", result.stderr)
        self.assertFalse(self.extract_to.exists())

    def test_extract_rejects_allow_community_head_mismatch_without_repos_lock(self):
        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
            "--allow-community-head-mismatch",
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("error: --allow-community-head-mismatch requires --repos-lock\n", result.stderr)
        self.assertFalse(self.extract_to.exists())

    def test_extract_with_repos_lock_at_the_community_head_extracts(self):
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--extract-to", str(self.extract_to),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.extracted_names(), ["account_accountant", "web_studio"])
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["community_lock_revision"], self.community_head)
        self.assertEqual(report["community_dest"], "./odoo")
        self.assertEqual(report["human_summary"]["warnings"], [])

    def test_extract_with_repos_lock_fails_on_a_community_head_mismatch(self):
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, "0" * 40)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 4)
        self.assertIn("ERROR: Community worktree HEAD differs from repos.lock.yaml revision.", result.stderr)
        self.assertFalse(self.extract_to.exists())

    def test_extract_with_repos_lock_and_an_allowed_head_mismatch_extracts_and_warns(self):
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, "0" * 40)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--extract-to", str(self.extract_to),
            "--allow-community-head-mismatch",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING: Community worktree HEAD differs from repos.lock.yaml revision.\n", result.stderr)
        self.assertEqual(self.extracted_names(), ["account_accountant", "web_studio"])

    def test_extract_fails_on_drift_without_allow_drift(self):
        (self.download / "odoo" / "addons" / "sale" / "models" / "__init__.py").write_text(
            "# sale models, patched\n", encoding="utf-8"
        )

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 3)
        self.assertIn("ERROR: Enterprise source bundle drift detected.", result.stderr)
        self.assertIn("Affected modules: sale\n", result.stderr)
        self.assertFalse(self.extract_to.exists())

    def test_extract_with_allow_drift_copies_only_the_enterprise_modules(self):
        (self.download / "odoo" / "addons" / "sale" / "models" / "__init__.py").write_text(
            "# sale models, patched\n", encoding="utf-8"
        )

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
            "--allow-drift",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING: Enterprise source bundle drift accepted with --allow-drift.", result.stderr)
        self.assertEqual(self.extracted_names(), ["account_accountant", "web_studio"])

    def test_extract_drift_error_without_repos_lock_names_the_community_checkout(self):
        self.commit_community_fix_after_the_bundle()

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 3)
        self.assertIn("differ from the Odoo\nCommunity checkout.\n", result.stderr)
        self.assertIn("  diagnosis: source_bundle_lag_confirmed\n", result.stderr)
        self.assertIn("\n  Community checkout:\n    current commit: ", result.stderr)
        self.assertIn("\n    drifted module will not be extracted.\n", result.stderr)
        self.assertNotIn("pinned", result.stderr)
        self.assertNotIn("Enterprise mirror", result.stderr)

    def test_extract_fails_when_the_download_lacks_a_community_module(self):
        write_module(self.community / "addons" / "crm")

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(
            result.stderr,
            "ERROR: Enterprise download is not an exhaustive superset of the Community checkout. "
            "Community modules missing from the download: crm. "
            "Refresh the Enterprise source bundle and/or update the Community checkout, then retry.\n",
        )
        self.assertFalse(self.extract_to.exists())

    # The bundle's exact bytes, stored through Git's plumbing whatever the mirror's settings.

    def test_apply_stores_the_bundle_bytes_under_core_autocrlf_input(self):
        mirror = self.make_mirror()
        git(mirror, "config", "core.autocrlf", "input")
        (self.download / "odoo" / "addons" / "web_studio" / "models" / "__init__.py").write_bytes(
            b"# web_studio models\r\n"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertEqual(
            stored_files(mirror, "web_studio"),
            {
                "__init__.py": ("100644", b"from . import models\n"),
                "__manifest__.py": ("100644", b'{"name": "web_studio", "license": "OEEL-1"}\n'),
                "models/__init__.py": ("100644", b"# web_studio models\r\n"),
            },
        )
        self.assertEqual(git(mirror, "status", "--porcelain"), "")
        self.assertNotIn("WARNING", result.stderr)

    def test_apply_stores_the_bundle_bytes_under_core_autocrlf_true(self):
        mirror = self.make_mirror()
        git(mirror, "config", "core.autocrlf", "true")
        (self.download / "odoo" / "addons" / "web_studio" / "models" / "__init__.py").write_bytes(
            b"# web_studio models\r\n"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertEqual(
            stored_files(mirror, "web_studio"),
            {
                "__init__.py": ("100644", b"from . import models\n"),
                "__manifest__.py": ("100644", b'{"name": "web_studio", "license": "OEEL-1"}\n'),
                "models/__init__.py": ("100644", b"# web_studio models\r\n"),
            },
        )
        # Git keeps a CRLF file it already stores as CRLF: under core.autocrlf it reads it unmodified.
        self.assertEqual(git(mirror, "status", "--porcelain"), "")
        self.assertNotIn("WARNING", result.stderr)

    def test_apply_stores_the_bundle_bytes_under_a_text_eol_lf_attribute_and_names_what_git_reads_as_modified(self):
        mirror = self.make_mirror()
        (mirror / ".git" / "info" / "attributes").write_text("* text eol=lf\n", encoding="utf-8")
        (self.download / "odoo" / "addons" / "web_studio" / "models" / "__init__.py").write_bytes(
            b"# web_studio models\r\n"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertEqual(
            stored_files(mirror, "web_studio")["models/__init__.py"],
            ("100644", b"# web_studio models\r\n"),
        )
        self.assertEqual(
            result.stderr.splitlines()[-1],
            "WARNING: the repository holds the imported bytes, but the mirror's own attributes or filters convert "
            "these files, so Git reads them as modified when it compares their content: "
            "web_studio/models/__init__.py. An import refuses to start while Git reads them so; to stop the "
            'conversion, add the line `"/**" -text -filter -ident -working-tree-encoding` at the end of '
            f"{mirror}/.git/info/attributes, then run `git -C {mirror} stash push --include-untracked` to write "
            "them as stored.",
        )

    def test_apply_names_a_converted_file_the_import_kept_with_an_old_timestamp(self):
        mirror = self.make_mirror()
        rates = mirror / "web_studio" / "data" / "rates.csv"
        rates.parent.mkdir()
        rates.write_bytes(b"code,rate\r\n")
        # The import leaves account_accountant as it is, so the warning does not name its file.
        write_module(mirror / "account_accountant", manifest_license="OEEL-1")
        accounts = mirror / "account_accountant" / "accounts.csv"
        accounts.write_bytes(b"code,name\r\n")
        git_commit(mirror, "Rates and accounts")
        # The files are older than the index, so Git trusts their timestamps and does not read them again:
        # status says nothing, while the attribute written below would convert them.
        os.utime(rates, (1_700_000_000, 1_700_000_000))
        os.utime(accounts, (1_700_000_000, 1_700_000_000))
        git(mirror, "update-index", "-q", "--refresh")
        (mirror / ".git" / "info" / "attributes").write_text("* text eol=lf\n", encoding="utf-8")
        (self.download / "odoo" / "addons" / "web_studio" / "data").mkdir()
        (self.download / "odoo" / "addons" / "web_studio" / "data" / "rates.csv").write_bytes(b"code,rate\r\n")
        (self.download / "odoo" / "addons" / "account_accountant" / "accounts.csv").write_bytes(b"code,name\r\n")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        # The import did not write the file again: it is the same in the bundle and in the mirror.
        self.assertEqual(rates.stat().st_mtime, 1_700_000_000)
        self.assertEqual(
            result.stderr.splitlines()[-1],
            "WARNING: the repository holds the imported bytes, but the mirror's own attributes or filters convert "
            "these files, so Git reads them as modified when it compares their content: "
            "web_studio/data/rates.csv. An import refuses to start while Git reads them so; to stop the "
            'conversion, add the line `"/**" -text -filter -ident -working-tree-encoding` at the end of '
            f"{mirror}/.git/info/attributes, then run `git -C {mirror} stash push --include-untracked` to write "
            "them as stored.",
        )

    def test_apply_stores_the_bundle_bytes_under_a_clean_filter_and_names_what_git_reads_as_modified(self):
        mirror = self.make_mirror()
        git(mirror, "config", "filter.marker.clean", "sed s/converted-by-the-filter/CONVERTED/")
        (mirror / ".git" / "info" / "attributes").write_text("* filter=marker\n", encoding="utf-8")
        (self.download / "odoo" / "addons" / "web_studio" / "data").mkdir()
        (self.download / "odoo" / "addons" / "web_studio" / "data" / "marker.txt").write_text(
            "converted-by-the-filter\n", encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertEqual(
            stored_files(mirror, "web_studio")["data/marker.txt"],
            ("100644", b"converted-by-the-filter\n"),
        )
        self.assertEqual(
            result.stderr.splitlines()[-1],
            "WARNING: the repository holds the imported bytes, but the mirror's own attributes or filters convert "
            "these files, so Git reads them as modified when it compares their content: "
            "web_studio/data/marker.txt. An import refuses to start while Git reads them so; to stop the "
            'conversion, add the line `"/**" -text -filter -ident -working-tree-encoding` at the end of '
            f"{mirror}/.git/info/attributes, then run `git -C {mirror} stash push --include-untracked` to write "
            "them as stored.",
        )

    def test_apply_stores_the_bundle_bytes_over_assume_unchanged_and_skip_worktree_flags(self):
        mirror = self.make_mirror()
        git(mirror, "update-index", "--assume-unchanged", "--", "web_studio/__init__.py")
        git(mirror, "update-index", "--skip-worktree", "--", "web_studio/models/__init__.py")
        (self.download / "odoo" / "addons" / "web_studio" / "__init__.py").write_text(
            "from . import models  # new\n", encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertEqual(
            stored_files(mirror, "web_studio"),
            {
                "__init__.py": ("100644", b"from . import models  # new\n"),
                "__manifest__.py": ("100644", b'{"name": "web_studio", "license": "OEEL-1"}\n'),
                "models/__init__.py": ("100644", b"# web_studio models\n"),
            },
        )
        self.assertEqual((mirror / "web_studio" / "__init__.py").read_bytes(), b"from . import models  # new\n")
        self.assertEqual((mirror / "web_studio" / "models" / "__init__.py").read_bytes(), b"# web_studio models\n")

    def test_apply_leaves_a_link_in_place_of_an_unchanged_module_kept_out_of_the_worktree(self):
        mirror = self.make_mirror()
        write_module(mirror / "account_accountant", manifest_license="OEEL-1")
        git_commit(mirror, "account_accountant")
        # As in a sparse checkout, the module is out of the worktree; the operator links a local copy in its
        # place, which the mirror's own ignore rules hide.
        git(
            mirror,
            "update-index",
            "--skip-worktree",
            "--",
            "account_accountant/__init__.py",
            "account_accountant/__manifest__.py",
            "account_accountant/models/__init__.py",
        )
        shutil.rmtree(mirror / "account_accountant")
        local_copy = self.tmp / "local" / "account_accountant"
        write_module(local_copy, manifest_license="OEEL-1")
        (mirror / "account_accountant").symlink_to(local_copy, target_is_directory=True)
        (mirror / ".git" / "info" / "exclude").write_text("/account_accountant\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        self.assertEqual(git(mirror, "status", "--porcelain", "--untracked-files=normal"), "")

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stored_files(mirror, "web_studio")["models/__init__.py"], ("100644", b"# web_studio models\n"))
        self.assertEqual(os.readlink(mirror / "account_accountant"), str(local_copy))
        self.assertEqual(
            [line for line in git(mirror, "ls-files", "-t").splitlines() if "account_accountant/" in line],
            [
                "S account_accountant/__init__.py",
                "S account_accountant/__manifest__.py",
                "S account_accountant/models/__init__.py",
            ],
        )

    def test_apply_stops_with_nothing_changed_on_a_local_edit_a_flag_hides(self):
        mirror = self.make_mirror()
        git(mirror, "update-index", "--assume-unchanged", "--", "web_studio/models/__init__.py")
        (mirror / "web_studio" / "models" / "__init__.py").write_text(
            "# a local edit the flag hides\n", encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped with nothing changed: Git would not update the worktree to the import:\n"
            "error: Entry 'web_studio/models/__init__.py' not uptodate. Cannot merge.\n",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stores_the_modules_past_a_failing_pre_commit_hook(self):
        mirror = self.make_mirror()
        hook = mirror / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho 'pre-commit refuses' >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertNotIn("pre-commit refuses", result.stderr)
        self.assertEqual(
            stored_files(mirror, "web_studio")["models/__init__.py"],
            ("100644", b"# web_studio models\n"),
        )

    def test_apply_stores_the_modules_past_a_failing_commit_msg_hook(self):
        mirror = self.make_mirror()
        hook = mirror / ".git" / "hooks" / "commit-msg"
        hook.write_text("#!/bin/sh\necho 'commit-msg refuses' >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertNotIn("commit-msg refuses", result.stderr)
        self.assertEqual(
            stored_files(mirror, "web_studio")["models/__init__.py"],
            ("100644", b"# web_studio models\n"),
        )

    def test_apply_moves_the_branch_past_a_refusing_reference_transaction_hook(self):
        mirror = self.make_mirror()
        hook = mirror / ".git" / "hooks" / "reference-transaction"
        hook.write_text("#!/bin/sh\necho 'reference-transaction refuses' >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        self.assertNotIn("reference-transaction refuses", result.stderr)
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "[DOC] README: update source bundle identity")

    def test_apply_makes_unsigned_commits_under_commit_gpgsign_with_no_key(self):
        mirror = self.make_mirror()
        git(mirror, "config", "commit.gpgSign", "true")
        git(mirror, "config", "gpg.program", "false")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stores_the_bundle(mirror)
        # The add, the update, the removal and the README identity, none of them signed.
        self.assertEqual(git(mirror, "log", "-4", "--format=%G?").splitlines(), ["N", "N", "N", "N"])

    def test_apply_updates_a_module_whose_only_change_is_the_owner_execute_bit(self):
        mirror = self.make_mirror()
        (mirror / "web_studio" / "models" / "__init__.py").write_text("# web_studio models\n", encoding="utf-8")
        git_commit(mirror, "web_studio as in the bundle")
        (self.download / "odoo" / "addons" / "web_studio" / "models" / "__init__.py").chmod(0o755)
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--report-json", str(report_path),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["import_plan"]["actions"]["update"], ["web_studio"])
        self.assertEqual(
            stored_files(mirror, "web_studio")["models/__init__.py"],
            ("100755", b"# web_studio models\n"),
        )

    def test_apply_commits_a_module_that_differs_from_the_mirror_only_in_line_endings(self):
        mirror = self.make_mirror()
        # The mirror already holds the bundle's web_studio, with LF line endings...
        (mirror / "web_studio" / "models" / "__init__.py").write_text("# web_studio models\n", encoding="utf-8")
        git_commit(mirror, "web_studio as in the bundle")
        # ...the bundle has the same line with CRLF, and the operator's Git turns CRLF into LF on add.
        (self.download / "odoo" / "addons" / "web_studio" / "models" / "__init__.py").write_bytes(
            b"# web_studio models\r\n"
        )
        git(mirror, "config", "core.autocrlf", "input")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--report-json", str(report_path),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        subjects = git(mirror, "log", "--reverse", "--format=%s").splitlines()
        self.assertEqual(len(subjects), 6)
        self.assertEqual(subjects[1], "web_studio as in the bundle")
        self.assertRegex(subjects[2], r"^\[ADD\] account_accountant: import from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertRegex(subjects[3], r"^\[IMP\] web_studio: update from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertRegex(subjects[4], r"^\[REM\] gone_module: remove from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertEqual(subjects[5], "[DOC] README: update source bundle identity")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertNotIn("nothing_to_commit", report["apply_result"])
        self.assertEqual(
            stored_files(mirror, "web_studio")["models/__init__.py"],
            ("100644", b"# web_studio models\r\n"),
        )
        self.assertNotIn("WARNING", result.stderr)

    def test_apply_stops_with_nothing_changed_when_git_cannot_write_the_blobs(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        env = self.git_env_with_fake('*" hash-object -w "*) echo "fatal: unable to write object" >&2; exit 128 ;;')
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped with nothing changed: `git hash-object` failed:\nfatal: unable to write object\n",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stops_with_nothing_changed_without_a_git_identity(self):
        mirror = self.make_mirror()
        git(mirror, "config", "user.useConfigOnly", "true")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        env = {name: value for name, value in GIT_ENV.items() if not name.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("--apply stopped with nothing changed: `git commit-tree` failed:\n", result.stderr)
        self.assertIn("Please tell me who you are.", result.stderr)
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stops_with_nothing_changed_when_the_commits_lack_a_bundle_file(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        real_git = shutil.which("git")
        # Each tree the import writes loses web_studio/__init__.py from its temporary index.
        env = self.git_env_with_fake(
            f'*" write-tree "*) {real_git} -C {mirror} update-index --force-remove -- web_studio/__init__.py ;;'
        )
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped with nothing changed: the commits it built do not hold the bundle's files of "
            "web_studio. This is a fault of the tool: please report it.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stops_with_nothing_changed_when_the_commits_change_a_path_outside_the_plan(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        real_git = shutil.which("git")
        # Each tree the import writes gains stray.txt in its temporary index.
        env = self.git_env_with_fake(
            f'*" write-tree "*) {real_git} -C {mirror} update-index --add --cacheinfo '
            f'"100644,$({real_git} -C {mirror} hash-object -w --stdin </dev/null),stray.txt" ;;'
        )
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped with nothing changed: the commits it built change paths outside the planned modules "
            "and README.md: stray.txt. This is a fault of the tool: please report it.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stops_with_nothing_changed_on_an_ignored_file_where_the_bundle_adds_a_module(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("account_accountant/\n", encoding="utf-8")
        git_commit(mirror, "Ignore a local folder")
        (mirror / "account_accountant" / "models").mkdir(parents=True)
        (mirror / "account_accountant" / "models" / "__init__.py").write_text(
            "# a local file Git ignores\n", encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        # Git's own dry run lets an ignored file be overwritten, as expendable.
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped with nothing changed: files Git does not track, which the mirror's ignore rules hide, "
            "lie where the import writes, and Git would overwrite them:\n"
            "  account_accountant/models/__init__.py\n"
            "Move them out of the mirror, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stops_with_nothing_changed_when_the_branch_moves_during_the_run(self):
        mirror = self.make_mirror()
        original = git(mirror, "rev-parse", "HEAD")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        real_git = shutil.which("git")
        # Someone commits to the branch just before the import moves it.
        env = self.git_env_with_fake(
            f'*" update-ref "*) {real_git} -C {mirror} commit --allow-empty -q -m "Moved meanwhile" ;;'
        )
        index_before = git(mirror, "ls-files", "--stage")
        files_before = mirror_state(mirror)["files"]

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("--apply stopped with nothing changed: Git did not move the branch:\n", result.stderr)
        self.assertIn("If the branch moved while the import ran, rerun to import over its new head.", result.stderr)
        self.assertEqual(git(mirror, "log", "-2", "--format=%s").splitlines(), ["Moved meanwhile", "Mirror"])
        self.assertEqual(git(mirror, "rev-parse", "HEAD^"), original)
        self.assertEqual(git(mirror, "ls-files", "--stage"), index_before)
        self.assertEqual(mirror_state(mirror)["files"], files_before)

    def test_apply_moves_the_branch_once_with_the_import_reason(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            git(mirror, "log", "-g", "--format=%gs", "HEAD").splitlines(),
            ["odoo-enterprise-import: Enterprise modules imported", "commit (initial): Mirror"],
        )

    def test_apply_changes_only_the_planned_modules_and_the_readme(self):
        mirror = self.make_mirror()
        original = git(mirror, "rev-parse", "HEAD")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        # Without --no-renames, Git pairs gone_module/__init__.py with the added module's identical file.
        self.assertEqual(
            git(mirror, "diff", "--no-renames", "--name-only", original, "HEAD").splitlines(),
            [
                "README.md",
                "account_accountant/__init__.py",
                "account_accountant/__manifest__.py",
                "account_accountant/models/__init__.py",
                "gone_module/__init__.py",
                "gone_module/__manifest__.py",
                "gone_module/models/__init__.py",
                "web_studio/models/__init__.py",
            ],
        )

    def test_apply_names_a_command_that_finishes_a_worktree_update_stopped_partway(self):
        mirror = self.make_mirror("private mirror")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        arguments = (
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        # Git writes account_accountant, then cannot replace a file of web_studio/models.
        (mirror / "web_studio" / "models").chmod(0o555)

        result = self.run_tool(*arguments)
        (mirror / "web_studio" / "models").chmod(0o755)
        rerun = self.run_tool(*arguments)
        # Git had written this file; the operator edits it before finishing the import.
        edited = mirror / "account_accountant" / "__init__.py"
        self.assertEqual(edited.read_text(encoding="utf-8"), "from . import models\n")
        edited.write_text("# edited since\n", encoding="utf-8")
        finish = subprocess.run(
            ["sh", "-c", f"git -C '{mirror}' stash push --include-untracked"],
            check=False,
            capture_output=True,
            text=True,
            env=GIT_ENV,
        )
        last = self.run_tool(*arguments)

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            f"Once that is solved, run `git -C '{mirror}' stash push --include-untracked` to finish; "
            "whatever differs stays in a stash.",
            result.stderr,
        )
        self.assertEqual(rerun.returncode, 1)
        self.assertIn(
            "If the last import stopped before it updated the worktree, "
            f"`git -C '{mirror}' stash push --include-untracked` finishes it.",
            rerun.stderr,
        )
        self.assertEqual(finish.returncode, 0, finish.stderr)
        self.assertEqual(
            (mirror / "web_studio" / "models" / "__init__.py").read_text(encoding="utf-8"), "# web_studio models\n"
        )
        self.assertEqual(edited.read_text(encoding="utf-8"), "from . import models\n")
        self.assertEqual(git(mirror, "status", "--porcelain"), "")
        # The stash keeps the edit, among the files its index did not hold.
        self.assertEqual(git(mirror, "show", "stash@{0}^3:account_accountant/__init__.py"), "# edited since")
        self.assertEqual(last.returncode, 0, last.stderr)

    def test_apply_names_a_command_that_finishes_the_first_import_stopped_partway(self):
        mirror = self.tmp / "mirror"
        # Git cannot write in web_studio, an empty folder of the empty mirror.
        (mirror / "web_studio").mkdir(parents=True)
        (mirror / "web_studio").chmod(0o555)
        git(mirror, "init", "-q", "-b", "main")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
        )
        (mirror / "web_studio").chmod(0o755)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"run `git -C {mirror} stash push --include-untracked` to finish", result.stderr)
        git(mirror, "stash", "push", "--include-untracked")
        self.assertEqual(git(mirror, "status", "--porcelain"), "")
        self.assertTrue((mirror / "web_studio" / "models" / "__init__.py").is_file())
        self.assertTrue((mirror / "account_accountant" / "models" / "__init__.py").is_file())

    def test_apply_completes_when_interrupted_once_the_branch_moved(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        # While Git updates the worktree, Ctrl-C, `kill` and a closed terminal reach both the tool and Git.
        env = self.git_env_with_fake(
            '*" read-tree -m -u -n "*) ;; '
            '*" read-tree -m -u "*) for name in INT TERM HUP; do kill -$name $PPID $$; done ;;'
        )

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "[DOC] README: update source bundle identity")
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_apply_stops_with_nothing_changed_when_interrupted_before_the_branch_moves(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)
        # Ctrl-C reaches the tool while Git runs its dry run of the worktree update, before the branch moves.
        env = self.git_env_with_fake('*" read-tree -m -u -n "*) kill -INT $PPID; sleep 1 ;;')

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, -signal.SIGINT)
        self.assertEqual(mirror_state(mirror), before)

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_apply_names_a_removed_file_git_could_not_delete_and_the_command_that_finishes(self):
        mirror = self.make_mirror("private mirror")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        # Git cannot delete the file of gone_module/models, a module the import removes, and only warns.
        (mirror / "gone_module" / "models").chmod(0o555)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        (mirror / "gone_module" / "models").chmod(0o755)
        finish = subprocess.run(
            ["sh", "-c", f"git -C '{mirror}' stash push --include-untracked"],
            check=False,
            capture_output=True,
            text=True,
            env=GIT_ENV,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "The branch holds the import, but the worktree does not hold these paths as the import does, since Git "
            "could not delete or write them (its own words are above):\n"
            "  gone_module/models/__init__.py\n"
            f"Once Git can, run `git -C '{mirror}' stash push --include-untracked` to finish; "
            "whatever differs stays in a stash.",
            result.stderr,
        )
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "[DOC] README: update source bundle identity")
        self.assertEqual(finish.returncode, 0, finish.stderr)
        self.assertFalse((mirror / "gone_module" / "models" / "__init__.py").exists())
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_apply_names_a_file_an_update_drops_that_git_could_not_delete(self):
        mirror = self.make_mirror()
        # A folder of web_studio that the bundle no longer has, where Git writes nothing else.
        (mirror / "web_studio" / "legacy").mkdir()
        (mirror / "web_studio" / "legacy" / "old_model.py").write_text("# old\n", encoding="utf-8")
        git_commit(mirror, "An old folder of web_studio")
        (mirror / "web_studio" / "legacy").chmod(0o555)
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        (mirror / "web_studio" / "legacy").chmod(0o755)

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "(its own words are above):\n  web_studio/legacy/old_model.py\nOnce Git can, run ", result.stderr
        )

    def test_apply_names_every_path_the_worktree_holds_unlike_the_import_after_git_exits_well(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        elsewhere = self.tmp / "elsewhere"
        # Git updates the worktree and exits 0; then an added file is gone, an updated file is a link, and an added
        # folder is a link to where its files went, so its file is there only through the link.
        env = self.git_env_with_fake(
            '*" read-tree -m -u -n "*) ;; '
            f'*" read-tree -m -u "*) {shutil.which("git")} "$@" || exit $?; '
            f"rm '{mirror}/account_accountant/__init__.py'; "
            f"rm '{mirror}/web_studio/models/__init__.py'; "
            f"ln -s ../__init__.py '{mirror}/web_studio/models/__init__.py'; "
            f"mv '{mirror}/account_accountant/models' '{elsewhere}'; "
            f"ln -s '{elsewhere}' '{mirror}/account_accountant/models'; "
            "exit 0 ;;"
        )

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "(its own words are above):\n"
            "  account_accountant/__init__.py\n"
            "  account_accountant/models/__init__.py\n"
            "  web_studio/models/__init__.py\n"
            "Once Git can, run ",
            result.stderr,
        )

    def test_apply_names_no_readme_it_did_not_write_in_the_closing_warning(self):
        mirror = self.make_mirror()
        # The mirror's own clean filter converts README.md, which an import from a folder does not write.
        (mirror / ".gitattributes").write_text("README.md filter=capitals\n", encoding="utf-8")
        git_commit(mirror, "A filter on the README")
        # As in a checkout made long ago: git status trusts the README's timestamp and runs no filter on it.
        os.utime(mirror / "README.md", (1577836800, 1577836800))  # 2020-01-01
        git(mirror, "update-index", "--refresh")
        git(mirror, "config", "filter.capitals.clean", "tr a-z A-Z")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(git(mirror, "log", "-1", "--format=%s"), r"^\[REM\] gone_module: remove from Odoo Enterprise ")
        self.assertNotIn("WARNING", result.stderr)

    def test_apply_leaves_the_mirror_index_split_as_the_operator_set_it(self):
        mirror = self.make_mirror()
        git(mirror, "config", "core.splitIndex", "true")
        git(mirror, "update-index", "--split-index")
        self.assertTrue(index_is_split(mirror))
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "[DOC] README: update source bundle identity")
        self.assertTrue(index_is_split(mirror))

    def test_apply_keeps_the_git_settings_the_operators_environment_gives(self):
        mirror = self.make_mirror()
        # The mirror's attributes apply a filter to web_studio's files; the operator's environment gives its command.
        (mirror / ".gitattributes").write_text("web_studio/** filter=capitals\n", encoding="utf-8")
        git_commit(mirror, "A filter on web_studio")
        # As in a checkout made long ago: git status trusts the timestamps and runs no filter on them.
        for item in (mirror / "web_studio").rglob("*.py"):
            os.utime(item, (1577836800, 1577836800))  # 2020-01-01
        git(mirror, "update-index", "--refresh")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env={
                **GIT_ENV,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "filter.capitals.clean",
                "GIT_CONFIG_VALUE_0": "tr a-z A-Z",
            },
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        # The closing check, in an index of its own, reads web_studio's files through the operator's filter.
        self.assertIn(
            "Git reads them as modified when it compares their content: web_studio/__init__.py, "
            "web_studio/__manifest__.py, web_studio/models/__init__.py.",
            result.stderr,
        )

    def test_dry_run_names_every_link_in_an_enterprise_module_of_the_bundle(self):
        models = self.download / "odoo" / "addons" / "web_studio" / "models"
        (models / "alias.py").symlink_to("__init__.py")
        (models / "gone.py").symlink_to("missing.py")
        (models / "loop.py").symlink_to("loop.py")
        (self.download / "odoo" / "addons" / "web_studio" / "views").symlink_to("models")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        # Every link in one stop: the operator sees them all before a single rerun.
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "The import stops on links in the bundle's Enterprise modules: Git would store each one as a link, "
            "not as its content, and a link can point anywhere. Odoo's bundles hold none, so check where this "
            "one comes from:\n"
            "  odoo/addons/web_studio/models/alias.py\n"
            "  odoo/addons/web_studio/models/gone.py\n"
            "  odoo/addons/web_studio/models/loop.py\n"
            "  odoo/addons/web_studio/views\n",
            result.stderr,
        )
        self.assertNotIn("Traceback", result.stderr)

    def test_apply_stops_before_writing_anything_on_a_link_in_an_enterprise_module_of_the_download(self):
        mirror = self.make_mirror()
        # A TAR bundle never gets here: its extraction refuses every link member.
        (self.download / "odoo" / "addons" / "web_studio" / "models" / "alias.py").symlink_to("__init__.py")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)
        objects = object_count(mirror)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "one comes from:\n  odoo/addons/web_studio/models/alias.py\n",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)
        self.assertEqual(object_count(mirror), objects)

    def test_apply_stops_before_writing_anything_on_every_submodule_in_the_way(self):
        mirror = self.make_mirror()
        head = git(mirror, "rev-parse", "HEAD")
        # One lies inside a planned module, the other where a module may be; neither is checked out.
        git(mirror, "update-index", "--add", "--cacheinfo", f"160000,{head},web_studio/vendor")
        git(mirror, "update-index", "--add", "--cacheinfo", f"160000,{head},odoo/addons/extra")
        (mirror / "web_studio" / "vendor").mkdir()
        (mirror / "odoo" / "addons" / "extra").mkdir(parents=True)
        git(mirror, "commit", "-q", "-m", "Two submodules")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)
        objects = object_count(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped before writing anything: Git holds a submodule or a link where the import replaces "
            "or reads modules, and it can neither replace a submodule nor read modules through a link:\n"
            "  odoo/addons/extra\n  web_studio/vendor\nReplace each with a plain folder or remove it, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)
        self.assertEqual(object_count(mirror), objects)

    def test_apply_stops_before_writing_anything_on_a_submodule_where_the_bundle_adds_a_module(self):
        mirror = self.make_mirror()
        head = git(mirror, "rev-parse", "HEAD")
        git(mirror, "update-index", "--add", "--cacheinfo", f"160000,{head},account_accountant")
        (mirror / "account_accountant").mkdir()
        git(mirror, "commit", "-q", "-m", "A submodule where the bundle adds a module")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)
        objects = object_count(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "through a link:\n  account_accountant\nReplace each with a plain folder or remove it, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)
        self.assertEqual(object_count(mirror), objects)

    def test_apply_stops_before_writing_anything_on_a_submodule_at_an_addon_root(self):
        mirror = self.make_mirror()
        head = git(mirror, "rev-parse", "HEAD")
        git(mirror, "update-index", "--add", "--cacheinfo", f"160000,{head},addons")
        (mirror / "addons").mkdir()
        git(mirror, "commit", "-q", "-m", "Modules in a submodule")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)
        objects = object_count(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "through a link:\n  addons\nReplace each with a plain folder or remove it, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)
        self.assertEqual(object_count(mirror), objects)

    def test_dry_run_compares_the_bundle_with_head_not_with_the_worktree(self):
        mirror = self.make_mirror()
        (mirror / "web_studio" / "models" / "__init__.py").write_text("# web_studio models\n", encoding="utf-8")
        git_commit(mirror, "web_studio as in the bundle")
        (mirror / "web_studio" / "__init__.py").write_text("# a staged edit\n", encoding="utf-8")
        git(mirror, "add", "web_studio/__init__.py")
        (mirror / "web_studio" / "models" / "__init__.py").write_text(
            "# a local edit, not committed\n", encoding="utf-8"
        )
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"
        objects = object_count(mirror)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        # The dry run hashes the bundle's files without storing them.
        self.assertEqual(object_count(mirror), objects)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["import_plan"]["actions"]["unchanged"], ["web_studio"])
        detail = report["import_plan"]["action_details"]["web_studio"]
        self.assertEqual(
            sorted(detail),
            [
                "action",
                "classification",
                "current_digest",
                "current_license",
                "current_relative_path",
                "download_digest",
                "download_license",
                "download_relative_path",
            ],
        )
        self.assertEqual(detail["current_digest"], detail["download_digest"])
        self.assertEqual(detail["current_license"], "OEEL-1")
        self.assertEqual(detail["current_relative_path"], "web_studio")

    def test_dry_run_stops_on_a_current_src_outside_git(self):
        plain = self.tmp / "plain"
        write_module(plain / "web_studio", manifest_license="OEEL-1")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(plain),
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            f"--current-src must be inside a Git worktree, since the plan reads what its HEAD stores: {plain}\n"
            "`git rev-parse` failed:\n"
            "fatal: ",
            result.stderr,
        )

    def test_apply_imports_into_an_empty_mirror(self):
        mirror = self.tmp / "mirror"
        mirror.mkdir()
        git(mirror, "init", "-q", "-b", "main")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        subjects = git(mirror, "log", "--reverse", "--format=%s").splitlines()
        self.assertEqual(len(subjects), 3)
        self.assertRegex(subjects[0], r"^\[ADD\] account_accountant: import from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertRegex(subjects[1], r"^\[ADD\] web_studio: import from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertEqual(subjects[2], "[DOC] README: update source bundle identity")
        self.assertEqual(
            sorted(path.name for path in mirror.iterdir()),
            [".git", "README.md", "account_accountant", "web_studio"],
        )
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_apply_imports_into_a_mirror_below_its_repository_top_level(self):
        repo = self.tmp / "repo"
        mirror = repo / "enterprise"
        write_module(mirror / "web_studio", manifest_license="OEEL-1")
        (mirror / "README.md").write_text("# Odoo Enterprise Source\n", encoding="utf-8")
        git(repo, "init", "-q", "-b", "main")
        original = git_commit(repo, "Mirror below the top level")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            git(repo, "diff", "--no-renames", "--name-only", original, "HEAD").splitlines(),
            [
                "enterprise/README.md",
                "enterprise/account_accountant/__init__.py",
                "enterprise/account_accountant/__manifest__.py",
                "enterprise/account_accountant/models/__init__.py",
            ],
        )
        self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_apply_with_the_recorded_bundle_commits_only_the_modules_whose_stored_bytes_differ(self):
        (self.download / "odoo" / "addons" / "web_studio" / "models" / "__init__.py").write_bytes(
            b"# web_studio models\r\n"
        )
        (self.download / "odoo" / "addons" / "account_accountant" / "models" / "__init__.py").write_bytes(
            b"# account_accountant models\r\n"
        )
        # The mirror stores sale_subscription as the bundle has it, its CRLF line endings included.
        write_module(self.download / "odoo" / "addons" / "sale_subscription", manifest_license="OEEL-1")
        (self.download / "odoo" / "addons" / "sale_subscription" / "models" / "__init__.py").write_bytes(
            b"# sale_subscription models\r\n"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        mirror = self.tmp / "mirror"
        mirror.mkdir()
        git(mirror, "init", "-q", "-b", "main")
        first = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        # An older import stored those two files with the line endings the operator's Git converted.
        (mirror / "web_studio" / "models" / "__init__.py").write_bytes(b"# web_studio models\n")
        (mirror / "account_accountant" / "models" / "__init__.py").write_bytes(b"# account_accountant models\n")
        converted = git_commit(mirror, "Converted by an older import")
        git(mirror, "config", "core.autocrlf", "input")

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        subjects = git(mirror, "log", "--reverse", "--format=%s", f"{converted}..HEAD").splitlines()
        self.assertEqual(len(subjects), 2)
        self.assertRegex(subjects[0], r"^\[IMP\] account_accountant: update from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertRegex(subjects[1], r"^\[IMP\] web_studio: update from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertEqual(
            git(mirror, "diff", "--no-renames", "--name-only", converted, "HEAD").splitlines(),
            ["account_accountant/models/__init__.py", "web_studio/models/__init__.py"],
        )
        self.assertEqual(
            stored_files(mirror, "web_studio")["models/__init__.py"],
            ("100644", b"# web_studio models\r\n"),
        )

    def test_apply_leaves_an_ignored_leftover_in_a_module_under_addons_alone(self):
        mirror = self.tmp / "private mirror"
        write_module(mirror / "addons" / "web_studio", manifest_license="OEEL-1")
        (mirror / ".gitignore").write_text("*.orig\n", encoding="utf-8")
        (mirror / "README.md").write_text("# Odoo Enterprise Source\n", encoding="utf-8")
        git(mirror, "init", "-q", "-b", "main")
        git_commit(mirror, "Mirror")
        (mirror / "addons" / "web_studio" / "models" / "my notes.orig").write_text("# leftover\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        # HEAD holds the bundle's web_studio, so the plan leaves it as it is, leftover included.
        self.assertEqual(result.returncode, 0, result.stderr)
        subjects = git(mirror, "log", "--reverse", "--format=%s").splitlines()
        self.assertEqual(len(subjects), 3)
        self.assertRegex(subjects[1], r"^\[ADD\] account_accountant: import from Odoo Enterprise \d{4}-\d{2}-\d{2}$")
        self.assertEqual(subjects[2], "[DOC] README: update source bundle identity")
        self.assertEqual(
            (mirror / "addons" / "web_studio" / "models" / "my notes.orig").read_text(encoding="utf-8"),
            "# leftover\n",
        )

    def test_apply_stops_with_nothing_changed_on_an_ignored_file_where_an_update_adds_one(self):
        mirror = self.make_mirror()
        # HEAD holds account_accountant without the translation template its ignore rules kept out.
        write_module(mirror / "account_accountant", manifest_license="OEEL-1")
        (mirror / ".gitignore").write_text("*.orig\n*.pot\n", encoding="utf-8")
        git_commit(mirror, "account_accountant without its template; ignore leftovers and templates")
        (mirror / "account_accountant" / "i18n").mkdir()
        (mirror / "account_accountant" / "i18n" / "account_accountant.pot").write_text(
            "# a local template\n", encoding="utf-8"
        )
        (self.download / "odoo" / "addons" / "account_accountant" / "i18n").mkdir()
        (self.download / "odoo" / "addons" / "account_accountant" / "i18n" / "account_accountant.pot").write_text(
            'msgid ""\n', encoding="utf-8"
        )
        # A leftover where the import writes nothing stays out of the stop.
        (mirror / "web_studio" / "models" / "__init__.py.orig").write_text("# leftover\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        arguments = (
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        before = mirror_state(mirror)

        result = self.run_tool(*arguments)

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "lie where the import writes, and Git would overwrite them:\n"
            "  account_accountant/i18n/account_accountant.pot\n"
            "Move them out of the mirror, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

        (mirror / "account_accountant" / "i18n" / "account_accountant.pot").unlink()
        rerun = self.run_tool(*arguments)

        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertEqual(
            stored_files(mirror, "account_accountant")["i18n/account_accountant.pot"],
            ("100644", b'msgid ""\n'),
        )

    def test_apply_updates_a_module_where_head_holds_links_and_bytecode_the_plan_does_not_read(self):
        mirror = self.make_mirror("private mirror")
        accountant = mirror / "account_accountant"
        write_module(accountant, manifest_license="OEEL-1")
        (accountant / "models" / "base.py").write_text("# account_accountant models\n", encoding="utf-8")
        # HEAD stores a link to a file with the bundle's bytes, a link to a folder, and bytecode.
        (accountant / "models" / "__init__.py").unlink()
        (accountant / "models" / "__init__.py").symlink_to("base.py")
        (accountant / "static").mkdir()
        (accountant / "static" / "js lib").symlink_to("../models")
        (accountant / "models" / "__pycache__").mkdir()
        (accountant / "models" / "__pycache__" / "base model.cpython-313.pyc").write_bytes(b"bytecode\n")
        git(mirror, "add", "--force", "--", "account_accountant")
        git_commit(mirror, "account_accountant with two links and bytecode")
        (self.download / "odoo" / "addons" / "account_accountant" / "models" / "base.py").write_text(
            "# account_accountant models\n", encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--report-json", str(report_path),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["import_plan"]["actions"]["update"], ["account_accountant", "web_studio"])
        self.assertEqual(
            stored_files(mirror, "account_accountant"),
            {
                "__init__.py": ("100644", b"from . import models\n"),
                "__manifest__.py": ("100644", b'{"name": "account_accountant", "license": "OEEL-1"}\n'),
                "models/__init__.py": ("100644", b"# account_accountant models\n"),
                "models/base.py": ("100644", b"# account_accountant models\n"),
            },
        )
        self.assertFalse((accountant / "static" / "js lib").is_symlink())
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_dry_run_stops_when_git_cannot_read_the_mirrors_head(self):
        mirror = self.make_mirror()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        env = self.git_env_with_fake('*" rev-parse -q --verify HEAD^{commit} "*) echo "fatal: bad object" >&2; exit 128 ;;')

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "The plan could not read what the mirror's HEAD stores: `git rev-parse` failed:\nfatal: bad object\n",
            result.stderr,
        )

    def test_dry_run_stops_when_git_gives_no_object_for_what_head_stores(self):
        mirror = self.make_mirror()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        env = self.git_env_with_fake('*" cat-file --batch "*) echo "0123 missing"; exit 0 ;;')

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "The plan could not read what the mirror's HEAD stores: `git cat-file` gave no object ",
            result.stderr,
        )

    def test_dry_run_reads_no_module_in_a_manifest_at_the_mirrors_top_level(self):
        mirror = self.make_mirror()
        (mirror / "__manifest__.py").write_text('{"name": "stray"}\n', encoding="utf-8")
        git_commit(mirror, "A stray manifest at the top level")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["counts"]["current_modules"], 2)
        self.assertEqual(report["import_plan"]["actions"]["remove"], ["gone_module"])

    def test_dry_run_reads_no_module_in_a_manifest_nested_in_a_module(self):
        mirror = self.make_mirror()
        (mirror / "web_studio" / "tests" / "fixture").mkdir(parents=True)
        (mirror / "web_studio" / "tests" / "fixture" / "__manifest__.py").write_text(
            '{"name": "fixture"}\n', encoding="utf-8"
        )
        git_commit(mirror, "A test fixture module inside web_studio")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["counts"]["current_modules"], 2)
        self.assertEqual(report["import_plan"]["actions"]["remove"], ["gone_module"])

    def test_dry_run_stops_on_two_modules_of_one_name_in_the_mirror(self):
        mirror = self.make_mirror()
        write_module(mirror / "addons" / "web_studio", manifest_license="OEEL-1")
        git_commit(mirror, "web_studio twice")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            f"Duplicate module names found in {mirror}:\n  web_studio: {mirror}/addons/web_studio, {mirror}/web_studio\n",
            result.stderr,
        )

    def test_dry_run_reads_a_module_that_holds_a_submodule(self):
        mirror = self.make_mirror()
        # The submodule's commit is not in the mirror, as with any submodule never fetched.
        git(mirror, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},web_studio/vendor")
        (mirror / "web_studio" / "vendor").mkdir()
        git(mirror, "commit", "-q", "-m", "A submodule whose commit the mirror lacks")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["import_plan"]["actions"]["update"], ["web_studio"])

    def test_apply_stores_a_file_whose_name_holds_a_newline_and_quotes(self):
        mirror = self.make_mirror()
        (self.download / "odoo" / "addons" / "web_studio" / "static").mkdir()
        (self.download / "odoo" / "addons" / "web_studio" / "static" / 'odd "name"\nhere.txt').write_text(
            "odd\n", encoding="utf-8"
        )
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            stored_files(mirror, "web_studio")['static/odd "name"\nhere.txt'],
            ("100644", b"odd\n"),
        )

    def test_apply_stops_before_writing_anything_on_a_readme_that_is_a_submodule(self):
        mirror = self.make_mirror()
        head = git(mirror, "rev-parse", "HEAD")
        git(mirror, "rm", "-q", "--cached", "README.md")
        (mirror / "README.md").unlink()
        git(mirror, "update-index", "--add", "--cacheinfo", f"160000,{head},README.md")
        (mirror / "README.md").mkdir()
        git(mirror, "commit", "-q", "-m", "The README is a submodule")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)
        objects = object_count(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped before writing anything: README.md is a submodule in Git, and the import records "
            "the source bundle's identity in it as a plain file; make it one, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)
        self.assertEqual(object_count(mirror), objects)

    def test_apply_with_nothing_to_import_leaves_the_branch_and_its_reflog_alone(self):
        mirror = self.tmp / "mirror"
        mirror.mkdir()
        git(mirror, "init", "-q", "-b", "main")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        arguments = (
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        first = self.run_tool(*arguments)
        self.assertEqual(first.returncode, 0, first.stderr)
        head = git(mirror, "rev-parse", "HEAD")

        result = self.run_tool(*arguments)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "rev-parse", "HEAD"), head)
        self.assertEqual(
            git(mirror, "log", "-g", "--format=%gs", "HEAD").splitlines(),
            ["odoo-enterprise-import: Enterprise modules imported"],
        )

    def test_apply_stops_with_nothing_changed_when_the_download_changes_after_the_plan(self):
        mirror = self.make_mirror()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        changed = self.download / "odoo" / "addons" / "web_studio" / "models" / "__init__.py"
        # The file changes between the plan's hashing and the import's.
        env = self.git_env_with_fake(f'*" hash-object -w "*) echo "# changed meanwhile" >> "{changed}" ;;')
        before = mirror_state(mirror)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "--apply stopped with nothing changed: the bundle's files of web_studio changed since the plan read "
            "them; rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_dry_run_reads_a_link_in_a_community_module_of_the_download(self):
        (self.download / "odoo" / "addons" / "sale" / "models" / "alias.py").symlink_to("__init__.py")
        (self.community / "addons" / "sale" / "models" / "alias.py").symlink_to("__init__.py")
        community_head = git_commit(self.community, "A link in sale")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        # Only the Enterprise modules are stored in the mirror; sale's link stays the Community's business.
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("The import stops on links", result.stderr)

    def test_extract_copies_an_enterprise_module_that_holds_a_link_as_before(self):
        (self.download / "odoo" / "addons" / "web_studio" / "models" / "alias.py").symlink_to("__init__.py")

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--extract-to", str(self.extract_to),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.extracted_names(), ["account_accountant", "web_studio"])

    def test_dry_run_names_an_enterprise_module_that_is_a_link(self):
        outside = self.tmp / "studio"
        shutil.move(str(self.download / "odoo" / "addons" / "web_studio"), str(outside))
        (self.download / "odoo" / "addons" / "web_studio").symlink_to(outside)
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("one comes from:\n  odoo/addons/web_studio\n", result.stderr)

    def test_apply_stops_with_nothing_changed_on_an_ignored_folder_where_the_bundle_adds_a_file(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("account_accountant/\n", encoding="utf-8")
        git_commit(mirror, "Ignore a local folder")
        (mirror / "account_accountant" / "__init__.py").mkdir(parents=True)
        (mirror / "account_accountant" / "__init__.py" / "local.txt").write_text("local\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "Git would overwrite them:\n  account_accountant/__init__.py/local.txt\n"
            "Move them out of the mirror, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stops_with_nothing_changed_on_an_ignored_link_where_the_bundle_adds_a_module(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("account_accountant\n", encoding="utf-8")
        git_commit(mirror, "Ignore a local link")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (mirror / "account_accountant").symlink_to(elsewhere)
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "Git would overwrite them:\n  account_accountant\nMove them out of the mirror, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_apply_replaces_a_tracked_folder_with_the_bundles_file(self):
        mirror = self.make_mirror()
        (mirror / "web_studio" / "data").mkdir()
        (mirror / "web_studio" / "data" / "rates.csv").write_text("rates\n", encoding="utf-8")
        git_commit(mirror, "web_studio has a data folder")
        # The bundle's web_studio has a file where the mirror has the folder.
        (self.download / "odoo" / "addons" / "web_studio" / "data").write_text("data\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stored_files(mirror, "web_studio")["data"], ("100644", b"data\n"))
        self.assertEqual((mirror / "web_studio" / "data").read_text(encoding="utf-8"), "data\n")
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_apply_stops_with_nothing_changed_on_an_ignored_file_in_a_folder_the_bundle_turns_into_a_file(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("*.log\n", encoding="utf-8")
        (mirror / "web_studio" / "data").mkdir()
        (mirror / "web_studio" / "data" / "rates.csv").write_text("rates\n", encoding="utf-8")
        git_commit(mirror, "web_studio has a data folder")
        (mirror / "web_studio" / "data" / "local.log").write_text("local\n", encoding="utf-8")
        (self.download / "odoo" / "addons" / "web_studio" / "data").write_text("data\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "Git would overwrite them:\n  web_studio/data/local.log\nMove them out of the mirror, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stops_with_nothing_changed_on_an_ignored_clone_where_the_bundle_adds_a_module(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("account_accountant/\n", encoding="utf-8")
        git_commit(mirror, "Ignore a local clone")
        write_module(mirror / "account_accountant", manifest_license="OEEL-1")
        git(mirror / "account_accountant", "init", "-q", "-b", "main")
        git_commit(mirror / "account_accountant", "A clone of its own")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "Git would overwrite them:\n  account_accountant/\nMove them out of the mirror, then rerun.",
            result.stderr,
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_replaces_a_tracked_link_with_the_module_the_bundle_adds(self):
        mirror = self.make_mirror()
        write_module(mirror / "local" / "account_accountant", manifest_license="OEEL-1")
        (mirror / "account_accountant").symlink_to("local/account_accountant", target_is_directory=True)
        git_commit(mirror, "account_accountant links a local copy")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            sorted(stored_files(mirror, "account_accountant")), ["__init__.py", "__manifest__.py", "models/__init__.py"]
        )
        self.assertFalse((mirror / "account_accountant").is_symlink())
        self.assertEqual(len(stored_files(mirror, "local/account_accountant")), 3)
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_apply_leaves_a_sparse_checkout_sparse(self):
        mirror = self.make_mirror()
        git(mirror, "sparse-checkout", "set", "--cone", "web_studio")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("WARNING", result.stderr)
        # The module the bundle adds is stored, and stays out of the worktree.
        self.assertEqual(
            [line for line in git(mirror, "ls-files", "-t").splitlines() if "account_accountant/" in line],
            [
                "S account_accountant/__init__.py",
                "S account_accountant/__manifest__.py",
                "S account_accountant/models/__init__.py",
            ],
        )
        self.assertEqual(git(mirror, "status", "--porcelain"), "")

    def test_apply_gives_a_line_that_stops_every_conversion_it_names(self):
        mirror = self.make_mirror()
        git(mirror, "config", "filter.marker.clean", "sed s/converted-by-the-filter/CONVERTED/")
        git(mirror, "config", "filter.capitals.smudge", "tr a-z A-Z")
        git(mirror, "config", "filter.capitals.clean", "cat")
        attributes = mirror / ".git" / "info" / "attributes"
        attributes.write_text(
            "capitals.py filter=capitals\n"
            "ending.py text eol=lf\n"
            "ident.py ident\n"
            "marker.py filter=marker\n"
            "wide.py working-tree-encoding=UTF-16LE\n",
            encoding="utf-8",
        )
        web_studio = self.download / "odoo" / "addons" / "web_studio"
        (web_studio / "capitals.py").write_bytes(b"# capitals\n")
        (web_studio / "ending.py").write_bytes(b"# ending\r\n")
        (web_studio / "ident.py").write_bytes(b"# $Id: ident.py 1 $\n")
        (web_studio / "marker.py").write_bytes(b"# converted-by-the-filter\n")
        (web_studio / "wide.py").write_bytes(b"\xf3\x00\n\x00")  # an accented letter in UTF-16
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        for name in ("capitals.py", "ending.py", "ident.py", "marker.py", "wide.py"):
            os.utime(mirror / "web_studio" / name)  # Git compares their content again
        converted = git(mirror, "diff", "--name-only")
        with attributes.open("a", encoding="utf-8") as lines:
            lines.write('"/**" -text -filter -ident -working-tree-encoding\n')
        git(mirror, "stash", "push", "--include-untracked")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "when it compares their content: web_studio/capitals.py, web_studio/ending.py, web_studio/ident.py, "
            "web_studio/marker.py, web_studio/wide.py. An import",
            result.stderr,
        )
        self.assertIn(
            f'add the line `"/**" -text -filter -ident -working-tree-encoding` at the end of {attributes}, then run '
            f"`git -C {mirror} stash push --include-untracked` to write them as stored.",
            result.stderr,
        )
        self.assertEqual(
            converted.splitlines(),
            [
                "web_studio/capitals.py",
                "web_studio/ending.py",
                "web_studio/ident.py",
                "web_studio/marker.py",
                "web_studio/wide.py",
            ],
        )
        self.assertEqual(git(mirror, "diff", "--name-only"), "")
        self.assertEqual((mirror / "web_studio" / "capitals.py").read_bytes(), b"# capitals\n")

    def test_apply_gives_a_line_for_the_mirror_alone_below_its_repository_top_level(self):
        repo = self.tmp / "repo "
        mirror = repo / "private [18.0]"
        write_module(mirror / "web_studio", manifest_license="OEEL-1")
        (mirror / "README.md").write_text("# Odoo Enterprise Source\n", encoding="utf-8")
        (repo / ".gitattributes").write_text("* text eol=lf\n", encoding="utf-8")
        git(repo, "init", "-q", "-b", "main")
        git_commit(repo, "Mirror below the top level")
        (self.download / "odoo" / "addons" / "web_studio" / "ending.py").write_bytes(b"# ending\r\n")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        with (repo / ".git" / "info" / "attributes").open("a", encoding="utf-8") as lines:
            lines.write('"/private [[]18.0]/**" -text -filter -ident -working-tree-encoding\n')
        os.utime(mirror / "web_studio" / "ending.py")  # Git compares its content again
        (repo / "notes.txt").write_bytes(b"notes\r\n")
        git(repo, "add", "notes.txt")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("when it compares their content: web_studio/ending.py. An import", result.stderr)
        self.assertIn(
            'add the line `"/private [[]18.0]/**" -text -filter -ident -working-tree-encoding` at the end of '
            f"{repo}/.git/info/attributes, then",
            result.stderr,
        )
        self.assertEqual(git(repo, "diff", "--name-only"), "")
        # Outside the mirror, the repository's own attribute still stores LF line endings.
        self.assertEqual(git(repo, "ls-files", "--eol", "notes.txt").split(), ["i/lf", "w/crlf", "attr/text", "eol=lf", "notes.txt"])

    def test_apply_names_a_readme_the_mirrors_filter_converts(self):
        mirror = self.make_mirror()
        (mirror / "README.md").write_text("# ODOO ENTERPRISE SOURCE\n", encoding="utf-8")
        git_commit(mirror, "The title in capitals")
        git(mirror, "config", "filter.capitals.clean", "tr a-z A-Z")
        (mirror / ".git" / "info" / "attributes").write_text("README.md filter=capitals\n", encoding="utf-8")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("when it compares their content: README.md. ", result.stderr)

    def test_apply_runs_no_hook_on_index_writes(self):
        mirror = self.make_mirror()
        ran = self.tmp / "post-index-change-ran"
        hook = mirror / ".git" / "hooks" / "post-index-change"
        hook.write_text(f"#!/bin/sh\ntouch '{ran}'\n", encoding="utf-8")
        hook.chmod(0o755)
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(ran.exists())

    def test_apply_asks_no_file_system_monitor(self):
        mirror = self.make_mirror()
        asked = self.tmp / "fsmonitor-asked"
        monitor = self.tmp / "fsmonitor"
        monitor.write_text(f"#!/bin/sh\ntouch '{asked}'\nexit 1\n", encoding="utf-8")
        monitor.chmod(0o755)
        git(mirror, "config", "core.fsmonitor", str(monitor))
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(asked.exists())

    def test_apply_imports_over_files_whose_timestamps_changed(self):
        mirror = self.make_mirror()
        for name in ("README.md", "web_studio/__init__.py", "web_studio/models/__init__.py", "gone_module/__init__.py"):
            os.utime(mirror / name, (1577836800, 1577836800))  # 2020-01-01
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        # Under GIT_OPTIONAL_LOCKS=0, git status leaves the timestamps the index holds as they were.
        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env={**GIT_ENV, "GIT_OPTIONAL_LOCKS": "0"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "[DOC] README: update source bundle identity")

    def test_apply_leaves_no_shared_index_behind_when_it_stops(self):
        mirror = self.make_mirror()
        (mirror / ".gitignore").write_text("account_accountant/\n", encoding="utf-8")
        git_commit(mirror, "Ignore a local folder")
        (mirror / "account_accountant").mkdir()
        (mirror / "account_accountant" / "__init__.py").write_text("local\n", encoding="utf-8")
        git(mirror, "config", "core.splitIndex", "true")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        # Without GIT_OPTIONAL_LOCKS=0, git status could split the mirror's own index.
        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            env={**GIT_ENV, "GIT_OPTIONAL_LOCKS": "0"},
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("--apply stopped with nothing changed: files Git does not track", result.stderr)
        self.assertEqual(list((mirror / ".git").glob("sharedindex.*")), [])

    def test_apply_stops_with_nothing_changed_on_removals_not_reviewed(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        before = mirror_state(mirror)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "--apply found removals that require explicit review. Rerun with --apply-removals to remove: gone_module\n",
        )
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_keeps_an_executable_readme_executable(self):
        mirror = self.make_mirror()
        (mirror / "README.md").chmod(0o755)
        git_commit(mirror, "An executable README")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "[DOC] README: update source bundle identity")
        self.assertEqual(git(mirror, "ls-tree", "--format=%(objectmode)", "HEAD", "README.md"), "100755")

    def test_apply_reports_its_commits_and_each_says_where_its_change_comes_from(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        details = report["import_plan"]["action_details"]
        self.assertEqual(
            report["import_plan"]["actions"],
            {"add": ["account_accountant"], "remove": ["gone_module"], "unchanged": [], "update": ["web_studio"]},
        )
        added, updated, removed, readme = git(mirror, "log", "-4", "--reverse", "--format=%H").splitlines()
        # Each commit changes its module alone.
        self.assertEqual(git(mirror, "diff-tree", "--no-commit-id", "--name-only", added), "account_accountant")
        self.assertEqual(git(mirror, "diff-tree", "--no-commit-id", "--name-only", updated), "web_studio")
        self.assertEqual(git(mirror, "diff-tree", "--no-commit-id", "--name-only", removed), "gone_module")
        self.assertEqual(git(mirror, "diff-tree", "--no-commit-id", "--name-only", readme), "README.md")
        self.assertEqual(
            report["apply_result"],
            {
                "commits": [
                    {"action": "add", "commit": added, "module": "account_accountant", "path": "account_accountant"},
                    {"action": "update", "commit": updated, "module": "web_studio", "path": "web_studio"},
                    {"action": "remove", "commit": removed, "module": "gone_module", "path": "gone_module"},
                ],
                "readme_commit": {"commit": readme, "odoo_file": "odoo-18.0+e.20260930.tar.gz", "path": "README.md"},
            },
        )
        self.assertEqual(
            git(mirror, "log", "-1", "--format=%b", added),
            "Odoo Enterprise import.\n"
            "\n"
            f"Generated at: {report['generated_at']}\n"
            f"Source bundle sha256: {report['source_bundle_sha256']}\n"
            f"Community commit: {self.community_head}\n"
            f"Download digest: {details['account_accountant']['download_digest']}\n"
            "Previous digest: not available\n"
            "Manifest license: OEEL-1",
        )
        self.assertEqual(
            git(mirror, "log", "-1", "--format=%b", removed),
            "Odoo Enterprise import.\n"
            "\n"
            f"Generated at: {report['generated_at']}\n"
            f"Source bundle sha256: {report['source_bundle_sha256']}\n"
            f"Community commit: {self.community_head}\n"
            "Download digest: not available\n"
            f"Previous digest: {details['gone_module']['current_digest']}\n"
            "Manifest license: OEEL-1",
        )
        self.assertEqual(
            git(mirror, "log", "-1", "--format=%b", readme),
            "Update the source bundle identity recorded for the private\n"
            "Odoo Enterprise source mirror.\n"
            "\n"
            "Odoo file: odoo-18.0+e.20260930.tar.gz\n"
            "Date: 2026-09-30\n"
            f"Size: {bundle.stat().st_size} bytes\n"
            f"SHA-256: {report['source_bundle_sha256']}",
        )

    def test_dry_run_reads_the_license_in_the_first_manifest_of_a_module_that_holds_two(self):
        mirror = self.make_mirror()
        (mirror / "web_studio" / "__openerp__.py").write_text(
            '{"name": "web_studio", "license": "LGPL-3"}\n', encoding="utf-8"
        )
        git_commit(mirror, "web_studio has a second manifest")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["import_plan"]["action_details"]["web_studio"]["current_license"], "OEEL-1")

    def test_dry_run_names_every_link_to_nothing_in_a_community_module(self):
        (self.community / "addons" / "sale" / "dead").symlink_to("missing")
        (self.community / "addons" / "sale" / "models" / "loop").symlink_to("loop")
        community_head = git_commit(self.community, "Links to nothing")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "The plan cannot read through a link that leads to nothing:\n"
            f"  {self.community}/addons/sale/dead: its target is missing, or it loops; remove it or point it at a file\n"
            f"  {self.community}/addons/sale/models/loop: its target is missing, or it loops; remove it or point it "
            "at a file\n",
        )

    def test_dry_run_reads_no_module_in_a_folder_without_a_manifest_or_in_a_tools_cache(self):
        (self.download / "odoo" / "addons" / "docs").mkdir()
        (self.download / "odoo" / "addons" / "docs" / "index").symlink_to("../base")
        write_module(self.download / "odoo" / "addons" / "__pycache__", manifest_license="OEEL-1")
        (self.download / "odoo" / "addons" / "__pycache__" / "index").symlink_to("../base")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        report_path = self.tmp / "report.json"

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--report-json", str(report_path),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["enterprise_modules"], ["account_accountant", "web_studio"])

    def test_apply_stops_with_nothing_changed_on_a_folder_of_the_download_it_cannot_read(self):
        mirror = self.make_mirror()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        models = self.download / "odoo" / "addons" / "web_studio" / "models"
        models.chmod(0)
        self.addCleanup(models.chmod, 0o755)
        before = mirror_state(mirror)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, f"The plan cannot read {models}: Permission denied\n")
        self.assertEqual(mirror_state(mirror), before)

    def test_apply_stores_the_execute_bit_of_a_zip_bundles_file(self):
        mirror = self.make_mirror()
        (self.download / "odoo" / "addons" / "web_studio" / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (self.download / "odoo" / "addons" / "web_studio" / "run.sh").chmod(0o755)
        bundle = self.tmp / "odoo_18.0+e.20260930.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            for item in self.download.rglob("*"):
                archive.write(item, item.relative_to(self.download.parent))
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stored_files(mirror, "web_studio")["run.sh"], ("100755", b"#!/bin/sh\n"))
        self.assertEqual(stored_files(mirror, "web_studio")["__init__.py"], ("100644", b"from . import models\n"))

    def test_dry_run_names_every_link_in_a_tar_bundle(self):
        web_studio = self.download / "odoo" / "addons" / "web_studio"
        (web_studio / "symbolic.py").symlink_to("__init__.py")
        (web_studio / "zz_hard.py").hardlink_to(web_studio / "__init__.py")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "Refusing source bundle link members:\n"
            "  odoo-18.0+e.20260930/odoo/addons/web_studio/symbolic.py\n"
            "  odoo-18.0+e.20260930/odoo/addons/web_studio/zz_hard.py\n",
        )

    def test_dry_run_names_every_link_in_a_zip_bundle(self):
        bundle = self.tmp / "odoo_18.0+e.20260930.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            for name in ("alias.py", "models/other.py"):
                link = zipfile.ZipInfo(f"{self.download.name}/odoo/addons/web_studio/{name}")
                link.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(link, "__init__.py")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "Refusing source bundle link members:\n"
            "  odoo-18.0+e.20260930/odoo/addons/web_studio/alias.py\n"
            "  odoo-18.0+e.20260930/odoo/addons/web_studio/models/other.py\n",
        )

    def test_apply_leaves_a_readme_with_crlf_line_endings_that_records_the_bundle(self):
        mirror = self.make_mirror()
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        arguments = (
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )
        first = self.run_tool(*arguments)
        self.assertEqual(first.returncode, 0, first.stderr)
        (mirror / "README.md").write_bytes((mirror / "README.md").read_bytes().replace(b"\n", b"\r\n"))
        git_commit(mirror, "CRLF line endings")

        result = self.run_tool(*arguments)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "CRLF line endings")

    def test_apply_imports_into_a_mirror_with_a_link_to_a_file_in_addons(self):
        mirror = self.make_mirror()
        (mirror / "addons").mkdir()
        (mirror / "addons" / "NOTICE").symlink_to("../README.md")
        git_commit(mirror, "A notice beside the modules")
        bundle = self.make_bundle()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--source-bundle", str(bundle),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            "--apply",
            "--apply-removals",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(mirror, "log", "-1", "--format=%s"), "[DOC] README: update source bundle identity")

    def test_dry_run_stops_on_a_submodule_that_is_not_checked_out(self):
        repo = self.tmp / "repo"
        (repo / "enterprise").mkdir(parents=True)
        (repo / "notes.txt").write_text("notes\n", encoding="utf-8")
        git(repo, "init", "-q", "-b", "main")
        commit = git_commit(repo, "Notes")
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},enterprise")
        git(repo, "commit", "-q", "-m", "The mirror is a submodule")
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(repo / "enterprise"),
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            f"--current-src is a submodule that is not checked out: {repo}/enterprise\n"
            "Run `git submodule update --init` in its repository, then rerun.\n",
        )

    def test_dry_run_stops_when_git_cuts_short_what_head_stores(self):
        mirror = self.make_mirror()
        lock = self.tmp / "repos.lock.yaml"
        write_lock(lock, self.community_head)
        env = self.git_env_with_fake(f'*" cat-file --batch "*) {shutil.which("git")} "$@" | head -c -5; exit 0 ;;')

        result = self.run_tool(
            "--download-src", str(self.download),
            "--community-src", str(self.community),
            "--repos-lock", str(lock),
            "--current-src", str(mirror),
            env=env,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "The plan could not read what the mirror's HEAD stores: `git cat-file` cut short the object ",
            result.stderr,
        )


if __name__ == "__main__":
    unittest.main()
