"""UI profile discovery without touching live accounts or creating agents."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from paseo_flow import paseo_transport as transport
from paseo_flow import router


class Sources(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config_dir = Path(folder.name)
        swap = patch.object(router, "CONFIG_DIR", self.config_dir)
        swap.start()
        self.addCleanup(swap.stop)

    def resolve(self, name, notes="", bindings=None, reports=()):
        provider, model = name.split("/", 1)
        path = self.config_dir / "usage-sources.json"
        if bindings is None:
            if path.exists():
                path.unlink()
        else:
            path.write_text(
                bindings if isinstance(bindings, str) else json.dumps(bindings),
                encoding="utf-8",
            )
        result = transport._profiles(
            {"providers": [{"provider": provider, "available": True}]},
            [{"provider": provider, "model": model, "notes": notes}],
            [
                {"sourceId": key, "id": key, "report": {"status": "available"}}
                for key in reports
            ],
        )
        item = result["profiles"][0]
        return item["usageReportIds"] if item["available"] else None

    def test_new_model_and_missing_bindings_default(self):
        self.assertEqual(self.resolve("p/new", reports=["p"]), ["p"])
        self.assertEqual(self.resolve("pi/vendor/new", reports=["vendor"]), ["vendor"])
        self.assertEqual(
            self.resolve("p/new", bindings={"p/old": ["s"]}, reports=["s"]),
            ["s"],
        )

    def test_new_source_requires_known_binding(self):
        self.assertIsNone(
            self.resolve("p/new", "Notes\npaseo-flow: role=reader usage=cloud", reports=["cloud"])
        )
        self.assertIsNone(self.resolve("p/new", reports=["other"]))
        self.assertIsNone(self.resolve("p/new", bindings={"p/old": "unmetered"}))

    def test_no_bypass(self):
        self.assertEqual(
            self.resolve("p/new", "paseo-flow: usage=extra", reports=["p", "extra"]),
            ["p", "extra"],
        )
        self.assertIsNone(self.resolve("p/new", "paseo-flow: usage=unmetered", reports=["p"]))
        self.assertIsNone(self.resolve("p/new", "paseo-flow: usage=foo usage=bar"))
        self.assertIsNone(
            self.resolve("p/new", "paseo-flow: role=reader\npaseo-flow: role=implementer")
        )
        self.assertIsNone(
            self.resolve("p/new", bindings={"p/a": ["s"], "p/b": ["x"]}, reports=["s", "x"])
        )


if __name__ == "__main__":
    unittest.main()
