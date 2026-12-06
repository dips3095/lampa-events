"""Verify what GitHub Pages serves, rather than only the deployment status."""
import argparse
from hashlib import sha256
from pathlib import Path
import time
from urllib.parse import urlsplit

import requests


def verify_pages(base_url, candidate, *, attempts=10, delay=12, get=requests.get, sleep=time.sleep):
    url = urlsplit(base_url or '')
    if url.scheme != 'https' or not url.netloc or url.query or url.fragment:
        raise ValueError('Missing or invalid HTTPS Pages URL')
    catalog_url = base_url.rstrip('/') + '/data/catalog.json'
    expected = sha256(candidate).hexdigest()
    for attempt in range(1, attempts + 1):
        try:
            response = get(catalog_url, timeout=(5, 10), headers={'Cache-Control': 'no-cache'})
            if response.status_code == 200 and sha256(response.content).hexdigest() == expected:
                print(f'Public catalog verified: SHA-256 {expected}', flush=True)
                return
            last = 'HTTP 200 served a different catalog' if response.status_code == 200 else f'HTTP {response.status_code}'
        except requests.RequestException as error:
            last = type(error).__name__
        print(f'Public catalog verification {attempt}/{attempts}: {last}', flush=True)
        if attempt < attempts:
            sleep(delay)
    raise RuntimeError(f'Pages reported deployment success, but the public catalog did not match: {last}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('page_url')
    parser.add_argument('candidate', type=Path)
    args = parser.parse_args()
    verify_pages(args.page_url, args.candidate.read_bytes())
