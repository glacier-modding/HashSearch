"""Fetch HITMAPS file listings only. No images are downloaded or stored."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from urllib.parse import urlencode
from urllib.request import urlopen


FOLDERS = (
    'actors', 'unlockables', 'unlockables_override', 'entrances', 'stashpoints',
    'evergreen/mastery', 'unlockables_override_transparent', 'contracts/escalation',
    'unlockables_override/emotes', 'challenges',
)


def listing(directory):
    url = 'https://mediaapi.hitmaps.com/api/files?' + urlencode({'path': directory})
    try:
        with urlopen(url, timeout=12) as response:
            rows = json.load(response)
        return [row['fullPath'] for row in rows
                if row['fullPath'].startswith('img/' + directory + '/')]
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'No media listing for {directory}: {error}', file=sys.stderr)
        return []


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    folders = [game + '/' + folder for game in ('hitman3', 'hitman2') for folder in FOLDERS]
    with ThreadPoolExecutor(max_workers=3) as pool:
        index = {item[4:].lower(): item for rows in pool.map(listing, folders) for item in rows}
    args.output.write_text(json.dumps(index), encoding='utf-8')
    print(f'Indexed {len(index)} HITMAPS filenames')
