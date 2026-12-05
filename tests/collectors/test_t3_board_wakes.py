"""Board wake delivery into local T3 threads, with fakes for Illo and T3."""

import hashlib
import json
import sqlite3

import pytest

from collectors.common import CollectorError
from collectors.t3 import board_wakes as wakes_module
from collectors.t3 import collector as module
from collectors.t3.board_wakes import (
    BACKOFF_MAX_S,
    BoardWakes,
    WakeAgent,
    backoff,
    board_post_receipt,
    board_thread_id,
)
from collectors.t3.collector import Config, run


class FakeIllo:
    def __init__(self, agent="desk"):
        self.agent = agent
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
    """Counts accepted turns the way T3 does: a repeated clientRequestId adds nothing."""

    def __init__(self):
        self.open = {"local-a", "local-b", "inbox"}
        self.requests = {}
        self.launches = {}
        self.fail_send = False
        self.lose_launch_reply = False

    def thread_open(self, thread_id):
        return thread_id in self.open

    def thread_states(self, thread_ids):
        return {t: t in self.open for t in thread_ids if t in self.open or t.startswith("archived")}

    def send(self, thread_id, message, request_id):
        if self.fail_send:
            raise CollectorError("T3 refused the turn.")
        self.requests.setdefault(request_id, (thread_id, message))

    def launch(self, project_id, title, message, request_id):
        thread = self.launches.setdefault(request_id, (f"spawned-{len(self.launches) + 1}", project_id, message))[0]
        self.open.add(thread)
        if self.lose_launch_reply:
            raise CollectorError("The launch reply timed out.")
        return thread

    @property
    def turns(self):
        return list(self.requests.values())


def key(wakes, ids):
    digest = hashlib.sha256(",".join(map(str, sorted(ids))).encode()).hexdigest()[:20]
    return f"illo-board-wake-{wakes.workspace}-{digest}"


def wake(wake_id, thread_id, target="agent:desk"):
    return {"wake_id": wake_id, "event": "board.wake", "target": target, "thread_id": thread_id,
            "post_id": wake_id * 10, "kind": "message", "at": "2026-01-01T00:00:00+00:00"}


def receipt(board_thread, finished="2026-01-01T00:00:00Z", server="illo", status="completed"):
    return {
        "type": "dynamic_tool", "status": status, "toolName": f"mcp__{server}__board_post",
        "toolSource": {"key": f"mcp:{server}", "name": server, "kind": "integration"},
        "completedAt": finished,
        "output": {"structuredContent": {"thread_id": board_thread, "post_id": 7}},
    }


class Database:
    def __init__(self, path):
        self.path = path
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, "
                       "project_id TEXT NOT NULL, archived_at TEXT, deleted_at TEXT)")
            db.execute("CREATE TABLE orchestration_v2_projection_turn_items (turn_item_id TEXT PRIMARY KEY, "
                       "thread_id TEXT NOT NULL, type TEXT NOT NULL, status TEXT NOT NULL, "
                       "payload_json TEXT NOT NULL)")
            for thread, project in (("local-a", "p"), ("local-b", "p"), ("local-c", "other"), ("inbox", "p")):
                db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,NULL,NULL)",
                           (thread, project))
        self.count = 0

    def post(self, thread, board_thread, finished="2026-01-01T00:00:00Z", status="completed", item_id=None):
        self.count += 1
        item = receipt(board_thread, finished, status=status)
        with sqlite3.connect(self.path) as db:
            # T3 upserts by turn_item_id, so a completion keeps the first rowid.
            db.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?) "
                "ON CONFLICT(turn_item_id) DO UPDATE SET status=excluded.status, payload_json=excluded.payload_json",
                (item_id or f"item-{self.count}", thread, "dynamic_tool", status, json.dumps(item)))

    def filler(self, count):
        with sqlite3.connect(self.path) as db:
            db.executemany("INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?)",
                           [(f"fill-{self.count}-{n}", "local-a", "reasoning", "completed", "{}")
                            for n in range(count)])
        self.count += 1


@pytest.fixture
def env(tmp_path):
    def build(**overrides):
        token = tmp_path / "wake-token"
        token.write_text("example-wake-token\n")
        token.chmod(0o600)
        t3_token = tmp_path / "t3-token"
        t3_token.write_text("example-t3-token\n")
        t3_token.chmod(0o600)
        database = Database(tmp_path / "statev2.sqlite") if not (tmp_path / "statev2.sqlite").exists() else None
        values = {
            "mcp_url": "https://illo.example/mcp", "token_file": token, "t3_token_file": t3_token,
            "state_file": tmp_path / "state.json", "board_wakes": True, "data_path": tmp_path / "statev2.sqlite",
            "wake_agents": {"desk": {"token_file": str(token)}}, **overrides,
        }
        config = Config(**values)
        t3 = FakeT3()
        illo = FakeIllo()
        wakes = BoardWakes(config, t3, {"desk": illo}, clock=lambda: 1_000_000.0)
        return wakes, t3, illo, database

    return build


def test_warm_wake_sends_one_opaque_queued_turn_then_acks(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    illo.wakes = [wake(5, 41)]
    assert wakes.run_once()
    [(request, (thread, message))] = t3.requests.items()
    assert thread == "local-a" and request == key(wakes, [5])
    assert "board thread 41" in message and 'named "illo"' in message and "agent desk" in message
    assert illo.acked == [[5]]
    saved = json.loads(wakes.path.read_text())
    assert saved["outbox"] == {} and "5" in saved["done"]["desk"]


def test_a_crash_after_the_send_replays_the_same_group(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    db.post("local-a", 42)
    illo.wakes = [wake(5, 41), wake(6, 42)]
    illo.fail_ack = True
    assert not wakes.run_once()
    # A new process reads the state file. A third wake joins the retry.
    illo.fail_ack = False
    db.post("local-a", 43)
    illo.wakes.append(wake(7, 43))
    again = BoardWakes(wakes.config, t3, {"desk": illo}, clock=lambda: 1_000_100.0)
    assert again.run_once()
    assert sorted(t3.requests) == sorted([key(wakes, [5, 6]), key(wakes, [7])])
    assert sorted(sum(illo.acked, [])) == [5, 6, 7]


def test_a_failed_send_is_not_acknowledged_and_is_replayed(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    illo.wakes = [wake(5, 41)]
    t3.fail_send = True
    assert not wakes.run_once()
    assert illo.acked == [] and t3.turns == []
    t3.fail_send = False
    assert wakes.run_once()
    assert len(t3.turns) == 1 and illo.acked == [[5]]


def test_wakes_for_one_local_thread_share_one_turn(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    db.post("local-a", 42)
    illo.wakes = [wake(6, 42), wake(5, 41)]
    assert wakes.run_once()
    [(request, (_, message))] = t3.requests.items()
    assert request == key(wakes, [5, 6]) and "41, 42" in message


def test_the_latest_local_poster_owns_the_board_thread(env):
    wakes, t3, illo, db = env()
    db.post("local-b", 41, "2026-01-02T00:00:00Z")
    db.post("local-a", 41, "2026-01-01T00:00:00Z")  # Older, but read later.
    illo.wakes = [wake(5, 41)]
    assert wakes.run_once()
    assert t3.turns[0][0] == "local-b"


def test_a_late_completion_far_behind_the_head_still_binds(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41, status="running", item_id="slow")
    wakes.run_once()
    db.filler(10_000)
    db.post("local-a", 41, "2026-01-01T00:00:05Z", status="completed", item_id="slow")
    illo.wakes = [wake(5, 41)]
    assert wakes.run_once()
    assert t3.turns[0][0] == "local-a"


def test_history_binds_old_posts_and_holds_unknown_wakes_until_it_ends(env, monkeypatch):
    monkeypatch.setattr(wakes_module, "HISTORY_BATCH", 5_000)
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    db.filler(12_000)
    illo.wakes = [wake(5, 41), wake(6, 99)]
    wakes.run_once()
    # The old post is beyond the first history batch. Neither wake is dropped yet.
    assert illo.acked == [] and t3.turns == []
    wakes.run_once()
    wakes.run_once()
    assert t3.turns[0][0] == "local-a"
    assert sorted(sum(illo.acked, [])) == [5, 6]  # 99 has no thread: skip drops it after history.


def test_the_project_map_limits_bindings(env):
    wakes, t3, illo, db = env(projects={"p": "acme/app"})
    t3.open.add("local-c")  # Only the project filter in the scan can keep it out.
    db.post("local-c", 41)
    illo.wakes = [wake(5, 41)]
    assert wakes.run_once()
    assert t3.turns == [] and illo.acked == [[5]]


@pytest.mark.parametrize("gone", ["archived", "unbound"])
def test_cold_wake_is_skipped_and_acknowledged_by_default(env, gone):
    wakes, t3, illo, db = env()
    if gone == "archived":
        db.post("local-a", 41)
        t3.open.discard("local-a")
    illo.wakes = [wake(5, 41)]
    assert wakes.run_once()
    assert t3.turns == [] and t3.launches == {} and illo.acked == [[5]]


def test_cold_wake_goes_to_the_inbox_thread_or_waits(env):
    wakes, t3, illo, _ = env(cold_policy="inbox_thread", cold_inbox_thread_id="inbox")
    illo.wakes = [wake(5, 41)]
    assert wakes.run_once()
    assert t3.turns[0][0] == "inbox" and illo.acked == [[5]]
    t3.open.discard("inbox")
    illo.wakes = [wake(6, 43)]
    assert wakes.run_once()
    assert len(t3.turns) == 1 and illo.acked == [[5]]


def test_cold_spawn_launches_once_binds_as_fallback_and_respects_the_cap(env):
    wakes, t3, illo, db = env(cold_policy="spawn", cold_spawn_project_id="p", cold_spawn_max=1, projects={"p": "acme/app"})
    illo.wakes = [wake(5, 41)]
    assert wakes.run_once()
    [(request, (thread, project, message))] = t3.launches.items()
    assert thread == "spawned-1" and project == "p" and "41" in message and illo.acked == [[5]]
    # The spawned thread receives later wakes for the board thread.
    illo.wakes = [wake(6, 41)]
    assert wakes.run_once()
    assert t3.turns[-1][0] == "spawned-1"
    # The cap counts open spawned threads: a second cold board thread waits.
    illo.wakes = [wake(7, 99)]
    assert wakes.run_once()
    assert len(t3.launches) == 1 and [7] not in illo.acked
    # A verified post outranks the spawned fallback.
    db.post("local-b", 41, "2025-01-01T00:00:00Z")
    illo.wakes = [wake(8, 41)]
    assert wakes.run_once()
    assert t3.turns[-1][0] == "local-b"


def test_a_lost_launch_reply_keeps_the_slot_and_reuses_the_request(env):
    wakes, t3, illo, _ = env(cold_policy="spawn", cold_spawn_project_id="p", cold_spawn_max=1, projects={"p": "acme/app"})
    illo.wakes = [wake(5, 41), wake(6, 42)]
    t3.lose_launch_reply = True
    assert not wakes.run_once()
    assert len(t3.launches) == 1 and illo.acked == []
    t3.lose_launch_reply = False
    assert wakes.run_once()
    # T3 returns the same thread for the same request key. Board thread 42 waits for a slot.
    assert len(t3.launches) == 1 and illo.acked == [[5]]


def test_a_failed_ack_after_a_spawn_sends_no_second_turn(env):
    wakes, t3, illo, _ = env(cold_policy="spawn", cold_spawn_project_id="p", projects={"p": "acme/app"})
    illo.wakes = [wake(5, 41)]
    illo.fail_ack = True
    assert not wakes.run_once()
    illo.fail_ack = False
    assert wakes.run_once()
    assert len(t3.launches) == 1 and t3.turns == [] and illo.acked == [[5]]


def test_a_wake_for_another_agent_is_never_routed_or_acked(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    illo.wakes = [wake(5, 41, target="agent:build")]
    assert not wakes.run_once()
    assert t3.turns == [] and illo.acked == []


def test_another_workspace_binds_only_posts_made_after_the_change(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    illo.wakes = [wake(5, 41)]
    assert wakes.run_once()
    config = Config(**{**wakes.config.__dict__, "mcp_url": "https://other.example/mcp",
                       "wake_agents": wakes.config.wake_agents})
    other = BoardWakes(config, t3, {"desk": illo}, clock=lambda: 1_000_000.0)
    assert other.workspace != wakes.workspace and other.state["done"] == {}
    # The old receipt for board thread 41 belongs to the other workspace and never binds here.
    illo.wakes = [wake(5, 41)]
    assert other.run_once()
    assert len(t3.turns) == 1 and illo.acked[-1] == [5]
    db.post("local-b", 41, "2026-02-01T00:00:00Z")
    illo.wakes = [wake(6, 41)]
    assert other.run_once()
    assert t3.turns[-1][0] == "local-b"


def test_a_routing_change_keeps_the_delivery_journal(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    illo.wakes = [wake(5, 41)]
    illo.fail_ack = True
    assert not wakes.run_once()
    config = Config(**{**wakes.config.__dict__, "projects": {"p": "acme/app"},
                       "wake_agents": wakes.config.wake_agents})
    again = BoardWakes(config, t3, {"desk": illo}, clock=lambda: 1_000_100.0)
    assert len(again.state["outbox"]) == 1
    illo.fail_ack = False
    assert again.run_once()
    assert len(t3.turns) == 1 and illo.acked == [[5]]


def test_a_crash_between_acceptance_and_the_state_write_reuses_the_request(env, monkeypatch):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    illo.wakes = [wake(5, 41)]
    real = wakes_module.atomic_json
    writes = []

    def flaky(path, value):
        writes.append(json.loads(json.dumps(value)))
        if any(e.get("sent") for e in value.get("outbox", {}).values()):
            raise OSError("The disk is full.")
        real(path, value)

    monkeypatch.setattr(wakes_module, "atomic_json", flaky)
    assert not wakes.run_once()
    monkeypatch.setattr(wakes_module, "atomic_json", real)
    again = BoardWakes(wakes.config, t3, {"desk": illo}, clock=lambda: 1_000_100.0)
    assert again.run_once()
    # T3 saw the same request twice and kept one turn.
    assert len(t3.turns) == 1 and illo.acked == [[5]]


def test_acks_go_out_in_chunks_of_fifty(env):
    wakes, t3, illo, db = env()
    for n in range(60):
        db.post("local-a", 100 + n)
    illo.wakes = [wake(1000 + n, 100 + n) for n in range(60)]
    for _ in range(3):
        wakes.run_once()
    assert all(len(chunk) <= 50 for chunk in illo.acked)
    assert sorted(sum(illo.acked, [])) == [1000 + n for n in range(60)]


def test_request_keys_stay_short_for_large_groups(env):
    wakes, t3, illo, db = env()
    for n in range(20):
        db.post("local-a", 100 + n)
    illo.wakes = [wake(999_999_999_000 + n, 100 + n) for n in range(20)]
    assert wakes.run_once()
    assert all(len(request) <= 64 for request in t3.requests)


def test_a_turn_for_a_closed_thread_does_not_block_new_wakes(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    db.post("local-b", 42)
    illo.wakes = [wake(5, 41)]
    t3.fail_send = True
    assert not wakes.run_once()
    t3.fail_send = False
    t3.open.discard("local-a")  # Closed before T3 accepted the turn.
    illo.wakes = [wake(5, 41), wake(6, 42)]
    wakes.run_once()
    assert t3.turns[-1][0] == "local-b" and 6 in sum(illo.acked, [])
    assert not any(e["thread"] == "local-a" for e in wakes.state["outbox"].values())


def test_a_shrunken_table_rebuilds_the_bindings(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    db.filler(10)
    wakes.run_once()
    with sqlite3.connect(db.path) as conn:
        conn.execute("DELETE FROM orchestration_v2_projection_turn_items")
    db.post("local-b", 41)
    illo.wakes = [wake(5, 41)]
    wakes.run_once()  # Rebuild starts the history read again.
    wakes.run_once()
    assert t3.turns[-1][0] == "local-b"


def test_unfinished_calls_of_deleted_threads_are_dropped(env):
    wakes, t3, illo, db = env()
    db.post("local-a", 41, status="running", item_id="slow")
    wakes.run_once()
    assert wakes.state["scan"]["unfinished"] == ["slow"]
    with sqlite3.connect(db.path) as conn:
        conn.execute("UPDATE orchestration_v2_projection_threads SET deleted_at='x' WHERE thread_id='local-a'")
    wakes.run_once()
    assert wakes.state["scan"]["unfinished"] == []


def test_one_failing_agent_does_not_back_off_another(env, tmp_path):
    token = tmp_path / "wake-build"
    token.write_text("example\n")
    token.chmod(0o600)
    wakes, t3, illo, db = env(wake_agents={
        "desk": {"token_file": str(tmp_path / "wake-token")},
        "build": {"token_file": str(token), "mcp_server": "illo-build"},
    })
    broken = FakeIllo("build")
    broken.fail_pull = True
    wakes.clients["build"] = broken
    wakes.run_due()
    assert wakes.failures == {"desk": 0, "build": 1}
    assert wakes.next_at["desk"] == 1_000_000.0 + 5
    assert wakes.next_at["build"] > wakes.next_at["desk"]


def test_backoff_grows_with_jitter_and_stays_under_the_cap():
    assert backoff(5, 0) == 5
    for failures, base in ((1, 10), (3, 40)):
        delays = {backoff(5, failures) for _ in range(50)}
        assert all(base * 0.75 <= d <= base * 1.25 for d in delays) and len(delays) > 1
    assert max(backoff(5, n) for n in (30, 1024, 10**6)) <= BACKOFF_MAX_S


def test_wakes_run_on_their_own_thread_while_the_lane_scan_is_slow(env, monkeypatch):
    import threading

    wakes = env()[0]
    ticked = threading.Event()
    monkeypatch.setattr(wakes, "run_due", lambda: (ticked.set(), 5)[1])

    class Collector:
        def __init__(self):
            self.wakes = wakes

        def poll(self):
            # A slow lane scan: the wake thread still runs while this waits.
            assert ticked.wait(2)
            raise SystemExit(0)

    stop = threading.Event()

    def sleep(seconds):
        if stop.is_set():
            threading.Event().wait()  # Parks the daemon wake thread, idle, after the test.
        stop.wait(0.01)

    monkeypatch.setattr(module, "_code_changed", lambda _: False)
    try:
        with pytest.raises(SystemExit):
            run(Collector(), wakes.config, "x", once=False, sleep=sleep)
    finally:
        stop.set()


def test_once_runs_the_lane_scan_and_one_wake_round(env, monkeypatch):
    wakes, t3, illo, db = env()
    db.post("local-a", 41)
    illo.wakes = [wake(5, 41)]
    calls = []

    class Collector:
        def __init__(self):
            self.wakes = wakes

        def poll(self):
            calls.append("lane")

    assert run(Collector(), wakes.config, "x", once=True) == 0
    assert calls == ["lane"] and illo.acked == [[5]]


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
    assert board_post_receipt(receipt(3), {"illo"})[:2] == ("illo", 3)
    assert board_post_receipt(receipt(3, status="failed"), {"illo"}) is None
    assert board_post_receipt(receipt(3, server="other"), {"illo"}) is None
    item = receipt(3)
    item["toolName"] = "mcp__illo__board_read"
    assert board_post_receipt(item, {"illo"}) is None
    item["toolName"] = "illo.board_post"
    assert board_post_receipt(item, {"illo"})[:2] == ("illo", 3)


@pytest.mark.parametrize(("overrides", "message"), [
    ({"wake_agents": {}}, "at least one wake agent"),
    ({"cold_policy": "inbox_thread"}, "cold_inbox_thread_id"),
    ({"cold_policy": "spawn"}, "cold_spawn_project_id"),
    ({"cold_policy": "spawn", "cold_spawn_project_id": "x", "projects": {"p": "a/b"}}, "project map"),
    ({"cold_policy": "spawn", "cold_spawn_project_id": "x"}, "project map"),
    ({"cold_policy": "always"}, "skip, inbox_thread, or spawn"),
    ({"t3_token_file": None}, "ILLO_T3_TOKEN_FILE"),
    ({"data_path": None}, "data_path"),
    ({"wake_agents": {"a": {"token_file": "x"}, "b": {"token_file": "y"}}}, "own mcp_server"),
    ({"wake_agents": {"a": {"token_file": "x", "url": "y"}}}, "token_file and mcp_server only"),
])
def test_config_validation(env, overrides, message):
    with pytest.raises(CollectorError, match=message):
        env(**overrides)


def test_board_wakes_are_off_by_default(tmp_path):
    config = Config(mcp_url="https://illo.example/mcp", token_file=tmp_path / "t")
    assert config.board_wakes is False and config.cold_policy == "skip" and config.wake_poll_seconds == 5
    assert WakeAgent.parse("desk", "~/w").token_file.name == "w"
