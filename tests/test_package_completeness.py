#!/usr/bin/env python3
"""Safe packaging regressions; no Rust compiler, module or real PID changes.

Run: python3 tests/test_package_completeness.py
The embedded Python packer is exercised with in-memory input files and ZIPs.
On POSIX, optional integration tests run only the packaging tail with inert files
for both Python and zip/unzip; Windows skips these known-unsupported Bash tests.
"""

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]
BUILD_SOURCE = (ROOT / "build.sh").read_text(encoding="utf-8")
PACKAGE_TAIL = BUILD_SOURCE.split("# 6. 打包 ZIP", 1)[1]
PACKAGE_TAIL = "# 6. 打包 ZIP" + PACKAGE_TAIL
FILES = tuple(shlex.split(re.search(r"PACKAGE_FILES=\((.*?)\n\)", PACKAGE_TAIL, re.S).group(1)))
PYTHON_SOURCE = PACKAGE_TAIL.split("<<'PACKAGE_PY'\n", 1)[1].split("\nPACKAGE_PY", 1)[0]
PYTHON_CODE = compile(PYTHON_SOURCE, "build.sh::packaging", "exec")
REQUIRED_FILES = (
    "module.prop",
    "customize.sh",
    "emulated-soft-reboot.sh",
    "bin/pid_wrap_arm64",
    "bin/pid_wrap_armeabi",
    "bin/pid_wrap_x86",
    "bin/pid_wrap_x86_64",
)
SUCCESS_MESSAGE = "Zip 包生成成功"


def run_memory_packer(inputs, omit_entry=None, corrupt_crc=False):
    """Execute the actual embedded packer; replace only filesystem boundaries."""
    output = io.BytesIO()
    real_zipfile = zipfile

    class MemoryArchive:
        def __init__(self, filename, mode, compression=None):
            self.mode = mode
            self.archive = real_zipfile.ZipFile(
                output, mode, compression or real_zipfile.ZIP_STORED
            )

        def __enter__(self):
            return self

        def __exit__(self, *error):
            self.archive.close()
            if self.mode == "w" and corrupt_crc:
                data = bytearray(output.getvalue())
                central = data.index(b"PK\x01\x02")
                data[central + 16] ^= 1  # Wrong central-directory CRC, valid ZIP structure.
                output.seek(0)
                output.write(data)

        def write(self, filename, arcname):
            if arcname != omit_entry:
                self.archive.writestr(arcname, inputs[filename])

        def namelist(self):
            return self.archive.namelist()

        def testzip(self):
            return self.archive.testzip()

    fake_os = SimpleNamespace(path=SimpleNamespace(isfile=lambda name: name in inputs))
    fake_sys = SimpleNamespace(argv=["build.sh::packaging", "memory.zip", *FILES])
    fake_zipfile = SimpleNamespace(ZipFile=MemoryArchive, ZIP_DEFLATED=zipfile.ZIP_DEFLATED)
    stdout = io.StringIO()
    stderr = io.StringIO()
    error = None
    with patch.dict(sys.modules, {"os": fake_os, "sys": fake_sys, "zipfile": fake_zipfile}):
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                exec(PYTHON_CODE, {})
            except SystemExit as failure:
                error = failure
    return output.getvalue(), error, stdout.getvalue() + stderr.getvalue()


class InMemoryPackagingTests(unittest.TestCase):
    def setUp(self):
        self.inputs = {name: ("inert fixture: " + name).encode() for name in REQUIRED_FILES}

    def test_shared_manifest_is_exactly_the_seven_required_files(self):
        self.assertEqual(FILES, REQUIRED_FILES)

    def test_complete_package_contains_every_required_file(self):
        data, error, _ = run_memory_packer(self.inputs)
        self.assertIsNone(error)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.namelist(), list(REQUIRED_FILES))
            self.assertIsNone(archive.testzip())
            for name, content in self.inputs.items():
                self.assertEqual(archive.read(name), content)

    def test_missing_each_binary_fails_before_creating_a_zip(self):
        for name in REQUIRED_FILES[3:]:
            with self.subTest(missing=name):
                inputs = dict(self.inputs)
                del inputs[name]
                data, error, output = run_memory_packer(inputs)
                self.assertIsNotNone(error)
                self.assertIn(name, str(error))
                self.assertEqual(data, b"")
                self.assertNotIn(SUCCESS_MESSAGE, output)

    def test_missing_module_prop_fails_before_creating_a_zip(self):
        del self.inputs["module.prop"]
        data, error, output = run_memory_packer(self.inputs)
        self.assertIsNotNone(error)
        self.assertIn("module.prop", str(error))
        self.assertEqual(data, b"")
        self.assertNotIn(SUCCESS_MESSAGE, output)

    def test_bin_history_and_other_files_are_not_packaged(self):
        self.inputs["bin/pid_wrap_old"] = b"historical binary"
        self.inputs["bin/debug.log"] = b"unrelated file"
        self.inputs["notes.txt"] = b"not a module entry"
        data, error, _ = run_memory_packer(self.inputs)
        self.assertIsNone(error)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.namelist(), list(REQUIRED_FILES))

    def test_post_write_check_rejects_a_missing_zip_entry(self):
        _, error, output = run_memory_packer(self.inputs, omit_entry="bin/pid_wrap_x86")
        self.assertIsNotNone(error)
        self.assertIn("ZIP 条目", str(error))
        self.assertNotIn(SUCCESS_MESSAGE, output)

    def test_post_write_check_rejects_bad_crc(self):
        _, error, output = run_memory_packer(self.inputs, corrupt_crc=True)
        self.assertIsNotNone(error)
        self.assertIn("ZIP 数据校验失败", str(error))
        self.assertNotIn(SUCCESS_MESSAGE, output)


BASH = shutil.which("bash") if os.name == "posix" else None
ZIP = shutil.which("zip") if os.name == "posix" else None
UNZIP = shutil.which("unzip") if os.name == "posix" else None


@unittest.skipUnless(BASH, "POSIX Bash integration unavailable; memory tests remain active")
class PackagingTailIntegrationTests(unittest.TestCase):
    """Run only the real packaging tail, never build functions or module scripts."""

    def run_fixture(self, route, missing=None, extras=(), bad_unzip=None):
        if route == "zip" and not (ZIP and UNZIP):
            self.skipTest("zip/unzip integration tools are not installed")
        with tempfile.TemporaryDirectory(prefix="package-completeness-") as directory:
            fixture = Path(directory)
            for name in REQUIRED_FILES:
                if name != missing:
                    target = fixture / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(("inert fixture: " + name).encode())
            for name in extras:
                target = fixture / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"unrelated historical file")
            output_path = fixture / "soft_restart_fix.zip"
            with zipfile.ZipFile(output_path, "w") as previous:
                previous.writestr("stale-entry", b"previous successful package")
            previous_bytes = output_path.read_bytes()
            tools = fixture / "tools"
            tools.mkdir()
            for name in ("mktemp", "rm", "mv", "ls"):
                executable = shutil.which(name)
                if executable is None:
                    self.skipTest("missing fixture tool: " + name)
                (tools / name).symlink_to(executable)
            if route == "python":
                (tools / "python3").symlink_to(sys.executable)
            else:
                (tools / "zip").symlink_to(ZIP)
                if bad_unzip is False:
                    pass  # Deliberately omit the required verifier from PATH.
                elif bad_unzip is None:
                    (tools / "unzip").symlink_to(UNZIP)
                else:
                    fake_unzip = tools / "unzip"
                    fake_unzip.write_text("#!/bin/sh\n" + bad_unzip, encoding="utf-8")
                    fake_unzip.chmod(0o755)
            environment = dict(os.environ, PATH=str(tools))
            result = subprocess.run(
                [BASH, "-c", 'set -e\nPROJECT_DIR="$PWD"\n' + PACKAGE_TAIL],
                cwd=fixture,
                env=environment,
                capture_output=True,
                text=True,
                timeout=15,
            )
            output_bytes = output_path.read_bytes()
            leftovers = list(fixture.glob(".soft_restart_fix.*"))
            return result, output_bytes, previous_bytes, leftovers

    def test_complete_package_and_bin_extras_for_both_routes(self):
        for route in ("python", "zip"):
            with self.subTest(route=route):
                result, data, _, leftovers = self.run_fixture(
                    route, extras=("bin/pid_wrap_old", "bin/debug.log")
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(SUCCESS_MESSAGE, result.stdout)
                self.assertEqual(leftovers, [])
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    self.assertEqual(archive.namelist(), list(REQUIRED_FILES))
                    self.assertIsNone(archive.testzip())

    def test_missing_inputs_fail_and_preserve_old_package_for_both_routes(self):
        for route in ("python", "zip"):
            for missing in ("module.prop", "bin/pid_wrap_x86"):
                with self.subTest(route=route, missing=missing):
                    result, data, old_data, leftovers = self.run_fixture(route, missing=missing)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(missing, result.stderr)
                    self.assertNotIn(SUCCESS_MESSAGE, result.stdout)
                    self.assertIn("请勿将已有 ZIP 作为本次构建结果", result.stderr)
                    self.assertEqual(data, old_data)
                    self.assertEqual(leftovers, [])

    def test_zip_verifier_failure_preserves_old_package(self):
        result, data, old_data, leftovers = self.run_fixture("zip", bad_unzip="exit 2\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(SUCCESS_MESSAGE, result.stdout)
        self.assertEqual(data, old_data)
        self.assertEqual(leftovers, [])

    def test_zip_missing_unzip_fails_before_replacing_old_package(self):
        result, data, old_data, leftovers = self.run_fixture("zip", bad_unzip=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("还需要 unzip", result.stderr)
        self.assertNotIn(SUCCESS_MESSAGE, result.stdout)
        self.assertEqual(data, old_data)
        self.assertEqual(leftovers, [])

    def test_zip_crc_check_failure_preserves_old_package(self):
        listing = "printf '%s\\n' " + " ".join(shlex.quote(name) for name in REQUIRED_FILES)
        verifier = 'if [ "$1" = "-Z1" ]; then\n' + listing + "\nexit 0\nfi\nexit 2\n"
        result, data, old_data, leftovers = self.run_fixture("zip", bad_unzip=verifier)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(SUCCESS_MESSAGE, result.stdout)
        self.assertEqual(data, old_data)
        self.assertEqual(leftovers, [])

    def test_zip_wrong_entry_list_preserves_old_package(self):
        result, data, old_data, leftovers = self.run_fixture(
            "zip", bad_unzip="printf '%s\\n' 'wrong-entry'\n"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ZIP 条目", result.stderr)
        self.assertNotIn(SUCCESS_MESSAGE, result.stdout)
        self.assertEqual(data, old_data)
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
