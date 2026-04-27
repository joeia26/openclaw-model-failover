import importlib.util
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "model_failover.py"


def load_module():
    sys.modules.pop("model_failover", None)
    spec = importlib.util.spec_from_file_location("model_failover", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.log = lambda msg: None
    return module


def test_core_helper_exact_shapes_and_observation_mapping():
    module = load_module()

    assert module._new_model_state(7) == {
        "successCount": 0,
        "failCount": 0,
        "status": module.STATUS_UNAVAILABLE,
        "priority": 7,
        "lastProbeAt": None,
    }
    assert module._normalize_model_runtime_fields(None, 3) == {
        "successCount": 0,
        "failCount": 0,
        "status": module.STATUS_UNAVAILABLE,
        "priority": 3,
        "lastProbeAt": None,
    }
    assert module._normalize_model_runtime_fields(
        {
            "successCount": 2,
            "failCount": 1,
            "status": module.STATUS_STANDBY,
            "lastCheckAt": "2026-04-25T10:00:00+08:00",
        },
        5,
    ) == {
        "successCount": 2,
        "failCount": 1,
        "status": module.STATUS_STANDBY,
        "priority": 5,
        "lastProbeAt": "2026-04-25T10:00:00+08:00",
    }
    assert module._normalize_model_runtime_fields(
        {
            "successCount": 3,
            "failCount": 0,
            "status": module.STATUS_AVAILABLE,
            "lastProbeAt": "2026-04-26T10:00:00+08:00",
        },
        1,
    )["lastProbeAt"] == "2026-04-26T10:00:00+08:00"
    assert module._normalize_model_runtime_fields(
        {
            "successCount": 3,
            "failCount": 0,
            "status": module.STATUS_AVAILABLE,
            "lastProbeAt": "2026-04-26T10:00:00+08:00",
            "lastCheckAt": "2026-04-25T10:00:00+08:00",
        },
        1,
    )["lastProbeAt"] == "2026-04-26T10:00:00+08:00"
    assert module._normalize_mode("PINNED") == "PINNED"
    assert module._normalize_mode("AUTO") == "AUTO"
    assert module._normalize_mode("unexpected") == "AUTO"
    assert module._observation_to_health("session_success", None) is True
    assert module._observation_to_health("probe_success", True) is True
    assert module._observation_to_health("probe_failure", False) is False
    assert module._observation_to_health("stable_skip", None) is None


def test_find_best_available_core_selection_edges():
    module = load_module()

    assert (
        module.find_best_available(
            {
                "provider/a": {"status": module.STATUS_STANDBY, "priority": 1},
                "provider/b": {"status": module.STATUS_UNAVAILABLE, "priority": 2},
            }
        )
        is None
    )
    assert (
        module.find_best_available(
            {
                "provider/a": {"status": module.STATUS_UNAVAILABLE, "priority": 1},
                "provider/b": {"status": module.STATUS_AVAILABLE, "priority": 2},
                "provider/c": {"status": module.STATUS_AVAILABLE, "priority": 3},
            }
        )
        == "provider/b"
    )
    assert (
        module.find_best_available(
            {
                "provider/z": {"status": module.STATUS_AVAILABLE, "priority": 1},
                "provider/a": {"status": module.STATUS_AVAILABLE, "priority": 1},
            }
        )
        == "provider/z"
    )


def test_observe_available_models_edge_state_updates():
    module = load_module()
    available_statuses = {
        "provider/a": {"status": module.STATUS_AVAILABLE, "priority": 1},
        "provider/b": {"status": module.STATUS_UNAVAILABLE, "priority": 2},
    }
    down_statuses = {
        "provider/a": {"status": module.STATUS_UNAVAILABLE, "priority": 1},
        "provider/b": {"status": module.STATUS_UNAVAILABLE, "priority": 2},
    }

    cold_state = {"hasSeenAvailable": False, "lastAnyAvailable": False}
    assert module.observe_available_models(cold_state, down_statuses) == (False, False)
    assert cold_state == {"hasSeenAvailable": False, "lastAnyAvailable": False}

    missing_last_any_available = {"hasSeenAvailable": True}
    assert module.observe_available_models(missing_last_any_available, down_statuses) == (False, False)
    assert missing_last_any_available == {"hasSeenAvailable": True, "lastAnyAvailable": False}

    missing_has_seen_available = {"lastAnyAvailable": True}
    assert module.observe_available_models(missing_has_seen_available, down_statuses) == (False, False)
    assert missing_has_seen_available == {"lastAnyAvailable": False}

    recovered_state = {"hasSeenAvailable": False, "lastAnyAvailable": False}
    assert module.observe_available_models(recovered_state, available_statuses) == (True, False)
    assert recovered_state == {"hasSeenAvailable": True, "lastAnyAvailable": True}

    outage_state = {"hasSeenAvailable": True, "lastAnyAvailable": True}
    assert module.observe_available_models(outage_state, down_statuses) == (False, True)
    assert outage_state == {"hasSeenAvailable": True, "lastAnyAvailable": False}
