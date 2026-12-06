"""Work a request leaves for after its response.

A grant a change puts out of use is revoked only once that change has
committed — so a rollback never leaves a row naming a revoked grant — which
is after the handler returns. Services that retire grants take a
:data:`Defer` rather than revoking inline; the API passes
``BackgroundTasks.add_task``, which runs only when the request succeeded.
"""

from collections.abc import Callable
from typing import Any

Defer = Callable[..., Any]
"""Runs ``fn(*args)`` after the response — ``BackgroundTasks.add_task``."""
