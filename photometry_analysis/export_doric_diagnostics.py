"""Export compact signal, TTL, and video timing data from a Doric/MP4 pair."""

import argparse
import csv
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

import h5py
import imageio_ffmpeg
import numpy as np


TIME_NAMES = {"time", "times", "timestamp", "timestamps"}
FRAME_ROW = re.compile(r"\bn:\s*(\d+)\s+pts:\s*(-?\d+)")
TIME_BASE = re.compile(r"config in time_base:\s*(\d+/\d+)")
EXPORT_LIMIT = 32 * 1024 * 1024


def json_value(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist() if value.size <= 24 else {"shape": value.shape, "dtype": str(value.dtype)}
    return str(value)


def is_vector(dataset):
    return (dataset.ndim >= 1 and dataset.size > 1 and sum(dim != 1 for dim in dataset.shape) == 1
            and dataset.dtype.kind in "bifu")


def matching_time(dataset):
    group = dataset.parent
    while True:
        for name in group:
            if name.lower() not in TIME_NAMES:
                continue
            candidate = group.get(name)
            if isinstance(candidate, h5py.Dataset) and is_vector(candidate) and candidate.size == dataset.size:
                return candidate
        if group.name == "/":
            return None
        group = group.parent


def export_doric(path, output):
    report = {"file": path.name, "groups": {}, "datasets": {}}
    traces = {}
    with h5py.File(path, "r") as source, (output / "digital_transitions.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["dataset", "time_dataset", "sample_index", "time_native", "previous_state", "state"])
        report["groups"]["/"] = dict(source.attrs)
        vectors = []

        def inspect(name, item):
            if isinstance(item, h5py.Group):
                if item.attrs:
                    report["groups"][item.name] = dict(item.attrs)
                return
            if not isinstance(item, h5py.Dataset):
                return
            report["datasets"][item.name] = dict(shape=item.shape, dtype=str(item.dtype), attrs=dict(item.attrs))
            if is_vector(item) and name.rsplit("/", 1)[-1].lower() not in TIME_NAMES:
                vectors.append(item.name)

        source.visititems(inspect)
        sample_budget = max(1, min(150_000, 700_000 // max(len(vectors), 1)))
        for i, name in enumerate(vectors, start=1):
            dataset = source[name]
            meta = report["datasets"][name]
            values = np.asarray(dataset).reshape(-1).astype(float)
            clock = matching_time(dataset)
            time = np.asarray(clock, dtype=float).reshape(-1) if clock is not None else np.arange(values.size)
            meta["time_dataset"] = clock.name if clock is not None else None
            meta["time_start"] = float(time[0])
            meta["time_end"] = float(time[-1])
            meta["time_strictly_increasing"] = bool(np.isfinite(time).all() and np.all(np.diff(time) > 0))
            if meta["time_strictly_increasing"]:
                meta["median_time_step"] = float(np.median(np.diff(time)))

            # Flag discrete channels without assuming that a named channel is the camera TTL.
            sampled = values[::max(1, values.size // 10_000)]
            levels = np.unique(sampled)
            if levels.size <= 16:
                levels = np.unique(values)
            if levels.size <= 16 and np.isfinite(levels).all():
                changes = np.r_[0, np.flatnonzero(values[1:] != values[:-1]) + 1]
                meta["discrete_levels"] = levels.tolist()
                meta["transition_count"] = len(changes) - 1
                for index in changes:
                    writer.writerow([name, meta["time_dataset"] or "", int(index), float(time[index]),
                                     float(values[index - 1]) if index else "", float(values[index])])

            # Store a compact, time-stamped block mean for each signal. TTL transitions above are unbinned.
            stride = math.ceil(values.size / sample_budget)
            starts = np.arange(0, values.size, stride)
            counts = np.diff(np.r_[starts, values.size])
            key = f"signal_{i:03d}"
            traces[f"{key}_time"] = np.add.reduceat(time, starts) / counts
            traces[f"{key}_values"] = np.add.reduceat(values, starts) / counts
            meta.update(export_key=key, samples_per_block=stride)

    (output / "doric_channels.json").write_text(json.dumps(report, indent=2, default=json_value), encoding="utf-8")
    np.savez_compressed(output / "doric_traces.npz", **traces)


def export_video(ffmpeg, path, output):
    metadata = []
    rate = None
    count = 0
    command = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-copyts", "-i", str(path),
               "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", "showinfo=checksum=0", "-f", "null", "-"]
    with (output / "video_frame_pts.csv").open("w", newline="", encoding="utf-8") as stream, \
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace") as process:
        writer = csv.writer(stream)
        writer.writerow(["frame_index", "pts_ticks", "time_base", "pts_s"])
        for line in process.stderr:
            if len(metadata) < 35 and "showinfo" not in line:
                metadata.append(line.rstrip().replace(str(path), path.name))
            time_base = TIME_BASE.search(line)
            if time_base:
                rate = Fraction(time_base.group(1))
            frame = FRAME_ROW.search(line)
            if frame and rate is not None:
                _, ticks = map(int, frame.groups())
                writer.writerow([count, ticks, str(rate), f"{ticks * float(rate):.12g}"])
                count += 1
        if process.wait() != 0 or count == 0:
            raise ValueError("FFmpeg could not extract video frame timestamps\n" + "\n".join(metadata[-5:]))
    (output / "video_info.json").write_text(json.dumps({"file": path.name, "frame_count": count,
        "ffmpeg_stream_info": metadata}, indent=2, ensure_ascii=False), encoding="utf-8")
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--doric", type=Path, required=True)
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path("doric_export"))
    parser.add_argument("--preview-start", type=float, default=0, help="Preview start in video elapsed seconds")
    parser.add_argument("--preview-seconds", type=float, default=60, help="Preview length, up to 120 s (0 disables)")
    args = parser.parse_args()
    if not math.isfinite(args.preview_start) or args.preview_start < 0:
        parser.error("--preview-start must be finite and nonnegative")
    if not 0 <= args.preview_seconds <= 120:
        parser.error("--preview-seconds must be from 0 to 120")

    args.out.mkdir(parents=True, exist_ok=True)
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    try:
        with TemporaryDirectory(dir=args.out) as directory:
            work = Path(directory)
            export_doric(args.doric, work)
            print("Doric signals exported. Reading video frame timestamps...", flush=True)
            frames = export_video(ffmpeg, args.video, work)
            archive = args.out / "doric_diagnostics.zip"
            with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
                for path in sorted(work.iterdir()):
                    bundle.write(path, path.name)
        print(f"Saved {archive} ({frames} video frames)", flush=True)
        if archive.stat().st_size > EXPORT_LIMIT:
            print("Archive exceeds 32 MiB; send its individual files separately.", flush=True)

        if args.preview_seconds:
            preview = args.out / f"video_preview_from_{args.preview_start:g}s.mp4"
            print(f"Creating {args.preview_seconds:g} s preview from {args.preview_start:g} s...", flush=True)
            subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-ss",
                            str(args.preview_start), "-i", str(args.video), "-t", str(args.preview_seconds),
                            "-map", "0:v:0", "-an", "-vf", "scale=-2:360", "-c:v", "libx264", "-preset", "fast",
                            "-crf", "28", "-maxrate", "900k", "-bufsize", "1800k", "-pix_fmt", "yuv420p",
                            "-movflags", "+faststart", str(preview)], check=True)
            print(f"Saved {preview} (preview time resets to zero; original frame times are in the ZIP)")
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
