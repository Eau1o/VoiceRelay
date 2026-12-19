from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import SimpleQueue
import tempfile
import unittest
from unittest.mock import Mock, patch

import ctypes
from threading import Lock
from engine_gate import EngineGate, TARGETS, hook_offset
from main import Key, CHATTERFLY, TYPELESS, Service, load_engine, main, routing_week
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
        service.week = '2026-11-30'
        service.gate = Mock(engine=CHATTERFLY)
        service.feedback = SimpleQueue()
        service.recording = Mock(side_effect=[True, False])
        with patch('main.routing_week', return_value='2026-12-07'):
            service.weekly_reset()
            service.gate.select.assert_not_called()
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


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.gate = gate = EngineGate.__new__(EngineGate)
        gate.lock = Lock()
        gate.links = dict.fromkeys(TARGETS)
        gate.selection = ctypes.c_uint32(2)
        gate.engine = CHATTERFLY
        self.service = service = Service.__new__(Service)
        service.gate = gate
        service.feedback = SimpleQueue()
        service.week = routing_week()
        service.minus_taken = None
        service.recording = Mock(return_value=False)

    def press(self, held=(0xA3,)):
        key = Key(0x6D)
        with patch('main.key_state', side_effect=lambda k: 0x8000 if k in held else 0):
            for msg in (0x100, 0x100, 0x101):
                self.assertEqual(self.service.keyboard(0, msg, ctypes.addressof(key)), 1)

    def test_toggle_both_ways_once_per_press(self):
        for engine, value in [(TYPELESS, 1), (CHATTERFLY, 2)]:
            self.press()
            self.assertEqual((self.gate.engine, self.gate.selection.value), (engine, value))
            self.assertEqual(self.service.feedback.get_nowait()[1]['engine'], engine)
            self.assertTrue(self.service.feedback.empty())

    def test_unavailable_then_reconnected(self):
        del self.gate.links[TYPELESS]
        self.gate.selection.value = 0
        self.press()
        self.assertEqual(self.service.feedback.get_nowait()[0], 'not_ready')
        self.assertEqual((self.gate.engine, self.gate.selection.value), (CHATTERFLY, 0))
        self.gate.links[TYPELESS] = Mock()
        self.press()
        self.assertEqual(self.gate.selection.value, 1)

    def test_recording_and_alt_block_switch(self):
        self.press((0xA3, 0xA5))
        self.service.recording.return_value = True
        self.press()
        for _ in range(2):
            self.assertEqual(self.service.feedback.get_nowait()[0], 'recording_or_alt')
        self.assertEqual(self.gate.selection.value, 2)

    def test_only_trusted_typeless_updates_use_discovery(self):
        with patch('engine_gate.signed_update', return_value=False) as signed:
            with self.assertRaises(ValueError):
                hook_offset(TYPELESS, Path(__file__))
            signed.return_value = True
            self.assertIsNone(hook_offset(TYPELESS, Path(__file__)))
            with self.assertRaises(ValueError):
                hook_offset(CHATTERFLY, Path(__file__))
