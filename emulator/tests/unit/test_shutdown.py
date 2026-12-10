"""Exercise controller shutdown without a terminal or running emulator."""
from argparse import Namespace
from contextlib import redirect_stderr
from io import StringIO
import sys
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

    def test_diagnostic_failure_does_not_mask_primary(self):
        class LegacyError(ValueError):
            @property
            def add_note(self):
                raise AttributeError("exception notes unavailable")

        for diagnostic_error in (ValueError("closed stream"),
                                 UnicodeEncodeError("ascii", "é", 0, 1, "invalid"),
                                 OSError("write failed"), KeyboardInterrupt()):
            with self.subTest(diagnostic_error=diagnostic_error):
                primary = LegacyError("render failed")
                self.draw.side_effect = primary
                self.worker.stop.return_value = False
                stderr = Mock()
                stderr.write.side_effect = diagnostic_error
                with redirect_stderr(stderr):
                    with self.assertRaises(LegacyError) as error:
                        controller.run(self.screen, self.args)
                self.assertIs(error.exception, primary)
                stderr.write.assert_called()

    def test_exception_note_failure_does_not_mask_primary(self):
        class NoteError(ValueError):
            def add_note(self, message):
                raise RuntimeError("note failed")

        primary = NoteError("render failed")
        self.draw.side_effect = primary
        self.worker.stop.return_value = False
        with self.assertRaises(NoteError) as error:
            controller.run(self.screen, self.args)
        self.assertIs(error.exception, primary)

    def test_outer_exception_does_not_hide_shutdown_timeout(self):
        self.worker.stop.return_value = False
        try:
            raise ValueError("unrelated caller exception")
        except ValueError as outer:
            # sys.exc_info() remains populated inside a nested call even
            # when the controller itself has not raised an exception.
            def stop():
                self.assertIs(sys.exc_info()[1], outer)
                return False

            self.worker.stop.side_effect = stop
            with self.assertRaisesRegex(RuntimeError, "shutdown deadline"):
                controller.run(self.screen, self.args)


if __name__ == "__main__":
    unittest.main()
