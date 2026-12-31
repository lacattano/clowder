from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clowder import gitcmd
from clowder.errors import UsageError
from clowder.gitcmd import Identity
from clowder.mux import AgentInfo, MuxResult
from clowder.topology import (
    agents_in_repo,
    derive_name,
    ensure_agent,
    inside,
    match_agent,
    role_of,
    sanitise,
    workspace_for_repo,
    write_remote_pi_config,
)


def agent(
    name: str,
    cwd: str,
    pane: str = "w1:p1",
    workspace: str | None = None,
) -> AgentInfo:
    return AgentInfo(name=name, pane_id=pane, cwd=cwd, workspace_id=workspace, status="idle")


class StubMux:
    """Records what would have been created, without a multiplexer."""

    def __init__(
        self,
        agents: list[AgentInfo] | None = None,
        start_ok: bool = True,
        move_ok: bool = True,
        close_ok: bool = True,
        move_reports_id: bool = True,
    ):
        self.existing = list(agents or [])
        self.start_ok = start_ok
        self.move_ok = move_ok
        self.close_ok = close_ok
        self.move_reports_id = move_reports_id
        self.made: list[AgentInfo] = []
        self.actions: list[str] = []
        self.moves: list[tuple[str, str | None]] = []
        self.last_cwd = ""
        self.last_env: dict[str, str] | None = None
        self.pane = 100
        self.bus_read_argv = None
        self.prompts: list[tuple[str, str]] = []
        self._session_dir = Path(tempfile.mkdtemp(prefix="clowder-stub-"))

    def list_agents(self, timeout_s: float = 15.0) -> list[AgentInfo]:
        return self.existing + self.made

    def split_pane(self, cwd, direction="right", focus=False, env=None, timeout_s=20.0) -> str:
        self.actions.append(f"split {cwd}")
        self.last_cwd = str(cwd)
        self.last_env = dict(env) if env else None
        self.pane += 1
        return f"w9:p{self.pane}"

    def move_pane(self, pane_id, workspace_id=None, focus=False, timeout_s=20.0) -> MuxResult:
        if workspace_id:
            self.actions.append(f"move {pane_id} --workspace {workspace_id} --new-tab")
        else:
            self.actions.append(f"move {pane_id} --new-tab")
        if not self.move_ok:
            return MuxResult(
                argv=("herdr", "pane", "move"),
                returncode=4,
                stdout='{"error": {"code": "no_such_workspace", "message": "gone"}}',
                stderr="",
                duration_ms=5,
            )
        self.moves.append((pane_id, workspace_id))
        # A move gives the pane a new id in the target workspace, exactly as the
        # real multiplexer does. Holding the split's id afterwards would be stale.
        self.pane += 1
        moved = f"{workspace_id or 'w1'}:p{self.pane}"
        if not self.move_reports_id:
            # A move that succeeds but does not name the pane's new id.
            return MuxResult(
                argv=("herdr", "pane", "move"),
                returncode=0,
                stdout=json.dumps({"result": {}}),
                stderr="",
                duration_ms=5,
            )
        return MuxResult(
            argv=("herdr", "pane", "move"),
            returncode=0,
            stdout=json.dumps({"result": {"pane": {"pane_id": moved}}}),
            stderr="",
            duration_ms=5,
        )

    def close_pane(self, pane_id, timeout_s=20.0) -> MuxResult:
        self.actions.append(f"close {pane_id}")
        if not self.close_ok:
            return MuxResult(
                argv=("herdr", "pane", "close"),
                returncode=4,
                stdout='{"error": {"code": "no_such_pane", "message": "already gone"}}',
                stderr="",
                duration_ms=5,
            )
        return MuxResult(
            argv=("herdr", "pane", "close"),
            returncode=0,
            stdout='{"result": {}}',
            stderr="",
            duration_ms=5,
        )

    def start_agent(self, name, pane_id, kind="pi", timeout_s=None) -> MuxResult:
        self.actions.append(f"start {name} {kind} {pane_id}")
        if not self.start_ok:
            return MuxResult(
                argv=("herdr", "agent", "start"),
                returncode=4,
                stdout='{"error": {"code": "agent_not_ready", "message": "blocked"}}',
                stderr="",
                duration_ms=5,
            )
        session = self._session_dir / f"{name}.jsonl"
        session.write_text("", encoding="utf-8")
        self.made.append(
            AgentInfo(
                name=name,
                pane_id=pane_id,
                cwd=self.last_cwd,
                status="idle",
                session_path=str(session),
            )
        )
        return MuxResult(
            argv=("herdr", "agent", "start"),
            returncode=0,
            stdout="{}",
            stderr="",
            duration_ms=5,
        )

    def prompt(self, agent, brief, timeout_s=60.0, wait=False, until=()):
        self.prompts.append((agent, brief))
        return MuxResult(
            argv=("herdr", "agent", "prompt", agent, brief),
            returncode=0,
            stdout="{}",
            stderr="",
            duration_ms=5,
        )

    def read_input(self, target, timeout_s=15.0) -> str | None:
        return ""


class SanitiseTest(unittest.TestCase):
    def test_a_repo_with_a_dot_and_a_dash(self) -> None:
        self.assertEqual(sanitise("llama.cpp-strixhalo-fork"), "llama-cpp-strixhalo-fork")

    def test_uppercase_and_spaces(self) -> None:
        self.assertEqual(sanitise("Cat Tan Trading"), "cat-tan-trading")

    def test_a_name_that_starts_with_a_digit(self) -> None:
        # The multiplexer requires a name to start with a letter.
        self.assertEqual(sanitise("3d-printer"), "a3d-printer")

    def test_empty_input_still_yields_a_name(self) -> None:
        self.assertEqual(sanitise("..."), "repo")

    def test_length_is_capped(self) -> None:
        self.assertLessEqual(len(sanitise("x" * 200)), 32)


class DeriveNameTest(unittest.TestCase):
    def test_repo_and_role(self) -> None:
        self.assertEqual(derive_name("cat-tan-trading", "maker"), "cat-tan-trading-maker")

    def test_the_role_survives_a_long_repo_name(self) -> None:
        name = derive_name("x" * 60, "verifier")
        self.assertLessEqual(len(name), 32)
        self.assertTrue(name.endswith("-verifier"))

    def test_the_name_is_acceptable_to_the_multiplexer(self) -> None:
        for repo in ("llama.cpp-strixhalo-fork", "3d printer", "Cat Tan Trading"):
            name = derive_name(repo, "researcher")
            self.assertLessEqual(len(name), 32)
            self.assertRegex(name, r"^[a-z][a-z0-9_-]*$")


class InsideTest(unittest.TestCase):
    def test_a_subdirectory_is_inside(self) -> None:
        self.assertTrue(inside("C:/code/myrepo/.worktrees/refund", "C:/code/myrepo"))

    def test_the_same_directory_is_inside(self) -> None:
        self.assertTrue(inside("C:/code/myrepo", "C:/code/myrepo"))

    def test_a_sibling_is_not_inside(self) -> None:
        self.assertFalse(inside("C:/code/other", "C:/code/myrepo"))

    def test_a_prefix_that_is_not_a_directory_boundary(self) -> None:
        # "myrepo-old" must not count as being in "myrepo".
        self.assertFalse(inside("C:/code/myrepo-old", "C:/code/myrepo"))

    def test_an_empty_agent_directory_is_not_inside(self) -> None:
        self.assertFalse(inside("", "C:/code/myrepo"))


class RoleOfTest(unittest.TestCase):
    def test_a_role_word_names_the_role(self) -> None:
        self.assertEqual(role_of("maker"), "maker")
        self.assertEqual(role_of("clowder-maker"), "maker")
        self.assertEqual(role_of("tancat-verifier"), "verifier")
        self.assertEqual(role_of("researcher"), "researcher")

    def test_the_older_word_for_the_reviewer_names_the_verifier(self) -> None:
        # The crew skill calls the reviewer the verifier, and a hand-made crew often
        # names its pane `-reviewer`. Both words reach the one role, so a dispatch
        # to either names the skill that holds it (job t-1690).
        self.assertEqual(role_of("reviewer"), "verifier")
        self.assertEqual(role_of("clowder-reviewer"), "verifier")

    def test_a_name_that_names_no_role_says_so(self) -> None:
        self.assertIsNone(role_of("clowder"))
        self.assertIsNone(role_of("topcat"))


class MatchAgentTest(unittest.TestCase):
    def test_the_derived_name_wins(self) -> None:
        agents = [
            agent("maker", "C:/code/myrepo"),
            agent("myrepo-maker", "C:/code/myrepo"),
        ]
        chosen = match_agent(agents, "C:/code/myrepo", "myrepo", "maker")
        assert chosen is not None
        self.assertEqual(chosen.name, "myrepo-maker")

    def test_a_bare_role_name_is_reused(self) -> None:
        # How a crew is usually named by hand: maker, verifier, teacher.
        agents = [agent("verifier", "C:/code/myrepo")]
        chosen = match_agent(agents, "C:/code/myrepo", "myrepo", "verifier")
        assert chosen is not None
        self.assertEqual(chosen.name, "verifier")

    def test_a_role_suffix_is_reused(self) -> None:
        agents = [agent("tancat-verifier", "C:/code/myrepo")]
        chosen = match_agent(agents, "C:/code/myrepo", "myrepo", "verifier")
        assert chosen is not None
        self.assertEqual(chosen.name, "tancat-verifier")

    def test_the_only_agent_in_the_repo_is_used(self) -> None:
        agents = [agent("odd-name", "C:/code/myrepo")]
        chosen = match_agent(agents, "C:/code/myrepo", "myrepo", "teacher")
        assert chosen is not None
        self.assertEqual(chosen.name, "odd-name")

    def test_two_agents_and_no_role_match_is_left_to_the_human(self) -> None:
        agents = [
            agent("maker", "C:/code/myrepo"),
            agent("verifier", "C:/code/myrepo"),
        ]
        self.assertIsNone(match_agent(agents, "C:/code/myrepo", "myrepo", "teacher"))

    def test_an_agent_in_another_repo_is_never_matched(self) -> None:
        agents = [agent("maker", "C:/code/myrepo")]
        self.assertIsNone(match_agent(agents, "C:/code/other", "other", "maker"))

    def test_agents_in_repo_includes_a_worktree(self) -> None:
        agents = [
            agent("main-maker", "C:/code/myrepo"),
            agent("wt-maker", "C:/code/myrepo/.worktrees/refund"),
            agent("elsewhere", "C:/code/other"),
        ]
        found = [a.name for a in agents_in_repo(agents, "C:/code/myrepo")]
        self.assertEqual(found, ["main-maker", "wt-maker"])


class EnsureAgentTest(unittest.TestCase):
    def test_an_existing_agent_is_reused_and_nothing_is_created(self) -> None:
        mux = StubMux([agent("maker", "C:/code/myrepo")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertTrue(result.ok)
        self.assertFalse(result.created)
        assert result.agent is not None
        self.assertEqual(result.agent.name, "maker")
        self.assertEqual(mux.actions, [])

    def test_a_missing_agent_is_created_in_the_repo(self) -> None:
        mux = StubMux([])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertTrue(result.ok)
        self.assertTrue(result.created)
        assert result.agent is not None
        self.assertEqual(result.agent.name, "myrepo-maker")
        self.assertEqual(Path(result.agent.cwd or ""), Path("C:/code/myrepo"))
        # Default placement: a new tab in the caller's workspace, so the caller's
        # pane is not left split. There is no peer workspace to join.
        self.assertEqual(
            mux.actions,
            [
                f"split {Path('C:/code/myrepo')}",
                "move w9:p101 --new-tab",
                "start myrepo-maker pi w1:p102",
            ],
        )

    def test_a_new_pane_gets_a_remote_pi_config_that_turns_the_relay_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "myrepo"
            repo.mkdir()
            gitcmd.run_git(repo, "init", "-b", "main")
            gitcmd.run_git(repo, "config", "user.email", "test@example.com")
            gitcmd.run_git(repo, "config", "user.name", "Test")
            (repo / "readme.md").write_text("x\n", encoding="utf-8")
            gitcmd.run_git(repo, "add", "readme.md")
            gitcmd.run_git(repo, "commit", "-m", "first")

            mux = StubMux([])
            result = ensure_agent(mux, "myrepo", repo, role="maker")
            self.assertTrue(result.ok)

            space = repo / ".worktrees" / "myrepo-maker"
            config = space / ".pi" / "remote-pi" / "config.json"
            self.assertTrue(config.is_file(), "the new pane can reach the relay")
            data = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(data["agent_name"], "myrepo-maker")
            self.assertIs(data["auto_start_relay"], True)

    def test_a_write_failure_leaves_no_pane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "myrepo"
            repo.mkdir()
            mux = StubMux([])
            with (
                mock.patch(
                    "clowder.topology.write_remote_pi_config",
                    side_effect=OSError("disk full"),
                ),
                self.assertRaises(OSError),
            ):
                ensure_agent(mux, "myrepo", repo, role="maker")
            self.assertEqual(mux.actions, [], "no pane was made")

    def test_the_crew_identity_reaches_the_new_panes_environment(self) -> None:
        identity = Identity("clowder-bot", "bot@example.com")
        mux = StubMux([])
        ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker", identity=identity)
        self.assertEqual(mux.last_env, identity.env())
        self.assertEqual(mux.last_env["GIT_AUTHOR_EMAIL"], "bot@example.com")
        self.assertEqual(mux.last_env["GIT_COMMITTER_NAME"], "clowder-bot")

    def test_no_identity_leaves_the_pane_environment_alone(self) -> None:
        mux = StubMux([])
        ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertIsNone(mux.last_env)

    def test_a_repo_that_is_not_git_gets_no_worktree_and_says_so(self) -> None:
        # Nothing to work in: it uses the checkout itself, and reports the reason.
        mux = StubMux([])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertTrue(result.ok)
        self.assertIn("not a git repository", result.note or "")
        self.assertEqual(len(mux.actions), 3)

    def test_an_explicit_name_is_made_even_when_the_role_is_already_taken(self) -> None:
        # The bug a real run found: "make me tancat-maker" handed back the maker.
        mux = StubMux([agent("maker", "C:/code/myrepo")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker", name="myrepo-wt")
        self.assertTrue(result.ok)
        self.assertTrue(result.created)
        assert result.agent is not None
        self.assertEqual(result.agent.name, "myrepo-wt")
        self.assertTrue(mux.actions, "it made a space of its own")

    def test_an_explicit_name_that_already_exists_is_reused(self) -> None:
        mux = StubMux([agent("myrepo-wt", "C:/code/myrepo")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker", name="myrepo-wt")
        self.assertTrue(result.ok)
        self.assertFalse(result.created)
        self.assertEqual(mux.actions, [])

    def test_an_explicit_name_in_another_repo_is_not_reused(self) -> None:
        mux = StubMux([agent("myrepo-wt", "C:/code/elsewhere")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker", name="myrepo-wt")
        self.assertFalse(result.ok)
        self.assertIn("already exists", result.reason or "")

    def test_a_renamed_agent_is_found_by_its_recorded_cwd(self) -> None:
        # A rename that kept the old folder leaves the live agent's cwd under the
        # old name; ensure must still find it by that recorded cwd.
        old_space = "C:/code/myrepo/.worktrees/maker"
        mux = StubMux([agent("tancat-maker-1", old_space)])
        result = ensure_agent(
            mux, "myrepo", "C:/code/myrepo", role="maker", name="tancat-maker-1"
        )
        self.assertTrue(result.ok)
        self.assertFalse(result.created)
        assert result.agent is not None
        self.assertEqual(result.agent.cwd, old_space)
        self.assertEqual(mux.actions, [])

    def test_a_folder_held_by_another_live_agent_is_not_reused_for_its_old_name(self) -> None:
        # A rename left tancat-maker-1 in .worktrees/maker. Making a new agent
        # named maker must not put it in that same folder.
        old_space = "C:/code/myrepo/.worktrees/maker"
        mux = StubMux([agent("tancat-maker-1", old_space)])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker", name="maker")
        self.assertFalse(result.ok)
        self.assertIn("already the space of live agent tancat-maker-1", result.reason or "")
        self.assertEqual(mux.actions, [])

    def test_a_bad_explicit_name_is_refused(self) -> None:
        mux = StubMux([])
        with self.assertRaises(UsageError) as caught:
            ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker", name="Bad Name")
        self.assertIn("not a usable agent name", str(caught.exception))
        self.assertEqual(mux.actions, [])

    def test_creating_is_refused_when_not_allowed(self) -> None:
        mux = StubMux([])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker", create=False)
        self.assertFalse(result.ok)
        self.assertIn("not allowed", result.reason or "")
        self.assertEqual(mux.actions, [])

    def test_a_live_name_from_another_repo_is_not_reused(self) -> None:
        # The name is taken by a pane that serves a different repo. Making a
        # second agent with one name would make the transport ambiguous.
        mux = StubMux([agent("myrepo-maker", "C:/code/other")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertFalse(result.ok)
        self.assertIn("already exists", result.reason or "")
        self.assertEqual(mux.actions, [])

    def test_several_agents_and_no_match_asks_the_human(self) -> None:
        mux = StubMux([agent("maker", "C:/code/myrepo"), agent("verifier", "C:/code/myrepo")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="teacher")
        self.assertFalse(result.ok)
        self.assertEqual(result.candidates, ["maker", "verifier"])
        self.assertEqual(mux.actions, [])

    def test_a_failed_start_is_reported_and_nothing_is_claimed(self) -> None:
        mux = StubMux([], start_ok=False)
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertFalse(result.ok)
        self.assertIn("agent_not_ready", result.reason or "")
        self.assertFalse(result.created)

    def test_created_but_absent_from_the_list_is_not_claimed(self) -> None:
        class ForgetfulMux(StubMux):
            def list_agents(self, timeout_s: float = 15.0) -> list[AgentInfo]:
                return self.existing

        mux = ForgetfulMux([])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertFalse(result.ok)
        self.assertTrue(result.created)
        self.assertIn("not in the live agent list", result.reason or "")

    def test_the_result_serialises(self) -> None:
        import json

        mux = StubMux([])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        json.dumps(result.as_dict())


class WriteRemotePiConfigTest(unittest.TestCase):
    def test_it_writes_the_name_and_turns_the_relay_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_remote_pi_config(tmp, "myrepo-maker")
            assert path is not None
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["agent_name"], "myrepo-maker")
            self.assertIs(data["auto_start_relay"], True)

    def test_it_keeps_settings_that_are_already_there(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".pi" / "remote-pi" / "config.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps({"relay": "http://relay", "agent_name": "old"}),
                encoding="utf-8",
            )
            write_remote_pi_config(tmp, "new")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["relay"], "http://relay")
            self.assertEqual(data["agent_name"], "new")
            self.assertIs(data["auto_start_relay"], True)

    def test_a_missing_folder_is_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope"
            self.assertIsNone(write_remote_pi_config(missing, "x"))
            self.assertFalse(missing.exists())

    def test_an_existing_false_is_kept(self) -> None:
        # A pane deliberately taken off the relay stays off.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".pi" / "remote-pi" / "config.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"auto_start_relay": False}), encoding="utf-8")
            write_remote_pi_config(tmp, "myrepo-maker")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIs(data["auto_start_relay"], False)
            self.assertEqual(data["agent_name"], "myrepo-maker")

    def test_a_new_file_turns_the_relay_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_remote_pi_config(tmp, "myrepo-maker")
            assert path is not None
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIs(data["auto_start_relay"], True)


class PanePlacementTest(unittest.TestCase):
    """Where a new pane lands: a new tab by default, or beside the caller on request."""

    def test_a_new_agent_joins_a_peer_workspace_as_a_new_tab(self) -> None:
        mux = StubMux([agent("verifier", "C:/code/myrepo", workspace="w1")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertTrue(result.ok)
        self.assertTrue(result.created)
        self.assertEqual(mux.moves, [("w9:p101", "w1")])
        self.assertEqual(
            mux.actions,
            [
                f"split {Path('C:/code/myrepo')}",
                "move w9:p101 --workspace w1 --new-tab",
                # The move renumbers the pane, so the agent starts in the new id,
                # not the id the split returned.
                "start myrepo-maker pi w1:p102",
            ],
        )
        assert result.agent is not None
        self.assertEqual(result.agent.pane_id, "w1:p102")

    def test_creation_defaults_to_a_new_tab(self) -> None:
        # No peer workspace to join: the pane still opens as a new tab, in the
        # caller's own workspace, so the caller's pane is never left split.
        mux = StubMux([])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertTrue(result.ok)
        self.assertEqual(mux.moves, [("w9:p101", None)])
        self.assertEqual(
            mux.actions,
            [
                f"split {Path('C:/code/myrepo')}",
                "move w9:p101 --new-tab",
                "start myrepo-maker pi w1:p102",
            ],
        )

    def test_an_explicit_split_keeps_the_pane_beside_the_caller(self) -> None:
        mux = StubMux([])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker", split=True)
        self.assertTrue(result.ok)
        self.assertEqual(mux.moves, [])
        self.assertNotIn("move", " ".join(mux.actions))
        self.assertNotIn("close", " ".join(mux.actions), "a split on purpose is kept")
        self.assertEqual(
            mux.actions,
            [f"split {Path('C:/code/myrepo')}", "start myrepo-maker pi w9:p101"],
        )

    def test_a_peer_in_another_repo_does_not_draw_the_pane_over(self) -> None:
        mux = StubMux([agent("other-maker", "C:/code/other", workspace="w7")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertTrue(result.ok)
        # It does not join w7; it opens a new tab in the caller's own workspace.
        self.assertEqual(mux.moves, [("w9:p101", None)])

    def test_a_peer_with_no_workspace_reported_still_opens_a_new_tab(self) -> None:
        # An older multiplexer may report no workspace. A new tab in the caller's
        # workspace does not depend on knowing one, so do not fall back to a split.
        mux = StubMux([agent("verifier", "C:/code/myrepo")])
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertTrue(result.ok)
        self.assertEqual(mux.moves, [("w9:p101", None)])

    def test_a_failed_move_is_reported_and_the_agent_is_not_started(self) -> None:
        mux = StubMux([agent("verifier", "C:/code/myrepo", workspace="w1")], move_ok=False)
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertFalse(result.ok)
        self.assertIn("could not move", result.reason or "")
        self.assertIn("no_such_workspace", result.reason or "")
        self.assertNotIn("start", " ".join(mux.actions))

    def test_a_failed_move_closes_the_split_pane(self) -> None:
        # The split is still in the caller's tab, so close it. Otherwise the
        # caller's tab stays halved and the report is false.
        mux = StubMux([agent("verifier", "C:/code/myrepo", workspace="w1")], move_ok=False)
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertFalse(result.ok)
        self.assertIn("close w9:p101", mux.actions)
        self.assertIn("was closed", result.reason or "")

    def test_a_failed_move_that_cannot_be_closed_says_the_tab_is_halved(self) -> None:
        mux = StubMux(
            [agent("verifier", "C:/code/myrepo", workspace="w1")],
            move_ok=False,
            close_ok=False,
        )
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertFalse(result.ok)
        self.assertIn("could not be closed", result.reason or "")
        self.assertIn("still halved", result.reason or "")
        self.assertIn("no_such_pane", result.reason or "")
        self.assertNotIn("start", " ".join(mux.actions))

    def test_a_move_that_reports_no_new_id_is_reported(self) -> None:
        # The move succeeded but did not name the pane's new id, so the agent
        # cannot be started in it and the pane cannot be closed.
        mux = StubMux([], move_reports_id=False)
        result = ensure_agent(mux, "myrepo", "C:/code/myrepo", role="maker")
        self.assertFalse(result.ok)
        self.assertIn("did not report the pane's new id", result.reason or "")
        self.assertNotIn("start", " ".join(mux.actions))
        self.assertNotIn("close", " ".join(mux.actions))

    def test_the_workspace_choice_is_stable_when_two_peers_report_one(self) -> None:
        agents = [
            agent("zebra", "C:/code/myrepo", workspace="w2"),
            agent("alpha", "C:/code/myrepo", workspace="w1"),
        ]
        self.assertEqual(workspace_for_repo(agents, "C:/code/myrepo"), "w1")

    def test_a_peer_with_no_workspace_is_passed_over_for_one_that_has_it(self) -> None:
        agents = [
            agent("alpha", "C:/code/myrepo"),
            agent("beta", "C:/code/myrepo", workspace="w3"),
        ]
        self.assertEqual(workspace_for_repo(agents, "C:/code/myrepo"), "w3")


if __name__ == "__main__":
    unittest.main()
