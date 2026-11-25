import os
import re
import hmac
import hashlib
import time
import json
import urllib.request
from decimal import Decimal, ROUND_HALF_UP
from typing import Tuple, Dict, Any, Optional

QUANT_6 = Decimal("0.000001")

FX_RATES_TO_USD: Dict[str, Decimal] = {
    "USD": Decimal("1.000000"),
    "USDT": Decimal("1.000000"),
    "EUR": Decimal("1.080000"),
    "MGA": Decimal("0.000220"),
}

METHOD_FEE_RATES: Dict[str, Decimal] = {
    "crypto_usdt": Decimal("0.0100"),   # 1%
    "payeer": Decimal("0.0050"),        # 0.5%
    "mobile_money": Decimal("0.0200"),  # 2%
    "bank_transfer": Decimal("0.0150"), # 1.5%
}

METHOD_ALLOWED_CURRENCIES: Dict[str, set] = {
    "crypto_usdt": {"USDT", "USD"},
    "payeer": {"USD", "EUR"},
    "mobile_money": {"MGA", "USD"},
    "bank_transfer": {"USD", "EUR"},
}

COORDINATE_PATTERNS: Dict[str, re.Pattern] = {
    "crypto_usdt": re.compile(r"^(T[A-Za-z1-9]{33}|0x[a-fA-F0-9]{40})$"),
    "payeer": re.compile(r"^P[0-9]{7,12}$"),
    "mobile_money": re.compile(r"^\+?[0-9]{8,15}$"),
    "bank_transfer": re.compile(r"^[A-Z0-9\-\s]{8,34}$"),
}

# Statuts NOWPayments explicites
DEPOSIT_FINAL_STATUSES = {"finished"}
DEPOSIT_PENDING_STATUSES = {"waiting", "confirming", "confirmed", "sending", "partially_paid"}
DEPOSIT_FAILED_STATUSES = {"failed", "refunded", "expired"}

PAYOUT_SUCCESS_STATUSES = {"finished", "confirmed", "paid"}
PAYOUT_INFLIGHT_STATUSES = {"creating", "waiting", "processing", "sending"}
PAYOUT_FAILED_STATUSES = {"failed", "rejected", "expired", "refunded"}

def to_dec(val: Any) -> Decimal:
    return Decimal(str(val)).quantize(QUANT_6, rounding=ROUND_HALF_UP)

def normalize_currency_code(code: str) -> str:
    c = (code or "").strip().upper()
    if c.startswith("USDT"):
        return "USDT"
    return c

def validate_method_currency(method: str, currency: str) -> Tuple[bool, str]:
    allowed = METHOD_ALLOWED_CURRENCIES.get(method)
    if not allowed:
        return False, f"Méthode de paiement non prise en charge : {method}"
    if currency.upper() not in allowed:
        return False, f"Devise {currency} non supportée pour {method} (autorisées : {', '.join(sorted(allowed))})."
    return True, ""

def validate_withdrawal_coordinates(method: str, account_details: str) -> Tuple[bool, str]:
    pat = COORDINATE_PATTERNS.get(method)
    if not pat:
        return False, "Méthode de retrait invalide."
    cleaned = (account_details or "").strip()
    if not pat.match(cleaned):
        return False, f"Format de coordonnées invalide pour {method}."
    return True, cleaned

def mask_account(account_details: str) -> str:
    s = (account_details or "").strip()
    if len(s) <= 6:
        return "***"
    return f"{s[:3]}***{s[-3:]}"

def compute_usd_conversion(amount_currency: Decimal, currency: str, method: str) -> Tuple[Decimal, Decimal, Decimal]:
    """Retourne (net_usd, fx_rate, fee_usd) en précision Decimal exacte."""
    rate = FX_RATES_TO_USD[currency.upper()]
    gross_usd = (amount_currency * rate).quantize(QUANT_6, rounding=ROUND_HALF_UP)
    fee_rate = METHOD_FEE_RATES.get(method, Decimal("0"))
    fee_usd = (gross_usd * fee_rate).quantize(QUANT_6, rounding=ROUND_HALF_UP)
    net_usd = (gross_usd - fee_usd).quantize(QUANT_6, rounding=ROUND_HALF_UP)
    return net_usd, rate, fee_usd

def get_provider_config() -> Dict[str, Any]:
    sandbox = os.environ.get("NOWPAYMENTS_SANDBOX", "").strip() in ("1", "true", "yes")
    default_url = "https://api-sandbox.nowpayments.io/v1" if sandbox else "https://api.nowpayments.io/v1"
    api_url = (os.environ.get("L_MARCHANDE_PROVIDER_API_URL") or os.environ.get("NOWPAYMENTS_API_URL") or "").strip()
    api_key = (os.environ.get("L_MARCHANDE_PROVIDER_API_KEY") or os.environ.get("NOWPAYMENTS_API_KEY") or "").strip()
    if api_key and not api_url:
        api_url = default_url
    ipn_secret = (os.environ.get("NOWPAYMENTS_IPN_SECRET") or os.environ.get("L_MARCHANDE_WEBHOOK_SECRET") or "").strip()
    auth_token = os.environ.get("NOWPAYMENTS_AUTH_TOKEN", "").strip()
    email = os.environ.get("NOWPAYMENTS_EMAIL", "").strip()
    password = os.environ.get("NOWPAYMENTS_PASSWORD", "").strip()
    is_prod = os.environ.get("L_MARCHANDE_ENV", "").strip().lower() == "production"
    return {
        "api_url": api_url.rstrip("/"),
        "api_key": api_key,
        "ipn_secret": ipn_secret,
        "auth_token": auth_token,
        "email": email,
        "password": password,
        "is_prod": is_prod,
        "configured": bool(api_url and api_key),
    }

def _http_json(method: str, url: str, headers: Dict[str, str], payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json", "User-Agent": "L-Marchande/1.0", **headers}
    if body is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))

def verify_webhook_timestamp(ts_header: Optional[str], max_skew_sec: int = 300) -> Tuple[bool, str]:
    is_prod = os.environ.get("L_MARCHANDE_ENV", "").strip().lower() == "production"
    if not ts_header:
        if is_prod:
            return False, "En-tête X-Webhook-Timestamp obligatoire en production."
        return True, ""
    try:
        ts_val = int(ts_header.strip())
    except ValueError:
        return False, "X-Webhook-Timestamp invalide."
    if abs(int(time.time()) - ts_val) > max_skew_sec:
        return False, "Horodatage webhook hors fenêtre anti-rejeu (±300s)."
    return True, ""

def verify_nowpayments_ipn_signature(payload: Dict[str, Any], sig_header: str, secret: str) -> bool:
    """Vérifie la signature HMAC-SHA512 officielle de NOWPayments sur JSON trié."""
    canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    expected = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, (sig_header or "").strip().lower())

def create_provider_deposit_intent(
    tx_id: int,
    amount_currency: Decimal,
    currency: str,
    method: str,
    reference_id: str,
    ipn_callback_url: str = "",
) -> Tuple[bool, Dict[str, Any], str]:
    """Crée une facture NOWPayments (POST /invoice) avec order_id stable si le prestataire est configuré."""
    cfg = get_provider_config()
    if not cfg["configured"]:
        if cfg["is_prod"]:
            return False, {}, "Prestataire de paiement non configuré."
        return True, {"provider_intent_id": reference_id, "invoice_url": ""}, "local_sandbox"

    if method != "crypto_usdt" or currency.upper() not in ("USD", "USDT"):
        return False, {}, "Méthode ou devise non prise en charge par NOWPayments."

    payload = {
        "price_amount": float(amount_currency),
        "price_currency": "usd" if currency.upper() == "USD" else "usdttrc20",
        "pay_currency": "usdttrc20",
        "order_id": str(tx_id),
        "order_description": f"L-Marchande Deposit #{tx_id} ({reference_id})",
    }
    if ipn_callback_url:
        payload["ipn_callback_url"] = ipn_callback_url
    try:
        data = _http_json("POST", f"{cfg['api_url']}/invoice", {"x-api-key": cfg["api_key"]}, payload)
        return True, {
            "provider_intent_id": str(data.get("id") or reference_id),
            "invoice_url": str(data.get("invoice_url") or ""),
        }, "nowpayments_invoice_created"
    except Exception as e:
        print(f"[!] NOWPAYMENTS INVOICE ERROR (tx={tx_id}): {e}")
        return False, {}, "Erreur de communication lors de la création de la facture prestataire."

def verify_external_deposit_with_provider(
    provider_ref: str,
    expected_tx_id: int,
    expected_amount: Decimal,
    expected_currency: str,
) -> Tuple[bool, str, str]:
    """
    Vérifie la confirmation réelle d'un paiement dépôt via GET /payment/{provider_ref}.
    Retourne (ok, provider_status, message_sans_detail_interne).
    Contrôle : order_id == expected_tx_id, statut == 'finished', price_currency/price_amount et pay_currency/actually_paid.
    """
    cfg = get_provider_config()
    if not cfg["configured"]:
        if cfg["is_prod"]:
            return False, "unconfigured", "Aucun prestataire externe configuré en production."
        if len((provider_ref or "").strip()) < 4:
            return False, "invalid_ref", "Référence prestataire (provider_ref) manquante."
        return True, "finished", "verified_local_hmac"

    try:
        data = _http_json(
            "GET",
            f"{cfg['api_url']}/payment/{provider_ref.strip()}",
            {"x-api-key": cfg["api_key"]},
        )
        got_order = str(data.get("order_id") or "").strip()
        if got_order != str(expected_tx_id):
            return False, "order_mismatch", "Référence de commande prestataire non concordante."

        st = str(data.get("payment_status") or "").strip().lower()
        if st not in DEPOSIT_FINAL_STATUSES:
            return False, st or "unknown", f"Statut prestataire non finalisé ({st or 'inconnu'})."

        # Vérification cohérente des unités : price_amount dans price_currency
        price_cur = normalize_currency_code(str(data.get("price_currency") or ""))
        exp_cur = normalize_currency_code(expected_currency)
        price_amt = to_dec(data.get("price_amount") or 0)
        if price_cur != exp_cur or price_amt < expected_amount:
            return False, "amount_mismatch", "Montant ou devise de facture non concordant."

        # Vérification dans la devise crypto payée (actually_paid vs pay_amount dans pay_currency)
        if "pay_amount" in data and "actually_paid" in data:
            pay_amt = to_dec(data.get("pay_amount") or 0)
            act_paid = to_dec(data.get("actually_paid") or 0)
            if pay_amt > 0 and act_paid < pay_amt:
                return False, "underpaid", "Paiement crypto partiel ou insuffisant."

        return True, st, f"nowpayments_verified:{st}"
    except Exception as e:
        print(f"[!] NOWPAYMENTS VERIFY DEPOSIT ERROR (ref={provider_ref}): {e}")
        return False, "provider_error", "Impossible de vérifier le paiement auprès du prestataire."

def _get_payout_bearer_token(cfg: Dict[str, Any]) -> Optional[str]:
    if cfg["auth_token"]:
        return cfg["auth_token"]
    if cfg["email"] and cfg["password"]:
        data = _http_json(
            "POST",
            f"{cfg['api_url']}/auth",
            {"x-api-key": cfg["api_key"]},
            {"email": cfg["email"], "password": cfg["password"]},
        )
        return str(data.get("token") or "")
    return None

def initiate_provider_payout(
    tx_id: int,
    address: str,
    amount_usdt: Decimal,
    ipn_callback_url: str = "",
) -> Tuple[bool, str, str]:
    """Déclenche un retrait automatique crypto_usdt via NOWPayments POST /payout."""
    cfg = get_provider_config()
    if not cfg["configured"]:
        return False, "", "Prestataire NOWPayments non configuré pour les retraits automatiques."
    ok_coord, cleaned_addr = validate_withdrawal_coordinates("crypto_usdt", address)
    if not ok_coord:
        return False, "", cleaned_addr

    try:
        token = _get_payout_bearer_token(cfg)
        if not token:
            return False, "", "Authentification payout prestataire indisponible."
        withdrawal_item: Dict[str, Any] = {
            "address": cleaned_addr,
            "currency": "usdttrc20",
            "amount": float(amount_usdt),
            "unique_external_id": f"WD-{tx_id}",
        }
        if ipn_callback_url:
            withdrawal_item["ipn_callback_url"] = ipn_callback_url
        payload: Dict[str, Any] = {"withdrawals": [withdrawal_item]}
        if ipn_callback_url:
            payload["ipn_callback_url"] = ipn_callback_url
        data = _http_json(
            "POST",
            f"{cfg['api_url']}/payout",
            {"x-api-key": cfg["api_key"], "Authorization": f"Bearer {token}"},
            payload,
        )
        batch_id = str(data.get("id") or "").strip()
        if not batch_id:
            return False, "", "Réponse invalide du prestataire lors du lancement du retrait."
        return True, batch_id, f"nowpayments_payout_dispatched:{batch_id}"
    except Exception as e:
        print(f"[!] NOWPAYMENTS PAYOUT ERROR (tx={tx_id}): {e}")
        return False, "", "Erreur de communication lors du lancement du retrait prestataire."

def classify_payout_status(raw_status: str) -> str:
    """Classe explicitement tout statut payout NOWPayments en 'success', 'failed', 'inflight' ou 'unknown'."""
    st = (raw_status or "").strip().lower()
    if st in PAYOUT_SUCCESS_STATUSES:
        return "success"
    if st in PAYOUT_FAILED_STATUSES:
        return "failed"
    if st in PAYOUT_INFLIGHT_STATUSES:
        return "inflight"
    return "unknown"

def verify_external_payout_with_provider(payout_ref: str) -> Tuple[bool, str, str]:
    """Vérifie le statut réel d'un retrait via NOWPayments GET /payout/{payout_ref}."""
    cfg = get_provider_config()
    if not cfg["configured"]:
        if cfg["is_prod"]:
            return False, "unconfigured", "Prestataire NOWPayments non configuré en production."
        return True, "finished", "verified_local_payout"

    try:
        headers = {"x-api-key": cfg["api_key"]}
        token = _get_payout_bearer_token(cfg)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = _http_json("GET", f"{cfg['api_url']}/payout/{payout_ref.strip()}", headers)
        withdrawals = data.get("withdrawals") or []
        st = str((withdrawals[0].get("status") if withdrawals else data.get("status")) or "").strip().lower()
        return True, st, f"nowpayments_payout_status:{st or 'unknown'}"
    except Exception as e:
        print(f"[!] NOWPAYMENTS VERIFY PAYOUT ERROR (ref={payout_ref}): {e}")
        return False, "error", "Impossible de vérifier le statut du retrait auprès du prestataire."

def lookup_provider_payout_by_external_id(tx_id: int) -> Tuple[bool, str, str, str]:
    """
    Rapproche un retrait interrompu (statut 'dispatching') via GET /payout?unique_external_id=WD-{tx_id}
    sans jamais déclencher un second paiement.
    """
    cfg = get_provider_config()
    if not cfg["configured"]:
        return False, "", "unconfigured", "Prestataire non configuré."
    try:
        headers = {"x-api-key": cfg["api_key"]}
        token = _get_payout_bearer_token(cfg)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        target_ext = f"WD-{tx_id}"
        data = _http_json("GET", f"{cfg['api_url']}/payout?unique_external_id={target_ext}", headers)
        payouts = data.get("payouts") or data.get("withdrawals") or ([] if not isinstance(data, list) else data)
        if isinstance(data, dict) and "id" in data and not payouts:
            payouts = [data]
        for item in payouts:
            ext_id = str(item.get("unique_external_id") or "")
            nested = item.get("withdrawals") or []
            if ext_id == target_ext or any(str(w.get("unique_external_id") or "") == target_ext for w in nested):
                batch_id = str(item.get("batch_withdrawal_id") or item.get("id") or "").strip()
                st = str((nested[0].get("status") if nested else item.get("status")) or "").strip().lower()
                return True, batch_id, st, f"nowpayments_payout_recovered:{st or 'unknown'}"
        return False, "", "not_found", "Aucun payout trouvé chez le prestataire pour cette référence."
    except Exception as e:
        print(f"[!] NOWPAYMENTS LOOKUP PAYOUT ERROR (tx={tx_id}): {e}")
        return False, "", "error", "Impossible de rapprocher le retrait auprès du prestataire."
