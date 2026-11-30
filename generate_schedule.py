"""Generate a daily schedule to reuse across mice; no hardware connection."""

import argparse
from datetime import datetime
from pathlib import Path

from visualcue.config import DEFAULT_CONFIG, add_iti_arguments, apply_iti_arguments, load_config
from visualcue.schedule import generate_schedule, save_schedule


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--out", type=Path)
    add_iti_arguments(parser)
    args = parser.parse_args(argv)
    config = load_config(args.config)
    apply_iti_arguments(config, args)
    rows, seed = generate_schedule(config["session"], args.seed)
    path = args.out or Path("schedules") / f"{datetime.now():%Y%m%d_%H%M%S_%f}_visual_seed{seed}.csv"
    save_schedule(path, rows)
    print(f"{path} ({len(rows)} trials; seed={seed})")
    session = config["session"]
    print(f"ITI {session.get('iti_distribution', 'uniform')}, "
          f"{session['iti_min_s']}–{session['iti_max_s']} s; initial wait {session['initial_iti_s']} s")


if __name__ == "__main__":
    main()
