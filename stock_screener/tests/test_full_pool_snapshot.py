import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pandas as pd

from research.full_pool_snapshot import FullPoolSnapshot
from scripts.convert_full_pool_snapshot import convert


class FullPoolSnapshotTests(unittest.TestCase):
    def test_archive_keeps_first_complete_run_and_original_ranking(self):
        with TemporaryDirectory() as directory:
            snapshot = FullPoolSnapshot(directory, "task", "2025-08-15", list("abcde"), ["index"])
            snapshot.capture("a", pd.DataFrame({"date": ["2025-08-15", "2025-08-18"], "close": [10, 11]}), "feed")
            with self.assertRaises(ValueError):
                snapshot.publish(["a"], 6)
            with self.assertRaises(ValueError):
                snapshot.publish(["z"], 5)
            self.assertFalse(snapshot.path.exists())
            snapshot.publish(["b", "a"], 5)
            snapshot.publish(["a"], 5)
            with gzip.open(snapshot.path, "rt") as source:
                payload = json.load(source)
            self.assertEqual(payload["top20_codes"], ["b", "a"])
            self.assertEqual(len(payload["quotes"]["a"]["bars"]), 1)
            self.assertEqual(payload["pool_codes"], list("abcde"))

    def test_conversion_keeps_pool_fingerprints_and_rejects_invalid_inputs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "snapshot.json.gz", root / "inputs"
            bar = dict(date="2025-08-15", open=10, high=11, low=9, close=10, volume=100)
            payload = {
                "version": 1, "market": "A", "task_id": "task", "date": "2025-08-15",
                "captured_at": "2025-08-15T16:00:00+08:00", "pool_types": ["index"],
                "pool_codes": list("abcde"), "top20_codes": ["b", "a"],
                "quotes": {code: {"source": "reviewed-feed", "available_at": "2025-08-15T15:30:00+08:00",
                                  "bars": [bar.copy()]} for code in "abcde"},
            }

            def save():
                source.write_bytes(gzip.compress(json.dumps(payload).encode()))

            save()
            with self.assertRaisesRegex(ValueError, "unreviewed"):
                convert(source, output, {"another-feed"})
            payload["quotes"]["a"]["available_at"] = "2025-08-15T14:59:59+08:00"
            save()
            with self.assertRaisesRegex(ValueError, "close window"):
                convert(source, output, {"reviewed-feed"})
            payload["quotes"]["a"]["available_at"] = "2025-08-15T15:31:00+08:00"
            missing = payload["quotes"].pop("e")
            save()
            with self.assertRaisesRegex(ValueError, "complete pool"):
                convert(source, output, {"reviewed-feed"})
            self.assertFalse(output.exists())
            payload["quotes"]["e"] = missing
            save()
            convert(source, output, {"reviewed-feed"})
            task = json.loads((output / "task.json").read_text())
            self.assertEqual(task["bars_available_at"], "2025-08-15T15:31:00+08:00")
            self.assertEqual(task["eligible_codes"], list("abcde"))
            self.assertEqual(len(task["bars_sha256"]), 64)
            self.assertEqual(len(task["snapshot_sha256"]), 64)
            self.assertEqual(pd.read_parquet(output / "daily.parquet").code.tolist(), list("abcde"))
            self.assertEqual(json.loads((output / "candidates.json").read_text())["codes"], ["b", "a"])
