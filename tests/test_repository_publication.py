"""Offline regression tests for non-destructive repository publication."""
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('download_release_packages', ROOT / 'scripts/download-release-packages.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def asset(name, data=b'package'):
    return {'name': name, 'size': len(data), 'digest': 'sha256:' + hashlib.sha256(data).hexdigest(),
            'browser_download_url': 'https://example.invalid/' + name}


class PackageSetTests(unittest.TestCase):
    def test_names_and_epoch(self):
        for filename, identity, version in [
            ('lib32-mesa-git-27.0_devel.1-1-x86_64.pkg.tar.zst', ('lib32-mesa-git', 'x86_64'), '27.0_devel.1-1'),
            ('foo-bar-2--1.0-1.2-any.pkg.tar.zst', ('foo-bar', 'any'), '2:1.0-1.2'),
        ]:
            self.assertEqual(module.package_identity(filename), (identity, version))
        with self.assertRaises(ValueError):
            module.package_identity('../foo-1-1-any.pkg.tar.zst')

    def test_latest_uses_arch_version_comparator_and_retains_assets(self):
        assets = [asset('foo-1.0-1-any.pkg.tar.zst'), asset('foo-2--0.5-1-any.pkg.tar.zst'),
                  asset('bar-1-1-x86_64.pkg.tar.zst')]
        original = json.dumps(assets)
        with patch.object(module.subprocess, 'check_output', return_value='1\n') as compare:
            selected = module.latest_packages(assets)
        compare.assert_called_once_with(['vercmp', '2:0.5-1', '1.0-1'], text=True)
        self.assertEqual({a['name'] for a in selected}, {assets[1]['name'], assets[2]['name']})
        self.assertEqual(json.dumps(assets), original)

    def test_check_ignores_history_only_after_selection(self):
        new = asset('foo-2-1-any.pkg.tar.zst')
        entries = {new['name']: {'CSIZE': str(new['size']), 'SHA256SUM': new['digest'][7:]}}
        self.assertTrue(module.matches_database([new], entries))
        self.assertFalse(module.matches_database([], entries))
        self.assertFalse(module.matches_database([dict(new, size=999)], entries))
        self.assertFalse(module.matches_database([dict(new, digest='sha256:wrong')], entries))

    def test_partial_or_wrong_download_never_becomes_package(self):
        for data in (b'bad', b'PACKAGE'):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)
                item = asset('foo-1-1-any.pkg.tar.zst')
                def fetch(url, path):
                    path.write_bytes(data)
                with patch.object(module, 'fetch', side_effect=fetch), self.assertRaises(ValueError):
                    module.download_packages([item], output)
                self.assertEqual(list(output.iterdir()), [])

    def test_success_and_local_extra_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            item = asset('foo-1-1-any.pkg.tar.zst')
            with patch.object(module, 'fetch', side_effect=lambda url, path: path.write_bytes(b'package')):
                module.download_packages([item], output)
            self.assertEqual((output / item['name']).read_bytes(), b'package')
            (output / 'foo-0-1-any.pkg.tar.zst').touch()
            with patch.object(module, 'fetch') as fetch, self.assertRaises(ValueError):
                module.download_packages([item], output)
            fetch.assert_not_called()

    def test_curl_failure_is_not_swallowed(self):
        with patch.object(module.subprocess, 'run', side_effect=subprocess.CalledProcessError(92, 'curl')) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                module.fetch('https://example.invalid/pkg', Path('/tmp/unused'))
        args = run.call_args.args[0]
        for option in ('--fail', '--show-error', '--http1.1', '--retry-all-errors'):
            self.assertIn(option, args)
        self.assertTrue(run.call_args.kwargs['check'])

    def test_metadata_token_only_for_github_api_and_never_assets(self):
        with patch.dict(os.environ, {'GH_TOKEN': 'fixture-secret'}), \
                patch.object(module.subprocess, 'run') as run:
            module.fetch('https://api.github.com/repos/owner/repo/releases/tags/latest',
                         Path('/tmp/unused'), api_metadata=True)
            self.assertIn('--header', run.call_args.args[0])
            self.assertNotIn('fixture-secret', ' '.join(run.call_args.args[0]))
            self.assertEqual(run.call_args.kwargs['input'], b'Authorization: Bearer fixture-secret\n')
            module.fetch('https://example.invalid/pkg', Path('/tmp/unused'))
            self.assertNotIn('--header', run.call_args.args[0])
            self.assertNotIn('input', run.call_args.kwargs)
            with self.assertRaisesRegex(ValueError, 'Unexpected release metadata host'):
                module.fetch('https://api.github.com.evil.invalid/repos/owner/repo',
                             Path('/tmp/unused'), api_metadata=True)

    def test_count_assets_counts_history_without_downloading(self):
        fixtures = [asset('foo-1-1-any.pkg.tar.zst'), asset('foo-2-1-any.pkg.tar.zst'),
                    asset('skorion.db.tar.gz')]
        with patch('sys.argv', ['download-release-packages.py', 'owner/repo', '--count-assets']), \
                patch.object(module, 'fetch', side_effect=lambda url, path, **kw:
                             path.write_text(json.dumps({'assets': fixtures}))) as fetch, \
                redirect_stdout(io.StringIO()) as output:
            module.main()
        self.assertEqual(output.getvalue(), '2\n')
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fetch.call_args.args[0], 'https://api.github.com/repos/owner/repo/releases/tags/latest')
        self.assertEqual(fetch.call_args.kwargs, {'api_metadata': True})

    def test_count_assets_refuses_incomplete_metadata(self):
        for document in ({'message': 'API rate limit exceeded'}, {'assets': None}, {'assets': []},
                         {'assets': [{}]}, {'assets': [{'name': None}]},
                         {'assets': [{'name': 'skorion.db'}]}, []):
            with self.subTest(document=document), \
                    patch('sys.argv', ['download-release-packages.py', 'owner/repo', '--count-assets']), \
                    patch.object(module, 'fetch', side_effect=lambda url, path, **kw:
                                 path.write_text(json.dumps(document))), \
                    redirect_stdout(io.StringIO()) as output, self.assertRaises(ValueError):
                module.main()
            self.assertEqual(output.getvalue(), '')

    def test_count_assets_propagates_http_failure(self):
        with patch('sys.argv', ['download-release-packages.py', 'owner/repo', '--count-assets']), \
                patch.object(module, 'fetch', side_effect=subprocess.CalledProcessError(22, 'curl')), \
                redirect_stdout(io.StringIO()) as output, self.assertRaises(subprocess.CalledProcessError):
            module.main()
        self.assertEqual(output.getvalue(), '')

    def test_snapshot_digest_comes_from_database(self):
        with tempfile.TemporaryDirectory() as directory:
            item = asset('foo-1-1-any.pkg.tar.zst')
            with patch.object(module, 'fetch', side_effect=lambda url, path: path.write_bytes(b'package')):
                with self.assertRaises(ValueError):
                    module.download_packages([item], Path(directory), {item['name']: {'SHA256SUM': 'bad'}})

    def test_missing_digest_fails_before_download(self):
        with tempfile.TemporaryDirectory() as directory:
            item = dict(asset('foo-1-1-any.pkg.tar.zst'), digest=None)
            with patch.object(module, 'fetch') as fetch, self.assertRaisesRegex(ValueError, 'Missing trustworthy'):
                module.download_packages([item], Path(directory))
            fetch.assert_not_called()

    def test_database_can_supply_missing_asset_digest(self):
        item = dict(asset('foo-1-1-any.pkg.tar.zst'), digest=None)
        entries = {item['name']: {'CSIZE': str(item['size']), 'SHA256SUM': hashlib.sha256(b'package').hexdigest()}}
        self.assertFalse(module.matches_database([item], entries))
        self.assertTrue(module.matches_database([item], entries, require_digest=False))
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(module, 'fetch', side_effect=lambda url, path: path.write_bytes(b'package')):
                module.download_packages([item], Path(directory), entries)
            self.assertEqual((Path(directory) / item['name']).read_bytes(), b'package')

    def test_download_failure_leaves_no_usable_package(self):
        with tempfile.TemporaryDirectory() as directory:
            def fail(url, path):
                path.write_bytes(b'partial')
                raise subprocess.CalledProcessError(92, 'curl')
            with patch.object(module, 'fetch', side_effect=fail), self.assertRaises(subprocess.CalledProcessError):
                module.download_packages([asset('foo-1-1-any.pkg.tar.zst')], Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])


class ManifestGuardTests(unittest.TestCase):
    def test_only_index_metadata_changes_are_ignored(self):
        package = asset('foo-1-1-any.pkg.tar.zst')
        before = [package, asset('skorion.db')]
        after = [asset('skorion.files'), package, asset('skorion.db', b'new-index')]
        with redirect_stdout(io.StringIO()) as output:
            module.verify_package_manifest(before, after, [package])
        self.assertEqual(output.getvalue(), '')

    def test_reports_added_removed_changed_and_selection(self):
        realtek = dict(asset('rtl88x2bu-dkms-git-5.13.1.r228.dbbd779-1-x86_64.pkg.tar.zst'),
                       id=42, updated_at='old')
        historical = dict(asset('foo-0-1-any.pkg.tar.zst'), id=10)
        removed = asset('bar-1-1-any.pkg.tar.zst')
        added = asset('baz-1-1-any.pkg.tar.zst')
        before = [realtek, historical, removed]
        after = [dict(realtek, id=43, updated_at='new'), dict(historical, size=0, digest=None), added]
        with redirect_stdout(io.StringIO()) as output, self.assertRaisesRegex(
                ValueError, 'Release packages changed during download; refusing to publish'):
            module.verify_package_manifest(before, after, [realtek, removed])
        log = output.getvalue()
        self.assertIn('added=1 removed=1 changed=2', log)
        self.assertIn(f'"{realtek["name"]}" selected=yes changed=id,updated_at', log)
        self.assertIn(f'"{historical["name"]}" selected=no changed=size,digest', log)
        self.assertIn(f'"{removed["name"]}" selected=yes removed', log)
        self.assertIn(f'"{added["name"]}" selected=no added', log)
        self.assertNotIn('https://', log)

    def test_report_is_bounded_and_sorted(self):
        packages = [asset(f'foo-{index:02d}-1-any.pkg.tar.zst') for index in range(25)]
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(ValueError):
            module.verify_package_manifest([], list(reversed(packages)), [])
        log = output.getvalue()
        self.assertIn('added=25 removed=0 changed=0', log)
        for package in packages[:20]:
            self.assertIn(package['name'], log)
        for package in packages[20:]:
            self.assertNotIn(package['name'], log)
        self.assertIn('5 more differing package assets', log)

    def test_main_still_refuses_modified_history_after_verified_download(self):
        selected = asset('foo-1-1-any.pkg.tar.zst')
        history = dict(asset('foo-0-1-any.pkg.tar.zst'), id=10)
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / 'skorion.db.tar.gz'
            output = Path(directory) / 'output'
            # Exercise the dated-snapshot entry point, including DB selection and
            # real payload hash verification; only the network is mocked.
            data = (f'%FILENAME%\n{selected["name"]}\n\n%CSIZE%\n{selected["size"]}\n\n'
                    f'%SHA256SUM%\n{selected["digest"][7:]}\n').encode()
            with tarfile.open(database_path, 'w:gz') as archive:
                member = tarfile.TarInfo('foo-1/desc')
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            argv = ['download-release-packages.py', 'owner/repo', '--database', str(database_path),
                    '--output', str(output)]
            with patch('sys.argv', argv), patch.object(module, 'release_assets', side_effect=[
                    [selected, history], [selected, dict(history, id=11)]]), patch.object(
                    module, 'fetch', side_effect=lambda url, path: path.write_bytes(b'package')), \
                    redirect_stdout(io.StringIO()) as log, self.assertRaisesRegex(ValueError, 'refusing to publish'):
                module.main()
            self.assertEqual((output / selected['name']).read_bytes(), b'package')
            self.assertIn('selected=no changed=id', log.getvalue())
            self.assertNotIn('Verified 1 packages', log.getvalue())


class IncrementalIndexTests(unittest.TestCase):
    def test_failed_or_corrupt_download_cannot_truncate_index(self):
        for scenario in ('network', 'corrupt', 'one_missing', 'success', 'both_missing'):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                binary = root / 'bin'
                binary.mkdir()
                (root / 'output').mkdir()
                (root / 'output' / 'new-1-1-any.pkg.tar.zst').touch()
                with tarfile.open(root / 'fixture.tar.gz', 'w:gz') as archive:
                    data = b'existing index entry'
                    member = tarfile.TarInfo('existing-1/desc')
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
                scripts = {
                    'pacman': '#!/bin/sh\nexit 0\n',
                    'curl': """#!/bin/sh
while [ "$#" -gt 0 ]; do
  if [ "$1" = '-o' ]; then shift; output="$1"; fi
  shift
done
case "$SCENARIO:${output##*/}" in
  network:*) printf 503; exit 22;;
  corrupt:*) printf broken > "$output"; printf 200;;
  one_missing:skorion.files.tar.gz|both_missing:*) printf 404; exit 22;;
  *) cp fixture.tar.gz "$output"; printf 200;;
esac
""",
                    'repo-add': """#!/bin/sh
if [ "$SCENARIO" = success ]; then
  test -f skorion.db.tar.gz && test -f skorion.files.tar.gz || exit 10
fi
touch "$CALL_MARKER"
""",
                }
                for name, text in scripts.items():
                    path = binary / name
                    path.write_text(text)
                    path.chmod(0o755)
                env = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ['PATH'],
                           SCENARIO=scenario, CALL_MARKER=str(root / 'repo-add-called'))
                result = subprocess.run(['bash', str(ROOT / 'scripts/update-repo-database.sh'), 'owner/repo'],
                                        cwd=root, env=env, capture_output=True, text=True)
                expected_success = scenario == 'success'  # Missing indexes require explicit recovery.
                self.assertEqual(result.returncode == 0, expected_success, result.stdout + result.stderr)
                self.assertEqual((root / 'repo-add-called').exists(), expected_success)


class PublicationWorkflowTests(unittest.TestCase):
    def test_automatic_workflow_never_deletes_old_assets(self):
        text = (ROOT / '.github/workflows/build.yml').read_text()
        self.assertNotIn('clean-old-assets.sh', text)
        self.assertNotIn('curl -sL', text)
        self.assertIn('--database output/skorion.db.tar.gz', text)
        self.assertIn('--check-database output/skorion.db.tar.gz', text)
        document = yaml.load(text, Loader=yaml.BaseLoader)
        self.assertEqual(document['concurrency']['cancel-in-progress'], 'false')

    def test_publish_count_reuses_authenticated_metadata_fetch(self):
        document = yaml.load((ROOT / '.github/workflows/build.yml').read_text(), Loader=yaml.BaseLoader)
        step = next(step for step in document['jobs']['release']['steps']
                    if step.get('name') == 'Get package count from latest release')
        self.assertEqual(step['env']['GH_TOKEN'], '${{ secrets.GITHUB_TOKEN }}')
        self.assertIn('scripts/download-release-packages.py "$GITHUB_REPOSITORY" --count-assets', step['run'])
        self.assertNotIn('curl', step['run'])
        self.assertNotIn('if', step)

    def test_snapshot_index_collection_and_release_are_exact(self):
        document = yaml.load((ROOT / '.github/workflows/build.yml').read_text(), Loader=yaml.BaseLoader)
        steps = {step['name']: step for job in document['jobs'].values() for step in job['steps']
                 if 'name' in step}
        collect = steps['Upload database artifacts (snapshot mode)']['with']
        publish = steps['Update latest release database (snapshot mode)']['with']
        repair = steps['Upload complete database and metadata']['with']
        expected = {'output/skorion.db', 'output/skorion.db.tar.gz',
                    'output/skorion.files', 'output/skorion.files.tar.gz'}
        self.assertEqual(collect['if-no-files-found'], 'error')
        self.assertEqual(publish['fail_on_unmatched_files'], 'true')
        self.assertEqual(repair['fail_on_unmatched_files'], 'true')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'output').mkdir()
            for name in expected | {
                'output/rtl88x2bu-dkms-git-5.13.1.r228.dbbd779-1-x86_64.pkg.tar.zst',
                'output/foo-1.files123-1-any.pkg.tar.zst', 'output/skorion.db.backup',
            }:
                (root / name).touch()
            for patterns in (collect['path'], publish['files'], repair['files']):
                self.assertEqual(set(patterns.splitlines()), expected)
                matched = {str(path.relative_to(root)) for pattern in patterns.splitlines()
                           for path in root.glob(pattern)}
                self.assertEqual(matched, expected)

    def test_snapshot_generation_refuses_missing_or_empty_index(self):
        document = yaml.load((ROOT / '.github/workflows/build.yml').read_text(), Loader=yaml.BaseLoader)
        step = next(step for step in document['jobs']['generate-snapshot']['steps']
                    if step.get('name') == 'Generate repository database')
        # Run the real workflow step against a fake generator in an empty fixture.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'scripts').mkdir()
            (root / 'output').mkdir()
            (root / 'scripts/generate-repo.sh').write_text('#!/bin/bash\nexit 0\n')
            names = ('skorion.db', 'skorion.db.tar.gz', 'skorion.files', 'skorion.files.tar.gz')
            for name in names:
                (root / 'output' / name).write_bytes(b'index')
            for name in names:
                path = root / 'output' / name
                for empty in (False, True):
                    if empty:
                        path.write_bytes(b"")
                    else:
                        path.unlink()
                    result = subprocess.run(['bash', '-e', '-c', step['run']], cwd=root,
                                            capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name, result.stderr)
                    path.write_bytes(b'index')
            subprocess.run(['bash', '-e', '-c', step['run']], cwd=root, check=True)

    def test_manual_cleanup_defaults_to_read_only(self):
        document = yaml.load((ROOT / '.github/workflows/cleanup-duplicates.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(document['on']['workflow_dispatch']['inputs']['dry_run']['default'], 'true')

    def test_database_container_full_upgrade(self):
        text = (ROOT / 'scripts/update-repo-database.sh').read_text()
        self.assertIn('pacman -Syu --noconfirm pacman-contrib curl', text)
        self.assertNotIn('pacman -Sy --', text)

    def test_manual_validation_has_empty_build_matrix(self):
        text = (ROOT / '.github/workflows/validate.yml').read_text()
        self.assertIn('workflow_dispatch:', text)
        self.assertIn("matrix='[]'", text)
        self.assertIn('if [ -n "$PR_BASE_SHA" ]; then', text)


if __name__ == '__main__':
    unittest.main()
