import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import engine as game_engine  # noqa: E402
from engine.engine import RESTART_LEVEL, K8sQuest  # noqa: E402

MISSION = {"name": "Test", "xp": 10, "difficulty": "beginner"}


def make_game():
    game = K8sQuest.__new__(K8sQuest)
    game.progress = {"total_xp": 0}
    return game


class PlayLevelWithRestartTests(unittest.TestCase):
    def test_replays_level_until_it_is_not_restarted(self):
        game = make_game()
        with mock.patch.object(
            game, "play_level", side_effect=[RESTART_LEVEL, RESTART_LEVEL, True]
        ) as play:
            self.assertTrue(game.play_level_with_restart(Path("p"), "level-1"))
        self.assertEqual(play.call_count, 3)

    def test_intro_is_only_shown_on_the_first_play(self):
        game = make_game()
        with mock.patch.object(
            game, "play_level", side_effect=[RESTART_LEVEL, RESTART_LEVEL, True]
        ) as play:
            game.play_level_with_restart(Path("p"), "level-1")
        self.assertEqual(
            [c.kwargs["show_intro"] for c in play.call_args_list], [True, False, False]
        )

    def test_quit_or_decline_result_is_returned_without_replay(self):
        game = make_game()
        with mock.patch.object(game, "play_level", return_value=False) as play:
            self.assertFalse(game.play_level_with_restart(Path("p"), "level-1"))
        play.assert_called_once()

    def test_specific_level_entry_point_handles_restart(self):
        game = make_game()
        with mock.patch.object(
            game, "play_level", side_effect=[RESTART_LEVEL, True]
        ) as play:
            game.play_specific_level_by_name("level-1-pods")
        self.assertEqual(play.call_count, 2)


class RestartActionTests(unittest.TestCase):
    def run_action(self, web, confirm):
        game = make_game()
        with mock.patch.object(game_engine, "RETRO_UI_ENABLED", False), \
                mock.patch.object(game_engine, "K8SQUEST_WEB", web), \
                mock.patch.object(game_engine.console, "print"), \
                mock.patch.object(game_engine.console, "clear"), \
                mock.patch.object(game, "load_mission", return_value=MISSION), \
                mock.patch.object(game, "show_mission_briefing"), \
                mock.patch.object(game, "show_terminal_instructions"), \
                mock.patch.object(game, "deploy_mission", return_value=True), \
                mock.patch.object(game, "reset_mission") as reset, \
                mock.patch.object(game_engine.Confirm, "ask", return_value=confirm), \
                mock.patch.object(
                    game_engine.Prompt, "ask", side_effect=["restart", "quit"]
                ), \
                mock.patch("builtins.input", return_value=""):
            try:
                result = game.play_level(Path("p"), "level-1-pods")
            except SystemExit:
                result = "quit"
        return result, reset

    def test_restart_resets_and_signals_replay(self):
        result, reset = self.run_action(web=False, confirm=True)
        self.assertIs(result, RESTART_LEVEL)
        reset.assert_called_once()

    def test_declined_restart_keeps_playing(self):
        result, reset = self.run_action(web=False, confirm=False)
        self.assertEqual(result, "quit")
        reset.assert_not_called()

    def test_web_mode_does_not_restart_or_reset(self):
        result, reset = self.run_action(web=True, confirm=True)
        self.assertEqual(result, "quit")
        reset.assert_not_called()


class FinalizerCleanupTests(unittest.TestCase):
    def test_deploy_clears_pod_finalizers_before_deleting_the_previous_level(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(" ".join(command))
            return mock.Mock(returncode=0, stdout="pod/zombie\n", stderr="")

        with tempfile.TemporaryDirectory() as level, \
                mock.patch.object(game_engine.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(game_engine.console, "print"):
            self.assertTrue(make_game().deploy_mission(Path(level), "level-x"))

        patch = next(i for i, c in enumerate(calls) if "patch pod/zombie" in c)
        delete_all = next(i for i, c in enumerate(calls) if "delete all --all" in c)
        self.assertLess(patch, delete_all)
        self.assertIn("--timeout=", calls[delete_all])


class ResetMissionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.level = Path(self.temporary.name)

    def reset(self, pods=""):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            return mock.Mock(stdout=pods if command[:3] == ["kubectl", "get", "pods"] else "")

        with mock.patch.object(game_engine.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(game_engine.console, "print"):
            make_game().reset_mission(self.level)
        return calls

    def test_clears_finalizers_then_deletes_persistent_and_cluster_resources(self):
        (self.level / "broken.yaml").write_text(
            "kind: PersistentVolume\nmetadata:\n  name: pv-1\n---\n"
            "kind: Pod\nmetadata:\n  name: app\n---\n"
            "kind: StorageClass\nmetadata:\n  name: slow\n"
        )
        calls = self.reset(pods="pod/zombie\n")
        flat = [" ".join(c) for c in calls]

        patch = next(i for i, c in enumerate(flat) if "patch pod/zombie" in c)
        delete_all = next(i for i, c in enumerate(flat) if "delete all --all" in c)
        self.assertLess(patch, delete_all)
        self.assertTrue(any("pvc,configmap,secret" in c and "--field-selector" in c for c in flat))
        self.assertTrue(any("delete persistentvolume pv-1" in c for c in flat))
        self.assertTrue(any("delete storageclass slow" in c for c in flat))
        self.assertFalse(any(" pod app" in c for c in flat))

    def test_level_without_manifest_resources_only_resets_the_namespace(self):
        (self.level / "broken.yaml").write_text("# comments only\n")
        flat = [" ".join(c) for c in self.reset()]
        self.assertFalse(any("persistentvolume" in c or "storageclass" in c for c in flat))
        self.assertTrue(any("delete all --all" in c for c in flat))

    def test_missing_or_invalid_manifest_is_tolerated(self):
        self.reset()
        (self.level / "broken.yaml").write_text("kind: [unclosed\n")
        self.reset()


if __name__ == "__main__":
    unittest.main()
