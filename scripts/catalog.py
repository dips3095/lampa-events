"""Build a spoiler-free catalog. Raw HTML stays in the private build cache."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
import unicodedata
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = 'https://www.sherdog.com/organizations/Ultimate-Fighting-Championship-UFC-2'
REFERENCE = 'https://en.wikipedia.org/wiki/List_of_UFC_events'
START_YEAR = 2010
START_DATE = f'{START_YEAR}-01-01'
FEATURED = [116, 139, 189, 205, 217, 236, 261, 300]
HOLD_AFTER_DAYS = 30
MAX_HELD_ROWS = 2


def scoped_page(rows, next_url):
    """Archive pages are newest first; stop after the page crossing our boundary."""
    return ([event for event in rows if event['date'] >= START_DATE],
            None if any(event['date'] < START_DATE for event in rows) else next_url)


def text(value):
    return ' '.join(value.get_text(' ', strip=True).split()) if value else ''


def norm(value):
    value = unicodedata.normalize('NFKD', value).encode('ascii', 'ignore').decode().lower()
    return ' '.join(re.findall(r'[a-z0-9]+', value))


def classify(title):
    tail = re.sub(r'^\S+\s*[-:]?\s*', '', title).strip()
    if re.match(r'(?:Road to|Contender|Dana White)', tail, re.I) or re.search(r'episode|season \d', tail, re.I):
        return 'excluded'
    if re.match(r'^\d+\b', tail):
        return 'numbered'
    if re.search(r'(ultimate fighter|\bTUF\b)', title, re.I):
        return 'finale' if re.search(r'finale|final\b', title, re.I) else 'excluded'
    if re.match(r'Fight Night\b', tail, re.I):
        return 'fight-night'
    if re.match(r'on (?:ESPN|ABC|Fox|FX|Fuel TV|Versus)\b', tail, re.I):
        return 'broadcast'
    if re.match(r'(?:Ultimate Ultimate|Ultimate Japan|Japan|Brazil|Ultimate Fight Night|Fight for the Troops|Live\b|The Final Chapter|White House)', tail, re.I):
        return 'special'
    return 'unknown'


def number(title):
    found = re.match(r'^\S+\s+(\d+)\b', title)
    return int(found[1]) if found else None


def event_status(event, now):
    if event.get('status') == 'cancelled':
        return 'cancelled'
    values = [event.get('startTime')] + [event.get('sectionTimes', {}).get(k) for k in ('main', 'prelims', 'early')]
    starts = [datetime.fromisoformat(v.replace('Z', '+00:00')) for v in values if v]
    if starts:
        return 'upcoming' if now < min(starts) else 'completed'
    return 'completed' if event['date'] < now.date().isoformat() else event.get('status', 'upcoming')


def parse_archive(html, url):
    soup = BeautifulSoup(html, 'html.parser')
    events = []
    for row in soup.select('tr[itemtype$="/Event"]'):
        link = row.select_one('a[itemprop="url"][href^="/events/"]')
        date = row.select_one('meta[itemprop="startDate"]')
        if not link or not date:
            raise ValueError('Archive row changed: missing event URL or date')
        event_id = re.search(r'-(\d+)$', link['href'])
        if not event_id or not re.match(r'^\d{4}-\d{2}-\d{2}', date.get('content', '')):
            raise ValueError('Invalid archive identity/date')
        title = text(link)
        events.append(dict(id='sd-' + event_id[1], title=title, date=date['content'][:10],
                           series=classify(title), source=urljoin(url, link['href'])))
    if not events:
        raise ValueError('No archive rows: source blocked or markup changed')
    next_link = next((a for a in soup.select('a[href]') if 'Older Events' in text(a)), None)
    next_url = urljoin(url, next_link['href']) if next_link else None
    if next_url and not next_url.startswith(ARCHIVE + '/recent-events/'):
        raise ValueError('Unexpected archive pagination URL')
    return events, next_url


def parse_detail(html, event, today):
    soup = BeautifulSoup(html, 'html.parser')
    heading = soup.select_one('.event_detail h1')
    date = soup.select_one('.event_detail meta[itemprop="startDate"]')
    if not heading or not date or date.get('content', '')[:10] != event['date']:
        raise ValueError('Event detail missing or date disagrees: ' + event['id'])
    people = {}
    for person in soup.select('.col-left [itemtype$="/Person"]'):
        link = person.select_one('a[href^="/fighter/"]')
        name = person.select_one('[itemprop="name"]')
        if link and name and text(name):
            fid = re.search(r'-(\d+)$', link['href'])
            if fid:
                people[fid[1]] = text(name)
    # Alphabetical names only: source order can reveal winners in tournament brackets.
    participants = sorted(set(people.values()), key=norm)
    cancelled = event.get('status') == 'cancelled' or bool(re.search(r'\b(cancelled|canceled)\b', text(heading), re.I))
    if len(participants) < 2 and event['date'] < today and not cancelled:
        raise ValueError('Completed event has no full participants: ' + event['id'])
    images = []
    # Explicit poster assets only. Never use og:image, fighter images or news photos.
    for img in soup.select('.event_detail img[src]'):
        src = urljoin(event['source'], img['src'])
        if '/poster/' in src or '/posters/' in src:
            if src.startswith('https://'):
                images.append(src)
    return {**event, 'title': text(heading), 'participants': participants,
            'status': 'cancelled' if cancelled else ('completed' if event['date'] < today else 'upcoming'),
            'images': images, 'sources': [event['source']]}


def parse_reference(html):
    soup = BeautifulSoup(html, 'html.parser')
    events = []
    for table in soup.select('table.wikitable'):
        header = text(table.select_one('tr')).lower()
        if 'event' not in header or 'date' not in header:
            continue
        cancelled_rows = 0
        for row in table.select('tr')[1:]:
            cells = row.select('td')
            cancel_cell = next((c for c in cells if text(c).lower() in ('canceled', 'cancelled')), None)
            if cancel_cell:
                cancelled_rows = int(cancel_cell.get('rowspan', 1))
            cancelled = cancelled_rows > 0
            cancelled_rows = max(0, cancelled_rows - 1)
            link = next((a for a in row.select('a[href]')
                         if re.match(r'^(?:UFC\b|The Ultimate Fighter)', text(a))), None)
            dates = [re.search(r'\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}, \d{4}\b', text(c)) for c in cells]
            date_match = next((d for d in dates if d), None)
            if not link or not date_match:
                continue
            raw = date_match[0]
            dt = None
            for fmt in ('%b %d, %Y', '%B %d, %Y'):
                try:
                    dt = datetime.strptime(raw, fmt).date().isoformat()
                    break
                except ValueError:
                    pass
            if dt:
                events.append({'title': text(link), 'date': dt, 'cancelled': cancelled,
                               'source': urljoin(REFERENCE, link['href'])})
    if len(events) < 500:
        raise ValueError('Independent reference is incomplete or its markup changed')
    return events


def reconcile(events, reference, reviews, today=None):
    today = today or datetime.now(timezone.utc).date().isoformat()
    included = [e for e in events if e['series'] not in ('excluded', 'unknown')]
    used = set()
    unmatched = []
    cancelled_ids = []
    reference_pages = {}
    for ref in reference:
        candidates = [e for e in included if abs((datetime.fromisoformat(e['date']) - datetime.fromisoformat(ref['date'])).days) <= 1]
        n = number(ref['title'])
        matches = [e for e in candidates if number(e['title']) == n] if n else [e for e in candidates if number(e['title']) is None]
        # "UFC Fight Night 300" and "UFC Fight Night 301" are not
        # interchangeable merely because their dates are within a day.
        ref_serial = listing_identity(ref)[1]
        if ref_serial and ref_serial[0] == 'ufc fight night':
            matches = [e for e in matches if listing_identity(e)[1] in (None, ref_serial)]
        if len(matches) > 1:
            if 'ultimate fighter' in ref['title'].lower():
                matches = [e for e in matches if e['series'] == 'finale']
            else:
                tokens = set(norm(ref['title']).split()) - {'ufc', 'fight', 'night', 'vs', 'on', 'the'}
                ranked = sorted(((len(tokens & set(norm(e['title']).split())), e) for e in matches), key=lambda pair: pair[0], reverse=True)
                if ranked and ranked[0][0] >= 2 and ranked[0][0] > ranked[1][0]:
                    matches = [ranked[0][1]]
        override = reviews.get('matches', {}).get(norm(ref['title']) + '|' + ref['date'])
        if override:
            matches = [e for e in included if e['id'] == override['id']]
        if len(matches) > 1:
            matches = [e for e in matches if e['date'] == ref['date']]
        if len(matches) == 1 and matches[0]['id'] not in used:
            used.add(matches[0]['id'])
            if ref.get('source'):
                reference_pages[matches[0]['id']] = ref['source']
            if ref.get('cancelled'):
                cancelled_ids.append(matches[0]['id'])
        elif norm(ref['title']) + '|' + ref['date'] not in reviews.get('referenceExceptions', {}):
            unmatched.append(ref)
    deferred = []
    source_only = []
    for e in included:
        if e['id'] in used:
            continue
        review = reviews.get('deferredUpcoming', {}).get(e['id'])
        if (review and e['date'] > today and e['date'] == review['date']
                and norm(e['title']) == norm(review['title'])):
            deferred.append({**e, 'reason': review['reason']})
        elif e['id'] not in reviews.get('sourceExceptions', {}):
            source_only.append(e)
    return {'referenceCount': len(reference), 'matchedCount': len(used), 'cancelledIds': cancelled_ids, 'referencePages': reference_pages,
            'unmatchedReference': unmatched, 'unmatchedSource': source_only, 'deferredUpcoming': deferred}


def listing_identity(row):
    """Recognize common name and numbered identity variants without date-only matching."""
    title = norm(row['title'])
    serial = re.match(r'^(ufc(?: fight night| on espn| on abc| on fox| on fx| on fuel tv)?) (\d+)\b', title)
    return title, serial.groups() if serial else None


def hold_new_future_conflicts(audit, rows, reference, previous, reviews, today):
    """Permit a small number of new, clearly isolated Fight Night listings to wait for review."""
    audit['heldNewUpcoming'] = []
    unmatched = [(side, row) for side in ('unmatchedReference', 'unmatchedSource') for row in audit[side]]
    if not unmatched or len(unmatched) > MAX_HELD_ROWS or not previous:
        return
    try:
        # A first build or untrusted baseline must use the normal strict gate.
        if previous.get('startYear') != START_YEAR or previous.get('coverage') != validate(previous):
            return
    except (AttributeError, KeyError, TypeError, ValueError):
        return
    cutoff = (today + timedelta(days=HOLD_AFTER_DAYS)).isoformat()
    published_or_reviewed = previous['events'] + reviews.get('additions', [])

    def related(row, other, *, compare_date):
        if row.get('id') and row['id'] == other.get('id'):
            return True
        if row.get('source') and row['source'] in [other.get('source'), *other.get('sources', [])]:
            return True
        title, serial = listing_identity(row)
        other_title, other_serial = listing_identity(other)
        if title == other_title or (serial and serial == other_serial):
            return True
        return compare_date and abs((datetime.fromisoformat(row['date']) -
                                     datetime.fromisoformat(other['date'])).days) <= 1

    for side, row in unmatched:
        if (row['date'] <= cutoff or classify(row['title']) != 'fight-night' or
                row.get('cancelled') or row.get('status') in ('cancelled', 'completed')):
            continue
        if any(related(row, other, compare_date=True) for other in published_or_reviewed):
            continue
        # If either feed has a competing row on/near the date, or another row
        # carries the same identity, this may be a reschedule or an ambiguous join.
        if any(other is not row and related(row, other, compare_date=True)
               for other in [*rows, *reference]):
            continue
        audit[side].remove(row)
        audit['heldNewUpcoming'].append({**row, 'side': side, 'reason': 'New distant listing absent from the other source'})


def select_public_rows(rows, audit):
    deferred_ids = {e['id'] for e in audit['deferredUpcoming']}
    deferred_ids.update(e['id'] for e in audit.get('heldNewUpcoming', []) if e['side'] == 'unmatchedSource')
    return sorted((e for e in rows if e['series'] != 'excluded' and e['id'] not in deferred_ids),
                  key=lambda e: e['date'], reverse=True)


def merge_supplements(result, additions):
    for addition in additions:
        matches = [e for e in result if e['date'] == addition['date'] and e['series'] == addition['series']]
        if len(matches) == 1:
            # Keep the public ID stable when a reviewed supplement reaches the primary source.
            matches[0]['id'] = addition['id']
        elif not matches:
            result.append(addition)
        else:
            raise ValueError('Ambiguous supplementary event identity')


def validate(catalog, previous=None):
    if catalog.get('schemaVersion') not in (1, 2) or not isinstance(catalog.get('events'), list):
        raise ValueError('Unsupported catalog schema')
    events = catalog['events']
    ids = set()
    years = Counter()
    today = datetime.now(timezone.utc).date().isoformat()
    allowed = {'id', 'title', 'date', 'series', 'source', 'status', 'participants', 'images', 'sources'}
    if catalog['schemaVersion'] == 2:
        from detail_schema import EVENT_FIELDS, validate_details
        allowed |= EVENT_FIELDS
        validate_details(catalog)
    for e in events:
        if set(e) - allowed or e['id'] in ids or not e['title'] or e['series'] in ('unknown', 'excluded'):
            raise ValueError('Invalid or duplicate event: ' + e.get('id', '?'))
        datetime.strptime(e['date'], '%Y-%m-%d')
        if e['date'] < START_DATE:
            raise ValueError('Event precedes catalog start year: ' + e['id'])
        if e['date'] < today and e['status'] != 'cancelled' and len(e['participants']) < 2:
            raise ValueError('Missing participants: ' + e['id'])
        if any(not u.startswith('https://') for u in e['images']):
            raise ValueError('Unsafe artwork URL')
        ids.add(e['id'])
        years[e['date'][:4]] += 1
    missing = [str(y) for y in range(START_YEAR, int(today[:4]) + 1) if not years[str(y)]]
    if missing:
        raise ValueError('Missing archive years: ' + ','.join(missing))
    if previous and set(e['id'] for e in previous['events'] if e['date'] >= START_DATE) - ids:
        raise ValueError('Previously published events disappeared')
    return dict(sorted(years.items()))


class Fetcher:
    def __init__(self, directory, delay=1.2):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.delay = delay
        self.last = 0
        self.fetched_at = 0
        self.session = requests.Session()
        self.session.headers['User-Agent'] = 'LampaEventsCatalog/0.2 (+https://github.com/dips3095/lampa-events)'

    def get(self, url, max_age=86400):
        path = self.directory / (hashlib.sha256(url.encode()).hexdigest() + '.html')
        if path.exists() and time.time() - path.stat().st_mtime < max_age:
            self.fetched_at = path.stat().st_mtime
            return path.read_text(encoding='utf8')
        for attempt in range(3):
            time.sleep(max(0, self.delay - (time.monotonic() - self.last)))
            try:
                self.last = time.monotonic()
                response = self.session.get(url, timeout=30)
                if response.status_code in (401, 403):
                    raise RuntimeError('Source denied access: ' + url)
                response.raise_for_status()
                response.encoding = 'utf-8'
                result = response.text
                path.write_text(result, encoding='utf8')
                self.fetched_at = time.time()
                return result
            except requests.RequestException:
                if attempt == 2:
                    raise
                time.sleep(5 * (attempt + 1))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, separators=(',', ':')), encoding='utf8')
    os.replace(temp, path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', default='_site/data/catalog.json')
    parser.add_argument('--previous')
    parser.add_argument('--cache', default='.cache/source')
    parser.add_argument('--state', default='.data-work/details.json')
    parser.add_argument('--audit-only', action='store_true')
    parser.add_argument('--full', action='store_true')
    args = parser.parse_args()
    fetch = Fetcher(Path(args.cache))
    reviews = json.loads((ROOT / 'data/reviews.json').read_text(encoding='utf8'))
    url = ARCHIVE
    pages = set()
    events = {}
    while url:
        if url in pages or len(pages) > 30:
            raise ValueError('Pagination loop')
        pages.add(url)
        rows, url = parse_archive(fetch.get(url, 3600), url)
        rows, url = scoped_page(rows, url)
        for e in rows:
            if e['id'] in reviews.get('series', {}):
                e['series'] = reviews['series'][e['id']]['series']
            events[e['id']] = e
    rows = list(events.values())
    unknown = [e for e in rows if e['series'] == 'unknown']
    reference = [e for e in parse_reference(fetch.get(REFERENCE, 3600)) if e['date'] >= START_DATE]
    today = datetime.now(timezone.utc).date()
    previous = json.loads(Path(args.previous).read_text(encoding='utf8')) if args.previous and Path(args.previous).exists() else None
    audit = reconcile(rows, reference, reviews, today.isoformat())
    hold_new_future_conflicts(audit, rows, reference, previous, reviews, today)
    for event in rows:
        if event['id'] in audit['cancelledIds']:
            event['status'] = 'cancelled'
    audit.update(startYear=START_YEAR, pages=len(pages), total=len(rows), unknown=unknown,
                 counts=dict(Counter(e['series'] for e in rows)))
    write_json(Path('.cache/audit.json'), audit)
    print(json.dumps({k: len(v) if isinstance(v, list) or k == 'referencePages' else v for k, v in audit.items()}), flush=True)
    for row in audit['heldNewUpcoming']:
        print('::warning title=Upcoming listing held for review::' +
              json.dumps(row, ensure_ascii=False).replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A'), flush=True)
    if args.audit_only:
        return
    if unknown or audit['unmatchedReference'] or audit['unmatchedSource']:
        for category, entries in (('Unknown series', unknown),
                                  ('Only in reference', audit['unmatchedReference']),
                                  ('Only in primary source', audit['unmatchedSource'])):
            for entry in entries:
                print(f'{category}: ' + json.dumps(entry, ensure_ascii=False), flush=True)
        raise ValueError('Archive reconciliation requires review; see .cache/audit.json')
    result = []
    additions = [e for e in reviews.get('additions', []) if e['date'] >= START_DATE]
    state_path = Path(args.state)
    detail_state = json.loads(state_path.read_text(encoding='utf8')) if state_path.exists() else {}
    selected = select_public_rows(rows, audit)
    for i, e in enumerate(selected):
        recent = e['date'] >= (today - timedelta(days=30)).isoformat()
        # Leave room for scheduler jitter: an early run must not defer refresh another day.
        age = 0 if args.full else (5 * 3600 if recent else 6 * 86400)
        cached = detail_state.get(e['id'], {})
        if cached and time.time() - cached.get('fetchedAt', 0) < age and cached['event']['date'] == e['date'] and cached['event']['title'] == e['title']:
            value = dict(cached['event'])
            if e.get('status') == 'cancelled':
                value['status'] = 'cancelled'
        else:
            value = parse_detail(fetch.get(e['source'], age), e, today.isoformat())
            detail_state[e['id']] = {'fetchedAt': fetch.fetched_at, 'event': value}
            write_json(state_path, detail_state)
        value = dict(value)
        value['status'] = event_status(value, datetime.now(timezone.utc))
        value['sources'] = list(dict.fromkeys(value['sources'] + ([audit['referencePages'][e['id']]] if e['id'] in audit['referencePages'] else [])))
        result.append(value)
        if i % 20 == 0:
            print(f'Details {i + 1}/{len(selected)}', flush=True)
    merge_supplements(result, additions)
    result.sort(key=lambda e: (e['date'], e['id']), reverse=True)
    catalog = {'schemaVersion': 1, 'startYear': START_YEAR, 'updatedAt': datetime.now(timezone.utc).isoformat(),
               'events': result, 'featured': [e['id'] for e in result if number(e['title']) in FEATURED],
               'coverage': {}, 'sources': [ARCHIVE, REFERENCE]}
    catalog['coverage'] = validate(catalog, previous)
    write_json(Path(args.output), catalog)
    print(f'Published candidate: {len(result)} events', flush=True)


if __name__ == '__main__':
    main()
