import importlib.util
import sys
from pathlib import Path

from hypothesis import given, settings, strategies as st

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "model_failover.py"


def load_module():
    sys.modules.pop("model_failover", None)
    spec = importlib.util.spec_from_file_location("model_failover", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.log = lambda msg: None
    return module


MODEL_IDS = st.from_regex(r"[a-z][a-z0-9-]{0,8}/[a-z][a-z0-9-]{0,12}", fullmatch=True)
STATUSES = st.sampled_from(["available", "standby", "unavailable"])


@settings(max_examples=200, deadline=None, database=None)
@given(
    current_status=STATUSES,
    success_count=st.integers(min_value=0, max_value=20),
    fail_count=st.integers(min_value=0, max_value=20),
)
def test_compute_status_respects_threshold_contract(current_status, success_count, fail_count):
    module = load_module()

    status = module._compute_status(current_status, success_count, fail_count)

    if fail_count >= module.FAIL_FOR_UNAVAILABLE:
        assert status == module.STATUS_UNAVAILABLE
    elif fail_count == 1:
        assert status == current_status
    elif success_count >= module.SUCCESS_FOR_AVAILABLE:
        assert status == module.STATUS_AVAILABLE
    elif success_count >= module.SUCCESS_FOR_STANDBY:
        assert status == module.STATUS_STANDBY
    else:
        assert status == current_status


@settings(max_examples=100, deadline=None, database=None)
@given(observations=st.lists(st.booleans(), min_size=1, max_size=30))
def test_health_cache_counters_match_consecutive_observations(observations):
    module = load_module()
    model_id = "example/provider-a-model"
    state = {
        "models": {
            model_id: {
                "successCount": 0,
                "failCount": 0,
                "status": module.STATUS_UNAVAILABLE,
                "priority": 1,
                "lastProbeAt": None,
            }
        }
    }

    for is_healthy in observations:
        module._update_model_health_cache(state, model_id, is_healthy)

    info = state["models"][model_id]
    tail_value = observations[-1]
    consecutive_tail = 0
    for item in reversed(observations):
        if item != tail_value:
            break
        consecutive_tail += 1

    if tail_value:
        assert info["failCount"] == 0
        assert info["successCount"] >= consecutive_tail
        if info["successCount"] >= module.SUCCESS_FOR_AVAILABLE:
            assert info["status"] == module.STATUS_AVAILABLE
        else:
            assert info["status"] == module.STATUS_STANDBY
    else:
        assert info["failCount"] == consecutive_tail
        if consecutive_tail >= module.FAIL_FOR_UNAVAILABLE:
            assert info["successCount"] == 0
            assert info["status"] == module.STATUS_UNAVAILABLE

    assert info["lastProbeAt"] is not None


@settings(max_examples=100, deadline=None, database=None)
@given(
    priorities=st.lists(st.integers(min_value=1, max_value=100), min_size=1, max_size=8, unique=True),
    available_flags=st.lists(st.booleans(), min_size=1, max_size=8),
)
def test_find_best_available_returns_lowest_priority_available(priorities, available_flags):
    module = load_module()
    size = min(len(priorities), len(available_flags))
    priorities = priorities[:size]
    available_flags = available_flags[:size]
    statuses = {}
    expected_candidates = []

    for index, (priority, is_available) in enumerate(zip(priorities, available_flags)):
        model_id = f"provider/model-{index}"
        statuses[model_id] = {
            "priority": priority,
            "status": module.STATUS_AVAILABLE if is_available else module.STATUS_UNAVAILABLE,
        }
        if is_available:
            expected_candidates.append((priority, model_id))

    best = module.find_best_available(statuses)

    if expected_candidates:
        assert best == min(expected_candidates)[1]
    else:
        assert best is None


def model_config_strategy():
    return st.lists(
        st.builds(
            lambda model_id, priority: {"id": model_id, "priority": priority, "provider": model_id.split("/")[0]},
            MODEL_IDS,
            st.integers(min_value=1, max_value=100),
        ),
        min_size=1,
        max_size=8,
        unique_by=lambda item: item["id"],
    ).filter(lambda items: len({item["priority"] for item in items}) == len(items))


@settings(max_examples=100, deadline=None, database=None)
@given(models_cfg=model_config_strategy(), extra_model=MODEL_IDS)
def test_normalize_state_keeps_only_configured_models_and_initializes_missing(models_cfg, extra_model):
    module = load_module()
    configured_ids = {item["id"] for item in models_cfg}
    if extra_model in configured_ids:
        return
    existing_model = models_cfg[0]
    legacy_probe_at = "2026-04-25T10:00:00+08:00"
    raw_state = {
        "mode": "UNKNOWN",
        "current_default": extra_model,
        "models": {
            existing_model["id"]: {
                "successCount": 3,
                "failCount": 0,
                "status": module.STATUS_AVAILABLE,
                "lastCheckAt": legacy_probe_at,
            },
            extra_model: {
                "successCount": 3,
                "failCount": 0,
                "status": module.STATUS_AVAILABLE,
                "lastProbeAt": legacy_probe_at,
            },
        },
    }

    normalized = module._normalize_state(raw_state, models_cfg)

    assert set(normalized["models"]) == configured_ids
    assert normalized["mode"] == "AUTO"
    assert normalized["currentDefault"] in configured_ids
    assert normalized["models"][existing_model["id"]]["lastProbeAt"] == legacy_probe_at
    for model in models_cfg:
        info = normalized["models"][model["id"]]
        assert info["priority"] == model["priority"]
        if model["id"] != existing_model["id"]:
            assert info["status"] == module.STATUS_UNAVAILABLE
            assert info["successCount"] == 0
            assert info["failCount"] == 0
