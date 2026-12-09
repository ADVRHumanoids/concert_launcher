"""Install the small helper scripts required on each execution target.

Lifecycle code expects the wrapper and process-tree script under ``scripts_dir`` (``/tmp`` by default).
This module keeps deployment idempotent and normalizes permissions after local
copy or SCP.
"""

import hashlib
import logging
import os
import shlex

from . import remote

logger = logging.getLogger(__name__)

# These files are package resources locally and fixed paths on target machines.
RESOURCE_FILES = (
    "concert_launcher_wrapper.bash",
    "concert_launcher_print_ps_tree.py",
)


def resource_path(name):
    """Return the installed package path for one helper resource."""
    return os.path.join(os.path.dirname(__file__), "resources", name)


def _local_md5(name):
    with open(resource_path(name), "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


async def ensure_resources(connection, scripts_dir="/tmp", logs_dir="/tmp"):
    """Ensure up-to-date helper files exist in ``scripts_dir`` on the target."""
    quoted_scripts = shlex.quote(scripts_dir)
    await remote.run_cmd(
        connection,
        "mkdir -p {} {}".format(quoted_scripts, shlex.quote(logs_dir)),
    )

    # A resource is uploaded when missing or different: a stale copy must never
    # be used, but unchanged files are not transferred again on every connect.
    uploaded = False
    for name in RESOURCE_FILES:
        returncode, stdout, _ = await remote.run_cmd(
            connection,
            "md5sum {}".format(shlex.quote("{}/{}".format(scripts_dir, name))),
            throw_on_failure=False,
        )
        fields = stdout.split()
        if returncode == 0 and fields and fields[0] == _local_md5(name):
            continue
        logger.info("installing launcher resource %s in %s", name, scripts_dir)
        await remote.putfile(connection, resource_path(name), scripts_dir)
        uploaded = True

    # SCP implementations and remote umasks differ. Set deterministic modes so
    # the wrapper is executable even when the copied source mode is not kept.
    if uploaded:
        await remote.run_cmd(
            connection,
            "chmod 755 {d}/concert_launcher_wrapper.bash && "
            "chmod 644 {d}/concert_launcher_print_ps_tree.py".format(
                d=quoted_scripts
            ),
        )
