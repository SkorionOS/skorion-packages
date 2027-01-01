"""Exercise the container bootstrap with a fake pacman, never touching host /etc."""

from pathlib import Path
import subprocess
import tempfile
import unittest


SETUP = Path(__file__).resolve().parents[1] / "scripts/setup-archlinux-build-env.sh"
NOT_FOUND = "error: failed retrieving file 'skorion.db' from github.com : The requested URL returned error: 404"
SUMMARY = "error: failed to synchronize all databases (failed to retrieve some files)"


class BuildDatabaseSyncTests(unittest.TestCase):
    def run_setup(self, failures, error=NOT_FOUND):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "etc/gnupg").mkdir(parents=True)
            # Use only stubs for external commands, including the package installer.
            for name, body in {
                "mkdir": "true", "sed": "true", "pacman-key": "true",
                "git": "true", "useradd": "true", "sudo": "true", "chown": "true",
                "sleep": 'echo "wait $1" >> calls',
                "pacman": """
echo "$*" >> calls
if [[ "$*" == -Sy ]]; then
    read -r remaining < remaining
    if (( remaining > 0 )); then
        echo "$((remaining - 1))" > remaining
        printf '%s\\n' "$ERROR" "$SUMMARY" >&2
        exit 7
    fi
fi
""",
            }.items():
                path = root / name
                path.write_text("#!/bin/bash\n" + body + "\n")
                path.chmod(0o755)
            (root / "remaining").write_text(f"{failures}\n")
            result = subprocess.run(
                ["/bin/bash", "-s", "--", "lib32-mesa-git"],
                input=SETUP.read_text().replace("/etc/", "./etc/"),
                cwd=root, env={"PATH": tmp, "ERROR": error, "SUMMARY": SUMMARY},
                capture_output=True, text=True, timeout=5,
            )
            return result, (root / "calls").read_text().splitlines()

    def test_sync_before_any_package_changes(self):
        for failures in (0, 1, 4):
            with self.subTest(failures=failures):
                result, calls = self.run_setup(failures)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr.count(NOT_FOUND), failures)
                expected = ["-Sy"]
                for delay in (2, 4, 8, 16)[:failures]:
                    expected.extend([f"wait {delay}", "-Sy"])
                self.assertEqual(calls[:len(expected)], expected)
                self.assertTrue(calls[len(expected)].startswith("-Rnsdd "))
                self.assertEqual(calls.count("-Su --noconfirm"), 1)
                self.assertIn("mesa-git", calls[-1].split())

    def test_persistent_404_stops_before_removal_or_upgrade(self):
        result, calls = self.run_setup(5)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(calls, ["-Sy", "wait 2", "-Sy", "wait 4", "-Sy",
                                 "wait 8", "-Sy", "wait 16", "-Sy"])

    def test_unrelated_or_mixed_errors_stop_immediately(self):
        for error in (NOT_FOUND.replace("skorion.db", "core.db"),
                      NOT_FOUND.replace("404", "403"), "error: invalid signature",
                      NOT_FOUND + "\nerror: invalid signature"):
            with self.subTest(error=error):
                result, calls = self.run_setup(1, error)
                self.assertEqual(result.returncode, 7)
                self.assertIn(error, result.stderr)
                self.assertEqual(calls, ["-Sy"])
