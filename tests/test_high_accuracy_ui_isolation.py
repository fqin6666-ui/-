import unittest
from pathlib import Path
from unittest.mock import patch

from card_maker_ui import server


class _FinishedProcess:
    stdout = []

    @staticmethod
    def wait():
        return 0


class HighAccuracyUiIsolationTests(unittest.TestCase):
    def test_stale_client_cannot_disable_high_accuracy_or_reuse_output(self):
        captured = {}

        def capture_command(args):
            captured["args"] = args
            return ["fake-batch-command"]

        config = {
            "clientEdition": "legacy-cached-page",
            "highAccuracyMatch": False,
            "outputDir": r"C:\Users\Example\Documents\作图平台\outputs\old-run",
            "workbook": r"E:\orders\订单信息.xlsx",
            "templateRoot": r"D:\templates",
            "rows": [2],
            "globalFallback": True,
            "similarityWeights": {"full": 45, "border": 55, "center": 0},
        }

        with (
            patch.object(server, "batch_command", side_effect=capture_command),
            patch.object(server.subprocess, "Popen", return_value=_FinishedProcess()),
            patch.object(server, "load_results", return_value={"items": []}),
            patch.object(server, "add_history_entry"),
            patch.object(server, "update_history_entry"),
            patch.object(server, "row_attributes_for_rows", return_value={}),
            patch.object(server.time, "strftime", return_value="20260718-235959"),
        ):
            job_id = server.create_job("make", "test")
            server.run_make_job(job_id, config)

        args = captured["args"]
        self.assertIn("--high-accuracy-match", args)
        output = Path(args[args.index("--output-dir") + 1])
        self.assertEqual(output, server.OUTPUTS_DIR / "ui-run-20260718-235959")


if __name__ == "__main__":
    unittest.main()
