"""Runs heavy work in a process of its own, so live TV in this one never waits for it.

Reading a provider's lists or building a guide takes many seconds of computing. In a thread of
this process, that computing stops every stream for as long as it holds Python's lock.
"""
import logging
import multiprocessing
import os
import pickle
import threading
import time
import traceback
from logging.handlers import QueueHandler

import config
import models
from redact import redact

logger = logging.getLogger(__name__)

LIMIT_SECONDS = 3600  # a job that takes this long is stuck
NICENESS = 10  # streams go first when the processor is busy


class _Sender(QueueHandler):
    def enqueue(self, record: logging.LogRecord) -> None:
        self.queue(("log", record))


def _portable(error: Exception) -> Exception:
    """The error in a form that the other process can read."""
    error.add_note(redact("".join(traceback.format_exception(error))))
    try:
        pickle.loads(pickle.dumps(error))
        return error
    except Exception:
        return RuntimeError(f"{type(error).__name__}: {redact(error)}")


def _child(pipe, level: int, folder: str, database: str, job: bytes) -> None:
    lock = threading.Lock()

    def send(message) -> None:
        with lock:
            pipe.send(message)

    root = logging.getLogger()
    root.handlers[:] = [_Sender(send)]
    root.setLevel(level)
    try:
        os.nice(NICENESS)
        # The same files as the process that asked. Set before the job's own module loads.
        config.M3U_DIR = folder
        if database != str(models.engine.url):
            models.SessionLocal.configure(bind=models.open_database(database))
        work, args, wants_steps = pickle.loads(job)
        more = {"on_step": lambda step, **counts: send(("step", step, counts))} if wants_steps else {}
        answer = ("done", work(*args, **more))
    except Exception as error:
        answer = ("failed", _portable(error))
    send(answer)


def run(work, *args, on_step=None):
    """work(*args) in another process. Returns its result or raises its error, and blocks until then,
    so call it from a thread. Its log lines arrive here. With on_step, work gets one that calls yours."""
    # A fresh process: a copy of this one could wait forever for a lock that another thread held.
    context = multiprocessing.get_context("spawn")
    ours, theirs = context.Pipe(duplex=False)
    process = context.Process(target=_child, daemon=True, name=f"apart-{work.__name__}", args=(
        theirs, logging.getLogger().getEffectiveLevel(), config.M3U_DIR,
        str(models.SessionLocal.kw["bind"].url), pickle.dumps((work, args, on_step is not None))))
    deadline = time.monotonic() + LIMIT_SECONDS
    try:
        process.start()
        theirs.close()  # so that a process that dies closes the pipe
        while ours.poll(max(0, deadline - time.monotonic())):
            try:
                kind, *what = ours.recv()
            except EOFError:
                process.join()
                raise RuntimeError(f"{work.__name__} stopped unexpectedly ({process.exitcode})") from None
            if kind == "log":
                logging.getLogger(what[0].name).handle(what[0])
            elif kind == "step":
                on_step(what[0], **what[1])
            elif kind == "failed":
                raise what[0]
            else:
                return what[0]
        raise TimeoutError(f"{work.__name__} took too long")
    finally:
        ours.close()
        if process.pid:
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join()
