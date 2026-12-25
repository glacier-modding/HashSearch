"""Build SQLite from Hitman-Metadata and Hitman-Hashes."""
import argparse
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from dynamic import append_dynamic
from repository import import_repository


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def record(items, index):
    if type(index) is not int or not 0 <= index < len(items):
        raise ValueError(f'Invalid reference: {index}')
    return items[index]


def load_catalog(directory):
    def read(name):
        return json.loads((directory / f'{name}.json').read_bytes())

    versions = [
        [version['game'], version['version'] or 'Unversioned']
        for version in read('versions')
    ]
    targets = [
        [str(index), target['codename'], target['name'], target['location']]
        for index, target in enumerate(read('elusive_targets'))
    ]

    return {
        'versions': versions,
        'builds': read('builds'),
        'chunks': read('chunks'),
        'packages': read('resource_packages'),
        'locations': read('locations'),
        'stats': {},
        'targets': targets,
        'linked': [],
        'releases': read('releases'),
    }


def release_label(release, targets):
    for target_id in release.get('elusiveTargetIds', []):
        record(targets, target_id)

    label = 'v' + release['version']
    if release.get('variant'):
        label += ' (' + release['variant'].replace('.', ' ') + ')'

    date = release.get('releaseDate')
    if date and release.get('releaseDateUncertain'):
        date += ' ?'

    return [label, date, release.get('steamManifestId'), release.get('epicBuildVersion')]


def build_labels(build_id, build_info, game, version, releases, release_labels):
    labels = []
    for release_id in build_info.get('releaseIds', []):
        if record(releases, release_id)['game'] != game:
            raise ValueError(f'Wrong game for build {build_id}, release {release_id}')
        labels.append(release_labels[release_id])

    if version == 'Unversioned' and not labels:
        raise ValueError(f'Build {build_id} has no version or release')

    if 'ioiBuildId' in build_info:
        return [[f"v{version} (build {build_info['ioiBuildId']})", None]]

    return labels


def prepare_scopes(catalog):
    """Link builds to releases and expand each package into searchable locations."""
    releases = catalog['releases']
    release_labels = [release_label(release, catalog['targets']) for release in releases]
    package_games = [set() for _ in catalog['packages']]
    scopes = set()

    for build_id, build_info in enumerate(catalog['builds']):
        game, version = record(catalog['versions'], build_info['versionId'])
        labels = build_labels(build_id, build_info, game, version, releases, release_labels)
        catalog['linked'].append(labels)

        versions = [label[0].lstrip('v') for label in labels] or [version.lstrip('v')]
        storefront = build_info.get('storefront', 'internal')
        locations = catalog['locations'].get(game, {})

        for package_id in build_info['resourcePackages']:
            record(package_games, package_id).add(game)
            chunk_id = catalog['packages'][package_id][0]
            chunk = record(catalog['chunks'], chunk_id)
            location_key = chunk['locationKey']
            places = locations.get(location_key, {}).get('location', [])

            # Keep packages searchable even when no location has been identified.
            for release in versions:
                for place in places or ['']:
                    scopes.add((
                        package_id, build_id, game, storefront, release,
                        location_key or '', place, chunk['name'],
                        build_info.get('serverVersion', ''),
                    ))

    if not all(package_games):
        raise ValueError('Unreferenced package')

    return scopes, package_games


def create_schema(db):
    db.executescript("""
        PRAGMA user_version=3;
        PRAGMA page_size=8192;
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        PRAGMA cache_size=-98304;
        CREATE TABLE catalog(name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE scope(package INTEGER, build INTEGER, game TEXT, store TEXT,
                           version TEXT, location_key TEXT, location TEXT, archive TEXT,
                           server_version TEXT);
        CREATE TABLE package_sets(id INTEGER PRIMARY KEY, members TEXT NOT NULL, shared INTEGER);
        CREATE TABLE resources(type TEXT, hash TEXT, path TEXT NOT NULL, sid INTEGER NOT NULL,
                               dynamic INTEGER NOT NULL, PRIMARY KEY(type,hash)) WITHOUT ROWID;
    """)


def insert_package_sets(db, package_sets, package_games):
    for set_id, members in enumerate(package_sets):
        if not members or len(set(members)) != len(members) or min(members) < 0:
            raise ValueError(f'Invalid set {set_id}')

        games = set().union(*(record(package_games, member) for member in members))
        db.execute(
            'INSERT INTO package_sets VALUES (?, ?, ?)',
            (set_id, encode(members), len(games) > 1),
        )


def load_paths(file):
    if file.stem == 'DEL' or not file.exists():
        return {}

    return {
        item['hash']: (item.get('path') or '', bool(item.get('dynamicResource')))
        for item in json.loads(file.read_bytes())
    }


def insert_resource_type(db, file, paths, set_count, totals, dynamic_types):
    """Stream one type into SQLite so its lookup tables can be released together."""
    resource_type = file.stem
    if not re.fullmatch('[A-Z0-9]{4}|DEL', resource_type):
        raise ValueError(resource_type)

    resources = json.loads(file.read_bytes()) if file.exists() else {}
    extra = (dynamic_types or {}).get(resource_type, {})
    resources.update(extra)
    path_lookup = load_paths(paths / file.name)
    deleted = resource_type == 'DEL'
    known = 0

    def records():
        nonlocal known
        for resource_hash, set_id in resources.items():
            valid_hash = re.fullmatch('[A-F0-9]{16}', resource_hash)
            if not valid_hash or type(set_id) is not int or not 0 <= set_id < set_count:
                raise ValueError((resource_type, resource_hash, set_id))

            path, dynamic = path_lookup.get(resource_hash, ('', False))
            if dynamic_types is not None:
                dynamic = resource_hash in extra
            known += bool(path)
            totals[set_id, deleted] += 1
            yield resource_type, resource_hash, path, set_id, dynamic

    db.executemany('INSERT INTO resources VALUES (?, ?, ?, ?, ?)', records())
    return [len(resources), known]


def validate_counts(packages, package_sets, totals):
    # Each package records separate counts for present and deleted resources.
    counts = [[0, 0] for _ in packages]
    for (set_id, deleted), count in totals.items():
        for package_id in package_sets[set_id]:
            counts[package_id][deleted] += count

    if counts != [package[1:] for package in packages]:
        raise ValueError('Package counts do not match source')


def populate_database(db, directory, paths, catalog, package_sets, media=None):
    dynamic = append_dynamic(directory / 'dynamic', catalog, package_sets)
    scopes, package_games = prepare_scopes(catalog)
    db.executemany('INSERT INTO scope VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', sorted(scopes))
    insert_package_sets(db, package_sets, package_games)

    totals = Counter()
    stats = catalog['stats']
    files = set((directory / 'resources').glob('*.json'))
    for kind in dynamic or {}:
        files.add(directory / 'resources' / (kind + '.json'))
    for file in sorted(files):
        stats[file.stem] = insert_resource_type(
            db, file, paths, len(package_sets), totals, dynamic
        )

    if 'DEL' not in stats or not any(known for _, known in stats.values()):
        raise ValueError('Missing DEL metadata or no resource paths matched')
    validate_counts(catalog['packages'], package_sets, totals)

    db.execute('CREATE INDEX by_hash ON resources(hash)')
    import_repository(db, directory / 'repository', catalog, media)
    db.executemany(
        'INSERT INTO catalog VALUES (?, ?)',
        ((key, encode(value)) for key, value in catalog.items()),
    )
    return sum(totals.values())


def finalize_database(db):
    db.executescript("""
        CREATE INDEX by_set ON resources(sid);
        CREATE INDEX by_status ON resources(type,sid,path<>'');
        ANALYZE;
    """)

    if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
        raise ValueError('SQLite integrity check failed')


def build(data, dest, hashes, media=None):
    paths = hashes / 'paths'
    if not paths.is_dir():
        raise ValueError(f'Missing paths directory: {paths}')

    catalog = load_catalog(data)
    package_sets = json.loads((data / 'resource_package_sets.json').read_bytes())

    # Stage beside the destination so a failed import leaves the old database intact.
    destination = Path(dest).resolve()
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
        staging = Path(temp.name)

    try:
        with closing(sqlite3.connect(staging)) as db:
            create_schema(db)
            entries = populate_database(db, data, paths, catalog, package_sets, media)
            finalize_database(db)

        os.replace(staging, destination)
    finally:
        staging.unlink(missing_ok=True)

    print(
        f"Verified {entries} entries, {len(catalog['packages'])} packages, "
        f"{len(catalog['builds'])} builds"
    )


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('--metadata', type=Path, required=True)
    cli.add_argument('--hashes', type=Path, required=True)
    cli.add_argument('--output', type=Path, required=True)
    cli.add_argument('--media', type=Path, help='HITMAPS asset index')
    args = cli.parse_args()
    build(args.metadata, args.output, args.hashes, args.media)
