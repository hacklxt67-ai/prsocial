import os
import sys
import json
import uuid
import socket
import hashlib
import hmac
import requests
from datetime import datetime
from typing import Optional, Dict, Any, Tuple

current_dir = os.path.dirname(os.path.abspath(__file__))
HOME_DIR = os.path.expanduser("~")
DATA_DIR = os.path.join(HOME_DIR, "social_bot_data")
DEVICE_ID_FILE = os.path.join(DATA_DIR, ".device_id")
LICENSE_FILE = os.path.join(DATA_DIR, "license.json")

# URL par défaut du serveur de licence (peut être modifiée dans config.json)
DEFAULT_SERVER_URL = "https://prsocial-admin-portal.netlify.app"
MASTER_SECRET_SIGNING_KEY = b"PR_SOCIAL_ADMIN_MASTER_SECRET_KEY_2026_BAGIO67"
try:
    from license_key_format import parse_hardware_license_key
except ImportError:
    from termux_bot.license_key_format import parse_hardware_license_key

def _is_mobile_or_termux() -> bool:
    if os.environ.get("PR_ANDROID") == "1" or "TERMUX_VERSION" in os.environ:
        return True
    prefix = os.environ.get("PREFIX", "")
    return os.path.exists("/data/data/com.termux") or "com.termux" in prefix


def _is_local_server_url(url: str) -> bool:
    return (url or "").strip().lower().startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))


def get_device_id() -> str:
    """Share the canonical HWID used by login, license UI, and task workers."""
    try:
        from termux_bot.license_manager import get_universal_device_id
    except ImportError:
        from license_manager import get_universal_device_id
    return get_universal_device_id()

class TermuxLicenseClient:
    def __init__(self, server_url: Optional[str] = None):
        self.device_id = get_device_id()
        self.server_url = (server_url or self._load_server_url()).rstrip("/")
        self.cached_key = self._load_cached_key()

    def _load_server_url(self) -> str:
        cfg_paths = [
            os.path.join(DATA_DIR, "config.json"),
            os.path.join(current_dir, "config.json")
        ]
        for p in cfg_paths:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if data.get("license_server_url"):
                            return data["license_server_url"]
                except Exception:
                    pass
        return DEFAULT_SERVER_URL

    def _load_cached_key(self) -> str:
        if os.path.exists(LICENSE_FILE):
            try:
                with open(LICENSE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data.get("license_key", "").strip()
            except Exception:
                pass
        return ""

    def save_license_key(self, key: str):
        self.cached_key = key.strip().upper()
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(LICENSE_FILE, "w", encoding="utf-8") as f:
                json.dump({"license_key": self.cached_key, "device_id": self.device_id}, f, indent=2)
        except Exception:
            pass

    def clear_saved_key(self):
        """Efface la clé locale en cas de révocation par l'administrateur."""
        self.cached_key = ""
        try:
            if os.path.exists(LICENSE_FILE):
                os.remove(LICENSE_FILE)
        except Exception:
            pass

    def check_license(self, key_override: Optional[str] = None) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Interroge le serveur FastAPI pour vérifier si la licence actuelle est valide.
        Retourne (is_valid, message, info)
        Si révoquée ou supprimée par l'admin, efface immédiatement la clé en local.
        """
        key = (key_override or self.cached_key or "").strip().upper()
        # The admin registry can approve an enrolled HWID directly, so an
        # already-issued device does not need to re-enter its replacement key.
        entitlement_message = ""
        entitlement_info: Dict[str, Any] = {}
        if not key_override:
            try:
                try:
                    from termux_bot.license_manager import UniversalLicenseManager
                except ImportError:
                    from license_manager import UniversalLicenseManager
                entitlement = UniversalLicenseManager().verify_device_entitlement_with_cache()
                if entitlement[0]:
                    return entitlement
                entitlement_message = entitlement[1]
                entitlement_info = entitlement[2]
            except Exception:
                entitlement_message = ""
                entitlement_info = {}
        if not key:
            return False, entitlement_message or "Aucune clé de licence configurée sur cet appareil.", entitlement_info

        url = f"{self.server_url}/api/v1/license/verify"
        payload = {
            "license_key": key,
            "device_id": self.device_id
        }

        if not (_is_mobile_or_termux() and _is_local_server_url(self.server_url)):
            try:
                resp = requests.post(url, json=payload, timeout=4.0)
                if resp.status_code == 200:
                    data = resp.json()
                    is_valid = bool(data.get("is_valid", False))
                    msg = data.get("message", "Réponse serveur")
                    info = data.get("info", {}) if isinstance(data.get("info"), dict) else {}
                    status = str(info.get("status") or ("ACTIVE" if is_valid else "REVOKED")).upper()
                    if not is_valid and status == "UNUSED":
                        act_resp = requests.post(
                            f"{self.server_url}/api/v1/license/activate",
                            json={"license_key": key, "device_id": self.device_id},
                            timeout=4.0,
                        )
                        if act_resp.status_code == 200:
                            act_data = act_resp.json()
                            if act_data.get("ok"):
                                return True, act_data.get("message", "Licence activée."), act_data.get("info", {})
                    if is_valid:
                        return True, msg, info
                    if status in ["REVOKED", "EXPIRED", "DELETED", "DEVICE_MISMATCH"]:
                        self.clear_saved_key()
                        return False, msg, info
                    # Si NOT_FOUND sur Netlify, laisser le fallback .lic_registry.json vérifier
            except Exception:
                pass

        if True:
            # Serveur local inaccessible -> Fallback Registre GitHub Chiffré
            ONLINE_REGISTRY_URL = "https://raw.githubusercontent.com/Baggio67/media.sc/main/.lic_registry.json"
            reg_data = None
            try:
                import time
                import base64
                cache_buster = int(time.time())
                r_reg = requests.get(
                    f"{ONLINE_REGISTRY_URL}?t={cache_buster}",
                    timeout=2.5,
                    headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
                )
                if r_reg.status_code == 200:
                    reg_data = r_reg.json()
            except Exception:
                reg_data = None
            if reg_data is None:
                for cand in (
                    os.path.join(DATA_DIR, ".lic_registry.json"),
                    os.path.join(current_dir, ".lic_registry.json"),
                    os.path.join(os.path.dirname(current_dir), ".lic_registry.json"),
                    os.path.join(os.getcwd(), ".lic_registry.json"),
                ):
                    if os.path.exists(cand):
                        try:
                            with open(cand, "r", encoding="utf-8") as rf:
                                reg_data = json.load(rf)
                                break
                        except Exception:
                            pass
            try:
                import base64
                if isinstance(reg_data, dict):
                    vault_str = reg_data.get("vault", "")
                    if vault_str:
                        expected_sig = hashlib.sha256(
                            MASTER_SECRET_SIGNING_KEY + vault_str.encode("ascii")
                        ).hexdigest()[:16]
                        if not hmac.compare_digest(str(reg_data.get("sig", "")), expected_sig):
                            raise ValueError("Signature du registre invalide")
                        enc_bytes = base64.b64decode(vault_str.encode("ascii"))
                        keystream = hashlib.sha256(MASTER_SECRET_SIGNING_KEY + b"_REG_CIPHER_2026").digest()
                        dec = bytearray(len(enc_bytes))
                        for i, b in enumerate(enc_bytes):
                            dec[i] = b ^ keystream[i % 32] ^ ((i * 41) & 0xFF)
                        inner = json.loads(dec.decode("utf-8"))
                        active_list = set(inner.get("act", []))
                        revoked_list = set(inner.get("rev", []))
                    else:
                        active_list = set(reg_data.get("active_keys", []))
                        revoked_list = set(reg_data.get("revoked_keys", []))

                    key_hash = hashlib.sha256(MASTER_SECRET_SIGNING_KEY + b"::SALT_KEY::" + key.strip().upper().encode("utf-8")).hexdigest()

                    if key_hash in revoked_list or key in revoked_list:
                        self.clear_saved_key()
                        return False, "⛔ Cette licence a été révoquée par l'administrateur.", {"status": "REVOKED"}

                    # Clés matérielles signées v1/v2.
                    if key.startswith(("PR-KEY-", "PR-KEY2-")):
                        try:
                            hardware = parse_hardware_license_key(key, MASTER_SECRET_SIGNING_KEY)
                            dev_short = self.device_id.split("-")[1] if "-" in self.device_id else self.device_id[:4]
                            if hardware["device_code"] != dev_short:
                                return False, f"Cette licence est verrouillée sur un autre appareil ({hardware['device_code']} != {dev_short}).", {"status": "DEVICE_MISMATCH"}
                            if hardware["version"] == 2 and key_hash not in active_list and key not in active_list:
                                self.clear_saved_key()
                                return False, "Cette clé v2 n'est pas active dans le registre officiel.", {"status": "NOT_FOUND"}
                            exp_dt = hardware["expires_at"]
                            if datetime.now() <= exp_dt:
                                return True, "Licence active certifiée par l'administrateur.", {
                                    "status": "ACTIVE",
                                    "license_key": key,
                                    "device_id": self.device_id,
                                    "expires_at": exp_dt.strftime("%d/%m/%Y"),
                                    "days_left": max(0, (exp_dt - datetime.now()).days)
                                }
                        except ValueError:
                            pass

                    # Pour clés standard (PR-XXXX-XXXX-XXXX), présence obligatoire dans le registre
                    if key_hash not in active_list and key not in active_list:
                        self.clear_saved_key()
                        return False, "⛔ Cette licence n'existe pas ou a été supprimée par l'administrateur.", {"status": "NOT_FOUND"}
                    return True, "Licence active certifiée par le registre officiel.", {"status": "ACTIVE", "license_key": key}
            except Exception:
                pass

            # Mode secours connexion mobile instable : si clé matérielle signée et non expirée, maintenir l'accès
            if key.startswith(("PR-KEY-", "PR-KEY2-")):
                try:
                    hardware = parse_hardware_license_key(key, MASTER_SECRET_SIGNING_KEY)
                    dev_short = self.device_id.split("-")[1] if "-" in self.device_id else self.device_id[:4]
                    if hardware["device_code"] != dev_short:
                        return False, f"Cette licence est verrouillée sur un autre appareil ({hardware['device_code']} != {dev_short}).", {"status": "DEVICE_MISMATCH"}
                    exp_dt = hardware["expires_at"]
                    if datetime.now() <= exp_dt:
                        return True, "Licence active certifiée (validation locale résiliente).", {
                            "status": "ACTIVE",
                            "license_key": key,
                            "device_id": self.device_id,
                            "expires_at": exp_dt.strftime("%d/%m/%Y"),
                            "days_left": max(0, (exp_dt - datetime.now()).days)
                        }
                except ValueError:
                    pass
            return False, "Impossible de contacter le serveur ou le registre officiel de licence. Connexion requise.", {}

    def activate_license(self, key: str, contact: str = "") -> Tuple[bool, str, Dict[str, Any]]:
        """Active une nouvelle clé sur ce smartphone."""
        key = key.strip().upper()

        # Mode direct pour clé matérielle signée (PR-KEY-...)
        if key.startswith(("PR-KEY-", "PR-KEY2-")):
            ok, msg, info = self.check_license(key)
            if ok:
                self.save_license_key(key)
                return True, "Licence activée avec succès !", info
            return False, msg, info

        url = f"{self.server_url}/api/v1/license/activate"
        
        device_info = "Android Termux"
        try:
            device_info = f"Termux ({os.uname().machine} - {socket.gethostname()})"
        except Exception:
            pass

        payload = {
            "license_key": key,
            "device_id": self.device_id,
            "device_info": device_info,
            "contact": contact
        }

        if not (_is_mobile_or_termux() and _is_local_server_url(self.server_url)):
            try:
                resp = requests.post(url, json=payload, timeout=2)
                data = resp.json()
                ok = bool(data.get("ok", False))
                msg = data.get("message", "")
                info = data.get("info", {})
                if ok:
                    self.save_license_key(key)
                return ok, msg, info
            except Exception:
                pass

        ok_reg, msg_reg, info_reg = self.check_license(key)
        if ok_reg:
            self.save_license_key(key)
            return True, msg_reg, info_reg
        if _is_mobile_or_termux() and _is_local_server_url(self.server_url):
            return False, "Clé introuvable dans le registre officiel : utilisez une clé PR-KEY2 liée à votre HWID.", info_reg
        return False, msg_reg or "Impossible de contacter le serveur d'activation.", info_reg

    def get_payment_instructions(self) -> Dict[str, Any]:
        """Récupère les coordonnées officielles MVola et USDT (avec fallback hors-ligne)."""
        url = f"{self.server_url}/api/v1/payment/instructions"
        try:
            resp = requests.get(url, timeout=5)
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            pass
        return {
            "ok": True,
            "price_usd": 2.0,
            "duration_days": 7,
            "mvola": {
                "number": "0347281599",
                "name": "Baggio Michel",
                "rate_mga": "8000",
                "amount_to_pay": "8 000 MGA"
            },
            "usdt": {
                "address": "826509536",
                "network": "Binance Pay / ID",
                "amount_to_pay": "2.00 USDT"
            },
            "support": "@BaggioMichel"
        }

    def submit_payment_proof(self, method: str, ref: str, sender_contact: str, local_amount: str = "") -> Tuple[bool, str]:
        """Envoie la référence de transaction à l'administrateur."""
        url = f"{self.server_url}/api/v1/payment/submit"
        payload = {
            "method": method.upper(),
            "transaction_ref": ref.strip(),
            "sender_contact": sender_contact.strip(),
            "amount_local": local_amount or ("9 500 MGA" if method.upper() == "MVOLA" else "2.00 USDT"),
            "amount_usd": 2.0,
            "notes": f"Envoyé depuis Termux ({self.device_id})"
        }
        try:
            resp = requests.post(url, json=payload, timeout=10)
            data = resp.json()
            if resp.status_code == 200 and data.get("ok"):
                return True, data.get("message", "Preuve enregistrée.")
            return False, data.get("detail", "Échec de l'envoi.")
        except Exception as e:
            return False, f"Erreur lors de l'envoi de la preuve : {str(e)}"
