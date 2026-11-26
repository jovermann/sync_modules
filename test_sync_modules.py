import argparse
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).with_name("sync_modules.py")
SPEC = importlib.util.spec_from_file_location("sync_modules", SCRIPT)
sync_modules = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync_modules)


def new_options(**overrides):
    values = dict(
        project="owner/new_repo", dry_run=True, verbose=0,
        list_existing_projects=False, limit=30, owner=None,
        visibility="--private", description=None, homepage=None,
        gitignore=None, license=None, add_readme=False,
        disable_issues=False, disable_wiki=False, remote=None,
        team=None, template=None,
    )
    values.update(overrides)
    return argparse.Namespace(**values)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        stdout_redirect = contextlib.redirect_stdout(self.stdout)
        stderr_redirect = contextlib.redirect_stderr(self.stderr)
        stdout_redirect.__enter__()
        stderr_redirect.__enter__()
        self.addCleanup(stderr_redirect.__exit__, None, None, None)
        self.addCleanup(stdout_redirect.__exit__, None, None, None)

    def test_git_status_uses_precomputed_repository_roots(self):
        completed = argparse.Namespace(returncode=0)
        with mock.patch.object(sync_modules, "run_command", return_value=completed) as run:
            self.assertEqual(
                sync_modules.run_git_operation("git-status", ["/repo/one"]),
                0,
            )
        run.assert_called_once_with([
            "git", "-C", "/repo/one", "status", "--short", "--branch",
            "--untracked-files=no",
        ], check=False)

    def test_source_settings_are_builtin(self):
        self.assertIn("rs", sync_modules.SOURCE_EXTENSIONS)
        for name in (".build", "target", "main.rs", "lib.rs", "package-app.sh"):
            self.assertIn(name, sync_modules.EXCLUDED_NAMES)

    def test_config_and_workspace_flags_are_not_accepted(self):
        for flag in ("--config", "--workspace"):
            with mock.patch("sys.argv", ["sync_modules.py", flag, "unused", "status"]):
                with self.assertRaises(SystemExit):
                    sync_modules.parse_arguments()

    def test_git_status_propagates_failure(self):
        completed = argparse.Namespace(returncode=1)
        with mock.patch.object(sync_modules, "run_command", return_value=completed):
            self.assertEqual(sync_modules.run_git_operation("git-status", ["/repo"]), 1)

    def test_unknown_git_operation_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported Git operation"):
            sync_modules.run_git_operation("unknown", [])

    def test_main_passes_git_projects_directly_to_git_operation(self):
        options = argparse.Namespace(command="pull", verbose=0)
        with (
            mock.patch.object(sync_modules.Path, "cwd", return_value=Path("/workspace")),
            mock.patch.object(sync_modules, "parse_arguments", return_value=options),
            mock.patch.object(sync_modules, "get_git_projects", return_value=["one", "two"]) as discover,
            mock.patch.object(sync_modules, "get_repository_roots", return_value=["/repo/one", "/repo/two"]) as roots,
            mock.patch.object(sync_modules, "run_git_operation", return_value=0) as git_operation,
        ):
            self.assertEqual(sync_modules.main(), 0)
        discover.assert_called_once_with(Path("/workspace"), sync_modules.EXCLUDED_NAMES)
        roots.assert_called_once_with([Path("/workspace/one"), Path("/workspace/two")])
        git_operation.assert_called_once_with("pull", ["/repo/one", "/repo/two"])

    def test_parse_github_remote_and_rewrite_project(self):
        remote = sync_modules.parse_github_remote("git@github.com:owner/source.git")
        self.assertEqual(remote.owner, "owner")
        self.assertEqual(
            remote.url_for_project("target"),
            "git@github.com:owner/target.git",
        )

    def test_clone_skips_existing_project(self):
        remote = sync_modules.Remote(
            "https://github.com/owner/source.git", "owner", "source"
        )
        with tempfile.TemporaryDirectory() as workspace:
            Path(workspace, "target").mkdir()
            with mock.patch.object(sync_modules, "run_command") as run:
                sync_modules.clone_project(remote, "target", workspace)
            run.assert_not_called()

    def test_clone_rejects_path_as_project_name(self):
        remote = sync_modules.Remote(
            "https://github.com/owner/source.git", "owner", "source"
        )
        with tempfile.TemporaryDirectory() as workspace:
            with self.assertRaisesRegex(RuntimeError, "must not contain '/'"):
                sync_modules.clone_project(remote, "../target", workspace)

    def test_clone_rejects_project_combined_with_list(self):
        options = argparse.Namespace(
            command="clone", verbose=0,
            project="target", list=True, all=False,
        )
        with (
            mock.patch.object(sync_modules, "parse_arguments", return_value=options),
            mock.patch.object(sync_modules, "run_clone_command") as clone,
        ):
            self.assertEqual(sync_modules.main(), 1)
        clone.assert_not_called()

    def test_project_list_includes_local_git_state(self):
        clean = argparse.Namespace(returncode=0, stdout="## main...origin/main\n")
        modified = argparse.Namespace(
            returncode=0, stdout="## topic...origin/topic [ahead 1]\n M file.py\n"
        )
        with tempfile.TemporaryDirectory() as workspace:
            Path(workspace, "clean", ".git").mkdir(parents=True)
            Path(workspace, "modified", ".git").mkdir(parents=True)

            def status(args, **kwargs):
                return modified if Path(args[2]).name == "modified" else clean

            with mock.patch.object(sync_modules, "run_command", side_effect=status):
                sync_modules.print_project_list(
                    ["clean", "modified", "remote-only"], workspace
                )
        output = self.stdout.getvalue()
        self.assertIn("REPOSITORY", output)
        self.assertRegex(output, r"clean\s+yes\s+main\.\.\.origin/main")
        self.assertRegex(
            output,
            r"modified\s+yes\s+topic\.\.\.origin/topic \[ahead 1\]; modified",
        )
        self.assertRegex(output, r"remote-only\s+no\s+-")

    def test_local_project_info_ignores_untracked_files(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            tracked = Path(directory, "tracked.txt")
            tracked.write_text("original\n")
            subprocess.run(["git", "-C", directory, "add", "tracked.txt"], check=True)
            subprocess.run(
                ["git", "-C", directory, "-c", "user.name=Test", "-c",
                 "user.email=test@example.invalid", "commit", "-qm", "initial"],
                check=True,
            )
            Path(directory, "untracked.txt").write_text("new\n")
            local, info = sync_modules.get_local_project_info(directory)
            self.assertEqual(local, "yes")
            self.assertNotIn("modified", info)

            tracked.write_text("changed\n")
            _, info = sync_modules.get_local_project_info(directory)
            self.assertIn("modified", info)

    def test_list_command_uses_same_remote_listing_as_clone_list(self):
        remote = sync_modules.Remote(
            "https://github.com/owner/source.git", "owner", "source"
        )
        with (
            mock.patch.object(sync_modules, "find_remote", return_value=remote),
            mock.patch.object(
                sync_modules, "list_remote_projects", return_value=["one"]
            ) as list_remote,
            mock.patch.object(sync_modules, "print_project_list") as print_list,
        ):
            sync_modules.run_list_command("/workspace")
        list_remote.assert_called_once_with(remote)
        print_list.assert_called_once_with(["one"], Path("/workspace"))

    def test_new_dry_run_configures_upstream(self):
        options = new_options()
        with tempfile.TemporaryDirectory() as workspace:
            with mock.patch.object(sync_modules, "run_command") as run:
                sync_modules.run_new_command(options, workspace)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(
                run.call_args_list[0].args[0],
                ["gh", "repo", "create", "owner/new_repo", "--private", "--clone"],
            )

    def test_new_existing_project_initializes_git_without_adding_or_pushing(self):
        with tempfile.TemporaryDirectory() as workspace:
            project = Path(workspace, "new_repo")
            project.mkdir()
            (project / "source.py").write_text("print('hello')\n")
            options = new_options(dry_run=False)
            original_run = sync_modules.run_command
            commands = []

            def run(args, **kwargs):
                commands.append(args)
                if args[:3] == ["gh", "repo", "create"]:
                    return argparse.Namespace(returncode=0)
                return original_run(args, **kwargs)

            with (
                mock.patch.object(sync_modules.shutil, "which", return_value="/usr/bin/gh"),
                mock.patch.object(sync_modules, "run_command", side_effect=run),
            ):
                sync_modules.run_new_command(options, workspace)

            self.assertEqual(
                commands[2],
                ["gh", "repo", "create", "owner/new_repo", "--private", "--source", str(project.resolve())],
            )
            self.assertEqual(commands[1], ["git", "init"])
            self.assertFalse(any("add" in command or "push" in command for command in commands))
            self.assertTrue((project / ".git").is_dir())
            self.assertEqual(
                subprocess.run(["git", "-C", project, "ls-files"], capture_output=True, text=True, check=True).stdout,
                "",
            )
            self.assertEqual(
                subprocess.run(["git", "-C", project, "rev-list", "--all"], capture_output=True, text=True, check=True).stdout,
                "",
            )

    def test_new_existing_project_dry_run_prints_init_source_and_upstream(self):
        with tempfile.TemporaryDirectory() as workspace:
            project = Path(workspace, "new_repo")
            project.mkdir()
            (project / "source.py").touch()
            sync_modules.run_new_command(new_options(), workspace)
            self.assertFalse((project / ".git").exists())
        output = self.stdout.getvalue()
        self.assertIn("git init", output)
        self.assertIn("--source", output)
        self.assertNotIn("--clone", output)
        self.assertNotIn("--push", output)
        self.assertIn("branch.main.remote origin", output)

    def test_new_rejects_project_already_under_git_control(self):
        with tempfile.TemporaryDirectory() as workspace:
            project = Path(workspace, "new_repo")
            project.mkdir()
            subprocess.run(["git", "init", "-q", project], check=True)
            with self.assertRaisesRegex(RuntimeError, "already under Git control"):
                sync_modules.run_new_command(new_options(), workspace)

    def test_new_rejects_project_inside_git_workspace(self):
        with tempfile.TemporaryDirectory() as workspace:
            subprocess.run(["git", "init", "-q", workspace], check=True)
            project = Path(workspace, "new_repo")
            project.mkdir()
            with self.assertRaisesRegex(RuntimeError, "already under Git control"):
                sync_modules.run_new_command(new_options(), workspace)
            self.assertFalse((project / ".git").exists())

    def test_new_rejects_existing_project_with_remote_content_options(self):
        with tempfile.TemporaryDirectory() as workspace:
            Path(workspace, "new_repo").mkdir()
            with self.assertRaisesRegex(RuntimeError, "empty remote"):
                sync_modules.run_new_command(new_options(add_readme=True), workspace)
            self.assertFalse(Path(workspace, "new_repo", ".git").exists())

    def test_command_formatting_accepts_path_objects(self):
        sync_modules.print_command(["git", "status"], cwd=Path("/workspace"))
        self.assertEqual(self.stdout.getvalue(), "(cd /workspace && git status)\n")

    def test_project_command_propagates_failure(self):
        completed = argparse.Namespace(returncode=2)
        with mock.patch.object(sync_modules, "run_command", return_value=completed) as run:
            result = sync_modules.run_project_commands("clean", ["one"], "/workspace", 3)
        self.assertEqual(result, 1)
        run.assert_called_once_with(
            ["make", "-j", "3", "-C", "/workspace/one", "clean"],
            cwd="/workspace", check=False,
        )

    def test_parallel_make_is_only_used_for_build(self):
        with mock.patch.object(
            sync_modules.concurrent.futures, "ThreadPoolExecutor"
        ) as executor:
            executor.return_value.__enter__.return_value.map.return_value = []
            sync_modules.run_project_commands("unit-test", ["one", "two"], "/workspace", 8)
        executor.assert_called_once_with(max_workers=1)

    def test_build_selects_makefile_project_with_only_excluded_rust_files(self):
        with tempfile.TemporaryDirectory() as workspace:
            project = Path(workspace, "macmail")
            (project / "src").mkdir(parents=True)
            (project / "src" / "main.rs").touch()
            (project / "src" / "lib.rs").touch()
            (project / "Makefile").touch()
            options = argparse.Namespace(command="build")
            with mock.patch.object(sync_modules, "run_project_commands", return_value=0) as run:
                self.assertEqual(sync_modules.run_workspace_command(options, Path(workspace)), 0)
            run.assert_called_once_with("build", ["macmail"], Path(workspace), mock.ANY)

    def test_workspace_discovery_is_sorted_and_excludes_named_directories(self):
        with tempfile.TemporaryDirectory() as workspace:
            Path(workspace, "cpp", "src").mkdir(parents=True)
            Path(workspace, "cpp", "src", "module.cpp").touch()
            Path(workspace, "python").mkdir()
            Path(workspace, "python", "module.py").touch()
            Path(workspace, "ignored").mkdir()
            Path(workspace, "ignored", "notes.txt").touch()
            Path(workspace, "old").mkdir()
            Path(workspace, "old", "module.py").touch()
            self.assertEqual(
                sync_modules.get_workspace_projects(workspace, ["old"]),
                ["cpp", "ignored", "python"],
            )

    def test_git_project_discovery_includes_rust_and_sorts_repositories(self):
        with tempfile.TemporaryDirectory() as workspace:
            for name in ("zeta", "macmail", "old"):
                Path(workspace, name, ".git").mkdir(parents=True)
            Path(workspace, "macmail", "main.rs").touch()
            self.assertEqual(
                sync_modules.get_git_projects(workspace, ["old"]),
                ["macmail", "zeta"],
            )

    def test_collect_files_uses_alphabetical_project_and_file_order(self):
        with tempfile.TemporaryDirectory() as workspace:
            for project, names in (("zeta", ("b.py", "a.py")), ("alpha", ("d.py", "c.py"))):
                directory = Path(workspace, project)
                directory.mkdir()
                for name in names:
                    (directory / name).write_text(name)
            files = sync_modules.collect_files(
                [Path(workspace, "zeta"), Path(workspace, "alpha")],
                ["py"], "", [],
            )
            self.assertEqual(
                [(file.path.parent.name, file.path.name) for file in files],
                [("alpha", "c.py"), ("alpha", "d.py"), ("zeta", "a.py"), ("zeta", "b.py")],
            )

    def test_build_directory_is_excluded_from_project_and_file_scans(self):
        with tempfile.TemporaryDirectory() as workspace:
            build_file = Path(workspace, "generated", ".build", "nested", "module.rs")
            build_file.parent.mkdir(parents=True)
            build_file.write_text("generated")
            source_file = Path(workspace, "source", "module.rs")
            source_file.parent.mkdir()
            source_file.write_text("source")
            self.assertEqual(
                sync_modules.get_workspace_projects(workspace, [".build"]),
                ["generated", "source"],
            )
            files = sync_modules.collect_files(
                [build_file.parents[2], source_file.parent], ["rs"], "", [".build"]
            )
            self.assertEqual([file.path for file in files], [source_file])

    def test_rust_exclusions_preserve_other_files_in_tests_directories(self):
        with tempfile.TemporaryDirectory() as workspace:
            paths = (
                ("source", "src", "module.rs"),
                ("source", "src", "main.rs"),
                ("source", "src", "lib.rs"),
                ("source", "target", "module.rs"),
                ("source", "tests", "module.rs"),
                ("source", "tests", "nested", "module.rs"),
                ("source", "tests", "helper.py"),
                ("source", "Scripts", "package-app.sh"),
                ("only_tests", "tests", "module.rs"),
            )
            for parts in paths:
                file = Path(workspace, *parts)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("content")
            excluded = ["target", "main.rs", "lib.rs", "package-app.sh"]
            files = sync_modules.collect_files(
                [Path(workspace, project) for project in sync_modules.get_workspace_projects(workspace, excluded)],
                ["rs", "py"], "", excluded
            )
            self.assertEqual(
                [file.path.relative_to(workspace).parts for file in files],
                [("source", "src", "module.rs"), ("source", "tests", "helper.py")],
            )

    def test_variant_analysis_selects_newest_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            older_path = Path(directory, "one", "module.py")
            newer_path = Path(directory, "two", "module.py")
            older_path.parent.mkdir()
            newer_path.parent.mkdir()
            older_path.write_text("old")
            newer_path.write_text("new")
            os.utime(older_path, (1, 1))
            os.utime(newer_path, (2, 2))
            files = [
                sync_modules.SharedFile.load(older_path),
                sync_modules.SharedFile.load(newer_path),
            ]
            in_sync, variants = sync_modules.find_variants(files)
        self.assertEqual(in_sync, [])
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0].newest.path, newer_path)

    def test_diff_does_not_check_git_cleanliness(self):
        with tempfile.TemporaryDirectory() as directory:
            for project, content in (("one", "old"), ("two", "new")):
                path = Path(directory, project, "module.py")
                path.parent.mkdir()
                path.write_text(content)
            options = argparse.Namespace(
                project_paths=[Path(directory, "one"), Path(directory, "two")],
                command="diff", extensions=["py"], filter="", exclude=[],
                no_git_check=False, verbose=0,
            )
            with mock.patch.object(sync_modules, "check_git_clean_for_file") as check:
                self.assertEqual(sync_modules.run_sync_operation(options), 0)
            check.assert_not_called()

    def test_sync_check_rejects_untracked_target(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            target = Path(directory, "module.py")
            target.write_text("untracked")
            clean, message = sync_modules.check_git_clean_for_file(sync_modules.SharedFile.load(target))
            self.assertFalse(clean)
            self.assertIn("not tracked", message)

    def test_sync_check_rejects_ignored_target(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            Path(directory, ".gitignore").write_text("module.py\n")
            target = Path(directory, "module.py")
            target.write_text("ignored")
            clean, message = sync_modules.check_git_clean_for_file(sync_modules.SharedFile.load(target))
            self.assertFalse(clean)
            self.assertIn("not tracked", message)

    def test_commit_candidates_exclude_unrelated_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            for name in ("module.py", "unique.py", "README.md", "main.rs", "tests/module.rs"):
                path = Path(directory, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("original")
            subprocess.run(["git", "-C", directory, "add", "."], check=True)
            subprocess.run(
                ["git", "-C", directory, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-q", "-m", "initial"], check=True,
            )
            for name in ("module.py", "unique.py", "README.md", "main.rs", "tests/module.rs"):
                Path(directory, name).write_text("changed")
            subprocess.run(["git", "-C", directory, "add", "README.md"], check=True)
            self.assertEqual(sync_modules.get_modified_sync_paths(directory, {"module.py"}), ["module.py"])

    def test_shared_sync_names_require_more_than_one_project(self):
        with tempfile.TemporaryDirectory() as directory:
            for project, names in (("one", ("module.py", "unique.py")), ("two", ("module.py",))):
                root = Path(directory, project)
                root.mkdir()
                for name in names:
                    (root / name).write_text("source")
            self.assertEqual(
                sync_modules.get_shared_sync_names([Path(directory, "one"), Path(directory, "two")]),
                {"module.py"},
            )

    def test_commit_leaves_unrelated_staged_changes_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            subprocess.run(["git", "-C", directory, "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", directory, "config", "user.email", "test@example.com"], check=True)
            for name in ("module.py", "README.md"):
                Path(directory, name).write_text("original")
            subprocess.run(["git", "-C", directory, "add", "."], check=True)
            subprocess.run(["git", "-C", directory, "commit", "-q", "-m", "initial"], check=True)
            for name in ("module.py", "README.md"):
                Path(directory, name).write_text("changed")
            subprocess.run(["git", "-C", directory, "add", "README.md"], check=True)
            editor = Path(directory, "editor.sh")
            editor.write_text('#!/bin/sh\nprintf "sync changes\\n" > "$1"\n')
            editor.chmod(0o755)
            with mock.patch.dict(os.environ, {"GIT_EDITOR": str(editor)}):
                self.assertEqual(sync_modules.run_git_operation("commit", [directory], {"module.py"}), 0)
            status = subprocess.run(
                ["git", "-C", directory, "status", "--porcelain"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("M  README.md", status)
            self.assertNotIn("module.py", status)

    def test_git_diff_includes_staged_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            path = Path(directory, "module.py")
            path.write_text("original")
            subprocess.run(["git", "-C", directory, "add", "module.py"], check=True)
            subprocess.run(
                ["git", "-C", directory, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-q", "-m", "initial"], check=True,
            )
            path.write_text("staged")
            subprocess.run(["git", "-C", directory, "add", "module.py"], check=True)
            result = subprocess.run(
                ["git", "-C", directory, *sync_modules.GIT_COMMANDS["git-diff"]],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("+staged", result.stdout)


if __name__ == "__main__":
    unittest.main()
