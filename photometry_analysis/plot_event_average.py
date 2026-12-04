"""Plot lick- or trial-aligned dF/F means and SEM from processed_data.csv."""

import argparse
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


STAGES = ("Early", "Middle", "Late")
ALIGNMENTS = {
    "end-lick": "Lick near trial end",
    "trial-start": "Trial start",
    "post-reward-lick": "First post-reward lick (Operant)",
    "reward": "Reward onset",
}
SUMMARY_COLUMNS = {"post-reward-lick": "end_lick_relative_s", "reward": "reward_relative_s"}
COLORS = (("#0873c8", "#3397dc", "#75bce9"), ("#008475", "#24a997", "#68c9bc"))


def load_recording(path):
    columns = ["time_session_s", "trial_id", "dff_percent", "lick_count"]
    table = pd.read_csv(path, usecols=columns)
    time = table.time_session_s.to_numpy(float)
    if len(time) < 2 or not np.isfinite(time).all() or np.any(np.diff(time) <= 0):
        raise ValueError(f"{path}: expected a strictly increasing time_session_s column")
    dt = (time[-1] - time[0]) / (len(time) - 1)
    if not np.allclose(np.diff(time), dt, rtol=0.05, atol=1e-6):
        raise ValueError(f"{path}: expected continuous, regularly sampled processed_data.csv")
    ids = table.trial_id.to_numpy(int)
    edges = np.r_[0, np.flatnonzero(np.diff(ids)) + 1, len(ids)]
    starts, stops = edges[:-1], edges[1:]
    is_trial = ids[starts] > 0
    trials = pd.DataFrame({"trial_id": ids[starts[is_trial]], "start": starts[is_trial],
                           "stop": stops[is_trial]})
    if trials.empty or trials.trial_id.duplicated().any():
        raise ValueError(f"{path}: expected one contiguous block per trial")
    return table, trials, dt


def event_times(path, table, trials, dt, alignment):
    time = table.time_session_s.to_numpy(float)
    starts = time[trials.start.to_numpy()]
    ends = time[trials.stop.to_numpy() - 1]
    if alignment == "trial-start":
        return starts
    if alignment == "end-lick":
        licks = time[table.lick_count.to_numpy() > 0]
        events = np.full(len(trials), np.nan)
        for i, (start, end) in enumerate(zip(starts, ends)):
            # A lick can round to the first sample just outside the trial.
            lo, hi = licks.searchsorted([max(start, end - .050), end + 1.5 * dt])
            if hi > lo:
                nearby = licks[lo:hi]
                events[i] = nearby[np.argmin(np.abs(nearby - end))]
        return events

    field = SUMMARY_COLUMNS[alignment]
    summary_path = path.with_name("trial_summary.csv")
    summary = pd.read_csv(summary_path, usecols=["trial_id", "start_session_s", field])
    summary = summary.set_index("trial_id", verify_integrity=True).reindex(trials.trial_id)
    exact_starts = summary.start_session_s.to_numpy(float)
    if not np.allclose(exact_starts, starts, rtol=0, atol=1.5 * dt):
        raise ValueError(f"{summary_path}: trial starts do not match {path.name}")
    events = exact_starts + summary[field].to_numpy(float)
    events[(events < starts - dt) | (events > ends + dt)] = np.nan
    return events


def align_traces(table, trials, events, relative_time):
    time = table.time_session_s.to_numpy(float)
    dff = table.dff_percent.to_numpy(float)
    traces = np.full((len(trials), len(relative_time)), np.nan)
    for i, event in enumerate(events):
        if not np.isfinite(event):
            continue
        # The surrounding ITI is usable; adjacent trials are excluded.
        lo = 0 if i == 0 else trials.stop.iat[i - 1]
        hi = len(time) if i + 1 == len(trials) else trials.start.iat[i + 1]
        traces[i] = np.interp(event + relative_time, time[lo:hi], dff[lo:hi], left=np.nan, right=np.nan)
    return traces


def add_curve(ax, time, traces, label, color):
    values = pd.DataFrame(traces)
    mean = values.mean().to_numpy()
    sem = values.sem().to_numpy()
    n = values.count().to_numpy()
    total = int(np.any(np.isfinite(traces), axis=1).sum())
    if total:
        ax.plot(time, mean, lw=1.7, color=color, label=f"{label} (n={total})")
        ax.fill_between(time, mean - sem, mean + sem, color=color, alpha=.20, linewidth=0)
    return pd.DataFrame({"time_s": time, "mean_dff_percent": mean, "sem_dff_percent": sem,
                         "n_trials_at_time": n, "n_trials_total": total})


def render(groups, alignment, pre, post, out):
    recordings = [(label, path, *load_recording(path)) for label, path in groups]
    # Native rate for one file; use the slower sampling grid when comparing two files.
    dt = max(recording[-1] for recording in recordings)
    relative_time = np.arange(-math.floor(pre / dt + 1e-6), math.floor(post / dt + 1e-6) + 1) * dt
    if len(relative_time) < 2:
        raise ValueError("Time window must span at least one sample interval")

    fig, axes = plt.subplots(1, len(groups) + 1, figsize=(4.3 * (len(groups) + 1), 3.6),
                             sharey=True, layout="constrained")
    axes[0].set(title="All trials", ylabel=r"$\Delta F/F$ (%)")
    curves = []
    for i, (label, path, table, trials, sample_dt) in enumerate(recordings):
        events = event_times(path, table, trials, sample_dt, alignment)
        traces = align_traces(table, trials, events, relative_time)
        if not np.isfinite(traces).any():
            raise ValueError(f"{path}: no usable {ALIGNMENTS[alignment].lower()} events")
        print(f"{label}: {np.isfinite(events).sum()} / {len(trials)} trials with an alignment event")
        curves.append(add_curve(axes[0], relative_time, traces, label, COLORS[i][0])
                      .assign(group=label, stage="All", alignment=alignment))

        ax = axes[i + 1]
        ax.set_title(f"{label} · session progression")
        # Split chronological trial order before omitting trials without an event.
        first, second = len(trials) // 3, 2 * len(trials) // 3
        for stage, subset, color in zip(STAGES, np.split(traces, [first, second]), COLORS[i]):
            curves.append(add_curve(ax, relative_time, subset, stage, color)
                          .assign(group=label, stage=stage, alignment=alignment))

    for ax in axes:
        ax.axvline(0, color="#555555", linestyle="--", linewidth=1, zorder=1)
        ax.axhline(0, color="#aaaaaa", linestyle=":", linewidth=.8, zorder=0)
        ax.spines[["top", "right"]].set_visible(False)
        ax.legend(frameon=False, fontsize=9)
        ax.set(xlim=(-pre, post), xlabel="Time from event (s)")
    fig.suptitle(f"0 s = {ALIGNMENTS[alignment]}  |  mean ± SEM across trials", fontsize=11)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out.with_suffix(".png"), dpi=220)
    fig.savefig(out.with_suffix(".pdf"))
    plt.close(fig)
    pd.concat(curves, ignore_index=True).to_csv(out.with_suffix(".csv"), index=False, float_format="%.9g")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", nargs=2, action="append", metavar=("LABEL", "CSV"), required=True,
                        help="Repeat for an optional second data set")
    parser.add_argument("--align", choices=ALIGNMENTS, default="end-lick",
                        help="Reward modes read trial_summary.csv beside each input file")
    parser.add_argument("--pre", type=float, default=5, help="Seconds before event (default: 5)")
    parser.add_argument("--post", type=float, default=10, help="Seconds after event (default: 10)")
    parser.add_argument("--out", type=Path, default=Path("event_average"), help="Output filename prefix")
    args = parser.parse_args()
    if len(args.group) > 2 or len({label for label, _ in args.group}) != len(args.group):
        parser.error("Provide one or two groups with distinct labels")
    if not all(math.isfinite(value) and value > 0 for value in (args.pre, args.post)):
        parser.error("--pre and --post must be positive finite durations")
    try:
        render([(label, Path(path)) for label, path in args.group], args.align, args.pre, args.post, args.out)
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
