import copy
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import os
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from catalog import START_YEAR, classify, parse_archive, parse_detail, scoped_page, reconcile, select_public_rows, merge_supplements, hold_new_future_conflicts, main, norm, validate, event_status
from artwork import matching


class CatalogTests(unittest.TestCase):
    def test_event_status_uses_confirmed_time_and_preserves_cancellations(self):
        from datetime import datetime, timezone
        now = datetime(2026, 11, 15, 0, tzinfo=timezone.utc)
        event = {'date': '2026-11-14', 'status': 'upcoming', 'startTime': '2026-11-15T02:00:00Z'}
        self.assertEqual(event_status(event, now), 'upcoming')
        self.assertEqual(event_status(event, datetime(2026, 11, 15, 2, tzinfo=timezone.utc)), 'completed')
        self.assertEqual(event_status({**event, 'sectionTimes': {'early': '2026-11-14T22:00:00Z'}}, now), 'completed')
        self.assertEqual(event_status({**event, 'status': 'completed'}, now), 'upcoming')
        self.assertEqual(event_status({**event, 'status': 'cancelled'}, now), 'cancelled')
        self.assertEqual(event_status({'date': '2026-11-14', 'status': 'upcoming'}, now), 'completed')
        self.assertEqual(event_status({'date': '2026-11-15', 'status': 'upcoming'}, now), 'upcoming')

    def test_classification(self):
        self.assertEqual(classify('UFC 18 - The Road to the Heavyweight Title'), 'numbered')
        self.assertEqual(classify('UFC - Road to UFC Season 5'), 'excluded')
        self.assertEqual(classify('UFC - The Ultimate Fighter 28 Finale'), 'finale')
        self.assertEqual(classify('UFC on ESPN 63 - A vs B'), 'broadcast')
        self.assertEqual(classify('UFC Experimental Series'), 'unknown')

    def test_archive_pagination_and_fail_closed(self):
        html = '<tr itemtype="http://schema.org/Event"><td><meta itemprop="startDate" content="1993-11-12T00:00:00Z"></td><td><a itemprop="url" href="/events/Event-7">Event 1</a></td></tr><a href="/organizations/Ultimate-Fighting-Championship-UFC-2/recent-events/2">Older Events</a>'
        rows, url = parse_archive(html, 'https://www.sherdog.com/organizations/Ultimate-Fighting-Championship-UFC-2')
        self.assertEqual(rows[0]['id'], 'sd-7')
        self.assertTrue(url.endswith('/2'))
        with self.assertRaises(ValueError): parse_archive('<html>Blocked</html>', url)

    def test_spoiler_allowlist_and_early_bracket_names(self):
        event = {'id':'sd-7','title':'Event 1','date':'1993-11-12','source':'https://www.sherdog.com/events/Event-7','series':'numbered'}
        html = '<div class="col-left"><div class="event_detail"><h1>Event 1</h1><meta itemprop="startDate" content="1993-11-12"></div>'
        for fid, name in [('1','Zed'),('2','Amy'),('1','Zed')]:
            html += '<div itemtype="http://schema.org/Person"><a href="/fighter/Person-'+fid+'"><span itemprop="name">'+name+'</span></a><b>win SPOILER</b></div>'
        value = parse_detail(html+'</div>', event, '2026-11-03')
        self.assertEqual(value['participants'], ['Amy','Zed'])
        self.assertNotIn('SPOILER', str(value))
        self.assertEqual(value['images'], [])
        with self.assertRaises(ValueError): parse_detail('<h1>Event</h1>', event, '2026-11-03')

    def test_same_day_events_do_not_match_by_date_alone(self):
        rows = [{'id':'a','title':'UFC Fight Night 1 - Alpha vs Beta','date':'2020-01-01','series':'fight-night'},
                {'id':'b','title':'UFC Fight Night 2 - Gamma vs Delta','date':'2020-01-01','series':'fight-night'}]
        refs = [{'title':'UFC Fight Night: Gamma vs Delta','date':'2020-01-01'}, {'title':'UFC Fight Night: Alpha vs Beta','date':'2020-01-01'}]
        report = reconcile(rows, refs, {})
        self.assertEqual(report['matchedCount'],2)
        self.assertFalse(report['unmatchedSource'])

    def test_artwork_identity_and_date(self):
        e={'title':'UFC 300 - Example','date':'2024-04-13'}
        c={'strEvent':'UFC 300','dateEvent':'2024-04-14','idLeague':'4443'}
        self.assertTrue(matching(e,c))
        c['strEvent']='UFC 301'
        self.assertFalse(matching(e,c))
        c['strEvent']='UFC 300';c['dateEvent']='2024-04-16'
        self.assertFalse(matching(e,c))

    def test_cancellations_are_propagated(self):
        rows=[{'id':'a','title':'UFC 233 - Example','date':'2019-01-26','series':'numbered'}]
        refs=[{'title':'UFC 233: Example','date':'2019-01-26','cancelled':True}]
        self.assertEqual(reconcile(rows, refs, {})['cancelledIds'], ['a'])

    def test_reviewed_future_exception_is_exact_and_does_not_hide_primary(self):
        refs = [{'title':'UFC Fight Night 297','date':'2027-01-23'}]
        reviews = {'referenceExceptions': {'ufc fight night 297|2027-01-23':'Pending confirmation'}}
        self.assertFalse(reconcile([], refs, reviews)['unmatchedReference'])
        for changed in ({'title':'UFC Fight Night 298','date':'2027-01-23'},
                        {'title':'UFC Fight Night 297','date':'2027-01-24'}):
            self.assertEqual(reconcile([], [changed], reviews)['unmatchedReference'], [changed])
        rows = [{'id':'sd-new','title':'UFC Fight Night 297','date':'2027-01-23','series':'fight-night'}]
        report = reconcile(rows, refs, reviews)
        self.assertEqual(report['matchedCount'], 1)
        self.assertFalse(report['unmatchedSource'])

    def test_reviewed_primary_placeholder_is_deferred_only_while_unmatched_and_upcoming(self):
        row = dict(id='sd-115650', title='UFC Fight Night 301 - March 6',
                   date='2027-03-06', series='fight-night')
        other = dict(id='sd-other', title='UFC Fight Night 302', date='2027-03-20',
                     series='fight-night')
        reviews = {'deferredUpcoming': {row['id']: {
            'title': row['title'], 'date': row['date'], 'reason': 'Unconfirmed placeholder',
        }}}
        report = reconcile([row, other], [], reviews, '2026-12-04')
        self.assertEqual(report['deferredUpcoming'], [{**row, 'reason': 'Unconfirmed placeholder'}])
        self.assertEqual(report['unmatchedSource'], [other])
        self.assertEqual(select_public_rows([row, other], report), [other])

        matched = reconcile([row], [{'title': row['title'], 'date': row['date']}],
                            reviews, '2026-12-04')
        self.assertFalse(matched['deferredUpcoming'])
        self.assertEqual(select_public_rows([row], matched), [row])

        for changed, today in (({**row, 'title': 'UFC Fight Night 301 - Alpha vs Beta'}, '2026-12-04'),
                               ({**row, 'date': '2027-03-07'}, '2026-12-04'),
                               (row, '2027-03-06')):
            report = reconcile([changed], [], reviews, today)
            self.assertFalse(report['deferredUpcoming'])
            self.assertEqual(report['unmatchedSource'], [changed])

    def test_february_2027_supplement_does_not_absorb_march(self):
        reviews = json.loads((Path(__file__).resolve().parents[1] / 'data/reviews.json').read_text())
        addition = next(row for row in reviews['additions'] if row['id'] == 'ref-2027-02-27')
        reference = {'title': 'UFC Fight Night 300', 'date': '2027-02-27'}
        march = {'id': 'sd-115650', 'title': 'UFC Fight Night 301 - March 6',
                 'date': '2027-03-06', 'series': 'fight-night'}
        unrelated = {'title': 'UFC Fight Night 302', 'date': '2027-03-21'}
        today = '2026-12-06'
        report = reconcile([march], [reference, unrelated], reviews, today)
        self.assertEqual(report['unmatchedReference'], [unrelated])
        self.assertFalse(report['unmatchedSource'])
        self.assertEqual([row['id'] for row in report['deferredUpcoming']], [march['id']])
        result = select_public_rows([march], report)
        merge_supplements(result, [addition])
        self.assertEqual(result, [addition])
        self.assertEqual(addition['date'], reference['date'])
        self.assertFalse(addition['participants'])

        february = {**reference, 'id': 'sd-february', 'series': 'fight-night',
                    'source': 'https://www.sherdog.com/events/february'}
        rows = [march, february]
        report = reconcile(rows, [reference, {'title': march['title'], 'date': march['date']}], reviews, today)
        self.assertEqual(report['matchedCount'], 2)
        self.assertFalse(report['unmatchedReference'])
        self.assertFalse(report['unmatchedSource'])
        result = select_public_rows(rows, report)
        merge_supplements(result, [addition])
        self.assertEqual([row['id'] for row in result], [march['id'], addition['id']])
        self.assertEqual(result[1]['source'], february['source'])

    def test_reassigned_reference_page_does_not_conflate_london_and_nagoya(self):
        reviews = json.loads((Path(__file__).resolve().parents[1] / 'data/reviews.json').read_text())
        london = {'title': 'UFC Fight Night 302', 'date': '2027-03-20', 'cancelled': False,
                  'source': 'https://en.wikipedia.org/wiki/UFC_Fight_Night_302'}
        nagoya_ref = {**london, 'title': 'UFC Fight Night 303', 'date': '2027-03-28',
                      'source': 'https://en.wikipedia.org/wiki/UFC_Fight_Night_303'}
        nagoya = {'id': 'sd-115759', 'title': 'UFC Fight Night - March 28', 'date': '2027-03-28',
                  'series': 'fight-night', 'source': 'https://www.sherdog.com/events/nagoya'}
        addition = next(row for row in reviews['additions'] if row['id'] == 'ref-2027-03-20')
        today = date(2026, 12, 16)

        # Before review, the reference URL previously cited for Nagoya prevents automatic holding.
        previous = self._healthy_baseline()
        previous['events'].append(dict(nagoya, status='upcoming', participants=[], images=[],
                                       sources=[nagoya['source'], london['source']]))
        previous['coverage'] = validate(previous)
        unreviewed = {**reviews, 'additions': [], 'referenceExceptions': {}}
        report = reconcile([nagoya], [london, nagoya_ref], unreviewed, today.isoformat())
        hold_new_future_conflicts(report, [nagoya], [london, nagoya_ref], previous, unreviewed, today)
        self.assertEqual(report['unmatchedReference'], [london])
        self.assertFalse(report['heldNewUpcoming'])

        for london_in_primary in (False, True):
            rows = [dict(nagoya)]
            if london_in_primary:
                rows.append(dict(london, id='sd-london', series='fight-night'))
            report = reconcile(rows, [london, nagoya_ref], reviews, today.isoformat())
            self.assertFalse(report['unmatchedReference'])
            self.assertFalse(report['unmatchedSource'])
            self.assertEqual(report['referencePages'][nagoya['id']], nagoya_ref['source'])
            result = select_public_rows(rows, report)
            merge_supplements(result, [addition])
            self.assertEqual({row['id']: row['date'] for row in result},
                             {nagoya['id']: nagoya['date'], addition['id']: london['date']})
            self.assertEqual(len(result), 2)
        self.assertFalse(addition['participants'])

    def _healthy_baseline(self):
        today = datetime.now(timezone.utc).date()
        events = [dict(id=f'archive-{year}', title=f'UFC Archive {year}', date=f'{year}-01-01',
                       series='numbered', status='cancelled', participants=[], images=[],
                       source=f'https://www.sherdog.com/events/archive-{year}')
                  for year in range(START_YEAR, today.year + 1)]
        previous = dict(schemaVersion=1, startYear=START_YEAR, events=events)
        previous['coverage'] = validate(previous)
        return previous

    def test_holds_both_real_kinds_of_distant_conflict_without_adding_unconfirmed_rows(self):
        today = date(2026, 12, 6)
        previous = self._healthy_baseline()
        march = dict(id='sd-115650', title='UFC Fight Night 301 - March 6',
                     date='2027-03-06', series='fight-night')
        february = dict(title='UFC Fight Night 300', date='2027-02-27')
        report = reconcile([march], [february], {}, today.isoformat())
        hold_new_future_conflicts(report, [march], [february], previous, {}, today)
        self.assertFalse(report['unmatchedSource'])
        self.assertFalse(report['unmatchedReference'])
        self.assertEqual([(r['date'], r['side']) for r in report['heldNewUpcoming']],
                         [('2027-02-27', 'unmatchedReference'), ('2027-03-06', 'unmatchedSource')])
        self.assertEqual(select_public_rows([march], report), [])

    def test_near_cancellations_published_reschedules_ambiguous_dates_and_drift_stay_strict(self):
        today = date(2026, 12, 6)
        previous = self._healthy_baseline()
        reference = dict(title='UFC Fight Night 300', date='2027-02-27',
                         source='https://en.wikipedia.org/wiki/UFC_Fight_Night_300')
        published = dict(id='original', title='UFC Fight Night 300 - Old venue', date='2027-03-20',
                         status='upcoming', participants=[], images=[], series='fight-night',
                         source='https://www.sherdog.com/events/original')
        with_previous_event = {**previous, 'events': previous['events'] + [published]}
        with_previous_event['coverage'] = validate(with_previous_event)
        competing = dict(id='other', title='UFC Fight Night 301', date='2027-02-28', series='fight-night')
        for baseline, rows, refs in (
            (None, [], [reference]),
            ({**previous, 'coverage': {}}, [], [reference]),
            (previous, [], [{**reference, 'date': (today + timedelta(days=30)).isoformat()}]),
            (previous, [], [{**reference, 'cancelled': True}]),
            (previous, [], [{**reference, 'title': 'UFC 339'}]),
            (with_previous_event, [], [reference]),
            (previous, [competing], [reference]),
            (previous, [], [reference, {**reference, 'title': 'UFC Fight Night 301',
                 'date': '2027-03-06', 'source': 'https://en.wikipedia.org/wiki/UFC_Fight_Night_301'},
                 {**reference, 'title': 'UFC Fight Night 302', 'date': '2027-03-20',
                  'source': 'https://en.wikipedia.org/wiki/UFC_Fight_Night_302'}]),
        ):
            with self.subTest(baseline_valid=bool(baseline), rows=rows, refs=refs):
                report = reconcile(rows, refs, {}, today.isoformat())
                hold_new_future_conflicts(report, rows, refs, baseline, {}, today)
                self.assertFalse(report['heldNewUpcoming'])
                self.assertTrue(report['unmatchedReference'])

    def test_rebuild_updates_current_card_while_holding_unrelated_future_listing(self):
        today = datetime.now(timezone.utc).date()
        previous = self._healthy_baseline()
        current = dict(id='sd-current', title='UFC Fight Night 299 - Alpha vs Beta', date=today.isoformat(),
                       status='upcoming', participants=['Alpha', 'Beta'], images=[], series='fight-night',
                       source='https://www.sherdog.com/events/current')
        future = dict(id='sd-future', title='UFC Fight Night 301 - Future',
                      date=(today + timedelta(days=75)).isoformat(), series='fight-night',
                      source='https://www.sherdog.com/events/future')
        previous['events'].append(current)
        previous['coverage'] = validate(previous)
        rows = [*previous['events'], future]
        refs = [{'title': row['title'], 'date': row['date'], 'cancelled': row['status']=='cancelled'}
                for row in previous['events']]
        # Give each archived test event an unambiguous numbered match.
        for n, (row, ref) in enumerate(zip(previous['events'][:-1], refs), start=1):
            row['title'] = ref['title'] = f'UFC {n} - Archive'
        fresh = {**current, 'participants': ['Alpha', 'Gamma']}
        def detail(_, row, __):
            return {**(fresh if row['id'] == current['id'] else row), 'sources': [row['source']]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'data').mkdir()
            (root/'data/reviews.json').write_text('{}')
            (root/'previous.json').write_text(json.dumps(previous))
            start = os.getcwd()
            try:
                os.chdir(tmp)
                with patch('catalog.ROOT', root), patch('catalog.Fetcher') as fetcher, \
                     patch('catalog.parse_archive', return_value=(rows, None)), \
                     patch('catalog.parse_reference', return_value=refs), patch('catalog.parse_detail', side_effect=detail), \
                     patch.object(sys, 'argv', ['catalog', '--previous', 'previous.json']), redirect_stdout(io.StringIO()):
                    fetcher.return_value.fetched_at = 0
                    main()
                output = json.loads((root/'_site/data/catalog.json').read_text())
                audit = json.loads((root/'.cache/audit.json').read_text())
            finally:
                os.chdir(start)
        self.assertEqual({row['id'] for row in output['events']}, {row['id'] for row in previous['events']})
        self.assertEqual(next(row for row in output['events'] if row['id'] == current['id'])['participants'], ['Alpha','Gamma'])
        self.assertEqual([row['id'] for row in audit['heldNewUpcoming']], [future['id']])

    def test_missing_year_or_removed_event_blocks_publication(self):
        from datetime import datetime, timezone
        entries=[{'id':str(y),'title':'Event','date':str(y)+'-01-01','series':'numbered','status':'completed','participants':['A','B'],'images':[]} for y in range(START_YEAR,datetime.now(timezone.utc).year+1)]
        data={'schemaVersion':1,'events':entries}
        validate(data)
        changed=copy.deepcopy(data);changed['events'].pop(3)
        with self.assertRaises(ValueError):validate(changed,data)
        changed=copy.deepcopy(data);changed['events'][0]['winner']='A'
        with self.assertRaises(ValueError):validate(changed)

        # Explicit scope migration may drop old years, but never an in-range event.
        previous=copy.deepcopy(data)
        previous['events'].append({**entries[0],'id':'old','date':'2009-12-31'})
        validate(data,previous)
        with self.assertRaises(ValueError):validate(previous)

    def test_archive_boundary_stops_before_old_detail_requests(self):
        rows=[{'id':'future','date':'2027-01-01'},{'id':'boundary','date':'2010-01-01'},{'id':'old','date':'2009-12-31'}]
        selected,next_url=scoped_page(rows,'https://www.sherdog.com/older')
        self.assertEqual([e['id'] for e in selected],['future','boundary'])
        self.assertIsNone(next_url)
        self.assertEqual(scoped_page(rows[:2],'next')[1],'next')


if __name__ == '__main__': unittest.main()
