import copy
import hashlib
import json
import io
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from emulator.fetch_dependencies import ManifestError, download, install_member, load_manifest


class DependencyTests(unittest.TestCase):
    def test_download_cache_and_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "file"
            digest = hashlib.sha256(b"good").hexdigest()
            with patch("emulator.fetch_dependencies.urlopen", return_value=io.BytesIO(b"good")) as fetch:
                download("https://example.invalid/file", path, digest)
                download("https://example.invalid/file", path, digest)
                fetch.assert_called_once()
            path.write_bytes(b"bad")
            with patch("emulator.fetch_dependencies.urlopen", return_value=io.BytesIO(b"wrong")):
                with self.assertRaises(ValueError):
                    download("https://example.invalid/file", path, digest)
            self.assertEqual(path.read_bytes(), b"bad")
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_archive_selective_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                for name in ("../esp-emu", "nested/esp-emu"):
                    entry = tarfile.TarInfo(name)
                    entry.size = 3
                    tar.addfile(entry, io.BytesIO(b"bin"))
            output = root / "bin" / "esp-emu"
            install_member(archive, "esp-emu", output, 0o755)
            self.assertEqual(output.read_bytes(), b"bin")
            if os.name == 'posix':
                self.assertEqual(output.stat().st_mode & 0o777, 0o755)
            with self.assertRaises(ValueError):
                install_member(archive, "missing", output)


class ManifestTests(unittest.TestCase):
    def test_checked_in_manifest(self):
        path = Path(__file__).resolve().parents[3] / "emulator" / "dependencies.json"
        self.assertEqual(load_manifest(path), json.loads(path.read_text(encoding="utf-8")))

    def test_invalid_manifest_fields(self):
        source = Path(__file__).resolve().parents[3] / "emulator" / "dependencies.json"
        valid = load_manifest(source)
        cases = [
            (None, "root"),
            ([], "root"),
            ({}, "micropython"),
        ]
        for keys, value in (
            (("micropython",), []),
            (("micropython", "url"), None),
            (("micropython", "sha256"), 42),
            (("esp_emu",), False),
            (("esp_emu", "release_url"), ""),
            (("esp_emu", "platforms"), []),
            (("esp_emu", "platforms"), {}),
            (("esp_emu", "platforms", "x86_64"), None),
            (("esp_emu", "platforms", "aarch64", "archive"), 1),
            (("esp_emu", "examples"), []),
            (("esp_emu", "examples", "archive"), "../archive.tar.gz"),
            (("esp_emu", "examples", "sha256"), "invalid"),
            (("esp_emu", "peripherals"), "ssd1306.wasm"),
            (("esp_emu", "peripherals"), [None]),
            (("esp_emu", "peripherals"), ["cli.py"]),
            (("esp_emu", "peripherals"), ["board.json"]),
            (("esp_emu", "peripherals"), [".wasm"]),
            (("esp_emu", "peripherals"), ["ssd1306.wasm.txt"]),
        ):
            data = copy.deepcopy(valid)
            node = data
            for key in keys[:-1]:
                node = node[key]
            node[keys[-1]] = value
            cases.append((data, ".".join(keys)))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dependencies.json"
            for data, field in cases:
                with self.subTest(field=field, data=data):
                    path.write_text(json.dumps(data), encoding="utf-8")
                    with self.assertRaises(ManifestError) as error:
                        load_manifest(path)
                    self.assertIn(field, str(error.exception))

    def test_restore_rejects_non_module_before_download(self):
        from emulator import fetch_dependencies
        source = Path(__file__).resolve().parents[3] / "emulator" / "dependencies.json"
        data = load_manifest(source)
        data["esp_emu"]["peripherals"].append("cli.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dependencies.json").write_text(json.dumps(data), encoding="utf-8")
            with (patch.object(fetch_dependencies, "EMULATOR", root),
                  patch.object(fetch_dependencies, "download") as download_file,
                  patch.object(fetch_dependencies, "install_member") as install):
                with self.assertRaisesRegex(ManifestError, "expected .wasm module"):
                    fetch_dependencies.setup()
                download_file.assert_not_called()
                install.assert_not_called()

    def test_invalid_encoding_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dependencies.json"
            for data in (b"{", b"\xff"):
                with self.subTest(data=data):
                    path.write_bytes(data)
                    with self.assertRaises(ManifestError):
                        load_manifest(path)


class SetupErrorTests(unittest.TestCase):
    def test_expected_setup_errors(self):
        from http.client import IncompleteRead
        from unittest.mock import patch
        from contextlib import redirect_stderr
        from io import StringIO
        from emulator.fetch_dependencies import main
        for error in (IncompleteRead(b"abc", 5), KeyError("micropython")):
            with self.subTest(error=error), patch("emulator.fetch_dependencies.setup", side_effect=error), redirect_stderr(StringIO()) as stderr:
                self.assertEqual(main(), 1)
                self.assertIn("Setup failed:", stderr.getvalue())
