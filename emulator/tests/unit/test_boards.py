"""Keep ESP-EMU board wiring aligned with the physical firmware declarations."""
import argparse
import ast
import copy
from contextlib import nullcontext
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from emulator import cli, firmware_inputs


ROOT = Path(__file__).resolve().parents[3]


def declared_literals(path, names):
    """Read literal module-level declarations without importing MicroPython."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    values = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id in names:
                    if target.id in values:
                        raise AssertionError(f"Duplicate declaration: {target.id}")
                    values[target.id] = ast.literal_eval(statement.value)
    if values.keys() != set(names):
        raise AssertionError(f"Missing declarations in {path}: {set(names) - values.keys()}")
    return values


class BoardConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        software = ROOT / "software"
        config = declared_literals(software / "badge_config.py",
                                   {"SUPPORTED_BADGE_VERSIONS", "HARDWARE"})
        cls.versions = set(config["SUPPORTED_BADGE_VERSIONS"])
        cls.hardware = config["HARDWARE"]
        cls.pins = declared_literals(software / "bsides.py",
                                    {"I2C_SCL", "I2C_SDA", "BTN_NEXT_PIN",
                                     "BTN_PREV_PIN", "BTN_BACK_PIN"})
        cls.pins.update(declared_literals(software / "rgb_leds.py", {"NEOPIXEL_PIN"}))

    def assert_revisions(self, boards):
        self.assertEqual(set(boards), self.versions)
        self.assertEqual(set(self.hardware), self.versions)
        self.assertEqual(set(firmware_inputs.VERSIONS), self.versions)
        self.assertEqual(len(set(boards.values())), len(boards))

    def assert_wiring(self, version, board):
        hardware = self.hardware[version]
        expected = {
            "oled": ("ssd1306.wasm", {"SCL": self.pins["I2C_SCL"],
                                     "SDA": self.pins["I2C_SDA"]}),
            "next": ("pushbutton.wasm", {"A": self.pins["BTN_NEXT_PIN"]}),
            "prev": ("pushbutton.wasm", {"A": self.pins["BTN_PREV_PIN"]}),
            "back": ("pushbutton.wasm", {"A": self.pins["BTN_BACK_PIN"]}),
            "select": ("pushbutton.wasm", {"A": hardware["select_pin"]}),
            "rgb": ("ws2812.wasm", {"DIN": self.pins["NEOPIXEL_PIN"]}),
        }
        parts = board["parts"]
        # Additional peripherals may be supported later; the existing ones
        # must all match the firmware. Battery ADC is not emulated today.
        for name, (module, pins) in expected.items():
            self.assertIn(name, parts, f"{version}: missing {name}")
            self.assertEqual(parts[name]["module"], module, f"{version}: {name} module")
            self.assertEqual(parts[name]["pins"], pins, f"{version}: {name} pins")
        self.assertEqual(int(parts["oled"]["addr"], 0), hardware["oled_address"])

    def read_board(self, version):
        return json.loads((ROOT / "emulator" / cli.BOARDS[version]).read_text(encoding="utf-8"))

    def test_supported_revisions_agree(self):
        self.assert_revisions(cli.BOARDS)

    def test_each_board_matches_firmware(self):
        for version in sorted(self.versions):
            with self.subTest(version=version):
                self.assert_wiring(version, self.read_board(version))

    def test_staged_revision_selects_matching_board(self):
        parser = argparse.ArgumentParser()
        cli.add_commands(parser.add_subparsers(required=True))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / "build"
            build.mkdir()
            staged = root / "staged"
            staged.mkdir()
            source = root / "source"
            source.mkdir()
            (source / "main.py").write_text("# fixture", encoding="utf-8")
            image_id = "sha256:image"

            def docker(command, **kwargs):
                if command[:3] == ["docker", "image", "inspect"]:
                    return Mock(stdout=image_id)
                self.assertEqual(command[:2], ["docker", "run"])
                # Stand in for the container's staging step, consuming the
                # environment passed by the real build command.
                env = dict(item.split("=", 1) for flag, item in zip(command, command[1:])
                           if flag == "-e")
                firmware_inputs.stage(source, staged, env["BADGE_VERSION"],
                                      env["GUEST_HEAP"] == "1")
                (build / "SHA256SUMS").write_text("fixture", encoding="ascii")
                return Mock()

            with (patch.object(cli, "BUILD", build),
                  patch.object(cli, "locked", return_value=nullcontext(9)),
                  patch.object(os, "getuid", return_value=1000, create=True),
                  patch.object(os, "getgid", return_value=1000, create=True),
                  patch.object(cli, "verify_artifacts"),
                  patch.object(cli, "verify_dependencies"),
                  patch.object(cli.firmware_inputs, "fingerprint", return_value="a" * 64),
                  patch.object(cli, "child", side_effect=docker) as child,
                  patch.object(cli, "launch") as launch):
                (build / "builder.identity").write_text(cli.builder_identity(image_id), encoding="ascii")
                for version in sorted(self.versions):
                    with self.subTest(version=version):
                        child.reset_mock()
                        launch.reset_mock()
                        args = parser.parse_args(["emulator", "build", "--badge-version", version, "--force"])
                        cli.build(args)
                        self.assertEqual(child.call_count, 2)
                        config = json.loads((staged / "badge.json").read_text(encoding="utf-8"))
                        self.assertEqual(config["badge_version"], version)
                        self.assertEqual(cli.profile(), (version, False))
                        cli.run(parser.parse_args(["emulator", "run"]))
                        launch.assert_called_once()
                        command, heap, fd = launch.call_args.args
                        self.assertFalse(heap)
                        self.assertEqual(fd, 9)
                        board = Path(command[command.index("--cosim-board") + 1])
                        self.assertEqual(board, ROOT / "emulator" / cli.BOARDS[version])
                        self.assert_wiring(version, json.loads(board.read_text(encoding="utf-8")))

    def test_revision_drift_is_detected(self):
        boards = dict(cli.BOARDS)
        boards["unsupported"] = "board-unsupported.json"
        with self.assertRaises(AssertionError):
            self.assert_revisions(boards)

    def test_wiring_drift_is_detected(self):
        original = self.read_board("2026")
        for part, field in (("select", "A"), ("next", "A"), ("oled", "SDA"),
                            ("rgb", "DIN")):
            with self.subTest(part=part, field=field):
                board = copy.deepcopy(original)
                board["parts"][part]["pins"][field] += 1
                with self.assertRaises(AssertionError):
                    self.assert_wiring("2026", board)
        board = copy.deepcopy(original)
        board["parts"]["oled"]["addr"] = hex(self.hardware["2026"]["oled_address"] + 1)
        with self.assertRaises(AssertionError):
            self.assert_wiring("2026", board)
        board = copy.deepcopy(original)
        del board["parts"]["back"]
        with self.assertRaises(AssertionError):
            self.assert_wiring("2026", board)


if __name__ == "__main__":
    unittest.main()
