"""Fetch HITMAPS file listings only. No images are downloaded or stored."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from urllib.parse import urlencode
import subprocess


FOLDERS = (
    'actors', 'unlockables', 'unlockables_override', 'entrances', 'stashpoints',
    'evergreen/mastery', 'unlockables_override_transparent', 'contracts/escalation',
    'challenges',
)


def listing(directory):
    url = 'https://mediaapi.hitmaps.com/api/files?' + urlencode({'path': directory})
    try:
        response = subprocess.check_output([
            'curl', '-q', '-fsS', '--connect-timeout', '4', '--max-time', '12',
            '--max-filesize', '16777216', url,
        ])
        rows = json.loads(response)
        return [row['fullPath'] for row in rows
                if row['fullPath'].startswith('img/' + directory + '/')]
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError) as error:
        print(f'No media listing for {directory}: {error}', file=sys.stderr)
        return []


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    folders = [game + '/' + folder for game in ('hitman3', 'hitman2') for folder in FOLDERS
               if (game, folder) != ('hitman2', 'evergreen/mastery')]
    with ThreadPoolExecutor(max_workers=3) as pool:
        index = {item[4:].lower(): item for rows in pool.map(listing, folders) for item in rows}
    if not index:
        print('No bundled image URLs. HashSearch will retry at runtime.', file=sys.stderr)
    args.output.write_text(json.dumps(index), encoding='utf-8')
    print(f'Indexed {len(index)} HITMAPS filenames')
