"""Run advisory work (Slack, email) once the caller has their answer."""
from typing import Callable, Optional

from fastapi import BackgroundTasks


def after_response(background_tasks: Optional[BackgroundTasks], fn: Callable, *args, **kwargs) -> None:
    """Queue `fn` to run after the response, or run it now when there is no request.

    Pass plain values, never ORM objects or the session: the session is closed by then.
    """
    if background_tasks is None:
        fn(*args, **kwargs)
    else:
        background_tasks.add_task(fn, *args, **kwargs)
