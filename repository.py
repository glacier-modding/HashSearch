"""Build snapshot-scoped repository indexes, shared across identical payloads."""
from collections import defaultdict
import hashlib
import json
import re
from urllib.parse import quote

from dynamic import checked, read


GUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', re.I)
HASH = re.compile(r'[0-9a-f]{16}(?:\.[a-z0-9]{4})?', re.I)
RULES = [
    ('ModifierType', 'Modifier'), ('Parameter', 'Difficulty Parameter'),
    ('AmmoConfig', 'Magazine Config'), ('AmmoImpactEffect', 'Ammo Config'),
    ('PenetratesEnvironment', 'Ammo Behaviour'), ('DeathContext', 'Ammo Behaviour'),
]
TAIL = [
    ('Guids', 'Item List'), ('HeroDisguiseAvailable', 'Outfit'),
]


def category(row):
    """GlacierKit repository_patch.rs priority, then the preview's legacy rules."""
    if 'ItemType' in row:
        return 'Weapon' if 'PrimaryConfiguration' in row else 'Item'
    for key, name in [('OutfitVariationIndex', 'NPC'), ('IsHitmanSuit', 'Outfit'),
                      ('PersistentBoolId', 'Map Area')]:
        if key in row:
            return name
    if 'OnlineTraits' in row and row.keys() <= {'ID_', 'OnlineTraits', 'Features_'}:
        return 'Setpiece'
    for key, name in RULES:
        if key in row:
            return name
    if {'Name', 'Description', 'Image'} <= row.keys():
        return 'Mastery Item'
    if 'Piercing' in row:
        return 'Weapon Config'
    if 'Multiplier' in row:
        return 'Score Multiplier'
    if {'CommonName', 'Items'} <= row.keys():
        return 'Item Bundle'
    for key, name in TAIL:
        if key in row:
            return name
    if {'ItemHands', 'ItemSize'} <= row.keys():
        return 'Weapon' if row.get('Category') == 'Firearm' else 'Item'
    if 'Name' in row and str(row.get('Image')).lower().startswith(
            ('images/entrances/', 'images/stashpoints/')):
        return 'Mastery Item'
    if 'Thumbnail' in row or 'ThumbnailTexture' in row:
        return 'Thumbnail'
    return 'Unknown'


def label(row, kind):
    fields = ('CommonName', 'Name', 'Title', 'TokenID', 'Name_LOC', 'Description', 'ID_')
    name = next(row[k] for k in fields if isinstance(row.get(k), str) and row[k].strip())
    subtype = row.get('Category') or row.get('CheatGroup')
    if isinstance(subtype, str) and subtype != 'eCGNone' and not name.lstrip().startswith('('):
        prefix = re.sub(r'([a-z])([A-Z])', r'\1 \2', subtype.removeprefix('eCG'))
        if prefix != kind and not name.lower().startswith(prefix.lower()):
            return f'({prefix}) {name}'
    return name


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from strings(child)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def schema(db):
    db.executescript("""
        CREATE TABLE snapshots(id INTEGER PRIMARY KEY, content INTEGER, build INTEGER,
                               package INTEGER, game TEXT, source TEXT, archive TEXT);
        CREATE TABLE revisions(id INTEGER PRIMARY KEY, guid TEXT, name TEXT, category TEXT,
                               summary TEXT, body TEXT, images TEXT, hashes TEXT, available INTEGER);
        CREATE TABLE membership(content INTEGER, guid TEXT, revision INTEGER,
                                PRIMARY KEY(content,guid)) WITHOUT ROWID;
        CREATE TABLE refs(revision INTEGER, target TEXT,
                          PRIMARY KEY(revision,target)) WITHOUT ROWID;
        CREATE TABLE mappings(build INTEGER, path TEXT, hash TEXT, archive TEXT, gfxi TEXT, ores_hash TEXT,
                              PRIMARY KEY(build,path,hash,archive)) WITHOUT ROWID;
    """)


def sources(row, catalog):
    for build, package in row['sources']:
        info = checked(catalog['builds'], build)
        if package not in info['resourcePackages']:
            raise ValueError('Invalid repository package')
        yield build, package
    for local in row.get('dynamicBuildIds', []):
        build = catalog['dynamicBuildStart'] + local
        info = checked(catalog['builds'], build)
        if info['dynamicBuildId'] != local:
            raise ValueError('Invalid dynamic source')
        for package in info['resourcePackages']:
            yield build, package


def archive(catalog, package):
    return catalog['chunks'][catalog['packages'][package][0]]['name']


def import_snapshots(db, catalog, snapshots):
    snapshot_id = 0
    for content, row in enumerate(snapshots):
        match = db.execute(
            'SELECT members FROM resources JOIN package_sets ON sid=id '
            "WHERE type='REPO' AND hash=?", (row['hash'],)
        ).fetchone()
        if not match:
            raise ValueError('Missing REPO resource ' + row['hash'])
        members = set(json.loads(match[0]))
        found = False
        for build, package in sources(row, catalog):
            if package not in members:
                if 'dynamicBuildIds' in row:
                    continue
                raise ValueError('REPO source missing from package')
            info = catalog['builds'][build]
            game = catalog['versions'][info['versionId']][0]
            source = 'dynamic' if 'dynamicBuildId' in info else 'regular'
            db.execute('INSERT INTO snapshots VALUES (?,?,?,?,?,?,?)',
                       (snapshot_id, content, build, package, game, source, archive(catalog, package)))
            snapshot_id += 1
            found = True
        if not found:
            raise ValueError('Missing REPO source')


def import_images(db, root, catalog):
    groups = read(root, 'ores_sets')
    ores = read(root, 'ores')
    packages = {
        key: set(json.loads(members))
        for key, members in db.execute(
            "SELECT hash,members FROM resources JOIN package_sets ON sid=id WHERE type='ORES'"
        )
    }
    # Only link sources that Explorer can resolve within the same package.
    origins = []
    for row in ores:
        key = row.get('hash')
        members = packages.get(key, ())
        origins.append([(build, archive(catalog, package), key if package in members else None)
                        for build, package in sources(row, catalog)])
    paths = dict(db.execute("SELECT hash,path FROM resources WHERE type='GFXI'"))

    def records():
        for path, key, group in read(root, 'image_mappings'):
            gfxi = paths.get(key, '')
            if not gfxi:
                candidate = f'[assembly:/_pro/online/default/cloudstorage/resources/{path}].pc_gfx'
                digest = hashlib.md5(candidate.encode().lower()).hexdigest().upper()
                if '00' + digest[2:16] == key:
                    gfxi = candidate
            for index in checked(groups, group):
                for build, name, ores_hash in checked(origins, index):
                    yield build, path, key, name, gfxi, ores_hash

    # A conflicting source must not turn into an arbitrary direct link.
    db.executemany('''
        INSERT INTO mappings VALUES (?,?,?,?,?,?)
        ON CONFLICT(build,path,hash,archive) DO UPDATE SET ores_hash=NULL
        WHERE mappings.ores_hash IS NOT excluded.ores_hash
    ''', records())


def media_index(file):
    if not file:
        return {}
    result = {}
    for path in json.loads(file.read_bytes()).values():
        if path.startswith(('img/hitman3/', 'img/hitman2/')):
            game, suffix = path.split('/', 2)[1:]
            if game == 'hitman3' or 'images/' + suffix.lower() not in result:
                result['images/' + suffix.lower()] = 'https://media.hitmaps.com/' + quote(path)
    return result


def import_repository(db, root, catalog, media=None):
    schema(db)
    if not root.exists():
        return
    snapshots = read(root, 'repositories')
    groups = read(root, 'repository_sets')
    import_snapshots(db, catalog, snapshots)
    import_images(db, root, catalog)
    urls = media_index(media)
    catalog['repositoryMediaIndexed'] = bool(urls)
    for shard in sorted((root / 'entries').glob('*.json')):
        for guid, group, row in json.loads(shard.read_bytes()):
            row['ID_'] = guid
            guid = guid.lower()
            if not GUID.fullmatch(guid) or guid[:2] != shard.stem.lower():
                raise ValueError('Invalid repository GUID ' + guid)
            kind = category(row)
            name = label(row, kind)
            references, images, hashes = set(), {}, set()
            for value in strings(row):
                if GUID.fullmatch(value) and value.lower() != guid:
                    references.add(value.lower())
                if HASH.fullmatch(value):
                    hashes.add(value[:16].upper())
                path = value.lower().replace('\\', '/').lstrip('/')
                if path.startswith('images/'):
                    images[path] = urls.get(path)
            summary = ' '.join(map(str, (name, guid, kind, row.get('Category', ''),
                                         row.get('CheatGroup', ''))))
            revision = db.execute(
                'INSERT INTO revisions VALUES (NULL,?,?,?,?,?,?,?,?)',
                (guid, name, kind, summary.lower(), encode(row), encode(images),
                 encode(sorted(hashes)), any(images.values()))
            ).lastrowid
            for content in checked(groups, group):
                checked(snapshots, content)
                db.execute('INSERT INTO membership VALUES (?,?,?)', (content, guid, revision))
            db.executemany('INSERT INTO refs VALUES (?,?)',
                           ((revision, target) for target in references))

    db.executescript("""
        CREATE INDEX by_target ON refs(target,revision);
        CREATE INDEX by_revision ON membership(revision,content);
        CREATE INDEX by_guid ON membership(guid,content);
        CREATE INDEX by_image_hash ON mappings(build,hash,path);
        CREATE INDEX by_content ON snapshots(content);
    """)
    if db.execute('SELECT 1 FROM snapshots s WHERE NOT EXISTS '
                  '(SELECT 1 FROM membership m WHERE m.content=s.content)').fetchone():
        raise ValueError('Empty repository snapshot')
