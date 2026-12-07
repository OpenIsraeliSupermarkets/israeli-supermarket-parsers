import abc
import multiprocessing
import os
import queue
import signal
import time
from multiprocessing import Queue, current_process
from tqdm import tqdm
from .logger import Logger


def _run_job(job_and_kwargs):
    """Run one job and return its result dict (used in-process and in workers)."""
    job_factory, kwargs = job_and_kwargs
    try:
        job_factory().job(**kwargs)
        return {"status": True}
    except Exception as error:  # pylint: disable=broad-except
        Logger.error(f"{current_process().name}: Task failed with {error}")
        return {"status": False, "error": str(error)}


def _run_job_in_worker(task_index, job_and_kwargs, result_queue):
    """Worker process entry point: run one job, report the result by index.

    If this process dies before it reports (OOM kill, segfault, os._exit),
    nothing is put on the queue; the parent sees the dead process and fails
    this one task (#175).
    """
    result_queue.put((task_index, _run_job(job_and_kwargs)))


def _describe_task(kwargs):
    """Short, log-friendly name of a task (chain and file type when known)."""
    if isinstance(kwargs, dict) and "store_enum" in kwargs:
        return f"{kwargs.get('store_enum')}/{kwargs.get('file_type')}"
    return str(kwargs)[:200]


def _describe_exit_code(exitcode):
    """Turn a process exit code into a readable reason."""
    if exitcode is not None and exitcode < 0:
        try:
            return f"killed by signal {signal.Signals(-exitcode).name}"
        except ValueError:
            return f"killed by signal {-exitcode}"
    return f"exit code {exitcode}"


def _task_timeout_from_env():
    """Per-task timeout in seconds from PARSER_TASK_TIMEOUT_SECONDS (off when unset/0)."""
    raw = os.environ.get("PARSER_TASK_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        Logger.warning(f"Ignoring invalid PARSER_TASK_TIMEOUT_SECONDS={raw!r}")
        return None
    return value if value > 0 else None


def task(static_job, *arg, **kwarg):
    """execute the job (kept for backward compatibility)"""
    return static_job().processes_job(*arg, **kwarg)


class MultiProcessor:
    """multi processing"""

    def __init__(
        self, multiprocessing=6, task_timeout_seconds=None
    ):  # pylint: disable=redefined-outer-name
        self.multiprocessing = multiprocessing
        # Per-task wall-clock limit; None = no limit (default).
        self.task_timeout_seconds = (
            task_timeout_seconds
            if task_timeout_seconds is not None
            else _task_timeout_from_env()
        )
        self.processes = []
        self._running = {}

    def terminate(self):
        """Terminate all running worker processes."""
        for process, _ in list(self._running.values()):
            if process.is_alive():
                process.terminate()

    @abc.abstractmethod
    def task_to_execute(self):
        """the task to execute"""
        raise NotImplementedError()

    @abc.abstractmethod
    def get_arguments_list(self, limit=None):
        """create list of arguments"""
        raise NotImplementedError()

    def post(self, results):
        """post process the results"""
        return results

    def get_tasks_queue(self, limit=None):
        """get a queue with all the tasks need to execute"""

        task_can_executed_indepentlly = self.get_arguments_list(limit=limit)
        tasks_to_accomplish = Queue()
        for raw in task_can_executed_indepentlly:
            tasks_to_accomplish.put(raw)
        return tasks_to_accomplish, len(task_can_executed_indepentlly)

    def execute(self, limit=None):
        """execute task"""
        task_args_list = self.get_arguments_list(limit=limit)
        size = len(task_args_list)
        results = []

        if self.multiprocessing:
            job_factory = self.task_to_execute()
            pool_args = [(job_factory, kwargs) for kwargs in task_args_list]

            Logger.info(f"Total Processing... {size} tasks")
            with tqdm(
                total=size,
                desc="Total Processing...",
                file=Logger.get_stream(),
            ) as pbar:
                results = self._run_in_processes(pool_args, pbar)

        else:
            internal_task = self.task_to_execute()
            tasks_to_accomplish = Queue()
            for kwargs in task_args_list:
                tasks_to_accomplish.put(kwargs)

            while tasks_to_accomplish.qsize() > 0:
                task_kwargs = tasks_to_accomplish.get()
                try:
                    result = internal_task().job(**task_kwargs)
                    results.append({**task_kwargs, "status": True, "response": result})
                except Exception as error:  # pylint: disable=broad-except
                    results.append(
                        {**task_kwargs, "status": False, "error": str(error)}
                    )

        if len(results) != size:
            Logger.warning(
                f"Expected {size} results but got {len(results)}. Some tasks may have failed."
            )
            failed_tasks = [r for r in results if r.get("status") is False]
            if failed_tasks:
                Logger.error(f"Found {len(failed_tasks)} failed tasks")
                for failed_task in failed_tasks:
                    Logger.error(f"Failed task: {failed_task}")

        return self.post(results)

    def _run_in_processes(self, pool_args, pbar):
        """Run each task in its own process, at most ``self.multiprocessing`` at once.

        One process per task means a process that dies without reporting
        (OOM kill, segfault, os._exit) maps to exactly one task: that task is
        recorded as failed and the other tasks keep running. multiprocessing.Pool
        cannot do this: it silently replaces the dead worker and waits forever
        for the lost task (#175).
        """
        # Step 1: shared state.
        context = multiprocessing.get_context()
        result_queue = context.Queue()
        pending = list(enumerate(pool_args))
        pending.reverse()  # pop() from the end keeps the original order
        finished = {}
        timed_out_tasks = set()
        self._running = {}

        def record(task_index, result):
            if task_index not in finished:
                finished[task_index] = result
                pbar.update(1)

        def drain(wait_seconds):
            """Move every result waiting on the queue into ``finished``."""
            deadline = time.monotonic() + wait_seconds
            while True:
                try:
                    task_index, result = result_queue.get(
                        timeout=max(0.0, deadline - time.monotonic())
                    )
                except queue.Empty:
                    return
                record(task_index, result)
                deadline = time.monotonic()  # after the first, only take what is ready

        try:
            while pending or self._running:
                # Step 2: start tasks until all worker slots are used.
                while pending and len(self._running) < self.multiprocessing:
                    task_index, job_and_kwargs = pending.pop()
                    process = context.Process(
                        target=_run_job_in_worker,
                        args=(task_index, job_and_kwargs, result_queue),
                        name=f"parser-task-{task_index}",
                    )
                    process.start()
                    self._running[task_index] = (process, time.monotonic())

                # Step 3: collect results that arrived.
                drain(wait_seconds=0.5)

                # Step 4: reap finished processes; fail the ones that died silently.
                for task_index, (process, started) in list(self._running.items()):
                    if (
                        self.task_timeout_seconds is not None
                        and task_index not in timed_out_tasks
                        and process.is_alive()
                        and time.monotonic() - started > self.task_timeout_seconds
                    ):
                        timed_out_tasks.add(task_index)
                        process.kill()
                    if process.is_alive():
                        continue
                    process.join()
                    del self._running[task_index]
                    if task_index not in finished:
                        # The result may still be in the pipe: read it before
                        # declaring the task lost.
                        drain(wait_seconds=0.5)
                    if task_index in finished:
                        continue

                    kwargs = pool_args[task_index][1]
                    if task_index in timed_out_tasks:
                        reason = (
                            f"task timed out after {self.task_timeout_seconds:g}s "
                            "(PARSER_TASK_TIMEOUT_SECONDS)"
                        )
                    else:
                        reason = (
                            "worker process died without reporting a result "
                            f"({_describe_exit_code(process.exitcode)})"
                        )
                    Logger.error(f"Task {_describe_task(kwargs)} failed: {reason}")
                    record(task_index, {"status": False, "error": reason})
        finally:
            # Step 5: never leave orphan workers behind.
            self.terminate()
            for process, _ in self._running.values():
                process.join(timeout=5)
            self._running = {}
            result_queue.close()

        return [finished[index] for index in sorted(finished)]


class ProcessJob:
    """processes jobs"""

    @abc.abstractmethod
    def job(self, **kwargs):
        """the job the process need to run"""
        raise NotImplementedError()

    def processes_job(
        self, tasks_to_accomplish=None, tasks_accomplished=None
    ):  # pylint: disable=too-many-locals,too-many-branches
        """job to run on process (kept for backward compatibility / direct test use)"""
        max_empty_retries = 3
        empty_retry_count = 0
        max_timeout_retries = 5
        timeout_retry_count = 0

        while (
            empty_retry_count < max_empty_retries
            and timeout_retry_count < max_timeout_retries
        ):
            try:
                Logger.info(f"{current_process().name}: Waiting on queue.")
                job_kwargs = tasks_to_accomplish.get(True, timeout=5)
                Logger.info(f"{current_process().name}: Start processing {job_kwargs}")

                empty_retry_count = 0
                timeout_retry_count = 0

            except queue.Empty:
                if tasks_to_accomplish.empty():
                    empty_retry_count += 1
                    Logger.info(
                        f"{current_process().name}: Queue is empty. "
                        f"Retry {empty_retry_count}/{max_empty_retries}"
                    )
                    if empty_retry_count >= max_empty_retries:
                        Logger.info(
                            f"{current_process().name}: Queue confirmed empty after "
                            f"{max_empty_retries} retries. Exiting."
                        )
                        break
                else:
                    timeout_retry_count += 1
                    Logger.warning(
                        f"{current_process().name}: Queue get timed out but queue not empty. "
                        f"Retry {timeout_retry_count}/{max_timeout_retries}"
                    )
                    if timeout_retry_count >= max_timeout_retries:
                        Logger.error(
                            f"{current_process().name}: Too many timeouts. Exiting."
                        )
                        break

                time.sleep(1)
                continue

            else:
                try:
                    self.job(**job_kwargs)
                    Logger.info(
                        f"{current_process().name}: Placing results for {job_kwargs}."
                    )

                    put_retry_count = 0
                    max_put_retries = 3
                    while put_retry_count < max_put_retries:
                        try:
                            tasks_accomplished.put(
                                {
                                    **job_kwargs,
                                    "status": True,
                                },
                                timeout=5,
                            )
                            break
                        except queue.Full:
                            put_retry_count += 1
                            Logger.warning(
                                f"{current_process().name}: Results queue full. "
                                f"Retry {put_retry_count}/{max_put_retries}"
                            )
                            if put_retry_count >= max_put_retries:
                                Logger.error(
                                    f"{current_process().name}: Failed to put results after "
                                    f"{max_put_retries} retries"
                                )
                                break
                            time.sleep(1)

                    Logger.info(
                        f"{current_process().name}: End processing {job_kwargs}."
                    )
                except Exception as error:  # pylint: disable=broad-except
                    Logger.error(f"{current_process().name}: Task failed with {error}")

                    try:
                        tasks_accomplished.put(
                            {**job_kwargs, "status": False, "error": str(error)},
                            timeout=5,
                        )
                    except queue.Full:
                        Logger.error(
                            f"{current_process().name}: Failed to put error result - queue full"
                        )

        Logger.info(f"{current_process().name}: Process exiting")
