"""Pi display, session supervision and event recording."""

import argparse
import copy
import os
import select
import sys
import time
from pathlib import Path

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

from .config import (DEFAULT_CONFIG, GABOR_CONFIG, add_iti_arguments, apply_iti_arguments,
                     configuration_command, configure_gabor_condition, load_config, photometry_command)
from .recording import SessionLog
from .schedule import generate_schedule, load_schedule
from .stimulus import make_gabor, SquareGrating, square_geometry


class TerminalStartInput:
    """Poll a POSIX/SSH terminal without blocking display or Arduino polling."""

    def __init__(self):
        self.fd = None
        self.pending = b""
        if os.name == "posix" and sys.stdin is not None and sys.stdin.isatty():
            self.fd = sys.stdin.fileno()

    def poll(self):
        if self.fd is None or not select.select([self.fd], [], [], 0)[0]:
            return False
        chunk = os.read(self.fd, 4096)
        if not chunk:  # EOF must never start a session.
            self.fd = None
            return False
        self.pending += chunk
        start = False
        while b"\n" in self.pending:
            line, self.pending = self.pending.split(b"\n", 1)
            if line.strip().lower() == b"start":
                start = True
            else:
                print("To start, type start and press Enter. Ctrl+C quits.", flush=True)
        return start


def parse_event(line):
    parts = line.split(",")
    if len(parts) != 3:
        raise ValueError(f"Unexpected Arduino protocol line: {line!r}; upload the visual-task firmware")
    timestamp, event, value = parts
    if not timestamp.isdigit() or not event or not value.lstrip("-").isdigit():
        raise ValueError(f"Invalid Arduino event: {line!r}")
    return int(timestamp), event, int(value)


class Experiment:
    def __init__(self, config, board, recording, rows, windowed=False):
        import pygame
        self.pg = pygame
        self.config = config
        self.board = board
        self.recording = recording
        self.rows = rows
        self.started = False
        self.active = False
        self.done = False
        self.cue_on_ns = None
        self.cue_trial = None
        self.last_received = time.monotonic()
        self.last_ping = 0.0
        self.gray = config["display"]["background_gray"]
        self.gabor_condition = config["session"].get("gabor_condition")
        self.ramp = self.gabor_condition == 2
        self.animation_frame = 0
        pygame.display.init()
        display = config["display"]
        sizes = pygame.display.get_desktop_sizes()
        index = display["screen_index"]
        if index >= len(sizes):
            raise ValueError(f"Display {index} not found; available: {len(sizes)}")
        fullscreen = display["fullscreen"] and not windowed
        size = sizes[index] if fullscreen else (display["window_width"], display["window_height"])
        stimulus = config["stimulus"]
        self.square = stimulus.get("type") == "square_grating"
        geometry = square_geometry(stimulus) if self.square else None
        extent = geometry["diagonal_px"] + 3 if self.square else stimulus["diameter_px"]
        if extent > min(size):
            raise ValueError(f"Stimulus exceeds display {size}; check stimulus size and calibration")
        if self.square and fullscreen and pygame.display.get_driver() != "dummy" and size[0] != stimulus["screen_width_px"]:
            raise ValueError("Fullscreen width differs from stimulus.screen_width_px; calibrate the actual display before using visual angles")
        flags = pygame.FULLSCREEN if fullscreen else 0
        # SCALED requests SDL vsync. Native resolution preserves physical pixel size.
        # The dummy driver used by CI has no hardware renderer or vsync.
        self.vsync_requested = pygame.display.get_driver() != "dummy"
        if self.vsync_requested:
            flags |= pygame.SCALED
        self.screen = pygame.display.set_mode(size, flags, display=index, vsync=int(self.vsync_requested))
        pygame.display.set_caption("Visual cue experiment")
        pygame.mouse.set_visible(False)
        self.show_gray()
        if self.square:
            self.grating = SquareGrating(stimulus, self.gray)
            self.cue_rewarded = 1
            self.animation_frame = 0
            pixels = self.grating.frame(1, 0)
            self.texture = pygame.surfarray.make_surface(pixels.swapaxes(0, 1)).convert()
            self.recording.metadata["stimulus_geometry"] = dict(geometry,
                cs_plus_orientation_deg=45, cs_minus_orientation_deg=0,
                screen_width_cm=stimulus["screen_width_cm"], screen_width_px=stimulus["screen_width_px"],
                viewing_distance_cm=stimulus["viewing_distance_cm"], visual_angle_deg=stimulus["visual_angle_deg"],
                drift_direction="down", carrier_orientation="horizontal", phase_reset_each_trial=True,
                animation_timing="elapsed time; target refresh rate, not measured display frames")
        else:
            pixels = make_gabor(**stimulus, background_gray=self.gray)
            self.texture = pygame.surfarray.make_surface(pixels.swapaxes(0, 1)).convert()
            if self.gabor_condition:
                self.recording.metadata["gabor_condition"] = self.gabor_condition
                self.recording.metadata["gabor_contrast"] = dict(
                    profile="linear_ramp_then_hold" if self.ramp else "constant", maximum=stimulus["contrast"],
                    animation_rate_hz=60 if self.ramp else None,
                    ramp_duration_ms=1000 if self.ramp else 0, maximum_hold_ms=1000,
                    timing="Duration starts at DISPLAY_ON; reward uses the Arduino TRIAL_START clock",
                    brightness="On black, contrast scales pixel brightness; physical luminance needs calibration")
        width, height = self.screen.get_size()
        self.target = self.texture.get_rect(center=(width // 2, height // 2))
        self.recording.metadata["display"] = {"resolution": list(self.screen.get_size()),
            "stimulus_center_px": list(self.target.center),
            "driver": pygame.display.get_driver(), "vsync_requested": self.vsync_requested,
            "timing_note": "DISPLAY_ON/OFF timestamps are software flip returns, not measured photons"}
        self.recording.save_metadata()

    def show_gray(self):
        self.screen.fill((self.gray,) * 3)
        self.pg.display.flip()
        return time.monotonic_ns()

    def send(self, command):
        self.board.write_line(command)
        if command != "PING":
            self.recording.event("COMMAND", command)

    def ping(self):
        if time.monotonic() - self.last_ping >= .5:
            self.send("PING")
            self.last_ping = time.monotonic()

    def read_events(self):
        result = []
        failure = None
        for line in self.board.read_lines():
            if not line:
                continue
            try:
                timestamp, event, value = parse_event(line)
            except ValueError as error:
                self.recording.event("INVALID_SERIAL_LINE", line)
                failure = error
                continue
            self.last_received = time.monotonic()
            if event != "PONG":
                self.recording.event(event, value, timestamp, "arduino")
            if event == "ERROR":
                failure = RuntimeError(f"Arduino ERROR {value}; see firmware protocol comments")
            result.append((timestamp, event, value))
        if failure:
            raise failure
        return result

    def exchange(self, command, expected, value, timeout=3):
        self.send(command)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for event in self.pg.event.get():
                if event.type == self.pg.QUIT or (event.type == self.pg.KEYDOWN and event.key in (self.pg.K_ESCAPE, self.pg.K_q)):
                    raise KeyboardInterrupt
            self.ping()
            try:
                replies = self.read_events()
            except RuntimeError as error:
                hint = ""
                if command == "LICK_END_CAPS":
                    hint = (" Post-reward lick trial endings require the lick-end Uno sketch: "
                            "arduino/HEADFIXED_ARDUINO/HEADFIXED_ARDUINO.ino.")
                elif command.startswith("TASK "):
                    hint = (" Upload the task-selectable Uno sketch: "
                            "arduino/HEADFIXED_ARDUINO/HEADFIXED_ARDUINO.ino.")
                raise RuntimeError(f"{error}; command={command!r}.{hint}") from error
            for _, kind, actual in replies:
                if kind == "SESSION_ABORTED":
                    raise RuntimeError(f"Arduino aborted during configuration: {actual}")
                if kind == expected == "TRIGGERS_OK" and actual != value:
                    raise RuntimeError("Upload the updated Uno sketch: shared D7 triggers require TRIGGERS_OK,2")
                if kind == expected and actual == value:
                    return
            time.sleep(.005)
        raise TimeoutError(f"No {expected},{value} acknowledgment for {command!r}")

    def prepare(self, simulated=False):
        # The Uno resets on serial open; keep the background visible during boot.
        if not simulated:
            deadline = time.monotonic() + 2.2
            while time.monotonic() < deadline:
                for event in self.pg.event.get():
                    if event.type == self.pg.QUIT or (event.type == self.pg.KEYDOWN and event.key in (self.pg.K_ESCAPE, self.pg.K_q)):
                        raise KeyboardInterrupt
                time.sleep(.01)
        self.exchange("HELLO", "READY", 1)
        task = self.config["session"].get("task", "operant")
        # CONFIG defaults to Operant on both the lick-end and selectable sketches.
        if task == "operant":
            self.exchange("LICK_END_CAPS", "LICK_END_CAPS", 1)
        self.exchange(configuration_command(self.config), "CONFIG_OK", len(self.rows))
        if task == "pavlovian":
            self.exchange("TASK 1", "TASK_OK", 1)
        trigger_command = photometry_command(self.config)
        if trigger_command:
            self.exchange(trigger_command, "TRIGGERS_OK", 2)
        for row in self.rows:
            self.exchange(f"TRIAL {row['Trial']} {row['ITI_Duration_S']} {row['Rewarded']}", "TRIAL_OK", row["Trial"])
        self.recording.metadata["status"] = "ready"
        task_number = 1 if task == "pavlovian" else 2
        self.recording.metadata["task"] = task
        self.recording.metadata["task_number"] = task_number
        self.recording.metadata["cue_protocol"] = self.config["session"].get("cue_protocol", "all_rewarded")
        self.recording.metadata["trial_end_rule"] = (
            "reward_at_plus_post_reward" if task == "pavlovian"
            else "post_reward_lick_and_valve_closed")
        self.recording.save_metadata()
        print(f"Task {task_number}: {task.capitalize()} task", flush=True)
        if self.gabor_condition:
            print(f"Gabor Condition{self.gabor_condition}: cue starts {3 if self.ramp else 2} s before reward, "
                  f"{'1 s linear ramp then 1 s at maximum contrast' if self.ramp else 'maximum contrast for 1 s'}, "
                  f"{len(self.rows)} rewarded trials", flush=True)
        if self.config["session"].get("cue_protocol") == "square_discrimination":
            plus = sum(row["Rewarded"] for row in self.rows)
            print(f"Cues: CS+ diamond 45 degrees, {plus} rewarded; CS- square 0 degrees, {len(self.rows)-plus} unrewarded.", flush=True)
        print("Ready. SPACE on the display=start, ESC=abort, Q=quit. One session per run.", flush=True)

    def start(self):
        if self.started:
            return
        self.started = self.active = True
        self.recording.metadata["status"] = "running"
        self.recording.save_metadata()
        self.send("START")
        print("START sent. Waiting for Arduino SESSION_START. Ctrl+C in this terminal stops the session.", flush=True)

    def abort(self, reason):
        # Stop physical outputs before any possibly blocking display or disk operation.
        self.board.write_line("STOP")
        self.show_gray()
        self.cue_on_ns = None
        self.recording.event("COMMAND", "STOP")
        self.recording.event("HOST_ABORT", reason)
        self.active = False
        self.started = self.done = True
        self.recording.metadata["status"] = "aborted"
        self.recording.metadata["abort_reason"] = reason
        self.recording.save_metadata()

    def handle_event(self, kind, value):
        if kind == "CUE_REQUEST":
            if not self.active or self.cue_on_ns is not None:
                raise RuntimeError("Unexpected cue request")
            if not 1 <= value <= len(self.rows):
                raise RuntimeError("Cue trial index is outside the loaded schedule")
            row = self.rows[value - 1]
            if self.square:
                self.cue_rewarded = row["Rewarded"]
                self.animation_frame = 0
                pixels = self.grating.frame(self.cue_rewarded, 0)
                self.pg.surfarray.blit_array(self.texture, pixels.swapaxes(0, 1))
            if self.ramp:
                self.animation_frame = 0
                self.texture.set_alpha(0)
            self.screen.fill((self.gray,) * 3)
            self.screen.blit(self.texture, self.target)
            self.pg.display.flip()
            self.cue_on_ns = time.monotonic_ns()
            self.cue_trial = value
            self.send(f"CUE_ON {value}")
            self.recording.event("DISPLAY_ON", value, at_ns=self.cue_on_ns)
            if self.gabor_condition:
                self.recording.event(f"CONDITION{self.gabor_condition}_ON", value, at_ns=self.cue_on_ns)
                self.recording.event("CUE_CONTRAST", 0 if self.ramp else self.config["stimulus"]["contrast"],
                                     at_ns=self.cue_on_ns)
            if self.square:
                cue = "CS+" if row["Rewarded"] else "CS-"
                self.recording.event("CS_PLUS_ON" if row["Rewarded"] else "CS_MINUS_ON", value, at_ns=self.cue_on_ns)
                print(f"CUE: trial {value}, {cue}, {'diamond 45 deg' if row['Rewarded'] else 'square 0 deg'}", flush=True)
        elif kind in ("SESSION_END", "SESSION_ABORTED"):
            self.show_gray()
            self.cue_on_ns = None
            self.active = False
            self.done = True
            self.recording.metadata["status"] = "completed" if kind == "SESSION_END" else "aborted"
            if kind == "SESSION_END":
                self.recording.metadata.setdefault("end_reason", "trial_count")
                self.recording.metadata["completed_trials"] = value
            self.recording.save_metadata()
            print(f"{kind}: {value}. Background remains until Q.", flush=True)
        elif kind == "READY" and self.started:
            raise RuntimeError("Arduino reset during session")
        elif kind == "SESSION_START":
            print(f"SESSION_START: {value}. Session started; initial marker and ITI precede the first trial.", flush=True)
        elif kind == "ITI_DURATION_S":
            print(f"ITI_DURATION_S: {value}s", flush=True)
        elif kind in ("TRIAL_START", "TRIAL_END", "REWARD_ON", "NO_REWARD", "LICK", "WAIT_LICK", "ITI_START"):
            print(f"{kind}: {value}", flush=True)

    def update_cue(self):
        if self.cue_on_ns is None:
            return
        duration_ms = self.config["session"]["cue_duration_ms"]
        elapsed_s = (time.monotonic_ns() - self.cue_on_ns) / 1_000_000_000
        if elapsed_s * 1000 < duration_ms:
            if self.square:
                frame = int(elapsed_s * self.config["stimulus"]["animation_rate_hz"])
                if frame != self.animation_frame:
                    pixels = self.grating.frame(self.cue_rewarded, elapsed_s)
                    self.pg.surfarray.blit_array(self.texture, pixels.swapaxes(0, 1))
                    self.screen.blit(self.texture, self.target)
                    self.pg.display.flip()
                    self.animation_frame = frame
            elif self.ramp:
                frame = int(elapsed_s * 60)
                if frame != self.animation_frame and self.animation_frame < 60:
                    fraction = min(1., elapsed_s)
                    self.texture.set_alpha(round(255 * fraction))
                    self.screen.fill((self.gray,) * 3)
                    self.screen.blit(self.texture, self.target)
                    self.pg.display.flip()
                    self.animation_frame = frame
                    self.recording.event("CUE_CONTRAST", f"{fraction * self.config['stimulus']['contrast']:.6f}")
            return
        off_ns = self.show_gray()
        elapsed_ms = (off_ns - self.cue_on_ns) / 1_000_000
        self.recording.event("DISPLAY_OFF", self.cue_trial, at_ns=off_ns)
        self.recording.event("CUE_ELAPSED_MS", f"{elapsed_ms:.3f}")
        self.cue_on_ns = None
        if elapsed_ms - duration_ms > self.config["display"]["max_cue_overrun_ms"]:
            self.abort(f"Cue display overrun: {elapsed_ms:.3f} ms")
            return
        self.send(f"CUE_OFF {self.cue_trial}")

    def run(self, autostart=False, exit_when_done=False):
        terminal = TerminalStartInput() if not autostart else None
        if autostart:
            self.start()
        elif terminal.fd is not None:
            print("Waiting for SSH terminal input: type start and press Enter to begin. Ctrl+C quits.", flush=True)
        else:
            print("No interactive SSH terminal detected. Press SPACE on the stimulus display to start.", flush=True)
        timer = self.pg.time.Clock()
        while True:
            for event in self.pg.event.get():
                if event.type == self.pg.QUIT or (event.type == self.pg.KEYDOWN and event.key == self.pg.K_q):
                    if self.active:
                        self.abort("window closed")
                    return
                if event.type == self.pg.KEYDOWN:
                    if event.key == self.pg.K_SPACE:
                        self.start()
                    elif event.key == self.pg.K_ESCAPE:
                        self.abort("operator pressed ESC")
                if event.type == self.pg.WINDOWFOCUSLOST and self.active:
                    self.abort("stimulus window lost focus")
            if not self.started and terminal is not None and terminal.poll():
                self.start()
            self.ping()
            for _, kind, value in self.read_events():
                self.handle_event(kind, value)
            self.update_cue()
            if time.monotonic() - self.last_received > 2.0:
                raise TimeoutError("Arduino response timeout; stopping session")
            if self.done and exit_when_done:
                return
            timer.tick(240)


def main(argv=None, *, gabor_conditions=False):
    parser = argparse.ArgumentParser(description="Raspberry Pi visual cue task + Arduino CSV recording")
    parser.add_argument("--config", type=Path, default=GABOR_CONFIG if gabor_conditions else DEFAULT_CONFIG)
    if gabor_conditions:
        parser.add_argument("--condition", type=int, choices=(1, 2), required=True,
                            help="1: maximum contrast from reward -2 to -1 s; 2: ramp from -3 to -2 s, hold to -1 s")
    parser.add_argument("--port", "--com", dest="port", help="Uno USB serial port, e.g. /dev/ttyACM0 or COM3")
    parser.add_argument("--mouse-id", "--mice", dest="mouse_id", default="mouse01")
    parser.add_argument("--outdir", type=Path, default=Path("data"))
    parser.add_argument("--schedule", type=Path)
    add_iti_arguments(parser)
    parser.add_argument("--task", choices=("1", "2", "pavlovian", "operant"),
                        help="1/pavlovian: timed trial end; 2/operant: wait for post-reward lick. Overrides session.task.")
    parser.add_argument("--simulate", action="store_true", help="Use simulated Arduino; no hardware commands")
    parser.add_argument("--demo", action="store_true", help="Simulation only: 4 balanced shape trials (3 for legacy Gabor), initial delay 0, ITI 1 s")
    parser.add_argument("--autostart", action="store_true", help="Start immediately instead of waiting for terminal start + Enter or display SPACE")
    parser.add_argument("--exit-when-done", action="store_true")
    parser.add_argument("--windowed", action="store_true")
    args = parser.parse_args(argv)
    if args.demo and not args.simulate:
        parser.error("--demo requires --simulate")
    if args.demo and args.schedule:
        parser.error("--demo creates its own schedule; omit --schedule")
    if args.schedule and (args.iti_distribution is not None or args.iti_exponential_scale_s is not None):
        parser.error("--schedule reads fixed ITIs from CSV. Choose a distribution in generate_schedule.py "
                     "when creating that CSV, or omit --schedule to generate a new schedule for this run.")
    board = recording = app = None
    exit_code = 0
    try:
        config = copy.deepcopy(load_config(args.config))
        if gabor_conditions:
            configure_gabor_condition(config, args.condition)
        if args.port:
            config["serial"]["port"] = args.port
        config["session"]["task"] = ({"1": "pavlovian", "2": "operant"}.get(args.task, args.task)
                                     if args.task else config["session"].get("task", "operant"))
        if args.demo:
            count = 4 if config["session"].get("cue_protocol") == "square_discrimination" else 3
            config["session"].update(trials=count, initial_iti_s=0, iti_min_s=1, iti_max_s=1)
        apply_iti_arguments(config, args)
        if args.schedule:
            rows, seed = load_schedule(args.schedule, config["session"]), None
            print(f"ITI schedule loaded from {args.schedule}", flush=True)
        else:
            rows, seed = generate_schedule(config["session"])
            session = config["session"]
            print(f"ITI {session.get('iti_distribution', 'uniform')}, "
                  f"{session['iti_min_s']}–{session['iti_max_s']} s; "
                  f"initial wait {session['initial_iti_s']} s", flush=True)
        recording = SessionLog(args.outdir, args.mouse_id, config, rows, seed, args.simulate)
        if args.simulate:
            from .simulated_board import SimulatedBoard
            board = SimulatedBoard()
            print("SIMULATION: no Arduino connected; synthetic lick events.", flush=True)
        else:
            from .transport import SerialBoard
            board = SerialBoard(config["serial"]["port"], config["serial"]["baud"])
        app = Experiment(config, board, recording, rows, args.windowed)
        print(f"Session records: {recording.path}", flush=True)
        app.prepare(simulated=args.simulate)
        app.run(args.autostart, args.exit_when_done)
        if not app.started:
            recording.metadata["status"] = "cancelled"
            recording.save_metadata()
        if recording.metadata["status"] == "aborted":
            exit_code = 1
    except (Exception, KeyboardInterrupt) as error:
        exit_code = 1
        if board:
            try:
                board.write_line("STOP")
            except Exception:
                pass
        print(f"Stopped: {type(error).__name__}: {error}", file=sys.stderr)
        if recording:
            recording.event("HOST_ERROR", f"{type(error).__name__}: {error}")
            recording.metadata["status"] = "failed"
            recording.metadata["error"] = str(error)
            recording.save_metadata()
    finally:
        needs_stop = board is not None and (recording is None or recording.metadata["status"] != "completed")
        if needs_stop:
            try:
                board.write_line("STOP")
            except Exception:
                pass
        if app:
            try:
                app.show_gray()
            except Exception:
                pass
        if board:
            try:
                # Confirm safe stop before closing USB. Firmware watchdog also handles crashes.
                deadline = time.monotonic() + (.5 if needs_stop else .02)
                acknowledged = False
                while time.monotonic() < deadline:
                    lines = board.read_lines()
                    for line in lines:
                        try:
                            timestamp, event, value = parse_event(line)
                            if recording and event != "PONG":
                                recording.event(event, value, timestamp, "arduino")
                            acknowledged |= event == "SESSION_ABORTED"
                        except ValueError:
                            if recording:
                                recording.event("INVALID_SERIAL_LINE", line)
                    if acknowledged:
                        break
                    time.sleep(.01)
            except Exception:
                pass
            finally:
                board.close()
        if recording:
            recording.close()
        if "pygame" in sys.modules:
            sys.modules["pygame"].quit()
    return exit_code
