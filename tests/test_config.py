from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clowder.config import load_config
from clowder.errors import ConfigError
from tests.support import clean_env, working_dir, write_config


class LoadConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "ws"
        (self.workspace / "myrepo").mkdir(parents=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config_path = write_config(
            self.root / "clowder.config.toml",
            workspace={"root": str(self.workspace)},
            mux={"bin": "herdr"},
            sessions={"root": str(self.root / "sessions")},
        )

    def test_explicit_config_is_used(self) -> None:
        config = load_config(self.config_path)
        assert config.workspace_root is not None
        self.assertEqual(config.workspace_root, self.workspace)
        self.assertEqual(config.mux_bin, "herdr")
        self.assertEqual(config.mux_prompt_argv, ("agent", "prompt", "{agent}", "{brief}"))
        self.assertEqual(config.source, self.config_path)

    def test_state_defaults_beside_the_config(self) -> None:
        config = load_config(self.config_path)
        self.assertEqual(config.state_path, self.config_path.parent / "state.json")

    def test_env_state_beats_the_file(self) -> None:
        with clean_env(CLOWDER_STATE=str(self.root / "elsewhere.json")):
            config = load_config(self.config_path)
        self.assertEqual(config.state_path, self.root / "elsewhere.json")

    def test_env_mux_bin_beats_the_file(self) -> None:
        with clean_env(CLOWDER_MUX_BIN="other-mux"):
            config = load_config(self.config_path)
        self.assertEqual(config.mux_bin, "other-mux")

    def test_repo_name_resolves_under_the_workspace_root(self) -> None:
        config = load_config(self.config_path)
        self.assertEqual(config.resolve_repo("myrepo"), self.workspace / "myrepo")

    def test_repo_name_with_no_workspace_root_is_an_error(self) -> None:
        path = write_config(self.root / "bare.toml")
        config = load_config(path)
        with self.assertRaises(ConfigError) as caught:
            config.resolve_repo("myrepo")
        self.assertIn("workspace root", str(caught.exception))

    def test_missing_repo_directory_names_the_path(self) -> None:
        config = load_config(self.config_path)
        with self.assertRaises(ConfigError) as caught:
            config.resolve_repo("not-there")
        self.assertIn("not-there", str(caught.exception))

    def test_repos_table_pins_a_name_to_a_path(self) -> None:
        other = self.root / "elsewhere"
        other.mkdir()
        path = write_config(
            self.root / "pinned.toml",
            workspace={"root": str(self.workspace)},
            repos={"pinned": str(other)},
        )
        config = load_config(path)
        self.assertEqual(config.resolve_repo("pinned"), other)

    def test_a_path_is_taken_as_a_path(self) -> None:
        config = load_config(self.config_path)
        self.assertEqual(
            config.resolve_repo(str(self.workspace / "myrepo")),
            self.workspace / "myrepo",
        )
        with working_dir(self.workspace):
            self.assertEqual(config.resolve_repo("./myrepo"), self.workspace / "myrepo")

    def test_missing_explicit_config_is_an_error(self) -> None:
        with self.assertRaises(ConfigError):
            load_config(self.root / "nope.toml")

    def test_bad_toml_is_an_error(self) -> None:
        path = self.root / "bad.toml"
        path.write_text("[workspace\nroot = ", encoding="utf-8")
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("not valid TOML", str(caught.exception))

    def test_prompt_argv_must_be_strings(self) -> None:
        path = write_config(self.root / "odd.toml", mux={"prompt_argv": [1, 2]})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("prompt_argv", str(caught.exception))

    def test_section_must_be_a_table(self) -> None:
        path = self.root / "shape.toml"
        path.write_text('mux = "herdr"\n', encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_search_finds_a_config_in_the_current_directory(self) -> None:
        directory = self.root / "project"
        directory.mkdir()
        found = write_config(directory / "clowder.toml")
        with clean_env(), working_dir(directory):
            config = load_config()
        self.assertEqual(config.source, found)

    def test_no_config_anywhere_is_not_an_error(self) -> None:
        directory = self.root / "empty"
        directory.mkdir()
        with clean_env(CLOWDER_HOME=str(self.home)), working_dir(directory):
            config = load_config()
        self.assertIsNone(config.source)
        self.assertEqual(config.state_path, self.home / "state.json")

    def test_mux_prompt_argv_can_be_overridden(self) -> None:
        path = write_config(
            self.root / "mux.toml", mux={"bin": "tmux", "prompt_argv": ["send", "{brief}"]}
        )
        config = load_config(path)
        self.assertEqual(config.mux_prompt_argv, ("send", "{brief}"))

    def test_the_bus_is_off_by_default(self) -> None:
        config = load_config(self.config_path)
        self.assertIsNone(config.bus_send_argv)
        self.assertIsNone(config.bus_peers_argv)

    def test_bus_send_and_peers_argv_can_be_set(self) -> None:
        path = write_config(
            self.root / "bus.toml",
            bus={
                "send_argv": ["remote-pi", "mesh", "send", "{agent}", "{brief}"],
                "peers_argv": ["remote-pi", "peers"],
            },
        )
        config = load_config(path)
        self.assertEqual(
            config.bus_send_argv, ("remote-pi", "mesh", "send", "{agent}", "{brief}")
        )
        self.assertEqual(config.bus_peers_argv, ("remote-pi", "peers"))

    def test_bus_read_argv_can_be_set(self) -> None:
        path = write_config(
            self.root / "bus-read.toml",
            bus={"read_argv": ["remote-pi", "mesh", "read", "{agent}"]},
        )
        config = load_config(path)
        self.assertEqual(config.bus_read_argv, ("remote-pi", "mesh", "read", "{agent}"))

    def test_bus_argv_must_be_strings(self) -> None:
        path = write_config(self.root / "odd-bus.toml", bus={"send_argv": [1, 2]})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("send_argv", str(caught.exception))

    def test_unknown_bus_keys_are_refused(self) -> None:
        path = write_config(self.root / "typo-bus.toml", bus={"send": "x"})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("bus", str(caught.exception))

    def test_input_wait_defaults_and_can_be_set(self) -> None:
        self.assertEqual(load_config(self.config_path).dispatch_input_wait, 1.5)
        path = write_config(self.root / "wait.toml", dispatch={"input_wait": 0})
        self.assertEqual(load_config(path).dispatch_input_wait, 0.0)

    def test_a_negative_input_wait_is_refused(self) -> None:
        path = write_config(self.root / "neg.toml", dispatch={"input_wait": -1})
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_agent_quiet_minutes_defaults_and_can_be_set(self) -> None:
        self.assertEqual(load_config(self.config_path).agent_quiet_minutes, 20.0)
        path = write_config(self.root / "agents.toml", agents={"quiet_minutes": 7.5})
        self.assertEqual(load_config(path).agent_quiet_minutes, 7.5)
        with clean_env(CLOWDER_AGENT_QUIET_MINUTES="3"):
            self.assertEqual(load_config(self.config_path).agent_quiet_minutes, 3.0)

    def test_agent_quiet_minutes_must_be_a_non_negative_number(self) -> None:
        path = write_config(self.root / "agents-bad.toml", agents={"quiet_minutes": "soon"})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("agents.quiet_minutes", str(caught.exception))
        negative = write_config(self.root / "agents-neg.toml", agents={"quiet_minutes": -1})
        with self.assertRaises(ConfigError):
            load_config(negative)

    def test_unknown_agents_key_is_refused(self) -> None:
        path = write_config(self.root / "agents-typo.toml", agents={"quiet_seconds": 5})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("unknown agents keys", str(caught.exception))

    def test_as_dict_is_json_ready(self) -> None:
        import json

        config = load_config(self.config_path)
        json.dumps(config.as_dict())

    def test_marker_is_on_by_default(self) -> None:
        config = load_config(self.config_path)
        self.assertTrue(config.dispatch_marker)
        self.assertIsNone(config.front_door_name)

    def test_marker_can_be_turned_off(self) -> None:
        path = write_config(self.root / "off.toml", dispatch={"marker": False})
        self.assertFalse(load_config(path).dispatch_marker)

    def test_marker_must_be_a_boolean(self) -> None:
        path = write_config(self.root / "odd.toml", dispatch={"marker": "yes"})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("dispatch.marker", str(caught.exception))

    def test_front_door_name_is_read(self) -> None:
        path = write_config(self.root / "fd.toml", front_door={"name": "topcat"})
        self.assertEqual(load_config(path).front_door_name, "topcat")

    def test_front_door_name_must_be_a_string(self) -> None:
        path = write_config(self.root / "fd2.toml", front_door={"name": 7})
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_the_git_identity_has_a_default(self) -> None:
        config = load_config(self.config_path)
        self.assertEqual(config.git_name, "clowder-bot")
        self.assertEqual(config.git_email, "94532220+lacattano@users.noreply.github.com")

    def test_the_git_identity_can_be_overridden(self) -> None:
        path = write_config(
            self.root / "git.toml", git={"name": "my-bot", "email": "bot@example.com"}
        )
        config = load_config(path)
        self.assertEqual(config.git_name, "my-bot")
        self.assertEqual(config.git_email, "bot@example.com")

    def test_git_identity_env_beats_the_file(self) -> None:
        with clean_env(CLOWDER_GIT_EMAIL="env@example.com"):
            config = load_config(self.config_path)
        self.assertEqual(config.git_email, "env@example.com")

    def test_an_unknown_git_key_is_refused(self) -> None:
        path = write_config(self.root / "gitbad.toml", git={"nmae": "typo"})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("unknown git keys", str(caught.exception))

    def test_a_git_value_must_be_a_string(self) -> None:
        path = write_config(self.root / "gitnum.toml", git={"email": 7})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("git.email", str(caught.exception))

    def test_the_floors_default_to_the_measured_numbers(self) -> None:
        # On by default: the old percent threshold was opt-in and unset, so nothing
        # measured the box at all. A tenth of visible memory free, 6 GiB of commit
        # headroom, 2 GiB of GPU.
        config = load_config(self.config_path)
        self.assertEqual(config.heavy_min_free_share, 0.10)
        self.assertEqual(config.heavy_min_commit_gib, 6.0)
        self.assertEqual(config.heavy_min_gpu_gib, 2.0)
        # The last-resort guard: free below this much refuses whatever commit says.
        self.assertEqual(config.heavy_min_hard_gib, 1.0)
        self.assertIsNone(config.heavy_max_load)
        self.assertEqual(config.floors.min_free_share, 0.10)
        self.assertEqual(config.floors.min_hard_free_gib, 1.0)

    def test_the_floors_are_read(self) -> None:
        path = write_config(
            self.root / "gates.toml",
            gates={
                "heavy_min_free_share": 0.2,
                "heavy_min_commit_gib": 8,
                "heavy_max_load": 1.5,
            },
        )
        config = load_config(path)
        self.assertEqual(config.heavy_min_free_share, 0.2)
        self.assertEqual(config.heavy_min_commit_gib, 8.0)
        self.assertEqual(config.heavy_max_load, 1.5)

    def test_a_free_share_that_is_not_a_share_is_refused(self) -> None:
        # 10 would be read as ten times the visible memory, so every step would be
        # refused. It is a config error with the meaning spelled out.
        path = write_config(self.root / "gates-share.toml", gates={"heavy_min_free_share": 10})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        message = str(caught.exception)
        self.assertIn("gates.heavy_min_free_share", message)
        self.assertIn("between 0 and 1", message)

    def test_a_floor_of_null_switches_that_check_off(self) -> None:
        path = self.root / "gates-null.toml"
        path.write_text("[gates]\nheavy_min_gpu_gib = 0\n", encoding="utf-8")
        config = load_config(path)
        self.assertEqual(config.heavy_min_gpu_gib, 0.0)

    def test_the_hard_free_floor_is_read_and_can_be_switched_off(self) -> None:
        path = write_config(self.root / "gates-hard.toml", gates={"heavy_min_hard_gib": 2})
        self.assertEqual(load_config(path).floors.min_hard_free_gib, 2.0)
        off = self.root / "gates-hard-off.toml"
        off.write_text("[gates]\nheavy_min_hard_gib = 0\n", encoding="utf-8")
        self.assertEqual(load_config(off).floors.min_hard_free_gib, 0.0)

    def test_the_retired_percent_threshold_names_its_replacement(self) -> None:
        # A config still holding it would otherwise be read as "no gate at all", which
        # is the confusion this key caused. It is refused with the new keys named.
        path = write_config(self.root / "gates-old.toml", gates={"heavy_max_memory": 80})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        message = str(caught.exception)
        self.assertIn("gates.heavy_max_memory is retired", message)
        self.assertIn("gates.heavy_min_free_share", message)
        self.assertIn("gates.heavy_min_commit_gib", message)

    def test_the_retired_free_gib_floor_names_its_replacement(self) -> None:
        # One fixed number for boxes of different sizes is what refused a step on the
        # box with the room, so it is refused here rather than silently rescaled.
        path = write_config(self.root / "gates-gib.toml", gates={"heavy_min_free_gib": 4})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        message = str(caught.exception)
        self.assertIn("gates.heavy_min_free_gib is retired", message)
        self.assertIn("gates.heavy_min_free_share", message)

    def test_an_unknown_gates_key_is_refused(self) -> None:
        path = write_config(self.root / "gatesbad.toml", gates={"heavy_max": 80})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("unknown gates keys", str(caught.exception))

    def test_a_gates_threshold_must_be_a_number(self) -> None:
        path = write_config(self.root / "gatesstr.toml", gates={"heavy_min_free_share": "high"})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("gates.heavy_min_free_share", str(caught.exception))

    def test_a_negative_gates_threshold_is_refused(self) -> None:
        path = write_config(self.root / "gatesneg.toml", gates={"heavy_max_load": -1})
        with self.assertRaises(ConfigError) as caught:
            load_config(path)
        self.assertIn("gates.heavy_max_load", str(caught.exception))

    def test_a_non_finite_gates_threshold_is_refused(self) -> None:
        # `nan` compares false against every load, so it would refuse every heavy
        # step; `inf` is not a threshold. Both are config errors, not numbers.
        for key, literal in (("heavy_min_free_share", "nan"), ("heavy_max_load", "inf")):
            path = self.root / f"gates-{literal}.toml"
            path.write_text(f"[gates]\n{key} = {literal}\n", encoding="utf-8")
            with self.assertRaises(ConfigError) as caught:
                load_config(path)
            self.assertIn(f"gates.{key}", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
