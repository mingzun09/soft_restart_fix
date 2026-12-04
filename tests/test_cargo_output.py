"""Behavioral regression tests for build.sh's isolated compilation function.

Run with Python 3 on a POSIX host with Bash, cp, ls and awk. Cargo and the NDK
are inert fixtures: no Rust toolchain, downloads or full build script execution.
Windows skips these tests without attempting Git Bash or WSL.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest


BASH = shutil.which("bash") if os.name == "posix" else None
POSIX_TOOLS = os.name == "posix" and all(shutil.which(name) for name in ("cp", "ls", "awk", "python3"))
SOURCE = Path(__file__).resolve().parents[1] / "build.sh"

FAKE_CARGO = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import re
import sys

args = sys.argv[1:]
record = {"args": args}
Path(os.environ["MOCK_CARGO_LOG"]).write_text(json.dumps(record), encoding="utf-8")
if os.environ.get("MOCK_CARGO_FAIL"):
    sys.exit(23)
if os.environ.get("MOCK_CARGO_NO_ARTIFACT"):
    sys.exit(0)
target = args[args.index("--target") + 1]
if "--target-dir" in args:
    output = args[args.index("--target-dir") + 1]
elif os.environ.get("CARGO_TARGET_DIR"):
    output = os.environ["CARGO_TARGET_DIR"]
elif os.environ.get("CARGO_BUILD_TARGET_DIR"):
    output = os.environ["CARGO_BUILD_TARGET_DIR"]
else:
    config = Path(".cargo/config.toml")
    match = re.search(r'target-dir\s*=\s*"([^"]+)"', config.read_text()) if config.exists() else None
    output = match.group(1) if match else "target"
artifact = Path(output) / target / "release/pid_wrap"
artifact.parent.mkdir(parents=True, exist_ok=True)
artifact.write_bytes(b"fresh build\n")
'''


@unittest.skipUnless(BASH and POSIX_TOOLS, "Requires a POSIX Bash host; Windows does not launch Git Bash or WSL")
class CargoOutputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cargo-output-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Spaces and literal shell metacharacters must remain path characters.
        self.project = self.root / "project with spaces $(never-run)"
        self.project.mkdir()
        (self.project / "bin").mkdir()
        self.tools = self.root / "tools with spaces"
        self.tools.mkdir()
        cargo = self.tools / "cargo"
        cargo.write_text(textwrap.dedent(FAKE_CARGO), encoding="utf-8")
        cargo.chmod(0o755)
        self.toolchain = self.root / "ndk with spaces"
        self.toolchain.mkdir()
        self.target = "aarch64-linux-android"
        self.artifact = self.project / "target" / self.target / "release/pid_wrap"
        self.artifact.parent.mkdir(parents=True)
        self.packaged = self.project / "bin/pid_wrap_arm64"
        self.log = self.root / "cargo-argv.json"
        self.env = dict(os.environ)
        for key in ("CARGO_TARGET_DIR", "CARGO_BUILD_TARGET_DIR", "MOCK_CARGO_FAIL", "MOCK_CARGO_NO_ARTIFACT"):
            self.env.pop(key, None)
        self.env["PATH"] = str(self.tools) + os.pathsep + self.env.get("PATH", "")
        self.env["MOCK_CARGO_LOG"] = str(self.log)
        source = SOURCE.read_text(encoding="utf-8")
        match = re.search(r"(?ms)^compile_rust_binary\(\) \{.*?^\}", source)
        self.assertIsNotNone(match, "Could not locate compilation function")
        self.function = match.group(0)

    def run_function(self, checked=False, output="bin/pid_wrap_arm64"):
        call = 'compile_rust_binary "aarch64-linux-android" "clang-wrapper" "$3" "CARGO_TARGET_AARCH64_LINUX_ANDROID_LINKER"'
        if checked:
            # Bash disables errexit inside a function called by an if condition.
            # Explicit error propagation must still prevent stale artifact copies.
            call = "if " + call + '; then exit 0; else exit "$?"; fi'
        runner = 'set -e\nPROJECT_DIR="$1"\nTOOLCHAIN="$2"\n' + self.function + "\n" + call + "\n"
        return subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", runner, "cargo-output-test", str(self.project), str(self.toolchain), output],
            cwd=self.project, env=self.env, capture_output=True, text=True, timeout=10,
        )

    def test_relocation_settings_cannot_select_a_stale_artifact(self):
        for setting in ("CARGO_TARGET_DIR", "CARGO_BUILD_TARGET_DIR", "build.target-dir"):
            with self.subTest(setting=setting):
                self.artifact.write_bytes(b"stale build\n")
                self.packaged.unlink(missing_ok=True)
                alternate = self.root / (setting + " alternate with spaces")
                self.env.pop("CARGO_TARGET_DIR", None)
                self.env.pop("CARGO_BUILD_TARGET_DIR", None)
                config = self.project / ".cargo/config.toml"
                config.parent.mkdir(exist_ok=True)
                config.unlink(missing_ok=True)
                if setting == "build.target-dir":
                    config.write_text("[build]\ntarget-dir = " + json.dumps(str(alternate)) + "\n", encoding="utf-8")
                else:
                    self.env[setting] = str(alternate)
                result = self.run_function()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.packaged.read_bytes(), b"fresh build\n")
                self.assertFalse(alternate.exists(), "Cargo must use the explicitly selected directory")
                argv = json.loads(self.log.read_text(encoding="utf-8"))["args"]
                self.assertEqual(argv[argv.index("--target-dir") + 1], str(self.project / "target"))
                self.assertIn("--locked", argv)

    def test_compile_failure_never_copies_an_existing_artifact(self):
        self.artifact.write_bytes(b"stale build\n")
        self.env["MOCK_CARGO_FAIL"] = "1"
        for checked in (False, True):
            with self.subTest(checked=checked):
                result = self.run_function(checked=checked)
                self.assertEqual(result.returncode, 23, result.stderr)
                self.assertFalse(self.packaged.exists())

    def test_missing_artifact_returns_an_error(self):
        self.env["MOCK_CARGO_NO_ARTIFACT"] = "1"
        result = self.run_function(checked=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.packaged.exists())

    def test_copy_failure_is_not_hidden_by_completion_logging(self):
        result = self.run_function(checked=True, output="absent directory/pid_wrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.project / "absent directory").exists())


if __name__ == "__main__":
    unittest.main()
