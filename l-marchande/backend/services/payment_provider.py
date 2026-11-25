import os
import re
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

def to_dec(val: Any) -> Decimal:
    return Decimal(str(val)).quantize(QUANT_6, rounding=ROUND_HALF_UP)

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

def verify_external_deposit_with_provider(provider_ref: str, expected_amount: Decimal, expected_currency: str) -> Tuple[bool, str]:
    """
    Vérifie la confirmation réelle auprès de l'API du prestataire si configurée.
    En production (L_MARCHANDE_ENV=production), refuse tout webhook si aucun prestataire externe n'est configuré.
    """
    api_url = os.environ.get("L_MARCHANDE_PROVIDER_API_URL", "").strip()
    api_key = os.environ.get("L_MARCHANDE_PROVIDER_API_KEY", "").strip()
    is_prod = os.environ.get("L_MARCHANDE_ENV", "").strip().lower() == "production"

    if not api_url or not api_key:
        if is_prod:
            return False, "Aucun prestataire externe configuré pour vérifier la preuve de paiement en production."
        if len((provider_ref or "").strip()) < 4:
            return False, "Référence prestataire (provider_ref) manquante."
        return True, "verified_local_hmac"

    url = f"{api_url.rstrip('/')}/payments/{provider_ref.strip()}"
    req = urllib.request.Request(url, headers={"x-api-key": api_key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        st = str(data.get("payment_status", "")).lower()
        if st not in ("finished", "confirmed", "paid"):
            return False, f"Statut prestataire non finalisé : {st}"
        got_amt = to_dec(data.get("actually_paid") or data.get("pay_amount") or 0)
        got_cur = str(data.get("pay_currency") or "").upper()
        if got_cur != expected_currency.upper() or got_amt < expected_amount:
            return False, f"Écart prestataire : reçu {got_amt} {got_cur}, attendu {expected_amount} {expected_currency}"
        return True, f"provider_verified:{st}"
    except Exception as e:
        return False, f"Échec vérification API prestataire : {e}"
