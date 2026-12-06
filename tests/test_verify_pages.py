import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from verify_pages import verify_pages


class VerifyPagesTests(unittest.TestCase):
    def test_retries_network_error_not_found_and_stale_200_then_verifies_bytes(self):
        get = Mock(side_effect=[requests.Timeout(), SimpleNamespace(status_code=404),
                               SimpleNamespace(status_code=200, content=b'{"version":"old"}'),
                               SimpleNamespace(status_code=200, content=b'{"version":"new"}')])
        sleep = Mock()
        verify_pages('https://user.github.io/project/', b'{"version":"new"}', get=get, sleep=sleep)
        self.assertEqual(get.call_args_list, [call('https://user.github.io/project/data/catalog.json',
                                                  timeout=(5, 10), headers={'Cache-Control': 'no-cache'})] * 4)
        self.assertEqual(sleep.call_count, 3)

    def test_stale_success_response_does_not_pass_after_retry_budget(self):
        get = Mock(return_value=SimpleNamespace(status_code=200, content=b'{}'))
        sleep = Mock()
        with self.assertRaisesRegex(RuntimeError, 'HTTP 200 served a different catalog'):
            verify_pages('https://user.github.io/project', b'{"fresh":true}', attempts=2, get=get, sleep=sleep)
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once()

    def test_missing_or_non_https_site_is_rejected(self):
        get = Mock()
        for url in ('', 'http://user.github.io/project', 'https://user.github.io/?draft=true'):
            with self.assertRaises(ValueError):
                verify_pages(url, b'{}', get=get)
        get.assert_not_called()
