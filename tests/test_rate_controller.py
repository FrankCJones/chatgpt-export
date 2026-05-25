"""Unit tests for RateController.

The controller's three hooks (`wait_before_request`, `on_429`, `on_success`)
are async but pure: given an input state, the output state is deterministic.
The only async dependency is `asyncio.sleep`, which we monkeypatch to record
sleep durations rather than actually sleeping. That gives us fast tests that
also let us assert on what would have been waited for.

Conventions:
- `_sleeps` on the controller fixture is the list of seconds passed to
  asyncio.sleep, in order. Test bodies assert on it.
- Tests use a small `decay_after_successes` (3) and `stuck_after_max_cools`
  (2) so transitions happen with few steps.
"""

from __future__ import annotations

import json

import pytest

import chatgpt_export as mod


@pytest.fixture
def controller(tmp_path, monkeypatch):
    """A RateController with monkeypatched sleeps.

    All asyncio.sleep calls land in `controller._sleeps` instead of blocking.
    The state file lives in tmp_path so tests don't pollute each other.
    """
    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    c = mod.RateController(
        levels=mod.default_rate_levels(),
        decay_after_successes=3,
        recency_window_min=60,
        state_path=tmp_path / "rc.json",
        history_path=tmp_path / "rc.history.jsonl",
        stuck_after_max_cools=2,
    )
    c._sleeps = sleeps
    return c


# ---------------------------------------------------------------------------
# Escalation rule (RULE 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_starts_at_first_level(controller):
    assert controller.state.level_idx == 0


@pytest.mark.asyncio
async def test_escalates_on_429(controller):
    await controller.on_429(retry_after_sec=None)
    assert controller.state.level_idx == 1
    await controller.on_429(retry_after_sec=None)
    assert controller.state.level_idx == 2


@pytest.mark.asyncio
async def test_escalation_caps_at_max_level(controller):
    max_idx = len(controller.levels) - 1
    for _ in range(max_idx + 5):  # walk past the top
        await controller.on_429(None)
    assert controller.state.level_idx == max_idx


@pytest.mark.asyncio
async def test_429_resets_consecutive_successes(controller):
    await controller.on_success()
    await controller.on_success()
    assert controller.state.consecutive_successes == 2
    await controller.on_429(None)
    assert controller.state.consecutive_successes == 0


@pytest.mark.asyncio
async def test_429_records_last_429_iso(controller):
    assert controller.state.last_429_iso is None
    await controller.on_429(None)
    assert controller.state.last_429_iso is not None


@pytest.mark.asyncio
async def test_retry_after_is_honored_as_sleep(controller):
    controller._sleeps.clear()
    await controller.on_429(retry_after_sec=42)
    # Retry-After should produce a sleep of at least the indicated duration.
    assert any(s == 42 for s in controller._sleeps)


# ---------------------------------------------------------------------------
# Decay rule (RULE 2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decay_after_threshold_successes(controller):
    await controller.on_429(None)
    await controller.on_429(None)
    assert controller.state.level_idx == 2
    for _ in range(3):  # decay_after_successes=3
        await controller.on_success()
    assert controller.state.level_idx == 1


@pytest.mark.asyncio
async def test_no_decay_below_zero(controller):
    # At L0, no further decay possible; many successes should be a no-op.
    for _ in range(20):
        await controller.on_success()
    assert controller.state.level_idx == 0


@pytest.mark.asyncio
async def test_decay_resets_streak_counter(controller):
    await controller.on_429(None)
    for _ in range(3):
        await controller.on_success()
    # Successful decay; streak counter resets, not at 3+
    assert controller.state.consecutive_successes == 0


# ---------------------------------------------------------------------------
# Cool levels (RULE 3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cool_level_sleeps_then_returns(controller):
    # Walk to L4 (first cool level).
    while not controller.levels[controller.state.level_idx].is_cool:
        await controller.on_429(None)
    assert controller.levels[controller.state.level_idx].is_cool
    cool_seconds = controller.levels[controller.state.level_idx].cool_seconds
    return_idx = controller.levels[controller.state.level_idx].return_level_idx

    controller._sleeps.clear()
    await controller.wait_before_request()

    # Cool sleep happened.
    assert any(s == cool_seconds for s in controller._sleeps)
    # Transitioned to the configured return level (not stuck at the cool level).
    assert controller.state.level_idx == return_idx
    assert not controller.levels[controller.state.level_idx].is_cool


@pytest.mark.asyncio
async def test_drip_level_uses_jittered_sleep(controller):
    # Confirm L1 (10s drip) produces a sleep between drip/2 and drip.
    await controller.on_429(None)  # to L1
    drip = controller.levels[controller.state.level_idx].drip_seconds
    controller._sleeps.clear()
    await controller.wait_before_request()
    assert len(controller._sleeps) == 1
    assert drip / 2 <= controller._sleeps[0] <= drip


# ---------------------------------------------------------------------------
# STUCK detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_should_stop_for_human_after_max_cool_failures(controller):
    # Walk to max level.
    max_idx = len(controller.levels) - 1
    for _ in range(max_idx + 1):
        await controller.on_429(None)
    assert not controller.should_stop_for_human()
    # Now hit 429s while pinned at max -- consecutive_max_cool_failures bumps.
    for _ in range(controller.stuck_after_max_cools):
        await controller.on_429(None)
    assert controller.should_stop_for_human()


@pytest.mark.asyncio
async def test_success_resets_max_cool_failures(controller):
    max_idx = len(controller.levels) - 1
    for _ in range(max_idx + 2):
        await controller.on_429(None)
    assert controller.state.consecutive_max_cool_failures > 0
    await controller.on_success()
    assert controller.state.consecutive_max_cool_failures == 0


# ---------------------------------------------------------------------------
# Persistence and recency window
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_state_persists_across_instances(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.asyncio, "sleep", lambda s: _noop())
    c1 = mod.RateController(
        levels=mod.default_rate_levels(),
        decay_after_successes=3,
        recency_window_min=60,
        state_path=tmp_path / "rc.json",
        history_path=tmp_path / "rc.history.jsonl",
        stuck_after_max_cools=2,
    )
    await c1.on_429(None)
    await c1.on_429(None)
    assert c1.state.level_idx == 2

    c2 = mod.RateController(
        levels=mod.default_rate_levels(),
        decay_after_successes=3,
        recency_window_min=60,
        state_path=tmp_path / "rc.json",
        history_path=tmp_path / "rc.history.jsonl",
        stuck_after_max_cools=2,
    )
    # Same level, same counters.
    assert c2.state.level_idx == 2
    assert c2.state.total_429s == 2


def test_recency_window_resets_state(tmp_path):
    """If last 429 is older than recency window, controller cold-starts at L0."""
    old_state = {
        "level_idx": 5,
        "consecutive_successes": 0,
        "consecutive_max_cool_failures": 0,
        "total_429s": 100,
        "total_successes": 200,
        "last_429_iso": "2020-01-01T00:00:00+00:00",
        "last_transition_iso": "2020-01-01T00:00:00+00:00",
        "cool_until_iso": None,
    }
    state_path = tmp_path / "rc.json"
    state_path.write_text(json.dumps(old_state))
    c = mod.RateController(
        levels=mod.default_rate_levels(),
        decay_after_successes=3,
        recency_window_min=60,
        state_path=state_path,
        history_path=tmp_path / "rc.history.jsonl",
        stuck_after_max_cools=2,
    )
    assert c.state.level_idx == 0
    assert c.state.total_429s == 0


@pytest.mark.asyncio
async def test_history_jsonl_records_transitions(controller, tmp_path):
    await controller.on_429(None)
    await controller.on_429(None)
    history_path = controller.history_path
    assert history_path.exists()
    lines = history_path.read_text(encoding="utf-8").strip().split("\n")
    # Two escalations -> two transitions.
    assert len(lines) >= 2
    parsed = [json.loads(line) for line in lines]
    assert parsed[0]["event"] == "transition"
    assert parsed[0]["reason"] == "429_escalate"


# ---------------------------------------------------------------------------
# Schema migration
# ---------------------------------------------------------------------------


def test_starting_level_is_burst():
    """L_BURST should be the first entry, drip 0.5s."""
    levels = mod.default_rate_levels()
    assert levels[0].name == "L_BURST"
    assert levels[0].drip_seconds == 0.5


def test_migration_v1_to_v2_bumps_level_idx(tmp_path):
    """A pre-v2 state (10 levels, no L_BURST) should bump level_idx by 1.

    What was "L0" (idx=0) in v1 should become "L0" (idx=1) in v2 - we
    don't want to silently drop the user to L_BURST and unleash a burst
    that immediately re-throttles.
    """
    old_state = {
        "level_idx": 2,
        "consecutive_successes": 0,
        "consecutive_max_cool_failures": 0,
        "total_429s": 50,
        "total_successes": 100,
        "last_429_iso": datetime_now_iso(),  # recent enough not to recency-reset
        "last_transition_iso": datetime_now_iso(),
        "cool_until_iso": None,
        "ladder_version": 1,
    }
    state_path = tmp_path / "rc.json"
    state_path.write_text(json.dumps(old_state))
    c = mod.RateController(
        levels=mod.default_rate_levels(),
        decay_after_successes=3,
        recency_window_min=1440,  # avoid recency reset
        state_path=state_path,
        history_path=tmp_path / "rc.history.jsonl",
        stuck_after_max_cools=2,
    )
    # In v1, idx=2 was L2 (drip 30s). In v2, the equivalent position is
    # idx=3 (L2 in the new naming, since L_BURST was prepended).
    assert c.state.ladder_version == mod.RATE_LADDER_VERSION
    assert c.state.level_idx == 3
    assert c.levels[c.state.level_idx].name == "L2"


def test_migration_clamps_level_idx_to_ladder_length(tmp_path):
    """If a stored level_idx is beyond the new ladder, clamp to the top."""
    old_state = {
        "level_idx": 99,  # impossible
        "consecutive_successes": 0,
        "consecutive_max_cool_failures": 0,
        "total_429s": 0,
        "total_successes": 0,
        "last_429_iso": None,
        "last_transition_iso": "",
        "cool_until_iso": None,
        "ladder_version": 1,
    }
    state_path = tmp_path / "rc.json"
    state_path.write_text(json.dumps(old_state))
    c = mod.RateController(
        levels=mod.default_rate_levels(),
        decay_after_successes=3,
        recency_window_min=1440,
        state_path=state_path,
        history_path=tmp_path / "rc.history.jsonl",
        stuck_after_max_cools=2,
    )
    assert c.state.level_idx == len(c.levels) - 1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def datetime_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(tz=timezone.utc).isoformat()


async def _noop() -> None:
    pass
