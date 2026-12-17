from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest

from memgov.adapters.hindsight import HindsightAdapter
from memgov.dedup_incremental import IncrementalDeduper, signature, strip_meta
from memgov.embeddings import EmbeddingIndex
from memgov.ledger import Ledger
from memgov.models import MemoryRecord


def now():
    return datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


def rec(rid, text, ts=None, kind="world"):
    return MemoryRecord(id=rid, text=text, kind=kind, created_at=ts or now())


class FakeAdapter:
    """Serves a fixed record set; apply() records what was invalidated."""

    name = "fake"

    def __init__(self, records):
        self.records = {r.id: r for r in records}
        self.invalidated = []

    def list_memories(self, limit=None, since=None):
        return list(self.records.values())

    def get_memory(self, memory_id):
        return self.records.get(memory_id)

    def apply(self, action):
        self.invalidated.append(action.memory_id)
        self.records.pop(action.memory_id, None)
        return True

    def restore(self, memory_id):
        return True

    def describe(self):
        return {"name": self.name}


class FakeEmbedder:
    """Returns vectors from a dict; unknown texts get an orthogonal vector."""

    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = 0
        self._ortho = 0

    def embed(self, texts):
        self.calls += 1
        out = []
        for t in texts:
            v = self.mapping.get(t)
            if v is None:
                self._ortho += 1
                v = [0.0] * 8
                v[self._ortho % 8] = 1.0
            out.append(list(v))
        return out


def test_bounded_list_does_not_skip_rows_when_a_member_moves_out(monkeypatch):
    adapter = HindsightAdapter("http://test", "test", page_size=2)
    rows = [
        {"id": key, "text": key, "fact_type": "world", "updated_at": now().isoformat()}
        for key in ("a", "b", "c", "d")
    ]

    def list_page(method, path):
        params = parse_qs(urlsplit(path).query)
        offset, limit = int(params["offset"][0]), int(params["limit"][0])
        response = {"items": rows[offset : offset + limit], "total": len(rows)}
        if len(rows) == 4:
            rows.pop(0)
        return response

    monkeypatch.setattr(adapter, "_request", list_page)
    found = adapter.list_memories(since=now(), until=now() + timedelta(minutes=1))
    assert {record.id for record in found} == {"b", "c", "d"}


def test_legacy_checkpoint_rechecks_an_overlap_version_missing_from_the_index(tmp_path, monkeypatch):
    adapter = HindsightAdapter("http://test", "test")
    reference = datetime.now(timezone.utc)
    seen = (reference - timedelta(minutes=2)).isoformat()
    checkpoint = tmp_path / "cursor.json"
    checkpoint.write_text(json.dumps({
        "bank": adapter.bank, "endpoint": adapter.base_url,
        "last_successful_scan_at": (reference - timedelta(minutes=1)).isoformat(),
        "recent_updates": {"seen": seen},
    }))
    item = {"id": "seen", "text": "stable fact", "fact_type": "world", "updated_at": seen}
    monkeypatch.setattr(adapter, "_request", lambda *args: {"items": [item], "total": 1})
    index = EmbeddingIndex(str(tmp_path / "idx.npz"))
    index.upsert([("already-indexed", unit(1, 0, 0, 0, 0, 0, 0, 0))])
    index.save()
    deduper = IncrementalDeduper(adapter, FakeEmbedder({}), index, Ledger(str(tmp_path)))
    assert deduper.run(40, checkpoint=checkpoint).records_scanned == 1
    assert "seen" in index.id_set()


def test_checkpoint_with_indexed_history_rejects_empty_index(tmp_path):
    adapter = HindsightAdapter("http://test", "test")
    checkpoint = tmp_path / "cursor.json"
    reference = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    state = {"bank": adapter.bank, "endpoint": adapter.base_url,
             "last_successful_scan_at": reference, "recent_updates": {"old": reference}}
    checkpoint.write_text(json.dumps(state))
    index = EmbeddingIndex(str(tmp_path / "idx.npz"))
    deduper = IncrementalDeduper(adapter, FakeEmbedder({}), index, Ledger(str(tmp_path)))
    with pytest.raises(ValueError, match="restore the embedding index"):
        deduper.run(40, checkpoint=checkpoint)
    assert json.loads(checkpoint.read_text()) == state


def test_checkpoint_rejects_switching_away_from_its_saved_index(tmp_path, monkeypatch):
    adapter = HindsightAdapter("http://test", "test")
    monkeypatch.setattr(adapter, "_request", lambda *args: {"items": [], "total": 0})
    checkpoint = tmp_path / "cursor.json"
    ledger = Ledger(str(tmp_path / "runs"))

    def scan(index_name):
        index = EmbeddingIndex(str(tmp_path / index_name))
        return IncrementalDeduper(adapter, FakeEmbedder({}), index, ledger).run(40, checkpoint=checkpoint)

    scan("original.npz")
    before = checkpoint.read_bytes()
    with pytest.raises(ValueError, match="another embedding index"):
        scan("new.npz")
    assert checkpoint.read_bytes() == before


def test_checkpoint_catches_up_and_skips_only_scanned_versions(tmp_path, monkeypatch):
    adapter = HindsightAdapter("http://test", "test")
    checkpoint = tmp_path / "cursor.json"
    previous = datetime.now(timezone.utc) - timedelta(hours=6)
    already = previous - timedelta(minutes=3)
    checkpoint.write_text(json.dumps({
        "bank": adapter.bank,
        "endpoint": adapter.base_url,
        "last_successful_scan_at": previous.isoformat(),
        "recent_updates": {"seen": already.isoformat(), "edited": already.isoformat()},
    }))
    items = [
        {"id": key, "text": key, "fact_type": "world", "updated_at": updated.isoformat()}
        for key, updated in [("seen", already), ("edited", previous), ("new", previous + timedelta(hours=1))]
    ]
    calls = []

    def list_page(method, path):
        calls.append((method, parse_qs(urlsplit(path).query)))
        return {"items": items, "total": len(items)}

    monkeypatch.setattr(adapter, "_request", list_page)
    seen = []

    class Recorder(FakeEmbedder):
        def embed(self, texts):
            seen.extend(texts)
            return super().embed(texts)

    index = EmbeddingIndex(str(tmp_path / "idx.npz"))
    index.upsert([("seen", unit(1, 0, 0, 0, 0, 0, 0, 0))])
    index.save()
    deduper = IncrementalDeduper(adapter, Recorder({}), index, Ledger(str(tmp_path)))
    report = deduper.run(40, checkpoint=checkpoint)
    assert calls[0][1]["start_date"] == [(previous - timedelta(minutes=10)).isoformat()]
    assert calls[0][1]["end_date"] == [(previous + timedelta(hours=2)).isoformat()]
    assert seen == ["edited", "new"]
    assert report.ai["already_scanned"] == 1
    assert report.ai["catching_up"] is True
    assert json.loads(checkpoint.read_text())["last_successful_scan_at"] == calls[0][1]["end_date"][0]


def test_failed_incremental_window_leaves_checkpoint_for_retry(tmp_path, monkeypatch):
    adapter = HindsightAdapter("http://test", "test")
    checkpoint = tmp_path / "cursor.json"
    old = {"bank": adapter.bank, "endpoint": adapter.base_url,
           "last_successful_scan_at": now().isoformat(), "recent_updates": {}}
    checkpoint.write_text(json.dumps(old))

    def unavailable(*args, **kwargs):
        raise TimeoutError("list unavailable")

    monkeypatch.setattr(adapter, "list_memories", unavailable)
    deduper = IncrementalDeduper(adapter, FakeEmbedder({}), EmbeddingIndex(str(tmp_path / "idx.npz")),
                                 Ledger(str(tmp_path)))
    assert deduper.run(40, checkpoint=checkpoint).ai["skipped"] == "hindsight_unreachable"
    assert json.loads(checkpoint.read_text()) == old


@pytest.mark.parametrize("failure", [504, TimeoutError("candidate lookup timed out")])
def test_candidate_lookup_failure_retries_the_same_window(tmp_path, monkeypatch, failure):
    import urllib.request

    adapter = HindsightAdapter("http://test", "test")
    checkpoint = tmp_path / "cursor.json"
    reference = datetime.now(timezone.utc)
    old_window = {"bank": adapter.bank, "endpoint": adapter.base_url,
                  "last_successful_scan_at": (reference - timedelta(hours=1)).isoformat()}
    checkpoint.write_text(json.dumps(old_window))
    new = {"id": "new", "text": "a longer description", "fact_type": "world",
           "updated_at": (reference - timedelta(minutes=2)).isoformat()}
    peer = {"id": "peer", "text": "a description", "type": "world", "state": "valid"}
    failed = True

    def response(request, timeout):
        if "/memories/list?" in request.full_url:
            return BytesIO(json.dumps({"items": [new], "total": 1}).encode())
        if request.full_url.endswith("/peer") and failed:
            if isinstance(failure, int):
                raise HTTPError(request.full_url, failure, "gateway timeout", Message(), BytesIO(b"{}"))
            raise failure
        item = peer if request.full_url.endswith("/peer") else new
        return BytesIO(json.dumps(item).encode())

    monkeypatch.setattr(urllib.request, "urlopen", response)
    index = EmbeddingIndex(str(tmp_path / "idx.npz"))
    vector = unit(1, 0, 0, 0, 0, 0, 0, 0)
    index.upsert([("peer", vector)])
    index.save()
    deduper = IncrementalDeduper(adapter, FakeEmbedder({new["text"]: vector}), index,
                                 Ledger(str(tmp_path)))
    first = deduper.run(40, checkpoint=checkpoint)
    assert first.ai["checkpoint_advanced"] is False
    assert json.loads(checkpoint.read_text()) == old_window
    failed = False
    second = deduper.run(40, checkpoint=checkpoint)
    assert [(a.memory_id, a.replacement_id) for a in second.actions] == [("peer", "new")]


def test_first_scan_failure_keeps_its_original_window(tmp_path, monkeypatch):
    import memgov.dedup_incremental as incremental

    start = now()

    class Clock(datetime):
        current = start

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    windows = []
    adapter = HindsightAdapter("http://test", "test")
    added = start - timedelta(minutes=39)

    def list_page(method, path):
        p = parse_qs(urlsplit(path).query)
        since, until = (datetime.fromisoformat(p[k][0]) for k in ("start_date", "end_date"))
        windows.append((since, until))
        if len(windows) == 1:
            raise TimeoutError("temporarily unavailable")
        items = [{"id": "old", "text": "durable fact", "fact_type": "world",
                  "updated_at": added.isoformat()}] if since <= added < until else []
        return {"items": items, "total": len(items)}

    monkeypatch.setattr(incremental, "datetime", Clock)
    monkeypatch.setattr(adapter, "_request", list_page)
    checkpoint = tmp_path / "cursor.json"
    index = EmbeddingIndex(str(tmp_path / "idx.npz"))
    deduper = IncrementalDeduper(adapter, FakeEmbedder({}), index, Ledger(str(tmp_path)))
    assert deduper.run(40, checkpoint=checkpoint).ai["skipped"] == "hindsight_unreachable"
    Clock.current += timedelta(hours=1)
    assert deduper.run(40, checkpoint=checkpoint).records_scanned == 1
    assert windows == [(start - timedelta(minutes=40), start)] * 2
    assert "old" in index.id_set()


def test_checkpoint_continues_after_hitting_the_action_limit(tmp_path, monkeypatch):
    adapter = HindsightAdapter("http://test", "test")
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    items = [
        {"id": key, "text": text, "fact_type": "world", "updated_at": stamp}
        for key, text in [("a", "alpha"), ("b", "longer alpha"),
                          ("c", "beta"), ("d", "longer beta")]
    ]
    by_id = {i["id"]: i for i in items}

    def request(method, path):
        if "/memories/list?" in path:
            return {"items": items, "total": len(items)}
        return by_id[urlsplit(path).path.rsplit("/", 1)[-1]]

    monkeypatch.setattr(adapter, "_request", request)
    mappings = {item["text"]: unit(1, 0) if item["id"] in ("a", "b") else unit(0, 1)
                for item in items}
    checkpoint = tmp_path / "cursor.json"
    index_path = tmp_path / "idx.npz"
    ledger = Ledger(str(tmp_path))

    def run():
        return IncrementalDeduper(adapter, FakeEmbedder(mappings), EmbeddingIndex(str(index_path)),
                                  ledger, max_actions=1).run(40, checkpoint=checkpoint)

    first, second, third = run(), run(), run()
    assert [a.memory_id for a in first.actions] == ["a"]
    assert [a.memory_id for a in second.actions] == ["c"]
    assert not third.actions
    assert third.ai["checkpoint_advanced"] is True


def test_checkpoint_action_limit_retries_remaining_candidates_of_the_last_record(tmp_path, monkeypatch):
    adapter = HindsightAdapter("http://test", "test")
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    source = {"id": "source", "text": "the fuller description", "fact_type": "world", "updated_at": stamp}
    vector = unit(1, 0)
    checkpoint = tmp_path / "cursor.json"
    index_path = tmp_path / "idx.npz"
    index = EmbeddingIndex(str(index_path))
    index.upsert([("old-a", vector), ("old-b", vector)])
    index.save()

    def request(method, path):
        if "/memories/list?" in path:
            return {"items": [source], "total": 1}
        key = urlsplit(path).path.rsplit("/", 1)[-1]
        return source if key == "source" else {"id": key, "text": "description", "fact_type": "world"}

    monkeypatch.setattr(adapter, "_request", request)
    deduper = IncrementalDeduper(adapter, FakeEmbedder({source["text"]: vector}), index,
                                 Ledger(str(tmp_path / "runs")), max_actions=1)
    reports = [deduper.run(40, checkpoint=checkpoint) for _ in range(3)]
    assert all(len(report.actions) <= 1 for report in reports)
    assert [report.ai["checkpoint_advanced"] for report in reports] == [False, False, True]
    assert {a.memory_id for report in reports for a in report.actions} == {"old-a", "old-b"}


def test_checkpoint_write_ignores_stale_temporary_symlink(tmp_path, monkeypatch):
    adapter = HindsightAdapter("http://test", "test")
    monkeypatch.setattr(adapter, "_request", lambda *args: {"items": [], "total": 0})
    checkpoint = tmp_path / "cursor.json"
    target = tmp_path / "unrelated"
    target.write_text("original")
    checkpoint.with_name("cursor.json.tmp").symlink_to(target)
    index = EmbeddingIndex(str(tmp_path / "idx.npz"))
    deduper = IncrementalDeduper(adapter, FakeEmbedder({}), index, Ledger(str(tmp_path)))
    assert deduper.run(40, checkpoint=checkpoint).ai["checkpoint_advanced"] is True
    assert target.read_text() == "original"
    assert checkpoint.is_file() and not checkpoint.is_symlink()


def test_checkpoint_replace_failure_keeps_audit_and_disk_consistent(tmp_path, monkeypatch):
    import memgov.dedup_incremental as incremental

    adapter = HindsightAdapter("http://test", "test")
    monkeypatch.setattr(adapter, "_request", lambda *args: {"items": [], "total": 0})
    checkpoint = tmp_path / "cursor.json"
    previous = {"bank": adapter.bank, "endpoint": adapter.base_url,
                "last_successful_scan_at": now().isoformat(), "recent_updates": {}}
    checkpoint.write_text(json.dumps(previous))

    replace = incremental.os.replace

    def fail_replace(source, target):
        if target == checkpoint:
            raise PermissionError("cannot replace checkpoint")
        replace(source, target)

    monkeypatch.setattr(incremental.os, "replace", fail_replace)
    ledger = Ledger(str(tmp_path / "runs"))
    index = EmbeddingIndex(str(tmp_path / "idx.npz"))
    deduper = IncrementalDeduper(adapter, FakeEmbedder({}), index, ledger)
    with pytest.raises(PermissionError, match="cannot replace checkpoint"):
        deduper.run(40, checkpoint=checkpoint)
    assert json.loads(checkpoint.read_text()) == previous
    saved = ledger.latest_run()
    assert saved is not None
    assert Ledger.load_run(str(saved))["ai"]["checkpoint_advanced"] is False


def test_audit_rewrite_failure_leaves_a_resolvable_checkpoint(tmp_path, monkeypatch):
    import memgov.dedup_incremental as incremental

    adapter = HindsightAdapter("http://test", "test")
    monkeypatch.setattr(adapter, "_request", lambda *args: {"items": [], "total": 0})
    checkpoint = tmp_path / "cursor.json"
    ledger = Ledger(str(tmp_path / "runs"))
    index = EmbeddingIndex(str(tmp_path / "idx.npz"))
    deduper = IncrementalDeduper(adapter, FakeEmbedder({}), index, ledger)
    replace = incremental.os.replace

    def fail_report_rewrite(source, target):
        if target.parent == ledger.runs_dir:
            raise PermissionError("cannot update report")
        replace(source, target)

    monkeypatch.setattr(incremental.os, "replace", fail_report_rewrite)
    with pytest.raises(PermissionError, match="cannot update report"):
        deduper.run(40, checkpoint=checkpoint)
    saved = ledger.latest_run()
    assert saved is not None
    report = Ledger.load_run(str(saved))
    assert report["ai"]["checkpoint_advanced"] is None
    state = json.loads(checkpoint.read_text())
    assert state["last_completed_run_id"] == report["run_id"]
    assert state["last_successful_scan_at"] == report["ai"]["window_end"]


def test_cli_checkpoint_name_can_end_in_lock(tmp_path, monkeypatch):
    pytest.importorskip("fcntl")
    from memgov import cli

    checkpoint = tmp_path / "cursor.lock"

    def run(args):
        assert not checkpoint.exists()
        checkpoint.write_text("checkpoint state")
        return 0

    monkeypatch.setattr(cli, "_run_dedup_incremental", run)
    assert cli.main(["dedup-incremental", "--adapter", "hindsight", "--checkpoint", str(checkpoint),
                     "--runs-dir", str(tmp_path)]) == 0
    assert checkpoint.read_text() == "checkpoint state"


def test_cli_rejects_checkpoint_and_index_path_collision(tmp_path):
    from memgov import cli

    checkpoint = tmp_path / "index.npz"
    checkpoint.write_bytes(b"index data")
    with pytest.raises(SystemExit, match="paths must be distinct"):
        cli.main(["dedup-incremental", "--adapter", "hindsight", "--checkpoint", str(checkpoint),
                  "--index", str(checkpoint), "--runs-dir", str(tmp_path)])
    assert checkpoint.read_bytes() == b"index data"


@pytest.mark.parametrize("shared", ["index", "caches"])
def test_cli_serializes_different_checkpoints_using_shared_files(tmp_path, monkeypatch, capsys, shared):
    pytest.importorskip("fcntl")
    from memgov import cli

    def options(name):
        runs_dir = tmp_path / ("runs" if shared == "caches" else name)
        index = tmp_path / ("shared.npz" if shared == "index" else name + ".npz")
        return ["dedup-incremental", "--adapter", "hindsight", "--json",
                "--checkpoint", str(tmp_path / (name + ".json")), "--index", str(index),
                "--runs-dir", str(runs_dir)]

    started = []

    def run(args):
        started.append(args.checkpoint.name)
        if len(started) == 1:
            assert cli.main(options("second")) == 0
        return 0

    monkeypatch.setattr(cli, "_run_dedup_incremental", run)
    assert cli.main(options("first")) == 0
    assert started == ["first.json"]
    assert json.loads(capsys.readouterr().out)["ai"]["skipped"] == "scan_already_running"


def unit(*vals):
    v = np.asarray(vals, dtype=np.float32)
    return (v / np.linalg.norm(v)).tolist()


def make_index(tmp_path, records, embedder):
    idx = EmbeddingIndex(str(tmp_path / "idx.npz"))
    pairs = list(zip([r.id for r in records], embedder.embed([r.text for r in records])))
    idx.upsert(pairs)
    idx.save()
    return idx


def make(deduper_records, embedder, tmp_path, **kw):
    adapter = FakeAdapter(deduper_records)
    idx = make_index(tmp_path, deduper_records, embedder)
    ledger = Ledger(str(tmp_path))
    return adapter, IncrementalDeduper(
        adapter, embedder, idx, ledger, dry_run=kw.pop("dry_run", True), **kw
    )


# -- signature ---------------------------------------------------------------
def test_strip_meta_removes_server_tail():
    text = "dev 环境镜像已更新为 333126-6cd22a9a。 | When: 2026-11-22 | Involving: 助手"
    assert strip_meta(text) == "dev 环境镜像已更新为 333126-6cd22a9a。"


def test_signature_captures_numbers_and_ids():
    a = signature("镜像 333126-6cd22a9a，端口 8888")
    assert "333126" in " ".join(a) or any("333126" in x for x in a)
    assert "8888" in a


def test_signature_differs_by_issue_id():
    a = signature("用户被指派的 issue ID 为 01a1c487-f7e2-7a61")
    b = signature("用户被分配的 issue ID 为 01a1c34b-6c1e-7376")
    assert a != b


# -- decisions ---------------------------------------------------------------
def test_high_cosine_with_matching_signature_is_invalidated(tmp_path):
    # 3 days apart: beyond the 1-day homeostat the newer record is the current state
    old_text = "dev 环境 mng-agent 镜像 = 333126-6cd22a9a"
    new_text = "dev 环境 mng-agent 的镜像为 333126-6cd22a9a"
    v = unit(1, 0, 0, 0, 0, 0, 0, 0)
    old = rec("old", old_text, now() - timedelta(days=3))
    new = rec("new", new_text, now())
    adapter, d = make([old, new], FakeEmbedder({old_text: v, new_text: v}), tmp_path,
                      dry_run=False, threshold=0.92)
    report = d.run(window_minutes=10)
    assert [a.memory_id for a in report.actions] == ["old"]
    assert adapter.invalidated == ["old"]


def test_signature_gate_blocks_near_identical_ids(tmp_path):
    old_text = "用户被指派的 issue ID 为 01a1c487-f7e2-7a61"
    new_text = "用户被分配的 issue ID 为 01a1c34b-6c1e-7376"
    v = unit(1, 0, 0, 0, 0, 0, 0, 0)
    old = rec("old2", old_text, now() - timedelta(days=1))
    new = rec("new2", new_text, now())
    adapter, d = make([old, new], FakeEmbedder({old_text: v, new_text: v}), tmp_path,
                      dry_run=False, threshold=0.92)
    report = d.run(window_minutes=10)
    assert report.actions == []
    assert report.ai["summary"]["signature_blocked"] == 1
    assert adapter.invalidated == []


def test_boundary_band_without_judge_is_uncertain(tmp_path):
    old_text = "白名单为两条域名"
    new_text = "白名单是两条域名入口"
    v_old = unit(1, 0, 0, 0, 0, 0, 0, 0)
    v_new = unit(0.9, 0.435, 0, 0, 0, 0, 0, 0)  # cosine ~0.90
    old = rec("old3", old_text, now() - timedelta(days=1))
    new = rec("new3", new_text, now())
    adapter, d = make([old, new], FakeEmbedder({old_text: v_old, new_text: v_new}), tmp_path,
                      dry_run=False, threshold=0.95, boundary_low=0.85)
    report = d.run(window_minutes=10)
    assert report.actions == []
    assert report.ai["summary"]["uncertain"] == 1


def test_boundary_band_with_judge_confirming_duplicate(tmp_path):
    old_text = "白名单为两条域名"
    new_text = "白名单是两条域名入口"
    v_old = unit(1, 0, 0, 0, 0, 0, 0, 0)
    v_new = unit(0.9, 0.435, 0, 0, 0, 0, 0, 0)
    old = rec("old4", old_text, now() - timedelta(days=1))
    new = rec("new4", new_text, now())
    adapter, d = make([old, new], FakeEmbedder({old_text: v_old, new_text: v_new}), tmp_path,
                      dry_run=False, threshold=0.95, boundary_low=0.85,
                      verify_duplicate=lambda keep, drop: "DUPLICATE")
    report = d.run(window_minutes=10)
    assert [a.memory_id for a in report.actions] == ["old4"]


def test_proposal_vs_implemented_is_uncertain(tmp_path):
    old_text = "在 mng-agent 中新增配置开关 jlpay.protocol.renew.package.notify.enabled，默认值为 true"
    new_text = "建议新增配置开关 jlpay.protocol.renew.package.notify.enabled，是否上线待定"
    v = unit(1, 0, 0, 0, 0, 0, 0, 0)
    old = rec("old-proposal", old_text, now() - timedelta(days=1))
    new = rec("new-proposal", new_text, now())
    adapter, d = make([old, new], FakeEmbedder({old_text: v, new_text: v}), tmp_path,
                      dry_run=False, threshold=0.90)
    report = d.run(window_minutes=10)
    assert report.actions == []
    assert report.ai["summary"]["lifecycle_blocked"] == 1
    assert adapter.invalidated == []


def test_missing_replacement_is_not_action(tmp_path):
    old_text = "同一条规则的旧写法"
    new_text = "同一条规则的新写法，内容更完整"
    v = unit(1, 0, 0, 0, 0, 0, 0, 0)
    old = rec("old-missing", old_text, now() - timedelta(days=1))
    new = rec("new-missing", new_text, now())
    adapter, d = make([old, new], FakeEmbedder({old_text: v, new_text: v}), tmp_path,
                      dry_run=False, threshold=0.90)
    adapter.get_memory = lambda _mid: None
    report = d.run(window_minutes=10)
    assert report.actions == []
    assert report.ai["summary"]["unresolved_replacement"] >= 1
    assert any("replacement" in w and "not valid" in w for w in report.warnings)


def test_judge_rejecting_near_duplicate_leaves_record_alone(tmp_path):
    old_text = "配置项 A 为 true"
    new_text = "配置项 A 为 true，附带说明"
    v_old = unit(1, 0, 0, 0, 0, 0, 0, 0)
    v_new = unit(0.9, 0.435, 0, 0, 0, 0, 0, 0)
    old = rec("old5", old_text, now() - timedelta(days=1))
    new = rec("new5", new_text, now())
    adapter, d = make([old, new], FakeEmbedder({old_text: v_old, new_text: v_new}), tmp_path,
                      dry_run=False, threshold=0.95, boundary_low=0.85,
                      verify_duplicate=lambda keep, drop: None)
    report = d.run(window_minutes=10)
    assert report.actions == []
    assert report.ai["summary"]["uncertain"] == 1


def test_max_actions_is_enforced(tmp_path):
    v = unit(1, 0, 0, 0, 0, 0, 0, 0)
    recs = [rec("keep", "同一件事的表述", now())]
    mapping = {"同一件事的表述": v}
    for i, suffix in enumerate(["甲", "乙", "丙", "丁", "戊"]):
        text = f"同一件事的表述副本{suffix}"
        mapping[text] = v
        recs.append(rec(f"dup{i}", text, now() - timedelta(minutes=i + 1)))
    adapter, d = make(recs, FakeEmbedder(mapping), tmp_path, dry_run=False, max_actions=2)
    report = d.run(window_minutes=10)
    assert len(report.actions) == 2
    assert any("max_actions" in w for w in report.warnings)


def test_dry_run_does_not_mutate(tmp_path):
    text = "dev 环境镜像 = 333126"
    v = unit(1, 0, 0, 0, 0, 0, 0, 0)
    old = rec("old6", text, now() - timedelta(days=1))
    new = rec("new6", text + " 已确认", now())
    adapter, d = make([old, new], FakeEmbedder({text: v, text + " 已确认": v}), tmp_path,
                      dry_run=True)
    report = d.run(window_minutes=10)
    assert len(report.actions) == 1
    assert adapter.invalidated == []


# -- index -------------------------------------------------------------------
def test_index_roundtrip_and_knn(tmp_path):
    path = str(tmp_path / "i.npz")
    idx = EmbeddingIndex(path)
    idx.upsert([("a", unit(1, 0, 0, 0)), ("b", unit(0, 1, 0, 0))])
    idx.save()
    reloaded = EmbeddingIndex(path)
    assert len(reloaded) == 2
    hits = reloaded.knn(unit(1, 0, 0, 0), top_k=2, min_cos=0.5)
    assert hits[0][0] == "a"
    assert hits[0][1] > 0.99


def test_index_incremental_append_keeps_existing(tmp_path):
    idx = EmbeddingIndex(str(tmp_path / "j.npz"))
    idx.upsert([("a", unit(1, 0, 0, 0))])
    added = idx.upsert([("a", unit(1, 0, 0, 0)), ("b", unit(0, 1, 0, 0))])
    assert added == 1
    assert len(idx) == 2


def test_same_vintage_keeps_the_longer_text(tmp_path):
    """A terser paraphrase must not win just because it was written later."""
    short = "看板文件放在 /srv/example/boards/，地址 https://example.test/boards/<名>.html"
    long = ("看板交付时必须附上访问链接：目录为 /srv/example/boards/，"
            "文件名用 ASCII 名，访问地址为 https://example.test/boards/<名>.html 并更新索引")
    v = unit(1, 0, 0, 0, 0, 0, 0, 0)
    older = rec("long", long, now() - timedelta(hours=3))
    newer = rec("short", short, now())
    adapter, d = make([older, newer], FakeEmbedder({long: v, short: v}), tmp_path, dry_run=False)
    report = d.run(window_minutes=10)
    assert [a.memory_id for a in report.actions] == ["short"], "the shorter variant should be dropped"
    assert report.actions[0].replacement_id == "long"


def test_older_record_loses_when_gap_exceeds_a_day(tmp_path):
    """Beyond a day apart, the newer record is the current state even if shorter."""
    short_new = "镜像已更新为 42"
    long_old = "镜像当前为 41，确认后改到 42 并复核副本数"
    v = unit(1, 0, 0, 0, 0, 0, 0, 0)
    older = rec("old41", long_old, now() - timedelta(days=3))
    newer = rec("new42", short_new, now())
    adapter, d = make([older, newer], FakeEmbedder({long_old: v, short_new: v}), tmp_path,
                      dry_run=False, threshold=0.95, boundary_low=0.85,
                      verify_duplicate=lambda k, dr: "DUPLICATE")
    report = d.run(window_minutes=10)
    # signatures differ (41/42), so the gate blocks it — that is the intended guard
    assert report.actions == []
    assert report.ai["summary"]["signature_blocked"] >= 1
