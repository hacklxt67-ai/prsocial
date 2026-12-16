#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PR.Social Bot PC — Interface Web Locale (FastAPI + Mode HTTP Pur Multi-Comptes)
================================================================================
Permet de gérer plusieurs comptes PR.Social isolés, vérifier la sécurité anti-ban,
explorer la distribution des tâches en direct, et lancer l'exécution en mode HTTP
dans des sous-processus isolés avec logs temps réel.
"""

import os
import sys
import json
import time
import shutil
import random
import re
import threading
import subprocess
import webbrowser
import hashlib
import hmac
import secrets
import time as _time
from concurrent.futures import ThreadPoolExecutor

try:
    import psutil
except ImportError:
    psutil = None
from collections import deque
from typing import Dict, Any, List, Optional

current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel
import uvicorn

from pc_bot.pr_api import PrSocialAPI
from pc_bot.account_orchestrator import (
    DEFAULT_RELAY_EMPTY_PATIENCE,
    DEFAULT_RELAY_SLICE,
    MAX_RELAY_ACCOUNTS,
    check_profile_schedule_eligibility,
    compute_spread_modes,
    get_all_accounts_runtime,
    is_profile_locked,
    is_ram_below_limit,
    probe_proxy_endpoint,
    set_account_runtime_status,
    validate_pc_accounts_safety,
)


def normalize_cookie_value(val: Any) -> str:
    """Convertit un cookie (str, dict ou None) en chaîne nettoyée sans charger Selenium/Pillow."""
    if not val:
        return ""
    if isinstance(val, dict):
        return "; ".join(f"{k}={v}" for k, v in val.items() if v is not None and str(v).strip())
    return str(val).strip()


def _extract_cookie_field_from_paste(raw_value: str, key: str) -> str:
    """Extrait un cookie spécifique (ex: cf_clearance) si l'utilisateur colle une ligne Cookie complète."""
    if not raw_value or not key:
        return ""
    pattern = rf"(?:^|[;\s]){re.escape(key)}=([^;\r\n]+)"
    match = re.search(pattern, str(raw_value))
    if not match:
        return ""
    return match.group(1).strip().strip('"').strip("'")
from termux_bot.multi_account_manager import (
    ACCOUNTS_BASE_DIR,
    clean_token,
    decode_jwt_info,
    load_profiles,
    validate_accounts_safety,
)
from pc_bot.license_manager import UniversalLicenseManager, get_universal_device_id
from pc_bot.client_db import init_client_db, record_client_login, list_client_logins

WEB_UI_PATH = os.environ.get("PR_WEB_UI_PATH") or next((path for path in (
    os.path.join(current_dir, "web_ui", "index.html"),
    os.path.join(parent_dir, "pc_bot", "web_ui", "index.html"),
    os.path.join(getattr(sys, "_MEIPASS", parent_dir), "pc_bot", "web_ui", "index.html"),
) if os.path.isfile(path)), os.path.join(current_dir, "web_ui", "index.html"))

ALL_PLATFORMS = [
    "all", "non_instagram", "instagram", "youtube", "tiktok", "telegram", "twitter",
    "facebook", "quora", "linkedin", "threads", "reddit", "snapchat", "likee",
    "github", "max", "discord", "kick", "twitch", "spotify", "bluesky",
    "rutube", "soundcloud", "jaco", "mastodon", "wechat", "pinterest", "tumblr",
    "vkontakte", "vimeo", "boomplay", "odnoklassniki", "dzen", "snackvideo", "kwai",
    "lemon8", "mixcloud", "reverbnation", "shedevrum", "coub", "audius", "bandcamp",
    "rumble", "bilibili", "niconico", "clapper", "artstation", "vumi", "douyin",
    "kuaishou", "xiaohongshu", "weibo",
]

DESKTOP_UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
]

_worker_log_context = threading.local()


class _WorkerLogStream:
    """Route Android worker output to that worker's live log without hijacking Uvicorn logs."""
    def __init__(self, fallback):
        self.fallback = fallback

    def isatty(self):
        # Android's in-process server is not attached to a terminal. Uvicorn's
        # default formatter probes this before configuring its log handlers.
        return False

    def fileno(self):
        return self.fallback.fileno()

    def writable(self):
        return True

    @property
    def encoding(self):
        return getattr(self.fallback, "encoding", "utf-8")

    @property
    def errors(self):
        return getattr(self.fallback, "errors", "strict")

    def __getattr__(self, name):
        # Preserve the rest of the standard text-stream interface for libraries
        # which inspect stdout beyond write/flush.
        return getattr(self.fallback, name)

    def write(self, value):
        logs = getattr(_worker_log_context, "logs", None)
        if logs is None:
            return self.fallback.write(value)
        pending = getattr(_worker_log_context, "pending", "") + str(value)
        lines = pending.split("\n")
        _worker_log_context.pending = lines.pop()
        for line in lines:
            line = line.rstrip("\r")
            if line:
                logs.append(line)
        return len(value)

    def flush(self):
        logs = getattr(_worker_log_context, "logs", None)
        pending = getattr(_worker_log_context, "pending", "")
        if logs is not None and pending.strip():
            logs.append(pending.strip())
            _worker_log_context.pending = ""
        elif logs is None:
            self.fallback.flush()


if os.environ.get("PR_ANDROID") == "1":
    sys.stdout = _WorkerLogStream(sys.stdout)


def _make_api_for_profile(cfg: Dict[str, Any]) -> PrSocialAPI:
    api = PrSocialAPI(
        token=clean_token(cfg.get("token", "")),
        cf_clearance=(cfg.get("cf_clearance") or "").strip(),
        user_agent=(cfg.get("user_agent") or DESKTOP_UAS[0]),
    )
    proxy = (cfg.get("proxy") or "").strip()
    if proxy:
        api.session.proxies.update({"http": proxy, "https": proxy})
    return api


# ==============================================================================
# GESTIONNAIRE DE WORKERS ISOLÉS (SOUS-PROCESSUS MODE HTTP)
# ==============================================================================
class WorkerManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.sequence_lock = threading.RLock()
        self.sequence_cancel_events = set()
        self.workers: Dict[str, Dict[str, Any]] = {}
        self.relay_lock = threading.Lock()
        self.relay_state: Dict[str, Any] = {"active": False}

    def get_relay_state(self) -> Dict[str, Any]:
        with self.relay_lock:
            st = dict(self.relay_state)
            if isinstance(st.get("profiles"), dict):
                st["profiles"] = {k: dict(v) for k, v in st["profiles"].items()}
            if isinstance(st.get("assigned_modes"), dict):
                st["assigned_modes"] = dict(st["assigned_modes"])
            return st

    def _reader_thread(self, name: str, proc: subprocess.Popen, run_id: str, done_event: threading.Event):
        try:
            if proc.stdout:
                for line in iter(proc.stdout.readline, ""):
                    if not line:
                        break
                    clean_line = line.rstrip("\r\n")
                    if clean_line:
                        if clean_line.startswith("PR_WORKER_SUMMARY:"):
                            try:
                                summary = json.loads(clean_line.split("PR_WORKER_SUMMARY:", 1)[1].strip())
                            except Exception:
                                summary = None
                            with self.lock:
                                w = self.workers.get(name)
                                if w and w.get("run_id") == run_id and isinstance(summary, dict):
                                    w["summary"] = summary
                                    w["logs"].append(
                                        f"[RELAIS] Vague terminée : {summary.get('success_count', 0)} validée(s) ({summary.get('reason', 'ok')})."
                                    )
                            continue
                        with self.lock:
                            w = self.workers.get(name)
                            if w and w.get("run_id") == run_id:
                                w["logs"].append(clean_line)
        except Exception as e:
            with self.lock:
                w = self.workers.get(name)
                if w and w.get("run_id") == run_id:
                    w["logs"].append(f"[WEB-MGR] Erreur lecture logs: {e}")
        finally:
            try:
                rc = proc.wait(timeout=2)
            except Exception:
                rc = proc.poll()
            with self.lock:
                w = self.workers.get(name)
                if w and w.get("run_id") == run_id:
                    w["running"] = False
                    w["returncode"] = rc
                    w["logs"].append(f"[WEB-MGR] Processus arrêté (code={rc}).")
            done_event.set()

    def start_worker(
        self,
        profile_name: str,
        platform_mode: str = "all",
        max_tasks: Optional[int] = None,
        actions: Optional[List[str]] = None,
        worker_index: int = 0,
        worker_total: int = 1,
        empty_patience: int = 0,
        turn_label: str = "",
    ) -> tuple:
        with SESSION_RENEW_LOCK:
            if profile_name in SESSION_RENEW_PENDING:
                return False, f"Le profil [{profile_name}] est en cours de reconnexion."
        profile_dir = os.path.join(ACCOUNTS_BASE_DIR, profile_name)
        with self.lock:
            existing = self.workers.get(profile_name)
            if existing and existing.get("running"):
                return False, f"Le profil [{profile_name}] est déjà en cours d'exécution."
            prev_logs = existing.get("logs") if existing and isinstance(existing.get("logs"), deque) else None
        if os.path.isdir(profile_dir) and is_profile_locked(profile_dir):
            return False, f"Le profil [{profile_name}] est déjà verrouillé par un autre processus actif."

        run_id = secrets.token_hex(8)
        done_event = threading.Event()
        logs = prev_logs if prev_logs is not None else deque(maxlen=400)
        log_base_len = len(logs)

        if os.environ.get("PR_ANDROID") == "1":
            cancel_event = threading.Event()
            with self.lock:
                self.workers[profile_name] = {
                    "run_id": run_id,
                    "done_event": done_event,
                    "proc": None,
                    "engine": None,
                    "cancel_event": cancel_event,
                    "running": True,
                    "mode": platform_mode,
                    "worker_index": worker_index,
                    "worker_total": worker_total,
                    "started_at": time.strftime("%H:%M:%S"),
                    "returncode": None,
                    "summary": None,
                    "log_base_len": log_base_len,
                    "logs": logs,
                }
                tag = f" | {turn_label}" if turn_label else ""
                logs.append(f"[WEB-MGR] Démarrage worker Android [{profile_name}] (mode={platform_mode}{tag})...")
            threading.Thread(
                target=self._run_android_worker,
                args=(profile_name, platform_mode, max_tasks, actions or [], cancel_event, run_id, done_event, worker_index, worker_total, empty_patience),
                name=f"pr-worker-{profile_name}", daemon=True,
            ).start()
            return True, f"Worker [{profile_name}] lancé sur Android."

        cmd = [
            sys.executable,
            "-u",
            os.path.abspath(__file__),
            "--run-worker",
            profile_name,
            "--mode",
            platform_mode,
            "--worker-index",
            str(max(0, int(worker_index))),
            "--worker-total",
            str(max(1, int(worker_total))),
        ]
        worker_creationflags = 0
        if getattr(sys, "frozen", False):
            worker_exe = os.path.join(os.path.dirname(sys.executable), "_worker", "PR_Social_Bot_Worker.exe")
            if not os.path.isfile(worker_exe):
                return False, "Le composant worker manque dans le dossier de l’application. Réinstallez le paquet portable."
            cmd = [
                worker_exe,
                "--run-worker",
                profile_name,
                "--mode",
                platform_mode,
                "--worker-index",
                str(max(0, int(worker_index))),
                "--worker-total",
                str(max(1, int(worker_total))),
            ]
            worker_creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if max_tasks and max_tasks > 0:
            cmd.extend(["--max-tasks", str(max_tasks)])
        if empty_patience and int(empty_patience) > 0:
            cmd.extend(["--empty-patience", str(int(empty_patience))])
        for action in actions or []:
            cmd.extend(["--action", action])

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PR_WEB_WORKER"] = "1"

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else parent_dir,
            env=env,
            bufsize=1,
            creationflags=worker_creationflags,
        )

        with self.lock:
            self.workers[profile_name] = {
                "run_id": run_id,
                "done_event": done_event,
                "proc": proc,
                "running": True,
                "mode": platform_mode,
                "worker_index": worker_index,
                "worker_total": worker_total,
                "started_at": time.strftime("%H:%M:%S"),
                "returncode": None,
                "summary": None,
                "log_base_len": log_base_len,
                "logs": logs,
            }
            tag = f" | {turn_label}" if turn_label else ""
            self.workers[profile_name]["logs"].append(
                f"[WEB-MGR] Démarrage Mode HTTP [{profile_name}] (mode={platform_mode}, slot={worker_index + 1}/{max(1, worker_total)}{tag})..."
            )

        t = threading.Thread(target=self._reader_thread, args=(profile_name, proc, run_id, done_event), daemon=True)
        t.start()
        return True, f"Worker [{profile_name}] lancé en mode HTTP."

    def get_run_id(self, profile_name: str) -> str:
        with self.lock:
            w = self.workers.get(profile_name) or {}
            return str(w.get("run_id") or "")

    def get_worker_summary(self, profile_name: str, run_id: str) -> Dict[str, Any]:
        with self.lock:
            w = self.workers.get(profile_name) or {}
            if run_id and w.get("run_id") != run_id:
                return {"success_count": 0, "reason": "replaced", "returncode": w.get("returncode")}
            summary = w.get("summary")
            if isinstance(summary, dict):
                out = dict(summary)
                out["returncode"] = w.get("returncode")
                return out
            base_len = int(w.get("log_base_len") or 0)
            logs = list(w.get("logs") or [])[base_len:]
            ok_lines = sum(1 for ln in logs if re.search(r"succ[eè]s\s*#", str(ln), re.I))
            rc = w.get("returncode")
            return {
                "success_count": ok_lines,
                "reason": "error" if (rc not in (None, 0) and ok_lines == 0) else "slice_done",
                "returncode": rc,
            }

    def wait_for_worker(
        self,
        profile_name: str,
        run_id: str,
        cancel_event: threading.Event,
        timeout_sec: Optional[float] = None,
    ) -> bool:
        """Attend la fin effective d'une instance exacte (run_id) sauf annulation. Retourne True si terminé."""
        deadline = (time.monotonic() + float(timeout_sec)) if timeout_sec and timeout_sec > 0 else None
        while not cancel_event.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                self.stop_worker(profile_name, abort_sequence=False)
                return False
            with self.lock:
                w = self.workers.get(profile_name)
                if not w or (run_id and w.get("run_id") != run_id):
                    return True
                done_event = w.get("done_event")
                running = bool(w.get("running"))
                proc = w.get("proc")
            if not running:
                return True
            if proc is not None and proc.poll() is not None:
                return True
            wait_step = 0.35
            if deadline is not None:
                wait_step = min(wait_step, max(0.05, deadline - time.monotonic()))
            if isinstance(done_event, threading.Event):
                if done_event.wait(timeout=wait_step):
                    return True
            elif cancel_event.wait(wait_step):
                return False
        return False

    def active_worker_names(self) -> List[str]:
        with self.lock:
            active: List[str] = []
            for name, w in self.workers.items():
                if not w.get("running"):
                    continue
                if os.environ.get("PR_ANDROID") == "1":
                    active.append(name)
                else:
                    proc = w.get("proc")
                    if proc is not None and proc.poll() is None:
                        active.append(name)
                    else:
                        w["running"] = False
            return active

    def _run_android_worker(self, profile_name, mode, max_tasks, actions, cancel_event, run_id: str = "", done_event: Optional[threading.Event] = None, worker_index: int = 0, worker_total: int = 1, empty_patience: int = 0):
        rc = 0
        try:
            engine = _create_http_worker_engine(profile_name, worker_index=worker_index, worker_total=worker_total)
            with self.lock:
                worker = self.workers.get(profile_name)
                if worker and (not run_id or worker.get("run_id") == run_id):
                    worker["engine"] = engine
                    if cancel_event.is_set():
                        engine.stop_requested = True
            engine._web_worker_logs = self.workers[profile_name]["logs"]
            previous = getattr(_worker_log_context, "logs", None)
            _worker_log_context.logs = engine._web_worker_logs
            try:
                engine.run_all(platforms=_platforms_for_mode(mode), max_tasks=max_tasks, actions=actions, max_empty_polls=max(0, int(empty_patience or 0)))
            finally:
                sys.stdout.flush()
                _worker_log_context.logs = previous
                _worker_log_context.pending = ""
                engine.browser_bot.stop_driver()
            summary = getattr(engine, "_last_run_summary", None)
            if isinstance(summary, dict):
                with self.lock:
                    worker = self.workers.get(profile_name)
                    if worker and (not run_id or worker.get("run_id") == run_id):
                        worker["summary"] = summary
            rc = 0
        except Exception as exc:
            rc = 1
            with self.lock:
                worker = self.workers.get(profile_name)
                if worker and (not run_id or worker.get("run_id") == run_id):
                    worker["logs"].append(f"[WEB-MGR] Erreur worker Android: {exc}")
        finally:
            with self.lock:
                worker = self.workers.get(profile_name)
                if worker and (not run_id or worker.get("run_id") == run_id):
                    worker["running"] = False
                    worker["returncode"] = rc
                    worker["engine"] = None
                    worker["logs"].append(f"[WEB-MGR] Worker Android terminé (code={rc}).")
            if done_event is not None:
                done_event.set()

    def stop_worker(self, profile_name: str, abort_sequence: bool = True) -> tuple:
        if abort_sequence:
            with self.sequence_lock:
                for cancel_event in self.sequence_cancel_events:
                    cancel_event.set()
            with self.relay_lock:
                self.relay_state["active"] = False
                self.relay_state["pause_remaining_sec"] = 0
        with self.lock:
            w = self.workers.get(profile_name)
            if not w or not w.get("running"):
                return False, f"Aucun worker actif pour [{profile_name}]."
            if os.environ.get("PR_ANDROID") == "1":
                w["cancel_event"].set()
                if w.get("engine") is not None:
                    w["engine"].stop_requested = True
                w["logs"].append("[WEB-MGR] Arrêt demandé au worker Android.")
                return True, f"Arrêt demandé pour [{profile_name}]."
            proc = w["proc"]
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            with self.lock:
                if profile_name in self.workers:
                    self.workers[profile_name]["running"] = False
            return True, f"Worker [{profile_name}] arrêté."
        except Exception as e:
            return False, f"Erreur arrêt [{profile_name}]: {e}"

    def stop_all(self) -> List[str]:
        with self.relay_lock:
            self.relay_state["active"] = False
            self.relay_state["pause_remaining_sec"] = 0
        with self.sequence_lock:
            for cancel_event in self.sequence_cancel_events:
                cancel_event.set()
            with self.lock:
                active = [name for name, worker in self.workers.items() if worker.get("running") and (os.environ.get("PR_ANDROID") == "1" or (worker.get("proc") is not None and worker["proc"].poll() is None))]
        stopped = []
        for name in active:
            ok, _ = self.stop_worker(name)
            if ok:
                stopped.append(name)
        return stopped

    def clear_logs(self) -> int:
        with self.lock:
            total = sum(len(worker.get("logs", ())) for worker in self.workers.values())
            for worker in self.workers.values():
                worker["logs"].clear()
            return total

    def status(self) -> Dict[str, Any]:
        with self.lock:
            out = {}
            for name, w in self.workers.items():
                proc = w.get("proc")
                if os.environ.get("PR_ANDROID") == "1" or proc is None:
                    running = bool(w.get("running"))
                else:
                    running = proc.poll() is None
                    w["running"] = running
                out[name] = {
                    "running": running,
                    "mode": w.get("mode", "all"),
                    "started_at": w.get("started_at", ""),
                    "returncode": w.get("returncode"),
                    "logs": list(w.get("logs") or [])[-150:],
                }
            return out


worker_mgr = WorkerManager()
SESSION_RENEW_LOCK = threading.Lock()
SESSION_RENEW_PENDING = set()
app = FastAPI(title="PR.Social Bot PC — Web Edition")

WEB_AUTH_PATH = os.path.join(os.path.expanduser("~"), "social_bot_data", "web_auth.json")
WEB_AUTH_COOKIE = "prsocial_local_session"
WEB_AUTH_TTL = 12 * 60 * 60
WEB_AUTH_REMEMBER_TTL = 30 * 24 * 60 * 60
WEB_AUTH_LOCK = threading.Lock()
WEB_AUTH_FAILURES = {}
WEB_AUTH_ITERATIONS = 310_000
WEB_AUTH_RESET_FAILURES = {}
_LIVE_ACCOUNT_LOCK = threading.Lock()
_LIVE_ACCOUNT_CACHE: Dict[str, Dict[str, Any]] = {}
WEB_ADMIN_COOKIE = "prsocial_admin_session"
WEB_ADMIN_TTL = 4 * 60 * 60
WEB_ADMIN_SECRET = secrets.token_hex(32)
WEB_ADMIN_FAILURES = {}

init_client_db()


def _find_local_server_db() -> Optional[str]:
    """Localise server/licensing.db s'il existe réellement sur cette machine (sans en créer un factice chez le client)."""
    if not getattr(sys, "frozen", False):
        return "__DEFAULT__"
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    for cand in (
        os.path.join(os.getcwd(), "server", "licensing.db"),
        os.path.join(exe_dir, "server", "licensing.db"),
        os.path.join(os.path.dirname(os.path.dirname(exe_dir)), "server", "licensing.db"),
    ):
        if os.path.isfile(cand):
            return cand
    return None


def _record_local_client_login(username: str, email: str):
    """Enregistre username, email, clé de licence et date d'expiration dans la base client + serveur admin."""
    try:
        manager = UniversalLicenseManager()
        key = (manager.get_saved_key() or "").strip()
        expires_at = ""
        if key:
            _ok, _msg, info = manager.verify_key(key)
            if isinstance(info, dict):
                expires_at = str(info.get("expires_at") or "").strip()
        device_id = get_universal_device_id()
        record_client_login(
            username=username,
            email=email,
            license_key=key,
            license_expires_at=expires_at,
            device_id=device_id,
            sync_server_url=getattr(manager, "server_url", None),
        )
        # Synchronisation directe vers server/licensing.db uniquement s'il existe sur ce poste
        try:
            local_db = _find_local_server_db()
            if local_db:
                from server import database as _srv_db
                from server.models import ClientManager as _SrvClientMgr
                if local_db != "__DEFAULT__":
                    _srv_db.DB_PATH = local_db
                _srv_db.init_db()
                _SrvClientMgr.record_login(
                    username=username,
                    email=email,
                    license_key=key,
                    license_expires_at=expires_at,
                    device_id=device_id,
                )
        except Exception:
            pass
    except Exception:
        pass


def _verify_admin_credentials(username: str, password: str) -> bool:
    """Vérifie strictement les identifiants administrateur (base locale serveur ou API centrale en mode .exe client)."""
    clean_user = (username or "").strip()
    if not clean_user or not password:
        return False
    local_db = _find_local_server_db()
    if local_db:
        try:
            from server import database as _srv_db
            from server.models import AdminManager as _SrvAdminMgr
            if local_db != "__DEFAULT__":
                _srv_db.DB_PATH = local_db
            _srv_db.init_db()
            _SrvAdminMgr.ensure_default_admin()
            return bool(_SrvAdminMgr.authenticate(clean_user, password))
        except Exception:
            return False
    # Poste client .exe sans base serveur locale : validation stricte auprès du serveur central
    try:
        import requests
        server_url = (UniversalLicenseManager().server_url or "").rstrip("/")
        if not server_url:
            return False
        resp = requests.post(
            f"{server_url}/api/admin/login",
            json={"username": clean_user, "password": password},
            timeout=5,
        )
        return resp.status_code == 200 and bool(resp.json().get("token"))
    except Exception:
        return False


def _make_admin_session(admin_user: str) -> str:
    issued = int(time.time())
    expires = issued + WEB_ADMIN_TTL
    payload = f"{admin_user}|{issued}|{expires}"
    sig = hmac.new(WEB_ADMIN_SECRET.encode("ascii"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def _has_admin_session(request: Request) -> bool:
    token = request.cookies.get(WEB_ADMIN_COOKIE, "")
    try:
        admin_user, issued_raw, expires_raw, sig = token.rsplit("|", 3)
        issued, expires = int(issued_raw), int(expires_raw)
        payload = f"{admin_user}|{issued}|{expires}"
        expected = hmac.new(WEB_ADMIN_SECRET.encode("ascii"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        now = int(time.time())
        return bool(admin_user) and issued <= now + 30 and now < expires and expires - issued == WEB_ADMIN_TTL and hmac.compare_digest(sig, expected)
    except (ValueError, TypeError):
        return False


def _read_web_auth():
    try:
        with open(WEB_AUTH_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _make_web_session(auth_data, remember=False):
    issued = int(time.time())
    ttl = WEB_AUTH_REMEMBER_TTL if remember else WEB_AUTH_TTL
    payload = f"{issued}.{issued + ttl}"
    signature = hmac.new(auth_data["session_secret"].encode("ascii"), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def _has_web_session(request):
    token = request.cookies.get(WEB_AUTH_COOKIE, "")
    try:
        issued_raw, expires_raw, signature = token.split(".", 2)
        issued, expires = int(issued_raw), int(expires_raw)
        auth_data = _read_web_auth()
        if not auth_data.get("session_secret") or not auth_data.get("password_hash"):
            return False
        payload = f"{issued}.{expires}"
        expected = hmac.new(auth_data["session_secret"].encode("ascii"), payload.encode("ascii"), hashlib.sha256).hexdigest()
        now = int(time.time())
        return issued <= now + 30 and now < expires and expires - issued in {WEB_AUTH_TTL, WEB_AUTH_REMEMBER_TTL} and hmac.compare_digest(signature, expected)
    except (ValueError, TypeError, KeyError):
        return False


@app.middleware("http")
async def require_local_web_login(request: Request, call_next):
    public_auth_routes = {
        "/api/auth/state", "/api/auth/setup", "/api/auth/login", "/api/auth/reset-password", "/api/auth/logout",
        "/api/license/status", "/api/license/activate",
    }
    if request.url.path in public_auth_routes:
        client_host = request.client.host if request.client else ""
        if client_host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
            return JSONResponse({"detail": "La connexion locale est disponible uniquement sur cet appareil."}, status_code=403)
    if request.url.path.startswith("/api/") and request.url.path not in public_auth_routes and not _has_web_session(request):
        return JSONResponse({"detail": "Connexion locale requise."}, status_code=401)
    return await call_next(request)


class LocalAuthSetupReq(BaseModel):
    username: str
    email: str
    password: str
    remember: bool = False


class LocalAuthLoginReq(BaseModel):
    username: str
    email: str = ""
    password: str
    remember: bool = False


class LocalAuthResetReq(BaseModel):
    identity: str = ""
    license_key: str = ""
    new_password: str
    remember: bool = True


def _write_web_auth_atomic(auth_data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(WEB_AUTH_PATH), exist_ok=True)
    temp_path = WEB_AUTH_PATH + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(auth_data, f, ensure_ascii=False)
    os.replace(temp_path, WEB_AUTH_PATH)


def _issue_web_auth_session(response: Response, auth_data: Dict[str, Any], remember: bool) -> None:
    ttl = WEB_AUTH_REMEMBER_TTL if remember else WEB_AUTH_TTL
    response.set_cookie(
        WEB_AUTH_COOKIE,
        _make_web_session(auth_data, remember),
        max_age=ttl,
        httponly=True,
        samesite="strict",
        path="/",
    )


@app.get("/api/auth/state")
def api_auth_state(request: Request):
    auth_data = _read_web_auth()
    has_account = bool(auth_data.get("password_hash") and auth_data.get("session_secret"))
    return {
        "setup_required": not has_account,
        "authenticated": _has_web_session(request),
        "username": auth_data.get("username", "") if _has_web_session(request) else "",
        "android": os.environ.get("PR_ANDROID") == "1",
    }


@app.post("/api/auth/setup")
def api_auth_setup(req: LocalAuthSetupReq, response: Response):
    username, email, password = req.username.strip(), req.email.strip().lower(), req.password
    if len(username) < 2 or len(username) > 48:
        raise HTTPException(status_code=400, detail="Le nom doit contenir de 2 à 48 caractères.")
    if len(email) > 254 or "@" not in email or "." not in email.rsplit("@", 1)[-1]:
        raise HTTPException(status_code=400, detail="Adresse e-mail invalide.")
    if len(password) < 10 or len(password) > 256:
        raise HTTPException(status_code=400, detail="Choisissez un mot de passe d’au moins 10 caractères.")
    with WEB_AUTH_LOCK:
        if _read_web_auth().get("password_hash"):
            raise HTTPException(status_code=409, detail="Le compte local est déjà créé.")
        salt = secrets.token_bytes(16)
        password_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, WEB_AUTH_ITERATIONS).hex()
        auth_data = {
            "username": username,
            "email": email,
            "salt": salt.hex(),
            "password_hash": password_hash,
            "iterations": WEB_AUTH_ITERATIONS,
            "session_secret": secrets.token_hex(32),
        }
        _write_web_auth_atomic(auth_data)
    _issue_web_auth_session(response, auth_data, req.remember)
    _record_local_client_login(username, email)
    return {"ok": True, "username": username}


@app.post("/api/auth/login")
def api_auth_login(req: LocalAuthLoginReq, request: Request, response: Response):
    username = req.username.strip().casefold()
    email = req.email.strip().casefold()
    host = request.client.host if request.client else "local"
    now = time.monotonic()
    with WEB_AUTH_LOCK:
        failed = WEB_AUTH_FAILURES.get(host, [])
        failed = [stamp for stamp in failed if now - stamp < 600]
        if len(failed) >= 10:
            WEB_AUTH_FAILURES[host] = failed
            rem_min = max(1, (600 - int(now - failed[0]) + 59) // 60)
            raise HTTPException(
                status_code=429,
                detail=f"Trop de tentatives. Réessayez dans {rem_min} min ou utilisez « Mot de passe oublié ? ».",
            )
        auth_data = _read_web_auth()
        salt_hex = auth_data.get("salt", "")
        expected_hash = auth_data.get("password_hash", "")
        try:
            salt = bytes.fromhex(salt_hex)
        except ValueError:
            salt, expected_hash = b"local-login-dummy-salt", ""
        actual_hash = hashlib.pbkdf2_hmac("sha256", req.password.encode("utf-8")[:1024], salt, int(auth_data.get("iterations", WEB_AUTH_ITERATIONS))).hex()
        stored_username = str(auth_data.get("username", "")).strip().casefold()
        stored_email = str(auth_data.get("email", "")).strip().casefold()
        valid_ids = {v for v in (stored_username, stored_email) if v}
        if username and email:
            identity_ok = (username in valid_ids) and (not stored_email or email == stored_email)
        else:
            identity = username or email
            identity_ok = bool(identity) and identity in valid_ids
        if not expected_hash or not identity_ok or not hmac.compare_digest(actual_hash, expected_hash):
            failed.append(now)
            WEB_AUTH_FAILURES[host] = failed
            raise HTTPException(status_code=401, detail="Nom d’utilisateur/e-mail ou mot de passe incorrect.")
        WEB_AUTH_FAILURES.pop(host, None)
    _issue_web_auth_session(response, auth_data, req.remember)
    _record_local_client_login(auth_data.get("username", req.username), auth_data.get("email", req.email))
    return {"ok": True, "username": auth_data.get("username", "")}


@app.post("/api/auth/reset-password")
def api_auth_reset_password(req: LocalAuthResetReq, request: Request, response: Response):
    """Permet de réinitialiser le mot de passe local après vérification d'identité + licence active sur l'appareil."""
    new_password = req.new_password or ""
    if len(new_password) < 10 or len(new_password) > 256:
        raise HTTPException(status_code=400, detail="Choisissez un nouveau mot de passe d’au moins 10 caractères.")

    host = request.client.host if request.client else "local"
    now = time.monotonic()
    with WEB_AUTH_LOCK:
        reset_failed = [stamp for stamp in WEB_AUTH_RESET_FAILURES.get(host, []) if now - stamp < 600]
        if len(reset_failed) >= 8:
            WEB_AUTH_RESET_FAILURES[host] = reset_failed
            raise HTTPException(status_code=429, detail="Trop de tentatives de réinitialisation. Réessayez dans quelques minutes.")
        auth_data = _read_web_auth()
        if not auth_data.get("password_hash"):
            raise HTTPException(status_code=404, detail="Aucun compte local existant. Créez d’abord votre compte.")

        stored_username = str(auth_data.get("username", "")).strip().casefold()
        stored_email = str(auth_data.get("email", "")).strip().casefold()
        clean_id = (req.identity or "").strip().casefold()
        id_matches = bool(clean_id) and clean_id in {v for v in (stored_username, stored_email) if v}

        manager = UniversalLicenseManager()
        saved_key = (manager.get_saved_key() or "").strip().upper()
        submitted_key = (req.license_key or "").strip().upper()
        key_matches = bool(saved_key and submitted_key and hmac.compare_digest(submitted_key, saved_key))
        check_key = submitted_key or saved_key
        lic_ok, _, _ = manager.verify_key_with_cache(check_key, cache_seconds=10)

        if not lic_ok or not (id_matches or key_matches):
            reset_failed.append(now)
            WEB_AUTH_RESET_FAILURES[host] = reset_failed
            raise HTTPException(
                status_code=403,
                detail="Vérification refusée : indiquez l’e-mail/identifiant enregistré ou votre clé de licence active sur cet appareil.",
            )

        salt = secrets.token_bytes(16)
        password_hash = hashlib.pbkdf2_hmac("sha256", new_password.encode("utf-8"), salt, WEB_AUTH_ITERATIONS).hex()
        updated_auth = dict(auth_data)
        updated_auth["salt"] = salt.hex()
        updated_auth["password_hash"] = password_hash
        updated_auth["iterations"] = WEB_AUTH_ITERATIONS
        updated_auth["session_secret"] = secrets.token_hex(32)
        _write_web_auth_atomic(updated_auth)
        WEB_AUTH_FAILURES.pop(host, None)
        WEB_AUTH_RESET_FAILURES.pop(host, None)

    _issue_web_auth_session(response, updated_auth, req.remember)
    return {"ok": True, "username": updated_auth.get("username", "")}


@app.post("/api/auth/logout")
def api_auth_logout(response: Response):
    response.delete_cookie(WEB_AUTH_COOKIE, path="/", httponly=True, samesite="strict")
    response.delete_cookie(WEB_ADMIN_COOKIE, path="/", httponly=True, samesite="strict")
    return {"ok": True}


class AdminAuthLoginReq(BaseModel):
    username: str
    password: str


@app.get("/api/admin/auth/state")
def api_admin_auth_state(request: Request):
    return {"admin_authenticated": _has_admin_session(request)}


@app.post("/api/admin/auth/login")
def api_admin_auth_login(req: AdminAuthLoginReq, request: Request, response: Response):
    host = request.client.host if request.client else "local"
    now = time.monotonic()
    with WEB_AUTH_LOCK:
        failed = [s for s in WEB_ADMIN_FAILURES.get(host, []) if now - s < 600]
        if len(failed) >= 10:
            WEB_ADMIN_FAILURES[host] = failed
            raise HTTPException(status_code=429, detail="Trop de tentatives admin. Réessayez dans 10 minutes.")
        if not _verify_admin_credentials(req.username, req.password):
            failed.append(now)
            WEB_ADMIN_FAILURES[host] = failed
            raise HTTPException(status_code=403, detail="Identifiants administrateur invalides.")
        WEB_ADMIN_FAILURES.pop(host, None)
    response.set_cookie(WEB_ADMIN_COOKIE, _make_admin_session(req.username.strip()), max_age=WEB_ADMIN_TTL, httponly=True, samesite="strict", path="/")
    return {"ok": True, "admin": req.username.strip()}


@app.post("/api/admin/auth/logout")
def api_admin_auth_logout(response: Response):
    response.delete_cookie(WEB_ADMIN_COOKIE, path="/", httponly=True, samesite="strict")
    return {"ok": True}


@app.get("/api/admin/clients")
def api_admin_clients(request: Request):
    """Accès strictement réservé à l'administrateur authentifié."""
    if not _has_admin_session(request):
        raise HTTPException(status_code=403, detail="Accès refusé : seul l'administrateur peut consulter la base de données clients.")
    return {"ok": True, "clients": list_client_logins()}


# ==============================================================================
# MODÈLES API
# ==============================================================================
class ProfileCreateReq(BaseModel):
    name: str
    token: str = ""
    proxy: str = ""
    cf_clearance: str = ""
    user_agent: str = ""
    ig_cookies: str = ""
    tt_cookies: str = ""
    yt_cookies: str = ""
    daily_cap: int = 0
    ramp_start: int = 0
    ramp_step: int = 0
    hour_from: Optional[int] = None
    hour_to: Optional[int] = None
    delay_min: float = 2.0
    delay_max: float = 5.0
    enabled: bool = True


class ProfileUpdateReq(BaseModel):
    token: Optional[str] = None
    proxy: Optional[str] = None
    cf_clearance: Optional[str] = None
    ig_cookies: Optional[str] = None
    tt_cookies: Optional[str] = None
    yt_cookies: Optional[str] = None
    daily_cap: Optional[int] = None
    ramp_start: Optional[int] = None
    ramp_step: Optional[int] = None
    hour_from: Optional[int] = None
    hour_to: Optional[int] = None
    delay_min: Optional[float] = None
    delay_max: Optional[float] = None
    enabled: Optional[bool] = None


class RenewTokenReq(BaseModel):
    token: str
    cf_clearance: str = ""
    user_agent: str = ""


class CapturedSessionValidateReq(BaseModel):
    token: str
    cf_clearance: str = ""
    proxy: str = ""
    user_agent: str = ""


class ProxyTestReq(BaseModel):
    proxy: str = ""


class CaptureSessionReq(BaseModel):
    proxy: str = ""
    timeout_seconds: int = 180


class StartWorkersReq(BaseModel):
    profiles: List[str]
    mode: str = "all"
    parallel: bool = False
    execution_mode: Optional[str] = None
    max_tasks: Optional[int] = None
    slice_tasks: Optional[int] = DEFAULT_RELAY_SLICE
    actions: Optional[List[str]] = None
    max_concurrent: Optional[int] = None
    ram_max_percent: Optional[int] = 92
    stagger_sec: Optional[float] = 4.0
    inter_delay_sec: Optional[float] = 10.0
    spread_networks: bool = False
    mode_map: Optional[Dict[str, str]] = None


# ==============================================================================
# ROUTES WEB & API
# ==============================================================================
def _bootstrap_default_account():
    """Si aucun profil n'existe encore, importe automatiquement le token valide de config.json."""
    if load_profiles(ACCOUNTS_BASE_DIR):
        return
    exe_dir = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else ""
    candidates = [p for p in (
        os.path.join(exe_dir, "config.json") if exe_dir else "",
        os.path.join(parent_dir, "config.json"),
        os.path.join(current_dir, "config.json"),
    ) if p]
    for cand in candidates:
        if os.path.exists(cand):
            try:
                cfg = json.load(open(cand, encoding="utf-8"))
                tok = clean_token(cfg.get("token", ""))
                uid, ok_jwt, _ = decode_jwt_info(tok)
                if ok_jwt and uid:
                    prof_name = f"compte_{uid}"
                    p_dir = os.path.join(ACCOUNTS_BASE_DIR, prof_name)
                    os.makedirs(os.path.join(p_dir, "screenshots"), exist_ok=True)
                    os.makedirs(os.path.join(p_dir, "chromium_profile"), exist_ok=True)
                    new_cfg = {
                        "token": tok,
                        "cf_clearance": (cfg.get("cf_clearance") or "").strip(),
                        "proxy": (cfg.get("proxy") or "").strip(),
                        "user_agent": random.choice(DESKTOP_UAS),
                        "ig_cookies": normalize_cookie_value(cfg.get("ig_cookies")),
                        "tt_cookies": normalize_cookie_value(cfg.get("tt_cookies")),
                        "yt_cookies": normalize_cookie_value(cfg.get("yt_cookies")),
                        "delay_min": 2,
                        "delay_max": 5,
                        "user_id": uid,
                    }
                    with open(os.path.join(p_dir, "config.json"), "w", encoding="utf-8") as f:
                        json.dump(new_cfg, f, indent=2, ensure_ascii=False)
                    return
            except Exception:
                pass


_bootstrap_default_account()


@app.get("/", response_class=HTMLResponse)
def index():
    if os.path.exists(WEB_UI_PATH):
        with open(WEB_UI_PATH, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read(), headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    return HTMLResponse("<h1>Interface Web introuvable</h1>", status_code=404)


@app.get("/login-bg.mp4")
def login_bg_video():
    video_path = os.path.join(os.path.dirname(WEB_UI_PATH), "login-bg.mp4")
    if os.path.isfile(video_path):
        return FileResponse(video_path, media_type="video/mp4", headers={"Cache-Control": "public, max-age=86400"})
    return Response(status_code=404)


_SYSTEM_METRICS_LOCK = threading.Lock()
_SYSTEM_METRICS_PREVIOUS = None
_SYSTEM_METRICS_PREVIOUS_PROC = None


def _read_android_bridge_telemetry() -> Optional[Dict[str, Any]]:
    """Read live Android SDK telemetry exposed in-process by BotServerService (Chaquopy)."""
    try:
        from java import jclass  # type: ignore

        raw = jclass("com.prsocial.bot.BotServerService").getTelemetryJson()
        if not raw:
            return None
        data = json.loads(str(raw))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _read_android_proc_mem_percent() -> Optional[float]:
    memory = {}
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as stream:
            for line in stream:
                key, _, value = line.partition(":")
                fields = value.split()
                if fields:
                    try:
                        memory[key.strip()] = int(fields[0])
                    except ValueError:
                        pass
        mem_total = memory.get("MemTotal", 0)
        mem_available = memory.get("MemAvailable")
        if mem_available is None:
            mem_available = memory.get("MemFree", 0) + memory.get("Buffers", 0) + memory.get("Cached", 0)
        if mem_total > 0:
            return max(0.0, min(100.0, (mem_total - mem_available) * 100.0 / mem_total))
    except OSError:
        pass
    try:
        with open("/proc/self/status", "r", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("VmRSS:"):
                    fields = line.split()
                    if len(fields) >= 2:
                        rss_kb = int(fields[1])
                        return max(0.1, min(100.0, rss_kb * 100.0 / (2 * 1024 * 1024)))
    except (OSError, ValueError):
        pass
    return None


def _read_android_proc_net_bytes() -> Optional[int]:
    for path in ("/proc/net/dev", "/proc/self/net/dev"):
        try:
            network_bytes = 0
            with open(path, "r", encoding="ascii") as stream:
                for line in stream.readlines()[2:]:
                    interface, separator, counters = line.partition(":")
                    if not separator or interface.strip() == "lo":
                        continue
                    fields = counters.split()
                    if len(fields) >= 9:
                        network_bytes += int(fields[0]) + int(fields[8])
            return network_bytes
        except (OSError, ValueError, IndexError):
            continue
    return None


def _android_proc_metrics():
    """Read live CPU, memory and network telemetry on Android without failing on SELinux /proc/stat restrictions."""
    global _SYSTEM_METRICS_PREVIOUS_PROC
    bridge = _read_android_bridge_telemetry() or {}

    ram = None
    bridge_ram = bridge.get("ram_percent")
    if isinstance(bridge_ram, (int, float)):
        ram = max(0.0, min(100.0, float(bridge_ram)))
    if ram is None:
        ram = _read_android_proc_mem_percent()

    cpu_sample = None
    try:
        with open("/proc/stat", "r", encoding="ascii") as stream:
            cpu_fields = stream.readline().split()
        if cpu_fields and cpu_fields[0] == "cpu":
            cpu_values = [int(value) for value in cpu_fields[1:]]
            cpu_total = sum(cpu_values)
            cpu_idle = (cpu_values[3] if len(cpu_values) > 3 else 0) + (cpu_values[4] if len(cpu_values) > 4 else 0)
            cpu_sample = ("system", float(cpu_total), float(cpu_idle))
    except (OSError, ValueError, IndexError):
        cpu_sample = None

    if cpu_sample is None:
        bridge_cpu_ms = bridge.get("app_cpu_ms")
        cpu_count = max(1, int(bridge.get("cpu_count") or os.cpu_count() or 1))
        if isinstance(bridge_cpu_ms, (int, float)) and bridge_cpu_ms >= 0:
            cpu_sample = ("process", float(bridge_cpu_ms) / 1000.0, float(cpu_count))
        else:
            try:
                times = os.times()
                proc_sec = float(times.user + times.system + times.children_user + times.children_system)
            except Exception:
                proc_sec = float(time.process_time())
            cpu_sample = ("process", proc_sec, float(cpu_count))

    network_bytes = bridge.get("net_bytes")
    if not isinstance(network_bytes, (int, float)) or network_bytes < 0:
        network_bytes = _read_android_proc_net_bytes()
    network_total = int(network_bytes) if isinstance(network_bytes, (int, float)) and network_bytes >= 0 else 0

    if ram is None and cpu_sample is None:
        return {"available": False, "cpu": None, "ram": None, "network_mbps": None}

    now = time.monotonic()
    with _SYSTEM_METRICS_LOCK:
        previous = _SYSTEM_METRICS_PREVIOUS_PROC
        _SYSTEM_METRICS_PREVIOUS_PROC = (now, cpu_sample, network_total)

    cpu = 0.0
    rate = 0.0
    if isinstance(previous, tuple) and len(previous) == 3:
        prev_now, prev_cpu, prev_net = previous
        elapsed = max(0.0, now - prev_now)
        if elapsed > 0 and cpu_sample is not None and isinstance(prev_cpu, tuple) and prev_cpu[0] == cpu_sample[0]:
            if cpu_sample[0] == "system":
                total_delta = max(0.0, cpu_sample[1] - prev_cpu[1])
                idle_delta = max(0.0, cpu_sample[2] - prev_cpu[2])
                if total_delta > 0:
                    cpu = max(0.0, min(100.0, (total_delta - min(total_delta, idle_delta)) * 100.0 / total_delta))
            else:
                cpu_delta_sec = max(0.0, cpu_sample[1] - prev_cpu[1])
                cores = max(1.0, float(cpu_sample[2] or 1.0))
                cpu = max(0.0, min(100.0, (cpu_delta_sec / (elapsed * cores)) * 100.0))
        if elapsed > 0 and network_total >= prev_net:
            rate = max(0.0, network_total - prev_net) / elapsed / (1024 * 1024)

    return {
        "available": True,
        "cpu": round(cpu, 1),
        "ram": round(ram if ram is not None else 0.0, 1),
        "network_mbps": round(rate, 3),
    }


@app.get("/api/system/metrics")
def api_system_metrics():
    global _SYSTEM_METRICS_PREVIOUS
    if psutil is None:
        if os.environ.get("PR_ANDROID") == "1":
            return _android_proc_metrics()
        return {"available": False, "cpu": None, "ram": None, "network_mbps": None}
    cpu = float(psutil.cpu_percent(interval=None))
    ram = float(psutil.virtual_memory().percent)
    counters = psutil.net_io_counters()
    now = time.monotonic()
    total_bytes = int(counters.bytes_sent + counters.bytes_recv)
    with _SYSTEM_METRICS_LOCK:
        previous = _SYSTEM_METRICS_PREVIOUS
        _SYSTEM_METRICS_PREVIOUS = (now, total_bytes)
    rate = 0.0 if not previous or now <= previous[0] else max(0.0, total_bytes - previous[1]) / (now - previous[0]) / (1024 * 1024)
    return {"available": True, "cpu": round(cpu, 1), "ram": round(ram, 1), "network_mbps": round(rate, 3)}


APP_VERSION = "1.0.1 Pro"
GITHUB_PUBLIC_REPO = "Baggio67/media.sc"
GITHUB_VERSION_URL = f"https://raw.githubusercontent.com/{GITHUB_PUBLIC_REPO}/main/version.json"
GITHUB_COMMITS_URL = f"https://api.github.com/repos/{GITHUB_PUBLIC_REPO}/commits/main"


def _parse_semver_tuple(ver: str):
    nums = [int(x) for x in re.findall(r"\d+", str(ver or ""))]
    return tuple(nums[:4]) if nums else (0,)


def _local_git_head_short() -> str:
    try:
        if not os.path.isdir(os.path.join(parent_dir, ".git")):
            return ""
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=parent_dir,
            capture_output=True,
            text=True,
            timeout=3,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:
        return ""


@app.get("/api/system/settings-info")
def api_system_settings_info():
    """Return safe local paths/version metadata for the Settings page."""
    return {
        "version": APP_VERSION,
        "git_commit": _local_git_head_short(),
        "repo": GITHUB_PUBLIC_REPO,
        "data_path": os.path.abspath(ACCOUNTS_BASE_DIR),
        "accounts_path": os.path.abspath(ACCOUNTS_BASE_DIR),
    }


@app.get("/api/system/check-updates")
def api_system_check_updates():
    """Check GitHub public telemetry (version.json + latest commit) for available updates."""
    import requests as _req
    local_commit = _local_git_head_short()
    remote_version = ""
    bot_version = ""
    remote_commit = ""
    notes = ""
    download_url = f"https://github.com/{GITHUB_PUBLIC_REPO}"
    bot_raw_url = f"https://raw.githubusercontent.com/{GITHUB_PUBLIC_REPO}/main/bot.py"
    source = "github"

    try:
        r = _req.get(GITHUB_VERSION_URL, timeout=6, headers={"Cache-Control": "no-cache"})
        if r.status_code == 200:
            data = r.json()
            remote_version = str(data.get("version") or "").strip()
            bot_version = str(data.get("bot_version") or "").strip()
            notes = str(data.get("notes") or "").strip()
            download_url = str(data.get("download_url") or download_url).strip()
            bot_raw_url = str(data.get("bot_raw_url") or bot_raw_url).strip()
    except Exception:
        pass

    try:
        rc = _req.get(GITHUB_COMMITS_URL, timeout=6, headers={"Accept": "application/vnd.github+json"})
        if rc.status_code == 200:
            cdata = rc.json()
            remote_commit = str(cdata.get("sha") or "")[:7]
            if not notes:
                notes = str((cdata.get("commit") or {}).get("message") or "").splitlines()[0][:140]
    except Exception:
        pass

    if not remote_version and not remote_commit:
        return {
            "ok": False,
            "current_version": APP_VERSION,
            "local_commit": local_commit,
            "update_available": False,
            "error": "Impossible de joindre GitHub pour le moment.",
        }

    ver_newer = bool(remote_version and _parse_semver_tuple(remote_version) > _parse_semver_tuple(APP_VERSION))
    commit_newer = bool(local_commit and remote_commit and local_commit != remote_commit)
    update_available = ver_newer or (not remote_version and commit_newer)

    return {
        "ok": True,
        "source": source,
        "current_version": APP_VERSION,
        "local_commit": local_commit,
        "remote_version": remote_version or APP_VERSION,
        "bot_version": bot_version,
        "remote_commit": remote_commit,
        "update_available": update_available,
        "notes": notes,
        "download_url": download_url,
        "bot_raw_url": bot_raw_url,
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.post("/api/system/apply-update")
def api_system_apply_update():
    """Apply safe GitHub update when running from git workspace, or return download link."""
    git_dir = os.path.join(parent_dir, ".git")
    if os.path.isdir(git_dir):
        try:
            import certifi as _certifi
            cmd = ["git", "-c", "http.sslBackend=openssl", "-c", f"http.sslCAInfo={_certifi.where()}", "pull", "--ff-only"]
        except Exception:
            cmd = ["git", "pull", "--ff-only"]
        try:
            res = subprocess.run(cmd, cwd=parent_dir, capture_output=True, text=True, timeout=25)
            if res.returncode == 0:
                return {"ok": True, "mode": "git", "message": (res.stdout or "Mis à jour avec succès.").strip(), "restart_required": True}
            return {"ok": False, "mode": "git", "message": (res.stderr or res.stdout or "Échec git pull").strip()}
        except Exception as exc:
            return {"ok": False, "mode": "git", "message": str(exc)}
    return {
        "ok": True,
        "mode": "portable",
        "message": "Téléchargez la dernière version depuis le dépôt GitHub.",
        "download_url": f"https://github.com/{GITHUB_PUBLIC_REPO}",
        "restart_required": False,
    }


_LICENSE_STATUS_LOCK = threading.Lock()
_LICENSE_STATUS_CACHE = {"checked_at": 0.0, "data": None}


class LicenseActivateReq(BaseModel):
    license_key: str


@app.get("/api/license/status")
def api_license_status(refresh: bool = False):
    """Expose only the validation result, device HWID and remaining term, never the raw license key."""
    now = time.monotonic()
    with _LICENSE_STATUS_LOCK:
        cached = _LICENSE_STATUS_CACHE["data"]
        if not refresh and cached is not None and now - _LICENSE_STATUS_CACHE["checked_at"] < 5:
            return cached

        manager = UniversalLicenseManager()
        key = manager.get_saved_key()
        valid, message, info = manager.verify_key_with_cache(key, cache_seconds=0 if refresh else 10)
        info = info if isinstance(info, dict) else {}
        status = str(info.get("status") or ("ACTIVE" if valid else ("MISSING" if not key else "INVALID")))
        result = {
            "valid": bool(valid),
            "status": status,
            "message": message if not valid else ("Appareil approuvé automatiquement" if info.get("auto_approved") else "Clé validée"),
            "days_left": info.get("days_left"),
            "expires_at": info.get("expires_at"),
            "device_id": manager.device_id,
            "auto_approved": bool(info.get("auto_approved", False)),
            "offline_grace": bool(info.get("offline_grace", False)),
        }

        _LICENSE_STATUS_CACHE["checked_at"] = now
        _LICENSE_STATUS_CACHE["data"] = result
        return result


@app.post("/api/license/activate")
def api_license_activate(req: LicenseActivateReq):
    """Active une clé de licence depuis l'interface Web / .exe et met à jour la base client."""
    clean_key = (req.license_key or "").strip().upper()
    if not clean_key or len(clean_key) < 6 or len(clean_key) > 128:
        raise HTTPException(status_code=400, detail="Veuillez saisir une clé de licence valide.")

    auth_data = _read_web_auth()
    contact = str(auth_data.get("email") or auth_data.get("username") or "").strip()
    manager = UniversalLicenseManager()
    ok, msg, info = manager.activate_key(clean_key, contact=contact)

    with _LICENSE_STATUS_LOCK:
        _LICENSE_STATUS_CACHE["checked_at"] = 0.0
        _LICENSE_STATUS_CACHE["data"] = None

    if not ok:
        raise HTTPException(status_code=400, detail=msg or "Clé de licence refusée.")

    manager._save_license_receipt(clean_key, info if isinstance(info, dict) else {})

    if auth_data.get("username") and auth_data.get("email"):
        _record_local_client_login(auth_data["username"], auth_data["email"])

    return {
        "ok": True,
        "message": msg or "Licence activée avec succès !",
        "device_id": manager.device_id,
        "info": info if isinstance(info, dict) else {},
    }


@app.get("/api/platforms")
def list_platforms():
    return {"platforms": ALL_PLATFORMS}


def _write_profile_config_atomic(cfg_path: str, cfg: Dict[str, Any]) -> None:
    tmp_path = cfg_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, cfg_path)


@app.get("/api/accounts")
def api_list_accounts():
    profs = load_profiles(ACCOUNTS_BASE_DIR)
    runtime_map = get_all_accounts_runtime()
    with _LIVE_ACCOUNT_LOCK:
        live_snap = {k: dict(v) for k, v in _LIVE_ACCOUNT_CACHE.items()}
    items = []
    for p in profs:
        cfg = p["config"]
        tok = clean_token(cfg.get("token", ""))
        uid, ok_jwt, jwt_err = decode_jwt_info(tok)
        rt = runtime_map.get(p["name"], {})
        cached = live_snap.get(p["name"], {}) if ok_jwt else {}
        cached_user = cached.get("user") if isinstance(cached.get("user"), dict) else {}
        items.append({
            "name": p["name"],
            "user_id": uid if uid is not None else cfg.get("user_id"),
            "jwt_valid": ok_jwt,
            "jwt_error": jwt_err,
            "proxy": (cfg.get("proxy") or "").strip(),
            "user_agent": (cfg.get("user_agent") or "").strip(),
            "cf_clearance": bool((cfg.get("cf_clearance") or "").strip()),
            "has_ig": bool(normalize_cookie_value(cfg.get("ig_cookies"))),
            "has_tt": bool(normalize_cookie_value(cfg.get("tt_cookies"))),
            "has_yt": bool(normalize_cookie_value(cfg.get("yt_cookies"))),
            "enabled": cfg.get("enabled", True) is not False,
            "daily_cap": int(cfg.get("daily_cap") or 0),
            "ramp_start": int(cfg.get("ramp_start") or 0),
            "ramp_step": int(cfg.get("ramp_step") or 0),
            "hour_from": cfg.get("hour_from"),
            "hour_to": cfg.get("hour_to"),
            "delay_min": float(cfg.get("delay_min") if cfg.get("delay_min") is not None else 2.0),
            "delay_max": float(cfg.get("delay_max") if cfg.get("delay_max") is not None else 5.0),
            "state_status": rt.get("status", "ok"),
            "state_note": rt.get("status_note", ""),
            "today_success": int(rt.get("today_success") or 0),
            "today_earnings": float(rt.get("today_earnings") or 0.0),
            "cached_balance": cached_user.get("balance"),
            "cached_username": cached_user.get("username", ""),
            "locked_running": is_profile_locked(p["dir"]),
            "last_activity": time.strftime("%d/%m/%Y %H:%M", time.localtime(os.path.getmtime(p["config_path"]))),
        })
    return {"accounts": items}


@app.post("/api/accounts")
def api_create_account(req: ProfileCreateReq):
    safe_name = "".join(c for c in req.name if c.isalnum() or c in ("-", "_")).strip()
    if not safe_name:
        raise HTTPException(status_code=400, detail="Nom de profil invalide (alphanumérique, -, _ uniquement).")

    tok = clean_token(req.token)
    uid, ok_jwt, jwt_err = decode_jwt_info(tok)
    if not ok_jwt or uid is None:
        raise HTTPException(status_code=400, detail=f"Token refusé : {jwt_err}")

    # Vérifier doublon user_id ou proxy avant création
    for existing in load_profiles(ACCOUNTS_BASE_DIR):
        if existing["name"] != safe_name:
            old_cfg = existing["config"]
            ex_uid, old_token_valid, _ = decode_jwt_info(old_cfg.get("token", ""))
            if ex_uid is None and old_cfg.get("user_id") is not None:
                try:
                    ex_uid = int(old_cfg.get("user_id"))
                except (TypeError, ValueError):
                    ex_uid = None
            if ex_uid == uid:
                if not old_token_valid:
                    profile_dir, cfg_path = _account_paths(existing["name"])
                    with SESSION_RENEW_LOCK:
                        if existing["name"] in SESSION_RENEW_PENDING:
                            raise HTTPException(status_code=409, detail="Une actualisation est deja en cours pour ce profil.")
                        SESSION_RENEW_PENDING.add(existing["name"])
                    try:
                        if worker_mgr.status().get(existing["name"], {}).get("running") or is_profile_locked(profile_dir):
                            raise HTTPException(status_code=409, detail="Arretez le worker du profil avant de renouveler son token.")
                        updated = dict(old_cfg)
                        updated["token"] = tok
                        updated["user_id"] = int(uid)
                        updated["enabled"] = bool(updated.pop("_reconnect_enabled", updated.get("enabled", True)))
                        updated.pop("auth_state", None)
                        if req.cf_clearance.strip():
                            updated["cf_clearance"] = req.cf_clearance.strip()
                        api = _make_api_for_profile(updated)
                        try:
                            status_code, response = api.request("GET", "/auth/me", timeout=15, retries=1)
                        except Exception as exc:
                            raise HTTPException(status_code=502, detail=f"Verification PR.Social impossible: {exc}")
                        remote_user = response.get("user") if status_code == 200 and isinstance(response, dict) else None
                        if not isinstance(remote_user, dict):
                            raise HTTPException(status_code=401, detail=f"PR.Social a refuse le nouveau token (HTTP {status_code}). L'ancien token reste conserve.")
                        remote_id = remote_user.get("id")
                        if remote_id is not None:
                            try:
                                remote_id = int(remote_id)
                            except (TypeError, ValueError):
                                raise HTTPException(status_code=502, detail="PR.Social a renvoye un identifiant de compte invalide.")
                            if remote_id != int(uid):
                                raise HTTPException(status_code=409, detail="L'identite PR.Social ne correspond pas au profil existant.")
                        _write_profile_config_atomic(cfg_path, updated)
                        set_account_runtime_status(existing["name"], status="ok", status_note="")
                        with _LIVE_ACCOUNT_LOCK:
                            _LIVE_ACCOUNT_CACHE.pop(existing["name"], None)
                        return {"ok": True, "name": existing["name"], "user_id": int(uid), "renewed": True, "username": remote_user.get("username", ""), "message": "Token expire remplace apres validation PR.Social."}
                    finally:
                        with SESSION_RENEW_LOCK:
                            SESSION_RENEW_PENDING.discard(existing["name"])
                raise HTTPException(
                    status_code=400,
                    detail=f"Anti-Ban : ce user_id ({uid}) existe déjà dans le profil [{existing['name']}] !",
                )
            ex_proxy = (existing["config"].get("proxy") or "").strip()
            if req.proxy.strip() and ex_proxy == req.proxy.strip():
                raise HTTPException(
                    status_code=400,
                    detail=f"Anti-Ban : ce proxy est déjà utilisé par [{existing['name']}] !",
                )

    p_dir = os.path.join(ACCOUNTS_BASE_DIR, safe_name)
    os.makedirs(os.path.join(p_dir, "screenshots"), exist_ok=True)
    os.makedirs(os.path.join(p_dir, "chromium_profile"), exist_ok=True)

    d_min = max(0.3, float(req.delay_min))
    d_max = max(d_min, float(req.delay_max))
    ua_candidate = (req.user_agent or "").strip()
    cfg = {
        "token": tok,
        "cf_clearance": req.cf_clearance.strip(),
        "proxy": req.proxy.strip(),
        "user_agent": ua_candidate if (ua_candidate.startswith("Mozilla/") and req.cf_clearance.strip()) else random.choice(DESKTOP_UAS),
        "ig_cookies": req.ig_cookies.strip(),
        "tt_cookies": req.tt_cookies.strip(),
        "yt_cookies": req.yt_cookies.strip(),
        "delay_min": d_min,
        "delay_max": d_max,
        "daily_cap": max(0, int(req.daily_cap or 0)),
        "ramp_start": max(0, int(req.ramp_start or 0)),
        "ramp_step": max(0, int(req.ramp_step or 0)),
        "hour_from": req.hour_from,
        "hour_to": req.hour_to,
        "enabled": bool(req.enabled),
        "user_id": uid,
    }
    _write_profile_config_atomic(os.path.join(p_dir, "config.json"), cfg)

    return {"ok": True, "name": safe_name, "user_id": uid}


@app.put("/api/accounts/{name}")
def api_update_account(name: str, req: ProfileUpdateReq):
    p_dir, cfg_path = _account_paths(name)
    if not os.path.isfile(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    with SESSION_RENEW_LOCK:
        if name in SESSION_RENEW_PENDING:
            raise HTTPException(status_code=409, detail="Terminez la reconnexion avant de modifier ce profil.")
    w_status = worker_mgr.status().get(name, {})
    if w_status.get("running") or is_profile_locked(p_dir):
        raise HTTPException(status_code=409, detail=f"Arrêtez le worker [{name}] avant de modifier ses paramètres.")

    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)

    new_tok = clean_token(req.token) if (req.token is not None and req.token.strip()) else clean_token(cfg.get("token", ""))
    uid, ok_jwt, jwt_err = decode_jwt_info(new_tok)
    if not ok_jwt or uid is None:
        raise HTTPException(status_code=400, detail=f"Token refusé : {jwt_err}")

    new_proxy = req.proxy.strip() if req.proxy is not None else (cfg.get("proxy") or "").strip()
    for existing in load_profiles(ACCOUNTS_BASE_DIR):
        if existing["name"] != name:
            ex_uid, _, _ = decode_jwt_info(existing["config"].get("token", ""))
            if ex_uid == uid:
                raise HTTPException(status_code=400, detail=f"Anti-Ban : ce user_id ({uid}) appartient déjà à [{existing['name']}] !")
            ex_proxy = (existing["config"].get("proxy") or "").strip()
            if new_proxy and ex_proxy == new_proxy:
                raise HTTPException(status_code=400, detail=f"Anti-Ban : ce proxy est déjà utilisé par [{existing['name']}] !")

    cfg["token"] = new_tok
    cfg["user_id"] = uid
    cfg["proxy"] = new_proxy
    if req.cf_clearance is not None:
        cfg["cf_clearance"] = req.cf_clearance.strip()
    if req.ig_cookies is not None:
        cfg["ig_cookies"] = req.ig_cookies.strip()
    if req.tt_cookies is not None:
        cfg["tt_cookies"] = req.tt_cookies.strip()
    if req.yt_cookies is not None:
        cfg["yt_cookies"] = req.yt_cookies.strip()
    if req.daily_cap is not None:
        cfg["daily_cap"] = max(0, int(req.daily_cap))
    if req.ramp_start is not None:
        cfg["ramp_start"] = max(0, int(req.ramp_start))
    if req.ramp_step is not None:
        cfg["ramp_step"] = max(0, int(req.ramp_step))
    if req.hour_from is not None:
        cfg["hour_from"] = int(req.hour_from) % 24
    if req.hour_to is not None:
        cfg["hour_to"] = int(req.hour_to) % 24
    if req.delay_min is not None:
        cfg["delay_min"] = max(0.3, float(req.delay_min))
    if req.delay_max is not None:
        cfg["delay_max"] = max(float(cfg.get("delay_min") or 0.3), float(req.delay_max))
    if req.enabled is not None:
        cfg["enabled"] = bool(req.enabled)
    if not (cfg.get("user_agent") or "").strip():
        cfg["user_agent"] = random.choice(DESKTOP_UAS)

    _write_profile_config_atomic(cfg_path, cfg)
    return {"ok": True, "name": name, "user_id": uid}


def _account_paths(name: str):
    if not name or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise HTTPException(status_code=400, detail="Nom de profil invalide.")
    root = os.path.realpath(ACCOUNTS_BASE_DIR)
    profile_dir = os.path.realpath(os.path.join(root, name))
    if os.path.commonpath((root, profile_dir)) != root:
        raise HTTPException(status_code=400, detail="Chemin de profil invalide.")
    return profile_dir, os.path.join(profile_dir, "config.json")


@app.post("/api/accounts/{name}/disconnect")
def api_disconnect_account(name: str):
    """Disconnect a PR.Social profile while preserving its name and identity for safe relinking."""
    profile_dir, cfg_path = _account_paths(name)
    if not os.path.isfile(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    with SESSION_RENEW_LOCK:
        if name in SESSION_RENEW_PENDING:
            raise HTTPException(status_code=409, detail="Terminez la reconnexion avant de délier ce profil.")
        SESSION_RENEW_PENDING.add(name)
    try:
        if worker_mgr.status().get(name, {}).get("running"):
            stopped, message = worker_mgr.stop_worker(name, abort_sequence=False)
            if not stopped:
                raise HTTPException(status_code=409, detail=message)
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                running = bool(worker_mgr.status().get(name, {}).get("running"))
                if not running and not is_profile_locked(profile_dir):
                    break
                time.sleep(0.2)
        if worker_mgr.status().get(name, {}).get("running") or is_profile_locked(profile_dir):
            raise HTTPException(status_code=409, detail="Le worker termine encore son arrêt. Réessayez dans quelques secondes.")
        with open(cfg_path, encoding="utf-8") as stream:
            cfg = json.load(stream)
        already_disconnected = not str(cfg.get("token") or "").strip()
        browser_profile = os.path.join(profile_dir, "chromium_profile")
        try:
            shutil.rmtree(browser_profile)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Impossible d'effacer la session locale: {exc}")
        if os.path.exists(browser_profile):
            raise HTTPException(status_code=500, detail="La session locale n'a pas été entièrement effacée; le token est conservé.")
        if "_reconnect_enabled" not in cfg:
            cfg["_reconnect_enabled"] = cfg.get("enabled", True) is not False
        cfg["enabled"] = False
        cfg["token"] = ""
        cfg["cf_clearance"] = ""
        cfg["ig_cookies"] = ""
        cfg["tt_cookies"] = ""
        cfg["yt_cookies"] = ""
        cfg["auth_state"] = "disconnected"
        _write_profile_config_atomic(cfg_path, cfg)
        set_account_runtime_status(name, status="ok", status_note="Session déliée")
        with _LIVE_ACCOUNT_LOCK:
            _LIVE_ACCOUNT_CACHE.pop(name, None)
        if already_disconnected:
            return {"ok": True, "name": name, "user_id": cfg.get("user_id"), "disconnected": True, "message": "Ce profil est déjà délié; collez un nouveau token pour le reconnecter."}
        return {"ok": True, "name": name, "user_id": cfg.get("user_id"), "disconnected": True, "message": "Session et cookies locaux supprimés. Le profil reste prêt à recevoir un nouveau token."}
    finally:
        with SESSION_RENEW_LOCK:
            SESSION_RENEW_PENDING.discard(name)


@app.delete("/api/accounts/{name}")
def api_delete_account(name: str):
    profile_dir, cfg_path = _account_paths(name)
    if not os.path.isfile(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    with SESSION_RENEW_LOCK:
        if name in SESSION_RENEW_PENDING:
            raise HTTPException(status_code=409, detail="Terminez la reconnexion avant de supprimer ce profil.")
    w_status = worker_mgr.status().get(name, {})
    if w_status.get("running"):
        stopped, message = worker_mgr.stop_worker(name)
        if not stopped:
            raise HTTPException(status_code=409, detail=message)
    if is_profile_locked(profile_dir):
        raise HTTPException(status_code=409, detail="Le profil est encore utilise par un worker; reessayez apres son arret.")
    try:
        shutil.rmtree(profile_dir)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Suppression impossible: {exc}")
    if os.path.exists(profile_dir):
        raise HTTPException(status_code=500, detail="Le dossier du profil existe encore apres suppression.")
    with _LIVE_ACCOUNT_LOCK:
        _LIVE_ACCOUNT_CACHE.pop(name, None)
    return {"ok": True, "name": name}


def _capture_login_via_browser(
    profile_dir: str,
    proxy: str = "",
    user_agent: str = "",
    timeout_seconds: int = 180,
    clear_existing: bool = True,
) -> Optional[Dict[str, str]]:
    """Capture une session PR.Social dans Chrome (en direct ou via PR_Social_Bot_Worker.exe)."""
    import pc_bot.browser_bot as bb_mod

    ua = (user_agent or DESKTOP_UAS[0]).strip()
    px = (proxy or "").strip()
    os.makedirs(profile_dir, exist_ok=True)

    if bb_mod.webdriver is not None and not getattr(sys, "frozen", False):
        browser = bb_mod.BrowserBot(
            profile_dir=profile_dir,
            headless=False,
            proxy=px,
            user_agent=ua,
        )
        try:
            return browser.capture_login_session(timeout_seconds=timeout_seconds, clear_existing=clear_existing)
        finally:
            browser.stop_driver()

    worker_exe = os.path.join(os.path.dirname(sys.executable), "_worker", "PR_Social_Bot_Worker.exe")
    if getattr(sys, "frozen", False) and os.path.isfile(worker_exe):
        cmd = [worker_exe]
    elif bb_mod.webdriver is not None:
        browser = bb_mod.BrowserBot(profile_dir=profile_dir, headless=False, proxy=px, user_agent=ua)
        try:
            return browser.capture_login_session(timeout_seconds=timeout_seconds, clear_existing=clear_existing)
        finally:
            browser.stop_driver()
    else:
        raise HTTPException(
            status_code=501,
            detail="Capture Chrome indisponible : composant _worker/PR_Social_Bot_Worker.exe manquant.",
        )

    cmd.extend([
        "--capture-login",
        "--profile-dir",
        profile_dir,
        "--proxy",
        px,
        "--user-agent",
        ua,
        "--timeout",
        str(int(timeout_seconds)),
    ])
    if not clear_existing:
        cmd.append("--no-clear")

    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(30, int(timeout_seconds) + 25),
        cwd=os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else parent_dir,
    )
    for line in reversed((res.stdout or "").splitlines()):
        if line.startswith("PR_CAPTURE_JSON:"):
            payload = json.loads(line[len("PR_CAPTURE_JSON:"):])
            sess = payload.get("session")
            return sess if payload.get("ok") and isinstance(sess, dict) else None
    return None


@app.post("/api/accounts/test-proxy")
def api_test_proxy(req: ProxyTestReq):
    px = (req.proxy or "").strip()
    used_by = ""
    if px:
        for existing in load_profiles(ACCOUNTS_BASE_DIR):
            if (existing["config"].get("proxy") or "").strip() == px:
                used_by = existing["name"]
                break
    res = probe_proxy_endpoint(px, timeout=8)
    res["used_by"] = used_by
    return res


def _validate_captured_prsocial_session(
    token: str,
    cf_clearance: str = "",
    proxy: str = "",
    user_agent: str = "",
) -> Dict[str, Any]:
    tok = clean_token(token)
    uid, ok_jwt, jwt_err = decode_jwt_info(tok)
    if not ok_jwt or uid is None:
        raise HTTPException(status_code=400, detail=f"Token capturé invalide : {jwt_err}")

    dup_profile = ""
    for existing in load_profiles(ACCOUNTS_BASE_DIR):
        ex_uid, ex_ok, _ = decode_jwt_info(existing["config"].get("token", ""))
        if ex_uid == uid and ex_ok:
            dup_profile = existing["name"]
            break

    px = (proxy or "").strip()
    ua = (user_agent or "").strip() or random.choice(DESKTOP_UAS)
    cf = str(cf_clearance or "").strip()
    api = _make_api_for_profile({"token": tok, "cf_clearance": cf, "proxy": px, "user_agent": ua})
    st_me, me = api.request("GET", "/auth/me", timeout=12, retries=2)
    username = ""
    if st_me == 200 and isinstance(me, dict) and isinstance(me.get("user"), dict):
        username = str(me["user"].get("username") or "").strip()

    safe_sug = "".join(c for c in (username or f"compte_{uid}") if c.isalnum() or c in ("-", "_")) or f"compte_{uid}"
    return {
        "ok": True,
        "token": tok,
        "cf_clearance": cf,
        "user_agent": ua,
        "user_id": int(uid),
        "username": username,
        "suggested_name": safe_sug,
        "duplicate_profile": dup_profile,
    }


@app.post("/api/accounts/validate-captured-session")
def api_validate_captured_session(req: CapturedSessionValidateReq):
    """Valide un token PR.Social capturé côté Android WebView et renvoie le profil suggéré."""
    return _validate_captured_prsocial_session(
        token=req.token,
        cf_clearance=req.cf_clearance,
        proxy=req.proxy,
        user_agent=req.user_agent,
    )


@app.post("/api/accounts/capture-session")
def api_capture_new_account_session(req: CaptureSessionReq):
    """Ouvre un profil Chrome vierge (isolé, via le proxy saisi) pour connecter un 2e/Nth compte PR.Social en 1 clic."""
    if os.environ.get("PR_ANDROID") == "1":
        raise HTTPException(status_code=501, detail="Capture Chrome disponible uniquement sur l'application PC.")
    px = (req.proxy or "").strip()
    ua = random.choice(DESKTOP_UAS)
    tmp_dir = os.path.join(os.path.dirname(ACCOUNTS_BASE_DIR), "_capture_profiles", f"cap_{secrets.token_hex(4)}")
    try:
        session = _capture_login_via_browser(
            profile_dir=tmp_dir,
            proxy=px,
            user_agent=ua,
            timeout_seconds=max(30, min(300, int(req.timeout_seconds or 180))),
            clear_existing=True,
        )
        if not session or not session.get("token"):
            raise HTTPException(status_code=408, detail="Connexion Chrome non détectée ou annulée.")
        return _validate_captured_prsocial_session(
            token=session["token"],
            cf_clearance=str(session.get("cf_clearance") or ""),
            proxy=px,
            user_agent=ua,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.post("/api/accounts/{name}/renew-session")
def api_renew_account_session(name: str):
    if os.environ.get("PR_ANDROID") == "1":
        raise HTTPException(status_code=501, detail="La reconnexion assistee est disponible dans l'application PC avec Chrome.")
    profile_dir, cfg_path = _account_paths(name)
    if not os.path.isfile(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    with SESSION_RENEW_LOCK:
        if name in SESSION_RENEW_PENDING:
            raise HTTPException(status_code=409, detail="Une reconnexion est deja en cours pour ce profil.")
        SESSION_RENEW_PENDING.add(name)
    try:
        if worker_mgr.status().get(name, {}).get("running") or is_profile_locked(profile_dir):
            raise HTTPException(status_code=409, detail="Arretez le worker de ce profil avant de renouveler la session.")
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        session = _capture_login_via_browser(
            profile_dir=os.path.join(profile_dir, "chromium_profile"),
            proxy=(cfg.get("proxy") or "").strip(),
            user_agent=(cfg.get("user_agent") or DESKTOP_UAS[0]),
            timeout_seconds=180,
            clear_existing=True,
        )
        if not session or not session.get("token"):
            raise HTTPException(status_code=408, detail="Connexion non detectee. L'ancien token est conserve; relancez la reconnexion.")
        new_token = clean_token(session["token"])
        user_id, jwt_valid, jwt_error = decode_jwt_info(new_token)
        if not jwt_valid or user_id is None:
            raise HTTPException(status_code=400, detail=f"Le nouveau token est invalide: {jwt_error}")
        old_user_id, _, _ = decode_jwt_info(cfg.get("token", ""))
        if old_user_id is None:
            old_user_id = cfg.get("user_id")
        if old_user_id is not None and int(user_id) != int(old_user_id):
            raise HTTPException(status_code=409, detail="Le compte connecte dans Chrome ne correspond pas au profil. Aucun token n'a ete remplace.")
        for other in load_profiles(ACCOUNTS_BASE_DIR):
            if other["name"] != name:
                other_id, _, _ = decode_jwt_info(other["config"].get("token", ""))
                if other_id is not None and int(other_id) == int(user_id):
                    raise HTTPException(status_code=409, detail=f"Ce compte PR.Social est deja enregistre sous [{other['name']}].")
        updated = dict(cfg)
        updated["token"] = new_token
        updated["user_id"] = int(user_id)
        updated["cf_clearance"] = str(session.get("cf_clearance") or "").strip()
        updated["enabled"] = bool(updated.pop("_reconnect_enabled", updated.get("enabled", True)))
        updated.pop("auth_state", None)
        api = _make_api_for_profile(updated)
        status_code, response = api.request("GET", "/auth/me", timeout=12, retries=1)
        if status_code != 200 or not isinstance(response, dict) or not response.get("user"):
            raise HTTPException(status_code=401, detail=f"PR.Social n'a pas valide la nouvelle session (HTTP {status_code}). L'ancien token est conserve.")
        remote_id = response["user"].get("id")
        if remote_id is not None and int(remote_id) != int(user_id):
            raise HTTPException(status_code=409, detail="L'identite du compte ne correspond pas au nouveau token. Aucun changement n'a ete enregistre.")
        _write_profile_config_atomic(cfg_path, updated)
        set_account_runtime_status(name, status="ok", status_note="")
        with _LIVE_ACCOUNT_LOCK:
            _LIVE_ACCOUNT_CACHE.pop(name, None)
        return {"ok": True, "name": name, "user_id": int(user_id), "username": response["user"].get("username", ""), "message": "Session verifiee et token enregistre."}
    finally:
        with SESSION_RENEW_LOCK:
            SESSION_RENEW_PENDING.discard(name)


@app.post("/api/accounts/{name}/renew-token")
def api_renew_account_token(name: str, req: RenewTokenReq):
    """Replace an expired profile token only after checking its identity and live API access."""
    profile_dir, cfg_path = _account_paths(name)
    if not os.path.isfile(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    with SESSION_RENEW_LOCK:
        if name in SESSION_RENEW_PENDING:
            raise HTTPException(status_code=409, detail="Une reconnexion est deja en cours pour ce profil.")
    token = clean_token(req.token)
    user_id, jwt_valid, jwt_error = decode_jwt_info(token)
    if not jwt_valid or user_id is None:
        raise HTTPException(status_code=400, detail=f"Nouveau token invalide: {jwt_error}")
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
    old_user_id = cfg.get("user_id")
    if old_user_id is None:
        old_user_id, _, _ = decode_jwt_info(cfg.get("token", ""))
    if old_user_id is not None and int(user_id) != int(old_user_id):
        raise HTTPException(status_code=409, detail="Ce token appartient a un autre compte PR.Social.")
    for other in load_profiles(ACCOUNTS_BASE_DIR):
        if other["name"] != name:
            other_id, _, _ = decode_jwt_info(other["config"].get("token", ""))
            if other_id is not None and int(other_id) == int(user_id):
                raise HTTPException(status_code=409, detail=f"Ce compte est deja enregistre sous [{other['name']}].")

    with SESSION_RENEW_LOCK:
        if name in SESSION_RENEW_PENDING:
            raise HTTPException(status_code=409, detail="Une reconnexion est deja en cours pour ce profil.")
        SESSION_RENEW_PENDING.add(name)
    try:
        if worker_mgr.status().get(name, {}).get("running") or is_profile_locked(profile_dir):
            raise HTTPException(status_code=409, detail="Arretez le worker avant de remplacer le token.")
        updated = dict(cfg)
        updated["token"] = token
        updated["user_id"] = int(user_id)
        cf_val = (req.cf_clearance or "").strip() or _extract_cookie_field_from_paste(req.token, "cf_clearance")
        if cf_val:
            updated["cf_clearance"] = cf_val
        ua_val = (req.user_agent or "").strip()
        if ua_val.startswith("Mozilla/") and (cf_val or (updated.get("cf_clearance") or "").strip()):
            updated["user_agent"] = ua_val
        updated["enabled"] = bool(updated.pop("_reconnect_enabled", updated.get("enabled", True)))
        updated.pop("auth_state", None)
        api = _make_api_for_profile(updated)
        try:
            status_code, response = api.request("GET", "/auth/me", timeout=15, retries=2)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Verification PR.Social impossible: {exc}")
        remote_user = response.get("user") if isinstance(response, dict) else None
        if status_code != 200 or not isinstance(remote_user, dict):
            raise HTTPException(status_code=401, detail=f"PR.Social a refuse le token (HTTP {status_code}). L'ancien token est conserve.")
        remote_id = remote_user.get("id")
        if remote_id is not None:
            try:
                remote_id = int(remote_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=502, detail="PR.Social a renvoye un identifiant de compte invalide.")
            if remote_id != int(user_id):
                raise HTTPException(status_code=409, detail="L'identite renvoyee par PR.Social ne correspond pas a ce profil.")
        _write_profile_config_atomic(cfg_path, updated)
        set_account_runtime_status(name, status="ok", status_note="")
        with _LIVE_ACCOUNT_LOCK:
            _LIVE_ACCOUNT_CACHE.pop(name, None)
        return {"ok": True, "name": name, "user_id": int(user_id), "username": remote_user.get("username", ""), "message": "Token verifie et enregistre."}
    finally:
        with SESSION_RENEW_LOCK:
            SESSION_RENEW_PENDING.discard(name)


@app.get("/api/accounts/{name}/live")
def api_account_live(name: str):
    p_dir, cfg_path = _account_paths(name)
    if not os.path.exists(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    # Bound read-only lookups with retry recovery so transient 4G/proxy drops don't blank the balance.
    def fetch_live(path: str):
        try:
            client = _make_api_for_profile(cfg)
            return client.request("GET", path, timeout=12, retries=2)
        except Exception as exc:
            return 0, {"error": str(exc)}

    with ThreadPoolExecutor(max_workers=3) as pool:
        me_future = pool.submit(fetch_live, "/auth/me")
        socials_future = pool.submit(fetch_live, "/profile/socials")
        warn_future = pool.submit(fetch_live, "/profile/warnings")
        st_me, me = me_future.result()
        st_s, s = socials_future.result()
        st_w, w = warn_future.result()

    accs = []
    seen_socials = set()
    if st_s == 200 and isinstance(s, dict):
        raw = list(s.get("accounts") or [])
        for pl in (s.get("platforms") or []):
            raw.extend(pl.get("accounts") or [])
        for a in raw:
            plat_k = str(a.get("platform") or "").strip().lower()
            ident_k = a.get("id") if a.get("id") is not None else str(a.get("username") or "").strip().lower()
            dedup_k = (plat_k, str(ident_k))
            if dedup_k in seen_socials:
                continue
            seen_socials.add(dedup_k)
            accs.append({"platform": a.get("platform"), "username": a.get("username"), "status": a.get("status")})

    warnings_payload = (
        {
            "count": int(w.get("count") or len(w.get("warnings") or [])),
            "warnings": w.get("warnings") or [],
        }
        if st_w == 200 and isinstance(w, dict)
        else {"count": 0, "warnings": []}
    )

    remote_user = me.get("user") if st_me == 200 and isinstance(me, dict) and isinstance(me.get("user"), dict) else None
    if remote_user is not None:
        rt_cur = (get_all_accounts_runtime().get(name) or {}).get("status", "ok")
        if rt_cur in ("auth_error", "proxy_error"):
            set_account_runtime_status(name, status="ok", status_note="")
    stale = False
    with _LIVE_ACCOUNT_LOCK:
        if remote_user is not None:
            cached = {
                "user": dict(remote_user),
                "socials": list(accs) if st_s == 200 else list((_LIVE_ACCOUNT_CACHE.get(name) or {}).get("socials") or []),
                "warnings": warnings_payload if st_w == 200 else dict((_LIVE_ACCOUNT_CACHE.get(name) or {}).get("warnings") or warnings_payload),
            }
            _LIVE_ACCOUNT_CACHE[name] = cached
            if not accs and st_s != 200:
                accs = list(cached["socials"])
            if st_w != 200 and cached.get("warnings"):
                warnings_payload = dict(cached["warnings"])
        elif st_me in (401, 403):
            _LIVE_ACCOUNT_CACHE.pop(name, None)
        else:
            cached = _LIVE_ACCOUNT_CACHE.get(name)
            if isinstance(cached, dict) and isinstance(cached.get("user"), dict):
                remote_user = dict(cached["user"])
                stale = True
                if not accs:
                    accs = list(cached.get("socials") or [])
                if st_w != 200 and isinstance(cached.get("warnings"), dict):
                    warnings_payload = dict(cached["warnings"])

    return {
        "me_status": st_me,
        "user": remote_user,
        "stale": stale,
        "warnings": warnings_payload,
        "socials": accs,
        "in_progress": [],
    }


class SocialStartVerifyReq(BaseModel):
    platform: str = "instagram"
    username: str


class SocialBioVerifyReq(BaseModel):
    account_id: int
    platform: str = "instagram"
    username: str


class IgPoolImportReq(BaseModel):
    raw_text: str = ""
    replace: bool = False


@app.post("/api/accounts/{name}/socials/start-verify")
def api_account_social_start_verify(name: str, req: SocialStartVerifyReq):
    _, cfg_path = _account_paths(name)
    if not os.path.exists(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    uname = (req.username or "").strip().lstrip("@")
    plat = (req.platform or "instagram").strip().lower()
    if not uname:
        raise HTTPException(status_code=400, detail="Nom d'utilisateur requis.")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    client = _make_api_for_profile(cfg)
    st, data = client.request("POST", "/profile/socials/start-verify", json_data={"platform": plat, "username": uname}, timeout=15)
    if st < 200 or st >= 300 or not isinstance(data, dict) or not data.get("ok"):
        err = data.get("error") or data.get("message") if isinstance(data, dict) else f"HTTP {st}"
        raise HTTPException(status_code=400, detail=str(err or f"Erreur PR.Social ({st})"))
    return {
        "ok": True,
        "account_id": data.get("account_id"),
        "code": data.get("code", ""),
        "platform": data.get("platform", plat),
        "username": data.get("username", uname),
    }


@app.post("/api/accounts/{name}/socials/bio-verify")
def api_account_social_bio_verify(name: str, req: SocialBioVerifyReq):
    _, cfg_path = _account_paths(name)
    if not os.path.exists(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    client = _make_api_for_profile(cfg)
    st, data = client.request(
        "POST",
        "/profile/socials/bio-verify",
        json_data={
            "account_id": int(req.account_id),
            "platform": (req.platform or "instagram").strip().lower(),
            "username": (req.username or "").strip().lstrip("@"),
        },
        timeout=25,
    )
    if 200 <= st < 300 and isinstance(data, dict) and data.get("ok"):
        with _LIVE_ACCOUNT_LOCK:
            _LIVE_ACCOUNT_CACHE.pop(name, None)
        return {"ok": True, "data": data}
    err = data.get("error") or data.get("message") if isinstance(data, dict) else f"HTTP {st}"
    raise HTTPException(status_code=400, detail=str(err or f"Vérification bio échouée ({st})"))


@app.get("/api/accounts/{name}/ig-pool")
def api_account_get_ig_pool(name: str):
    _, cfg_path = _account_paths(name)
    if not os.path.exists(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    pool = cfg.get("ig_cookies_pool") if isinstance(cfg.get("ig_cookies_pool"), dict) else {}
    return {"ok": True, "count": len(pool), "limit": 500, "usernames": sorted(pool.keys())}


@app.post("/api/accounts/{name}/ig-pool")
def api_account_save_ig_pool(name: str, req: IgPoolImportReq):
    _, cfg_path = _account_paths(name)
    if not os.path.exists(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    pool = {} if req.replace else dict(cfg.get("ig_cookies_pool") or {})
    raw = (req.raw_text or "").strip()
    added = 0
    if raw:
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                u = str(k or "").strip().lstrip("@").lower()
                if u and v and len(pool) < 500:
                    pool[u] = v
                    added += 1
        else:
            for line in raw.splitlines():
                ln = line.strip()
                if not ln or ln.startswith("#"):
                    continue
                sep = "|" if "|" in ln else (";" if ";" in ln and "=" not in ln.split(";", 1)[0] else "")
                if sep:
                    u_part, ck_part = ln.split(sep, 1)
                    u = u_part.strip().lstrip("@").lower()
                    ck = ck_part.strip()
                    if u and ck and len(pool) < 500:
                        pool[u] = ck
                        added += 1
    cfg["ig_cookies_pool"] = pool
    tmp_path = cfg_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, cfg_path)
    return {"ok": True, "added": added, "count": len(pool), "limit": 500, "usernames": sorted(pool.keys())}


@app.get("/api/accounts/{name}/distribution")
def api_task_distribution(name: str):
    p_dir = os.path.join(ACCOUNTS_BASE_DIR, name)
    cfg_path = os.path.join(p_dir, "config.json")
    if not os.path.exists(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    api = _make_api_for_profile(cfg)
    st, data = api.request("GET", "/tasks/available", params={"sort": "reward", "limit": 50})
    if st != 200 or not isinstance(data, dict):
        raise HTTPException(status_code=502, detail=f"Erreur PR.Social HTTP {st}")
    return {
        "platformCounts": data.get("platformCounts") or [],
        "exhausted_pairs": data.get("exhausted_pairs") or [],
        "has_more": data.get("has_more", False),
        "left": data.get("left", 0),
    }


@app.post("/api/accounts/{name}/unblock")
def api_unblock_active(name: str):
    p_dir = os.path.join(ACCOUNTS_BASE_DIR, name)
    cfg_path = os.path.join(p_dir, "config.json")
    if not os.path.exists(cfg_path):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    api = _make_api_for_profile(cfg)
    st, ip = api.get_active_tasks()
    cancelled = 0
    if st == 200 and isinstance(ip, dict):
        for t in ip.get("tasks", []):
            tid = t.get("task_id") or t.get("id")
            if tid:
                c_st, _ = api.cancel_task(int(tid))
                if c_st in (200, 201):
                    cancelled += 1
    return {"ok": True, "cancelled": cancelled}


@app.post("/api/audit")
def api_audit(req: StartWorkersReq):
    requested = list(dict.fromkeys(req.profiles))
    prof_map = {p["name"]: p for p in load_profiles(ACCOUNTS_BASE_DIR)}
    all_profs = [prof_map[n] for n in requested if n in prof_map]
    safe, errs, valids = validate_pc_accounts_safety(
        all_profs,
        parallel=req.parallel,
        check_online=True,
        api_factory=_make_api_for_profile,
    )
    runtime_map = get_all_accounts_runtime()
    eligible_names: List[str] = []
    skipped_notes: List[str] = []
    for prof in valids:
        ok_sched, reason = check_profile_schedule_eligibility(prof["config"], runtime_map.get(prof["name"]))
        if ok_sched:
            eligible_names.append(prof["name"])
        else:
            skipped_notes.append(f"[{prof['name']}] {reason}")
    return {
        "safe": safe and len(eligible_names) > 0,
        "errors": errs + skipped_notes,
        "valid_profiles": eligible_names,
    }


@app.post("/api/workers/start")
def api_start_workers(req: StartWorkersReq):
    requested = list(dict.fromkeys(req.profiles))
    exec_mode = (req.execution_mode or ("parallel" if req.parallel else "sequential")).strip().lower()
    if exec_mode not in ("sequential", "parallel", "relay"):
        raise HTTPException(status_code=400, detail="Mode d'exécution invalide (sequential, parallel ou relay).")
    if exec_mode == "relay":
        with worker_mgr.relay_lock:
            relay_busy = bool(worker_mgr.relay_state.get("active"))
        if relay_busy or worker_mgr.active_worker_names():
            raise HTTPException(
                status_code=409,
                detail="Un relais ou un worker est déjà en cours. Arrêtez l'exécution actuelle avant de lancer un nouveau groupe (anti-confusion).",
            )

    prof_map = {p["name"]: p for p in load_profiles(ACCOUNTS_BASE_DIR)}
    all_profs = [prof_map[n] for n in requested if n in prof_map]
    if not all_profs:
        raise HTTPException(status_code=400, detail="Aucun profil sélectionné.")

    license_manager = UniversalLicenseManager()
    license_key = license_manager.get_saved_key()
    license_ok, license_message, _license_info = license_manager.verify_key_with_cache(license_key, cache_seconds=10)
    if not license_ok:
        raise HTTPException(status_code=403, detail=license_message or "Une licence active est requise pour démarrer les tâches.")

    safe, errs, valids = validate_pc_accounts_safety(
        all_profs,
        parallel=(exec_mode == "parallel"),
        check_online=False,
        relay=(exec_mode == "relay"),
    )
    if not safe:
        raise HTTPException(status_code=400, detail=" | ".join(errs))

    runtime_map = get_all_accounts_runtime()
    eligible: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for prof in valids:
        ok_sched, reason = check_profile_schedule_eligibility(prof["config"], runtime_map.get(prof["name"]))
        if ok_sched:
            eligible.append(prof)
        else:
            skipped.append(f"[{prof['name']}] {reason}")
    if not eligible:
        raise HTTPException(status_code=400, detail=" | ".join(skipped) or "Aucun profil éligible (désactivé, hors plage ou quota atteint).")

    # Répartition multi-réseaux style ONYX (`pr_spread`) si activée
    profile_modes: Dict[str, str] = {p["name"]: req.mode for p in eligible}
    if req.spread_networks and len(eligible) > 1:
        profile_modes = compute_spread_modes(eligible, base_mode=req.mode, api_factory=_make_api_for_profile)
    if req.mode_map:
        for pname, pmode in req.mode_map.items():
            if pname in profile_modes and pmode:
                profile_modes[pname] = str(pmode)

    if exec_mode == "relay":
        slice_size = max(1, min(50, int(req.slice_tasks if req.slice_tasks is not None else DEFAULT_RELAY_SLICE)))
        target_per_profile = max(0, int(req.max_tasks or 0))
        inter_delay = max(0.05, float(req.inter_delay_sec if req.inter_delay_sec is not None else 12.0))
        total_accounts = len(eligible)
        cancel_event = threading.Event()

        relay_profiles: Dict[str, Dict[str, Any]] = {}
        for idx, prof in enumerate(eligible):
            pname = prof["name"]
            relay_profiles[pname] = {
                "slot": idx + 1,
                "status": "waiting",
                "note": "En file d'attente",
                "done": 0,
                "target": target_per_profile,
                "turns": 0,
                "empty_streak": 0,
                "cooldown_until": 0.0,
                "network": profile_modes.get(pname, req.mode),
                "last_run_at": "",
            }

        def _recalc_counts(st: Dict[str, Any]) -> None:
            profs_st = st["profiles"]
            st["active_accounts"] = sum(1 for p in profs_st.values() if p["status"] in ("running", "waiting", "paused_empty"))
            st["completed_accounts"] = sum(1 for p in profs_st.values() if p["status"] == "done")
            st["retired_accounts"] = sum(1 for p in profs_st.values() if p["status"] == "retired")
            st["total_done"] = sum(int(p["done"]) for p in profs_st.values())

        with worker_mgr.relay_lock:
            worker_mgr.relay_state = {
                "active": True,
                "mode": "relay",
                "started_at": time.strftime("%H:%M:%S"),
                "finished_at": "",
                "round": 1,
                "slice_size": slice_size,
                "inter_delay_sec": inter_delay,
                "pause_remaining_sec": 0.0,
                "pause_next_profile": "",
                "current_profile": eligible[0]["name"],
                "current_slot": 1,
                "next_profile": eligible[1]["name"] if total_accounts > 1 else "",
                "total_accounts": total_accounts,
                "active_accounts": total_accounts,
                "completed_accounts": 0,
                "retired_accounts": 0,
                "total_done": 0,
                "assigned_modes": dict(profile_modes),
                "profiles": relay_profiles,
            }

        with worker_mgr.sequence_lock:
            worker_mgr.sequence_cancel_events.add(cancel_event)

        first = eligible[0]
        first_wave = min(slice_size, target_per_profile) if target_per_profile > 0 else slice_size
        with worker_mgr.relay_lock:
            worker_mgr.relay_state["profiles"][first["name"]]["status"] = "running"
            worker_mgr.relay_state["profiles"][first["name"]]["note"] = "Vague Tour #1"
            worker_mgr.relay_state["profiles"][first["name"]]["last_run_at"] = time.strftime("%H:%M:%S")
        ok, msg = worker_mgr.start_worker(
            first["name"],
            platform_mode=profile_modes.get(first["name"], req.mode),
            max_tasks=first_wave,
            actions=req.actions,
            worker_index=0,
            worker_total=total_accounts,
            empty_patience=DEFAULT_RELAY_EMPTY_PATIENCE,
            turn_label="Relais Tour #1",
        )
        first_run_id = worker_mgr.get_run_id(first["name"]) if ok else ""
        if not ok:
            with worker_mgr.sequence_lock:
                worker_mgr.sequence_cancel_events.discard(cancel_event)
            with worker_mgr.relay_lock:
                worker_mgr.relay_state["active"] = False
            raise HTTPException(status_code=409, detail=msg)

        def _sleep_interruptible(seconds: float, next_name: str) -> bool:
            end_at = time.monotonic() + max(0.0, seconds)
            while not cancel_event.is_set():
                rem = end_at - time.monotonic()
                if rem <= 0:
                    break
                with worker_mgr.relay_lock:
                    worker_mgr.relay_state["pause_remaining_sec"] = round(rem, 1)
                    worker_mgr.relay_state["pause_next_profile"] = next_name
                if cancel_event.wait(min(0.5, rem)):
                    return False
            with worker_mgr.relay_lock:
                worker_mgr.relay_state["pause_remaining_sec"] = 0.0
                worker_mgr.relay_state["pause_next_profile"] = ""
            return not cancel_event.is_set()

        def _record_turn_outcome(pname: str, run_id: str, finished_clean: bool) -> int:
            summary = worker_mgr.get_worker_summary(pname, run_id)
            succ = max(0, int(summary.get("success_count") or 0))
            reason = str(summary.get("reason") or ("slice_done" if finished_clean else "timeout"))
            now_m = time.monotonic()
            with worker_mgr.relay_lock:
                pst = worker_mgr.relay_state["profiles"][pname]
                pst["done"] += succ
                pst["turns"] += 1
                if reason in ("auth_error", "warnings_limit", "no_socials", "license_error"):
                    pst["status"] = "retired"
                    pst["note"] = {
                        "auth_error": "Token expiré (retiré)",
                        "warnings_limit": "4/4 warnings (retiré)",
                        "no_socials": "Aucun réseau approuvé",
                        "license_error": "Licence invalide",
                    }.get(reason, reason)
                elif reason == "quota_reached" or (pst["target"] > 0 and pst["done"] >= pst["target"]):
                    pst["status"] = "done"
                    pst["note"] = f"Objectif atteint ({pst['done']})"
                elif reason == "proxy_error":
                    pst["empty_streak"] += 1
                    pst["cooldown_until"] = now_m + min(300.0, 90.0 * pst["empty_streak"])
                    pst["status"] = "paused_empty"
                    pst["note"] = "Erreur réseau/proxy (pause)"
                elif reason == "empty_queue" and succ == 0:
                    pst["empty_streak"] += 1
                    pst["cooldown_until"] = now_m + min(300.0, 60.0 * pst["empty_streak"])
                    pst["status"] = "paused_empty"
                    pst["note"] = "File vide (ré-essai auto)"
                elif reason == "timeout":
                    pst["cooldown_until"] = now_m + 30.0
                    pst["status"] = "waiting"
                    pst["note"] = f"Délai vague atteint ({pst['done']} OK)"
                else:
                    pst["empty_streak"] = 0
                    pst["cooldown_until"] = 0.0
                    pst["status"] = "waiting"
                    pst["note"] = f"{pst['done']} validée(s)"
                _recalc_counts(worker_mgr.relay_state)
            return succ

        def _relay_runner():
            round_num = 1
            try:
                finished_first = worker_mgr.wait_for_worker(
                    first["name"], first_run_id, cancel_event, timeout_sec=max(120.0, first_wave * 90.0)
                )
                round_successes = _record_turn_outcome(first["name"], first_run_id, finished_first)
                start_offset = 1

                while not cancel_event.is_set():
                    with worker_mgr.relay_lock:
                        profs_st = worker_mgr.relay_state["profiles"]
                        alive = [p for p in eligible if profs_st[p["name"]]["status"] not in ("done", "retired")]
                    if not alive:
                        break

                    launched_any_in_sweep = False
                    for idx in range(start_offset, len(eligible)):
                        if cancel_event.is_set():
                            break
                        prof = eligible[idx]
                        pname = prof["name"]
                        now_m = time.monotonic()
                        with worker_mgr.relay_lock:
                            pst = worker_mgr.relay_state["profiles"][pname]
                            if pst["status"] in ("done", "retired"):
                                continue
                            if pst["cooldown_until"] > now_m:
                                continue
                            rem_target = (pst["target"] - pst["done"]) if pst["target"] > 0 else slice_size
                            if pst["target"] > 0 and rem_target <= 0:
                                pst["status"] = "done"
                                _recalc_counts(worker_mgr.relay_state)
                                continue
                            wave_limit = min(slice_size, rem_target) if pst["target"] > 0 else slice_size
                            next_cands = [
                                eligible[(idx + off) % total_accounts]["name"]
                                for off in range(1, total_accounts + 1)
                                if worker_mgr.relay_state["profiles"][eligible[(idx + off) % total_accounts]["name"]]["status"] not in ("done", "retired")
                            ]
                            next_name = next_cands[0] if next_cands else ""

                        no_px = not (prof["config"].get("proxy") or "").strip()
                        pause_s = inter_delay + (random.uniform(0.0, 3.0) if no_px else 0.0)
                        if not _sleep_interruptible(pause_s, pname):
                            break

                        with worker_mgr.relay_lock:
                            worker_mgr.relay_state["round"] = round_num
                            worker_mgr.relay_state["current_profile"] = pname
                            worker_mgr.relay_state["current_slot"] = idx + 1
                            worker_mgr.relay_state["next_profile"] = next_name
                            worker_mgr.relay_state["profiles"][pname]["status"] = "running"
                            worker_mgr.relay_state["profiles"][pname]["note"] = f"Vague Tour #{round_num}"
                            worker_mgr.relay_state["profiles"][pname]["last_run_at"] = time.strftime("%H:%M:%S")

                        with worker_mgr.sequence_lock:
                            if cancel_event.is_set():
                                break
                            ok_n, _ = worker_mgr.start_worker(
                                pname,
                                platform_mode=profile_modes.get(pname, req.mode),
                                max_tasks=wave_limit,
                                actions=req.actions,
                                worker_index=idx,
                                worker_total=total_accounts,
                                empty_patience=DEFAULT_RELAY_EMPTY_PATIENCE,
                                turn_label=f"Relais Tour #{round_num}",
                            )
                            run_id_n = worker_mgr.get_run_id(pname) if ok_n else ""
                        if not ok_n:
                            continue
                        launched_any_in_sweep = True
                        fin_n = worker_mgr.wait_for_worker(
                            pname, run_id_n, cancel_event, timeout_sec=max(120.0, wave_limit * 90.0)
                        )
                        round_successes += _record_turn_outcome(pname, run_id_n, fin_n)

                    if cancel_event.is_set():
                        break

                    with worker_mgr.relay_lock:
                        profs_st = worker_mgr.relay_state["profiles"]
                        alive = [p for p in eligible if profs_st[p["name"]]["status"] not in ("done", "retired")]
                        earliest_wait = 0.0
                        if alive and not any(profs_st[p["name"]]["cooldown_until"] <= time.monotonic() for p in alive):
                            earliest_wait = max(1.0, min(profs_st[p["name"]]["cooldown_until"] for p in alive) - time.monotonic())
                    if not alive:
                        break
                    if earliest_wait > 0:
                        if not _sleep_interruptible(earliest_wait, alive[0]["name"]):
                            break
                    elif not launched_any_in_sweep or round_successes == 0:
                        if not _sleep_interruptible(max(5.0, inter_delay), alive[0]["name"]):
                            break

                    round_num += 1
                    round_successes = 0
                    start_offset = 0
                    with worker_mgr.relay_lock:
                        worker_mgr.relay_state["round"] = round_num
            finally:
                with worker_mgr.sequence_lock:
                    worker_mgr.sequence_cancel_events.discard(cancel_event)
                with worker_mgr.relay_lock:
                    worker_mgr.relay_state["active"] = False
                    worker_mgr.relay_state["pause_remaining_sec"] = 0.0
                    worker_mgr.relay_state["current_profile"] = ""
                    worker_mgr.relay_state["finished_at"] = time.strftime("%H:%M:%S")
                    for pst in worker_mgr.relay_state.get("profiles", {}).values():
                        if pst["status"] == "running":
                            pst["status"] = "waiting"

        threading.Thread(target=_relay_runner, name="pr-relay-runner", daemon=True).start()
        return {
            "ok": True,
            "started": [first["name"]],
            "mode": "relay",
            "slice_size": slice_size,
            "total_accounts": total_accounts,
            "queue": [p["name"] for p in eligible],
            "assigned_modes": profile_modes,
            "skipped": skipped,
        }

    if exec_mode == "sequential" and len(eligible) > 1:
        cancel_event = threading.Event()
        inter_delay = max(1.0, float(req.inter_delay_sec if req.inter_delay_sec is not None else 10.0))
        with worker_mgr.sequence_lock:
            worker_mgr.sequence_cancel_events.add(cancel_event)
            first = eligible[0]
            ok, msg = worker_mgr.start_worker(
                first["name"],
                platform_mode=profile_modes.get(first["name"], req.mode),
                max_tasks=req.max_tasks,
                actions=req.actions,
                worker_index=0,
                worker_total=1,
            )
            first_run_id = worker_mgr.get_run_id(first["name"]) if ok else ""
        if not ok:
            with worker_mgr.sequence_lock:
                worker_mgr.sequence_cancel_events.discard(cancel_event)
            raise HTTPException(status_code=409, detail=msg)

        def _seq_runner():
            try:
                # CORRIGÉ : attendre la fin RÉELLE du 1er profil avant de démarrer le 2e !
                if not worker_mgr.wait_for_worker(first["name"], first_run_id, cancel_event):
                    return
                for profile in eligible[1:]:
                    if cancel_event.is_set():
                        break
                    jitter = random.uniform(0.0, 3.0) if not (profile["config"].get("proxy") or "").strip() else 0.0
                    if cancel_event.wait(inter_delay + jitter):
                        break
                    with worker_mgr.sequence_lock:
                        if cancel_event.is_set():
                            break
                        ok_n, _ = worker_mgr.start_worker(
                            profile["name"],
                            platform_mode=profile_modes.get(profile["name"], req.mode),
                            max_tasks=req.max_tasks,
                            actions=req.actions,
                            worker_index=0,
                            worker_total=1,
                        )
                        run_id_n = worker_mgr.get_run_id(profile["name"]) if ok_n else ""
                    if not ok_n:
                        continue
                    if not worker_mgr.wait_for_worker(profile["name"], run_id_n, cancel_event):
                        break
            finally:
                with worker_mgr.sequence_lock:
                    worker_mgr.sequence_cancel_events.discard(cancel_event)

        threading.Thread(target=_seq_runner, name="pr-seq-runner", daemon=True).start()
        return {
            "ok": True,
            "started": [first["name"]],
            "mode": "sequential",
            "queue": [p["name"] for p in eligible],
            "assigned_modes": profile_modes,
            "skipped": skipped,
        }

    if exec_mode == "parallel":
        ram_ok, ram_pct = is_ram_below_limit(req.ram_max_percent)
        if not ram_ok:
            raise HTTPException(
                status_code=400,
                detail=f"Garde-fou RAM : mémoire système à {ram_pct:.0f}% (seuil max {req.ram_max_percent}%). Libérez de la RAM ou augmentez le seuil.",
            )

        total_slots = len(eligible)
        window = min(total_slots, int(req.max_concurrent)) if (req.max_concurrent and int(req.max_concurrent) > 0) else total_slots
        stagger = max(0.0, float(req.stagger_sec if req.stagger_sec is not None else 4.0))

        first = eligible[0]
        ok, msg = worker_mgr.start_worker(
            first["name"],
            platform_mode=profile_modes.get(first["name"], req.mode),
            max_tasks=req.max_tasks,
            actions=req.actions,
            worker_index=0,
            worker_total=total_slots,
        )
        if not ok and total_slots == 1:
            raise HTTPException(status_code=409, detail=msg)
        started = [first["name"]] if ok else []

        if total_slots > 1:
            cancel_event = threading.Event()
            with worker_mgr.sequence_lock:
                worker_mgr.sequence_cancel_events.add(cancel_event)

            def _parallel_window_runner():
                last_launch = time.monotonic()
                try:
                    for idx, prof in enumerate(eligible[1:], start=1):
                        while not cancel_event.is_set():
                            active_now = worker_mgr.active_worker_names()
                            ram_ok_now, _ = is_ram_below_limit(req.ram_max_percent)
                            stagger_ok = (time.monotonic() - last_launch) >= stagger
                            if len(active_now) < window and ram_ok_now and stagger_ok:
                                break
                            if cancel_event.wait(0.35):
                                return
                        if cancel_event.is_set():
                            return
                        with worker_mgr.sequence_lock:
                            if cancel_event.is_set():
                                return
                            ok_i, _ = worker_mgr.start_worker(
                                prof["name"],
                                platform_mode=profile_modes.get(prof["name"], req.mode),
                                max_tasks=req.max_tasks,
                                actions=req.actions,
                                worker_index=idx,
                                worker_total=total_slots,
                            )
                        if ok_i:
                            last_launch = time.monotonic()
                finally:
                    with worker_mgr.sequence_lock:
                        worker_mgr.sequence_cancel_events.discard(cancel_event)

            threading.Thread(target=_parallel_window_runner, name="pr-window-runner", daemon=True).start()

        return {
            "ok": True,
            "started": started,
            "mode": "sliding_window" if window < total_slots else "parallel",
            "window": window,
            "queue": [p["name"] for p in eligible],
            "assigned_modes": profile_modes,
            "skipped": skipped,
        }

    # Un seul profil en séquentiel
    p = eligible[0]
    ok, msg = worker_mgr.start_worker(
        p["name"],
        platform_mode=profile_modes.get(p["name"], req.mode),
        max_tasks=req.max_tasks,
        actions=req.actions,
        worker_index=0,
        worker_total=1,
    )
    if not ok:
        raise HTTPException(status_code=409, detail=msg)
    return {"ok": True, "started": [p["name"]], "mode": "single", "assigned_modes": profile_modes, "skipped": skipped}


@app.post("/api/workers/stop/{name}")
def api_stop_worker(name: str):
    ok, msg = worker_mgr.stop_worker(name)
    return {"ok": ok, "message": msg}


@app.post("/api/workers/stop-all")
def api_stop_all_workers():
    stopped = worker_mgr.stop_all()
    return {"ok": True, "stopped": stopped, "message": f"Arrêt demandé pour {len(stopped)} worker(s); la file séquentielle est annulée."}


@app.post("/api/workers/logs/clear")
def api_clear_worker_logs():
    cleared = worker_mgr.clear_logs()
    return {"ok": True, "cleared": cleared}


@app.get("/api/workers/status")
def api_workers_status():
    return {"workers": worker_mgr.status(), "relay": worker_mgr.get_relay_state()}


# ==============================================================================
# POINT D'ENTRÉE WORKER ISOLÉ (MODE HTTP PUR)
# ==============================================================================
def _run_isolated_http_worker(
    profile_name: str,
    mode: str = "all",
    max_tasks: Optional[int] = None,
    actions: Optional[List[str]] = None,
    worker_index: int = 0,
    worker_total: int = 1,
    empty_patience: int = 0,
):
    engine = _create_http_worker_engine(profile_name, worker_index=worker_index, worker_total=worker_total)
    engine.run_all(platforms=_platforms_for_mode(mode), max_tasks=max_tasks, actions=actions, max_empty_polls=max(0, int(empty_patience or 0)))


def _platforms_for_mode(mode):
    if mode == "all":
        return None
    if mode == "non_instagram":
        return "non_instagram"
    if mode == "instagram":
        return ["instagram"]
    return [mode]


def _create_http_worker_engine(profile_name, worker_index: int = 0, worker_total: int = 1):
    p_dir = os.path.join(ACCOUNTS_BASE_DIR, profile_name)
    cfg_path = os.path.join(p_dir, "config.json")
    if not os.path.exists(cfg_path):
        raise FileNotFoundError(f"Configuration de profil introuvable: {cfg_path}")

    cfg = json.load(open(cfg_path, encoding="utf-8"))
    from pc_bot.http_action_engine import UniversalSilentEngine

    engine = UniversalSilentEngine(
        pr_token=clean_token(cfg.get("token", "")),
        cf_clearance=(cfg.get("cf_clearance") or "").strip(),
        ig_cookies=normalize_cookie_value(cfg.get("ig_cookies")),
        yt_cookies=normalize_cookie_value(cfg.get("yt_cookies")),
        tt_cookies=normalize_cookie_value(cfg.get("tt_cookies")),
        config_paths=[cfg_path],
        proxy=(cfg.get("proxy") or "").strip(),
        user_agent=(cfg.get("user_agent") or "").strip(),
        profile_name=profile_name,
        profile_dir=p_dir,
        delay_min=cfg.get("delay_min"),
        delay_max=cfg.get("delay_max"),
        worker_index=worker_index,
        worker_total=worker_total,
        daily_cap=int(cfg.get("daily_cap") or 0),
        profile_config=cfg,
    )

    return engine


def _open_app_window(url: str):
    """Ouvre l'interface en fenêtre applicative native (--app=) si Chrome/Edge est présent, sinon navigateur."""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for exe in candidates:
        if os.path.exists(exe):
            try:
                subprocess.Popen([exe, f"--app={url}", "--window-size=1360,840"])
                return
            except Exception:
                pass
    webbrowser.open(url)


def _is_prsocial_web_running(host: str, port: int) -> bool:
    import urllib.request
    probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    try:
        with urllib.request.urlopen(f"http://{probe_host}:{port}/api/auth/state", timeout=1.2) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and "setup_required" in data
    except Exception:
        return False


def _pick_free_port(host: str, preferred_port: int) -> Optional[int]:
    import socket
    bind_host = host or "127.0.0.1"
    for candidate in range(preferred_port, preferred_port + 25):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((bind_host, candidate))
                return candidate
            except OSError:
                continue
    return None


def _show_desktop_notice(title: str, message: str, error: bool = False):
    if sys.stdout:
        print(f"[{title}] {message}")
    if sys.platform == "win32":
        try:
            import ctypes
            flags = 0x10 if error else 0x40
            ctypes.windll.user32.MessageBoxW(0, message, title, flags)
        except Exception:
            pass


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="PR.Social Bot PC — Interface Web & Mode HTTP")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--run-worker", default="", help="Lance un profil isolé en mode HTTP pur")
    parser.add_argument("--mode", default="all")
    parser.add_argument("--max-tasks", type=int, default=None)
    parser.add_argument("--action", action="append", default=[])
    parser.add_argument("--worker-index", type=int, default=0)
    parser.add_argument("--worker-total", type=int, default=1)
    parser.add_argument("--empty-patience", type=int, default=0)
    args = parser.parse_args()

    if args.run_worker:
        _run_isolated_http_worker(
            args.run_worker,
            mode=args.mode,
            max_tasks=args.max_tasks,
            actions=args.action,
            worker_index=args.worker_index,
            worker_total=args.worker_total,
            empty_patience=args.empty_patience,
        )
    else:
        if _is_prsocial_web_running(args.host, args.port):
            url = f"http://{args.host}:{args.port}"
            if sys.stdout:
                print(f"Interface Web PR.Social Bot PC déjà active sur {url}")
            if not args.no_browser:
                _open_app_window(url)
            sys.exit(0)

        active_port = _pick_free_port(args.host, args.port)
        if active_port is None:
            _show_desktop_notice(
                "PR.Social Bot PC",
                f"Impossible de démarrer le serveur local : les ports {args.port}-{args.port + 24} sont déjà occupés.",
                error=True,
            )
            sys.exit(1)

        url = f"http://{args.host}:{active_port}"
        if sys.stdout:
            print(f"Interface Web PR.Social Bot PC démarrée sur {url}")
        if not args.no_browser:
            threading.Timer(1.0, lambda: _open_app_window(url)).start()
        uvicorn.run(app, host=args.host, port=active_port, log_level="warning", access_log=False, log_config=None)
