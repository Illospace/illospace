"""Board wake delivery into local T3 threads, with fakes for Illo and T3."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from collectors.common import CollectorError
from collectors.t3 import collector as module
from collectors.t3.board_wakes import (
    BoardWakes,
    WakeAgent,
    board_post_receipt,
    board_thread_id,
)
from collectors.t3.collector import Config, Thread, run, wake_delay


class FakeIllo:
    def __init__(self):
        self.wakes = []
        self.acked = []
        self.fail_pull = False
        self.fail_ack = False

    def call(self, name, args):
        if name == "board_wake_pull":
            if self.fail_pull:
                raise CollectorError("The pull failed.")
            return {"wakes": list(self.wakes)}
        assert name == "board_wake_ack"
        if self.fail_ack:
            raise CollectorError("The ack failed.")
        self.acked.append(args["wake_ids"])
        self.wakes = [w for w in self.wakes if w["wake_id"] not in args["wake_ids"]]
        return {"acked": len(args["wake_ids"])}


class FakeT3:
    def __init__(self):
        self.open = {"local-a", "local-b", "inbox"}
        self.sent = []
        self.launched = []
        self.fail_send = False

    def thread_open(self, thread_id):
        return thread_id in self.open

    def send(self, thread_id, message, request_id):
        if self.fail_send:
            raise CollectorError("T3 refused the turn.")
        self.sent.append((thread_id, message, request_id))

    def launch(self, project_id, title, message, request_id):
        self.launched.append((project_id, title, message, request_id))
        return f"spawned-{len(self.launched)}"


def wake(wake_id, thread_id, post_id=None):
    return {"wake_id": wake_id, "event": "board.wake", "target": "agent:desk", "thread_id": thread_id,
            "post_id": post_id or wake_id * 10, "kind": "message", "at": "2026-01-01T00:00:00+00:00"}


def receipt(thread, board_thread, finished="2026-01-01T00:00:00Z", server="illo", status="completed"):
    return {
        "type": "dynamic_tool", "status": status, "toolName": f"mcp__{server}__board_post",
        "toolSource": {"key": f"mcp:{server}", "name": server, "kind": "integration"},
        "completedAt": finished,
        "output": {"structuredContent": {"thread_id": board_thread, "post_id": 7}},
    }


@pytest.fixture
def make(tmp_path):
    def build(**overrides):
        token = tmp_path / "wake-token"
        token.write_text("example-wake-token\n")
        t3_token = tmp_path / "t3-token"
        t3_token.write_text("example-t3-token\n")
        values = {
            "mcp_url": "https://illo.example/mcp", "token_file": token, "t3_token_file": t3_token,
            "state_file": tmp_path / "state.json", "board_wakes": True,
            "wake_agents": {"desk": {"token_file": str(token)}}, **overrides,
        }
        config = Config(**values)
        saves = []
        collector = SimpleNamespace(config=config, source=FakeT3(), state={}, clock=lambda: 1_000_000.0)
        collector.save = lambda: saves.append(json.loads(json.dumps(collector.state)))
        illo = FakeIllo()
        wakes = BoardWakes(collector, list(config.wake_agents.values()), {"desk": illo})
        return wakes, collector.source, illo, saves

    return build


def bind(wakes, board_thread, local, finished="2026-01-01T00:00:00Z"):
    thread = Thread(local, "t", "working", "", "", "p")
    thread.board_posts = [board_post_receipt(receipt(local, board_thread, finished), {"illo"})]
    wakes.scan_threads([thread])


def test_warm_wake_sends_one_opaque_queued_turn_then_acks(make):
    wakes, t3, illo, saves = make()
    bind(wakes, 41, "local-a")
    illo.wakes = [wake(5, 41)]
    wakes.tick()
    [(thread, message, request_id)] = t3.sent
    assert thread == "local-a" and request_id == "illo-board-wake-5"
    assert "board thread 41" in message and "board_read" in message
    assert illo.acked == [[5]]
    # The state file recorded the delivery before the ack went out.
    assert "5" in saves[-1]["board"]["sent"]


def test_a_crash_before_the_ack_redelivers_without_a_second_turn(make):
    wakes, t3, illo, _ = make()
    bind(wakes, 41, "local-a")
    illo.wakes = [wake(5, 41)]
    illo.fail_ack = True
    with pytest.raises(CollectorError):
        wakes.tick()
    illo.fail_ack = False
    wakes.tick()
    assert len(t3.sent) == 1 and illo.acked == [[5]]


def test_a_lost_state_file_resends_with_the_same_request_id(make):
    wakes, t3, illo, _ = make()
    bind(wakes, 41, "local-a")
    illo.wakes = [wake(5, 41)]
    illo.fail_ack = True
    with pytest.raises(CollectorError):
        wakes.tick()
    wakes.state["sent"].clear()  # The process stopped before it saved.
    illo.fail_ack = False
    wakes.tick()
    # T3 drops the repeated clientRequestId, so the agent still gets one turn.
    assert [s[2] for s in t3.sent] == ["illo-board-wake-5", "illo-board-wake-5"]


def test_a_failed_send_is_not_acknowledged(make):
    wakes, t3, illo, _ = make()
    bind(wakes, 41, "local-a")
    illo.wakes = [wake(5, 41)]
    t3.fail_send = True
    with pytest.raises(CollectorError):
        wakes.tick()
    assert illo.acked == [] and "5" not in wakes.state["sent"]


def test_wakes_for_one_local_thread_share_one_turn(make):
    wakes, t3, illo, _ = make()
    bind(wakes, 41, "local-a")
    bind(wakes, 42, "local-a")
    illo.wakes = [wake(6, 42), wake(5, 41)]
    wakes.tick()
    [(thread, message, request_id)] = t3.sent
    assert request_id == "illo-board-wake-5-6" and "41, 42" in message
    assert illo.acked == [[5, 6]]


def test_the_latest_local_poster_owns_the_board_thread(make):
    wakes, t3, illo, _ = make()
    bind(wakes, 41, "local-a", "2026-01-01T00:00:00Z")
    bind(wakes, 41, "local-b", "2026-01-02T00:00:00Z")
    bind(wakes, 41, "local-a", "2025-12-31T00:00:00Z")  # An older receipt read later.
    illo.wakes = [wake(5, 41)]
    wakes.tick()
    assert t3.sent[0][0] == "local-b"


@pytest.mark.parametrize("gone", ["archived", "unbound"])
def test_cold_wake_is_skipped_and_acknowledged_by_default(make, gone):
    wakes, t3, illo, _ = make()
    if gone == "archived":
        bind(wakes, 41, "local-a")
        t3.open.discard("local-a")
    illo.wakes = [wake(5, 41)]
    wakes.tick()
    assert t3.sent == [] and t3.launched == [] and illo.acked == [[5]]


def test_cold_wake_goes_to_the_inbox_thread_or_waits(make):
    wakes, t3, illo, _ = make(cold_policy="inbox_thread", cold_inbox_thread_id="inbox")
    illo.wakes = [wake(5, 41)]
    wakes.tick()
    assert t3.sent[0][0] == "inbox" and illo.acked == [[5]]
    t3.open.discard("inbox")
    illo.wakes = [wake(6, 43)]
    wakes.tick()
    assert len(t3.sent) == 1 and illo.acked == [[5]]


def test_cold_spawn_launches_binds_and_respects_its_cap(make):
    wakes, t3, illo, _ = make(cold_policy="spawn", cold_spawn_project_id="project-a", cold_spawn_max=1)
    illo.wakes = [wake(5, 41)]
    wakes.tick()
    [(project, _, message, request_id)] = t3.launched
    assert project == "project-a" and request_id == "illo-board-wake-5" and "41" in message
    assert illo.acked == [[5]]
    # The new thread owns the board thread from now on.
    t3.open.add("spawned-1")
    illo.wakes = [wake(6, 41)]
    wakes.tick()
    assert t3.sent[0][0] == "spawned-1"
    # A second cold thread waits: the cap allows one spawn per hour.
    illo.wakes = [wake(7, 99)]
    wakes.tick()
    assert len(t3.launched) == 1 and illo.acked[-1] == [6]


def test_a_failed_pull_raises_for_backoff(make):
    wakes, _, illo, _ = make()
    illo.fail_pull = True
    with pytest.raises(CollectorError):
        wakes.tick()


def test_backoff_grows_with_jitter_and_has_a_cap(make):
    config = make()[0].config
    assert wake_delay(config, 0) == 5
    for failures, base in ((1, 10), (3, 40)):
        delays = {wake_delay(config, failures) for _ in range(50)}
        assert all(base * 0.75 <= d <= base * 1.25 for d in delays) and len(delays) > 1
    assert wake_delay(config, 30) <= module.WAKE_BACKOFF_MAX_S * 1.25


def test_wake_tick_runs_on_its_own_timer(make, monkeypatch):
    wakes = make()[0]
    now = [0.0]
    calls = []

    class Stop(Exception):
        pass

    def sleep(seconds):
        now[0] += seconds
        if now[0] > 61:
            raise Stop

    collector = SimpleNamespace(
        wakes=SimpleNamespace(tick=lambda: calls.append(("wake", now[0]))),
        poll=lambda: calls.append(("lane", now[0])),
    )
    monkeypatch.setattr(module, "_code_changed", lambda _: False)
    with pytest.raises(Stop):
        run(collector, wakes.config, "x", once=False, clock=lambda: now[0], sleep=sleep)
    lanes = [t for kind, t in calls if kind == "lane"]
    ticks = [t for kind, t in calls if kind == "wake"]
    assert lanes == [0, 30, 60] and len(ticks) == 13


@pytest.mark.parametrize(("output", "expected"), [
    ({"structuredContent": {"thread_id": 3}}, 3),
    ({"content": '{"thread_id": 4, "post_id": 1}'}, 4),
    ('{"thread_id": 5}', 5),
    ({"thread_id": 6}, 6),
    ({"thread_id": True}, None),
    ("Error in MCP tool execution", None),
    ({"structuredContent": {"thread_id": -1}}, None),
])
def test_board_thread_id_reads_each_reply_form(output, expected):
    assert board_thread_id(output) == expected


def test_receipts_need_a_finished_post_from_a_configured_server():
    assert board_post_receipt(receipt("t", 3), {"illo"})[:2] == ("illo", 3)
    assert board_post_receipt(receipt("t", 3, status="failed"), {"illo"}) is None
    assert board_post_receipt(receipt("t", 3, server="other"), {"illo"}) is None
    item = receipt("t", 3)
    item["toolName"] = "mcp__illo__board_read"
    assert board_post_receipt(item, {"illo"}) is None
    item["toolName"] = "illo.board_post"
    assert board_post_receipt(item, {"illo"})[:2] == ("illo", 3)


def t3_database(path, items, *, projects=None):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, "
                   "project_id TEXT NOT NULL, archived_at TEXT, deleted_at TEXT)")
        db.execute("CREATE TABLE orchestration_v2_projection_turn_items (turn_item_id TEXT PRIMARY KEY, "
                   "thread_id TEXT NOT NULL, type TEXT NOT NULL, status TEXT NOT NULL, payload_json TEXT NOT NULL)")
        for thread, project in (projects or {"local-a": "p", "local-b": "p", "local-c": "other"}).items():
            db.execute("INSERT OR IGNORE INTO orchestration_v2_projection_threads VALUES (?,?,NULL,NULL)",
                       (thread, project))
        for n, (thread, item) in enumerate(items):
            db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?)",
                       (f"item-{n}", thread, item["type"], item["status"], json.dumps(item)))


def test_sqlite_scan_binds_incrementally_and_respects_the_project_map(make, tmp_path):
    path = tmp_path / "statev2.sqlite"
    t3_database(path, [
        ("local-a", receipt("local-a", 41, "2026-01-01T00:00:00Z")),
        ("local-c", receipt("local-c", 42, "2026-01-01T00:00:00Z")),
        ("local-b", receipt("local-b", 43, "2026-01-01T00:00:00Z", status="running")),
    ])
    wakes = make(data_path=path, projects={"p": "acme/app"})[0]
    wakes.scan_sqlite()
    assert {k: v["thread"] for k, v in wakes.state["bindings"]["desk"].items()} == {"41": "local-a"}
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?)",
                   ("item-9", "local-b", "dynamic_tool", "completed",
                    json.dumps(receipt("local-b", 41, "2026-01-02T00:00:00Z"))))
    wakes.scan_sqlite()
    assert wakes.state["bindings"]["desk"]["41"]["thread"] == "local-b"


def test_http_projection_supplies_board_post_receipts(make, tmp_path):
    wakes = make()[0]
    source = module.T3Source(wakes.config)
    thread = source._thread(
        {"id": "local-a", "title": "T", "projectId": "p", "status": "idle"},
        {"turnItems": [receipt("local-a", 41)], "messages": []},
    )
    assert [r[:2] for r in thread.board_posts] == [("illo", 41)]


@pytest.mark.parametrize(("overrides", "message"), [
    ({"wake_agents": {}}, "at least one wake agent"),
    ({"cold_policy": "inbox_thread"}, "cold_inbox_thread_id"),
    ({"cold_policy": "spawn"}, "cold_spawn_project_id"),
    ({"cold_policy": "always"}, "skip, inbox_thread, or spawn"),
    ({"t3_token_file": None}, "ILLO_T3_TOKEN_FILE"),
    ({"wake_agents": {"a": {"token_file": "x"}, "b": {"token_file": "y"}}}, "own mcp_server"),
    ({"wake_agents": {"a": {"token_file": "x", "url": "y"}}}, "token_file and mcp_server only"),
])
def test_config_validation(make, overrides, message):
    with pytest.raises(CollectorError, match=message):
        make(**overrides)


def test_board_wakes_are_off_by_default(tmp_path):
    config = Config(mcp_url="https://illo.example/mcp", token_file=tmp_path / "t")
    assert config.board_wakes is False and config.cold_policy == "skip" and config.wake_poll_seconds == 5
    assert WakeAgent.parse("desk", "~/w").token_file.name == "w"
