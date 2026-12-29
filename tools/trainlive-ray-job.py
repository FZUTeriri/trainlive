#!/usr/bin/env python3
"""Run a Ray Job in the foreground for the TrainLive launcher."""

import argparse
import asyncio
import json
import os
import shlex
import signal
import sys
import time
from threading import Thread
from uuid import uuid4

from ray.job_submission import JobSubmissionClient
from requests.exceptions import RequestException


def follow_logs(client, job_id):
    async def stream():
        async for chunk in client.tail_job_logs(job_id):
            print(chunk, end='', flush=True)

    try:
        asyncio.run(stream())
    except (RuntimeError, OSError, RequestException) as error:
        print(f'[Ray] 日志流中断，仍继续跟踪作业状态：{error}', file=sys.stderr)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--address', required=True)
    parser.add_argument('--runtime-env-json', required=True)
    parser.add_argument('entrypoint', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    entrypoint = args.entrypoint[1:] if args.entrypoint[:1] == ['--'] else args.entrypoint
    if not entrypoint or not os.environ.get('TRAINLIVE_TB_LOGDIR'):
        parser.error('run this helper via trainlive-tb launch and pass a training command')

    runtime = json.loads(args.runtime_env_json)
    runtime.setdefault('env_vars', {})['TENSORBOARD_DIR'] = os.environ['TRAINLIVE_TB_LOGDIR']
    stop = False

    def request_stop(_signum, _frame):
        nonlocal stop
        stop = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, request_stop)
    client = JobSubmissionClient(args.address)
    job_id = f'trainlive-{uuid4().hex}'
    if stop:
        return cancelled()
    try:
        client.submit_job(entrypoint=shlex.join(entrypoint), submission_id=job_id, runtime_env=runtime)
    except (RuntimeError, RequestException):
        # A lost submit response may still leave a job running under this ID.
        try:
            client.get_job_status(job_id)
        except (RuntimeError, RequestException):
            raise SystemExit(f'[Ray] 无法确认作业是否提交成功。作业 ID：{job_id}')
    print(f'[Ray] {job_id}', flush=True)
    logs = Thread(target=follow_logs, args=(client, job_id), daemon=True)
    logs.start()

    stop_sent = False
    previous_error = None
    while True:
        try:
            info = client.get_job_info(job_id)
            status = info.status.value
            if status in ('SUCCEEDED', 'FAILED', 'STOPPED'):
                break
            if stop and not stop_sent:
                print(f'[Ray] 请求取消 {job_id}', flush=True)
                stop_sent = client.stop_job(job_id)
            previous_error = None
        except (RuntimeError, RequestException) as error:
            message = str(error)
            if message != previous_error:
                print(f'[Ray] 等待作业状态：{message}', file=sys.stderr, flush=True)
            previous_error = message
        time.sleep(1)

    logs.join(timeout=3)
    print(f'[Ray] {job_id}: {status}', flush=True)
    if status == 'STOPPED':
        return cancelled()
    if status == 'FAILED':
        if info.message:
            print(info.message, file=sys.stderr)
        code = getattr(info, 'driver_exit_code', None)
        return code if isinstance(code, int) and 1 <= code <= 255 else 1
    return 0


def cancelled():
    # Let the TrainLive launcher observe a real process signal for Ray-side stops.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)
    return 143


if __name__ == '__main__':
    raise SystemExit(main())
