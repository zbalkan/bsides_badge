"""Exercise controller shutdown without a terminal or running emulator."""
from argparse import Namespace
from contextlib import redirect_stderr
from io import StringIO
import unittest
from unittest.mock import Mock, patch

from emulator import controller
from emulator.acquisition import BadgeSnapshot


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        self.args = Namespace(back="back", prev="prev", next="next", select="select",
                              refresh_hz=75)
        self.screen = Mock()
        self.screen.getch.return_value = ord("q")
        self.worker = Mock()
        self.worker.mailbox.read.return_value = BadgeSnapshot(), 0
        self.worker.thread.is_alive.return_value = True
        self.worker.stop.return_value = True
        self.draw = Mock()
        backend = Mock(error=RuntimeError, COLOR_BLACK=0, KEY_BACKSPACE=263,
                       KEY_LEFT=260, KEY_RIGHT=261, KEY_ENTER=343)
        backend.has_colors.return_value = False
        patcher = patch.multiple(controller, curses=backend,
                                 Acquisition=Mock(return_value=self.worker),
                                 oled_attr=Mock(return_value=0), draw=self.draw)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_normal_shutdown(self):
        controller.run(self.screen, self.args)
        self.worker.start.assert_called_once()
        self.worker.stop.assert_called_once()

    def test_shutdown_timeout(self):
        self.worker.stop.return_value = False
        with self.assertRaisesRegex(RuntimeError, "shutdown deadline"):
            controller.run(self.screen, self.args)
        self.worker.stop.assert_called_once()

    def test_shutdown_exception_without_primary(self):
        failure = OSError("join failed")
        self.worker.stop.side_effect = failure
        with self.assertRaises(OSError) as error:
            controller.run(self.screen, self.args)
        self.assertIs(error.exception, failure)

    def test_primary_exception_with_successful_shutdown(self):
        failure = ValueError("render failed")
        self.draw.side_effect = failure
        with self.assertRaises(ValueError) as error:
            controller.run(self.screen, self.args)
        self.assertIs(error.exception, failure)
        self.worker.stop.assert_called_once()

    def test_primary_exception_with_shutdown_failure(self):
        for failure in (ValueError("render failed"), KeyboardInterrupt()):
            for shutdown in (None, OSError("join failed")):
                with self.subTest(failure=failure, shutdown=shutdown):
                    self.draw.side_effect = failure
                    self.worker.stop.reset_mock()
                    self.worker.stop.return_value = False
                    self.worker.stop.side_effect = shutdown
                    with redirect_stderr(StringIO()) as stderr:
                        with self.assertRaises(type(failure)) as error:
                            controller.run(self.screen, self.args)
                    self.assertIs(error.exception, failure)
                    diagnostic = "\n".join(getattr(failure, "__notes__", ())) + stderr.getvalue()
                    self.assertIn("Acquisition worker shutdown failed", diagnostic)
                    self.worker.stop.assert_called_once()

    def test_outer_exception_does_not_hide_shutdown_timeout(self):
        self.worker.stop.return_value = False
        try:
            raise ValueError("unrelated caller exception")
        except ValueError:
            with self.assertRaisesRegex(RuntimeError, "shutdown deadline"):
                controller.run(self.screen, self.args)


if __name__ == "__main__":
    unittest.main()
