"""Lifecycle marker files (``<logs_dir>/<process>.STARTING`` / ``.KILLING``).

Status reports a live window as STARTING or STOPPING while its marker exists.
A marker is a lease: the operation holding it refreshes it every
``MARKER_REFRESH`` seconds, and status ignores one untouched for longer than
``MARKER_LEASE`` seconds. So a marker left behind by an operation that could not
remove it (launcher killed, server restarted, connection lost) stops affecting
status within ``MARKER_LEASE`` seconds, also for later instances of the process.
The wrapper still removes both markers when the process exits.
"""

import asyncio
import contextlib
import logging
import shlex

from . import remote

logger = logging.getLogger(__name__)

MARKER_LEASE = 15
MARKER_REFRESH = 5


def is_fresh(age):
    """Whether a marker of ``age`` seconds (None: unknown) is still held."""
    return age is None or age <= MARKER_LEASE


@contextlib.asynccontextmanager
async def held_marker(config, process, kind):
    """Create the ``kind`` marker of process, keep it fresh, remove it on exit."""
    path = shlex.quote("{}/{}.{}".format(config.logs_dir, process, kind))
    await remote.run_cmd(config.ssh, "touch {}".format(path))

    async def refresh():
        while True:
            await asyncio.sleep(MARKER_REFRESH)
            try:
                await remote.run_cmd(config.ssh, "touch {}".format(path))
            except asyncio.CancelledError:
                raise
            except Exception:
                # the operation itself will fail if the host is gone; a missed
                # refresh only lets the marker expire early
                logger.debug("could not refresh marker %s", path, exc_info=True)

    task = asyncio.ensure_future(refresh())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        try:
            await remote.run_cmd(config.ssh, "rm -f {}".format(path), throw_on_failure=False)
        except Exception:
            logger.debug("could not remove marker %s", path, exc_info=True)
