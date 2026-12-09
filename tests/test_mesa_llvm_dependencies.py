"""Exercise the real build entrypoint without downloading or building packages."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build-single-package.sh"


class MesaLLVMDependenciesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "pkgbuild-patches.conf").write_text(
            (ROOT / "pkgbuild-patches.conf").read_text()
        )
        self.work = self.root / "work"
        self.work.mkdir()
        self.output = self.root / "output"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.captured = self.root / "captured-PKGBUILD"
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GITHUB_WORKSPACE": str(self.workspace),
            "WORK_DIR": str(self.work),
            "OUTPUT_DIR": str(self.output),
            "CAPTURED_PKGBUILD": str(self.captured),
            "SRCDEST": "",
        }
        # Git cannot access the network; checkout simulates a pinned recipe.
        self.write_command("git", '''
case "$1" in
    pull) ;;
    checkout) cp PKGBUILD.pinned PKGBUILD ;;
    *) exit 1 ;;
esac
''')
        self.write_command("pikaur", '''
[[ "$*" == "--noconfirm -S -P PKGBUILD" ]] || exit 1
bash -n PKGBUILD
cp PKGBUILD "$CAPTURED_PKGBUILD"
''')

    def write_command(self, name, source):
        command = self.bin / name
        command.write_text("#!/bin/bash\nset -e\n" + source)
        command.chmod(0o755)

    def run_build(self, package, recipe, pinned=None, mesa_commit=""):
        package_dir = self.work / package
        package_dir.mkdir(exist_ok=True)
        (package_dir / "PKGBUILD").write_text(recipe)
        if pinned is not None:
            (package_dir / "PKGBUILD.pinned").write_text(pinned)
            (self.workspace / "aur-pinned.conf").write_text(f"{package}=example-commit\n")
        result = subprocess.run(
            ["bash", str(SCRIPT), package, "aur"], env=dict(self.env, MESA_SOURCE_COMMIT=mesa_commit),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.captured.read_text()

    def test_current_and_future_sonames_use_makepkg_detection(self):
        for package in ("mesa-git", "lib32-mesa-git"):
            for abi in ("21.1-64", "22.1-64", "23.1-64", "24-64", "24.2-32"):
                for quote in ("'", '"'):
                    with self.subTest(package=package, abi=abi, quote=quote):
                        result = self.run_build(
                            package, f"depends=({quote}libLLVM.so={abi}{quote})\n"
                        )
                        self.assertEqual(result, f"depends=({quote}libLLVM.so{quote})\n")

    def test_unversioned_and_other_dependencies_are_unchanged(self):
        recipe = "depends=('libLLVM.so' 'lib32-llvm-libs' 'mesa-git' 'libOther.so=22.1-64')\n"
        for package in ("mesa-git", "lib32-mesa-git"):
            with self.subTest(package=package):
                self.assertEqual(self.run_build(package, recipe), recipe)

    def test_other_packages_keep_their_abi_requirement(self):
        recipe = "depends=('libLLVM.so=22.1-64')\n"
        self.assertEqual(self.run_build("unrelated-git", recipe), recipe)

    def test_normalization_happens_after_pinned_checkout(self):
        result = self.run_build(
            "mesa-git", "depends=('libLLVM.so=23.1-64')\n",
            pinned="depends=('libLLVM.so=21.1-64')\n",
        )
        self.assertEqual(result, "depends=('libLLVM.so')\n")

    def test_existing_meson_patch_is_preserved(self):
        recipe = "depends=('libLLVM.so=22.1-64')\nbuild() { meson setup mesa _build; }\n"
        result = self.run_build("mesa-git", recipe)
        self.assertEqual(
            result, "depends=('libLLVM.so')\nbuild() { meson setup mesa mesa/_build; }\n"
        )

    def test_shared_mesa_source_is_pinned_and_other_vcs_source_is_unchanged(self):
        commit = "6f23942285e" + "1" * 29
        for package in ("mesa-git", "lib32-mesa-git"):
            with self.subTest(package=package):
                recipe = (
                    "source=('mesa::git+https://gitlab.freedesktop.org/mesa/mesa.git#branch=main' "
                    "'other::git+https://example.invalid/other.git#branch=main')\n"
                    'pkgver() {\n    echo test-version\n}\n'
                )
                result = self.run_build(package, recipe, mesa_commit=commit)
                self.assertIn("mesa.git#commit=" + commit, result)
                self.assertIn("other.git#branch=main", result)
                self.assertIn(f"[[ $(git -C mesa rev-parse HEAD) == {commit} ]] || return 1", result)

    def test_shared_mesa_pin_fails_closed_for_unexpected_recipe(self):
        commit = "6f23942285e" + "1" * 29
        with self.assertRaisesRegex(AssertionError, "Unexpected Mesa VCS source entry"):
            self.run_build("mesa-git", "source=('https://example.invalid/mesa')\n", mesa_commit=commit)

    def test_no_fixed_llvm_version_remains_in_patch_rules(self):
        rules = (ROOT / "pkgbuild-patches.conf").read_text()
        self.assertNotIn("libLLVM.so=", rules)

    def test_mesa_srcdest_prefetch_uses_http1_and_retries_without_wiping_warm_cache(self):
        commit = "6f23942285e" + "1" * 29
        recipe = (
            "source=('mesa::git+https://gitlab.freedesktop.org/mesa/mesa.git#branch=main')\n"
            "pkgver() {\n    echo test-version\n}\n"
        )
        srcdest = self.root / "srcdest"
        log = self.root / "git.log"
        fail_file = self.root / "fail-count"
        self.write_command("sleep", "exit 0\n")
        self.write_command("git", f'''
echo "$*" >> "{log}"
case "$*" in
    "pull") exit 0 ;;
    *"config --get remote.origin.url")
        echo "https://gitlab.freedesktop.org/mesa/mesa.git"
        exit 0
        ;;
    *"cat-file -e {commit}^{{commit}}"*)
        if [ -f "$PWD/.has_commit" ] || [ -f "{srcdest}/mesa/.has_commit" ]; then
            exit 0
        fi
        exit 1
        ;;
    *"clone --origin=origin --mirror https://gitlab.freedesktop.org/mesa/mesa.git "*)
        mkdir -p "{srcdest}/mesa"
        touch "{srcdest}/mesa/HEAD" "{srcdest}/mesa/.has_commit"
        exit 0
        ;;
    *"fetch --all -p"*)
        count=0
        if [ -f "{fail_file}" ]; then
            count=$(cat "{fail_file}")
        fi
        if [ "$count" -lt 1 ]; then
            echo $((count + 1)) > "{fail_file}"
            exit 1
        fi
        touch "{srcdest}/mesa/.has_commit"
        exit 0
        ;;
esac
exit 1
''')
        package_dir = self.work / "lib32-mesa-git"
        package_dir.mkdir(exist_ok=True)
        (package_dir / "PKGBUILD").write_text(recipe)

        # Fresh SRCDEST clones mirror with HTTP/1.1.
        result = subprocess.run(
            ["bash", str(SCRIPT), "lib32-mesa-git", "aur"],
            env=dict(self.env, SRCDEST=str(srcdest), MESA_SOURCE_COMMIT=commit),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = log.read_text().splitlines()
        self.assertTrue(any("-c http.version=HTTP/1.1 clone --origin=origin --mirror https://gitlab.freedesktop.org/mesa/mesa.git" in line for line in calls), calls)

        # Warm mirror missing expected commit retries transient fetch without wiping cache.
        log.unlink()
        (srcdest / "mesa/.has_commit").unlink()
        (package_dir / "PKGBUILD").write_text(recipe)
        result = subprocess.run(
            ["bash", str(SCRIPT), "lib32-mesa-git", "aur"],
            env=dict(self.env, SRCDEST=str(srcdest), MESA_SOURCE_COMMIT=commit),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = log.read_text().splitlines()
        fetch_calls = [line for line in calls if "fetch --all -p" in line]
        self.assertEqual(len(fetch_calls), 2, calls)
        self.assertTrue(all("-c http.version=HTTP/1.1" in line for line in fetch_calls), fetch_calls)
        self.assertFalse(any("clone --origin=origin --mirror" in line for line in calls), calls)

    def test_container_and_workflow_wire_http1_and_srcdest(self):
        setup_env = (ROOT / "scripts" / "setup-archlinux-build-env.sh").read_text()
        self.assertIn("git config --system http.version HTTP/1.1", setup_env)
        container = (ROOT / "scripts" / "build-in-container.sh").read_text()
        self.assertIn("/etc/makepkg.conf", container)
        self.assertIn("SRCDEST=%q", container)
        workflow = (ROOT / ".github" / "workflows" / "build.yml").read_text()
        self.assertIn("git config --system http.version HTTP/1.1", workflow)
        self.assertIn('mv /tmp/makepkg-cache/mesa "$PACKAGE_SRCDEST/mesa"', workflow)


if __name__ == "__main__":
    unittest.main()