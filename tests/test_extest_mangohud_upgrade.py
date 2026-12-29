"""Validate the local overrides, version ordering inputs and staged output layout."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def run(*args, cwd=None, env=None):
    return subprocess.check_output(args, cwd=cwd, env=env, text=True).strip()


class ExtestMangoHudTests(unittest.TestCase):
    def test_local_overrides_replace_aur_inputs(self):
        active = (ROOT / 'aur.conf').read_text().splitlines()
        pins = (ROOT / 'aur-pinned.conf').read_text().splitlines()
        for pkg in ('extest', 'lib32-extest', 'mangohud-git'):
            self.assertNotIn(pkg, active)
            self.assertTrue((ROOT / 'local' / pkg / 'PKGBUILD').exists())
        self.assertFalse(any(p.startswith('extest=') for p in pins))

    def test_extest_pair_target_and_packaging(self):
        for pkg, target, lib in (
            ('extest', 'x86_64-unknown-linux-gnu', 'lib'),
            ('lib32-extest', 'i686-unknown-linux-gnu', 'lib32'),
        ):
            with self.subTest(pkg=pkg), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                source = work / 'extest-1.0.5'
                source.mkdir()
                (source / 'LICENSE').write_text('fixture')
                output = work / 'package'
                bin_dir = work / 'bin'
                bin_dir.mkdir()
                cargo = bin_dir / 'cargo'
                cargo.write_text('''#!/bin/bash
set -e
printf '%s\\n' "$*" >> "$CAPTURE"
if [[ $1 == build ]]; then
  [[ $* == *"--target $EXPECTED_TARGET"* ]]
  mkdir -p "target/$EXPECTED_TARGET/release"
  case "$EXPECTED_TARGET" in
    x86_64-*) bits=64 ;;
    i686-*) bits=32 ;;
    *) exit 2 ;;
  esac
  printf 'int placeholder(void){return 0;}' | gcc -m"$bits" -shared -nostdlib -x c - -o "target/$EXPECTED_TARGET/release/libextest.so"
fi
''')
                cargo.chmod(0o755)
                env = dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}',
                           EXPECTED_TARGET=target, CAPTURE=str(work / 'cargo.log'),
                           srcdir=tmp, pkgdir=str(output))
                recipe = ROOT / 'local' / pkg / 'PKGBUILD'
                run('bash', '-ec', 'source "$1"; prepare; build; package', 'bash', str(recipe),
                    cwd=work, env=env)
                log = (work / 'cargo.log').read_text()
                self.assertIn(f'fetch --locked --target {target}', log)
                self.assertIn(f'--target {target}', log.splitlines()[1])
                self.assertTrue((output / 'usr' / lib / 'libextest.so').is_file())
                self.assertEqual((output / 'usr/share/licenses' / pkg / 'LICENSE').read_text(),
                                 'fixture')
                self.assertFalse((output / 'usr' / ('lib32' if lib == 'lib' else 'lib') /
                                  'libextest.so').exists())

    def test_mangohud_pkgver_does_not_reset_at_prerelease_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'MangoHud'
            source.mkdir()
            run('git', 'init', '-q', cwd=source)
            run('git', 'config', 'user.name', 'Test', cwd=source)
            run('git', 'config', 'user.email', 'test@example.invalid', cwd=source)
            # Real upstream puts version on its own line.
            (source / 'meson.build').write_text("project('MangoHud',\n  version : 'v0.8.5-rc1',\n)\n")
            run('git', 'add', '.', cwd=source)
            run('git', 'commit', '-qm', 'rc1', cwd=source)
            run('git', 'tag', 'v0.8.5-rc1', cwd=source)
            recipe = ROOT / 'local/mangohud-git/PKGBUILD'
            version = lambda: run('bash', '-ec', 'source "$1"; pkgver', 'bash',
                                  str(recipe), cwd=tmp)
            first = version()
            run('git', 'commit', '-qm', 'rc2', '--allow-empty', cwd=source)
            run('git', 'tag', 'v0.8.5-rc2', cwd=source)
            second = version()
            run('git', 'commit', '-qm', 'next', '--allow-empty', cwd=source)
            third = version()
            self.assertRegex(first, r'^0\.8\.5\.r1\.g[0-9a-f]{7,}$')
            self.assertRegex(second, r'^0\.8\.5\.r2\.g[0-9a-f]{7,}$')
            self.assertRegex(third, r'^0\.8\.5\.r3\.g[0-9a-f]{7,}$')
            if shutil.which('vercmp'):
                self.assertEqual(run('vercmp', second, first), '1')
                self.assertEqual(run('vercmp', third, second), '1')
                self.assertEqual(run('vercmp', '0.8.5.r2860.gbfb6808-1',
                                     '0.8.5.r70.g986f73b-1'), '1')


if __name__ == '__main__':
    unittest.main()
