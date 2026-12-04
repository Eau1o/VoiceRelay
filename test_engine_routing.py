from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import SimpleQueue
import tempfile
import unittest
from unittest.mock import Mock, patch

from main import CHATTERFLY, TYPELESS, Service, load_engine, main, routing_week
from overrides import save


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.boundary = datetime(2026, 12, 7, 7, tzinfo=timezone.utc)

    def test_utc_boundary_for_taipei_clock(self):
        local = timezone(timedelta(hours=8))
        self.assertEqual(routing_week(self.boundary - timedelta(seconds=1)), '2026-11-30')
        self.assertEqual(routing_week(self.boundary.astimezone(local)), '2026-12-07')

    def test_saved_selection_expires_once_per_week(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'engine-state.json'
            before = routing_week(self.boundary - timedelta(seconds=1))
            after = routing_week(self.boundary)
            save(path, {'engine': CHATTERFLY, 'week': before})
            self.assertEqual(load_engine(path, before), CHATTERFLY)
            self.assertEqual(load_engine(path, after), TYPELESS)
            save(path, {'engine': CHATTERFLY, 'week': after})
            self.assertEqual(load_engine(path, after), CHATTERFLY)

    def test_weekly_reset_waits_for_idle_and_does_not_repeat(self):
        service = Service.__new__(Service)
        service.engine = CHATTERFLY
        service.week = '2026-11-30'
        service.gate = Mock()
        service.feedback = SimpleQueue()
        service.recording = Mock(side_effect=[True, False])
        with patch('main.routing_week', return_value='2026-12-07'):
            service.weekly_reset()
            self.assertEqual(service.engine, CHATTERFLY)
            service.weekly_reset()
            service.weekly_reset()
        service.gate.select.assert_called_once_with(TYPELESS, require_ready=False)
        self.assertEqual(service.feedback.get_nowait()[1], {'engine': TYPELESS, 'week': '2026-12-07'})
        self.assertTrue(service.feedback.empty())

    def test_ordinary_replace_preserves_running_instance(self):
        with patch('sys.argv', ['main.py', '--replace']), patch('main.is_admin', return_value=False):
            with patch('main.stop_running') as stop, patch('sys.stderr'):
                with self.assertRaises(SystemExit):
                    main()
                stop.assert_not_called()
