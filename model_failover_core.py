STATUS_AVAILABLE = 'available'
STATUS_STANDBY = 'standby'
STATUS_UNAVAILABLE = 'unavailable'
SUCCESS_FOR_STANDBY = 1
SUCCESS_FOR_AVAILABLE = 3
FAIL_FOR_UNAVAILABLE = 2


def _new_model_state(priority):
    return {
        'successCount': 0,
        'failCount': 0,
        'status': STATUS_UNAVAILABLE,
        'priority': priority,
        'lastProbeAt': None,
    }


def _normalize_model_runtime_fields(mc, priority):
    if not isinstance(mc, dict):
        mc = {}
    return {
        'successCount': mc.get('successCount', 0),
        'failCount': mc.get('failCount', 0),
        'status': mc.get('status', STATUS_UNAVAILABLE),
        'priority': priority,
        'lastProbeAt': mc.get('lastProbeAt') or mc.get('lastCheckAt'),
    }


def _normalize_mode(mode):
    if mode == 'PINNED':
        return 'PINNED'
    return 'AUTO'


def _compute_status(current_status, successCount, failCount):
    if failCount >= FAIL_FOR_UNAVAILABLE:
        return STATUS_UNAVAILABLE
    if failCount == 1:
        return current_status
    if successCount >= SUCCESS_FOR_AVAILABLE:
        return STATUS_AVAILABLE
    if successCount >= SUCCESS_FOR_STANDBY:
        return STATUS_STANDBY
    return current_status


def find_best_available(model_statuses):
    candidates = []
    for mid, info in model_statuses.items():
        if info['status'] == STATUS_AVAILABLE:
            candidates.append((info['priority'], mid))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def observe_available_models(state, model_statuses):
    any_available = any(info['status'] == STATUS_AVAILABLE for info in model_statuses.values())
    had_any_available = state.get('lastAnyAvailable', False)
    has_seen_available = state.get('hasSeenAvailable', False)
    should_notify_all_down = (not any_available) and has_seen_available and had_any_available

    if any_available:
        state['hasSeenAvailable'] = True
    state['lastAnyAvailable'] = any_available
    return any_available, should_notify_all_down


def _observation_to_health(observation, ok):
    if observation in {'session_success', 'probe_success'}:
        return True
    if observation == 'probe_failure':
        return False
    return None
