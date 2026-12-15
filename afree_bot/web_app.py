#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AFree Boost Pro — Serveur Web local (FastAPI + InstAddr + Shorts Like +1★)."""

import json
import os
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

try:
    import psutil
except ImportError:
    psutil = None

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
import uvicorn

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from afree_bot.afree_api import AFreeAPI, STARS_PER_USDT
from afree_bot.device_proof import DeviceProofSigner
from afree_bot.afree_engine import (
    _extract_stars_value,
    afree_worker_mgr,
    delete_afree_account,
    load_afree_accounts,
    save_afree_account,
)
from afree_bot.instaddr_client import InstAddrClient
from pc_bot.license_manager import UniversalLicenseManager

WEB_UI_PATH = os.environ.get("AFREE_WEB_UI_PATH") or (
    os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)), "afree_bot", "web_ui", "index.html")
    if getattr(sys, "frozen", False)
    else os.path.join(current_dir, "web_ui", "index.html")
)

app = FastAPI(title="AFree Boost Pro")

_PREV_ANDROID_METRICS = None
_PREV_PC_METRICS = None
_AFREE_DEVICE_ID_LOCK = threading.Lock()


def _get_afree_device_id() -> str:
    """Return one persistent UUID tied to the device proof key on this install."""
    data_dir = os.environ.get("AFREE_DATA_DIR") or os.path.join(os.path.expanduser("~"), "afree_bot_data")
    os.makedirs(data_dir, exist_ok=True)
    device_id_path = os.path.join(data_dir, "auth_device_id")
    with _AFREE_DEVICE_ID_LOCK:
        try:
            with open(device_id_path, "r", encoding="ascii") as handle:
                existing = str(uuid.UUID(handle.read().strip()))
            return existing
        except (OSError, ValueError, AttributeError):
            # Old builds rotated the ID on every CAPTCHA load. Rotate the
            # associated key once so server-side key/device binding starts clean.
            DeviceProofSigner.reset_persisted_key()
            device_id = str(uuid.uuid4())
            temp_path = device_id_path + ".tmp"
            with open(temp_path, "w", encoding="ascii") as handle:
                handle.write(device_id)
            os.replace(temp_path, device_id_path)
            return device_id


class LicenseActivateReq(BaseModel):
    license_key: str


class InstAddrInboxReq(BaseModel):
    email: str = ""
    cookies: Dict[str, str] = {}


class InstAddrAutoProbeReq(BaseModel):
    max_attempts: int = 5
    proxy: str = ""


class AFreeRequestCodeReq(BaseModel):
    phone: str
    captcha_id: str
    captcha_answer: str
    device_id: str = ""


class AFreeEmailRequestReq(BaseModel):
    email: str
    captcha_id: str
    captcha_answer: str
    device_id: str
    purpose: str = "login"
    proxy: str = ""


class AFreeVerifyReq(BaseModel):
    profile_name: str = ""
    phone: str
    code: str
    device_id: str = ""
    email: str = ""
    instaddr_cookies: Dict[str, str] = {}
    proxy: str = ""


class AFreeEmailVerifyReq(BaseModel):
    profile_name: str = ""
    email: str
    code: str
    challenge_id: str
    device_id: str
    purpose: str = "login"
    proxy: str = ""


class AFreeImportTokenReq(BaseModel):
    profile_name: str
    user_id: str
    token: str
    phone: str = ""
    email: str = ""
    proxy: str = ""


class AFreeStartWorkerReq(BaseModel):
    profile_name: str
    max_likes: int = 0
    actions: Optional[List[str]] = None
    speed: str = "rapide"
    sort_order: str = "oldest"


class AFreeAutoWithdrawReq(BaseModel):
    enabled: bool = True
    usdt_wallet: str = ""
    usdt_network: str = "TRC20"
    withdraw_min_usdt: float = 50.0


def _user_stat_count(data: Dict[str, Any], aliases: tuple) -> Optional[int]:
    """Read a count from AFree's current and legacy userstats response shapes."""
    roots = [data]
    for key in ("data", "stats", "user", "userStats"):
        value = data.get(key)
        if isinstance(value, dict):
            roots.append(value)
    for root in roots:
        for key in aliases:
            value = root.get(key)
            if isinstance(value, bool) or value is None:
                continue
            if isinstance(value, (list, tuple, set)):
                return len(value)
            if isinstance(value, dict):
                value = value.get("count")
            try:
                number = float(value)
                if number >= 0 and number.is_integer():
                    return int(number)
            except (TypeError, ValueError):
                continue
    return None


@app.get("/health")
@app.get("/api/health")
def health_check():
    """Cheap local readiness probe; must not contact the license service."""
    return {"ok": True, "service": "afree-boost-pro"}


def _read_android_telemetry() -> Optional[Dict[str, Any]]:
    try:
        from java import jclass  # type: ignore

        raw = jclass("com.afree.bot.BotServerService").getTelemetryJson()
        return json.loads(str(raw)) if raw else None
    except Exception:
        return None


@app.get("/", response_class=HTMLResponse)
def index():
    if os.path.isfile(WEB_UI_PATH):
        with open(WEB_UI_PATH, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read(), headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    return HTMLResponse("<h1>Interface AFree introuvable</h1>", status_code=404)


@app.get("/web_ui/dashboard-background.mp4")
def afree_dashboard_background_video():
    video_path = os.path.join(os.path.dirname(WEB_UI_PATH), "dashboard-background.mp4")
    if not os.path.isfile(video_path):
        raise HTTPException(status_code=404, detail="Vidéo de fond introuvable.")
    return FileResponse(video_path, media_type="video/mp4")


@app.get("/web_ui/bg.jpg")
def afree_background_image():
    bg_path = os.path.join(os.path.dirname(WEB_UI_PATH), "bg.jpg")
    if not os.path.isfile(bg_path):
        raise HTTPException(status_code=404, detail="Image de fond introuvable.")
    return FileResponse(bg_path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/web_ui/pc-bg.jpg")
def afree_pc_background_image():
    bg_path = os.path.join(os.path.dirname(WEB_UI_PATH), "pc-bg.jpg")
    if not os.path.isfile(bg_path):
        bg_path = os.path.join(os.path.dirname(WEB_UI_PATH), "bg.jpg")
    if not os.path.isfile(bg_path):
        raise HTTPException(status_code=404, detail="Image de fond PC introuvable.")
    return FileResponse(bg_path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/web_ui/logo.png")
def afree_logo_image():
    logo_path = os.path.join(os.path.dirname(WEB_UI_PATH), "logo.png")
    if not os.path.isfile(logo_path):
        raise HTTPException(status_code=404, detail="Logo introuvable.")
    return FileResponse(logo_path, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/license/status")
def api_license_status(refresh: bool = False):
    manager = UniversalLicenseManager()
    key = manager.get_saved_key()
    valid, message, info = manager.verify_key_with_cache(key, cache_seconds=0 if refresh else 10)
    info = info if isinstance(info, dict) else {}
    status = str(info.get("status") or ("ACTIVE" if valid else ("MISSING" if not key else "INVALID")))
    return {
        "valid": bool(valid),
        "status": status,
        "message": message if not valid else ("Appareil approuvé automatiquement" if info.get("auto_approved") else "Clé validée"),
        "days_left": info.get("days_left"),
        "expires_at": info.get("expires_at"),
        "device_id": manager.device_id,
    }


@app.post("/api/license/activate")
def api_license_activate(req: LicenseActivateReq):
    clean_key = (req.license_key or "").strip().upper()
    if not clean_key or len(clean_key) < 6:
        raise HTTPException(status_code=400, detail="Veuillez saisir une clé de licence valide.")
    manager = UniversalLicenseManager()
    ok, msg, info = manager.activate_key(clean_key)
    if not ok:
        raise HTTPException(status_code=400, detail=msg or "Clé refusée.")
    manager._save_license_receipt(clean_key, info if isinstance(info, dict) else {})
    return {"ok": True, "message": msg or "Licence activée.", "device_id": manager.device_id, "info": info or {}}


@app.get("/api/system/metrics")
def api_system_metrics():
    global _PREV_ANDROID_METRICS, _PREV_PC_METRICS
    if psutil is not None:
        cpu = float(psutil.cpu_percent(interval=None))
        ram = float(psutil.virtual_memory().percent)
        c = psutil.net_io_counters()
        now = time.monotonic()
        tot = int(c.bytes_sent + c.bytes_recv)
        prev = _PREV_PC_METRICS
        _PREV_PC_METRICS = (now, tot)
        rate = 0.0 if not prev or now <= prev[0] else max(0.0, tot - prev[1]) / (now - prev[0]) / (1024 * 1024)
        return {"available": True, "cpu": round(cpu, 1), "ram": round(ram, 1), "network_mbps": round(rate, 3)}

    bridge = _read_android_telemetry()
    if not bridge:
        return {"available": False, "cpu": None, "ram": None, "network_mbps": None}
    now = time.monotonic()
    cpu_sec = float(bridge.get("app_cpu_ms") or 0) / 1000.0
    cores = max(1.0, float(bridge.get("cpu_count") or 1))
    net_b = int(bridge.get("net_bytes") or 0)
    prev = _PREV_ANDROID_METRICS
    _PREV_ANDROID_METRICS = (now, cpu_sec, net_b)
    cpu = 0.0
    rate = 0.0
    if prev and now > prev[0]:
        dt = now - prev[0]
        cpu = max(0.0, min(100.0, ((cpu_sec - prev[1]) / (dt * cores)) * 100.0))
        rate = max(0.0, net_b - prev[2]) / dt / (1024 * 1024)
    return {
        "available": True,
        "cpu": round(cpu, 1),
        "ram": round(float(bridge.get("ram_percent") or 0.0), 1),
        "network_mbps": round(rate, 3),
    }


@app.post("/api/afree/instaddr/generate")
def api_instaddr_generate():
    try:
        client = InstAddrClient()
        res = client.create_email()
        return {"ok": True, **res}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Erreur InstAddr : {exc}")


@app.post("/api/afree/instaddr/inbox")
def api_instaddr_inbox(req: InstAddrInboxReq):
    try:
        client = InstAddrClient(cookies=req.cookies)
        msgs = client.fetch_inbox(req.email)
        return {"ok": True, "messages": msgs}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Erreur lecture boîte InstAddr : {exc}")


def _solve_captcha_math(question: str) -> str:
    import re as _re
    m = _re.search(r"(-?\d+)\s*([+\-×x*])\s*(-?\d+)", str(question or ""))
    if not m:
        return ""
    a, op, b = int(m.group(1)), m.group(2), int(m.group(3))
    if op == "+":
        return str(a + b)
    if op == "-":
        return str(a - b)
    return str(a * b)


@app.post("/api/afree/instaddr/auto-register-probe")
def api_instaddr_auto_probe(req: InstAddrAutoProbeReq):
    """Generate multiple random InstAddr addresses and test automatically against AFree register."""
    attempts_limit = max(1, min(8, int(req.max_attempts or 5)))
    tried_domains = set()
    attempts: List[Dict[str, Any]] = []
    api = AFreeAPI(proxy=req.proxy)

    for idx in range(attempts_limit):
        try:
            ia = InstAddrClient()
            created = ia.create_email()
            email = str(created.get("email") or "").strip().lower()
            cookies = created.get("cookies") or {}
        except Exception as exc:
            attempts.append({"email": "", "accepted": False, "error": f"InstAddr: {exc}"})
            continue

        dom = email.split("@", 1)[1] if "@" in email else ""
        if dom in tried_domains and idx + 1 < attempts_limit:
            attempts.append({"email": email, "accepted": False, "error": f"Domaine @{dom} déjà testé"})
            continue
        if dom:
            tried_domains.add(dom)

        try:
            st_c, cap = api.get_captcha()
            if st_c != 200 or not isinstance(cap, dict):
                attempts.append({"email": email, "accepted": False, "error": f"CAPTCHA HTTP {st_c}"})
                continue
            ans = _solve_captcha_math(cap.get("question", ""))
            if not ans:
                attempts.append({"email": email, "accepted": False, "error": "CAPTCHA non arithmétique"})
                continue
            dev_id = f"afree-{uuid.uuid4().hex[:14]}"
            st_r, data = api.request_email_code(
                email=email,
                captcha_id=str(cap.get("id") or ""),
                captcha_answer=ans,
                device_id=dev_id,
                purpose="register",
            )
            if 200 <= st_r < 300 and isinstance(data, dict) and data.get("challengeId"):
                attempts.append({"email": email, "accepted": True, "error": ""})
                return {
                    "ok": True,
                    "accepted": True,
                    "email": email,
                    "cookies": cookies,
                    "device_id": dev_id,
                    "challenge_id": str(data.get("challengeId")),
                    "attempts": attempts,
                }
            err = (data.get("error") or data.get("message") or f"HTTP {st_r}") if isinstance(data, dict) else f"HTTP {st_r}"
            attempts.append({"email": email, "accepted": False, "error": str(err)})
            if "dans " in str(err).lower() and "s" in str(err).lower():
                break
        except Exception as exc:
            attempts.append({"email": email, "accepted": False, "error": str(exc)})
        if idx + 1 < attempts_limit:
            time.sleep(0.8)

    return {
        "ok": True,
        "accepted": False,
        "email": "",
        "cookies": {},
        "device_id": "",
        "challenge_id": "",
        "attempts": attempts,
    }


@app.get("/api/afree/auth/captcha")
def api_afree_captcha():
    api = AFreeAPI()
    st, data = api.get_captcha()
    if st != 200 or not isinstance(data, dict):
        raise HTTPException(status_code=502, detail=f"CAPTCHA AFree indisponible (HTTP {st}).")
    return {
        "ok": True,
        "id": data.get("id"),
        "question": data.get("question"),
        "device_id": _get_afree_device_id(),
    }


@app.post("/api/afree/auth/request-code")
def api_afree_request_code(req: AFreeRequestCodeReq):
    phone = "".join(ch for ch in (req.phone or "").strip() if ch.isdigit() or ch == "+")
    if not phone or len(phone) < 8:
        raise HTTPException(status_code=400, detail="Numéro mobile valide requis (ex: +261347281599).")
    if not (req.captcha_id or "").strip() or not (req.captcha_answer or "").strip():
        raise HTTPException(status_code=400, detail="Chargez et résolvez le CAPTCHA avant l'envoi du code.")
    dev_id = (req.device_id or "").strip() or _get_afree_device_id()
    api = AFreeAPI()
    try:
        st, data = api.request_code(phone=phone, captcha_id=req.captcha_id, captcha_answer=req.captcha_answer, device_id=dev_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Connexion AFree impossible : {exc}")
    if st < 200 or st >= 300:
        err = data.get("error") or data.get("message") or f"HTTP {st}" if isinstance(data, dict) else f"HTTP {st}"
        raise HTTPException(status_code=400, detail=f"Envoi SMS refusé : {err}")
    return {"ok": True, "device_id": dev_id, "phone": phone, "message": "Code SMS envoyé sur votre téléphone."}


@app.post("/api/afree/auth/verify")
def api_afree_verify(req: AFreeVerifyReq):
    phone = "".join(ch for ch in (req.phone or "").strip() if ch.isdigit() or ch == "+")
    code = (req.code or "").strip()
    if not phone or not code:
        raise HTTPException(status_code=400, detail="Numéro mobile et code SMS requis.")
    dev_id = (req.device_id or "").strip() or _get_afree_device_id()
    api = AFreeAPI(proxy=req.proxy)
    try:
        st, data = api.verify_code(phone=phone, code=code, device_id=dev_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Connexion AFree impossible : {exc}")
    if st < 200 or st >= 300 or not isinstance(data, dict):
        err = data.get("error") or data.get("message") if isinstance(data, dict) else f"HTTP {st}"
        raise HTTPException(status_code=400, detail=f"Vérification OTP refusée : {err}")

    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    uid = data.get("userId") or user.get("id") or user.get("_id")
    token = data.get("token") or data.get("accessToken") or ""
    username = data.get("username") or user.get("username") or f"afree_{uid}"
    if not uid or not token:
        raise HTTPException(status_code=502, detail="Réponse AFree incomplète (userId/token manquant).")

    prof_name = (req.profile_name or "").strip() or f"afree_{uid}"
    cfg = {
        "userId": uid,
        "username": username,
        "token": token,
        "phone": phone,
        "email": (req.email or "").strip(),
        "instaddr_cookies": req.instaddr_cookies or {},
        "deviceId": dev_id,
        "proxy": (req.proxy or "").strip(),
        "delay_min": 3.0,
        "delay_max": 6.0,
        "liked_ids": [],
    }
    save_afree_account(prof_name, cfg)
    return {"ok": True, "name": prof_name, "userId": uid, "username": username, "email": cfg["email"]}


@app.post("/api/afree/auth/email/request")
def api_afree_email_request(req: AFreeEmailRequestReq):
    email = (req.email or "").strip().lower()
    device_id = (req.device_id or "").strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Adresse e-mail invalide.")
    if not device_id:
        raise HTTPException(status_code=400, detail="Identifiant appareil manquant. Rechargez le CAPTCHA.")
    if req.purpose not in ("login", "register"):
        raise HTTPException(status_code=400, detail="Usage e-mail invalide (login ou register).")
    try:
        st, data = AFreeAPI(proxy=req.proxy).request_email_code(
            email=email,
            captcha_id=req.captcha_id,
            captcha_answer=req.captcha_answer,
            device_id=device_id,
            purpose=req.purpose,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Envoi du code e-mail impossible : {exc}")
    if st < 200 or st >= 300 or not isinstance(data, dict):
        err = (data.get("error") or data.get("message") or f"HTTP {st}") if isinstance(data, dict) else f"HTTP {st}"
        raise HTTPException(status_code=400, detail=f"AFree a refusé la demande : {err}")
    challenge_id = str(data.get("challengeId") or "").strip()
    if not challenge_id:
        raise HTTPException(status_code=502, detail="La réponse AFree ne contient pas le challenge OTP attendu.")
    return {
        "ok": True,
        "email": email,
        "device_id": device_id,
        "challenge_id": challenge_id,
        "message": data.get("message") or "Code e-mail envoyé. Consultez votre boîte de réception.",
    }


@app.post("/api/afree/auth/email/verify")
def api_afree_email_verify(req: AFreeEmailVerifyReq):
    email = (req.email or "").strip().lower()
    code = (req.code or "").strip()
    challenge_id = (req.challenge_id or "").strip()
    device_id = (req.device_id or "").strip()
    if not email or not code or not challenge_id or not device_id:
        raise HTTPException(status_code=400, detail="E-mail, code OTP et challenge de connexion sont obligatoires.")
    if req.purpose not in ("login", "register"):
        raise HTTPException(status_code=400, detail="Usage e-mail invalide (login ou register).")
    try:
        st, data = AFreeAPI(proxy=req.proxy).verify_email_code(
            email=email,
            code=code,
            challenge_id=challenge_id,
            device_id=device_id,
            purpose=req.purpose,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Vérification du code e-mail impossible : {exc}")
    if st < 200 or st >= 300 or not isinstance(data, dict):
        err = (data.get("error") or data.get("message") or f"HTTP {st}") if isinstance(data, dict) else f"HTTP {st}"
        raise HTTPException(status_code=400, detail=f"Code e-mail refusé par AFree : {err}")

    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    session_data = data.get("data") if isinstance(data.get("data"), dict) else {}
    uid = data.get("userId") or user.get("id") or user.get("_id") or session_data.get("userId")
    token = data.get("token") or data.get("accessToken") or session_data.get("token") or ""
    username = data.get("username") or user.get("username") or f"afree_{uid}"
    if not uid or not token:
        raise HTTPException(status_code=502, detail="OTP accepté, mais la réponse AFree ne contient pas userId/token.")

    prof_name = (req.profile_name or "").strip() or f"afree_{uid}"
    cfg = {
        "userId": uid,
        "username": username,
        "token": token,
        "phone": user.get("phone") or "",
        "email": email,
        "deviceId": device_id,
        "proxy": (req.proxy or "").strip(),
        "delay_min": 3.0,
        "delay_max": 6.0,
        "liked_ids": [],
    }
    save_afree_account(prof_name, cfg)
    return {"ok": True, "name": prof_name, "userId": uid, "username": username, "email": email}


@app.post("/api/afree/accounts/import-token")
def api_afree_import_token(req: AFreeImportTokenReq):
    uid = (req.user_id or "").strip()
    tok = (req.token or "").strip()
    if not uid or not tok:
        raise HTTPException(status_code=400, detail="userId et token requis.")
    prof_name = (req.profile_name or "").strip() or f"afree_{uid}"
    cfg = {
        "userId": uid,
        "username": prof_name,
        "token": tok,
        "phone": (req.phone or "").strip(),
        "email": (req.email or "").strip(),
        "deviceId": f"afree-{uuid.uuid4().hex[:12]}",
        "proxy": (req.proxy or "").strip(),
        "delay_min": 3.0,
        "delay_max": 6.0,
        "liked_ids": [],
    }
    save_afree_account(prof_name, cfg)
    return {"ok": True, "name": prof_name, "userId": uid}


@app.get("/api/afree/accounts")
def api_afree_accounts():
    w_status = afree_worker_mgr.status()
    items = []
    for acc in load_afree_accounts():
        c = acc["config"]
        st_w = w_status.get(acc["name"], {})
        stars = st_w.get("stars") if st_w.get("stars") is not None else c.get("last_stars")
        items.append({
            "name": acc["name"],
            "userId": c.get("userId"),
            "username": c.get("username") or acc["name"],
            "phone": c.get("phone") or "",
            "email": c.get("email") or "",
            "has_instaddr": bool(c.get("instaddr_cookies")),
            "instaddr_cookies": c.get("instaddr_cookies") or {},
            "stars": stars,
            "usdt": round(float(stars) / STARS_PER_USDT, 4) if isinstance(stars, (int, float)) else None,
            "liked_count": len(c.get("liked_ids") or []),
            "running": bool(st_w.get("running")),
            "likes_done": int(st_w.get("likes_done") or 0),
            "actions_done": int(st_w.get("actions_done") or 0),
            "stars_session": int(st_w.get("stars_session") or 0),
            "stars_per_hour": int(st_w.get("stars_per_hour") or 0),
        })
    return {"accounts": items}


@app.get("/api/afree/accounts/{name}/stars")
def api_afree_account_stars(name: str):
    acc = next((a for a in load_afree_accounts() if a["name"] == name), None)
    if not acc:
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = acc["config"]
    api = AFreeAPI(token=cfg.get("token", ""), user_id=cfg.get("userId"), proxy=cfg.get("proxy", ""))
    st, data = api.get_stars()
    if st != 200:
        raise HTTPException(status_code=502, detail=f"Lecture étoiles impossible (HTTP {st}).")
    sv = _extract_stars_value(data)
    if sv is not None:
        cfg["last_stars"] = sv
        save_afree_account(name, cfg)
    return {"ok": True, "stars": sv, "usdt": round(sv / STARS_PER_USDT, 4) if sv is not None else None, "raw": data}


@app.get("/api/afree/accounts/{name}/stats")
def api_afree_account_stats(name: str):
    acc = next((a for a in load_afree_accounts() if a["name"] == name), None)
    if not acc:
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = acc["config"]
    api = AFreeAPI(token=cfg.get("token", ""), user_id=cfg.get("userId"), proxy=cfg.get("proxy", ""))
    status, raw = api.get_user_stats()
    if status != 200 or not isinstance(raw, dict):
        raise HTTPException(status_code=502, detail=f"Statistiques AFree indisponibles (HTTP {status}).")

    stars = cfg.get("last_stars")
    stars_fresh = False
    star_status, star_data = api.get_stars()
    if star_status == 200 and isinstance(star_data, dict):
        live_stars = _extract_stars_value(star_data)
        if live_stars is not None:
            stars = live_stars
            cfg["last_stars"] = live_stars
            save_afree_account(name, cfg)
            stars_fresh = True

    return {
        "ok": True,
        "username": raw.get("username") or cfg.get("username") or name,
        "followers": _user_stat_count(raw, ("followers", "followerCount", "followersCount")),
        "following": _user_stat_count(raw, ("following", "followings", "followingCount", "followingsCount")),
        "shorts": _user_stat_count(raw, ("shorts", "shortsCount", "shortCount")),
        "videos": _user_stat_count(raw, ("videos", "videosCount", "videoCount")),
        "channels": _user_stat_count(raw, ("channels", "channelsCount", "channelCount")),
        "stars": stars,
        "stars_fresh": stars_fresh,
        "usdt": round(float(stars) / STARS_PER_USDT, 4) if isinstance(stars, (int, float)) else None,
        "updated_at": int(time.time()),
    }


@app.delete("/api/afree/accounts/{name}")
def api_afree_delete_account(name: str):
    afree_worker_mgr.stop(name)
    if not delete_afree_account(name):
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    return {"ok": True, "name": name}


@app.get("/api/afree/videos/preview")
def api_afree_preview_videos(profile_name: str = ""):
    acc = next((a for a in load_afree_accounts() if not profile_name or a["name"] == profile_name), None)
    cfg = acc["config"] if acc else {}
    api = AFreeAPI(token=cfg.get("token", ""), user_id=cfg.get("userId"), proxy=cfg.get("proxy", ""))
    st, videos = api.get_newest_shorts(pages=2, limit=10, exclude_liked=False, exclude_own=False)
    if st != 200:
        raise HTTPException(status_code=502, detail=f"Flux vidéos courtes indisponible (HTTP {st}).")
    out = []
    for v in videos[:20]:
        out.append({
            "id": v.get("id") if v.get("id") is not None else v.get("_id"),
            "title": v.get("title") or v.get("description") or "Vidéo courte AFree",
            "userId": v.get("userId"),
            "createdAt": v.get("createdAt") or v.get("created_at") or "",
            "likes": v.get("likesCount") if v.get("likesCount") is not None else v.get("likes", 0),
            "isLiked": bool(v.get("isLiked") or v.get("liked")),
        })
    return {"ok": True, "videos": out}


@app.post("/api/afree/workers/start")
def api_afree_worker_start(req: AFreeStartWorkerReq):
    manager = UniversalLicenseManager()
    ok_lic, msg_lic, _ = manager.verify_key_with_cache(manager.get_saved_key(), cache_seconds=10)
    if not ok_lic:
        raise HTTPException(status_code=403, detail=msg_lic or "Licence active requise.")
    try:
        started = afree_worker_mgr.start(
            req.profile_name,
            max_likes=max(0, int(req.max_likes or 0)),
            actions=req.actions,
            speed=req.speed,
            sort_order=req.sort_order,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not started:
        raise HTTPException(status_code=409, detail="Worker déjà actif sur ce profil.")
    return {"ok": True, "started": req.profile_name}


@app.post("/api/afree/workers/stop/{name}")
def api_afree_worker_stop(name: str):
    return {"ok": afree_worker_mgr.stop(name)}


@app.post("/api/afree/workers/stop-all")
def api_afree_worker_stop_all():
    return {"ok": True, "stopped": afree_worker_mgr.stop_all()}


@app.get("/api/afree/workers/status")
def api_afree_worker_status():
    return {"workers": afree_worker_mgr.status()}


@app.post("/api/afree/accounts/{name}/auto-withdraw")
def api_afree_set_auto_withdraw(name: str, req: AFreeAutoWithdrawReq):
    accounts = {a["name"]: a for a in load_afree_accounts()}
    acc = accounts.get(name)
    if not acc:
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = acc["config"]
    net = (req.usdt_network or "TRC20").strip().upper()
    if net not in ("TRC20", "ERC20"):
        raise HTTPException(status_code=400, detail="Réseau invalide : choisissez TRC20 ou ERC20.")
    wallet = (req.usdt_wallet or "").strip()
    if req.enabled and (len(wallet) < 20 or len(wallet) > 100):
        raise HTTPException(status_code=400, detail="Adresse USDT invalide (20 à 100 caractères).")
    cfg["auto_withdraw_enabled"] = bool(req.enabled)
    cfg["usdt_wallet"] = wallet
    cfg["usdt_network"] = net
    cfg["withdraw_min_usdt"] = max(50.0, float(req.withdraw_min_usdt or 50.0))
    save_afree_account(name, cfg)
    return {
        "ok": True,
        "auto_withdraw_enabled": cfg["auto_withdraw_enabled"],
        "usdt_wallet": wallet,
        "usdt_network": net,
        "withdraw_min_usdt": cfg["withdraw_min_usdt"],
    }


@app.post("/api/afree/accounts/{name}/withdraw-now")
def api_afree_withdraw_now(name: str, req: Optional[AFreeAutoWithdrawReq] = None):
    accounts = {a["name"]: a for a in load_afree_accounts()}
    acc = accounts.get(name)
    if not acc:
        raise HTTPException(status_code=404, detail="Profil introuvable.")
    cfg = acc["config"]
    wallet = ((req.usdt_wallet if req else "") or cfg.get("usdt_wallet") or "").strip()
    net = ((req.usdt_network if req else "") or cfg.get("usdt_network") or "TRC20").strip().upper()
    if net not in ("TRC20", "ERC20"):
        raise HTTPException(status_code=400, detail="Réseau invalide : choisissez TRC20 ou ERC20.")
    if len(wallet) < 20 or len(wallet) > 100:
        raise HTTPException(status_code=400, detail="Adresse USDT invalide (20 à 100 caractères).")
    amount_usdt = max(50.0, float((req.withdraw_min_usdt if req else None) or cfg.get("withdraw_min_usdt") or 50.0))
    api = AFreeAPI(token=cfg.get("token", ""), user_id=cfg.get("userId"), proxy=cfg.get("proxy", ""))
    st_w, res_w = api.save_usdt_wallet(wallet, net)
    if st_w not in (200, 201):
        raise HTTPException(status_code=400, detail=f"Erreur enregistrement wallet ({st_w}) : {res_w}")
    st_r, res_r = api.request_withdrawal(wallet, net, amount_usdt=amount_usdt)
    if st_r not in (200, 201):
        err = res_r.get("error") if isinstance(res_r, dict) else str(res_r)
        raise HTTPException(status_code=400, detail=f"Retrait refusé ({st_r}) : {err}")
    cfg["usdt_wallet"] = wallet
    cfg["usdt_network"] = net
    save_afree_account(name, cfg)
    return {"ok": True, "network": net, "wallet": wallet, "amount_usdt": amount_usdt, "response": res_r}


def _find_free_port(preferred: int = 8788) -> int:
    import socket
    for port in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
        except OSError:
            continue
    return preferred


if __name__ == "__main__":
    import urllib.request
    port = int(os.environ.get("AFREE_PORT") or _find_free_port(8788))
    url = f"http://127.0.0.1:{port}/"
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False, log_config=None)
    server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(50):
        try:
            with opener.open(f"http://127.0.0.1:{port}/health", timeout=1) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    if os.environ.get("AFREE_NO_BROWSER") == "1" or os.environ.get("AFREE_HEADLESS") == "1":
        try:
            while srv_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            server.should_exit = True
    else:
        try:
            import webview
            webview.create_window(
                "AFree Boost Pro",
                url,
                width=1024,
                height=576,
                resizable=True,
                background_color="#030816",
            )
            webview.start()
            server.should_exit = True
        except Exception:
            import webbrowser
            webbrowser.open(url)
            try:
                while srv_thread.is_alive():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                server.should_exit = True
