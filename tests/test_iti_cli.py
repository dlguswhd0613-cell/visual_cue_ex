"""ITI choices must reach saved schedules and session metadata before USB opens."""
import contextlib
import csv
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from generate_schedule import main as generate_main
from visualcue.config import load_config
from visualcue.runner import Experiment, main as run_main


class ITICLITests(unittest.TestCase):
    def test_generator_and_experiment_use_the_same_selected_distribution(self):
        schedules = {}
        for distribution in ("uniform", "exponential"):
            with self.subTest(distribution=distribution), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config = load_config()
                config["session"]["seed"] = 123
                config_path = root / "config.json"
                config_path.write_text(json.dumps(config))
                original = config_path.read_bytes()
                options = ["--config", str(config_path), "--iti-distribution", distribution,
                           "--iti-min-s", "30", "--iti-max-s", "40", "--iti-exponential-scale-s", "2.5"]
                schedule_path = root / "selected.csv"
                output = io.StringIO()
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                        patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}), \
                        patch.object(Experiment, "run"):
                    generate_main(options + ["--out", str(schedule_path)])
                    result = run_main(options + ["--simulate", "--outdir", str(root / "data")])
                self.assertEqual(result, 0, output.getvalue())
                saved = next((root / "data").iterdir())
                self.assertEqual((saved / "schedule.csv").read_bytes(), schedule_path.read_bytes())
                metadata = json.loads((saved / "metadata.json").read_text())
                session = metadata["config"]["session"]
                self.assertEqual(session["iti_distribution"], distribution)
                self.assertEqual((session["iti_min_s"], session["iti_max_s"]), (30, 40))
                self.assertEqual(session["iti_exponential_scale_s"], 2.5)
                self.assertEqual(metadata["status"], "cancelled")
                self.assertEqual(config_path.read_bytes(), original)
                with schedule_path.open() as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(len(rows), 100)
                self.assertEqual(rows[0]["ITI_Duration_S"], "90")
                self.assertEqual(sum(row["Cue"] == "CS+" for row in rows), 50)
                self.assertTrue(all(30 <= int(row["ITI_Duration_S"]) <= 40 for row in rows[1:]))
                schedules[distribution] = rows
        self.assertNotEqual(schedules["uniform"], schedules["exponential"])

    def test_invalid_settings_rejected_before_usb_or_schedule_write(self):
        for options in (["--iti-min-s", "41", "--iti-max-s", "30"],
                        ["--iti-exponential-scale-s", "0"],
                        ["--iti-exponential-scale-s", "nan"]):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as directory, \
                    contextlib.redirect_stderr(io.StringIO()), \
                    patch("visualcue.transport.SerialBoard") as serial:
                self.assertEqual(run_main(options + ["--outdir", directory]), 1)
                serial.assert_not_called()
                schedule_path = Path(directory) / "invalid.csv"
                with self.assertRaises(ValueError):
                    generate_main(options + ["--out", str(schedule_path)])
                self.assertFalse(schedule_path.exists())

    def test_saved_schedule_accepts_range_but_rejects_generation_options(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            schedule_path = root / "selected.csv"
            bounds = ["--iti-min-s", "30", "--iti-max-s", "40"]
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                    patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}), patch.object(Experiment, "run"):
                generate_main(bounds + ["--iti-distribution", "exponential", "--out", str(schedule_path)])
                result = run_main(bounds + ["--simulate", "--schedule", str(schedule_path),
                                           "--outdir", str(root / "data")])
            self.assertEqual(result, 0, output.getvalue())
            saved = next((root / "data").iterdir())
            self.assertEqual((saved / "schedule.csv").read_bytes(), schedule_path.read_bytes())
            for choice in (["--iti-distribution", "uniform"], ["--iti-exponential-scale-s", "2.5"]):
                with contextlib.redirect_stderr(io.StringIO()), \
                        patch("visualcue.transport.SerialBoard") as serial, self.assertRaises(SystemExit):
                    run_main(["--schedule", str(schedule_path)] + choice)
                serial.assert_not_called()
