import re
from pathlib import Path
import unittest


class PublicFilesTests(unittest.TestCase):
    def test_public_text_omits_machine_specific_absolute_paths(self):
        root = Path(__file__).resolve().parent.parent
        private_path = re.compile(r"(?i)(?<![\w])[A-Z]:[\\/]|(?<![\w])/(?:users|home)/")
        files = [
            *root.glob("README*.md"), *root.joinpath("docs").glob("*.md"),
            *root.joinpath("src", "mcuops").glob("*.py"),
            root / "pyproject.toml", root / "uv.lock",
        ]
        for path in files:
            with self.subTest(path=path.relative_to(root)):
                self.assertIsNone(private_path.search(path.read_text(encoding="utf-8")))
