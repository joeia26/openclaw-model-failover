#!/usr/bin/env python3
"""
Model Failover
Multi-model priority-based automatic failover with explicit model pinning.

Usage:
    python3 model_failover.py                  # cron: AUTO mode probe + switch
    python3 model_failover.py --pin <model_id>  # Skill: enter PINNED mode
    python3 model_failover.py --unpin           # Skill: unlock and return to AUTO
    python3 model_failover.py --dry-run         # Probe and evaluate only; do not modify configuration

See README.md and docs/test-scenarios.md for behavior details.
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --- Path constants ---
BASE_DIR = Path(__file__).resolve().parent
MODELS_JSON = BASE_DIR / 'models.json'
NOTIFICATION_CONFIG_JSON = BASE_DIR / 'notification.json'
STATE_PATH = BASE_DIR / 'model-failover-state.json'
LOG_PATH = BASE_DIR / 'model-failover.log'
CHANGELOG_PATH = Path(os.environ.get('MODEL_FAILOVER_CHANGELOG_PATH', BASE_DIR / 'model-failover-changelog.md')).expanduser()
CONFIG_PATH = Path(os.environ.get('OPENCLAW_CONFIG_PATH', '~/.openclaw/openclaw.json')).expanduser()
SESSIONS_ROOT = Path(os.environ.get('OPENCLAW_AGENTS_DIR', '~/.openclaw/agents')).expanduser()

TZ = timezone(timedelta(hours=8))
CHECK_TIMEOUT = 10

DEFAULT_NOTIFICATION_CONFIG = {
    'active_channel': 'feishu',
    'channels': {
        'feishu': {
            'channel': 'feishu',
            'account': 'default',
            'target': '',
        },
        'weixin': {
            'channel': 'openclaw-weixin',
            'account': '',
            'target': '',
        },
    },
}
NOTIFY_RETRIES = 3
NOTIFY_RETRY_DELAY = 6

NOTIFY_COOLDOWN = {
    'pinned_model_warn': 180,
    'fatal_error': 1800,
}

STATUS_AVAILABLE = 'available'
STATUS_STANDBY = 'standby'
STATUS_UNAVAILABLE = 'unavailable'
SUCCESS_FOR_STANDBY = 1
SUCCESS_FOR_AVAILABLE = 3
FAIL_FOR_UNAVAILABLE = 2
PINNED_AUTO_UNLOCK = 5
RECENT_SESSION_WINDOW_SEC = 600
STABLE_AVAILABLE_PROBE_INTERVAL_SEC = 1800
SWITCH_TARGET_FRESHNESS_SEC = 360

# --- Global dry-run flag ---
_DRY_RUN = False


class DuplicatePriorityError(RuntimeError):
    """Duplicate priority is a startup configuration error; exit directly without sending fatal_error."""


# --- Logging ---
def now():
    return datetime.now(TZ)


def iso_now():
    return now().isoformat()


def log(msg):
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    ts = now().strftime('%Y-%m-%d %H:%M:%S %z')
    with LOG_PATH.open('a', encoding='utf-8') as f:
        f.write(f'[{ts}] {msg}\n')


def log_info(msg):
    log(f'INFO: {msg}')


def log_warn(msg):
    log(f'WARN: {msg}')


def log_error(msg):
    log(f'ERROR: {msg}')


# --- JSON utilities ---
def load_json(path, default=None):
    if not path.exists():
        return default
    try:
        with path.open('r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        log_error(f'Failed to load {path}: {e}')
        return default


def save_json(path, data):
    """Atomically write a JSON file; skip writes in dry-run mode (#1 fix)"""
    if _DRY_RUN:
        log_info(f'[DRY-RUN] skip save_json: {path}')
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


# --- Model configuration ---
def load_models():
    data = load_json(MODELS_JSON)
    if not data or 'models' not in data:
        raise RuntimeError(f'models.json does not exist or is malformed: {MODELS_JSON}')
    models = data['models']
    seen_priorities = {}
    for m in models:
        pr = m.get('priority')
        if pr in seen_priorities:
            prev = seen_priorities[pr]
            raise DuplicatePriorityError(
                f'models.json configuration error: priority={pr} is duplicated; model {prev} conflicts with {m.get("id", "")} '
            )
        seen_priorities[pr] = m.get('id', '')
    return sorted(models, key=lambda m: m['priority'])


def load_notification_config():
    cfg = load_json(NOTIFICATION_CONFIG_JSON, {})
    if not isinstance(cfg, dict):
        raise RuntimeError(f'notification.json is malformed: {NOTIFICATION_CONFIG_JSON}')

    merged = json.loads(json.dumps(DEFAULT_NOTIFICATION_CONFIG))
    merged.update({k: v for k, v in cfg.items() if v is not None and k != 'channels'})

    cfg_channels = cfg.get('channels') or {}
    if not isinstance(cfg_channels, dict):
        raise RuntimeError('notification.json configuration error: channels must be an object')

    merged_channels = merged['channels']
    for name, item in cfg_channels.items():
        if name not in merged_channels:
            merged_channels[name] = {}
        if item is None:
            continue
        if not isinstance(item, dict):
            raise RuntimeError(f'notification.json configuration error: channels.{name} must be an object')
        merged_channels[name].update({k: v for k, v in item.items() if v is not None})

    active_channel = (merged.get('active_channel') or '').strip()
    if active_channel not in merged_channels:
        raise RuntimeError(
            f'notification.json configuration error: active_channel={active_channel!r} is not defined in channels'
        )

    active_cfg = merged_channels.get(active_channel) or {}
    channel = (active_cfg.get('channel') or '').strip()
    account = (active_cfg.get('account') or '').strip()
    target = (active_cfg.get('target') or '').strip()

    if channel not in {'feishu', 'openclaw-weixin'}:
        raise RuntimeError(
            f'notification.json configuration error: channel={channel!r}; only feishu / openclaw-weixin are currently supported'
        )
    if not account:
        raise RuntimeError('notification.json configuration error: account must not be empty')

    return {
        'active_channel': active_channel,
        'channel': channel,
        'account': account,
        'target': target,
        'channels': merged_channels,
    }


# --- OpenClaw probe-style checks ---

def _load_openclaw_providers():
    """Read providers configuration from openclaw.json"""
    cfg = load_json(CONFIG_PATH, {})
    return (cfg.get('models') or {}).get('providers') or {}


def _probe_openclaw_single(model_cfg):
    """
    Use curl to send a POST request and check model health, matching openclaw probe logic.

    Check method:
      1. Send a POST request to the model endpoint (/messages or /chat/completions)
      2. Include the "Reply with OK. Do not use tools." prompt in the request body
      3. Check the HTTP status code and the error field in the response body

    Key differences from the original openclaw probe:
      - The original relies on whether pi-agent-core throws; HTTP 503 may be swallowed and misreported as ok
      - This version checks HTTP status and the response body's error field directly, so failures are reported correctly
      - curl is used instead of urllib to avoid Cloudflare SSL fingerprint blocking
    """
    provider_name = model_cfg.get('provider', '')
    model_id = model_cfg.get('id', '')

    providers = _load_openclaw_providers()
    p = providers.get(provider_name, {})
    if not isinstance(p, dict):
        return False, f'openclaw: provider {provider_name} not found'

    api_key = p.get('apiKey', '') or p.get('api_key', '')
    base_url = p.get('baseUrl', '') or p.get('base_url', '')
    api_format = p.get('api', '')

    if not api_key:
        return False, f'openclaw: no apiKey for {provider_name}'
    if not base_url:
        return False, f'openclaw: no baseUrl for {provider_name}'

    # Build endpoint
    # Compatibility: openclaw probe automatically appends /v1 to baseUrl,
    # so append /v1 when baseUrl does not include it to avoid wrong-path HTML responses
    base_for_request = base_url.rstrip('/')
    if not base_for_request.endswith('/v1'):
        base_for_request = f'{base_for_request}/v1'
    if api_format == 'anthropic-messages':
        endpoint = f'{base_for_request}/messages'
        headers = {
            'Content-Type': 'application/json',
            'x-api-key': api_key,
            'anthropic-version': '2023-06-01',
        }
        body = {
            'model': model_id.split('/')[-1],
            'messages': [{'role': 'user', 'content': 'Reply with OK. Do not use tools.'}],
            'max_tokens': 8,
        }
    else:
        # openai-completions or default
        endpoint = f'{base_for_request}/chat/completions'
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {api_key}',
        }
        body = {
            'model': model_id.split('/')[-1],
            'messages': [{'role': 'user', 'content': 'Reply with OK. Do not use tools.'}],
            'max_tokens': 8,
        }

    # Send request with curl to avoid urllib SSL fingerprint blocking by Cloudflare
    header_args = []
    for k, v in headers.items():
        header_args += ['-H', f'{k}: {v}']
    curl_cmd = ['curl', '-s', '-w', '\n%{http_code}', endpoint] + header_args + [
        '-d', json.dumps(body),
        '--max-time', str(CHECK_TIMEOUT),
        '--ssl-no-revoke',
    ]
    curl_result = subprocess.run(curl_cmd, capture_output=True, text=True, timeout=CHECK_TIMEOUT + 5)
    if curl_result.returncode != 0:
        err_detail = (curl_result.stderr or curl_result.stdout or '').strip()
        return False, f'openclaw: curl error (code {curl_result.returncode}): {err_detail or "unknown"}'
    try:
        output = curl_result.stdout or ''
        lines = output.rstrip().split('\n')
        code_str = lines[-1]
        resp_body = '\n'.join(lines[:-1])
        try:
            status = int(code_str)
        except ValueError:
            return False, f'openclaw: invalid HTTP status from curl'
    except subprocess.TimeoutExpired:
        return False, f'openclaw: timeout'
    except Exception as e:
        return False, f'openclaw: curl error {e}'

    # Non-2xx HTTP status means failure
    if status < 200 or status >= 300:
        err_msg = ''
        if resp_body:
            try:
                data = json.loads(resp_body)
                if isinstance(data, dict) and 'error' in data:
                    err = data['error']
                    err_msg = err.get('message', '') if isinstance(err, dict) else str(err)
                elif isinstance(data, dict) and data.get('type') == 'error':
                    err = data.get('error', {})
                    err_msg = err.get('message', '') if isinstance(err, dict) else str(err)
            except json.JSONDecodeError:
                pass
        if err_msg:
            return False, f'openclaw HTTP {status}: {err_msg}'
        return False, f'openclaw HTTP {status}'

    # HTTP 200: check whether the body contains an API error or is not JSON, such as server-returned HTML
    if resp_body:
        # Check whether the server returned non-JSON content, such as HTML or a login page
        stripped = resp_body.strip()
        if not stripped.startswith('{'):
            return False, f'openclaw: non-JSON response (server returned HTML/login page?)'
        try:
            data = json.loads(resp_body)
            if isinstance(data, dict):
                if 'error' in data:
                    err = data['error']
                    msg = err.get('message', '') if isinstance(err, dict) else str(err)
                    return False, f'openclaw API error: {msg}'
                if data.get('type') == 'error':
                    err = data.get('error', {})
                    msg = err.get('message', '') if isinstance(err, dict) else str(err)
                    return False, f'openclaw API error: {msg}'
        except json.JSONDecodeError:
            return False, f'openclaw: invalid response body'

    return True, f'openclaw probe ok (HTTP {status})'


# --- Session call record scanning; skip probe when active within 600 seconds ---
_SESSIONS_SCAN_CACHE = None
_SESSIONS_SCAN_AT = None
_SESSIONS_SCAN_TTL = 60  # Cache scan results for this many seconds to avoid scanning every time

def _get_recent_session_call(model_id, max_age_sec=600):
    """
    Scan all session JSONL files and find the timestamp in milliseconds of the model's latest successful call.
    If an active call exists within the last max_age_sec seconds, the model is in use and considered directly usable, so probing is skipped.
    """
    global _SESSIONS_SCAN_CACHE, _SESSIONS_SCAN_AT
    now_ms = int(time.time() * 1000)

    # Cache: do not scan again within 60 seconds
    if _SESSIONS_SCAN_CACHE is not None and _SESSIONS_SCAN_AT is not None:
        if (now_ms - _SESSIONS_SCAN_AT) < _SESSIONS_SCAN_TTL * 1000:
            last_call = _SESSIONS_SCAN_CACHE.get(model_id)
            if last_call and (now_ms - last_call) < max_age_sec * 1000:
                return last_call
            return None

    # Execute scan
    last_calls = {}  # model_id -> timestamp_ms
    if not SESSIONS_ROOT.exists():
        _SESSIONS_SCAN_CACHE = {}
        _SESSIONS_SCAN_AT = now_ms
        return None

    try:
        for agent_dir in SESSIONS_ROOT.iterdir():
            sessions_dir = agent_dir / 'sessions'
            if not sessions_dir.is_dir():
                continue
            for jsonl_file in sessions_dir.glob('*.jsonl'):
                if jsonl_file.name.startswith('.'):
                    continue
                try:
                    with open(jsonl_file, encoding='utf-8') as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                obj = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if obj.get('type') != 'message':
                                continue
                            msg = obj.get('message', {})
                            if msg.get('role') != 'assistant':
                                continue
                            p = msg.get('provider') or obj.get('provider')
                            mod = msg.get('model') or obj.get('model')
                            ts = msg.get('timestamp') or obj.get('timestamp')
                            if not p or not ts:
                                continue
                            mid = f'{p}/{mod}' if mod else p
                            # Convert timestamp
                            try:
                                if isinstance(ts, str):
                                    ts_ms = int(datetime.fromisoformat(
                                        ts.replace('Z', '+00:00')
                                    ).timestamp() * 1000)
                                else:
                                    ts_ms = int(ts)
                            except (ValueError, TypeError, OSError):
                                continue
                            prev = last_calls.get(mid, 0)
                            if ts_ms > prev:
                                last_calls[mid] = ts_ms
                except (OSError, IOError, PermissionError):
                    continue
    except Exception:
        _SESSIONS_SCAN_CACHE = {}
        _SESSIONS_SCAN_AT = now_ms
        return None

    _SESSIONS_SCAN_CACHE = last_calls
    _SESSIONS_SCAN_AT = now_ms

    last_call = last_calls.get(model_id)
    if last_call and (now_ms - last_call) < max_age_sec * 1000:
        return last_call
    return None


def detect_models(models_cfg, state):
    """Check availability for all models.

    Rules:
      - available + recent successful session -> skip probe
      - stable available + recent lastProbeAt -> skip probe within 30 minutes
      - all other cases run a real probe
      - no generic probe-result cache is used
    """
    results = []
    state['lastCheckAt'] = iso_now()

    for m in models_cfg:
        mc = state.get('models', {}).get(m['id'], {})
        current_status = mc.get('status', STATUS_UNAVAILABLE)
        session_recent = _get_recent_session_call(m['id'], RECENT_SESSION_WINDOW_SEC)
        if current_status == STATUS_AVAILABLE and session_recent:
            ok, msg, observation = True, '(session active)', 'session_success'
            log_info(f'probe {m["id"]}: OK (session active, last call {session_recent})')
            results.append((m, ok, msg, observation))
            continue

        if _is_stable_available(mc) and _probe_is_recent(mc, STABLE_AVAILABLE_PROBE_INTERVAL_SEC):
            ok, msg, observation = None, '(stable available, skip probe)', 'stable_skip'
            log_info(f'probe {m["id"]}: SKIP (stable available, recent probe)')
            results.append((m, ok, msg, observation))
            continue

        ok, msg = _probe_openclaw_single(m)
        _update_model_health_cache(state, m['id'], ok)
        observation = 'probe_success' if ok else 'probe_failure'
        log_info(f'probe {m["id"]}: {"OK" if ok else "FAIL"} ({msg})')
        results.append((m, ok, msg, observation))

    return results


def _update_model_health_cache(state, model_id, is_healthy):
    """Update counters and status according to the public behavior rules."""
    if model_id not in state['models']:
        state['models'][model_id] = {
            'successCount': 0,
            'failCount': 0,
            'status': STATUS_UNAVAILABLE,
            'lastProbeAt': None,
        }
    mc = state['models'][model_id]
    current_status = mc.get('status', STATUS_UNAVAILABLE)
    if is_healthy:
        mc['successCount'] += 1
        mc['failCount'] = 0
    else:
        mc['failCount'] += 1
        if mc['failCount'] >= FAIL_FOR_UNAVAILABLE:
            mc['successCount'] = 0
    mc['status'] = _compute_status(current_status, mc['successCount'], mc['failCount'])
    mc['lastProbeAt'] = iso_now()


# --- Counters/status ---
def _parse_iso_dt(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def _get_model_probe_at(mc):
    return mc.get('lastProbeAt')


def _probe_is_recent(mc, max_age_sec):
    last_probe = _parse_iso_dt(_get_model_probe_at(mc))
    if not last_probe:
        return False
    return (now() - last_probe).total_seconds() <= max_age_sec


def _is_stable_available(mc):
    return (
        mc.get('status') == STATUS_AVAILABLE
        and mc.get('failCount', 0) == 0
        and mc.get('successCount', 0) >= SUCCESS_FOR_AVAILABLE
    )


def _compute_status(current_status, successCount, failCount):
    """
    Compute the next status from current status and counters.

    State transition rules:
      - failCount >= 2 -> unavailable; degrade only after two consecutive failures
      - successCount >= 3 -> available; available only after three consecutive successes
      - successCount 1~2 -> standby; still warming up
      - failCount = 1 -> keep current_status and leave successCount unchanged
    """
    if failCount >= FAIL_FOR_UNAVAILABLE:
        return STATUS_UNAVAILABLE
    elif failCount == 1:
        return current_status
    elif successCount >= SUCCESS_FOR_AVAILABLE:
        return STATUS_AVAILABLE
    elif successCount >= SUCCESS_FOR_STANDBY:
        return STATUS_STANDBY
    else:
        # When failCount=0 and successCount=0: keep current status
        return current_status


def update_model_counters(state, model_id, is_healthy):
    """Update counters, compute status, and write to state. Return the computed status; write-only, no duplicate update."""
    if model_id not in state['models']:
        state['models'][model_id] = {
            'successCount': 0,
            'failCount': 0,
            'status': STATUS_UNAVAILABLE,
        }

    mc = state['models'][model_id]
    current_status = mc.get('status', STATUS_UNAVAILABLE)
    if is_healthy:
        mc['successCount'] += 1
        mc['failCount'] = 0
    else:
        mc['failCount'] += 1
        if mc['failCount'] >= FAIL_FOR_UNAVAILABLE:
            mc['successCount'] = 0

    mc['status'] = _compute_status(current_status, mc['successCount'], mc['failCount'])
    return mc['status']


# --- State management ---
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


def _build_model_state_from_legacy_fields(state, models_cfg, current_default):
    models = {m['id']: _new_model_state(m['priority']) for m in models_cfg}

    if current_default and current_default in models:
        primary_id = state.get('configuredPrimary', '')
        fallback_id = state.get('configuredFallback', '')
        if current_default == primary_id:
            success = state.get('primaryConsecutiveSuccesses', 0)
        elif current_default == fallback_id:
            success = state.get('fallbackConsecutiveSuccesses', 0)
        else:
            success = 0
        models[current_default]['successCount'] = success
        if success >= SUCCESS_FOR_AVAILABLE:
            models[current_default]['status'] = STATUS_AVAILABLE
        elif success >= SUCCESS_FOR_STANDBY:
            models[current_default]['status'] = STATUS_STANDBY

    return models


def _normalize_state(state, models_cfg):
    if not isinstance(state, dict):
        return init_state(models_cfg)

    valid_ids = {m['id'] for m in models_cfg}
    current_default = state.get('currentDefault') or state.get('current_default')
    if current_default not in valid_ids:
        current_default = models_cfg[0]['id'] if models_cfg else None

    raw_models = state.get('models')
    if isinstance(raw_models, dict):
        models = {
            m['id']: _normalize_model_runtime_fields(raw_models.get(m['id'], {}), m['priority'])
            for m in models_cfg
        }
    else:
        models = _build_model_state_from_legacy_fields(state, models_cfg, current_default)

    any_available = any(info.get('status') == STATUS_AVAILABLE for info in models.values())
    normalized = {
        'mode': _normalize_mode(state.get('mode')),
        'pinnedModel': state.get('pinnedModel'),
        'currentDefault': current_default,
        'lastCheckAt': state.get('lastCheckAt'),
        'lastSwitchAt': state.get('lastSwitchAt'),
        'lastSwitchReason': state.get('lastSwitchReason'),
        'pinnedFailCount': state.get('pinnedFailCount', 0),
        'autoRestore': state.get('autoRestore', True),
        'hasSeenAvailable': state.get('hasSeenAvailable', any_available),
        'lastAnyAvailable': state.get('lastAnyAvailable', any_available),
        'models': models,
    }
    for key in ('lastNotifyType', 'lastNotifyAt', 'lastNotifyResult'):
        if key in state:
            normalized[key] = state[key]
    return normalized


def ensure_state(models_cfg):
    state = load_json(STATE_PATH)
    if state is None:
        return init_state(models_cfg)
    return _normalize_state(state, models_cfg)


def init_state(models_cfg):
    models = {m['id']: _new_model_state(m['priority']) for m in models_cfg}

    cfg = load_json(CONFIG_PATH, {})
    current = (((cfg.get('agents') or {}).get('defaults') or {}).get('model') or {}).get('primary')
    if not current and models_cfg:
        current = models_cfg[0]['id']

    return {
        'mode': 'AUTO',
        'pinnedModel': None,
        'currentDefault': current,
        'lastCheckAt': None,
        'lastSwitchAt': None,
        'lastSwitchReason': None,
        'pinnedFailCount': 0,
        'autoRestore': True,
        'hasSeenAvailable': False,
        'lastAnyAvailable': False,
        'models': models,
    }


# --- Notifications ---
def _notify_once(text):
    notify_cfg = load_notification_config()
    cmd = [
        'openclaw', 'message', 'send',
        '--channel', notify_cfg['channel'],
        '--account', notify_cfg['account'],
        '--message', text,
        '--json'
    ]
    if notify_cfg.get('target'):
        cmd.extend(['--target', notify_cfg['target']])
    try:
        res = subprocess.run(cmd, text=True, capture_output=True, check=False)
        if res.returncode == 0:
            return True, res.stdout.strip()[:500]
        return False, (res.stderr or res.stdout or f'exit {res.returncode}').strip()[:500]
    except Exception as e:
        return False, str(e)


def notify(text):
    last = None
    for attempt in range(1, NOTIFY_RETRIES + 1):
        ok, res = _notify_once(text)
        last = (ok, res)
        log(f'notify attempt={attempt} ok={ok} res={res[:200]}')
        if ok:
            return ok, res
        if attempt < NOTIFY_RETRIES:
            time.sleep(NOTIFY_RETRY_DELAY)
    return last


def should_cool_down(state, notify_type):
    if notify_type not in NOTIFY_COOLDOWN:
        return False
    cd = NOTIFY_COOLDOWN[notify_type]
    lt = state.get('lastNotifyType')
    la = state.get('lastNotifyAt')
    if lt != notify_type or not la:
        return False
    try:
        return now() < datetime.fromisoformat(la) + timedelta(seconds=cd)
    except Exception:
        return False


def record_notify(state, notify_type, notify_result=None):
    state['lastNotifyType'] = notify_type
    state['lastNotifyAt'] = iso_now()
    if notify_result is not None:
        state['lastNotifyResult'] = notify_result


def _short(model_id):
    return model_id.split('/')[-1] if '/' in model_id else model_id


def notify_switching(from_model, to_model, reason=''):
    text = f'Switching model from {_short(from_model)} to {_short(to_model)}'
    if reason:
        text += f' (reason: {reason})'
    return notify(text)


def notify_switched(to_model, mode_label='AUTO mode'):
    return notify(f'Switched to {_short(to_model)} ({mode_label})')


def notify_all_down(models_status):
    lines = []
    for mid, info in sorted(models_status.items(), key=lambda x: x[1].get('priority', 99)):
        lines.append(f'  {_short(mid)}: {info["status"]}')
    text = f'All models are unavailable!\n' + '\n'.join(lines) + f'\nTime: {now().strftime("%Y-%m-%d %H:%M")}'
    return notify(text)


def notify_fatal_error(err):
    return notify(f'model-failover script failed: {str(err)[:200]}\nTime: {now().strftime("%Y-%m-%d %H:%M")}')


def notify_pinned_warn(model_id):
    return notify(f'Pinned model {_short(model_id)} is unavailable; if it remains unavailable, the script will automatically return to AUTO mode\nTime: {now().strftime("%Y-%m-%d %H:%M")}')


def notify_pinned_auto_unlock(unlock_model, target_model):
    return notify(f'Pinned model {_short(unlock_model)} has been unavailable consecutively; automatically returning to AUTO mode and switching to {_short(target_model)}')


def notify_pinned_auto_unlock_done(target_model, mode_label='automatic switching mode'):
    return notify(f'Automatically unlocked; currently using {_short(target_model)} ({mode_label})')


def notify_pin_rejected(model_id):
    return notify(f'Model {_short(model_id)} is currently unavailable and cannot be pinned')


def notify_pin_current(model_id):
    return notify(f'Pinned to {_short(model_id)} (automatic switching disabled)')


def notify_already_auto():
    return notify('Already in automatic switching mode')


def notify_unpin_switching():
    return notify('Unlocking and returning to automatic switching mode')


# --- Configuration operations ---
def get_default_model(cfg):
    return (((cfg.get('agents') or {}).get('defaults') or {}).get('model') or {}).get('primary')


def set_default_model(cfg, model):
    cfg.setdefault('agents', {}).setdefault('defaults', {}).setdefault('model', {})['primary'] = model


def backup_config():
    date = now().strftime('%Y%m%d')
    existing = sorted(CONFIG_PATH.parent.glob(f'{CONFIG_PATH.name}.{date}.*.bak'))
    seq = len(existing) + 1
    bak = CONFIG_PATH.parent / f'{CONFIG_PATH.name}.{date}.{seq:03d}.bak'
    bak.write_bytes(CONFIG_PATH.read_bytes())
    return str(bak)


def changelog(action_type, reason, content, rollback):
    CHANGELOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    entry = (
        f"\n## {now().strftime('%Y-%m-%d %H:%M')}\n\n"
        f"### Modified file: `{CONFIG_PATH}`\n\n"
        f"- **Action type**: {action_type}\n"
        f"- **Reason**: {reason}\n"
        f"- **Change**: {content}\n"
        f"- **Actor**: model-failover\n"
        f"- **Rollback**: {rollback}\n"
    )
    with CHANGELOG_PATH.open('a', encoding='utf-8') as f:
        f.write(entry)


def do_switch(state, target_model, reason):
    cfg = load_json(CONFIG_PATH, {})
    old_model = get_default_model(cfg) or state.get('currentDefault', '')
    bak = backup_config()
    set_default_model(cfg, target_model)
    save_json(CONFIG_PATH, cfg)

    verified = get_default_model(load_json(CONFIG_PATH, {}))
    if verified != target_model:
        bak_cfg = json.loads(Path(bak).read_text(encoding='utf-8'))
        save_json(CONFIG_PATH, bak_cfg)
        raise RuntimeError(f'config verification failed after write; rolled back')

    changelog('modify/backup', reason, f'Default model changed from {old_model} to {target_model}',
              f'cp {bak} {CONFIG_PATH}')
    return bak, old_model


# --- Helper functions ---
def find_best_available(model_statuses):
    """Select the highest-priority available model; return None if none exists"""
    candidates = []
    for mid, info in model_statuses.items():
        if info['status'] == STATUS_AVAILABLE:
            candidates.append((info['priority'], mid))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def observe_available_models(state, model_statuses):
    """Record whether any available model exists in this run and determine whether an ALL_DOWN edge occurred."""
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


def _target_is_fresh(model_id, state):
    if _get_recent_session_call(model_id, RECENT_SESSION_WINDOW_SEC):
        return True
    mc = state.get('models', {}).get(model_id, {})
    return _probe_is_recent(mc, SWITCH_TARGET_FRESHNESS_SEC)


def _force_probe_target(model_cfg, state):
    ok, msg = _probe_openclaw_single(model_cfg)
    _update_model_health_cache(state, model_cfg['id'], ok)
    log_info(f'force-probe {model_cfg["id"]}: {"OK" if ok else "FAIL"} ({msg})')
    return ok, msg


def _select_fresh_target(candidate_ids, models_cfg, state, model_statuses=None):
    cfg_by_id = {m['id']: m for m in models_cfg}
    for model_id in candidate_ids:
        if _target_is_fresh(model_id, state):
            return model_id
        model_cfg = cfg_by_id.get(model_id)
        if not model_cfg:
            continue
        ok, _ = _force_probe_target(model_cfg, state)
        if model_statuses is not None and model_id in model_statuses:
            model_statuses[model_id]['status'] = state['models'].get(model_id, {}).get('status', STATUS_UNAVAILABLE)
            model_statuses[model_id]['healthy'] = ok
            model_statuses[model_id]['observation'] = 'probe_success' if ok else 'probe_failure'
        if ok:
            return model_id
    return None


def build_model_statuses(state, models_cfg, detection_results):
    """
    Build the model_statuses dictionary from detection_results.
    Counters have already been updated in detect_models() -> _update_model_health_cache();
    this only reads the current status from state and does not update counters again.
    """
    ms = {}
    for mc, ok, detail, observation in detection_results:
        mid = mc['id']
        mc_state = state['models'].get(mid, {})
        status = mc_state.get('status', STATUS_UNAVAILABLE)
        ms[mid] = {
            'status': status,
            'priority': mc['priority'],
            'healthy': _observation_to_health(observation, ok),
            'detail': detail,
            'observation': observation,
        }
        state['models'].setdefault(mid, {})['priority'] = mc['priority']
    return ms


def reconcile_state_config(state):
    """
    #5: State and Config are inconsistent -> update state from config.
    Aligns state with the live OpenClaw config when they diverge.
    """
    cfg = load_json(CONFIG_PATH, {})
    cfg_model = get_default_model(cfg)
    if not cfg_model:
        return state, False
    st_model = state.get('currentDefault')
    if st_model and st_model != cfg_model:
        log_warn(f'reconcile: state currentDefault={st_model} != config={cfg_model}, using config as source of truth')
        state['currentDefault'] = cfg_model
        return state, True
    return state, False


# --- AUTO mode logic ---
def auto_mode(state, models_cfg, detection_results, dry_run=False):
    model_statuses = build_model_statuses(state, models_cfg, detection_results)

    current = state.get('currentDefault')
    current_info = model_statuses.get(current, {})
    current_status = current_info.get('status', STATUS_UNAVAILABLE)
    current_priority = current_info.get('priority', 999) if current else 999
    log_info(f'AUTO: current={current}, models={json.dumps({k: v["status"] for k, v in model_statuses.items()}, ensure_ascii=False)}')

    # Upswitch check
    up_candidates = [
        mid for mid, info in sorted(model_statuses.items(), key=lambda x: x[1]['priority'])
        if info['status'] == STATUS_AVAILABLE and mid != current and info['priority'] < current_priority
    ]
    best_model = _select_fresh_target(up_candidates, models_cfg, state, model_statuses) if up_candidates else None
    if best_model:
        model_statuses[best_model]['status'] = state['models'][best_model].get('status', STATUS_UNAVAILABLE)
        if not dry_run:
            notify_switching(current or 'unknown', best_model, 'Upswitch: higher-priority model is available')
            do_switch(state, best_model, f'AUTO upswitch: {best_model}')
            notify_switched(best_model, 'AUTO mode')
        else:
            log_info(f'[DRY-RUN] upswitch: {current} -> {best_model}')
        state['currentDefault'] = best_model
        state['lastSwitchAt'] = iso_now()
        state['lastSwitchReason'] = 'auto_upcut'
        save_json(STATE_PATH, state)
        return

    # If the current model is not available, switch to the best fresh available model.
    # Do not force-probe lower-priority standby targets while the current model is healthy.
    target_model = None
    if current_status != STATUS_AVAILABLE:
        switch_candidates = [
            mid for mid, info in sorted(model_statuses.items(), key=lambda x: x[1]['priority'])
            if info['status'] == STATUS_AVAILABLE and mid != current
        ]
        target_model = _select_fresh_target(switch_candidates, models_cfg, state, model_statuses) if switch_candidates else None
        if target_model:
            model_statuses[target_model]['status'] = state['models'][target_model].get('status', STATUS_UNAVAILABLE)

    if target_model:
        if not dry_run:
            notify_switching(current or 'unknown', target_model, 'Switch out: current model is not available')
            do_switch(state, target_model, 'AUTO Switch out: current model is not available')
            notify_switched(target_model, 'AUTO mode')
        else:
            log_info(f'[DRY-RUN] switch out: {current} -> {target_model}')
        state['currentDefault'] = target_model
        state['lastSwitchAt'] = iso_now()
        state['lastSwitchReason'] = 'auto_not_available_switch'
        save_json(STATE_PATH, state)
        return

    any_available, should_notify_all_down = observe_available_models(state, model_statuses)
    if not any_available:
        if should_notify_all_down:
            if not dry_run:
                ok2, res2 = notify_all_down(model_statuses)
                if ok2:
                    record_notify(state, 'all_down', res2)
            else:
                log_info('[DRY-RUN] trigger ALL_DOWN')
        log_warn('AUTO: no available models; keeping current model')
        save_json(STATE_PATH, state)
        return

    log_info(f'AUTO: keeping current model {current}')
    save_json(STATE_PATH, state)


# --- PINNED mode logic ---
def pinned_mode(state, models_cfg, detection_results, dry_run=False):
    pinned_model = state.get('pinnedModel')
    if not pinned_model:
        log_warn('PINNED mode but no pinnedModel set, treating as AUTO')
        auto_mode(state, models_cfg, detection_results, dry_run)
        return

    model_statuses = build_model_statuses(state, models_cfg, detection_results)
    pinned_info = model_statuses.get(pinned_model, {})
    observation = pinned_info.get('observation')
    locked_healthy = pinned_info.get('healthy')

    if observation in {'session_success', 'probe_success'}:
        state['pinnedFailCount'] = 0
    elif observation == 'probe_failure':
        state['pinnedFailCount'] = state.get('pinnedFailCount', 0) + 1

    pinned_fc = state['pinnedFailCount']
    log_info(f'PINNED: model={pinned_model}, observation={observation}, healthy={locked_healthy}, pinnedFailCount={pinned_fc}')

    if pinned_fc == 2 and not should_cool_down(state, 'pinned_model_warn'):
        if not dry_run:
            notify_pinned_warn(pinned_model)
            record_notify(state, 'pinned_model_warn')
        else:
            log_info('[DRY-RUN] send PINNED warning notification')

    if pinned_fc >= PINNED_AUTO_UNLOCK:
        log_warn(f'PINNED: pinnedFailCount={pinned_fc}, triggering auto-unlock')
        state['pinnedFailCount'] = 0
        state['mode'] = 'AUTO'
        state['pinnedModel'] = None
        candidate_ids = [
            mid for mid, info in sorted(model_statuses.items(), key=lambda x: x[1]['priority'])
            if info['status'] == STATUS_AVAILABLE
        ]
        best = _select_fresh_target(candidate_ids, models_cfg, state, model_statuses) if candidate_ids else None
        if best:
            model_statuses[best]['status'] = state['models'][best].get('status', STATUS_UNAVAILABLE)
        any_available, should_notify_all_down = observe_available_models(state, model_statuses)

        if not dry_run:
            if best:
                notify_pinned_auto_unlock(pinned_model, best)
                do_switch(state, best, 'PINNED auto-unlock: pinned model unavailable')
                state['currentDefault'] = best
                state['lastSwitchAt'] = iso_now()
                state['lastSwitchReason'] = 'pinned_auto_unlock_switch'
                notify_pinned_auto_unlock_done(best, 'automatic switching mode')
            else:
                if not any_available and should_notify_all_down:
                    ok2, res2 = notify_all_down(model_statuses)
                    if ok2:
                        record_notify(state, 'all_down', res2)
                log_warn('PINNED auto-unlock: no fresh available model; cannot switch')
        else:
            log_info('[DRY-RUN] PINNED auto-unlock')
            if not any_available and should_notify_all_down:
                log_info('[DRY-RUN] PINNED auto-unlock triggers ALL_DOWN')

        save_json(STATE_PATH, state)
        return

    log_info('PINNED: keeping lock; no automatic switch')
    save_json(STATE_PATH, state)


# --- --pin handling ---
def handle_pin(state, models_cfg, model_id, dry_run=False):
    valid_ids = {m['id'] for m in models_cfg}
    if model_id not in valid_ids:
        log_error(f'--pin: unknown model_id: {model_id}')
        notify(f'unknownModel: {model_id}\nAvailable models: {", ".join(valid_ids)}')
        save_json(STATE_PATH, state)  # #7: save state even on rejection
        return 1

    current = state.get('currentDefault')
    if model_id == current:
        detection_results = detect_models(models_cfg, state)
        model_statuses = build_model_statuses(state, models_cfg, detection_results)
        if model_statuses.get(model_id, {}).get('status') != STATUS_AVAILABLE:
            notify_pin_rejected(model_id)
            log_warn(f'--pin: rejected, {model_id} currently unavailable')
            save_json(STATE_PATH, state)
            return 1
        state['mode'] = 'PINNED'
        state['pinnedModel'] = model_id
        state['pinnedFailCount'] = 0
        save_json(STATE_PATH, state)
        if not dry_run:
            notify_pin_current(model_id)
        else:
            log_info('[DRY-RUN] pin current model')
        return 0

    log_info('--pin: running health checks for this run')
    detection_results = detect_models(models_cfg, state)
    model_statuses = build_model_statuses(state, models_cfg, detection_results)
    if model_statuses.get(model_id, {}).get('status') != STATUS_AVAILABLE:
        notify_pin_rejected(model_id)
        log_warn(f'--pin: rejected, {model_id} currently unavailable')
        save_json(STATE_PATH, state)  # #7: save state even on rejection
        return 1
    fresh_target = _select_fresh_target([model_id], models_cfg, state, model_statuses)
    if fresh_target != model_id:
        notify_pin_rejected(model_id)
        log_warn(f'--pin: rejected, {model_id} target is stale and force probe failed')
        save_json(STATE_PATH, state)
        return 1

    if not dry_run:
        notify_switching(current or 'unknown', model_id, 'enter PINNED mode')
        do_switch(state, model_id, f'--pin enter PINNED mode: {model_id}')
        notify_switched(model_id, 'PINNED mode')
    else:
        log_info(f'[DRY-RUN] PIN: {current} -> {model_id}')

    state['mode'] = 'PINNED'
    state['pinnedModel'] = model_id
    state['pinnedFailCount'] = 0
    state['currentDefault'] = model_id
    state['lastSwitchAt'] = iso_now()
    state['lastSwitchReason'] = 'pin'
    save_json(STATE_PATH, state)
    return 0


# --- --unpin handling ---
def handle_unpin(state, models_cfg, dry_run=False):
    if state.get('mode') != 'PINNED':
        log_info('--unpin: already in AUTO mode')
        notify_already_auto()
        save_json(STATE_PATH, state)
        return 0

    state['mode'] = 'AUTO'
    state['pinnedModel'] = None
    state['pinnedFailCount'] = 0

    if not dry_run:
        notify_unpin_switching()
    else:
        log_info('[DRY-RUN] unpin')

    detection_results = detect_models(models_cfg, state)
    model_statuses = build_model_statuses(state, models_cfg, detection_results)

    candidate_ids = [
        mid for mid, info in sorted(model_statuses.items(), key=lambda x: x[1]['priority'])
        if info['status'] == STATUS_AVAILABLE
    ]
    best = _select_fresh_target(candidate_ids, models_cfg, state, model_statuses) if candidate_ids else None
    if best:
        model_statuses[best]['status'] = state['models'][best].get('status', STATUS_UNAVAILABLE)
    any_available, should_notify_all_down = observe_available_models(state, model_statuses)

    if best and best != state.get('currentDefault'):
        if not dry_run:
            do_switch(state, best, '--unpin returned to AUTO and evaluated switch')
            notify_switched(best, 'AUTO mode')
        else:
            log_info(f'[DRY-RUN] switch after unpin: {state.get("currentDefault")} -> {best}')
        state['currentDefault'] = best
        state['lastSwitchAt'] = iso_now()
        state['lastSwitchReason'] = 'unpin_switch'
    else:
        # #4 fix: do not set reason to 'unpin' when no switch happens, to avoid misleading state
        state['lastSwitchAt'] = iso_now()
        state['lastSwitchReason'] = 'unpin_no_change'
        if not any_available and should_notify_all_down:
            if not dry_run:
                ok2, res2 = notify_all_down(model_statuses)
                if ok2:
                    record_notify(state, 'all_down', res2)
            else:
                log_info('[DRY-RUN] --unpin triggers ALL_DOWN')
        log_info(f'--unpin: returned to AUTO; best model={best or "none"}; no switch needed')

    save_json(STATE_PATH, state)
    return 0


# --- Main entrypoint ---
def main():
    dry_run = '--dry-run' in sys.argv
    pin_mode = '--pin' in sys.argv
    unpin_mode = '--unpin' in sys.argv

    # #1 fix: set global dry-run flag
    global _DRY_RUN
    _DRY_RUN = dry_run

    try:
        models_cfg = load_models()
    except DuplicatePriorityError as e:
        log_error(str(e))
        return 1
    except RuntimeError as e:
        log_error(str(e))
        notify_fatal_error(str(e))
        return 1

    state = ensure_state(models_cfg)

    # #5 fix: reconcile state and config consistency
    state, _ = reconcile_state_config(state)

    if unpin_mode:
        return handle_unpin(state, models_cfg, dry_run)

    if pin_mode:
        idx = sys.argv.index('--pin')
        if idx + 1 >= len(sys.argv):
            log_error('--pin requires model_id')
            notify('--pin requires model_id, usage: --pin <model_id>')
            save_json(STATE_PATH, state)
            return 1
        model_id = sys.argv[idx + 1]
        return handle_pin(state, models_cfg, model_id, dry_run)

    # No arguments: cron mode
    detection_results = detect_models(models_cfg, state)
    mode = state.get('mode', 'AUTO')

    if mode == 'PINNED':
        pinned_mode(state, models_cfg, detection_results, dry_run)
    else:
        state['mode'] = 'AUTO'
        auto_mode(state, models_cfg, detection_results, dry_run)

    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        log_error(f'fatal error: {e}')
        import traceback
        log_error(traceback.format_exc())
        try:
            st = load_json(STATE_PATH, {})
            if not should_cool_down(st, 'fatal_error'):
                notify_fatal_error(e)
                record_notify(st, 'fatal_error')
                save_json(STATE_PATH, st)
        except Exception as inner:
            log_error(f'error while notifying fatal failure: {inner}')
        sys.exit(1)
