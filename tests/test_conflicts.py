import unittest
from unittest import mock

from concert_launcher import Launcher, ResourceConflictError
from concert_launcher import conflicts
from concert_launcher.errors import ConfigurationError


CONFIG = {
    "context": {
        "session": "robot",
        "resources": {"arm_control": "Sends commands to the arm joints"},
    },
    "robot": {"cmd": "robot"},
    "controller": {"cmd": "controller", "depends": ["robot"], "resources": ["arm_control"]},
    "teleop": {"cmd": "teleop", "resources": ["arm_control"]},
    "planner": {"cmd": "planner", "depends": ["controller"]},
    "camera": {"cmd": "camera", "resources": ["front_camera"]},
    "calibration": {"cmd": "calibrate", "persistent": False, "resources": ["front_camera"]},
}


class BlockerTests(unittest.TestCase):
    def test_nothing_running_blocks_nothing(self):
        self.assertEqual(conflicts.blockers(CONFIG, {}, "controller"), [])

    def test_a_running_holder_blocks(self):
        found = conflicts.blockers(CONFIG, {"teleop": "RUNNING"}, "controller")
        self.assertEqual(found, [{
            "resource": "arm_control", "holder": "teleop",
            "holder_state": "RUNNING", "via": None,
        }])
        self.assertEqual(conflicts.describe(found), "arm_control is held by teleop")

    def test_stopped_and_dead_holders_hold_nothing(self):
        for state in ("STOPPED", "DEAD"):
            self.assertEqual(conflicts.blockers(CONFIG, {"teleop": state}, "controller"), [])

    def test_starting_stopping_and_unreachable_holders_still_hold(self):
        for state in ("STARTING", "STOPPING", "UNAVAILABLE", "CONFLICT"):
            found = conflicts.blockers(CONFIG, {"teleop": state}, "controller")
            self.assertEqual([b["holder"] for b in found], ["teleop"], state)
        found = conflicts.blockers(CONFIG, {"teleop": "UNAVAILABLE"}, "controller")
        self.assertEqual(conflicts.describe(found), "arm_control is held by teleop (unavailable)")

    def test_a_dependency_that_would_start_blocks_through_it(self):
        found = conflicts.blockers(CONFIG, {"teleop": "RUNNING"}, "planner")
        self.assertEqual([(b["holder"], b["via"]) for b in found], [("teleop", "controller")])
        self.assertEqual(conflicts.describe(found),
                         "controller needs arm_control, held by teleop")

    def test_a_dependency_already_running_blocks_nothing(self):
        # controller runs and holds arm_control itself
        states = {"controller": "RUNNING", "robot": "RUNNING"}
        self.assertEqual(conflicts.blockers(CONFIG, states, "planner"), [])

    def test_the_holder_itself_is_blocked_by_the_other_user(self):
        found = conflicts.blockers(CONFIG, {"controller": "RUNNING"}, "teleop")
        self.assertEqual([b["holder"] for b in found], ["controller"])

    def test_one_shot_processes_are_checked(self):
        found = conflicts.blockers(CONFIG, {"camera": "RUNNING"}, "calibration")
        self.assertEqual([b["holder"] for b in found], ["camera"])

    def test_related_lists_the_closure_and_the_other_users(self):
        self.assertEqual(conflicts.related(CONFIG, "planner"),
                         ["robot", "controller", "planner", "teleop"])
        self.assertEqual(conflicts.related(CONFIG, "robot"), ["robot"])


class ValidationTests(unittest.TestCase):
    def test_valid_config(self):
        conflicts.validate(CONFIG)
        self.assertEqual(conflicts.descriptions(CONFIG),
                         {"arm_control": "Sends commands to the arm joints"})

    def test_a_process_and_its_dependency_sharing_a_resource_can_never_start(self):
        cfg = dict(CONFIG, viewer={"cmd": "viewer", "depends": ["camera"],
                                   "resources": ["front_camera"]})
        with self.assertRaisesRegex(ConfigurationError, "viewer.*can never start.*front_camera"):
            conflicts.validate(cfg, "viewer")
        # other processes are not affected
        conflicts.validate(cfg, "controller")

    def test_resources_must_be_a_list_of_names(self):
        cfg = dict(CONFIG, bad={"cmd": "bad", "resources": "arm_control"})
        with self.assertRaisesRegex(ConfigurationError, "resources must be a list"):
            conflicts.validate(cfg, "bad")


def status_result(states):
    return {"robot": {name: {"state": state} for name, state in states.items()}}


class StartTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_is_refused_before_anything_starts(self):
        launcher = Launcher(CONFIG)
        with mock.patch("concert_launcher.start.status",
                        return_value=status_result({"teleop": "RUNNING"})) as status, \
                mock.patch("concert_launcher.start._execute_one") as execute_one:
            with self.assertRaises(ResourceConflictError) as raised:
                await launcher.execute_process("controller")
        self.assertIn("cannot start controller: arm_control is held by teleop", str(raised.exception))
        self.assertEqual(raised.exception.blockers[0]["holder"], "teleop")
        execute_one.assert_not_called()
        self.assertEqual(status.call_args.kwargs["process"], ["robot", "controller", "teleop"])
        self.assertFalse(status.call_args.kwargs["raise_on_unavailable"])

    async def test_force_starts_without_checking(self):
        launcher = Launcher(CONFIG)
        with mock.patch("concert_launcher.start.status") as status, \
                mock.patch("concert_launcher.start._execute_one", return_value=True) as execute_one:
            self.assertTrue(await launcher.execute_process("controller", force=True))
        status.assert_not_called()
        execute_one.assert_called_once()

    async def test_start_without_resources_queries_nothing(self):
        launcher = Launcher(CONFIG)
        with mock.patch("concert_launcher.start.status") as status, \
                mock.patch("concert_launcher.start._execute_one", return_value=True):
            self.assertTrue(await launcher.execute_process("robot"))
        status.assert_not_called()

    async def test_blockers_with_known_states_query_nothing(self):
        launcher = Launcher(CONFIG)
        with mock.patch("concert_launcher.start.status") as status:
            found = await launcher.blockers("teleop", states={"controller": "RUNNING"})
        status.assert_not_called()
        self.assertEqual([b["holder"] for b in found], ["controller"])

    async def test_an_invalid_process_is_refused_even_with_force(self):
        cfg = dict(CONFIG, viewer={"cmd": "viewer", "depends": ["camera"],
                                   "resources": ["front_camera"]})
        with self.assertRaises(ConfigurationError):
            await Launcher(cfg).execute_process("viewer", force=True)


class CliTests(unittest.TestCase):
    def test_a_refused_run_explains_force(self):
        import contextlib, io
        from concert_launcher import main as cli_main

        async def refuse(*_args, **_kwargs):
            raise ResourceConflictError("controller", [{
                "resource": "arm_control", "holder": "teleop",
                "holder_state": "RUNNING", "via": None}])

        err = io.StringIO()
        with mock.patch.object(cli_main, "do_main", side_effect=refuse), \
                contextlib.redirect_stderr(err):
            self.assertEqual(cli_main.main(["run", "controller"]), 2)
        self.assertIn("cannot start controller: arm_control is held by teleop", err.getvalue())
        self.assertIn("--force", err.getvalue())

    def test_run_accepts_force(self):
        from concert_launcher.cli import build_parser
        self.assertTrue(build_parser().parse_args(["run", "controller", "--force"]).force)
