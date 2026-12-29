import argparse
import logging
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

from . import __version__
from .agent import Agent, discover
from .config import load_config
from .launcher import launch
from .registration import enroll_config
from .protocol import TrainLive, TrainLiveError
from .state import open_state


def doctor(config, api):
    bad = False
    for source in config.sources:
        try:
            runs = discover(source)
            for paths in runs.values():
                for path in paths:
                    with path.open("rb"):
                        pass
            print(f"{source.name}: {sum(map(len, runs.values()))} readable event files in {len(runs)} run(s)")
        except (OSError, ValueError) as error:
            logging.error("%s: %s", source.name, error)
            bad = True
    capabilities = api.capabilities()
    print(f"TrainLive {capabilities.get('server_version', '?')} accepts node {config.node_id}")
    return 1 if bad else 0


def main():
    parser = argparse.ArgumentParser(prog="trainlive-tb")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/trainlive-tb/config.json")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="verify log access, TLS and node credentials")
    commands.add_parser("run", help="discover and publish local runs continuously")
    enrollment = commands.add_parser("enroll", help="register this training instance with a user API key")
    enrollment.add_argument("--endpoint", required=True)
    enrollment.add_argument("--ca-file", type=Path)
    enrollment.add_argument("--logdir", type=Path, default=Path.home() / "tensorboard_log/trainlive_runs")
    enrollment.add_argument("--project", default="training")
    enrollment.add_argument("--name")
    enrollment.add_argument("--registration-file", type=Path, help=argparse.SUPPRESS)
    enrollment.add_argument("--history", choices=("new", "all"), default="new")
    backfill = commands.add_parser("backfill", help="publish one run up to the current end of its files")
    backfill.add_argument("--source", required=True)
    backfill.add_argument("--run", type=Path, required=True, help="run directory relative to the source root")
    backfill.add_argument("--project", help="use a separate TrainLive project for historical data")
    launcher = commands.add_parser("launch", help="wrap a training command and record its lifecycle")
    launcher.add_argument("--source", required=True)
    launcher.add_argument("--run", type=Path, required=True)
    launcher.add_argument("--heartbeat-seconds", type=int, default=30)
    launcher.add_argument("training", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.command == "enroll":
            config = enroll_config(args.config, args.endpoint, args.ca_file, args.logdir, args.project, args.history, args.name, args.registration_file)
            print(f"TrainLive instance: {config.instance_id} ({config.endpoint}/account)")
            return 0
        config = load_config(args.config)
        if args.command == "launch":
            command = args.training[1:] if args.training[:1] == ["--"] else args.training
            if not command or not 1 <= args.heartbeat_seconds <= 60:
                parser.error("launch needs a training command and a heartbeat interval of 1–60 seconds")
            return launch(config, args.source, args.run, command, args.heartbeat_seconds)
        api = TrainLive(config)
        if args.command == "doctor":
            return doctor(config, api)
        with open_state(config) as db:
            agent = Agent(config, db, api)
            if args.command == "backfill":
                source = next((source for source in config.sources if source.name == args.source), None)
                if source is None:
                    raise ValueError(f"unknown source: {args.source}")
                if source.history == "new" and (not args.project or args.project == source.project):
                    raise ValueError("sources with history=new need a separate --project for backfill")
                if args.project:
                    source = replace(source, project=args.project)
                remote_id = agent.backfill(source, args.run)
                if not remote_id:
                    raise ValueError("no eligible scalar data was found")
                print(f"TrainLive run: {config.endpoint}/runs/{remote_id}")
                return 0
            next_heartbeat = next_scan = 0.0
            while True:
                now = time.monotonic()
                if config.instance_id and now >= next_heartbeat:
                    try:
                        api.heartbeat()
                    except (TrainLiveError, OSError, ValueError) as error:
                        logging.warning("Instance heartbeat failed: %s", error)
                    next_heartbeat = time.monotonic() + 30
                if now >= next_scan:
                    agent.scan()
                    agent.drain()
                    next_scan = time.monotonic() + config.interval
                deadline = min(next_scan, next_heartbeat) if config.instance_id else next_scan
                time.sleep(max(0, deadline - time.monotonic()))
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, sqlite3.Error, TrainLiveError) as error:
        logging.error("%s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
