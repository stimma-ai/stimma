"""Thread boundary for agent Python; application resources stay on their loop.

This is responsiveness isolation, not a security sandbox or process isolation.
Cancellation is cooperative; this worker cannot forcibly terminate a thread.
"""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import contextvars
import inspect
import sys
import threading
from functools import wraps


def add_loop_checkpoints(tree):
    """Let synchronous agent code observe Stop between iterations.

    Task.cancel() needs a turn on the worker loop. A numerical search can
    run for minutes without yielding, even when every library call is short.
    Check a per-execution global in the code we compile, without tracing
    libraries or interrupting a native operation. Comprehensions need a
    predicate before their filters (a filter can reject every item).
    """
    for node in ast.walk(tree):
        if not isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.comprehension)):
            continue
        stopping = ast.Name(id="__stimma_cancel__", ctx=ast.Load())
        cancel = ast.Call(func=ast.Name(id="__stimma_cancel__", ctx=ast.Load()), args=[], keywords=[])
        if isinstance(node, ast.comprehension):
            guard = ast.BoolOp(op=ast.Or(), values=[ast.UnaryOp(op=ast.Not(), operand=stopping), cancel])
            node.ifs.insert(0, ast.copy_location(guard, node.target))
        else:
            guard = ast.If(test=stopping, body=[ast.Expr(value=cancel)], orelse=[])
            node.body.insert(0, ast.copy_location(guard, node.body[0]))


class SDKBridge:
    """Marshal async SDK methods, including returned sub-APIs, to the owner loop.

    Synchronous SDK methods operate on files/images or queue local state and stay
    in the worker. Only _gather stays async in the worker: its arguments are user
    coroutines, which must never be moved back onto the application loop.
    """

    def __init__(self, loop, resource_types):
        self.loop = loop
        self.resource_types = resource_types
        self._proxies = {}
        self._proxy_lock = threading.Lock()

    def wrap(self, value):
        if isinstance(value, self.resource_types):
            with self._proxy_lock:
                proxy = self._proxies.get(id(value))
                if proxy is None:
                    proxy = _SDKProxy(self, value)
                    self._proxies[id(value)] = proxy
                return proxy
        return value

    async def call(self, method, args, kwargs):
        async def invoke():
            from .code_runtime import sdk_call_under_way
            from .source_tags import untracked
            async with sdk_call_under_way():
                with untracked():
                    return await method(*args, **kwargs)

        completed = concurrent.futures.Future()
        owner_task = []

        def finish(task):
            try:
                completed.set_result(task.result())
            except BaseException as error:
                completed.set_exception(error)

        def submit():
            coroutine = invoke()
            try:
                task = self.loop.create_task(coroutine)
            except BaseException as error:
                coroutine.close()
                completed.set_exception(error)
                return
            owner_task.append(task)
            task.add_done_callback(finish)

        def cancel():
            if owner_task:
                owner_task[0].cancel()

        # call_soon_threadsafe copies the caller's profile and gather context.
        self.loop.call_soon_threadsafe(submit)
        result = asyncio.wrap_future(completed)
        try:
            value = await asyncio.shield(result)
        except asyncio.CancelledError:
            self.loop.call_soon_threadsafe(cancel)
            # A cancellation request is not completion. Wait for application
            # cleanup before the worker/session/workspace can be released.
            while not result.done():
                try:
                    await asyncio.shield(result)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if result.done() and not result.cancelled():
                result.exception()
            raise
        return self.wrap(value)


class _SDKProxy:
    __slots__ = ('__bridge', '__target')

    def __init__(self, bridge, target):
        object.__setattr__(self, '_SDKProxy__bridge', bridge)
        object.__setattr__(self, '_SDKProxy__target', target)

    def __setattr__(self, name, value):
        raise AttributeError('SDK resource attributes are read-only; use the SDK methods')

    def __dir__(self):
        return [name for name in dir(self.__target) if name not in {'session', '_builder'}]

    def __reduce_ex__(self, protocol):
        raise TypeError('Live SDK resources cannot be copied or pickled')

    def __repr__(self):
        return repr(self.__target)

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        if name in {'session', '_builder'}:
            raise AttributeError('Backend resources stay on the backend; use the SDK APIs')
        value = getattr(self.__target, name)
        if inspect.iscoroutinefunction(value) and name != '_gather':
            @wraps(value)
            async def call(*args, **kwargs):
                return await self.__bridge.call(value, args, kwargs)
            return call
        if callable(value) and not inspect.iscoroutinefunction(value):
            @wraps(value)
            def call(*args, **kwargs):
                return self.__bridge.wrap(value(*args, **kwargs))
            return call
        return self.__bridge.wrap(value)


class _CodeExecutor(concurrent.futures.ThreadPoolExecutor):
    """Private code pool: skip queued work after Stop, drain active jobs safely."""

    def __init__(self, worker):
        super().__init__(thread_name_prefix='stimma-agent-helper')
        self._worker = worker
        self._lock = threading.Lock()
        self._busy = 0

    @property
    def busy(self):
        return self._busy > 0

    def submit(self, function, /, *args, **kwargs):
        def execute():
            if self._worker._stop.is_set():
                raise asyncio.CancelledError()
            return function(*args, **kwargs)

        with self._lock:
            self._busy += 1
        try:
            future = super().submit(execute)
        except BaseException:
            self._done()
            raise
        future.add_done_callback(self._done)
        return future

    def _done(self, _future=None):
        with self._lock:
            self._busy -= 1


class _RestingSelector:
    """The code loop's selector, telling the lender when the loop has nothing to run.

    Short waits say nothing. After a longer one the loop's callbacks (the
    agent's code) only run once the lender says the workspace is back.
    """

    REST_AFTER = 0.25

    def __init__(self, inner, executor, lender):
        self._inner, self._executor, self._lender = inner, executor, lender

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def select(self, timeout=None):
        if timeout is not None and timeout <= self.REST_AFTER:
            return self._inner.select(timeout)
        events = self._inner.select(self.REST_AFTER)
        if events or self._executor.busy:
            return events
        self._lender.asleep()
        try:
            return self._inner.select(None if timeout is None else timeout - self.REST_AFTER)
        finally:
            self._lender.awake()


async def _guard_code(coroutine):
    try:
        return await coroutine
    except (Exception, asyncio.CancelledError):
        raise
    except BaseException as error:
        raise RuntimeError(f'Agent code raised {type(error).__name__}: {error}') from error


class CodeWorker:
    """One execution with a private asyncio loop and inherited profile context.

    Cancellation is cooperative. Async work is cancelled, compiled agent
    loops check for Stop, and native calls drain before releasing resources.
    We never inject exceptions into another thread or trace normal computation.
    """

    def __init__(self, function, lender=None):
        self._function = function
        self._lender = lender
        self._stop = threading.Event()
        self._cancel_delivered = False
        self._loop = None
        self._task = None
        self._future = concurrent.futures.Future()
        context = contextvars.copy_context()
        self._thread = threading.Thread(target=lambda: context.run(self._run),
                                        name='stimma-agent-code', daemon=True)

    def _run(self):
        async def execute():
            self._loop = asyncio.get_running_loop()
            executor = _CodeExecutor(self)
            self._loop.set_default_executor(executor)
            if self._lender is not None and getattr(self._loop, '_selector', None) is not None:
                self._loop._selector = _RestingSelector(self._loop._selector, executor, self._lender)
            self._task = asyncio.current_task()

            def task_factory(loop, coroutine, context=None):
                started = False

                async def guarded():
                    nonlocal started
                    started = True
                    return await _guard_code(coroutine)

                task = asyncio.Task(guarded(), loop=loop, context=context)
                def close_unstarted(_):
                    if not started:
                        coroutine.close()
                task.add_done_callback(close_unstarted)
                return task

            # Fatal exceptions in background tasks must not short-circuit
            # asyncio.run's task cleanup and executor drain.
            self._loop.set_task_factory(task_factory)
            if self._stop.is_set():
                raise asyncio.CancelledError()
            return await _guard_code(self._function())

        try:
            result = asyncio.run(execute())
        except BaseException as error:
            if not isinstance(error, (Exception, asyncio.CancelledError)):
                normalized = RuntimeError(f'Agent code raised {type(error).__name__}: {error}')
                normalized.__cause__ = error
                error = normalized
            self._future.set_exception(error)
        else:
            self._future.set_result(result)

    def start(self):
        self._thread.start()
        return asyncio.wrap_future(self._future)

    def cancel_at_checkpoint(self):
        # Loops in a finally block must be able to clean up. A helper
        # stopping doesn't mean the main task has seen its cancellation.
        if isinstance(sys.exception(), asyncio.CancelledError):
            return True
        if threading.current_thread() is self._thread and asyncio.current_task() is self._task:
            self._cancel_delivered = True
        raise asyncio.CancelledError()

    def stop(self):
        if self._stop.is_set():
            return
        self._stop.set()
        loop, task = self._loop, self._task
        if loop is not None and task is not None and not loop.is_closed():
            def cancel_if_needed():
                # A synchronous checkpoint can run before this callback
                # gets a turn. Don't cancel the task again in async cleanup.
                if not self._cancel_delivered:
                    task.cancel()

            try:
                loop.call_soon_threadsafe(cancel_if_needed)
            except RuntimeError:
                pass  # The loop finished between the check and the callback.
