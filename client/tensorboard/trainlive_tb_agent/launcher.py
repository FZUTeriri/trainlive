import logging
import os
import signal
import subprocess
import time
from contextlib import contextmanager
from uuid import uuid4

from .agent import Agent, run_id
from .state import connect_state


def now_ms():
    return time.time_ns() // 1_000_000


@contextmanager
def forward_signals():
    state = {"child": None, "signal": None}

    def forward(signum, _frame=None):
        state["signal"] = signum
        child = state["child"]
        if child is None:
            return
        try:
            if os.name == "posix":
                os.killpg(child.pid, signum)
            else:
                child.terminate()
        except ProcessLookupError:
            pass

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield state, forward
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def launch(config, source_name, relative, command, heartbeat_seconds):
    source = next((source for source in config.sources if source.name == source_name), None)
    if source is None:
        raise ValueError(f"unknown source: {source_name}")
    if relative.is_absolute() or '..' in relative.parts or len(relative.parts) != source.run_depth:
        raise ValueError(f"--run must be a relative path with {source.run_depth} components")
    logdir = (source.root / relative).resolve()
    if logdir != source.root / relative:
        raise ValueError("--run must not traverse symlinks")
    logdir.mkdir(parents=True, exist_ok=True)
    if any(logdir.rglob('events.out.tfevents.*')):
        raise ValueError("launch requires a new run directory without existing TensorBoard event files")

    key = run_id(config, source, relative)
    name = relative.as_posix() if relative.parts else source.root.name
    with forward_signals() as (state, forward), connect_state(config) as db:
        agent = Agent(config, db, None)
        agent.cutoff(source)
        started = now_ms()
        with db:
            result = db.execute("INSERT OR IGNORE INTO runs (id, project, name, started, session) VALUES (?, ?, ?, ?, ?)",
                                (key, source.project, name, started, str(uuid4())))
            if not result.rowcount:
                raise ValueError("run already exists; use a new --run path for this invocation")
            db.execute("INSERT INTO launches (run, source, relative) VALUES (?, ?, ?)",
                       (key, source_name, relative.as_posix()))
            agent.stage_lifecycle(key, "run.heartbeat", started, status="running", counters={})

        environment = dict(os.environ, TRAINLIVE_TB_LOGDIR=str(logdir))
        if state["signal"] is not None:
            code = -state["signal"]
        else:
            try:
                with subprocess.Popen(command, env=environment, start_new_session=os.name == "posix") as child:
                    state["child"] = child
                    if state["signal"] is not None:
                        forward(state["signal"])
                    while True:
                        try:
                            code = child.wait(timeout=heartbeat_seconds)
                            break
                        except subprocess.TimeoutExpired:
                            if child.poll() is None and state["signal"] is None:
                                with db:
                                    agent.stage_lifecycle(key, "run.heartbeat", now_ms(),
                                                         status="running", counters={})
                    state["child"] = None
            except OSError as error:
                logging.error("Cannot start training command: %s", error)
                code = 127
        cancelled = state["signal"] or (-code if code < 0 else None)
        status = "aborted" if cancelled else "failed" if code else "finished"
        exit_code = (128 + cancelled) if cancelled else code
        with db:
            db.execute("UPDATE launches SET finished=?, status=?, exit_code=? WHERE run=?",
                       (now_ms(), status, exit_code, key))
    return exit_code
