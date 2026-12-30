"""Active build tracking, subprocess cancellation, and local socket probing."""

import os
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone

ACTIVE_BUILDS_LOCK = threading.Lock()
ACTIVE_BUILDS = {}


def _kill_proc_tree(proc):
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    try:
        if os.name == 'nt':
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
            )
        else:
            proc.terminate()
            proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _register_build(build_id, metadata=None):
    cancel_event = threading.Event()
    meta = metadata if isinstance(metadata, dict) else {}
    now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    with ACTIVE_BUILDS_LOCK:
        ACTIVE_BUILDS[build_id] = {
            'cancel_event': cancel_event,
            'proc': None,
            'job_id': meta.get('job_id') or None,
            'user_id': meta.get('user_id'),
            'username': str(meta.get('username') or '')[:80],
            'display_name': str(meta.get('display_name') or '')[:80],
            'session_name': str(meta.get('session_name') or '')[:80],
            'engine': str(meta.get('engine') or '')[:40],
            'kernel': str(meta.get('kernel') or 'solidcraft')[:40],
            'model': str(meta.get('model') or '')[:120],
            'started_at': now_iso,
            'started_mono': time.monotonic(),
        }
    return cancel_event


def _set_build_job(build_id, job_id):
    """Record which build session a running build belongs to."""
    if not build_id or not job_id:
        return
    with ACTIVE_BUILDS_LOCK:
        entry = ACTIVE_BUILDS.get(build_id)
        if entry is not None:
            entry['job_id'] = job_id


def _update_build_meta(build_id, **kwargs):
    """Update serializable metadata attached to an active build entry."""
    if not build_id:
        return
    allowed = ('job_id', 'session_name', 'engine', 'kernel', 'model', 'username', 'display_name', 'user_id')
    with ACTIVE_BUILDS_LOCK:
        entry = ACTIVE_BUILDS.get(build_id)
        if entry is None:
            return
        for k, v in kwargs.items():
            if k in allowed and v is not None:
                entry[k] = v


def _list_active_builds():
    """Return a JSON-safe snapshot of currently active builds."""
    now_mono = time.monotonic()
    items = []
    with ACTIVE_BUILDS_LOCK:
        for bid, entry in ACTIVE_BUILDS.items():
            if entry['cancel_event'].is_set():
                continue
            items.append({
                'build_id': bid,
                'job_id': entry.get('job_id') or '',
                'user_id': entry.get('user_id'),
                'username': entry.get('username') or '',
                'display_name': entry.get('display_name') or entry.get('username') or '',
                'session_name': entry.get('session_name') or entry.get('job_id') or '',
                'engine': entry.get('engine') or '',
                'kernel': entry.get('kernel') or 'solidcraft',
                'model': entry.get('model') or '',
                'started_at': entry.get('started_at') or '',
                'elapsed_s': round(max(0.0, now_mono - float(entry.get('started_mono') or now_mono)), 1),
                'has_process': entry.get('proc') is not None,
            })
    items.sort(key=lambda r: r.get('started_at') or '', reverse=True)
    return items


def _active_job_ids(exclude_build_id=None):
    with ACTIVE_BUILDS_LOCK:
        return frozenset(
            entry.get('job_id')
            for bid, entry in ACTIVE_BUILDS.items()
            if bid != exclude_build_id and entry.get('job_id') and not entry['cancel_event'].is_set()
        )


def _set_build_proc(build_id, proc):
    should_kill = False
    with ACTIVE_BUILDS_LOCK:
        entry = ACTIVE_BUILDS.get(build_id)
        if entry is not None:
            entry['proc'] = proc
            should_kill = entry['cancel_event'].is_set()
    if should_kill:
        _kill_proc_tree(proc)


def _stop_active_build(build_id=None):
    procs_to_kill = []
    stopped = 0
    with ACTIVE_BUILDS_LOCK:
        targets = (
            [(build_id, ACTIVE_BUILDS[build_id])]
            if build_id and build_id in ACTIVE_BUILDS
            else list(ACTIVE_BUILDS.items())
        )
        for _, entry in targets:
            entry['job_id'] = None
            entry['cancel_event'].set()
            stopped += 1
            if entry.get('proc') is not None:
                procs_to_kill.append(entry['proc'])
    for proc in procs_to_kill:
        _kill_proc_tree(proc)
    return stopped


def _stop_active_builds_for_job(job_id, exclude_build_id=None):
    """Cancel and detach any active build registered to a single job folder without blocking."""
    if not job_id:
        return 0
    procs_to_kill = []
    stopped = 0
    with ACTIVE_BUILDS_LOCK:
        for bid, entry in ACTIVE_BUILDS.items():
            if bid == exclude_build_id:
                continue
            if entry.get('job_id') == job_id:
                entry['job_id'] = None
                entry['cancel_event'].set()
                stopped += 1
                if entry.get('proc') is not None:
                    procs_to_kill.append(entry['proc'])
    if procs_to_kill:
        def _cleanup_procs():
            for proc in procs_to_kill:
                _kill_proc_tree(proc)
        threading.Thread(target=_cleanup_procs, daemon=True).start()
    return stopped


def _unregister_build(build_id):
    with ACTIVE_BUILDS_LOCK:
        ACTIVE_BUILDS.pop(build_id, None)


def check_socket(host, port, timeout=0.6):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    connected = False
    try:
        res = s.connect_ex((host, port))
        if res == 0:
            connected = True
            if port == 27878:
                try:
                    probe_req = '{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "probe", "version": "1.0"}}}\n'
                    s.sendall(probe_req.encode('utf-8'))
                    resp = s.recv(1024).decode('utf-8', errors='ignore')
                    if 'unauthorized' in resp.lower():
                        connected = False
                except Exception:
                    pass
    except Exception:
        connected = False
    finally:
        s.close()
    return connected
