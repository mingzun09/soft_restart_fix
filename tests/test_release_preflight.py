"""Release preflight tests: controlled text, mocked reads, no network or writes."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import check_release as release


def module(version="v1.2.4", code="10204"):
    return f"id=soft_restart_fix\nversion={version}\nversionCode={code}\n"


def cargo(version="1.2.4"):
    return f'[package]\nname = "pid_wrap"\nversion = "{version}"\n'


def advertised(version="v1.2.3", code=10203):
    return json.dumps({"version": version, "versionCode": code})


class ReleasePreflightTests(unittest.TestCase):
    def test_new_release_increases_advertised_code(self):
        result = release.check_release(module(), cargo(), "v1.2.4", advertised())
        self.assertIn("increases versionCode to 10204", result)

    def test_tag_must_match_module_version(self):
        with self.assertRaisesRegex(release.ValidationError, "tag must match"):
            release.check_release(module(), cargo(), "v1.2.5", advertised())

    def test_cargo_must_match_module_version(self):
        with self.assertRaisesRegex(release.ValidationError, "Cargo.toml package.version"):
            release.check_release(module(), cargo("1.2.3"), "v1.2.4", advertised())

    def test_non_tag_build_skips_advertised_comparison(self):
        self.assertIn("no tag", release.check_release(module(), cargo()))

    def test_non_tag_build_still_checks_local_metadata(self):
        with self.assertRaises(release.ValidationError):
            release.check_release(module(), cargo("1.2.3"))

    def test_module_version_code_must_be_positive_decimal_integer(self):
        for code in ("0", "-1", "1.5", "true", "", "+2", "1e5", "１２"):
            with self.subTest(code=code), self.assertRaisesRegex(
                release.ValidationError, "positive integer"
            ):
                release.check_release(module(code=code), cargo())

    def test_duplicate_module_version_keys_fail_closed(self):
        for extra in ("version=v1.2.4\n", "versionCode=10204\n"):
            with self.subTest(extra=extra), self.assertRaisesRegex(
                release.ValidationError, "Duplicate"
            ):
                release.check_release(module() + extra, cargo())

    def test_missing_or_inherited_cargo_version_is_rejected(self):
        for value in ('[package]\nname="pid_wrap"\n', '[package]\nversion.workspace=true\n'):
            with self.subTest(value=value), self.assertRaisesRegex(
                release.ValidationError, "package.version string"
            ):
                release.check_release(module(), value)

    def test_invalid_cargo_toml_is_rejected(self):
        with self.assertRaisesRegex(release.ValidationError, "Invalid Cargo.toml"):
            release.check_release(module(), "[package")

    def test_new_tag_cannot_reuse_advertised_code(self):
        with self.assertRaisesRegex(release.ValidationError, "greater than the advertised"):
            release.check_release(module(code="10203"), cargo(), "v1.2.4", advertised())

    def test_new_tag_cannot_lower_advertised_code(self):
        with self.assertRaisesRegex(release.ValidationError, "greater than the advertised"):
            release.check_release(module(code="10202"), cargo(), "v1.2.4", advertised())

    def test_same_release_rerun_is_idempotent(self):
        result = release.check_release(module(), cargo(), "v1.2.4", advertised("v1.2.4", 10204))
        self.assertIn("idempotent rerun", result)

    def test_same_tag_cannot_change_its_code(self):
        for code in ("10203", "10205"):
            with self.subTest(code=code), self.assertRaisesRegex(
                release.ValidationError, "preserve its versionCode"
            ):
                release.check_release(module(code=code), cargo(), "v1.2.4", advertised("v1.2.4", 10204))

    def test_tag_cannot_skip_advertised_snapshot(self):
        with self.assertRaisesRegex(release.ValidationError, "remote main"):
            release.check_release(module(), cargo(), "v1.2.4")

    def test_snapshot_requires_an_explicit_tag(self):
        with self.assertRaisesRegex(release.ValidationError, "explicit release tag"):
            release.check_release(module(), cargo(), advertised_content=advertised())

    def test_invalid_advertised_snapshot_fails_closed(self):
        contents = (
            "", "not json", "[]", "null", "{}",
            advertised(code=0), advertised(code=-1), advertised(code=True),
            advertised(code=10203.0), advertised(code="10203"),
            advertised(version=""), advertised(version=" v1.2.3"),
        )
        for content in contents:
            with self.subTest(content=content), self.assertRaises(release.ValidationError):
                release.check_release(module(), cargo(), "v1.2.4", content)

    def run_cli(self, args, files, stdin_content=""):
        reads = []

        def read(path, *unused, **kwargs):
            reads.append(str(path))
            return files[str(path)]

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(Path, "read_text", read), patch.object(
            release.sys, "stdin", io.StringIO(stdin_content)
        ), redirect_stdout(stdout), redirect_stderr(stderr):
            code = release.main(args)
        return code, stdout.getvalue(), stderr.getvalue(), reads

    def test_branch_cli_does_not_read_any_advertised_file(self):
        code, output, errors, reads = self.run_cli(
            [], {"module.prop": module(), "Cargo.toml": cargo()}
        )
        self.assertEqual(code, 0)
        self.assertIn("comparison skipped", output)
        self.assertEqual(errors, "")
        self.assertEqual(reads, ["module.prop", "Cargo.toml"])

    def test_cli_reads_remote_snapshot_from_stdin_not_tagged_update_json(self):
        code, output, errors, reads = self.run_cli(
            ["--tag", "v1.2.4", "--advertised-json", "-"],
            {
                "module.prop": module(), "Cargo.toml": cargo(),
                "update.json": advertised("v1.2.2", 10202),
            },
            advertised("v1.2.5", 10205),
        )
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("10205", errors)
        self.assertNotIn("update.json", reads)

    def test_cli_accepts_controlled_snapshot_path(self):
        code, output, errors, reads = self.run_cli(
            ["--tag", "v1.2.4", "--advertised-json", "main-snapshot.json"],
            {
                "module.prop": module(), "Cargo.toml": cargo(),
                "main-snapshot.json": advertised(),
            },
        )
        self.assertEqual(code, 0)
        self.assertIn("preflight passed", output)
        self.assertEqual(errors, "")
        self.assertIn("main-snapshot.json", reads)

    def test_cli_missing_snapshot_returns_failure_without_traceback(self):
        code, output, errors, unused = self.run_cli(
            ["--tag", "v1.2.4"], {"module.prop": module(), "Cargo.toml": cargo()}
        )
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("remote main", errors)
        self.assertNotIn("Traceback", errors)


class ManifestUpdateTests(unittest.TestCase):
    """Execute the workflow's Python with all subprocess and file IO mocked."""

    @staticmethod
    def manifest(version="v1.2.4", code=10204):
        base = f"https://github.com/example/repo/releases/download/{version}"
        return {
            "version": version,
            "versionCode": code,
            "zipUrl": base + "/soft_restart_fix.zip",
            "changelog": base + "/changelog.md",
        }

    def run_update(
        self, previous, tag="v1.2.4", local_code="10204", cargo_version="1.2.4",
        allow_read=True, allow_write=False,
    ):
        import base64
        import os
        import subprocess
        import textwrap

        workflow = (
            Path(__file__).resolve().parents[1] / ".github" / "workflows" / "update-json.yml"
        ).read_text(encoding="utf-8")
        embedded = workflow.split("python3 <<'PY'\n", 1)[1].rsplit("          PY", 1)[0]
        script = textwrap.dedent(embedded)
        response = json.dumps({
            "sha": "controlled-main-blob-sha",
            "content": base64.b64encode(json.dumps(previous).encode("utf-8")).decode("ascii"),
        })
        files = {"module.prop": module(code=local_code), "Cargo.toml": cargo(cargo_version)}
        output = io.StringIO()
        exit_code = 0
        with patch.object(Path, "read_text", lambda path, **kwargs: files[str(path)]), patch.dict(
            os.environ,
            {
                "GITHUB_REF_NAME": tag,
                "GITHUB_REPOSITORY": "example/repo",
                "GITHUB_SERVER_URL": "https://github.com",
            },
        ), patch.object(
            subprocess, "check_output", return_value=response,
            side_effect=None if allow_read else AssertionError("Unexpected remote read"),
        ) as get, patch.object(
            subprocess, "run",
            side_effect=None if allow_write else AssertionError("Unexpected remote write"),
        ) as put, redirect_stdout(output):
            try:
                exec(compile(script, "update-json.yml::python", "exec"), {})
            except SystemExit as error:
                exit_code = error.code
        return exit_code, output.getvalue(), get, put

    def test_update_keeps_current_sha_for_conditional_write(self):
        code, output, get, put = self.run_update(self.manifest("v1.2.3", 10203), allow_write=True)
        self.assertEqual(code, 0)
        get.assert_called_once_with(
            ["gh", "api", "repos/example/repo/contents/update.json?ref=main"], text=True
        )
        put.assert_called_once()
        args, kwargs = put.call_args
        self.assertEqual(args[0], ["gh", "api", "--method", "PUT", "repos/example/repo/contents/update.json", "--input", "-"])
        payload = json.loads(kwargs["input"])
        self.assertEqual(payload["sha"], "controlled-main-blob-sha")
        self.assertEqual(payload["branch"], "main")
        self.assertTrue(kwargs["check"])
        self.assertIn("Updated main/update.json", output)

    def test_same_release_update_is_noop(self):
        code, output, get, put = self.run_update(self.manifest())
        self.assertEqual(code, 0)
        self.assertIn("already up to date", output)
        put.assert_not_called()

    def test_newer_advertised_version_is_not_rolled_back(self):
        code, output, get, put = self.run_update(self.manifest("v1.2.5", 10205))
        self.assertEqual(code, 0)
        self.assertIn("newer version is already advertised", output)
        put.assert_not_called()

    def test_reused_code_is_rejected_before_write(self):
        with self.assertRaisesRegex(release.ValidationError, "greater than the advertised"):
            self.run_update(self.manifest("v1.2.3", 10204))

    def test_changed_same_release_code_is_rejected_before_write(self):
        with self.assertRaisesRegex(release.ValidationError, "preserve its versionCode"):
            self.run_update(self.manifest(), local_code="10205")

    def test_bad_local_cargo_version_prevents_even_remote_read(self):
        with self.assertRaisesRegex(release.ValidationError, "Cargo.toml package.version"):
            self.run_update(self.manifest(), cargo_version="1.2.3", allow_read=False)


if __name__ == "__main__":
    unittest.main()
