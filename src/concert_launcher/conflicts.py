"""Exclusive resources: processes which cannot run at the same time.

A process lists the resources it uses while it runs::

    controller:
      cmd: controller
      resources: [arm_control]
    teleop:
      cmd: teleop_arm
      resources: [arm_control]

A resource is held by at most one running process. Starting a process also
starts its dependencies, so a start is blocked when any process it would
launch needs a resource that another process holds. ``context.resources`` may
describe each resource (name -> text) for user interfaces.

The functions here are pure: they take the configuration and the states from
``Launcher.status`` and do no I/O.
"""

from .errors import ConfigurationError

# States in which a process does not hold its resources. Anything else holds
# them, including UNAVAILABLE: a process on a machine which does not answer may
# still be running, and may still drive the hardware.
FREE_STATES = frozenset({"STOPPED", "DEAD"})


def process_names(cfg):
    return [name for name in cfg if name != "context"]


def resources_of(cfg, process):
    """The resources ``process`` uses, validated."""
    field = cfg.get(process) or {}
    resources = field.get("resources", [])
    if not isinstance(resources, list) or not all(isinstance(r, str) for r in resources):
        raise ConfigurationError(
            "process {!r}: resources must be a list of names".format(process)
        )
    return list(resources)


def descriptions(cfg):
    """Resource name -> description, from ``context.resources``."""
    described = (cfg.get("context") or {}).get("resources") or {}
    if not isinstance(described, dict):
        raise ConfigurationError("context.resources must map names to descriptions")
    return {str(name): str(text) for name, text in described.items()}


def dependency_closure(cfg, process):
    """``process`` and everything starting it would start, dependencies first."""
    order = []

    def visit(name, stack):
        if name in stack:
            raise ConfigurationError(
                "dependency cycle detected: {}".format(" -> ".join(stack + (name,)))
            )
        if name in order:
            return
        if name not in cfg or name == "context":
            raise ConfigurationError("unknown process {!r}".format(name))
        for dependency in (cfg[name] or {}).get("depends", []):
            visit(dependency, stack + (name,))
        order.append(name)

    visit(process, tuple())
    return order


def validate(cfg, process=None):
    """Reject a process which could never start: two processes its start would
    launch together use the same resource. Checks every process when
    ``process`` is None."""
    descriptions(cfg)
    for process in ([process] if process is not None else process_names(cfg)):
        users = {}
        for name in dependency_closure(cfg, process):
            for resource in resources_of(cfg, name):
                if resource in users:
                    raise ConfigurationError(
                        "process {!r} can never start: {} and {} both use {!r}".format(
                            process, users[resource], name, resource
                        )
                    )
                users[resource] = name


def holds(state):
    """True when a process in ``state`` holds its resources."""
    return state not in FREE_STATES


def blockers(cfg, states, process):
    """Why ``process`` cannot start now; empty when it can.

    ``states`` maps process names to launcher states ("RUNNING", ...); a
    process missing from it counts as stopped. Each blocker is a dict:
    ``resource``, ``holder`` (the process holding it), ``holder_state`` and
    ``via`` (the dependency needing it, or None for ``process`` itself).
    A dependency which already runs holds its own resources and blocks nothing.
    """
    closure = dependency_closure(cfg, process)
    result = []
    for name in closure:
        if holds(states.get(name, "STOPPED")):
            continue
        for resource in resources_of(cfg, name):
            for holder in process_names(cfg):
                if holder in closure or not holds(states.get(holder, "STOPPED")):
                    continue
                if resource in resources_of(cfg, holder):
                    result.append({
                        "resource": resource,
                        "holder": holder,
                        "holder_state": states[holder],
                        "via": None if name == process else name,
                    })
    return result


def describe(blockers_):
    """One line for people: "arm_control is held by teleop", "planner needs
    arm_control, held by teleop", joined by "; "."""
    parts = []
    for b in blockers_:
        holder = b["holder"]
        if b["holder_state"] != "RUNNING":
            holder += " ({})".format(b["holder_state"].lower())
        if b["via"]:
            text = "{} needs {}, held by {}".format(b["via"], b["resource"], holder)
        else:
            text = "{} is held by {}".format(b["resource"], holder)
        parts.append(text)
    return "; ".join(parts)


def related(cfg, process):
    """Processes whose state matters to ``blockers(cfg, _, process)``: the
    closure and every process sharing a resource with it."""
    closure = dependency_closure(cfg, process)
    needed = {r for name in closure for r in resources_of(cfg, name)}
    others = [
        name for name in process_names(cfg)
        if name not in closure and needed.intersection(resources_of(cfg, name))
    ]
    return closure + others
