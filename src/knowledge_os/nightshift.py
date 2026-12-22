"""The bounded session in which nightly jobs may use the local model (ADR 12).

A `Shift` holds the provider, the time budget and the `may_continue` check of
the machine's resources. Every question goes through `ask`, so no job can
forget a limit. When a limit is reached it raises `ShiftOver`: jobs save a
checkpoint after every item, so they simply stop and go on another night.
"""

import time

from .llm import ModelUnavailable


class ShiftOver(Exception):
    """No more questions tonight; the message says why."""


class Shift:
    """Limits shared by all model tasks of one night."""

    # `may_continue()` returns "" or the reason to stop. It is required:
    # nothing may load a model without a check of the machine's memory.
    def __init__(self, model, may_continue, budget_seconds, call_timeout, clock=time.monotonic):
        self.model = model
        self.may_continue = may_continue
        self.call_timeout = call_timeout
        self.clock = clock
        self.deadline = clock() + budget_seconds
        self.calls = 0

    # Ask one question within the limits. A BadAnswer reaches the caller, who
    # falls back to the deterministic rule for that item.
    def ask(self, prompt, schema):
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
            return self.model.ask(prompt, schema, self.call_timeout)
        except ModelUnavailable as error:
            raise ShiftOver(str(error)) from error

    def close(self):
        if self.calls:
            self.model.close()
