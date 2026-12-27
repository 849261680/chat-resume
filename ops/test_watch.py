"""Offline checks for stale backups, missing runs and recovery."""
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import watch


class WatchTest(unittest.TestCase):
    """Use synthetic timestamps only."""

    def test_stale_and_recovery(self):
        """A scheduled event must have finished successfully."""
        now = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / '20261226T090000Z.fernet').write_bytes(b'fixture')
            (root / 'backup.key').touch()
            self.assertFalse(watch.fresh(root, now))
            (root / '20261227T100000Z.fernet').write_bytes(b'fixture')
            self.assertTrue(watch.fresh(root, now))
        run = {'createdAt': '2026-12-27T08:00:00Z', 'conclusion': 'success'}
        self.assertFalse(watch.running([run], now))
        run['createdAt'] = '2026-12-27T11:30:00Z'
        self.assertTrue(watch.running([run], now))
        run['conclusion'] = 'failure'
        self.assertFalse(watch.running([run], now))

    def test_local_notice_on_failure_and_recovery(self):
        """Send one alert per transition without contacting an account."""
        from unittest.mock import patch
        with TemporaryDirectory() as folder, patch.object(watch, 'ROOT', Path(folder)), \
                patch.object(watch, 'fresh', return_value=True), patch.object(watch, 'quote_ok', return_value=True), \
                patch.object(watch, 'monitor_ok', side_effect=[False, False, True]), \
                patch.object(watch.subprocess, 'run') as send:
            self.assertEqual([watch.main() for _ in range(3)], [1, 1, 0])
            self.assertEqual(send.call_count, 2)
            self.assertIn('恢复', send.call_args.args[0][-1])

    def test_independent_quotes(self):
        """Still check the other provider after a timeout."""
        from unittest.mock import patch
        quote = b'{"interval":"MONTH","price":"10.00","currency_code":"USD"}'
        with patch.object(watch.subprocess, 'check_output', side_effect=[TimeoutError(), quote, quote.replace(b'USD', b'EUR')]):
            self.assertFalse(watch.quote_ok('paypal'))
            self.assertTrue(watch.quote_ok('creem'))
            self.assertFalse(watch.quote_ok('paypal'))
