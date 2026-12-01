"""Gabor cue timing, rendered contrast, and complete simulated sessions."""
import contextlib
import csv
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from visualcue.config import GABOR_CONFIG, configure_gabor_condition, load_config, validate_config
from visualcue.recording import SessionLog
from visualcue.runner import Experiment, main
from visualcue.schedule import generate_schedule
from visualcue.simulated_board import SimulatedBoard
from visualcue.stimulus import make_gabor


class Clock:
    def __init__(self):
        self.now = 0.

    def __call__(self):
        return self.now

    def ns(self):
        return round(self.now * 1e9)

    def sleep(self, seconds):
        self.now += seconds

    def tick(self, frequency):
        self.sleep(.01)


class GaborConditionTests(unittest.TestCase):
    def test_previous_gabor_and_fifty_rewards_with_valid_timelines(self):
        old = load_config(GABOR_CONFIG.with_name("gabor.json"))
        for condition, delay, duration in ((1, 4000, 1000), (2, 3000, 2000)):
            config = load_config(GABOR_CONFIG)
            configure_gabor_condition(config, condition)
            validate_config(config)
            self.assertEqual(config["stimulus"], old["stimulus"])
            self.assertEqual(config["display"]["background_gray"], 0)
            patch = make_gabor(**config["stimulus"], background_gray=0)
            center = config["stimulus"]["diameter_px"] // 2
            self.assertGreaterEqual(int(patch[center, center, 0]), 250)
            session = config["session"]
            self.assertEqual((session["cue_delay_ms"], session["cue_duration_ms"]), (delay, duration))
            self.assertEqual(session["reward_at_ms"] - delay - duration, 1000)
            rows, _ = generate_schedule(session, 123)
            self.assertEqual(len(rows), 50)
            self.assertTrue(all(row["Rewarded"] == 1 for row in rows))
            self.assertEqual(rows[0]["ITI_Duration_S"], 90)
            self.assertTrue(all(30 <= row["ITI_Duration_S"] <= 40 for row in rows[1:]))

    def test_ramp_pixels_increase_for_one_second_then_hold_and_reset(self):
        import pygame
        config = load_config(GABOR_CONFIG)
        configure_gabor_condition(config, 2)
        rows, seed = generate_schedule(config["session"], 123)
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}), \
                patch("visualcue.runner.time.monotonic_ns", clock.ns), \
                contextlib.redirect_stdout(io.StringIO()):
            recording = SessionLog(Path(directory), "test", config, rows, seed, True)
            board = SimulatedBoard(clock=clock)
            try:
                app = Experiment(config, board, recording, rows, windowed=True)
                app.active = True
                # Inspect display rendering without sending protocol commands.
                with patch.object(app, "send"):
                    app.handle_event("CUE_REQUEST", 1)
                    expected = make_gabor(**config["stimulus"], background_gray=0).swapaxes(0, 1)

                    def pixels():
                        return pygame.surfarray.array3d(app.screen)[app.target.left:app.target.right,
                                                                  app.target.top:app.target.bottom]

                    self.assertTrue(np.all(pixels() == 0))
                    clock.now = .5
                    app.update_cue()
                    np.testing.assert_allclose(pixels(), expected.astype(float) / 2, atol=2)
                    clock.now = 1.
                    app.update_cue()
                    np.testing.assert_array_equal(pixels(), expected)
                    clock.now = 1.75
                    app.update_cue()
                    np.testing.assert_array_equal(pixels(), expected)
                    clock.now = 2.
                    app.update_cue()
                    self.assertTrue(np.all(pixels() == 0))
                    app.handle_event("CUE_REQUEST", 2)
                    self.assertTrue(np.all(pixels() == 0))
            finally:
                recording.close()
                pygame.quit()

    def test_complete_sessions_in_both_modes_record_cues_rewards_and_itis(self):
        import pygame
        for condition in (1, 2):
            for task in ("operant", "pavlovian"):
                clock = Clock()
                board = SimulatedBoard(clock=clock)
                output = io.StringIO()
                with self.subTest(condition=condition, task=task), tempfile.TemporaryDirectory() as directory, \
                        patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}), \
                        patch("visualcue.runner.time.monotonic", clock), \
                        patch("visualcue.runner.time.monotonic_ns", clock.ns), \
                        patch("visualcue.runner.time.sleep", clock.sleep), \
                        patch.object(pygame.time, "Clock", return_value=clock), \
                        patch("visualcue.simulated_board.SimulatedBoard", return_value=board), \
                        contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    result = main(["--condition", str(condition), "--task", task, "--simulate",
                                   "--autostart", "--exit-when-done", "--outdir", directory,
                                   "--iti-distribution", "exponential", "--iti-min-s", "30", "--iti-max-s", "40"],
                                  gabor_conditions=True)
                    self.assertEqual(result, 0, output.getvalue())
                    folder = next(Path(directory).iterdir())
                    metadata = json.loads((folder / "metadata.json").read_text())
                    self.assertEqual(metadata["status"], "completed")
                    self.assertEqual(metadata["completed_trials"], 50)
                    self.assertEqual(metadata["gabor_condition"], condition)
                    with (folder / "events.csv").open() as stream:
                        events = list(csv.DictReader(stream))
                    by_kind = {}
                    for event in events:
                        by_kind.setdefault(event["Event"], []).append(event)
                    for name in ("TRIAL_START", "TRIAL_END", "CUE_ON", "CUE_OFF", "REWARD_ON",
                                 "REWARD_OFF", "CUE_TRIGGER_ON", "REWARD_TRIGGER_ON", "ITI_START",
                                 f"CONDITION{condition}_ON"):
                        self.assertEqual(len(by_kind[name]), 50, name)
                    self.assertNotIn("ERROR", by_kind)
                    self.assertNotIn("NO_REWARD", by_kind)
                    for start, cue, off, reward, marker in zip(
                            by_kind["TRIAL_START"], by_kind["CUE_ON"], by_kind["CUE_OFF"],
                            by_kind["REWARD_ON"], by_kind["REWARD_TRIGGER_ON"]):
                        t = lambda e: int(e["Arduino_ms"])
                        self.assertEqual(t(reward) - t(start), 6000)
                        self.assertEqual(t(reward) - t(marker), 100)
                        self.assertAlmostEqual(t(reward) - t(cue), 2000 if condition == 1 else 3000, delta=20)
                        self.assertAlmostEqual(t(reward) - t(off), 1000, delta=30)
                    self.assertFalse(board.valve_on or board.trigger_on)

    def test_condition_is_required_and_incompatible_shape_config_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main([], gabor_conditions=True)
        with self.assertRaisesRegex(ValueError, "Gabor stimulus"):
            configure_gabor_condition(load_config(), 1)
