#!/usr/bin/env python3
"""Download a verified repository package set without deleting release history."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from urllib.parse import unquote


def fetch(url, destination, *, api_metadata=False):
    # HTTP/1.1 avoids curl 92 (HTTP/2 stream errors); failures remain visible.
    options = []
    kwargs = {}
    if api_metadata:
        # Only the fixed GitHub REST API metadata URL may receive credentials;
        # asset URLs are untrusted and must never receive the Actions token.
        if not url.startswith('https://api.github.com/repos/'):
            raise ValueError('Unexpected release metadata host')
        token = os.getenv('GH_TOKEN')
        if token:
            options = ['--header', '@-']
            kwargs['input'] = f'Authorization: Bearer {token}\n'.encode()
    subprocess.run([
        'curl', '--fail', '--show-error', '--silent', '--location', '--http1.1',
        '--retry', '4', '--retry-all-errors', '--retry-delay', '3',
        '--connect-timeout', '30', '--max-time', '1800',
        *options, url, '--output', str(destination),
    ], check=True, **kwargs)


def package_identity(filename):
    match = re.fullmatch(r'(.+?)-(?:(\d+)--)?([^-]+)-([^-]+)-([^-]+)\.pkg\.tar\.zst', filename)
    if not match or '/' in filename or '\\' in filename:
        raise ValueError(f'Invalid package filename: {filename}')
    name, epoch, version, release, arch = match.groups()
    return (name, arch), f'{epoch + ":" if epoch else ""}{version}-{release}'


MESA_GIT_PACKAGES = frozenset(('mesa-git', 'lib32-mesa-git'))
MESA_GIT_SOURCE = re.compile(r'(.+\.\d+)\.([0-9a-f]{7,40})\.[0-9a-f]{7}')


def mesa_git_revision(version):
    # AUR pkgver(): upstream version, commit count, short git SHA, patch digest.
    match = MESA_GIT_SOURCE.fullmatch(version.rsplit('-', 1)[0])
    if not match:
        return None
    # Patch digests and pkgrel need not be the same in the two recipes.
    return f'{match[1]}.{match[2]}'


def select_newer(selected, identity, asset, version):
    if identity in selected:
        previous, previous_version = selected[identity]
        comparison = int(subprocess.check_output(['vercmp', version, previous_version], text=True).strip())
        if comparison == 0 and unquote(asset['name']) != unquote(previous['name']):
            raise ValueError(f'Ambiguous equal versions: {asset["name"]}, {previous["name"]}')
        if comparison <= 0:
            return
    selected[identity] = (asset, version)


def latest_packages(assets):
    selected = {}
    mesa_revisions = {}
    mesa_arches = set()
    for asset in assets:
        filename = unquote(asset['name'])
        if not filename.endswith('.pkg.tar.zst'):
            continue
        identity, version = package_identity(filename)
        name, arch = identity
        if name in MESA_GIT_PACKAGES:
            mesa_arches.add(arch)
            revision = mesa_git_revision(version)
            if revision is None or not re.fullmatch(r'sha256:[0-9a-f]{64}', asset.get('digest') or ''):
                print(f'Skipping Mesa git asset without a recognized revision or digest: {filename}')
                continue
            select_newer(mesa_revisions.setdefault((arch, revision), {}), name, asset, version)
            continue
        select_newer(selected, identity, asset, version)

    # Only complete pairs are candidates: a single successful build can never
    # advance either pacman index, even on a full snapshot/rebuild.
    mesa_pairs = {}
    for (arch, revision), pair in sorted(mesa_revisions.items()):
        if pair.keys() != MESA_GIT_PACKAGES:
            print(f'Keeping unpaired Mesa git revision {revision} out of indexes ({arch})')
            continue
        select_newer(mesa_pairs, arch, *pair['mesa-git'])
    if missing := mesa_arches - mesa_pairs.keys():
        raise ValueError(f'No complete verified Mesa git pair for {sorted(missing)}; refusing to remove Mesa')
    for arch, (_, version) in mesa_pairs.items():
        selected.update({(name, arch): value for name, value in
                         mesa_revisions[arch, mesa_git_revision(version)].items()})
    if not selected:
        raise ValueError('Release has no eligible packages')
    return sorted((item[0] for item in selected.values()), key=lambda a: a['name'])


def database_entries(path):
    entries = {}
    with tarfile.open(path, 'r:*') as archive:
        for member in archive:
            if not member.isfile() or not member.name.endswith('/desc'):
                continue
            text = archive.extractfile(member).read().decode()
            fields = {}
            for block in text.strip().split('\n\n'):
                lines = block.splitlines()
                if len(lines) >= 2:
                    fields[lines[0].strip('%')] = lines[1]
            filename = fields['FILENAME']
            package_identity(filename)
            if filename in entries:
                raise ValueError(f'Duplicate database entry: {filename}')
            entries[filename] = fields
    if not entries:
        raise ValueError('Empty repository database')
    return entries


def matches_database(assets, entries, require_digest=True):
    by_name = {unquote(asset['name']): asset for asset in assets}
    if set(by_name) != set(entries):
        return False
    for name, entry in entries.items():
        asset = by_name[name]
        if int(entry['CSIZE']) != asset['size']:
            return False
        if (require_digest or asset.get('digest')) and asset.get('digest') != 'sha256:' + entry['SHA256SUM']:
            return False
    return True


def download_packages(assets, output, entries=None):
    output.mkdir(parents=True, exist_ok=True)
    names = {unquote(asset['name']) for asset in assets}
    # Never accidentally include an older local package in repo-add's glob.
    extras = {p.name for p in output.glob('*.pkg.tar.zst')} - names
    if extras:
        raise ValueError(f'Output contains unselected packages: {sorted(extras)}')
    for asset in assets:
        name = unquote(asset['name'])
        package_identity(name)
        expected = ('sha256:' + entries[name]['SHA256SUM']) if entries is not None else asset.get('digest')
        if not expected or not re.fullmatch(r'sha256:[0-9a-f]{64}', expected):
            raise ValueError(f'Missing trustworthy SHA256: {name}')
        print(f'Downloading {name}', flush=True)
        destination = output / name
        temporary = output / (name + '.part')
        try:
            fetch(asset['browser_download_url'], temporary)
            if temporary.stat().st_size != asset['size']:
                raise ValueError(f'Size mismatch: {name}')
            digest = hashlib.sha256()
            with temporary.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            if expected != 'sha256:' + digest.hexdigest():
                raise ValueError(f'SHA256 mismatch: {name}')
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


MANIFEST_FIELDS = ('id', 'size', 'digest', 'updated_at')
MANIFEST_REPORT_LIMIT = 20


def package_manifest(assets):
    # Index assets can change independently; only the package set is relevant here.
    return {a['name']: (a.get('id'), a['size'], a.get('digest'), a.get('updated_at'))
            for a in assets if unquote(a['name']).endswith('.pkg.tar.zst')}


def verify_package_manifest(before_assets, after_assets, selected):
    before = package_manifest(before_assets)
    after = package_manifest(after_assets)
    if before == after:
        return

    # Preserve the strict comparison of ALL package assets (including history).
    # Log bounded, deterministic names and field names, never URLs or credentials.
    selected_names = {unquote(a['name']) for a in selected}
    added = after.keys() - before.keys()
    removed = before.keys() - after.keys()
    changed = {name for name in before.keys() & after.keys() if before[name] != after[name]}
    print(f'Release manifest difference: added={len(added)} removed={len(removed)} changed={len(changed)}',
          flush=True)
    rows = sorted(added | removed | changed)
    for name in rows[:MANIFEST_REPORT_LIMIT]:
        membership = 'yes' if unquote(name) in selected_names else 'no'
        if name in added:
            detail = 'added'
        elif name in removed:
            detail = 'removed'
        else:
            fields = ','.join(field for field, old, new in zip(MANIFEST_FIELDS, before[name], after[name])
                              if old != new)
            detail = f'changed={fields}'
        print(f'  {json.dumps(name)} selected={membership} {detail}', flush=True)
    if len(rows) > MANIFEST_REPORT_LIMIT:
        print(f'  ... {len(rows) - MANIFEST_REPORT_LIMIT} more differing package assets', flush=True)
    raise ValueError('Release packages changed during download; refusing to publish')


def release_assets(url):
    with tempfile.TemporaryDirectory() as directory:
        metadata = Path(directory) / 'release.json'
        fetch(url, metadata, api_metadata=True)
        document = json.loads(metadata.read_text())
        assets = document.get('assets') if isinstance(document, dict) else None
        if not isinstance(assets, list) or not assets:
            raise ValueError('Release metadata has no assets')
        if any(not isinstance(asset, dict) or not isinstance(asset.get('name'), str)
               or not asset['name'] for asset in assets):
            raise ValueError('Invalid release asset metadata')
        return assets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository')
    parser.add_argument('--tag', default='latest')
    parser.add_argument('--output', type=Path, default=Path('output'))
    parser.add_argument('--database', type=Path, help='Download exactly this database package set')
    parser.add_argument('--check-database', type=Path, help='Check database against selected latest versions; no package downloads')
    parser.add_argument('--count-assets', action='store_true', help='Count all package assets, including retained history; metadata only')
    args = parser.parse_args()
    if args.count_assets and (args.database or args.check_database):
        parser.error('--count-assets cannot be combined with database modes')
    url = f'https://api.github.com/repos/{args.repository}/releases/tags/{args.tag}'
    assets = release_assets(url)
    if args.count_assets:
        count = sum(asset['name'].endswith('.pkg.tar.zst') for asset in assets)
        if not count:
            raise ValueError('Release has no package assets')
        print(count)
        return
    if args.database:
        entries = database_entries(args.database)
        selected = [a for a in assets if unquote(a['name']) in entries]
        if not matches_database(selected, entries, require_digest=False):
            raise ValueError('Release assets do not match snapshot database')
    else:
        entries = None
        selected = latest_packages(assets)
    if args.check_database:
        if not matches_database(selected, database_entries(args.check_database)):
            raise SystemExit(1)
    else:
        download_packages(selected, args.output, entries)
        verify_package_manifest(assets, release_assets(url), selected)
        print(f'Verified {len(selected)} packages; all release history retained')


if __name__ == '__main__':
    main()
