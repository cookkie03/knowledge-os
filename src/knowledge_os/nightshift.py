"""The bounded session in which nightly jobs may use the local model (ADR 12).

A `Shift` holds the provider, the time budget and the `may_continue` check of
the machine's resources. Every question goes through `ask`, so no job can
forget a limit; memory is also watched while a question runs. When a limit is
reached it raises `ShiftOver`: jobs save a checkpoint after every item, so they
simply stop and go on another night.
"""

import time

from .llm import BadAnswer, ModelUnavailable


class ShiftOver(Exception):
    """No more questions tonight; the message says why."""


class Shift:
    """Limits shared by all model tasks of one night."""

    # `may_continue()` returns "" or the reason to stop. It is required:
    # nothing may load a model without a check of the machine's memory.
    # `watch(stop)` returns a context manager that calls `stop` when memory runs
    # short during a question and then has a `reason` (background.MemoryWatch).
    # Only tests leave it out.
    def __init__(self, model, may_continue, budget_seconds, call_timeout, clock=time.monotonic, watch=None):
        self.model = model
        self.may_continue = may_continue
        self.call_timeout = call_timeout
        self.clock = clock
        self.watch = watch
        self.deadline = clock() + budget_seconds
        self.calls = 0
        # Why the night ended. The tasks that follow stop at once, without waiting for
        # room again, so the model is unloaded without delay.
        self.over = ""

    # Ask one question within the limits. A BadAnswer reaches the caller, who
    # falls back to the deterministic rule for that item.
    def ask(self, prompt, schema):
        if self.over:
            raise ShiftOver(self.over)
        try:
            return self._ask(prompt, schema)
        except ShiftOver as over:
            self.over = str(over)
            raise

    # One question, without remembering how the night ended.
    def _ask(self, prompt, schema):
        left = self.deadline - self.clock()
        if left <= 0:
            raise ShiftOver("the time budget is used up")
        reason = self.may_continue()
        if reason:
            raise ShiftOver(reason)
        self.calls += 1
        try:
            # The budget may be exceeded by at most one call. Cutting that call
            # short would discard an item that was only started late.
            if self.watch is None:
                return self.model.ask(prompt, schema, self.call_timeout)
            return self._watched(prompt, schema)
        except ModelUnavailable as error:
            raise ShiftOver(str(error)) from error

    # Ask while memory is watched. A stopped question ends the night like any
    # other limit: its item has no checkpoint yet, so it is asked again later.
    # An answer that arrived anyway is kept, and the night ends after it.
    def _watched(self, prompt, schema):
        watch = self.watch(self.model.cancel)
        try:
            with watch:
                answer = self.model.ask(prompt, schema, self.call_timeout)
        except (ModelUnavailable, BadAnswer) as error:
            if watch.reason:
                raise ShiftOver(watch.reason) from error
            raise
        self.over = watch.reason
        return answer

    # Unload the model, if it was used. This also empties its prompt cache.
    def close(self):
        if self.calls:
            self.model.close()
