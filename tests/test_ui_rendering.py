"""Verify the display write contract using the actual badge UI module."""
import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / "software"


class UiRenderingTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.oled = Mock(width=128, height=64)
        self.writer = Mock()
        self.writer.font.height.return_value = 14
        self.writer.stringlen.side_effect = lambda text: len(text) * 6
        fonts = {name: types.ModuleType(name) for name in
                 ("writer", "writer.writer", "writer.font6", "writer.font10",
                  "writer.freesans20")}
        fonts["writer"].__path__ = []
        fonts["writer.writer"].Writer = Mock(return_value=self.writer)
        for name in ("writer", "font6", "font10", "freesans20"):
            setattr(fonts["writer"], name, fonts["writer." + name])
        self.clock = types.SimpleNamespace(
            ticks_ms=lambda: self.now,
            ticks_diff=lambda a, b: ((a - b + 32768) % 65536) - 32768)
        config = {"badge_version": "2026", "device_id": "123456789ABC",
                  "holder_name": "Test", "params": {}}
        stubs = {
            **fonts,
            "machine": types.SimpleNamespace(Pin=Mock(), I2C=Mock(), RTC=Mock()),
            "uasyncio": asyncio,
            "time": self.clock,
            "micropython": types.ModuleType("micropython"),
            "ssd1306": types.SimpleNamespace(SSD1306_I2C=Mock(return_value=self.oled)),
            "bsides_logo": types.SimpleNamespace(fb=object()),
            "rgb_leds": types.SimpleNamespace(LED_EFFECTS=[]),
            "badge_config": types.SimpleNamespace(
                format_device_id=Mock(), load_badge_config=Mock(return_value=config),
                hardware_for=Mock(return_value={"oled_address": 0x3C, "select_pin": 10}),
                save_badge_config=Mock()),
            "battery": types.SimpleNamespace(estimate_soc=Mock(), read_battery_voltage=Mock()),
        }
        spec = importlib.util.spec_from_file_location("ui_rendering_bsides", ROOT / "bsides.py")
        self.badge = importlib.util.module_from_spec(spec)
        # Also support the performance-only revision before the startup refactor.
        with patch.dict(sys.modules, stubs), patch.object(asyncio, "run") as run, \
                patch.object(asyncio, "new_event_loop"):
            run.side_effect = lambda coro: coro.close()
            spec.loader.exec_module(self.badge)
        if hasattr(self.badge, "initialize"):
            self.badge.initialize(config)

    def test_ui_navigation_writes_once_per_event(self):
        badge = self.badge
        buttons = [badge.BTN_NEXT, badge.BTN_PREV, badge.BTN_PREV,
                   badge.BTN_NEXT, badge.BTN_SELECT, badge.BTN_BACK]
        states = []

        async def wait():
            if states or self.oled.show.call_count:
                states.append((type(badge.screen).__name__,
                               getattr(badge.screen, "index", None),
                               self.oled.show.call_count))
            if not buttons:
                raise asyncio.CancelledError()
            badge.last_button = buttons.pop(0)

        badge.button_event = types.SimpleNamespace(wait=wait, clear=lambda: None)
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(badge.ui_task(self.oled))
        self.assertEqual(states, [
            ("MenuScreen", 1, 1), ("MenuScreen", 0, 2),
            ("MenuScreen", 6, 3), ("MenuScreen", 0, 4),
            ("AboutScreen", None, 5), ("MenuScreen", 0, 6),
        ])

    def test_game_exit_renders_menu_once(self):
        badge = self.badge

        class Game(badge.Screen):
            manages_own_render = True

            async def handle_button(self, _btn):
                return badge.MenuScreen(self.oled)

        badge.screen = Game(self.oled)
        badge.game_active = True
        badge.last_button = badge.BTN_BACK
        events = iter([True])

        async def wait():
            if next(events, False) is False:
                raise asyncio.CancelledError()

        badge.button_event = types.SimpleNamespace(wait=wait, clear=lambda: None)
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(badge.ui_task(self.oled))
        self.assertIsInstance(badge.screen, badge.MenuScreen)
        self.assertFalse(badge.game_active)
        self.assertEqual(self.oled.show.call_count, 1)

    def idle_frames(self, steps):
        """Each step supplies (elapsed milliseconds, optional state change)."""
        frames = []
        steps = iter(steps)

        async def sleep_ms(delay):
            self.assertEqual(delay, 500)
            frames.append(self.oled.show.call_count)
            step = next(steps, None)
            if step is None:
                raise asyncio.CancelledError()
            elapsed, change = step
            self.now = (self.now + elapsed) % 65536
            if change:
                change()

        with patch.object(asyncio, "sleep_ms", sleep_ms, create=True):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(self.badge.inactivity_task(self.oled))
        return frames[1:]

    def test_named_idle_toggles_only_when_presentation_changes(self):
        self.badge.USERNAME = "Test"
        self.badge.last_activity = 0
        self.assertEqual(self.idle_frames([(500, None)] * 18),
                         [0] * 10 + [1] * 6 + [2] * 2)

    def test_unnamed_idle_does_not_repeat_logo(self):
        self.badge.USERNAME = None
        self.assertEqual(self.idle_frames([(500, None)] * 30),
                         [0] * 10 + [1] * 20)

    def test_idle_cache_invalidated_after_activity(self):
        badge = self.badge
        badge.USERNAME = None

        def activity():
            badge.last_activity = self.now
            badge.screen = badge.MenuScreen(self.oled)
            badge.screen.render()

        self.assertEqual(self.idle_frames([
            (5500, None), (500, activity), (5000, None), (500, None),
        ]), [1, 2, 2, 3])

    def test_idle_cache_invalidated_when_active_interval_is_missed(self):
        badge = self.badge
        badge.USERNAME = None

        def missed_activity():
            badge.last_activity = (self.now - 5500) % 65536
            badge.screen = badge.MenuScreen(self.oled)
            badge.screen.render()

        self.assertEqual(self.idle_frames([
            (5500, None), (6000, missed_activity), (500, None),
        ]), [1, 3, 3])

    def test_idle_never_overwrites_non_menu_screen(self):
        self.badge.screen = self.badge.Screen(self.oled)
        self.assertEqual(self.idle_frames([(500, None)] * 20), [0] * 20)

    def test_idle_tick_wrap(self):
        self.now = 63000
        self.badge.last_activity = self.now
        self.badge.USERNAME = None
        self.assertEqual(self.idle_frames([(500, None)] * 12),
                         [0] * 10 + [1] * 2)


if __name__ == "__main__":
    unittest.main()
