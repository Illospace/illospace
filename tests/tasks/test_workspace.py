"""List and agent files are team context and reload with the other files."""

import shutil
from pathlib import Path

import pytest

from illo.cli import parser
from illo.workspace import WorkspaceError, fingerprint, load_workspace
from tests.workspaces import provider_catalog, task_workspace

ROOT = Path(__file__).parents[2]


@pytest.fixture
def root(tmp_path):
    shutil.copytree(ROOT / "workspace.example", tmp_path / "workspace")
    return task_workspace(tmp_path / "workspace")


def test_lists_agents_and_default_list(root):
    workspace = load_workspace(root)
    assert {entry.key for entry in workspace.lists} == {"bugs", "launches"}
    assert workspace.agents[0].wake.type == "github_issue"
    assert workspace.warnings == []
    shutil.rmtree(root / "lists")
    (root / "agents.yaml").unlink()
    config = root / "illo.yaml"
    config.write_text(config.read_text().replace("  task_list: bugs\n", ""))
    workspace = load_workspace(root)
    assert workspace.lists[0].key == "tasks" and workspace.lists[0].done == "person"
    assert not workspace.agents


@pytest.mark.parametrize("file,text,reason", [
    ("agents.yaml", "agents: [{key: Bad, name: Build, owner: ada}]", "key"),
    ("agents.yaml", "agents: [{key: build, name: Build, owner: missing}]", "owner"),
    ("agents.yaml", "agents: [{key: build, name: Build, owner: ada}, {key: build, name: Build, owner: ada}]", "duplicate"),
    ("lists/bad.md", "---\nname: Bad\nholders: [nobody]\n---\nText", "holders"),
    ("lists/bad.md", "---\nname: Bad\ndone: []\n---\nText", "done"),
    ("lists/bad.md", "---\ndescription: No name\n---\nText", "name"),
    ("lists/bad.md", "---\nname: Bad\nsilence: {agent_hours: 0}\n---\nText", "silence"),
    ("lists/bad.md", "---\nname: Bad\nowner: missing\n---\nText", "owner"),
])
def test_bad_files_name_the_path_and_reason(root, file, text, reason):
    path = root / file
    path.write_text(text)
    with pytest.raises(WorkspaceError, match=reason) as error:
        load_workspace(root)
    assert str(path) in str(error.value)


def test_unknown_references_warn_and_changes_change_fingerprint(root):
    before = fingerprint(root)
    (root / "lists/warn.md").write_text("---\nname: Warn\nholders: [agent:missing]\nslack_channel: nowhere\ndone: [custom:missing]\n---\nInstructions")
    workspace = load_workspace(root)
    assert fingerprint(root) != before
    assert len(workspace.warnings) == 3
    assert all("lists/warn.md" in warning for warning in workspace.warnings)
    before = fingerprint(root)
    with (root / "agents.yaml").open("a") as output:
        output.write("\n# An agent file change.\n")
    assert fingerprint(root) != before


def test_token_cli_accepts_agent():
    args = parser().parse_args(["token", "create", "--person", "ada", "--label", "build", "--scope", "agent", "--agent", "build"])
    assert args.agent == "build" and args.scope == "agent"


def test_route_config_defaults_and_validation():
    from pydantic import ValidationError

    from illo.workspace import BrainConfig

    default = {"provider": "fake", "model": "fake-model"}
    config = BrainConfig(routes={"default": default})
    assert config.chatgpt.person_credential == "own" and config.chatgpt.fallback == "none"
    assert config.transcription.provider == "openai"
    for routes in ({"default": {**default, "effort": "Extreme"}}, {"default": default, "unknown": {}},
                   {"default": {**default, "timeout_s": 0}}):
        with pytest.raises(ValidationError):
            BrainConfig(routes=routes)


async def test_live_reload_keeps_old_lists_on_error(app, tmp_path):
    ctx = app.state.ctx
    shutil.copytree(ROOT / "workspace.example", tmp_path / "workspace")
    task_workspace(tmp_path / "workspace")
    ctx.config.workspace_dir = tmp_path / "workspace"
    old = ctx.workspace
    (ctx.config.workspace_dir / "lists/bad.md").write_text("---\nname: Bad\ndone: []\n---\nText")
    with pytest.raises(WorkspaceError):
        await ctx.reload()
    assert ctx.workspace is old


async def test_token_cli_checks_owner_and_lists_agent(pool, root, capsys):
    from illo.cli import execute
    from illo.config import Config

    config = Config(database_url=pool.conninfo, workspace_dir=root)
    base = ["token", "create", "--person", "ada", "--label", "example", "--scope", "agent", "--agent"]
    assert await execute(parser().parse_args([*base, "build"]), config) == 0
    capsys.readouterr()
    await execute(parser().parse_args(["token", "list"]), config)
    assert "build" in capsys.readouterr().out
    for key in ("studio", "missing"):
        with pytest.raises(ValueError, match="agent must exist"):
            await execute(parser().parse_args([*base, key]), config)
    collector = ["token", "create", "--person", "ada", "--label", "example", "--agent", "build"]
    with pytest.raises(ValueError, match="agent or wake scope"):
        await execute(parser().parse_args(collector), config)
    # A wake token binds one agent and pulls only its board wakes.
    wake = [*collector, "--scope", "wake"]
    assert await execute(parser().parse_args(wake), config) == 0
    capsys.readouterr()
    await execute(parser().parse_args(["token", "list"]), config)
    assert "wake  build" in capsys.readouterr().out
    with pytest.raises(ValueError, match="needs an agent"):
        await execute(parser().parse_args(["token", "create", "--person", "ada", "--label", "x",
                                           "--scope", "wake"]), config)


async def test_doctor_prints_task_reference_warnings(pool, root, capsys, monkeypatch):
    from illo.brain.fake import FakeBrain
    from illo.cli import doctor
    from illo.config import Config

    monkeypatch.setattr("illo.brain.client.BrainClient",
                        lambda url: FakeBrain(catalog=provider_catalog()))

    (root / "lists/warn.md").write_text("---\nname: Warn\nholders: [agent:missing]\ndone: [fake:missing]\n---\nInstructions")
    assert await doctor(Config(database_url=pool.conninfo, workspace_dir=root)) == 0
    output = capsys.readouterr().out
    assert "lists/warn.md: unknown holder agent:missing" in output
    assert "unknown check fake:missing" in output


def test_empty_lists_folder_changes_fingerprint(root):
    shutil.rmtree(root / "lists")
    absent = fingerprint(root)
    (root / "lists").mkdir()
    assert fingerprint(root) != absent
    config = root / "illo.yaml"
    config.write_text(config.read_text().replace("  task_list: bugs\n", ""))
    assert not load_workspace(root).lists


def test_unknown_wake_type_warns_and_known_config_keeps_fields(root):
    import yaml

    workspace = load_workspace(root)
    assert workspace.agents[0].model_dump()["wake"]["assignee"] == "acme-ada-example"
    path = root / "agents.yaml"
    path.write_text(yaml.safe_dump({"agents": [{"key": "build", "name": "Build", "owner": "ada", "wake": {"type": "remote"}}]}))
    workspace = load_workspace(root)
    assert any("unknown wake type remote" in warning for warning in workspace.warnings)


@pytest.mark.parametrize("wake", [
    {"type": "webhook", "url": "http://example.com", "secret": "token"},
    {"type": "webhook", "url": "https://user:password@example.com", "secret": "token"},
    {"type": "webhook", "url": "https://example.com", "secret": ""},
    {"type": "github_issue", "assignee": "builder", "repos": ["bad"]},
    {"type": "github_issue", "assignee": "builder", "repos": ["acme/app"], "default_repo": "acme/other"},
])
def test_known_wake_config_validates(root, wake):
    import yaml

    (root / "agents.yaml").write_text(yaml.safe_dump({"agents": [{"key": "build", "name": "Build", "owner": "ada", "wake": wake}]}))
    with pytest.raises(WorkspaceError):
        load_workspace(root)


def test_board_webhook_can_omit_the_vault_key_name(root):
    import yaml

    wake = {"type": "webhook", "url": "https://example.com/wake"}
    agent = {"key": "build", "name": "Build", "owner": "ada", "wake": wake}
    (root / "agents.yaml").write_text(yaml.safe_dump({"agents": [agent]}))
    configured = load_workspace(root).agents[0].wake
    assert str(configured.url) == wake["url"] and configured.secret is None


@pytest.mark.parametrize("values", [
    {"release_max": 0}, {"release_max": 11}, {"check_minutes": 0},
    {"reminder_window": [20, 8]}, {"reminder_window": [-1, 20]},
    {"github_writes_per_hour": 0},
])
def test_task_config_validates(values):
    from pydantic import ValidationError

    from illo.workspace import TasksConfig

    with pytest.raises(ValidationError):
        TasksConfig(**values)


def test_task_defaults_and_missing_alert_list(root):
    from illo.workspace import TasksConfig

    assert TasksConfig().model_dump() == {"wait_check": True, "recheck_days": 3, "release_max": 2, "check_minutes": 5, "reminder_window": (8, 20), "github_writes_per_hour": 30, "stop_grace_minutes": 30}
    config = root / "illo.yaml"
    config.write_text(config.read_text().replace("task_list: bugs", "task_list: missing"))
    with pytest.raises(WorkspaceError, match="unknown list"):
        load_workspace(root)
