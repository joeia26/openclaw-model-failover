import importlib.util
import json
import sys
import uuid
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "model_failover.py"

MODEL_A = "example/provider-a-model"
MODEL_B = "example/provider-b-model"
MODEL_C = "backup/model-c"


def load_module():
    spec = importlib.util.spec_from_file_location(f"model_failover_{uuid.uuid4().hex}", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.log = lambda msg: None
    return module


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def configure_temp_env(monkeypatch, module, tmp_path, models_cfg, current=None, write_models=True):
    root = tmp_path / "runtime"
    models_json = root / "models.json"
    notification_json = root / "notification.json"
    state_json = root / "model-failover-state.json"
    log_path = root / "model-failover.log"
    changelog_path = root / "CHANGELOG.md"
    config_path = root / "openclaw.json"

    monkeypatch.setattr(module, "BASE_DIR", root)
    monkeypatch.setattr(module, "MODELS_JSON", models_json)
    monkeypatch.setattr(module, "NOTIFICATION_CONFIG_JSON", notification_json)
    monkeypatch.setattr(module, "STATE_PATH", state_json)
    monkeypatch.setattr(module, "LOG_PATH", log_path)
    monkeypatch.setattr(module, "CHANGELOG_PATH", changelog_path)
    monkeypatch.setattr(module, "CONFIG_PATH", config_path)

    providers = {}
    for model in models_cfg or []:
        providers[model["provider"]] = {
            "apiKey": "test-key",
            "baseUrl": "https://example.invalid",
            "api": "openai-completions",
        }

    current_model = current or (models_cfg[0]["id"] if models_cfg else None)
    write_json(notification_json, {})
    write_json(
        config_path,
        {
            "agents": {"defaults": {"model": {"primary": current_model}}},
            "models": {"providers": providers},
        },
    )
    if write_models:
        write_json(models_json, {"models": models_cfg})

    return root


def base_models(include_c=False, duplicate=False):
    models = [
        {"id": MODEL_A, "priority": 1, "provider": "provider-a"},
        {"id": MODEL_B, "priority": 2, "provider": "provider-b"},
    ]
    if include_c:
        models.append({"id": MODEL_C, "priority": 3, "provider": "backup"})
    if duplicate:
        models[1] = {"id": MODEL_B, "priority": 1, "provider": "provider-b"}
    return models


def build_state(
    module,
    models_cfg,
    current=None,
    mode="AUTO",
    pinned=None,
    pinned_fail_count=0,
    has_seen_available=False,
    last_any_available=False,
):
    state = {
        "mode": mode,
        "pinnedModel": pinned,
        "currentDefault": current or (models_cfg[0]["id"] if models_cfg else None),
        "lastCheckAt": None,
        "lastSwitchAt": None,
        "lastSwitchReason": None,
        "pinnedFailCount": pinned_fail_count,
        "autoRestore": True,
        "hasSeenAvailable": has_seen_available,
        "lastAnyAvailable": last_any_available,
        "models": {},
    }
    for model in models_cfg:
        state["models"][model["id"]] = {
            "successCount": 0,
            "failCount": 0,
            "status": module.STATUS_UNAVAILABLE,
            "priority": model["priority"],
            "lastProbeAt": None,
        }
    return state


def set_model(module, state, model_id, priority, status, success=0, fail=0, last_probe_at=None):
    state["models"][model_id] = {
        "successCount": success,
        "failCount": fail,
        "status": status,
        "priority": priority,
        "lastProbeAt": last_probe_at,
    }


def detection_results(models_cfg, by_id):
    results = []
    for model in models_cfg:
        item = by_id[model["id"]]
        results.append((model, item.get("ok"), item.get("detail", ""), item["observation"]))
    return results


def iso_ago(module, seconds):
    return (module.now() - timedelta(seconds=seconds)).isoformat()


def test_scenario_01_normalizes_legacy_state():
    module = load_module()
    models_cfg = base_models()
    legacy_state = {
        "version": 2,
        "mode": "AUTO",
        "current_default": MODEL_B,
        "configuredPrimary": MODEL_A,
        "configuredFallback": MODEL_B,
        "primaryConsecutiveSuccesses": 1,
        "fallbackConsecutiveSuccesses": 3,
        "lastSwitchAt": "2026-04-25T10:00:00+08:00",
    }

    normalized = module._normalize_state(legacy_state, models_cfg)

    assert normalized["currentDefault"] == MODEL_B
    assert normalized["models"][MODEL_B]["successCount"] == 3
    assert normalized["models"][MODEL_B]["status"] == module.STATUS_AVAILABLE
    assert normalized["lastSwitchAt"] == "2026-04-25T10:00:00+08:00"
    assert "version" not in normalized


def test_scenario_02_first_probe_failure_keeps_status_and_success_count():
    module = load_module()
    state = {
        "models": {
            MODEL_A: {
                "successCount": 3,
                "failCount": 0,
                "status": module.STATUS_AVAILABLE,
                "lastProbeAt": None,
            }
        }
    }

    module._update_model_health_cache(state, MODEL_A, False)

    assert state["models"][MODEL_A]["failCount"] == 1
    assert state["models"][MODEL_A]["successCount"] == 3
    assert state["models"][MODEL_A]["status"] == module.STATUS_AVAILABLE
    assert state["models"][MODEL_A]["lastProbeAt"] is not None


def test_scenario_03_switches_to_best_available_when_current_not_available(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(module, models_cfg, current=MODEL_A)
    set_model(module, state, MODEL_A, 1, module.STATUS_UNAVAILABLE, fail=2)
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    module.auto_mode(
        state,
        models_cfg,
        detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": False, "observation": "probe_failure"},
                MODEL_B: {"ok": True, "observation": "probe_success"},
            },
        ),
        dry_run=True,
    )

    assert state["currentDefault"] == MODEL_B
    assert state["lastSwitchReason"] == "auto_not_available_switch"


def test_scenario_04_all_down_is_edge_triggered(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    notify_calls = []

    def fake_notify_all_down(statuses):
        notify_calls.append(sorted(statuses))
        return True, "ok"

    monkeypatch.setattr(module, "notify_all_down", fake_notify_all_down)
    monkeypatch.setattr(
        module,
        "record_notify",
        lambda state, notify_type, notify_result=None: state.update({"lastNotifyType": notify_type}),
    )
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    cold_state = build_state(
        module,
        models_cfg,
        current=MODEL_A,
        has_seen_available=False,
        last_any_available=False,
    )
    for model in models_cfg:
        set_model(module, cold_state, model["id"], model["priority"], module.STATUS_UNAVAILABLE, fail=2)

    detections = detection_results(
        models_cfg,
        {
            MODEL_A: {"ok": False, "observation": "probe_failure"},
            MODEL_B: {"ok": False, "observation": "probe_failure"},
        },
    )

    module.auto_mode(cold_state, models_cfg, detections, dry_run=False)
    assert notify_calls == []

    outage_state = build_state(
        module,
        models_cfg,
        current=MODEL_A,
        has_seen_available=True,
        last_any_available=True,
    )
    for model in models_cfg:
        set_model(module, outage_state, model["id"], model["priority"], module.STATUS_UNAVAILABLE, fail=2)

    module.auto_mode(outage_state, models_cfg, detections, dry_run=False)
    module.auto_mode(outage_state, models_cfg, detections, dry_run=False)

    assert len(notify_calls) == 1


def test_scenario_05_duplicate_priority_fails_fast_without_fatal_error(monkeypatch, tmp_path):
    module = load_module()
    configure_temp_env(monkeypatch, module, tmp_path, base_models(duplicate=True))
    fatal_calls = []
    monkeypatch.setattr(module, "notify_fatal_error", lambda err: fatal_calls.append(str(err)))
    monkeypatch.setattr(sys, "argv", ["model_failover.py"])

    rc = module.main()

    assert rc == 1
    assert fatal_calls == []


def test_scenario_06_pinned_fail_count_reuses_single_observation(monkeypatch, tmp_path):
    module = load_module()
    models_cfg = base_models()
    configure_temp_env(monkeypatch, module, tmp_path, models_cfg)
    state = build_state(module, models_cfg, current=MODEL_A, mode="PINNED", pinned=MODEL_A)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 4000))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))

    probe_calls = []

    def fake_probe(model_cfg):
        probe_calls.append(model_cfg["id"])
        return False, "forced fail for pinned model"

    monkeypatch.setattr(module, "_get_recent_session_call", lambda model_id, max_age_sec=600: None)
    monkeypatch.setattr(module, "_probe_openclaw_single", fake_probe)
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    detections = module.detect_models(models_cfg, state)
    module.pinned_mode(state, models_cfg, detections, dry_run=True)

    assert probe_calls == [MODEL_A]
    assert state["pinnedFailCount"] == 1


def test_scenario_07_stable_available_skips_probe(monkeypatch):
    module = load_module()
    models_cfg = [base_models()[0]]
    state = build_state(module, models_cfg, current=MODEL_A)
    last_probe_at = iso_ago(module, 60)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=last_probe_at)

    probe_calls = []
    monkeypatch.setattr(module, "_get_recent_session_call", lambda model_id, max_age_sec=600: None)
    monkeypatch.setattr(
        module,
        "_probe_openclaw_single",
        lambda model_cfg: (probe_calls.append(model_cfg["id"]) or True, "ok"),
    )

    detections = module.detect_models(models_cfg, state)
    _, ok, _, observation = detections[0]

    assert probe_calls == []
    assert ok is None
    assert observation == "stable_skip"
    assert state["models"][MODEL_A]["successCount"] == 3
    assert state["models"][MODEL_A]["failCount"] == 0
    assert state["models"][MODEL_A]["lastProbeAt"] == last_probe_at


def test_scenario_08_stale_target_is_force_probed_and_excluded(monkeypatch):
    module = load_module()
    models_cfg = base_models(include_c=True)
    state = build_state(module, models_cfg, current=MODEL_C)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 1200))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))
    set_model(module, state, MODEL_C, 3, module.STATUS_UNAVAILABLE, fail=2, last_probe_at=iso_ago(module, 60))

    probe_calls = []

    def fake_probe(model_cfg):
        probe_calls.append(model_cfg["id"])
        if model_cfg["id"] == MODEL_A:
            return False, "stale candidate failed forced probe"
        raise AssertionError(f"unexpected forced probe for {model_cfg['id']}")

    monkeypatch.setattr(module, "_get_recent_session_call", lambda model_id, max_age_sec=600: None)
    monkeypatch.setattr(module, "_probe_openclaw_single", fake_probe)
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    module.auto_mode(
        state,
        models_cfg,
        detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": True, "observation": "probe_success"},
                MODEL_B: {"ok": True, "observation": "probe_success"},
                MODEL_C: {"ok": False, "observation": "probe_failure"},
            },
        ),
        dry_run=True,
    )

    assert probe_calls == [MODEL_A]
    assert state["models"][MODEL_A]["failCount"] == 1
    assert state["currentDefault"] == MODEL_B
    assert state["lastSwitchReason"] == "auto_upcut"


def test_scenario_09_keeps_current_when_already_best_available(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(module, models_cfg, current=MODEL_A)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))

    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        module,
        "do_switch",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not switch")),
    )

    module.auto_mode(
        state,
        models_cfg,
        detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": True, "observation": "probe_success"},
                MODEL_B: {"ok": True, "observation": "probe_success"},
            },
        ),
        dry_run=True,
    )

    assert state["currentDefault"] == MODEL_A
    assert state["lastSwitchReason"] is None


def test_scenario_20_does_not_force_probe_lower_priority_target_when_current_available(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(module, models_cfg, current=MODEL_A)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 1200))

    probe_calls = []

    def fake_probe(model_cfg):
        probe_calls.append(model_cfg["id"])
        raise AssertionError("should not force-probe a lower-priority target while current is available")

    monkeypatch.setattr(module, "_get_recent_session_call", lambda model_id, max_age_sec=600: None)
    monkeypatch.setattr(module, "_probe_openclaw_single", fake_probe)
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    module.auto_mode(
        state,
        models_cfg,
        detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": None, "observation": "stable_skip"},
                MODEL_B: {"ok": None, "observation": "stable_skip"},
            },
        ),
        dry_run=True,
    )

    assert probe_calls == []
    assert state["currentDefault"] == MODEL_A
    assert state["lastSwitchReason"] is None


def test_scenario_10_second_failure_demotes_and_switches_away(monkeypatch, tmp_path):
    module = load_module()
    models_cfg = base_models()
    configure_temp_env(monkeypatch, module, tmp_path, models_cfg)
    state = build_state(module, models_cfg, current=MODEL_A)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 4000))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))

    outcomes = {MODEL_A: [False, False]}

    def fake_probe(model_cfg):
        sequence = outcomes.get(model_cfg["id"])
        if not sequence:
            raise AssertionError(f"unexpected probe for {model_cfg['id']}")
        ok = sequence.pop(0)
        return ok, "ok" if ok else "fail"

    monkeypatch.setattr(module, "_get_recent_session_call", lambda model_id, max_age_sec=600: None)
    monkeypatch.setattr(module, "_probe_openclaw_single", fake_probe)
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    detections = module.detect_models(models_cfg, state)
    module.auto_mode(state, models_cfg, detections, dry_run=True)

    assert state["models"][MODEL_A]["failCount"] == 1
    assert state["models"][MODEL_A]["status"] == module.STATUS_AVAILABLE
    assert state["currentDefault"] == MODEL_A

    detections = module.detect_models(models_cfg, state)
    module.auto_mode(state, models_cfg, detections, dry_run=True)

    assert state["models"][MODEL_A]["failCount"] == 2
    assert state["models"][MODEL_A]["status"] == module.STATUS_UNAVAILABLE
    assert state["currentDefault"] == MODEL_B
    assert state["lastSwitchReason"] == "auto_not_available_switch"


def test_scenario_11_recovered_higher_priority_model_triggers_upswitch(monkeypatch, tmp_path):
    module = load_module()
    models_cfg = base_models()
    configure_temp_env(monkeypatch, module, tmp_path, models_cfg)
    state = build_state(module, models_cfg, current=MODEL_B)
    set_model(module, state, MODEL_A, 1, module.STATUS_STANDBY, success=2, last_probe_at=iso_ago(module, 4000))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))

    monkeypatch.setattr(module, "_get_recent_session_call", lambda model_id, max_age_sec=600: None)
    monkeypatch.setattr(
        module,
        "_probe_openclaw_single",
        lambda model_cfg: (True, "recovered")
        if model_cfg["id"] == MODEL_A
        else (_ for _ in ()).throw(AssertionError("unexpected probe")),
    )
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    detections = module.detect_models(models_cfg, state)
    module.auto_mode(state, models_cfg, detections, dry_run=True)

    assert state["models"][MODEL_A]["status"] == module.STATUS_AVAILABLE
    assert state["models"][MODEL_A]["successCount"] == 3
    assert state["currentDefault"] == MODEL_A
    assert state["lastSwitchReason"] == "auto_upcut"


def test_scenario_12_pin_available_non_current_model(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(module, models_cfg, current=MODEL_A)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))

    monkeypatch.setattr(
        module,
        "detect_models",
        lambda _models_cfg, _state: detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": True, "observation": "probe_success"},
                MODEL_B: {"ok": True, "observation": "probe_success"},
            },
        ),
    )
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    rc = module.handle_pin(state, models_cfg, MODEL_B, dry_run=True)

    assert rc == 0
    assert state["mode"] == "PINNED"
    assert state["pinnedModel"] == MODEL_B
    assert state["currentDefault"] == MODEL_B
    assert state["lastSwitchReason"] == "pin"


def test_scenario_13_pin_rejects_unavailable_model(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(module, models_cfg, current=MODEL_A)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))
    set_model(module, state, MODEL_B, 2, module.STATUS_UNAVAILABLE, fail=2, last_probe_at=iso_ago(module, 60))

    rejected = []
    monkeypatch.setattr(module, "notify_pin_rejected", lambda model_id: rejected.append(model_id))
    monkeypatch.setattr(
        module,
        "detect_models",
        lambda _models_cfg, _state: detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": True, "observation": "probe_success"},
                MODEL_B: {"ok": False, "observation": "probe_failure"},
            },
        ),
    )
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    rc = module.handle_pin(state, models_cfg, MODEL_B, dry_run=True)

    assert rc == 1
    assert rejected == [MODEL_B]
    assert state["mode"] == "AUTO"
    assert state["currentDefault"] == MODEL_A


def test_scenario_14_pin_current_model(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(module, models_cfg, current=MODEL_A)
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))

    monkeypatch.setattr(
        module,
        "detect_models",
        lambda _models_cfg, _state: detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": True, "observation": "probe_success"},
                MODEL_B: {"ok": True, "observation": "probe_success"},
            },
        ),
    )
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    rc = module.handle_pin(state, models_cfg, MODEL_A, dry_run=True)

    assert rc == 0
    assert state["mode"] == "PINNED"
    assert state["pinnedModel"] == MODEL_A
    assert state["currentDefault"] == MODEL_A
    assert state["lastSwitchReason"] is None


def test_scenario_15_pinned_auto_unlocks_after_five_failures(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(
        module,
        models_cfg,
        current=MODEL_A,
        mode="PINNED",
        pinned=MODEL_A,
        pinned_fail_count=4,
    )
    set_model(module, state, MODEL_A, 1, module.STATUS_UNAVAILABLE, fail=2, last_probe_at=iso_ago(module, 60))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))

    monkeypatch.setattr(module, "_get_recent_session_call", lambda model_id, max_age_sec=600: None)
    monkeypatch.setattr(module, "do_switch", lambda state_obj, target_model, reason: ("bak", MODEL_A))
    monkeypatch.setattr(module, "notify_pinned_auto_unlock", lambda *args, **kwargs: (True, "ok"))
    monkeypatch.setattr(module, "notify_pinned_auto_unlock_done", lambda *args, **kwargs: (True, "ok"))
    monkeypatch.setattr(module, "notify_all_down", lambda *args, **kwargs: (True, "ok"))
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    module.pinned_mode(
        state,
        models_cfg,
        detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": False, "observation": "probe_failure"},
                MODEL_B: {"ok": True, "observation": "probe_success"},
            },
        ),
        dry_run=False,
    )

    assert state["mode"] == "AUTO"
    assert state["pinnedModel"] is None
    assert state["pinnedFailCount"] == 0
    assert state["currentDefault"] == MODEL_B
    assert state["lastSwitchReason"] == "pinned_auto_unlock_switch"


def test_scenario_16_unpin_returns_to_auto_and_reevaluates(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(
        module,
        models_cfg,
        current=MODEL_B,
        mode="PINNED",
        pinned=MODEL_B,
        pinned_fail_count=2,
    )
    set_model(module, state, MODEL_A, 1, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))
    set_model(module, state, MODEL_B, 2, module.STATUS_AVAILABLE, success=3, last_probe_at=iso_ago(module, 60))

    monkeypatch.setattr(
        module,
        "detect_models",
        lambda _models_cfg, _state: detection_results(
            models_cfg,
            {
                MODEL_A: {"ok": True, "observation": "probe_success"},
                MODEL_B: {"ok": True, "observation": "probe_success"},
            },
        ),
    )
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    rc = module.handle_unpin(state, models_cfg, dry_run=True)

    assert rc == 0
    assert state["mode"] == "AUTO"
    assert state["pinnedModel"] is None
    assert state["pinnedFailCount"] == 0
    assert state["currentDefault"] == MODEL_A
    assert state["lastSwitchReason"] == "unpin_switch"


def test_scenario_17_unpin_is_noop_when_already_auto(monkeypatch):
    module = load_module()
    models_cfg = base_models()
    state = build_state(module, models_cfg, current=MODEL_A, mode="AUTO")
    before = deepcopy(state)
    calls = []

    monkeypatch.setattr(module, "notify_already_auto", lambda: calls.append("already_auto"))
    monkeypatch.setattr(module, "save_json", lambda *args, **kwargs: None)

    rc = module.handle_unpin(state, models_cfg, dry_run=True)

    assert rc == 0
    assert calls == ["already_auto"]
    assert state == before


def test_scenario_18_load_models_success_path(monkeypatch, tmp_path):
    module = load_module()
    models_cfg = base_models()
    configure_temp_env(monkeypatch, module, tmp_path, models_cfg)

    loaded = module.load_models()

    assert loaded == models_cfg


def test_scenario_19_main_sends_fatal_error_for_missing_or_malformed_models_json(monkeypatch, tmp_path):
    missing_module = load_module()
    configure_temp_env(monkeypatch, missing_module, tmp_path / "missing", base_models(), write_models=False)
    missing_calls = []
    monkeypatch.setattr(missing_module, "notify_fatal_error", lambda err: missing_calls.append(str(err)))
    monkeypatch.setattr(sys, "argv", ["model_failover.py"])

    rc_missing = missing_module.main()

    assert rc_missing == 1
    assert len(missing_calls) == 1

    malformed_module = load_module()
    configure_temp_env(monkeypatch, malformed_module, tmp_path / "malformed", base_models())
    malformed_module.MODELS_JSON.write_text("{ bad json", encoding="utf-8")
    malformed_calls = []
    monkeypatch.setattr(malformed_module, "notify_fatal_error", lambda err: malformed_calls.append(str(err)))
    monkeypatch.setattr(sys, "argv", ["model_failover.py"])

    rc_malformed = malformed_module.main()

    assert rc_malformed == 1
    assert len(malformed_calls) == 1
