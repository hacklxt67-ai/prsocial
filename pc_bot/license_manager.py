#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
   PR.SOCIAL UNIVERSAL LICENSE MANAGER • PC WINDOWS & ANDROID TERMUX
   Contrôle d'accès strict : 1 Utilisateur = 1 Appareil = 1 Clé de Licence
================================================================================
"""

import os
import sys
import json
import uuid

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
import socket
import hashlib
import time
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, Tuple
from urllib.parse import urlsplit

# Couleurs ANSI
RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
RED = "\033[91m"
WHITE = "\033[97m"
MAGENTA = "\033[95m"
DIM = "\033[2m"

HOME_DIR = os.path.expanduser("~")
DATA_DIR = os.path.join(HOME_DIR, "social_bot_data")
DEVICE_ID_FILE = os.environ.get("PR_DEVICE_ID_PATH") or os.path.join(DATA_DIR, ".device_id")
REVOKED_KEYS_FILE = os.path.join(DATA_DIR, ".revoked_keys.json")

DEFAULT_SERVER_URL = "https://prsocial-admin-portal.netlify.app"


def _is_local_server_url(url: str) -> bool:
    try:
        parsed = urlsplit((url or "").strip())
        return parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    except ValueError:
        return False

def _strip_ansi(text: str) -> str:
    return re.sub(r'\x1b\[[0-9;]*m', '', text)

def _display_width(text: str) -> int:
    w = 0
    for ch in text:
        ea = unicodedata.east_asian_width(ch)
        if ea in ('W', 'F') or ord(ch) > 0x1F000:
            w += 2
        else:
            w += 1
    return w

def _pad_box_row(content: str, width: int = 70) -> str:
    rl = _display_width(_strip_ansi(content))
    p = max(0, width - rl)
    return f" │  {content}{' ' * p}│"

LOGO_BOT_HEADER = f"""{CYAN}{BOLD}
  ██████╗ ██████╗       ███████╗ ██████╗  ██████╗██╗ █████╗ ██╗     
  ██╔══██╗██╔══██╗      ██╔════╝██╔═══██╗██╔════╝██║██╔══██╗██║     
  ██████╔╝██████╔╝█████╗███████╗██║   ██║██║     ██║███████║██║     
  ██╔═══╝ ██╔══██╗╚════╝╚════██║██║   ██║██║     ██║██╔══██║██║     
  ██║     ██║  ██║      ███████║╚██████╔╝╚██████╗██║██║  ██║███████╗
  ╚═╝     ╚═╝  ╚═╝      ╚══════╝ ╚═════╝  ╚═════╝╚═╝╚═╝  ╚═╝╚══════╝{RESET}"""

def get_universal_device_id() -> str:
    """
    Génère et persiste un identifiant matériel unique et stable (HWID)
    pour l'appareil (PC Windows, Linux, Mac ou smartphone Android Termux).
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(DEVICE_ID_FILE):
        try:
            with open(DEVICE_ID_FILE, "r", encoding="utf-8") as f:
                did = f.read().strip()
                if did and (did.startswith("PC-") or did.startswith("TMX-") or did.startswith("DEV-")):
                    return did
        except Exception:
            pass

    import platform
    parts = []
    try:
        parts.append(platform.node())
        parts.append(platform.machine())
        parts.append(platform.system())
    except Exception:
        pass
    try:
        parts.append(str(uuid.getnode()))  # Adresse MAC
    except Exception:
        pass
    try:
        uname = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or os.environ.get("USER") or os.environ.get("USERNAME") or "node"
        parts.append(uname)
    except Exception:
        pass

    raw_seed = "_".join(parts)
    h = hashlib.sha256(raw_seed.encode("utf-8")).hexdigest().upper()
    prefix = "PC" if sys.platform == "win32" else "TMX"
    device_id = f"{prefix}-{h[:4]}-{h[4:8]}-{h[8:12]}"

    try:
        with open(DEVICE_ID_FILE, "w", encoding="utf-8") as f:
            f.write(device_id)
    except Exception:
        pass

    return device_id

class UniversalLicenseManager:
    def __init__(self, config_paths: Optional[list] = None):
        self.device_id = get_universal_device_id()
        self.dev_short = self.device_id.split("-")[1] if "-" in self.device_id else self.device_id[:4]
        
        base_dir = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
        parent_dir = os.path.dirname(base_dir)
        exe_dir = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else ""
        default_candidates = [
            *([os.environ["PR_LICENSE_PATH"]] if os.environ.get("PR_LICENSE_PATH") else []),
            *([os.path.join(exe_dir, "config.json")] if exe_dir else []),
            os.path.join(os.getcwd(), "config.json"),
            os.path.join(base_dir, "config.json"),
            os.path.join(parent_dir, "config.json"),
            os.path.join(base_dir, "pc_bot", "config.json"),
            os.path.join(parent_dir, "pc_bot", "config.json"),
            os.path.join(base_dir, "termux_bot", "config.json"),
            os.path.join(parent_dir, "termux_bot", "config.json"),
            os.path.join(DATA_DIR, "config.json"),
            os.path.join(HOME_DIR, "social_bot_data", "config.json"),
            os.path.join(DATA_DIR, "license.json"),
        ]
        seen = set()
        dedup_paths = []
        for p in (config_paths or []) + default_candidates:
            try:
                norm = os.path.normpath(os.path.abspath(p))
                if norm not in seen:
                    seen.add(norm)
                    dedup_paths.append(norm)
            except Exception:
                pass
        self.config_paths = dedup_paths
        self.server_url = self._detect_server_url()

    def _detect_server_url(self) -> str:
        for p in self.config_paths:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        d = json.load(f)
                        url = d.get("license_server_url", "").strip()
                        if url:
                            return url.rstrip("/")
                except Exception:
                    pass
        return DEFAULT_SERVER_URL

    def get_saved_key(self) -> str:
        for p in self.config_paths:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        d = json.load(f)
                        k = d.get("license_key", "").strip()
                        if k:
                            return k
                except Exception:
                    pass
        return ""

    def verify_device_entitlement_with_cache(self, cache_seconds: float = 120.0) -> Tuple[bool, str, Dict[str, Any]]:
        """Check device-bound licenses against the HTTPS licensing service."""
        import requests

        if not self.server_url.lower().startswith("https://") and not _is_local_server_url(self.server_url):
            return False, "L’URL du serveur de licences doit utiliser HTTPS.", {"status": "CONFIGURATION_ERROR"}
        try:
            response = requests.post(
                f"{self.server_url}/api/v1/device/verify",
                json={"device_id": self.device_id},
                timeout=6.0,
            )
            if response.status_code == 404:
                return False, "Aucune licence enregistrée sur cet appareil.", {"status": "MISSING"}
            if response.status_code != 200:
                return False, "Le serveur de licences est indisponible.", {"status": "SERVER_UNREACHABLE"}
            data = response.json()
            info = data.get("info", {}) if isinstance(data, dict) else {}
            if data.get("is_valid"):
                return True, data.get("message") or "Appareil autorisé par le serveur.", info
            return False, data.get("message") or "Aucune licence active pour cet appareil.", info
        except Exception:
            return False, "Impossible de joindre le serveur de licences. Vérifiez la connexion Internet.", {"status": "SERVER_UNREACHABLE"}

    def verify_key_with_cache(self, key: str, cache_seconds: float = 120.0) -> Tuple[bool, str, Dict[str, Any]]:
        """Verify against the licensing server; never trust an unsigned local cache."""
        normalized = (key or "").strip().upper()
        device_valid, device_message, device_info = self.verify_device_entitlement_with_cache(cache_seconds)
        if device_valid:
            return True, device_message, device_info
        if not normalized:
            return False, device_message or "Aucune licence enregistrée sur cet appareil.", device_info
        valid, message, info = self.verify_key(normalized)
        info = info if isinstance(info, dict) else {}
        status = str(info.get("status") or ("ACTIVE" if valid else "INVALID"))
        if valid:
            return True, message, info
        return False, message, info

    @staticmethod
    def _license_expiry_timestamp(value):
        if not value:
            return None
        raw = str(value).strip()
        for fmt in ("%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                expiry = datetime.strptime(raw, fmt)
                if fmt in ("%d/%m/%Y", "%Y-%m-%d"):
                    expiry = expiry.replace(hour=23, minute=59, second=59)
                return expiry.timestamp()
            except ValueError:
                pass
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    def save_license_key(self, key: str):
        key = key.strip().upper()
        for p in self.config_paths:
            try:
                abs_p = os.path.abspath(p)
                d = os.path.dirname(abs_p)
                if d:
                    os.makedirs(d, exist_ok=True)
                data = {}
                if os.path.exists(abs_p):
                    try:
                        with open(abs_p, "r", encoding="utf-8") as f:
                            data = json.load(f)
                    except Exception:
                        data = {}
                data["license_key"] = key
                with open(abs_p, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
            except Exception:
                continue

    def clear_saved_key(self):
        """Efface définitivement toute clé enregistrée en local lors d'une révocation ou d'une clé inconnue."""
        extra_targets = [
            r"D:\social_pc_bot\config.json",
            os.path.join(DATA_DIR, "config.json"),
            os.path.join(HOME_DIR, "social_bot_data", "config.json"),
            os.path.join(os.getcwd(), "config.json"),
        ]
        all_paths = list(self.config_paths) + extra_targets
        for p in all_paths:
            try:
                abs_p = os.path.abspath(p)
                if os.path.exists(abs_p):
                    with open(abs_p, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if "license_key" in data and data["license_key"]:
                        data["license_key"] = ""
                        with open(abs_p, "w", encoding="utf-8") as f:
                            json.dump(data, f, indent=2)
            except Exception:
                pass
        lic_file = os.path.join(DATA_DIR, "license.json")
        if os.path.exists(lic_file):
            try:
                os.remove(lic_file)
            except Exception:
                pass

    def blacklist_key(self, key: str):
        """Mémorise localement une clé révoquée par l'administrateur."""
        key = key.strip().upper()
        if not key:
            return
        os.makedirs(DATA_DIR, exist_ok=True)
        revoked = set()
        if os.path.exists(REVOKED_KEYS_FILE):
            try:
                with open(REVOKED_KEYS_FILE, "r", encoding="utf-8") as f:
                    revoked = set(json.load(f))
            except Exception:
                revoked = set()
        revoked.add(key)
        try:
            with open(REVOKED_KEYS_FILE, "w", encoding="utf-8") as f:
                json.dump(list(revoked), f)
        except Exception:
            pass

    def is_key_blacklisted(self, key: str) -> bool:
        """Vérifie si la clé a été révoquée par l'administrateur."""
        key = key.strip().upper()
        if not key or not os.path.exists(REVOKED_KEYS_FILE):
            return False
        try:
            with open(REVOKED_KEYS_FILE, "r", encoding="utf-8") as f:
                revoked = json.load(f)
                return key in revoked
        except Exception:
            return False

    def unblacklist_key(self, key: str):
        """Retire une clé de la blacklist locale si elle a été réactivée par l'administrateur."""
        key = key.strip().upper()
        if not key or not os.path.exists(REVOKED_KEYS_FILE):
            return
        try:
            with open(REVOKED_KEYS_FILE, "r", encoding="utf-8") as f:
                revoked = set(json.load(f))
            if key in revoked:
                revoked.remove(key)
                with open(REVOKED_KEYS_FILE, "w", encoding="utf-8") as f:
                    json.dump(list(revoked), f)
        except Exception:
            pass

    def verify_key(self, key: str) -> Tuple[bool, str, Dict[str, Any]]:
        """Ask the HTTPS licensing service to validate a key for this device."""
        normalized = (key or "").strip().upper()
        if not normalized:
            return False, "Aucune cle de licence fournie.", {"status": "NOT_FOUND"}
        if not self.server_url.lower().startswith("https://") and not _is_local_server_url(self.server_url):
            return False, "L’URL du serveur de licences doit utiliser HTTPS.", {"status": "CONFIGURATION_ERROR"}

        import requests
        try:
            response = requests.post(
                f"{self.server_url}/api/v1/license/verify",
                json={"license_key": normalized, "device_id": self.device_id},
                timeout=6.0,
            )
            if response.status_code == 404:
                return False, "Aucune licence enregistrée sur cet appareil.", {"status": "MISSING"}
            if response.status_code != 200:
                return False, "Le serveur de licences est indisponible.", {"status": "SERVER_UNREACHABLE"}
            data = response.json()
            if not isinstance(data, dict):
                return False, "Reponse invalide du serveur de licences.", {"status": "SERVER_UNREACHABLE"}
            info = data.get("info", {})
            info = info if isinstance(info, dict) else {}
            valid = bool(data.get("is_valid", data.get("ok", False)))
            message = str(data.get("message") or ("Licence valide." if valid else "Licence refusee."))
            if valid:
                self.unblacklist_key(normalized)
                return True, message, info
            status = str(info.get("status") or "INVALID")
            if status in {"REVOKED", "NOT_FOUND", "EXPIRED", "DEVICE_MISMATCH", "DELETED"}:
                self.clear_saved_key()
                self.blacklist_key(normalized)
            return False, message, info
        except Exception:
            return False, "Impossible de joindre le serveur de licences. Verifiez la connexion Internet.", {"status": "SERVER_UNREACHABLE"}

    def activate_key(self, key: str, contact: str = "") -> Tuple[bool, str, Dict[str, Any]]:
        """
        Active et enregistre la clé pour cet appareil.
        """
        key = key.strip().upper()
        # Les clés HWID sont déjà activées et liées à leur appareil dans la base serveur.
        if key.startswith(("PR-KEY-", "PR-KEY2-")):
            ok, msg, info = self.verify_key(key)
            if ok:
                self.unblacklist_key(key)
                self.save_license_key(key)
            return ok, msg, info

        if not self.server_url.lower().startswith("https://") and not _is_local_server_url(self.server_url):
            return False, "L’URL du serveur de licences doit utiliser HTTPS.", {"status": "CONFIGURATION_ERROR"}
        import requests
        try:
            response = requests.post(
                f"{self.server_url}/api/v1/license/activate",
                json={
                    "license_key": key,
                    "device_id": self.device_id,
                    "device_info": f"{sys.platform} - {socket.gethostname()}",
                    "contact": contact,
                },
                timeout=6.0,
            )
            if response.status_code != 200:
                return False, "Le serveur d’activation est indisponible.", {"status": "SERVER_UNREACHABLE"}
            data = response.json()
            if data.get("ok"):
                self.unblacklist_key(key)
                self.save_license_key(key)
                return True, data.get("message", "Clé activée avec succès !"), data.get("info", {})
            return False, data.get("message", "Échec d’activation."), data.get("info", {})
        except Exception:
            return False, "Impossible de joindre le serveur d’activation. Vérifiez la connexion Internet.", {"status": "SERVER_UNREACHABLE"}

    def enforce_license_login(self) -> bool:
        """
        Point d'entrée obligatoire :
        Vérifie la licence avant tout accès au bot.
        Si la licence est manquante ou invalide, affiche l'écran de Login / Activation.
        """
        device_ok, _device_message, device_info = self.verify_device_entitlement_with_cache()
        if device_ok:
            expires = device_info.get("expires_at") or "Illimité"
            days = device_info.get("days_left")
            suffix = f"({days} jours restants)" if days is not None else ""
            print(f"  {GREEN}{BOLD}✓ LICENCE HWID VALIDÉE{RESET} : {WHITE}{self.device_id}{RESET} · Expire : {YELLOW}{expires} {suffix}{RESET}")
            time.sleep(0.6)
            return True

        saved_key = self.get_saved_key()
        if saved_key:
            ok, msg, info = self.verify_key(saved_key)
            if ok:
                exp = info.get("expires_at", "Illimité")
                days = info.get("days_left", "")
                days_txt = f"({days} jours restants)" if days != "" else ""
                print(f"  {GREEN}{BOLD}✓ LICENCE VÉRIFIÉE{RESET} : {WHITE}Appareil {BOLD}{self.device_id}{RESET} · Expire : {YELLOW}{exp} {days_txt}{RESET}")
                time.sleep(0.8)
                return True

        # Mode non-interactif (application Web / .exe / worker en arrière-plan) :
        # ne jamais bloquer ou planter sur input() sans terminal actif.
        if os.environ.get("PR_WEB_WORKER") == "1" or not (sys.stdin and getattr(sys.stdin, "isatty", lambda: False)()):
            return False

        # Écran d'Activation Obligatoire (Design Officiel)
        while True:
            if sys.stdout and hasattr(sys.stdout, 'isatty') and sys.stdout.isatty():
                os.system('cls' if os.name == 'nt' else 'clear')
            elif sys.stdout:
                sys.stdout.write('\033[2J\033[H')

            # 1. Logo en haut
            print(LOGO_BOT_HEADER)

            # 2. Cadres officiels
            box_top = f" {CYAN}┌{'─' * 72}┐{RESET}"
            box_bot = f" {CYAN}└{'─' * 72}┘{RESET}"

            print()
            print(box_top)
            print(_pad_box_row(f"{WHITE}Abonnement : {GREEN}{BOLD}8000 ar = 2$ par semaine{RESET}"))
            print(_pad_box_row(""))
            print(_pad_box_row(f"{YELLOW}{BOLD}Paiements acceptés :{RESET}"))
            print(_pad_box_row(f"• {WHITE}Binance ID : {CYAN}{BOLD}826509536{RESET}"))
            print(_pad_box_row(f"• {WHITE}MVola      : {GREEN}{BOLD}0347281599{RESET} {WHITE}(Baggio Michel){RESET}"))
            print(box_bot)

            print()
            print(box_top)
            print(_pad_box_row(f"{WHITE}HWID    : {YELLOW}{BOLD}{self.device_id}{RESET}"))
            print(_pad_box_row(f"{WHITE}STATUT  : {RED}{BOLD}🔴 Non activé{RESET}"))
            print(box_bot)

            print()
            print(f" {GREEN}{BOLD}[1] 🔑 Entrer la clé de licence{RESET}")
            print(f" {RED}{BOLD}[2] ❌ Quitter l'application{RESET}")
            print()

            if saved_key:
                print(f" {RED}⚠️ Clé actuelle invalide ou expirée : {saved_key}{RESET}\n")

            sys.stdout.flush()

            try:
                choice = input(f" {CYAN}▶{RESET} {WHITE}{BOLD}Sélectionner une option [1-2] :{RESET} ").strip()
            except (KeyboardInterrupt, EOFError, RuntimeError, OSError):
                return False

            if choice == "1":
                print()
                try:
                    user_key = input(f" {WHITE}{BOLD}🔑 Entrer la clé de licence :{RESET} ").strip().upper()
                except (KeyboardInterrupt, EOFError, RuntimeError, OSError):
                    return False
                if not user_key:
                    print(f" {RED}Clé vide.{RESET}")
                    time.sleep(1.5)
                    continue

                print(f"\n {CYAN}⏳ Vérification de la licence pour l'appareil {self.device_id}...{RESET}")
                ok, msg, info = self.activate_key(user_key)
                if ok:
                    print(f"\n {GREEN}{BOLD}✓ SUCCÈS ! LICENCE ACTIVÉE AVEC SUCCÈS !{RESET}")
                    exp = info.get("expires_at") or "Actif"
                    print(f" {WHITE}Appareil : {GREEN}{self.device_id}{RESET}")
                    print(f" {WHITE}Expire le: {YELLOW}{exp}{RESET}\n")
                    time.sleep(2)
                    return True
                else:
                    print(f"\n {RED}{BOLD}❌ ACTIVATION REFUSÉE :{RESET} {RED}{msg}{RESET}")
                    input(f"\n Appuyez sur {BOLD}Entrée{RESET} pour réessayer...")

            elif choice in ["2", "q", "exit"]:
                return False

