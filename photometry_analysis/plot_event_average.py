"""Plot event-aligned dF/F or lick histograms from processed_data.csv."""

import argparse
import math
from pathlib import Path
import re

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
    "cue-onset": "Cue onset (CUE_ON)",
}
SUMMARY_COLUMNS = {"post-reward-lick": "end_lick_relative_s", "reward": "reward_relative_s",
                   "cue-onset": "cue_relative_s"}
COLORS = (("#0873c8", "#3397dc", "#75bce9"), ("#008475", "#24a997", "#68c9bc"))
CUE_BASELINE_S = 2
LICK_BIN_S = .5
LICK_BAR_COLOR = "#74B7E5"
FIGURE_SIZE = (5, 6)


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
        return starts, None
    if alignment == "end-lick":
        licks = time[table.lick_count.to_numpy() > 0]
        events = np.full(len(trials), np.nan)
        for i, (start, end) in enumerate(zip(starts, ends)):
            # A lick can round to the first sample just outside the trial.
            lo, hi = licks.searchsorted([max(start, end - .050), end + 1.5 * dt])
            if hi > lo:
                nearby = licks[lo:hi]
                events[i] = nearby[np.argmin(np.abs(nearby - end))]
        return events, None

    field = SUMMARY_COLUMNS[alignment]
    summary_path = path.with_name("trial_summary.csv")
    columns = ["trial_id", "start_session_s", field]
    if alignment == "cue-onset":
        columns += ["cue_off_relative_s", "reward_relative_s"]
    if not summary_path.is_file():
        raise ValueError(f"--align {alignment} requires trial_summary.csv beside {path}")
    summary = pd.read_csv(summary_path, usecols=columns)
    summary = summary.set_index("trial_id", verify_integrity=True).reindex(trials.trial_id)
    exact_starts = summary.start_session_s.to_numpy(float)
    if not np.allclose(exact_starts, starts, rtol=0, atol=1.5 * dt):
        raise ValueError(f"{summary_path}: trial starts do not match {path.name}")
    events = exact_starts + summary[field].to_numpy(float)
    events[(events < starts - dt) | (events > ends + dt)] = np.nan
    if alignment != "cue-onset":
        return events, None

    cue_timing = summary[["cue_off_relative_s", "reward_relative_s"]].sub(summary[field], axis="index")
    cue_timing = cue_timing.rename(columns={"cue_off_relative_s": "cue_end_s", "reward_relative_s": "reward_s"})
    cue_timing["cue_end_s"] = cue_timing.cue_end_s.where(cue_timing.cue_end_s > 0)
    return events, cue_timing


def trial_sample_bounds(trials, index, sample_count):
    # The surrounding ITI is usable; adjacent trials are excluded.
    first = 0 if index == 0 else trials.stop.iat[index - 1]
    stop = sample_count if index + 1 == len(trials) else trials.start.iat[index + 1]
    return first, stop


def align_traces(table, trials, events, relative_time):
    time = table.time_session_s.to_numpy(float)
    dff = table.dff_percent.to_numpy(float)
    traces = np.full((len(trials), len(relative_time)), np.nan)
    for i, event in enumerate(events):
        if not np.isfinite(event):
            continue
        lo, hi = trial_sample_bounds(trials, i, len(time))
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


def add_cue_markers(ax, timing, cue_color, reward_color, prefix=""):
    cue_end = timing["cue_end_s"]
    reward = timing["reward_s"]
    if np.isfinite(cue_end):
        ax.axvspan(0, cue_end, color=cue_color, alpha=.14, linewidth=0, zorder=0,
                   label=f"{prefix}Cue (median {cue_end:.2f} s)")
    if np.isfinite(reward):
        ax.axvline(reward, color=reward_color, linestyle="--", linewidth=1.35,
                   label=f"{prefix}Reward (median {reward:.2f} s)")


def bin_licks(table, trials, events, edges):
    time = table.time_session_s.to_numpy(float)
    licks = table.lick_count.to_numpy(float)
    if not np.isfinite(licks).all() or (licks < 0).any() or not np.equal(licks, np.floor(licks)).all():
        raise ValueError("lick_count must contain finite nonnegative integers")
    cumulative = np.r_[0, np.cumsum(licks, dtype=np.int64)]
    counts = np.zeros(len(edges) - 1, dtype=np.int64)
    covered_trials = np.zeros_like(counts)
    has_bin = np.zeros(len(trials), dtype=bool)
    for i, event in enumerate(events):
        if not np.isfinite(event):
            continue
        lo, hi = trial_sample_bounds(trials, i, len(time))
        query = event + edges
        # A bin contributes only when the entire interval was recorded.
        stop_time = time[hi] if hi < len(time) else time[-1]
        covered = (query[:-1] >= time[lo]) & (query[1:] <= stop_time)
        positions = time.searchsorted(query, side="left")
        counts[covered] += np.diff(cumulative[positions])[covered]
        covered_trials += covered
        has_bin[i] = covered.any()
    mean = np.divide(counts, covered_trials, out=np.full(counts.shape, np.nan), where=covered_trials > 0)
    return pd.DataFrame({"bin_start_s": edges[:-1], "bin_end_s": edges[1:], "lick_count": counts,
                         "n_trials": covered_trials, "licks_per_trial": mean}), has_bin


def render_lick_histograms(groups, alignment, pre, post, out):
    pre_bins = math.floor(pre / LICK_BIN_S + 1e-9)
    post_bins = math.floor(post / LICK_BIN_S + 1e-9)
    edges = np.arange(-pre_bins, post_bins + 1) * LICK_BIN_S
    if len(edges) < 2:
        raise ValueError(f"The lick plot needs at least one full {LICK_BIN_S:g}-second bin")

    sessions = []
    for label, path in groups:
        table, trials, dt = load_recording(path)
        events, cue_timing = event_times(path, table, trials, dt, alignment)
        histogram, has_bin = bin_licks(table, trials, events, edges)
        if not has_bin.any():
            raise ValueError(f"{path}: no recorded lick bins around {ALIGNMENTS[alignment].lower()}")
        timing = cue_timing.loc[has_bin].replace([np.inf, -np.inf], np.nan).median() if cue_timing is not None else None
        sessions.append((label, histogram.assign(group=label, alignment=alignment), timing))

    # Share a count scale across separate figures so bar heights can be compared.
    peak = max(histogram.licks_per_trial.max() for _, histogram, _ in sessions)
    out.parent.mkdir(parents=True, exist_ok=True)
    for i, (label, histogram, timing) in enumerate(sessions):
        fig, ax = plt.subplots(figsize=FIGURE_SIZE, layout="constrained")
        ax.bar(histogram.bin_start_s + LICK_BIN_S / 2, histogram.licks_per_trial,
               width=LICK_BIN_S * .94, color=LICK_BAR_COLOR)
        if timing is not None:
            add_cue_markers(ax, timing, "#45b8c5", "#ab6f27")
        ax.spines[["top", "right"]].set_visible(False)
        ax.set_xticks(np.arange(math.ceil(-pre), math.floor(post) + 1))
        ax.set(title=f"{label} · Licks in {LICK_BIN_S:g} s bins", xlim=(-pre, post),
               ylim=(0, peak * 1.08 if peak else 1), ylabel=f"Licks per trial / {LICK_BIN_S:g} s bin",
               xlabel=f"Time from {ALIGNMENTS[alignment].lower()} (s)")
        prefix = out
        if len(sessions) > 1:
            slug = re.sub(r"[^\w-]+", "_", label).strip("_") or "session"
            prefix = out.with_name(f"{out.name}_{i + 1:02d}_{slug}")
        fig.savefig(prefix.with_suffix(".png"), dpi=220)
        fig.savefig(prefix.with_suffix(".pdf"))
        plt.close(fig)
        histogram.to_csv(prefix.with_suffix(".csv"), index=False, float_format="%.9g")
        print(f"{label}: saved lick histogram to {prefix.with_suffix('.png')}")


def render(groups, alignment, pre, post, out, *, poster=False, overlay=False, zero_at_cue=False):
    cue_aligned = alignment == "cue-onset"
    if zero_at_cue and not cue_aligned:
        raise ValueError("--zero-at-cue requires --align cue-onset")
    recordings = [(label, path, *load_recording(path)) for label, path in groups]
    # Native rate for one file; use the slower sampling grid when comparing two files.
    dt = max(recording[-1] for recording in recordings)
    pre_steps = math.floor(pre / dt + 1e-6)
    post_steps = math.floor(post / dt + 1e-6)
    baseline_steps = math.floor(CUE_BASELINE_S / dt + 1e-6) if cue_aligned and not zero_at_cue else 0
    # Read the full baseline even when the figure shows a shorter pre-cue window.
    steps = np.arange(-max(pre_steps, baseline_steps), post_steps + 1)
    relative_time = steps * dt
    visible = steps >= -pre_steps
    plot_time = relative_time[visible]
    baseline_window = (steps == 0) if zero_at_cue else (steps >= -baseline_steps) & (steps < 0)
    baseline_label = "at cue onset (0 s)" if zero_at_cue else f"−{CUE_BASELINE_S} to 0 s before cue"
    if len(plot_time) < 2:
        raise ValueError("Time window must span at least one sample interval")

    panel_count = 1 if overlay else len(groups) + 1
    fig, grid = plt.subplots(panel_count, 1, figsize=FIGURE_SIZE, squeeze=False,
                             sharex=True, sharey=True, layout="constrained")
    axes = grid[:, 0]
    axes[0].set_title("Session comparison" if overlay else "All trials")
    fig.supylabel(r"$\Delta F/F$ (%)")
    overlay_colors = plt.get_cmap("tab10" if len(groups) <= 10 else "tab20").colors
    curves = []
    baselines = {}
    for i, (label, path, table, trials, sample_dt) in enumerate(recordings):
        events, cue_timing = event_times(path, table, trials, sample_dt, alignment)
        aligned = align_traces(table, trials, events, relative_time)
        traces = aligned[:, visible]
        has_trace = np.isfinite(traces).any(axis=1)
        if not has_trace.any():
            raise ValueError(f"{path}: no usable {ALIGNMENTS[alignment].lower()} events")
        if cue_aligned:
            # Center the all-trial average. Every stage uses the same session offset.
            baseline_trace = pd.DataFrame(aligned[has_trace][:, baseline_window]).mean().to_numpy()
            if not baseline_trace.size or not np.isfinite(baseline_trace).all():
                raise ValueError(f"{path}: insufficient baseline data {baseline_label}")
            baseline = float(baseline_trace.mean())
            baselines[label] = baseline
            traces -= baseline
            print(f"{label}: subtracted session baseline {baseline:.6g}% {baseline_label}")
        print(f"{label}: {np.isfinite(events).sum()} / {len(trials)} trials with an alignment event")
        color = overlay_colors[i % len(overlay_colors)] if overlay else COLORS[i][0]
        curves.append(add_curve(axes[0], plot_time, traces, label, color)
                      .assign(group=label, stage="All", alignment=alignment))

        timing = None
        if cue_timing is not None:
            timing = cue_timing.loc[has_trace].replace([np.inf, -np.inf], np.nan).median()
            if len(groups) == 1:
                add_cue_markers(axes[0], timing, "#45b8c5", "#ab6f27")
            else:
                add_cue_markers(axes[0], timing, color, color, f"{label} ")

        if not overlay:
            ax = axes[i + 1]
            ax.set_title(f"{label} · session progression")
            # Split chronological trial order before omitting trials without an event.
            first, second = len(trials) // 3, 2 * len(trials) // 3
            for stage, subset, stage_color in zip(STAGES, np.split(traces, [first, second]), COLORS[i]):
                curves.append(add_curve(ax, plot_time, subset, stage, stage_color)
                              .assign(group=label, stage=stage, alignment=alignment))
            if timing is not None:
                add_cue_markers(ax, timing, "#45b8c5", "#ab6f27")

    for ax in axes:
        if poster:
            ax.set_xticks(np.arange(math.ceil(-pre), math.floor(post) + 1))
            ax.set_yticks(np.arange(-1, 1.51, .5))
            ax.set_ylim(-1, 1.5)
            ax.grid(False)
        else:
            ax.axvline(0, color="#555555", linestyle=":" if cue_aligned else "--", linewidth=1, zorder=1)
            ax.axhline(0, color="#aaaaaa", linestyle=":", linewidth=.8, zorder=0)
            session_lines = [line for line in ax.lines if line.get_linestyle() == "-"] if overlay else None
            ax.legend(handles=session_lines, frameon=False, fontsize=9)
        ax.spines[["top", "right"]].set_visible(False)
        ax.set_xlim(-pre, post)
    axes[-1].set_xlabel("Time from cue onset (s)" if cue_aligned else "Time from event (s)")
    baseline_note = f"  |  session baseline {baseline_label}" if cue_aligned else ""
    fig.suptitle(f"0 s = {ALIGNMENTS[alignment]}\nMean ± SEM across trials{baseline_note}", fontsize=10)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out.with_suffix(".png"), dpi=220)
    fig.savefig(out.with_suffix(".pdf"))
    plt.close(fig)
    results = pd.concat(curves, ignore_index=True)
    if cue_aligned:
        results["session_baseline_dff_percent"] = results.group.map(baselines)
    results.to_csv(out.with_suffix(".csv"), index=False, float_format="%.9g")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", nargs=2, action="append", metavar=("LABEL", "CSV"), required=True,
                        help="Repeat to add another session to the figure")
    parser.add_argument("--align", choices=ALIGNMENTS,
                        help="Default: end-lick, or cue-onset for overlay. Cue and reward modes read trial_summary.csv")
    parser.add_argument("--pre", type=float, help="Seconds before event (default: 5, or 2 for poster)")
    parser.add_argument("--post", type=float, help="Seconds after event (default: 10, or 7 for poster)")
    parser.add_argument("--poster", action="store_true",
                        help="Use 1 s ticks and a -1..1.5 y-axis with no legend or zero reference lines")
    parser.add_argument("--overlay", action="store_true", help="Plot all session means together in one panel")
    parser.add_argument("--lick-histogram", action="store_true", help="Save a separate 0.5 s lick histogram for each session")
    parser.add_argument("--zero-at-cue", action="store_true",
                        help="Center each session at cue onset instead of the 2 s pre-cue mean")
    parser.add_argument("--out", type=Path, default=Path("event_average"), help="Output filename prefix")
    args = parser.parse_args()
    if len({label for label, _ in args.group}) != len(args.group):
        parser.error("Use a distinct label for each group")
    if len(args.group) > len(COLORS) and not (args.overlay or args.lick_histogram):
        parser.error("Use --overlay or --lick-histogram to plot more than two groups")
    alignment = args.align or ("cue-onset" if args.overlay or args.lick_histogram else "end-lick")
    short_window = args.poster or args.lick_histogram
    pre = args.pre if args.pre is not None else (2 if short_window else 5)
    post = args.post if args.post is not None else (7 if short_window else 10)
    if not all(math.isfinite(value) and value > 0 for value in (pre, post)):
        parser.error("--pre and --post must be positive finite durations")
    try:
        groups = [(label, Path(path)) for label, path in args.group]
        if args.lick_histogram:
            render_lick_histograms(groups, alignment, pre, post, args.out)
        else:
            render(groups, alignment, pre, post, args.out, poster=args.poster, overlay=args.overlay,
                   zero_at_cue=args.zero_at_cue)
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
