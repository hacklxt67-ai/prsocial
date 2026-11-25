import os
import sys
import hmac
import time
import hashlib
import secrets
import ipaddress
import posixpath
from collections import defaultdict
from urllib.parse import urlparse, unquote
from fastapi import FastAPI, Depends, HTTPException, Header, status, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse, RedirectResponse
from typing import Optional, List, Dict, Any

from database import init_db, query_one, query_all, execute_commit
from security import SecurityHelper
from schemas import (
    UserRegisterRequest, UserLoginRequest, TokenResponse,
    SocialAccountCreate, CampaignCreateRequest, TaskStartRequest,
    TaskProofSubmitRequest, DepositRequest, WithdrawalRequest,
    AdminDepositApproveRequest, AdminWithdrawalApproveRequest
)
from services.wallet_service import WalletService
from services.payment_provider import (
    to_dec, get_provider_config, normalize_currency_code, verify_webhook_timestamp,
    verify_nowpayments_ipn_signature, create_provider_deposit_intent,
    verify_external_deposit_with_provider, initiate_provider_payout,
    verify_external_payout_with_provider, lookup_provider_payout_by_external_id,
    classify_payout_status,
)
from services.task_engine import TaskDistributionEngine
from services.verification_engine import VerificationEngine
from services.email_service import is_valid_email, issue_verification_email
from pr_endpoints import router as pr_router

# Initialisation de la base de données
init_db()

app = FastAPI(
    title="L-Marchande Enterprise API",
    description="Plateforme d'engagement social & distribution de tâches haute performance",
    version="1.0.0"
)

# Configuration CORS restreinte (jamais "*" avec allow_credentials=True)
ALLOWED_ORIGINS = [
    o.strip() for o in os.environ.get(
        "L_MARCHANDE_CORS_ORIGINS",
        "http://localhost:8000,http://127.0.0.1:8000"
    ).split(",") if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Webhook-Signature"],
)

TRUST_PROXY = os.environ.get("L_MARCHANDE_TRUST_PROXY", "0").strip() == "1"
_RATE_BUCKETS: Dict[str, List[float]] = defaultdict(list)

def _check_rate_limit(key: str, limit: int = 30, window_sec: int = 60):
    now = time.time()
    q = [t for t in _RATE_BUCKETS[key] if now - t < window_sec]
    if len(q) >= limit:
        raise HTTPException(status_code=429, detail="Trop de tentatives. Réessayez dans une minute.")
    q.append(now)
    _RATE_BUCKETS[key] = q

def _norm_origin_tuple(url_str: str) -> Optional[tuple]:
    try:
        p = urlparse(url_str)
    except Exception:
        return None
    if not p.scheme or not p.hostname:
        return None
    scheme = p.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    port = p.port or (443 if scheme == "https" else 80)
    return (scheme, p.hostname.lower(), port)

_ALLOWED_ORIGIN_TUPLES = {t for o in ALLOWED_ORIGINS if (t := _norm_origin_tuple(o))}

def _validate_campaign_url(raw_url: str) -> str:
    u = (raw_url or "").strip()
    try:
        p = urlparse(u)
    except Exception:
        raise HTTPException(status_code=400, detail="URL cible invalide.")
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        raise HTTPException(status_code=400, detail="L'URL cible doit commencer par http:// ou https://.")
    host = p.hostname.lower()
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise HTTPException(status_code=400, detail="URL locale ou interne non autorisée.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(status_code=400, detail="Adresse IP privée ou réservée non autorisée.")
    except ValueError:
        pass
    return u

# Protection CSRF stricte (schéma + hôte + port exacts, support proxy) sur toutes les routes mutantes authentifiées par cookie
@app.middleware("http")
async def csrf_origin_guard(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        has_cookie = bool(request.cookies.get("pr_token"))
        has_bearer = bool(request.headers.get("authorization"))
        is_public_entry = request.url.path in ("/api/auth/login", "/api/auth/register")
        is_webhook = request.url.path.startswith("/api/wallet/webhook/")
        if has_cookie and not has_bearer and not is_webhook and not is_public_entry:
            origin = request.headers.get("origin")
            referer = request.headers.get("referer")
            check_url = origin or referer
            if not check_url:
                return JSONResponse({"detail": "Requête bloquée par la protection CSRF (Origin/Referer manquant)."}, status_code=403)
            req_tuple = _norm_origin_tuple(check_url)
            if not req_tuple:
                return JSONResponse({"detail": "Requête bloquée par la protection CSRF (Origin/Referer mal formé)."}, status_code=403)
            proto = request.headers.get("x-forwarded-proto", request.url.scheme) if TRUST_PROXY else request.url.scheme
            host_hdr = request.headers.get("x-forwarded-host", request.headers.get("host", "")) if TRUST_PROXY else request.headers.get("host", "")
            host_tuple = _norm_origin_tuple(f"{proto}://{host_hdr}")
            if req_tuple not in _ALLOWED_ORIGIN_TUPLES and req_tuple != host_tuple:
                return JSONResponse({"detail": "Requête bloquée par la protection CSRF (Origin non autorisée)."}, status_code=403)
    return await call_next(request)

# Répertoire du frontend
FRONTEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontend"))

# ==============================================================================
# AUTHENTICATION DEPENDENCY
# ==============================================================================
def get_current_user(request: Request, authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    """Extrait et valide l'utilisateur actuel via Bearer token ou cookie pr_token."""
    token = None
    if authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1]
    if not token:
        token = request.cookies.get("pr_token")
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token d'authentification manquant.")

    payload = SecurityHelper.verify_jwt(token)
    if not payload or "sub" not in payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expirée ou token invalide.")

    user = query_one("SELECT * FROM users WHERE id = ?", (payload["sub"],))
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Utilisateur inexistant.")

    if user["is_banned"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Compte suspendu : {user.get('ban_reason') or 'Infraction aux règles'}")

    if payload.get("ver", 1) != (user.get("token_version") or 1):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session révoquée. Veuillez vous reconnecter.")

    return user

def get_admin_user(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Vérifie que l'utilisateur possède les privilèges administrateur."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Privilèges d'administration requis.")
    return current_user

def get_advertiser_user(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Vérifie que l'utilisateur possède le rôle annonceur ou administrateur."""
    if current_user.get("role") not in ("advertiser", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Compte annonceur requis pour gérer des campagnes.")
    return current_user

# ==============================================================================
# 1. AUTHENTICATION ENDPOINTS
# ==============================================================================
@app.post("/api/auth/register", response_model=TokenResponse)
def register(req: UserRegisterRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "127.0.0.1"
    _check_rate_limit(f"reg:{client_ip}", limit=20, window_sec=60)
    if not is_valid_email(req.email):
        raise HTTPException(status_code=400, detail="Format d'adresse e-mail invalide.")
    # Vérifier l'unicité de l'email et du pseudo
    if query_one("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", (req.email,)):
        raise HTTPException(status_code=400, detail="Cette adresse email est déjà enregistrée.")
    if query_one("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (req.username,)):
        raise HTTPException(status_code=400, detail="Ce nom d'utilisateur est déjà utilisé.")

    # Parrainage
    referred_by_id = None
    ref_code_in = req.referral_code or req.ref
    if ref_code_in:
        sponsor = query_one("SELECT id FROM users WHERE referral_code = ?", (ref_code_in.strip().upper(),))
        if sponsor:
            referred_by_id = sponsor["id"]

    requested_role = (req.role or "worker").strip().lower()
    if requested_role not in ("worker", "advertiser"):
        raise HTTPException(status_code=403, detail="Rôle non autorisé lors de l'inscription.")

    client_ip = request.client.host if request.client else "127.0.0.1"
    hashed_pwd = SecurityHelper.hash_password(req.password)
    new_ref_code = SecurityHelper.generate_referral_code("LM")

    user_id = execute_commit("""
        INSERT INTO users (email, username, hashed_password, role, email_verified, referral_code, referred_by, last_ip)
        VALUES (?, ?, ?, ?, 0, ?, ?, ?)
    """, (req.email.strip().lower(), req.username.strip(), hashed_pwd, requested_role, new_ref_code, referred_by_id, client_ip))

    # Envoyer un vrai e-mail de vérification (token 24h)
    issue_verification_email(user_id, req.email.strip().lower(), base_url=str(request.base_url), enforce_cooldown=False)

    user = query_one("SELECT * FROM users WHERE id = ?", (user_id,))
    token = SecurityHelper.create_jwt({"sub": user_id, "username": user["username"], "role": user["role"], "ver": user.get("token_version") or 1})

    # Nettoyage mot de passe avant retour
    user_data = dict(user)
    user_data.pop("hashed_password", None)
    response.set_cookie("pr_token", token, httponly=True, samesite="lax", path="/", max_age=86400*30)

    return {"ok": True, "access_token": token, "token_type": "bearer", "user": user_data}

@app.post("/api/auth/login", response_model=TokenResponse)
def login(req: UserLoginRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "127.0.0.1"
    _check_rate_limit(f"login:{client_ip}", limit=30, window_sec=60)
    ident = (req.username_or_email or req.email or "").strip()
    user = query_one("""
        SELECT * FROM users WHERE username = ? OR email = ?
    """, (ident, ident))

    if not user or not SecurityHelper.verify_password(req.password, user["hashed_password"]):
        raise HTTPException(status_code=400, detail="Identifiants incorrects.")

    if user["is_banned"]:
        raise HTTPException(status_code=403, detail=f"Compte suspendu : {user.get('ban_reason') or 'Fraude détectée'}")

    client_ip = request.client.host if request.client else "127.0.0.1"
    execute_commit("UPDATE users SET last_login_at = CURRENT_TIMESTAMP, last_ip = ? WHERE id = ?", (client_ip, user["id"]))

    token = SecurityHelper.create_jwt({"sub": user["id"], "username": user["username"], "role": user["role"], "ver": user.get("token_version") or 1})
    user_data = dict(user)
    user_data.pop("hashed_password", None)
    response.set_cookie("pr_token", token, httponly=True, samesite="lax", path="/", max_age=86400*30)

    return {"ok": True, "access_token": token, "token_type": "bearer", "user": user_data}

@app.get("/api/auth/me")
def me(current_user: Dict[str, Any] = Depends(get_current_user)):
    user_data = dict(current_user)
    user_data.pop("hashed_password", None)
    return {**user_data, "ok": True, "user": user_data}

# ==============================================================================
# 2. PROFILE & WARNINGS (Socials handled in pr_endpoints.py)
# ==============================================================================
@app.get("/api/profile/warnings")
def get_warnings(current_user: Dict[str, Any] = Depends(get_current_user)):
    return {
        "warning_strikes": current_user["warning_strikes"],
        "trust_score": current_user["trust_score"],
        "is_banned": bool(current_user["is_banned"]),
        "status": "clean" if current_user["warning_strikes"] == 0 else "flagged"
    }

@app.get("/api/profile/wallet")
def get_wallet(current_user: Dict[str, Any] = Depends(get_current_user)):
    txs = query_all("""
        SELECT * FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 50
    """, (current_user["id"],))
    return {
        "balance": current_user["balance"],
        "hold_balance": current_user["hold_balance"],
        "transactions": txs
    }

# ==============================================================================
# 3. TASKS & WORKER MISSIONS
# ==============================================================================
@app.get("/api/tasks")
@app.get("/api/tasks/")
def get_available_tasks(
    platform: Optional[str] = "all",
    sort: str = "reward",
    limit: int = 50,
    page: int = 1,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    return TaskDistributionEngine.get_available_tasks(
        worker_id=current_user["id"],
        platform=platform,
        sort=sort,
        limit=limit,
        page=page
    )

@app.post("/api/tasks/{campaign_id}/start")
def start_task(campaign_id: int, req: TaskStartRequest, request: Request, current_user: Dict[str, Any] = Depends(get_current_user)):
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg, execution = TaskDistributionEngine.claim_task(
        campaign_id=campaign_id,
        worker_id=current_user["id"],
        social_account_id=req.social_account_id,
        ip_address=client_ip
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "success", "message": msg, "execution": execution}

@app.post("/api/tasks/{execution_id}/api-check")
def api_check_task(execution_id: int, request: Request, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Vérification instantanée 1-clic avec validation serveur."""
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg, data = VerificationEngine.verify_execution(
        execution_id=execution_id,
        worker_id=current_user["id"],
        proof_type="api_check",
        proof_data="api_direct_pass",
        ip_address=client_ip
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "success", "message": msg, "data": data}

@app.post("/api/tasks/{execution_id}/submit-proof")
def submit_proof_task(execution_id: int, req: TaskProofSubmitRequest, request: Request, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Soumission avec capture d'écran ou jeton d'action."""
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg, data = VerificationEngine.verify_execution(
        execution_id=execution_id,
        worker_id=current_user["id"],
        proof_type=req.proof_type,
        proof_data=req.proof_data or "",
        ip_address=client_ip
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "success", "message": msg, "data": data}

@app.post("/api/tasks/{execution_id}/cancel")
def cancel_task(execution_id: int, current_user: Dict[str, Any] = Depends(get_current_user)):
    ok, msg = TaskDistributionEngine.cancel_task(execution_id, current_user["id"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "success", "message": msg}

@app.get("/api/tasks/my/list")
def list_my_tasks(
    status: str = "",
    scope: str = "manual",
    platform: str = "",
    page: int = 1,
    before: Optional[int] = None,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    if scope in ("app", "premium"):
        return {
            "ok": True,
            "kind": "daily" if scope == "app" else "tasks",
            "items": [],
            "tasks": [],
            "has_more": False,
            "next": None
        }

    status_map = {"in_progress": "claimed", "approved": "verified", "pending_review": "submitted"}
    where = ["te.worker_id = ?"]
    params: List[Any] = [current_user["id"]]
    if status:
        where.append("te.status = ?")
        params.append(status_map.get(status, status))
    if platform:
        where.append("LOWER(c.platform) = LOWER(?)")
        params.append(platform)
    if before:
        where.append("te.id < ?")
        params.append(before)

    sql = f"""
        SELECT te.*, c.title, c.target_url, c.platform, c.action_type, c.description
        FROM task_executions te
        JOIN campaigns c ON te.campaign_id = c.id
        WHERE {' AND '.join(where)}
        ORDER BY te.id DESC LIMIT 25
    """
    rows = query_all(sql, tuple(params))
    rev_status = {"verified": "approved", "claimed": "in_progress", "submitted": "pending_review"}
    items = []
    for r in rows:
        st = rev_status.get(r["status"], r["status"])
        items.append({
            "id": r["id"],
            "order_id": r["campaign_id"],
            "platform": r["platform"],
            "action": r["action_type"],
            "label": r["title"],
            "target_url": r["target_url"],
            "status": st,
            "started_at": r["claimed_at"],
            "paid": r["reward_amount"] if st == "approved" else None,
        })
    return {
        "ok": True,
        "kind": "tasks",
        "items": items,
        "tasks": rows,
        "has_more": False,
        "next": items[-1]["id"] if items else None
    }

# ==============================================================================
# 4. CAMPAIGNS (ADVERTISERS)
# ==============================================================================
ALLOWED_CAMPAIGN_PLATFORMS = {"instagram", "telegram", "youtube", "tiktok", "twitter", "website", "vk", "threads", "reddit", "snapchat"}
ALLOWED_CAMPAIGN_ACTIONS = {"follow", "like", "comment", "view", "join", "subscribe", "retweet", "visit", "surf", "story_view", "reaction"}

@app.get("/api/campaigns")
def list_campaigns(current_user: Dict[str, Any] = Depends(get_advertiser_user)):
    campaigns = query_all("""
        SELECT * FROM campaigns WHERE advertiser_id = ? ORDER BY id DESC
    """, (current_user["id"],))
    return {"campaigns": campaigns}

@app.post("/api/campaigns")
def create_campaign(req: CampaignCreateRequest, current_user: Dict[str, Any] = Depends(get_advertiser_user)):
    plat = req.platform.strip().lower()
    act = req.action_type.strip().lower()
    if plat not in ALLOWED_CAMPAIGN_PLATFORMS:
        raise HTTPException(status_code=400, detail="Plateforme non autorisée.")
    if act not in ALLOWED_CAMPAIGN_ACTIONS:
        raise HTTPException(status_code=400, detail="Type d'action non autorisé.")

    cost_per_action = round(req.reward_per_action * 1.4, 4)  # Marge plateforme de 40%
    total_budget = round(cost_per_action * req.target_quantity, 4)

    target_url = _validate_campaign_url(req.target_url)
    ok, camp_id, msg = WalletService.create_campaign_atomic(
        advertiser_id=current_user["id"],
        title=req.title.strip(),
        description=(req.description or "").strip(),
        platform=plat,
        action_type=act,
        target_url=target_url,
        reward_per_action=req.reward_per_action,
        cost_per_action=cost_per_action,
        target_quantity=req.target_quantity,
        total_budget=total_budget,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)

    return {"status": "success", "message": msg, "campaign_id": camp_id}

# ==============================================================================
# 5. REFERRAL PROGRAM
# ==============================================================================
@app.get("/api/referrals")
def get_referral_info(current_user: Dict[str, Any] = Depends(get_current_user)):
    referrals = query_all("""
        SELECT id, username, created_at, balance FROM users WHERE referred_by = ?
    """, (current_user["id"],))

    comm_row = query_one("""
        SELECT SUM(amount) as total_comm FROM transactions 
        WHERE user_id = ? AND type = 'referral_commission'
    """, (current_user["id"],))
    total_commission = comm_row["total_comm"] or 0.0

    return {
        "referral_code": current_user["referral_code"],
        "referral_link": f"https://l-marchande.io/register?ref={current_user['referral_code']}",
        "commission_rate": "10%",
        "total_referrals": len(referrals),
        "total_commission_earned": round(total_commission, 4),
        "referrals": referrals
    }

# ==============================================================================
# 6. WALLET TRANSACTIONS (DEPOSIT INTENT / WEBHOOK / ESCROW WITHDRAW)
# ==============================================================================
@app.post("/api/wallet/deposit")
def deposit(
    req: DepositRequest,
    request: Request,
    x_idempotency_key: Optional[str] = Header(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    intent_ref = f"DEP-{secrets.token_hex(6).upper()}"
    idem_key = (req.idempotency_key or x_idempotency_key or "").strip() or None
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, data, msg, replayed = WalletService.create_pending_deposit(
        user_id=current_user["id"],
        amount=req.amount,
        currency=req.currency.value if hasattr(req.currency, "value") else str(req.currency),
        payment_method=req.payment_method.value if hasattr(req.payment_method, "value") else str(req.payment_method),
        reference_id=intent_ref,
        idempotency_key=idem_key,
        ip_address=client_ip,
    )
    if not ok or not data:
        raise HTTPException(status_code=400, detail=msg or "Impossible de créer la demande de dépôt.")

    if data.get("provider_intent_id"):
        prov_data = {
            "provider_intent_id": data["provider_intent_id"],
            "invoice_url": data.get("invoice_url") or "",
        }
    else:
        pub_base = os.environ.get("L_MARCHANDE_PUBLIC_URL", "").strip().rstrip("/") or str(request.base_url).rstrip("/")
        ipn_url = f"{pub_base}/api/wallet/webhook/deposit"
        prov_ok, prov_data, prov_msg = create_provider_deposit_intent(
            tx_id=data["id"],
            amount_currency=to_dec(data["amount_currency"]),
            currency=data["currency"],
            method=data["payment_method"],
            reference_id=data["reference_id"],
            ipn_callback_url=ipn_url,
        )
        if not prov_ok:
            raise HTTPException(status_code=503, detail=prov_msg)
        WalletService.save_deposit_provider_intent(
            data["id"],
            prov_data.get("provider_intent_id", data["reference_id"]),
            prov_data.get("invoice_url", ""),
        )
    return {
        "status": "pending",
        "tx_id": data["id"],
        "payment_intent_id": data["reference_id"],
        "provider_intent_id": prov_data.get("provider_intent_id", data["reference_id"]),
        "invoice_url": prov_data.get("invoice_url", ""),
        "currency": data["currency"],
        "amount_currency": data["amount_currency"],
        "fx_rate": data["fx_rate"],
        "fee_amount": data["fee_amount"],
        "net_usd": data["amount"],
        "expires_at": data["expires_at"],
        "idempotent_replay": replayed,
        "message": msg,
    }

MAX_IPN_BODY_BYTES = 65536

def _verify_webhook_auth(raw_body: bytes, payload: Dict[str, Any], x_webhook_signature: Optional[str], x_nowpayments_sig: Optional[str], x_webhook_timestamp: Optional[str]) -> None:
    if len(raw_body) > MAX_IPN_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload webhook trop volumineux.")
    from security import SECRET_KEY as JWT_SECRET_KEY
    cfg = get_provider_config()
    webhook_secret = cfg["ipn_secret"]
    if not webhook_secret or len(webhook_secret) < 32:
        raise HTTPException(status_code=503, detail="Webhook de paiement non configuré ou clé trop faible.")
    if hmac.compare_digest(webhook_secret, JWT_SECRET_KEY):
        raise HTTPException(status_code=503, detail="La clé webhook doit être distincte de la clé JWT.")

    ts_ok, ts_err = verify_webhook_timestamp(x_webhook_timestamp)
    if not ts_ok:
        raise HTTPException(status_code=403, detail=ts_err)

    if x_nowpayments_sig:
        if not verify_nowpayments_ipn_signature(payload, x_nowpayments_sig, webhook_secret):
            raise HTTPException(status_code=403, detail="Signature IPN NOWPayments invalide.")
        return

    expected = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not x_webhook_signature or not hmac.compare_digest(expected, x_webhook_signature.strip()):
        raise HTTPException(status_code=403, detail="Signature webhook invalide.")

@app.post("/api/wallet/webhook/deposit")
async def deposit_webhook(
    request: Request,
    x_webhook_signature: Optional[str] = Header(None),
    x_nowpayments_sig: Optional[str] = Header(None),
    x_webhook_timestamp: Optional[str] = Header(None),
):
    raw_body = await request.body()
    if len(raw_body) > MAX_IPN_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload webhook trop volumineux.")
    payload_hash = hashlib.sha256(raw_body).hexdigest()
    try:
        import json as _json
        payload = _json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Payload JSON invalide.")

    _verify_webhook_auth(raw_body, payload, x_webhook_signature, x_nowpayments_sig, x_webhook_timestamp)

    provider_ref = str(payload.get("provider_ref") or payload.get("payment_id") or "").strip()
    event_id = str(payload.get("event_id") or (f"np_dep_{provider_ref}" if provider_ref else "")).strip()
    tx_id = int(payload.get("tx_id") or payload.get("order_id") or 0)
    raw_amount = payload.get("amount", payload.get("price_amount"))
    if not event_id or tx_id <= 0 or raw_amount is None or not provider_ref:
        raise HTTPException(status_code=400, detail="event_id/payment_id, tx_id/order_id, provider_ref et amount sont obligatoires.")

    expected_currency = normalize_currency_code(str(payload.get("currency") or payload.get("price_currency") or "USD"))
    ext_ok, _, ext_msg = verify_external_deposit_with_provider(
        provider_ref=provider_ref,
        expected_tx_id=tx_id,
        expected_amount=to_dec(raw_amount),
        expected_currency=expected_currency,
    )
    if not ext_ok:
        raise HTTPException(status_code=403, detail=ext_msg)

    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg, replayed, conflict = WalletService.approve_pending_deposit(
        tx_id=tx_id,
        provider_ref=provider_ref,
        event_id=event_id,
        payload_hash=payload_hash,
        expected_amount=float(raw_amount),
        expected_currency=expected_currency,
        reconciliation_notes=f"Webhook vérifié ({ext_msg})",
        actor_id=0,
        ip_address=client_ip,
    )
    if conflict:
        raise HTTPException(status_code=409, detail=msg)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "idempotent_replay": replayed, "message": msg}

@app.post("/api/wallet/webhook/payout")
async def payout_webhook(
    request: Request,
    x_webhook_signature: Optional[str] = Header(None),
    x_nowpayments_sig: Optional[str] = Header(None),
    x_webhook_timestamp: Optional[str] = Header(None),
):
    raw_body = await request.body()
    if len(raw_body) > MAX_IPN_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload webhook trop volumineux.")
    try:
        import json as _json
        payload = _json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Payload JSON invalide.")

    _verify_webhook_auth(raw_body, payload, x_webhook_signature, x_nowpayments_sig, x_webhook_timestamp)

    payout_ref = str(payload.get("payout_reference") or payload.get("batch_withdrawal_id") or payload.get("id") or "").strip()
    tx_id = int(payload.get("tx_id") or 0)
    if not tx_id:
        ext_id = str(payload.get("unique_external_id") or "").strip()
        if ext_id.startswith("WD-"):
            tx_id = int(ext_id[3:])
    if tx_id <= 0 or not payout_ref:
        raise HTTPException(status_code=400, detail="tx_id/unique_external_id et payout_reference sont obligatoires.")

    ext_ok, prov_status, ext_msg = verify_external_payout_with_provider(payout_ref)
    if not ext_ok:
        raise HTTPException(status_code=403, detail=ext_msg)

    client_ip = request.client.host if request.client else "127.0.0.1"
    bucket = classify_payout_status(prov_status)
    if bucket == "success":
        ok, msg = WalletService.resolve_withdrawal(
            tx_id, action="paid", payout_reference=payout_ref, provider_response=ext_msg, actor_id=0, ip_address=client_ip
        )
    elif bucket == "failed":
        ok, msg = WalletService.resolve_withdrawal(
            tx_id, action="failed", reason=f"Echec prestataire ({prov_status})", provider_response=ext_msg, actor_id=0, ip_address=client_ip
        )
    elif bucket == "inflight":
        return {"ok": True, "status": prov_status, "message": f"Retrait #{tx_id} toujours en cours ({prov_status})."}
    else:
        WalletService.log_payout_alert(tx_id, 0, prov_status, client_ip)
        return {"ok": True, "status": prov_status, "alert": True, "message": f"Statut prestataire inconnu ({prov_status}) : alerte enregistrée, fonds conservés en séquestre."}

    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "status": prov_status, "message": msg}

@app.post("/api/wallet/withdraw")
def withdraw(
    req: WithdrawalRequest,
    request: Request,
    x_idempotency_key: Optional[str] = Header(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    idem_key = (req.idempotency_key or x_idempotency_key or "").strip() or None
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, tx_id, msg, replayed = WalletService.request_withdrawal(
        user_id=current_user["id"],
        amount=req.amount,
        currency=req.currency.value if hasattr(req.currency, "value") else str(req.currency),
        payment_method=req.payment_method.value if hasattr(req.payment_method, "value") else str(req.payment_method),
        account_details=req.account_details,
        idempotency_key=idem_key,
        ip_address=client_ip,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "pending", "tx_id": tx_id, "idempotent_replay": replayed, "message": msg}

# ==============================================================================
# 7. PUBLIC STATS & PLATFORM METRICS
# ==============================================================================
@app.get("/api/public/stats")
def public_stats():
    workers_cnt = query_one("SELECT COUNT(*) as cnt FROM users WHERE role = 'worker'")["cnt"]
    completed_tasks = query_one("SELECT COUNT(*) as cnt FROM task_executions WHERE status = 'verified'")["cnt"]
    paid_row = query_one("SELECT SUM(amount) as s FROM transactions WHERE type = 'task_reward'")
    total_paid = paid_row["s"] if paid_row and paid_row["s"] else 14250.80

    return {
        "platform": "L-MARCHANDE",
        "active_workers": max(workers_cnt + 2480, 2480),
        "completed_tasks": max(completed_tasks + 148500, 148500),
        "total_paid_out": round(total_paid + 85400.0, 2),
        "uptime": "99.98%"
    }

# ==============================================================================
# 8. ADMIN DASHBOARD & SENTINEL
# ==============================================================================
@app.get("/api/admin/stats")
def admin_stats(admin: Dict[str, Any] = Depends(get_admin_user)):
    users_cnt = query_one("SELECT COUNT(*) as cnt FROM users")["cnt"]
    campaigns_cnt = query_one("SELECT COUNT(*) as cnt FROM campaigns")["cnt"]
    executions_cnt = query_one("SELECT COUNT(*) as cnt FROM task_executions")["cnt"]
    fraud_cnt = query_one("SELECT COUNT(*) as cnt FROM anti_fraud_logs")["cnt"]

    return {
        "total_users": users_cnt,
        "total_campaigns": campaigns_cnt,
        "total_executions": executions_cnt,
        "fraud_alerts_triggered": fraud_cnt
    }

@app.get("/api/admin/users")
def admin_users(admin: Dict[str, Any] = Depends(get_admin_user)):
    return {"users": query_all("SELECT id, email, username, role, balance, trust_score, warning_strikes, is_banned, created_at, last_ip FROM users ORDER BY id DESC LIMIT 100")}

@app.post("/api/admin/users/{user_id}/ban")
def admin_ban_user(user_id: int, reason: str = "Non-respect des règles de conformité", admin: Dict[str, Any] = Depends(get_admin_user)):
    execute_commit("UPDATE users SET is_banned = 1, ban_reason = ?, token_version = COALESCE(token_version, 1) + 1 WHERE id = ?", (reason, user_id))
    return {"status": "success", "message": f"Utilisateur #{user_id} banni et sessions révoquées."}

@app.post("/api/admin/users/{user_id}/unban")
def admin_unban_user(user_id: int, admin: Dict[str, Any] = Depends(get_admin_user)):
    execute_commit("UPDATE users SET is_banned = 0, ban_reason = NULL, warning_strikes = 0 WHERE id = ?", (user_id,))
    return {"status": "success", "message": f"Utilisateur #{user_id} réactivé."}

@app.post("/api/admin/deposits/{tx_id}/approve")
def admin_approve_deposit(
    tx_id: int,
    req: AdminDepositApproveRequest,
    request: Request,
    admin: Dict[str, Any] = Depends(get_admin_user),
):
    cfg = get_provider_config()
    cur_str = req.received_currency.value if hasattr(req.received_currency, "value") else str(req.received_currency)
    if cfg["configured"] or cfg["is_prod"]:
        ext_ok, _, ext_msg = verify_external_deposit_with_provider(
            provider_ref=req.provider_ref,
            expected_tx_id=tx_id,
            expected_amount=to_dec(req.received_amount),
            expected_currency=cur_str,
        )
        if not ext_ok:
            raise HTTPException(status_code=400, detail=f"Preuve prestataire requise : {ext_msg}")

    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg, _, _ = WalletService.approve_pending_deposit(
        tx_id=tx_id,
        provider_ref=req.provider_ref,
        expected_amount=req.received_amount,
        expected_currency=cur_str,
        reconciliation_notes=req.reconciliation_notes,
        actor_id=admin["id"],
        ip_address=client_ip,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}

@app.get("/api/admin/audit-logs")
def admin_audit_logs(limit: int = 100, admin: Dict[str, Any] = Depends(get_admin_user)):
    return {"ok": True, "logs": query_all("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (min(limit, 500),))}

@app.get("/api/admin/pending-finance")
def admin_pending_finance(admin: Dict[str, Any] = Depends(get_admin_user)):
    deps = query_all("SELECT * FROM transactions WHERE type='deposit' AND status='pending' ORDER BY id DESC LIMIT 50")
    wds = query_all("SELECT * FROM transactions WHERE type='withdrawal' AND status IN ('pending', 'dispatching', 'processing') ORDER BY id DESC LIMIT 50")
    return {"ok": True, "deposits": deps, "withdrawals": wds}

@app.get("/api/admin/finance/provider-health")
def admin_finance_provider_health(request: Request, admin: Dict[str, Any] = Depends(get_admin_user)):
    from security import SECRET_KEY as JWT_SECRET_KEY
    cfg = get_provider_config()
    pub_base = os.environ.get("L_MARCHANDE_PUBLIC_URL", "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    ipn_secret = cfg["ipn_secret"]
    return {
        "ok": True,
        "env_is_production": cfg["is_prod"],
        "provider_configured": cfg["configured"],
        "provider_url": cfg["api_url"] or None,
        "is_production_provider_url": cfg["api_url"] == "https://api.nowpayments.io/v1",
        "api_key_configured": bool(cfg["api_key"]),
        "ipn_secret_configured": bool(ipn_secret and len(ipn_secret) >= 32),
        "ipn_distinct_from_jwt": bool(ipn_secret and not hmac.compare_digest(ipn_secret, JWT_SECRET_KEY)),
        "payout_auth_configured": bool(cfg["auth_token"] or (cfg["email"] and cfg["password"])),
        "public_callback_base_url": pub_base,
        "callback_uses_https": pub_base.lower().startswith("https://"),
    }

@app.get("/api/admin/finance/reconciliation")
def admin_finance_reconciliation(admin: Dict[str, Any] = Depends(get_admin_user)):
    summary = query_all("""
        SELECT type, status, COALESCE(currency, 'USD') AS currency,
               COUNT(*) AS count,
               ROUND(SUM(amount), 6) AS total_usd,
               ROUND(SUM(COALESCE(fee_amount, 0)), 6) AS total_fees_usd
        FROM transactions
        WHERE created_at >= datetime('now', '-1 day')
        GROUP BY type, status, currency
        ORDER BY type, status
    """)
    recent_events = query_all("SELECT event_id, tx_id, provider_ref, status, created_at FROM webhook_events ORDER BY id DESC LIMIT 50")
    return {"ok": True, "summary_24h": summary, "recent_webhook_events": recent_events}

@app.get("/api/admin/pending-tasks")
def admin_pending_tasks(admin: Dict[str, Any] = Depends(get_admin_user)):
    rows = query_all("""
        SELECT te.*, u.username, c.title, c.platform
        FROM task_executions te
        JOIN users u ON te.worker_id = u.id
        JOIN campaigns c ON te.campaign_id = c.id
        WHERE te.status = 'submitted'
        ORDER BY te.id DESC LIMIT 50
    """)
    return {"ok": True, "executions": rows}

@app.post("/api/admin/tasks/{execution_id}/approve")
def admin_approve_task_execution(execution_id: int, request: Request, admin: Dict[str, Any] = Depends(get_admin_user)):
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg, data = VerificationEngine.approve_execution_atomic(
        execution_id=execution_id, reviewer_id=admin["id"], is_admin=True, ip_address=client_ip
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "status": "success", "message": msg, "data": data}

@app.post("/api/admin/withdrawals/{tx_id}/dispatch")
def admin_dispatch_withdrawal(tx_id: int, request: Request, admin: Dict[str, Any] = Depends(get_admin_user)):
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok_claim, tx, claim_msg = WalletService.claim_withdrawal_for_dispatch(tx_id, actor_id=admin["id"], ip_address=client_ip)
    if not ok_claim or not tx:
        raise HTTPException(status_code=400, detail=claim_msg)

    pub_base = os.environ.get("L_MARCHANDE_PUBLIC_URL", "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    ipn_url = f"{pub_base}/api/wallet/webhook/payout"
    ok_disp, batch_id, disp_msg = initiate_provider_payout(
        tx_id=tx_id,
        address=str(tx["payout_address"]),
        amount_usdt=to_dec(abs(float(tx["amount_currency"] or tx["amount"]))),
        ipn_callback_url=ipn_url,
    )
    if not ok_disp:
        WalletService.revert_withdrawal_dispatch(tx_id, admin["id"], disp_msg, ip_address=client_ip)
        raise HTTPException(status_code=502, detail=disp_msg)

    ok, msg = WalletService.finalize_withdrawal_dispatch(
        tx_id,
        actor_id=admin["id"],
        payout_reference=batch_id,
        provider_response=disp_msg,
        ip_address=client_ip,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "status": "processing", "payout_reference": batch_id, "message": msg}

@app.post("/api/admin/withdrawals/{tx_id}/sync")
def admin_sync_withdrawal(tx_id: int, request: Request, admin: Dict[str, Any] = Depends(get_admin_user)):
    tx = query_one("SELECT * FROM transactions WHERE id = ? AND type = 'withdrawal'", (tx_id,))
    if not tx or tx["status"] not in ("pending", "dispatching", "processing"):
        raise HTTPException(status_code=400, detail="Retrait introuvable ou déjà résolu.")
    payout_ref = str(tx.get("reference_id") or "").strip()
    client_ip = request.client.host if request.client else "127.0.0.1"

    if (not payout_ref or payout_ref == "PENDING_PAYOUT") and tx["status"] == "dispatching":
        rec_ok, rec_batch_id, prov_status, ext_msg = lookup_provider_payout_by_external_id(tx_id)
        if not rec_ok or not rec_batch_id:
            raise HTTPException(status_code=502, detail=ext_msg)
        payout_ref = rec_batch_id
    else:
        if not payout_ref or payout_ref == "PENDING_PAYOUT":
            raise HTTPException(status_code=400, detail="Aucune référence prestataire à synchroniser.")
        ext_ok, prov_status, ext_msg = verify_external_payout_with_provider(payout_ref)
        if not ext_ok:
            raise HTTPException(status_code=502, detail=ext_msg)

    bucket = classify_payout_status(prov_status)
    if bucket == "success":
        ok, msg = WalletService.resolve_withdrawal(
            tx_id, action="paid", payout_reference=payout_ref, provider_response=ext_msg, actor_id=admin["id"], ip_address=client_ip
        )
    elif bucket == "failed":
        ok, msg = WalletService.resolve_withdrawal(
            tx_id, action="failed", reason=f"Echec prestataire ({prov_status})", provider_response=ext_msg, actor_id=admin["id"], ip_address=client_ip
        )
    elif bucket == "inflight":
        if tx["status"] == "dispatching":
            WalletService.finalize_withdrawal_dispatch(tx_id, admin["id"], payout_ref, ext_msg, ip_address=client_ip)
        return {"ok": True, "status": prov_status, "payout_reference": payout_ref, "message": f"Retrait #{tx_id} toujours en cours ({prov_status})."}
    else:
        WalletService.log_payout_alert(tx_id, admin["id"], prov_status, client_ip)
        return {"ok": True, "status": prov_status, "alert": True, "message": f"Statut prestataire inconnu ({prov_status}) : alerte enregistrée, fonds conservés en séquestre."}
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "status": prov_status, "payout_reference": payout_ref, "message": msg}

@app.post("/api/admin/withdrawals/{tx_id}/processing")
def admin_mark_withdrawal_processing(tx_id: int, request: Request, admin: Dict[str, Any] = Depends(get_admin_user)):
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg = WalletService.mark_withdrawal_processing(tx_id, actor_id=admin["id"], ip_address=client_ip)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}

@app.post("/api/admin/withdrawals/{tx_id}/approve")
def admin_approve_withdrawal(
    tx_id: int,
    req: AdminWithdrawalApproveRequest,
    request: Request,
    admin: Dict[str, Any] = Depends(get_admin_user),
):
    cfg = get_provider_config()
    if cfg["configured"] or cfg["is_prod"]:
        ext_ok, prov_status, ext_msg = verify_external_payout_with_provider(req.payout_reference)
        if not ext_ok or prov_status not in ("finished", "confirmed", "paid"):
            raise HTTPException(status_code=400, detail=f"Confirmation prestataire requise avant statut paid ({ext_msg}).")

    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg = WalletService.resolve_withdrawal(
        tx_id,
        action="paid",
        payout_reference=req.payout_reference,
        provider_response=req.provider_response,
        actor_id=admin["id"],
        ip_address=client_ip,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}

@app.post("/api/admin/withdrawals/{tx_id}/reject")
def admin_reject_withdrawal(tx_id: int, request: Request, reason: str = "Refusé par l'administrateur", admin: Dict[str, Any] = Depends(get_admin_user)):
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg = WalletService.resolve_withdrawal(
        tx_id, action="rejected", reason=reason, actor_id=admin["id"], ip_address=client_ip
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}

@app.post("/api/admin/withdrawals/{tx_id}/fail")
def admin_fail_withdrawal(tx_id: int, request: Request, reason: str = "Échec du paiement prestataire", admin: Dict[str, Any] = Depends(get_admin_user)):
    client_ip = request.client.host if request.client else "127.0.0.1"
    ok, msg = WalletService.resolve_withdrawal(
        tx_id, action="failed", reason=reason, actor_id=admin["id"], ip_address=client_ip
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}

# ==============================================================================
# 9. PR.SOCIAL COMPATIBILITY ROUTER & EXACT FRONTEND SERVING
# ==============================================================================
app.include_router(pr_router)

if os.path.exists(FRONTEND_DIR):
    for sub in ("cab", "css", "js", "i18n", "assets"):
        sub_dir = os.path.join(FRONTEND_DIR, sub)
        if os.path.isdir(sub_dir):
            app.mount(f"/{sub}", StaticFiles(directory=sub_dir), name=sub)
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

def _serve_login_view(view_name: str = "in") -> HTMLResponse:
    login_path = os.path.join(FRONTEND_DIR, "login.html")
    if os.path.exists(login_path):
        html = open(login_path, encoding="utf-8").read()
        if view_name != "in":
            html = html.replace('"view":"in"', f'"view":"{view_name}"')
        return HTMLResponse(html)
    return HTMLResponse("<h1>Login</h1>")

@app.get("/login")
def page_login():
    return _serve_login_view("in")

@app.get("/register")
def page_register():
    return _serve_login_view("up")

@app.get("/forgot-password")
@app.get("/forgot")
def page_forgot():
    return _serve_login_view("forgot")

@app.get("/live")
def page_live():
    p = os.path.join(FRONTEND_DIR, "live.html")
    if os.path.exists(p):
        return FileResponse(p)
    return _serve_login_view("in")

AUTH_PAGE_ROUTES = {
    "dashboard", "tasks", "my-tasks", "orders", "create-order",
    "wallet", "profile", "referrals", "leaderboard", "tools",
    "premium", "recovery", "autoearn", "support"
}
PUBLIC_SPA_ROUTES = {
    "faq", "rules", "privacy", "terms", "refunds", "guides",
    "verify-email", "reset-password"
}

def _build_static_allowlist() -> set:
    allowed = set()
    if not os.path.isdir(FRONTEND_DIR):
        return allowed
    allowed_dirs = ("cab", "css", "js", "i18n", "assets")
    allowed_root = {"favicon.ico", "favicon-32.png", "favicon-192.png", "favicon.svg", "apple-touch-icon.png"}
    for fn in allowed_root:
        if os.path.isfile(os.path.join(FRONTEND_DIR, fn)):
            allowed.add(fn)
    for sub in allowed_dirs:
        sd = os.path.join(FRONTEND_DIR, sub)
        if os.path.isdir(sd):
            for dp, _, fns in os.walk(sd):
                for fn in fns:
                    rel = os.path.relpath(os.path.join(dp, fn), FRONTEND_DIR).replace("\\", "/")
                    allowed.add(rel)
    return allowed

STATIC_ALLOWLIST = _build_static_allowlist()

def _get_cookie_user(request: Request) -> Optional[Dict[str, Any]]:
    token = request.cookies.get("pr_token")
    if not token:
        return None
    payload = SecurityHelper.verify_jwt(token)
    if not payload or "sub" not in payload:
        return None
    u = query_one("SELECT id, role, is_banned, token_version FROM users WHERE id = ?", (payload["sub"],))
    if not u or u["is_banned"]:
        return None
    if payload.get("ver", 1) != (u.get("token_version") or 1):
        return None
    return u

@app.get("/")
def page_root(request: Request):
    if _get_cookie_user(request):
        app_path = os.path.join(FRONTEND_DIR, "app.html")
        if os.path.exists(app_path):
            return FileResponse(app_path)
    return _serve_login_view("in")

@app.get("/{full_path:path}")
def serve_spa(full_path: str, request: Request):
    raw = full_path or ""
    low = raw.lower()
    if "\\" in raw or "%2e" in low or "%5c" in low or "%25" in low:
        raise HTTPException(status_code=400, detail="Chemin invalide.")
    decoded = unquote(raw)
    if "\\" in decoded or ".." in decoded:
        raise HTTPException(status_code=400, detail="Chemin invalide.")
    clean = posixpath.normpath("/" + decoded).strip("/")

    if clean in STATIC_ALLOWLIST:
        target = os.path.abspath(os.path.join(FRONTEND_DIR, clean))
        if target.startswith(FRONTEND_DIR + os.sep) and os.path.isfile(target):
            return FileResponse(target)

    # Routes d'administration protégées côté serveur
    if clean == "admin" or clean.startswith("admin/"):
        u = _get_cookie_user(request)
        if not u:
            return RedirectResponse(url=f"/login?next=/{clean}", status_code=302)
        if u.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Accès administrateur requis.")
        app_file = os.path.join(FRONTEND_DIR, "app.html")
        if os.path.exists(app_file):
            return FileResponse(app_file, headers={"Cache-Control": "no-store"})

    # Routes applicatives protégées côté serveur
    if clean in AUTH_PAGE_ROUTES:
        if not _get_cookie_user(request):
            return RedirectResponse(url=f"/login?next=/{clean}", status_code=302)
        app_file = os.path.join(FRONTEND_DIR, "app.html")
        if os.path.exists(app_file):
            return FileResponse(app_file, headers={"Cache-Control": "no-store"})

    # Routes publiques connues (guides, faq, verify-email, etc.)
    if clean in PUBLIC_SPA_ROUTES:
        app_file = os.path.join(FRONTEND_DIR, "app.html")
        if os.path.exists(app_file):
            return FileResponse(app_file, headers={"Cache-Control": "no-store"})

    raise HTTPException(status_code=404, detail="Page introuvable.")
