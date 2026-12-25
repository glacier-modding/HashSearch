"""Translate dynamic IDs into the catalog's build, chunk and package ID space."""
import json


def read(root, name):
    return json.loads((root / (name + '.json')).read_bytes())


def checked(rows, index):
    if type(index) is not int or not 0 <= index < len(rows):
        raise ValueError(f'Invalid dynamic index {index}')
    return rows[index]


def append_dynamic(root, catalog, sets):
    if not root.exists():
        return None

    packages = read(root, 'resource_packages')
    groups = read(root, 'resource_package_sets')
    offset = len(catalog['packages'])
    catalog['dynamicBuildStart'] = len(catalog['builds'])
    catalog['dynamicPackageStart'] = offset
    chunks = {}
    for archive, count in packages:
        if archive not in chunks:
            chunks[archive] = len(catalog['chunks'])
            catalog['chunks'].append(dict(name=archive, locationKey='dynamic'))
        catalog['packages'].append([chunks[archive], count, 0])

    for i, row in enumerate(read(root, 'builds')):
        game = row['game']
        if 'versionId' in row:
            if checked(catalog['versions'], row['versionId'])[0] != game:
                raise ValueError('Dynamic version game mismatch')
        else:
            row['versionId'] = len(catalog['versions'])
            catalog['versions'].append([game, 'Server ' + row['serverVersion']])
        for package in row['resourcePackages']:
            checked(packages, package)
        row['resourcePackages'] = [offset + n for n in row['resourcePackages']]
        catalog['builds'].append(dict(row, storefront='dynamic', dynamicBuildId=i))

    # A hash may occur in both families. Merge memberships without renumbering
    # regular sets or creating a second search result for the same resource.
    indexes = {tuple(group): i for i, group in enumerate(sets)}
    dynamic = {}
    for file in sorted((root / 'resources').glob('*.json')):
        regular = root.parent / 'resources' / file.name
        existing = json.loads(regular.read_bytes()) if regular.exists() else {}
        extra = dynamic[file.stem] = {}
        for key, group in json.loads(file.read_bytes()).items():
            members = checked(groups, group)
            if not members or len(set(members)) != len(members):
                raise ValueError('Malformed dynamic package set')
            for n in members:
                checked(packages, n)
            base = checked(sets, existing[key]) if key in existing else []
            combined = tuple(base + sorted(offset + n for n in members))
            if combined not in indexes:
                indexes[combined] = len(sets)
                sets.append(list(combined))
            extra[key] = indexes[combined]
    return dynamic
