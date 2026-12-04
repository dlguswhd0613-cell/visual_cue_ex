"""Crop a matching events.csv and PPD through the end of a chosen trial."""

import argparse
import csv
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

import pandas as pd
from packaging.version import Version

from align_photometry import fit_sync
from data_import import import_ppd


def crop(ppd_path, events_path, trial, output_path):
    if trial < 1:
        raise ValueError("Trial number must be positive")
    if output_path.exists():
        raise FileExistsError(f"Output already exists: {output_path}")

    with events_path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        columns = reader.fieldnames
        rows = list(reader)
    boundaries = [i for i, row in enumerate(rows)
                  if row["Source"] == "arduino" and row["Event"] == "TRIAL_END"
                  and row["Value"] == str(trial)]
    if len(boundaries) != 1:
        raise ValueError(f"Expected exactly one Arduino TRIAL_END for trial {trial}")
    last_row = boundaries[0]
    arduino_end_ms = int(rows[last_row]["Arduino_ms"])

    data = import_ppd(ppd_path, low_pass=None, high_pass=None)
    fs = float(data["sampling_rate"])
    events = pd.read_csv(events_path, dtype={"Value": str})
    events["Arduino_ms"] = pd.to_numeric(events.Arduino_ms, errors="coerce")
    slope, intercept, original_pairs = fit_sync(events, data["pulse_times_1"] / 1000, fs)
    ppd_end_s = slope * arduino_end_ms / 1000 + intercept
    samples_to_keep = math.floor(ppd_end_s * fs) + 1
    if not 0 < samples_to_keep <= len(data["time"]):
        raise ValueError("Trial end lies outside the PPD recording")

    with ppd_path.open("rb") as stream:
        header_length = int.from_bytes(stream.read(2), "little")
        header = json.loads(stream.read(header_length))
        raw = stream.read()
    analog_count = header.get("n_analog_signals", 2)
    baselines = Version(str(header["version"])) >= Version("1.1") and "pulsed" in header["mode"]
    sample_bytes = 2 * analog_count * (2 if baselines else 1)
    if len(raw) != len(data["time"]) * sample_bytes:
        raise ValueError("PPD sample layout does not match its header")
    header["end_time"] = (datetime.fromisoformat(header["date_time"])
                          + timedelta(seconds=(samples_to_keep - 1) / fs)).isoformat(timespec="milliseconds")
    encoded_header = json.dumps(header, ensure_ascii=False).encode("utf-8")
    if len(encoded_header) > 65535:
        raise ValueError("PPD header is too large")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_path.parent) as directory:
        folder = Path(directory)
        cropped_ppd = folder / f"{ppd_path.stem}_trials_1-{trial}.ppd"
        with cropped_ppd.open("wb") as stream:
            stream.write(len(encoded_header).to_bytes(2, "little"))
            stream.write(encoded_header)
            stream.write(raw[:samples_to_keep * sample_bytes])
        cropped_events = folder / "events.csv"
        with cropped_events.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows[:last_row + 1])

        # Confirm the pair still loads and every retained TTL has a match.
        cropped_data = import_ppd(cropped_ppd, low_pass=None, high_pass=None)
        cropped_table = pd.read_csv(cropped_events, dtype={"Value": str})
        cropped_table["Arduino_ms"] = pd.to_numeric(cropped_table.Arduino_ms, errors="coerce")
        _, _, cropped_pairs = fit_sync(cropped_table, cropped_data["pulse_times_1"] / 1000, fs)
        completed = cropped_table[cropped_table.Event == "TRIAL_END"]
        if len(completed) != trial or len(cropped_pairs) != 2 * trial:
            raise ValueError("Cropped trial or TTL count is inconsistent")

        details = {
            "last_retained_event": f"TRIAL_END,{trial}",
            "last_retained_host_timestamp": rows[last_row]["Host_Timestamp"],
            "last_retained_arduino_ms": arduino_end_ms,
            "sampling_rate_hz": fs,
            "retained_samples": samples_to_keep,
            "retained_ttl_pairs": len(cropped_pairs),
            "maximum_ttl_residual_ms": float(cropped_pairs.residual_ms.abs().max()),
            "note": "Original setup commands are preserved; later trial events and SESSION_END are omitted.",
        }
        report = folder / "cut_details.json"
        report.write_text(json.dumps(details, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary_zip = folder / "result.zip"
        with ZipFile(temporary_zip, "w", compression=ZIP_DEFLATED) as archive:
            for path in (cropped_ppd, cropped_events, report):
                archive.write(path, arcname=path.name)
        os.rename(temporary_zip, output_path)

    return details


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ppd", required=True, type=Path)
    parser.add_argument("--events", required=True, type=Path)
    parser.add_argument("--through-trial", required=True, type=int)
    parser.add_argument("--out", type=Path, help="Output ZIP path (default: beside the PPD)")
    args = parser.parse_args()
    output = args.out or args.ppd.with_name(f"{args.ppd.stem}_trials_1-{args.through_trial}.zip")
    details = crop(args.ppd, args.events, args.through_trial, output)
    print(f"Saved {output}")
    print(f"Through {details['last_retained_event']}; {details['retained_samples']} PPD samples, "
          f"{details['retained_ttl_pairs']} matching TTL pulses")


if __name__ == "__main__":
    main()
