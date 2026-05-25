"""Tests for the Runner state machine.

The Runner wraps the worker loop and enforces ACTIVE -> COMPLETE /
NEED_HUMAN / STUCK. Algorithm-level tests on RateController exist in
test_rate_controller.py; this file covers the orchestrator on top.

Strategy: stub `process_one` (the function Runner.run() calls per entry)
so we don't need a real httpx client, server, or rate controller. The
Runner only uses a few fields of the FetchPlan, so we hand-construct a
minimal one.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

import chatgpt_export as mod


# ---------------------------------------------------------------------------
# Minimal helpers
# ---------------------------------------------------------------------------


def _make_plan(tmp_path: Path) -> mod.FetchPlan:
    return mod.FetchPlan(
        output_dir=tmp_path,
        raw_dir=tmp_path / "raw",
        md_dir=tmp_path / "markdown",
        state_dir=tmp_path / "state",
        assets_dir=tmp_path / "assets",
        write_json=False,
        write_md=False,
        include_system=False,
        include_branches=False,
        workspace_name="test",
        delay_ms=0,
        concurrency=1,
    )


def _entry(eid: str, fetched: bool = False) -> mod.IndexEntry:
    return mod.IndexEntry(
        id=eid, title=None, create_time=None, update_time=None,
        fetched=fetched,
    )


class _FakeController:
    """Minimal stand-in for RateController. Reports never-stuck."""

    def __init__(self) -> None:
        self.stop = False

    def should_stop_for_human(self) -> bool:
        return self.stop

    async def wait_before_request(self) -> None:
        pass

    async def on_429(self, _retry: float | None) -> None:
        pass

    async def on_success(self) -> None:
        pass


@pytest.fixture
def plan_with_state_dir(tmp_path):
    plan = _make_plan(tmp_path)
    plan.state_dir.mkdir(parents=True, exist_ok=True)
    plan.controller = _FakeController()
    return plan


# ---------------------------------------------------------------------------
# Active -> COMPLETE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_completes_when_queue_empty(plan_with_state_dir, tmp_path, monkeypatch):
    """An empty pending queue at start should reach COMPLETE without ever
    calling process_one."""
    plan = plan_with_state_dir
    index = [_entry("a", fetched=True), _entry("b", fetched=True)]

    async def boom_process_one(*args, **kwargs):
        raise AssertionError("process_one should not be called for an empty queue")

    monkeypatch.setattr(mod, "process_one", boom_process_one)

    runner = mod.Runner(
        client=None, auth=mod.Auth(),
        plan=plan, index=index,
        index_path=tmp_path / "ix.json",
        index_lock=asyncio.Lock(),
        state_dir=plan.state_dir,
    )
    await runner.run()
    assert runner.data.state == mod.RunnerState.COMPLETE.value


# ---------------------------------------------------------------------------
# Active -> NEED_HUMAN on AuthError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_transitions_to_need_human_on_auth_error(
    plan_with_state_dir, tmp_path, monkeypatch
):
    plan = plan_with_state_dir
    index = [_entry("a"), _entry("b")]

    async def fake_process_one(*args, **kwargs):
        raise mod.AuthError("cookies dead")

    monkeypatch.setattr(mod, "process_one", fake_process_one)

    runner = mod.Runner(
        client=None, auth=mod.Auth(),
        plan=plan, index=index,
        index_path=tmp_path / "ix.json",
        index_lock=asyncio.Lock(),
        state_dir=plan.state_dir,
    )
    await runner.run()
    assert runner.data.state == mod.RunnerState.NEED_HUMAN.value
    assert runner.data.stuck_reason == "cookies dead"


# ---------------------------------------------------------------------------
# Active -> STUCK on controller signal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_transitions_to_stuck_when_controller_says_so(
    plan_with_state_dir, tmp_path, monkeypatch
):
    plan = plan_with_state_dir
    plan.controller.stop = True  # always-stuck controller

    index = [_entry("a")]
    fetched_calls = []

    async def fake_process_one(client, auth, sem, plan_, entry, idx, idx_path, lock):
        # Simulate a successful fetch so the runner reaches the post-fetch
        # stuck check rather than the empty-queue branch.
        entry.fetched = True
        fetched_calls.append(entry.id)

    monkeypatch.setattr(mod, "process_one", fake_process_one)

    runner = mod.Runner(
        client=None, auth=mod.Auth(),
        plan=plan, index=index,
        index_path=tmp_path / "ix.json",
        index_lock=asyncio.Lock(),
        state_dir=plan.state_dir,
    )
    await runner.run()
    assert fetched_calls == ["a"]
    assert runner.data.state == mod.RunnerState.STUCK.value


# ---------------------------------------------------------------------------
# Resume from terminal states is a no-op
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state_name", [
    mod.RunnerState.COMPLETE.value,
    mod.RunnerState.NEED_HUMAN.value,
    mod.RunnerState.STUCK.value,
])
@pytest.mark.asyncio
async def test_runner_resumes_terminal_state_without_doing_work(
    plan_with_state_dir, tmp_path, monkeypatch, state_name
):
    plan = plan_with_state_dir
    state_path = plan.state_dir / "runner.json"
    state_path.write_text(json.dumps({
        "state": state_name,
        "last_transition_iso": "2026-05-09T00:00:00+00:00",
        "stuck_reason": None,
        "notes": "",
    }))

    async def boom_process_one(*args, **kwargs):
        raise AssertionError("terminal state should short-circuit")

    monkeypatch.setattr(mod, "process_one", boom_process_one)

    runner = mod.Runner(
        client=None, auth=mod.Auth(),
        plan=plan, index=[_entry("a")],
        index_path=tmp_path / "ix.json",
        index_lock=asyncio.Lock(),
        state_dir=plan.state_dir,
    )
    await runner.run()
    assert runner.data.state == state_name


# ---------------------------------------------------------------------------
# Pre-v2 state name normalization (Phase 3 item 1.4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("legacy_name", ["SLEEPING", "COOLING", "PROBING", "WAT"])
@pytest.mark.asyncio
async def test_runner_normalizes_pre_v2_state_names_on_load(
    plan_with_state_dir, tmp_path, legacy_name
):
    """A pre-v2 state name on disk should be normalised to ACTIVE on load,
    AND the normalisation should be persisted immediately so a crash
    before the next transition doesn't leave the legacy name in place
    (Phase 3 spec item 1.4)."""
    plan = plan_with_state_dir
    state_path = plan.state_dir / "runner.json"
    state_path.write_text(json.dumps({
        "state": legacy_name,
        "last_transition_iso": "2026-05-09T00:00:00+00:00",
        "stuck_reason": None,
        "notes": "",
    }))

    runner = mod.Runner(
        client=None, auth=mod.Auth(),
        plan=plan, index=[],
        index_path=tmp_path / "ix.json",
        index_lock=asyncio.Lock(),
        state_dir=plan.state_dir,
    )
    # In-memory normalised
    assert runner.data.state == mod.RunnerState.ACTIVE.value
    # And persisted immediately
    on_disk = json.loads(state_path.read_text())
    assert on_disk["state"] == mod.RunnerState.ACTIVE.value


@pytest.mark.asyncio
async def test_runner_does_not_re_persist_canonical_state_names(
    plan_with_state_dir, tmp_path
):
    """A canonical state name should NOT trigger the immediate-persist
    path (only legacy names do). We verify by writing and then checking
    that mtime is the same as right after construction."""
    plan = plan_with_state_dir
    state_path = plan.state_dir / "runner.json"
    state_path.write_text(json.dumps({
        "state": mod.RunnerState.ACTIVE.value,
        "last_transition_iso": "2026-05-09T00:00:00+00:00",
        "stuck_reason": None,
        "notes": "",
    }))
    mtime_before = state_path.stat().st_mtime

    runner = mod.Runner(
        client=None, auth=mod.Auth(),
        plan=plan, index=[],
        index_path=tmp_path / "ix.json",
        index_lock=asyncio.Lock(),
        state_dir=plan.state_dir,
    )
    # No legacy normalisation -> file untouched.
    assert runner.data.state == mod.RunnerState.ACTIVE.value
    assert state_path.stat().st_mtime == mtime_before
