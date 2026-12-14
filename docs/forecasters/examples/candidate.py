"""Train and evaluate a candidate on a test pilot. No activation or scheduling."""

import argparse
import json
import os
from pathlib import Path
import time
from uuid import UUID

import httpx


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pilot", required=True, type=UUID)
    parser.add_argument(
        "--cutoff", required=True, help="Training cutoff with UTC offset"
    )
    parser.add_argument(
        "--first-issue", help="First issue with UTC offset, defaults to the cutoff"
    )
    parser.add_argument("--end", required=True, help="Last observation with UTC offset")
    parser.add_argument("--zone", default="Europe/Brussels")
    parser.add_argument(
        "--country", default="BE", help="Empty string disables public holidays"
    )
    parser.add_argument(
        "--kind", choices=["sim", "reg", "reg_prob", "timestral"], default="reg"
    )
    parser.add_argument("--minutes", type=int, choices=[15, 30, 60, 120], default=30)
    parser.add_argument(
        "--snapshot", type=UUID, help="Select a frozen calendar-only model"
    )
    parser.add_argument(
        "--csv",
        type=Path,
        help="Preview a history file and exit unless --import-history is set",
    )
    parser.add_argument("--import-history", action="store_true")
    parser.add_argument("--stride", type=int, default=1440)
    args = parser.parse_args()
    if args.snapshot and args.kind == "timestral":
        parser.error("Timestral requires live history")
    if args.import_history and not args.csv:
        parser.error("--import-history requires --csv")
    base = (
        os.environ["EV_API"].rstrip("/") + f"/forecaster/pilot/{args.pilot}/management/"
    )
    headers = {"Authorization": "Bearer " + os.environ["EV_TOKEN"]}
    with httpx.Client(base_url=base, headers=headers, timeout=60) as client:

        def request(path, data=None):
            response = (
                client.get(path) if data is None else client.post(path, json=data)
            )
            response.raise_for_status()
            return response.json()

        def wait(run):
            print(run["kind"], run["id"], flush=True)
            deadline = time.monotonic() + 3600
            while run["status"] in ("queued", "running"):
                if time.monotonic() > deadline:
                    raise TimeoutError("Poll this operation again using its ID")
                time.sleep(2)
                run = request("operations/" + run["id"])
            if run["status"] != "ready":
                raise RuntimeError(run["summary"])
            return run

        if args.csv:
            contents = args.csv.read_text(encoding="utf-8-sig")
            preview = request("history", {"csv": contents})
            print(json.dumps(preview))
            if preview["rejected"] or not args.import_history:
                return
            result = request(
                "history", {"csv": contents, "confirmation": preview["digest"]}
            )
            if result["rejected"]:
                raise RuntimeError("History changed since preview")
            print("Imported", result["imported"])
        options = {"input_mode": "calendar_only" if args.snapshot else "live"}
        if args.country:
            options["calendar"] = {"country": args.country}
        if args.snapshot:
            options["snapshot_id"] = str(args.snapshot)
        if args.kind == "timestral":
            options.update(timestral_size=123, history_weeks=2)
        else:
            options["statistics_resolution_minutes"] = args.minutes
        job = dict(
            kind=args.kind,
            timezone=args.zone,
            freq="15min",
            horizon=96,
            options=options,
        )
        fit = wait(
            request(
                "train",
                {"job": job, "end": args.cutoff, "label": "API example " + args.kind},
            )
        )
        print("Training", fit["summary"])
        evaluation = wait(
            request(
                "backtest",
                {
                    "version_id": fit["id"],
                    "start": args.first_issue or args.cutoff,
                    "end": args.end,
                    "stride_minutes": args.stride,
                },
            )
        )
        if warning := evaluation["config"].get("warning"):
            print("Warning:", warning)
        print("Metrics", evaluation["summary"]["metrics"]["all"])
        points = request("operations/" + evaluation["id"] + "/series/0")
        print("First target", points[0])


if __name__ == "__main__":
    main()
