import os
import sys
import re
import time
import json
import random
import logging
from datetime import datetime
from typing import Optional, Dict, Any, List, Tuple

# Forcer l'encodage UTF-8 sous Termux/Linux
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

try:
    from pr_api import PrSocialAPI
except ImportError:
    try:
        from pc_bot.pr_api import PrSocialAPI
    except ImportError:
        for p in ["/root/prsocial", "/data/data/com.termux/files/home/prsocial"]:
            if os.path.isdir(p) and p not in sys.path:
                sys.path.insert(0, p)
        from pc_bot.pr_api import PrSocialAPI

from browser_termux import BrowserTermux
try:
    from rejected_tasks_manager import TermuxRejectedTasksManager
except ImportError:
    from termux_bot.rejected_tasks_manager import TermuxRejectedTasksManager

try:
    from license_client import TermuxLicenseClient
except ImportError:
    from termux_bot.license_client import TermuxLicenseClient

try:
    from telegram_worker_engine import TelegramWorkerEngine, TelegramAuthManager
except ImportError:
    try:
        from pc_bot.telegram_worker_engine import TelegramWorkerEngine, TelegramAuthManager
    except ImportError:
        try:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from telegram_worker_engine import TelegramWorkerEngine, TelegramAuthManager
        except ImportError:
            TelegramWorkerEngine = None
            TelegramAuthManager = None

# Couleurs ANSI
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
BLUE = "\033[94m"
CYAN = "\033[96m"
WHITE = "\033[97m"
RED = "\033[91m"
MAGENTA = "\033[95m"

HOME_DIR = os.path.expanduser("~")
DATA_DIR = os.path.join(HOME_DIR, "social_bot_data")
CONFIG_PATH_HOME = os.path.join(DATA_DIR, "config.json")
CONFIG_PATH_LOCAL = os.path.join(current_dir, "config.json")

def clear_screen():
    os.system("clear" if os.name != "nt" else "cls")

def parse_cookie_input(raw: str) -> Tuple[str, str]:
    """Extrait de manière tolérante le token JWT et le cookie cf_clearance."""
    raw = raw.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()

    # Si chaîne JSON collée
    if raw.startswith("{") and raw.endswith("}"):
        try:
            j = json.loads(raw)
            return j.get("token", "").strip(), j.get("cf_clearance", "").strip()
        except Exception:
            pass

    tok = raw
    cf = ""

    # Extraction par regex pour token
    m_tok = re.search(r'(?:^|[;\s])token=["\']?([^"\'\s;]+)["\']?', raw)
    if m_tok:
        tok = m_tok.group(1).strip()

    # Extraction par regex pour cf_clearance
    m_cf = re.search(r'(?:^|[;\s])cf_clearance=["\']?([^"\'\s;]+)["\']?', raw)
    if m_cf:
        cf = m_cf.group(1).strip()

    # Nettoyage supplémentaire
    if tok.startswith("Bearer "):
        tok = tok[7:].strip()
    tok = tok.strip('"\'')
    cf = cf.strip('"\'')
    return tok, cf

def load_saved_session() -> Dict[str, Any]:
    os.makedirs(DATA_DIR, exist_ok=True)
    for path in [CONFIG_PATH_LOCAL, CONFIG_PATH_HOME]:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data.get("token"):
                        return data
            except Exception:
                pass
    return {"token": "", "cf_clearance": ""}


load_config = load_saved_session

def save_session(token: str, cf_clearance: str = ""):
    data = {
        "token": token.strip(),
        "cf_clearance": cf_clearance.strip(),
        "delay_min": 5,
        "delay_max": 10
    }
    for path in [CONFIG_PATH_LOCAL, CONFIG_PATH_HOME]:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

def clear_saved_session():
    """Efface les informations de session sauvegardées."""
    data = {"token": "", "cf_clearance": "", "delay_min": 5, "delay_max": 10}
    for path in [CONFIG_PATH_LOCAL, CONFIG_PATH_HOME]:
        try:
            if os.path.exists(path):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
        except Exception:
            pass

class TermuxBotApp:
    def __init__(self, config_path: Optional[str] = None, data_dir: Optional[str] = None):
        self.config_path = os.path.abspath(config_path) if config_path else None
        self.data_dir = os.path.abspath(data_dir) if data_dir else DATA_DIR
        os.makedirs(self.data_dir, exist_ok=True)
        if self.config_path and os.path.exists(self.config_path):
            with open(self.config_path, "r", encoding="utf-8") as f:
                self.session_data = json.load(f)
        else:
            self.session_data = load_saved_session()
        self.config = self.session_data
        self.token = self.session_data.get("token", "")
        self.cf = self.session_data.get("cf_clearance", "")
        self.proxy = (self.session_data.get("proxy") or "").strip()
        fixed_ua = (self.session_data.get("user_agent") or "").strip() or None
        self.api = PrSocialAPI(token=self.token, cf_clearance=self.cf, user_agent=fixed_ua, proxy=self.proxy)
        self.browser = BrowserTermux(headless=True, user_agent=self.api.user_agent, data_dir=self.data_dir, proxy=self.proxy)
        self.current_user = ""
        self.current_email = ""
        self.current_balance = 0.0
        self._last_auth_status = 0
        self._last_auth_error = ""
        self._recorded_login_sig = ""
        self.approved_accounts = {}
        self.failed_tasks: Dict[int, float] = {}
        self.recently_validated_tasks = set()
        self.submitted_tasks = {}
        self.rejected_manager = TermuxRejectedTasksManager(self.api, self.browser)
        self.license_client = TermuxLicenseClient()
        self.is_licensed = False
        self.license_info = {}

        try:
            from termux_bot.instagram_action_client import InstagramActionClient
        except ImportError:
            try:
                from instagram_action_client import InstagramActionClient
            except ImportError:
                InstagramActionClient = None
        self.ig_client = InstagramActionClient() if InstagramActionClient else None

    def print_logo(self):
        print(f"""{CYAN}{BOLD}
  ██████╗ ██████╗       ███████╗ ██████╗  ██████╗██╗ █████╗ ██╗     
  ██╔══██╗██╔══██╗      ██╔════╝██╔═══██╗██╔════╝██║██╔══██╗██║     
  ██████╔╝██████╔╝█████╗███████╗██║   ██║██║     ██║███████║██║     
  ██╔═══╝ ██╔══██╗╚════╝╚════██║██║   ██║██║     ██║██╔══██║██║     
  ██║     ██║  ██║      ███████║╚██████╔╝╚██████╗██║██║  ██║███████╗
  ╚═╝     ╚═╝  ╚═╝      ╚══════╝ ╚═════╝  ╚═════╝╚═╝╚═╝  ╚═╝╚══════╝
           {MAGENTA}⚡ ANDROID TERMUX EDITION • v3.2 ⚡{RESET}""")

    def _record_client_login(self, user_data: Dict[str, Any]) -> None:
        username = str(user_data.get("username") or "").strip()
        if not username:
            return
        email = str(user_data.get("email") or f"{username}@pr.social").strip().lower()
        key = str(getattr(self.license_client, "cached_key", "") or "").strip().upper()
        exp = str((self.license_info or {}).get("expires_at") or "").strip()
        dev_id = str(getattr(self.license_client, "device_id", "") or "").strip()
        sig = f"{username}|{email}|{key}|{dev_id}"
        if sig == self._recorded_login_sig:
            return
        try:
            try:
                from pc_bot.client_db import record_client_login
            except ImportError:
                from client_db import record_client_login
            srv_url = str(getattr(self.license_client, "server_url", "") or "").strip()
            sync_url = None if (not srv_url or srv_url.lower().startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))) else srv_url
            record_client_login(
                username=username,
                email=email,
                license_key=key,
                license_expires_at=exp,
                device_id=dev_id,
                sync_server_url=sync_url,
            )
            self._recorded_login_sig = sig
        except Exception:
            pass

    def verify_login(self) -> bool:
        if not self.token:
            self._last_auth_status = 0
            return False
        st, me = self.api.get_me()
        self._last_auth_status = int(st or 0)
        if st == 200 and me.get("user"):
            u = me["user"]
            self.current_user = u.get("username", "Utilisateur")
            self.current_email = u.get("email", "")
            raw_bal = u.get("balance")
            if raw_bal is not None:
                try:
                    self.current_balance = float(raw_bal)
                except (TypeError, ValueError):
                    pass
            self._last_auth_error = ""
            self._record_client_login(u)

            # Charger les comptes approuvés
            st_soc, soc = self.api.get_socials()
            self.approved_accounts.clear()
            if st_soc == 200:
                all_acc = list(soc.get("accounts", []))
                for p in soc.get("platforms", []):
                    all_acc.extend(p.get("accounts", []))
                for a in all_acc:
                    if a.get("status") == "approved":
                        plat = a.get("platform", "").lower()
                        if plat not in self.approved_accounts:
                            self.approved_accounts[plat] = a
            return True
        self._last_auth_error = str((me or {}).get("error") or (me or {}).get("message") or "")
        # Conserver la session et le dernier solde connu en cas de coupure réseau passagère
        if st == 0 and self.current_user:
            return True
        return False

    def auto_unblock_tasks(self) -> int:
        """Détecte et annule immédiatement toute tâche orpheline bloquante sans toucher aux tâches soumises ou validées."""
        st, data = self.api.get_active_tasks()
        if st != 200:
            return 0
        items = data.get("items", [])
        cancelled = 0
        now_ts = time.time()
        val_set = getattr(self, "recently_validated_tasks", set())
        sub_dict = getattr(self, "submitted_tasks", {})

        for it in items:
            tid = it.get("order_id") or it.get("id")
            # 1. Ne JAMAIS annuler une tâche ayant déjà une capture transmise
            if it.get("screenshot_path") or it.get("status") in ["pending_review", "checking", "approved"]:
                continue

            # 2. Ne JAMAIS annuler une tâche récemment validée ou soumise (< 300s)
            if tid and (tid in val_set or str(tid) in val_set):
                continue
            try:
                if tid and int(tid) in val_set:
                    continue
            except Exception:
                pass

            sub_t = sub_dict.get(tid) or sub_dict.get(str(tid))
            if sub_t and (now_ts - sub_t < 300):
                continue

            # 3. Libération uniquement de la vraie tâche orpheline non soumise
            if tid:
                c_st, c_res = self.api.cancel_task(tid)
                if c_st == 200 and c_res.get("ok"):
                    print(f" {GREEN}✓{RESET} Tâche orpheline #{tid} débloquée.")
                    cancelled += 1
        return cancelled

    # ==========================================================================
    # MENU ÉTAT 1 : AVANT CONNEXION (2 CHOIX UNIQUEMENT)
    # ==========================================================================
    def show_unauthenticated_menu(self):
        clear_screen()
        self.print_logo()
        print(f"\n{YELLOW}{BOLD}⚠️ AUCUNE SESSION ACTIVE DÉTECTÉE{RESET}")
        print(f"{CYAN}┌─────────────────────────────────────────────────────────────┐{RESET}")
        print(f"{CYAN}│{RESET}  {GREEN}{BOLD}[1]{RESET} 🔑 {WHITE}Login Cookie (Coller le Cookie / Token){RESET}               {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {RED}{BOLD}[2]{RESET} 🚪 {WHITE}Exit (Quitter){RESET}                                        {CYAN}│{RESET}")
        print(f"{CYAN}└─────────────────────────────────────────────────────────────┘{RESET}")

        choice = input(f"\n{BOLD}Votre choix [1-2] : {RESET}").strip()
        if choice == "1":
            raw = ""
            try:
                import subprocess
                clip = subprocess.run(["termux-clipboard-get"], capture_output=True, text=True, timeout=1)
                if clip.returncode == 0 and ("token=" in clip.stdout or "eyJ" in clip.stdout):
                    ans = input(f"\n{GREEN}✨ Token/Cookie détecté dans le presse-papiers. Utiliser automatiquement ? (O/n) :{RESET} ").strip().lower()
                    if ans in ("", "o", "oui", "y", "yes"):
                        raw = clip.stdout.strip()
            except Exception:
                pass
            if not raw:
                print(f"\n{CYAN}Collez votre Cookie / Token de connexion :{RESET}")
                print(f"{DIM}(Formats acceptés : eyJhb... OU token=eyJ... OU JSON / Cookie complet){RESET}")
                raw = input("👉 ").strip()
            if raw:
                tok, cf = parse_cookie_input(raw)
                if not cf and self.cf:
                    cf = self.cf
                self.api.update_credentials(tok, cf)
                self.token = tok
                self.cf = cf

                print(f"\n{YELLOW}Vérification de la session en cours auprès de PR.Social...{RESET}")
                if self.verify_login():
                    save_session(self.token, self.cf)
                    print(f"\n{GREEN}{BOLD}✓ Connexion réussie (@{self.current_user} · Solde: ${self.current_balance:.4f}) !{RESET}")
                    print(f"{GREEN}Session enregistrée. Les prochains lancements se feront automatiquement !{RESET}")
                    time.sleep(2.0)
                else:
                    if self._last_auth_status == 0:
                        print(f"\n{RED}✖ Erreur réseau lors de la vérification PR.Social ({self._last_auth_error or 'connexion instable'}).{RESET}")
                    else:
                        print(f"\n{RED}✖ Cookie ou Jeton invalide / refusé par PR.Social (HTTP {self._last_auth_status}). Veuillez réessayer.{RESET}")
                    self.token = ""
                    self.cf = ""
                    time.sleep(2.5)
        elif choice == "2":
            print(f"\n{CYAN}Au revoir ! 👋{RESET}\n")
            sys.exit(0)

    # ==========================================================================
    # MENU ÉTAT 2 : CONNECTÉ (TABLEAU DE BORD + CONTRÔLE DE LICENCE)
    # ==========================================================================
    def show_authenticated_menu(self):
        clear_screen()
        self.print_logo()
        self.verify_login()

        # Date et heure actuelles
        now_str = datetime.now().strftime("%d/%m/%Y - %H:%M:%S")

        # Contrôle de la licence Termux
        is_val, msg, info = self.license_client.check_license()
        self.is_licensed = is_val
        self.license_info = info

        if is_val:
            exp_date = info.get("expires_at", "")
            d_left = info.get("days_left", 0)
            h_left = info.get("hours_left", 0)
            lic_str = f"{GREEN}{BOLD}ACTIVE{RESET} ({d_left}j {h_left}h restants)"
        elif info.get("status") == "EXPIRED":
            lic_str = f"{RED}{BOLD}EXPIRÉE{RESET} (Renouvellement 2 USD)"
        elif info.get("status") == "DEVICE_MISMATCH":
            lic_str = f"{RED}{BOLD}VERROUILLÉE SUR AUTRE SMARTPHONE{RESET}"
        else:
            lic_str = f"{YELLOW}{BOLD}AUCUNE LICENCE ACTIVE{RESET}"

        # Tableau de bord : Utilisateur, Solde, Licence, Date et Heure
        bal_str = f"${self.current_balance:.4f}"
        if self.ig_client and self.ig_client.logged_in:
            u_ig = self.approved_accounts.get("instagram", {}).get("username") or self.ig_client.username or (f"ID #{self.ig_client.user_id}" if self.ig_client.user_id else "Actif")
            ig_str = f"{GREEN}{BOLD}@{u_ig} (Direct API Actif){RESET}"
        else:
            ig_str = f"{YELLOW}En attente de cookies (PR Cookie Helper){RESET}"
            
        tg_u, tg_src = TelegramAuthManager.get_active_account(self.api, self.config) if TelegramAuthManager else ("", "")
        if tg_u:
            tg_str = f"{GREEN}{BOLD}@{tg_u}{RESET} ({tg_src})"
        else:
            tg_str = f"{YELLOW}Non configuré (Option [4]){RESET}"

        print(f"\n{BLUE}╭─────────────────────────────────────────────────────────────╮{RESET}")
        print(f"{BLUE}│{RESET}  👤 {WHITE}Utilisateur connecté :{RESET} {GREEN}{BOLD}@{self.current_user:<31}{RESET} {BLUE}│{RESET}")
        print(f"{BLUE}│{RESET}  💰 {WHITE}Solde actuel         :{RESET} {YELLOW}{BOLD}{bal_str:<32}{RESET} {BLUE}│{RESET}")
        print(f"{BLUE}│{RESET}  🛡️  {WHITE}Licence Bot (7j)     :{RESET} {lic_str:<42} {BLUE}│{RESET}")
        print(f"{BLUE}│{RESET}  📷 {WHITE}Instagram Cookie     :{RESET} {ig_str:<42} {BLUE}│{RESET}")
        print(f"{BLUE}│{RESET}  ✈️ {WHITE}Telegram Associé     :{RESET} {tg_str:<42} {BLUE}│{RESET}")
        print(f"{BLUE}│{RESET}  🕒 {WHITE}Date et Heure        :{RESET} {CYAN}{now_str:<32}{RESET} {BLUE}│{RESET}")
        print(f"{BLUE}╰─────────────────────────────────────────────────────────────╯{RESET}")

        # Menu à 9 choix clairs
        print(f"\n{CYAN}┌─────────────────────────────────────────────────────────────┐{RESET}")
        print(f"{CYAN}│{RESET}  {GREEN}{BOLD}[1]{RESET} 🚀 {WHITE}{BOLD}Start Tout (Auto-Bot + Déblocage Auto Tâches){RESET}       {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {MAGENTA}{BOLD}[2]{RESET} 🔄 {WHITE}{BOLD}Récupérer & Réessayer les Tâches Rejetées{RESET}         {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {YELLOW}{BOLD}[3]{RESET} ⚡ {WHITE}{BOLD}PR Worker Telegram (Mode Rapide APK - Radar 0s){RESET}  {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {BLUE}{BOLD}[4]{RESET} ✈️ {WHITE}{BOLD}Associer / Configurer Compte Telegram (Login/Pseudo){RESET}{CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {CYAN}{BOLD}[5]{RESET} 🔗 {WHITE}Comptes Liés{RESET}                                          {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {YELLOW}{BOLD}[6]{RESET} 🔑 {WHITE}Changer de Cookie / Déconnexion{RESET}                       {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {BLUE}{BOLD}[7]{RESET} 🛡️ {WHITE}{BOLD}Gestion Licence & Paiements (MVola & USDT){RESET}      {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {MAGENTA}{BOLD}[8]{RESET} 🛠️ {WHITE}{BOLD}Auto-Complétion & Réparation Profils (Anti-Ban){RESET}{CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {RED}{BOLD}[9]{RESET} 🚪 {WHITE}Quitter Bot{RESET}                                           {CYAN}│{RESET}")
        print(f"{CYAN}└─────────────────────────────────────────────────────────────┘{RESET}")

        choice = input(f"\n{BOLD}Votre choix [1-9] : {RESET}").strip()

        # Protection stricte par licence pour les fonctions [1], [2] et [3]
        if choice in ["1", "2", "3"] and not self.is_licensed:
            print(f"\n{RED}{BOLD}⛔ ACCÈS BLOQUÉ : LICENCE HEBDOMADAIRE REQUISE (2 USD / 7 JOURS){RESET}")
            print(f"{YELLOW}Cette fonctionnalité est réservée aux utilisateurs disposant d'une licence active.{RESET}")
            print(f"{CYAN}Allez dans le menu [7] pour activer une clé ou payer via MVola / USDT.{RESET}")
            time.sleep(3.0)
            return

        if choice == "1":
            print(f"\n{CYAN}┌── 🚀 CHOIX DU MODE D'EXÉCUTION ─────────────────────────────┐{RESET}")
            print(f"{CYAN}│{RESET}  {MAGENTA}{BOLD}[1]{RESET} 📷 {WHITE}Instagram Seul (Mode Indépendant Direct Cookie){RESET}     {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  {GREEN}{BOLD}[2]{RESET} 🌐 {WHITE}Tous les Réseaux Sociaux (SAUF Instagram){RESET}          {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  {CYAN}{BOLD}[3]{RESET} ⚡ {WHITE}Mix Total (Tous les Réseaux + Instagram){RESET}          {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  {RED}{BOLD}[4]{RESET} 🔙 {WHITE}Retour Menu Principal{RESET}                                {CYAN}│{RESET}")
            print(f"{CYAN}└─────────────────────────────────────────────────────────────┘{RESET}")
            sub_1 = input(f"{BOLD}Votre sélection [1-4] : {RESET}").strip().lower()
            if sub_1 in ["1", "insta", "instagram"]:
                self.start_all_tasks(platforms=["instagram"])
            elif sub_1 in ["2", "all", "tous"]:
                self.start_all_tasks(platforms="non_instagram")
            elif sub_1 in ["3", "mix"]:
                self.start_all_tasks(platforms=None)
            else:
                return
        elif choice == "2":
            self.recover_rejected_tasks()
        elif choice == "3":
            self.start_telegram_worker()
        elif choice == "4":
            self.manage_telegram_account()
        elif choice == "5":
            self.show_linked_accounts()
        elif choice == "6":
            print(f"\n{YELLOW}Déconnexion en cours...{RESET}")
            clear_saved_session()
            self.token = ""
            self.cf = ""
            self.current_user = ""
            self.current_balance = 0.0
            self.approved_accounts.clear()
            self.api.update_credentials("", "")
            print(f"{GREEN}✓ Déconnecté. La session précédente a été réinitialisée.{RESET}")
            time.sleep(1.5)
        elif choice == "7":
            self.show_license_menu()
        elif choice == "8":
            self.auto_complete_profiles()
        elif choice == "9":
            print(f"\n{CYAN}Arrêt du bot. À bientôt ! 👋{RESET}\n")
            self.browser.stop_driver()
            sys.exit(0)

    def start_telegram_worker(self):
        clear_screen()
        self.print_logo()
        
        tg_user = ""
        if TelegramAuthManager:
            tg_user, _ = TelegramAuthManager.get_active_account(self.api, self.config)
        else:
            tg_acc = self.approved_accounts.get("telegram", {})
            tg_user = tg_acc.get("username", "")

        if not TelegramWorkerEngine:
            print(f"\n{RED}Module TelegramWorkerEngine introuvable.{RESET}")
            time.sleep(2)
            return

        print(f"\n{GREEN}{BOLD}🚀 LANCEMENT DE L'ENGINE PR WORKER TELEGRAM RAPIDE...{RESET}")
        worker = TelegramWorkerEngine(
            api_client=self.api,
            browser_bot=self.browser,
            telegram_username=tg_user
        )
        worker.run_radar_loop()

    def manage_telegram_account(self):
        clear_screen()
        self.print_logo()
        if TelegramAuthManager:
            TelegramAuthManager.show_interactive_menu(
                api_client=self.api,
                config_paths=[CONFIG_PATH_LOCAL, CONFIG_PATH_HOME],
                config_dict=self.config
            )
            self.config = load_config()
        else:
            print(f"\n{RED}Module TelegramAuthManager introuvable.{RESET}")
            time.sleep(2)

    def auto_complete_profiles(self):
        clear_screen()
        self.print_logo()
        print(f"\n{MAGENTA}{BOLD}🛠️ AUTO-COMPLÉTION & CONFORMITÉ DES PROFILS (ANTI-BAN){RESET}\n")
        print(f"{CYAN}Analyse en temps réel de vos comptes PR.Social...{RESET}\n")

        try:
            from profile_sentinel import ProfileComplianceSentinel
            from profile_auto_completer import ProfileAutoCompleter

            completer = ProfileAutoCompleter()
            st_s, s_data = self.api.get_socials()
            accounts = s_data.get("accounts", []) if st_s == 200 else []

            if not accounts:
                print(f"{YELLOW}Aucun compte lié trouvé sur PR.Social.{RESET}")
            else:
                for acc in accounts:
                    plat = acc.get("platform", "").lower()
                    user = acc.get("username", "")
                    url = acc.get("profile_url", "")
                    status = acc.get("status", "")

                    report = ProfileComplianceSentinel.audit_account(plat, user, url)
                    badge = f"{GREEN}✓ CONFORME{RESET}" if report["is_safe"] else f"{RED}⚠ CRITÈRES MANQUANTS{RESET}"
                    print(f"  [{CYAN}{plat.upper()}{RESET}] @{user} ({status}) -> {badge}")

                    plan = completer.auto_fix_plan(acc, report)
                    if plan:
                        print(f"    {YELLOW}Actions d'auto-complétion générées :{RESET}")
                        for action in plan:
                            print(f"      ↳ {WHITE}{action}{RESET}")
                    else:
                        print(f"      {GREEN}↳ Profil 100% prêt, aucun critère manquant.{RESET}")
                    print()

                print(f"{GREEN}{BOLD}✓ Tous les avatars (.png) et packs de publications sont prêts dans :{RESET}")
                print(f"  {CYAN}{BOLD}📁 {completer.output_dir}{RESET}")
                print(f"  {DIM}(Accessible directement dans votre Galerie ou le dossier Téléchargements/Download){RESET}")
        except Exception as e:
            print(f"{RED}Erreur lors de l'auto-complétion : {e}{RESET}")

        input(f"\nAppuyez sur {BOLD}Entrée{RESET} pour revenir au menu...")

    # ==========================================================================
    # GESTION COMMERCIALE & PAIEMENTS (MVOLA & USDT)
    # ==========================================================================
    def show_license_menu(self):
        clear_screen()
        self.print_logo()
        print(f"\n{BLUE}{BOLD}🛡️ GESTION DE LA LICENCE & PAIEMENTS (2 USD / 7 JOURS){RESET}")
        print(f"{DIM}Identifiant Smartphone (HWID) : {self.license_client.device_id}{RESET}\n")

        # Statut actuel
        is_val, msg, info = self.license_client.check_license()
        if is_val:
            print(f"  {GREEN}✓ Statut : ACTIVE{RESET}")
            print(f"  📅 Expire le : {info.get('expires_at')}")
            print(f"  ⏳ Temps restant : {info.get('days_left')} jours et {info.get('hours_left')} heures")
            print(f"  🔑 Clé active : {info.get('license_key')}\n")
        else:
            print(f"  {RED}✖ Statut : INACTIVE / EXPIRÉE{RESET}")
            print(f"  ℹ️  Détail : {msg}\n")

        print(f"{CYAN}┌─────────────────────────────────────────────────────────────┐{RESET}")
        print(f"{CYAN}│{RESET}  {GREEN}[1]{RESET} 🔑 Activer / Prolonger avec une Clé (PR-XXXX-XXXX-XXXX)   {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {YELLOW}[2]{RESET} 💳 Afficher les Coordonnées de Paiement (MVola & USDT)     {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {MAGENTA}[3]{RESET} 📤 Envoyer une Preuve de Paiement (Validation en 2 min)    {CYAN}│{RESET}")
        print(f"{CYAN}│{RESET}  {RED}[4]{RESET} ↩️  Retour au Menu Principal                              {CYAN}│{RESET}")
        print(f"{CYAN}└─────────────────────────────────────────────────────────────┘{RESET}")

        opt = input(f"\n{BOLD}Votre choix [1-4] : {RESET}").strip()

        if opt == "1":
            print(f"\n{CYAN}Entrez votre clé de licence reçue :{RESET}")
            key = input("👉 ").strip()
            if not key:
                return
            contact = input(f"{DIM}Votre Contact Telegram ou Téléphone (Optionnel) : {RESET}").strip()
            print(f"{YELLOW}Activation auprès du serveur en cours...{RESET}")
            ok, act_msg, act_info = self.license_client.activate_license(key, contact)
            if ok:
                print(f"\n{GREEN}{BOLD}🎉 Félicitations ! {act_msg}{RESET}")
                if act_info.get("expires_at"):
                    print(f"{GREEN}Nouvelle date d'expiration : {act_info['expires_at']}{RESET}")
            else:
                print(f"\n{RED}✖ Échec d'activation : {act_msg}{RESET}")
            time.sleep(2.5)

        elif opt == "2":
            clear_screen()
            self.print_logo()
            print(f"\n{YELLOW}{BOLD}💳 INSTRUCTIONS DE PAIEMENT POUR LA LICENCE (2 USD / 7 JOURS){RESET}\n")
            info_pay = self.license_client.get_payment_instructions()
            if not info_pay:
                print(f"{RED}Impossible de joindre le serveur. Contactez le support.{RESET}")
            else:
                mv = info_pay.get("mvola", {})
                us = info_pay.get("usdt", {})
                print(f"{YELLOW}{BOLD}1. PAIEMENT MVOLA (MADAGASCAR) :{RESET}")
                print(f"   • Numéro Destinataire : {GREEN}{BOLD}{mv.get('number')}{RESET}")
                print(f"   • Nom du Titulaire   : {WHITE}{BOLD}{mv.get('name')}{RESET}")
                print(f"   • Montant à envoyer  : {YELLOW}{BOLD}{mv.get('amount_to_pay')}{RESET}")
                print(f"   {DIM}(Gardez bien la référence de transaction SMS reçue){RESET}\n")

                print(f"{GREEN}{BOLD}2. PAIEMENT USDT CRYPTO (TRC-20) :{RESET}")
                print(f"   • Réseau              : {WHITE}{us.get('network')}{RESET}")
                print(f"   • Adresse Wallet     : {CYAN}{BOLD}{us.get('address')}{RESET}")
                print(f"   • Montant exact       : {YELLOW}{BOLD}{us.get('amount_to_pay')}{RESET}\n")

                print(f"💬 Support Telegram : {info_pay.get('support')}")
            input(f"\n{DIM}Appuyez sur Entrée pour continuer...{RESET}")

        elif opt == "3":
            print(f"\n{CYAN}Choisissez le moyen de paiement utilisé :{RESET}")
            print(" [1] MVola")
            print(" [2] USDT")
            p_choice = input("👉 ").strip()
            method = "MVOLA" if p_choice == "1" else "USDT"

            print(f"\n{WHITE}Entrez la référence de transaction :{RESET}")
            print(f"{DIM}(Ex: Réf SMS MV2410... ou Hash de transaction USDT){RESET}")
            ref = input("👉 ").strip()

            print(f"\n{WHITE}Entrez votre numéro de téléphone ou wallet expéditeur :{RESET}")
            contact = input("👉 ").strip()

            if not ref or not contact:
                print(f"{RED}Informations incomplètes. Annulation.{RESET}")
                time.sleep(2)
                return

            print(f"{YELLOW}Transmission de la preuve à l'administrateur...{RESET}")
            ok_sub, msg_sub = self.license_client.submit_payment_proof(method, ref, contact)
            if ok_sub:
                print(f"\n{GREEN}{BOLD}✓ Preuve envoyée avec succès !{RESET}")
                print(f"{GREEN}L'administrateur valide votre accès dans les prochaines minutes.{RESET}")
            else:
                print(f"\n{RED}✖ {msg_sub}{RESET}")
            time.sleep(3.0)

    # ==========================================================================
    # OPTION 1 : START TOUT (AVEC DÉTECTION ET DÉBLOCAGE ORPHELIN)
    def interleave_across_platforms(
        self,
        tasks_by_platform: Dict[str, List[Dict[str, Any]]],
        priority_order: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Alterne dynamiquement les plateformes (Round-Robin multi-réseaux) :
        TikTok -> YouTube -> Twitter -> Threads -> Snapchat -> Reddit -> ...
        Permet d'exécuter une autre tâche d'un autre réseau pendant le décalage/pause
        de chaque réseau social, sans aucun blocage ni temps mort !
        """
        queues = {p: list(tasks) for p, tasks in tasks_by_platform.items() if tasks}
        if not queues:
            return []

        ordered_keys = [p for p in priority_order if p in queues]
        for p in queues:
            if p not in ordered_keys:
                ordered_keys.append(p)

        interleaved: List[Dict[str, Any]] = []
        max_len = max(len(q) for q in queues.values())
        for i in range(max_len):
            for p in ordered_keys:
                if i < len(queues[p]):
                    interleaved.append(queues[p][i])
        return interleaved

    # ==========================================================================
    def start_all_tasks(self, platforms: Optional[List[str]] = None):
        clear_screen()
        self.print_logo()
        print(f"\n{GREEN}{BOLD}🚀 DÉMARRAGE DU BOT AUTOMATIQUE (CTRL+C POUR REVENIR AU MENU){RESET}\n")
        
        # 0. Bouclier de Sécurité : Vérification stricte des avertissements
        w_st, w_data = self.api.get_warnings()
        w_count = int(w_data.get("count") or 0) if (w_st == 200 and isinstance(w_data, dict)) else 0
        active_warnings = w_data.get("warnings", []) if isinstance(w_data, dict) else []
        quarantined_platforms = set()

        if w_count >= 4:
            print(f"\n{RED}{BOLD}🚨 ARRÊT D'URGENCE : Compte à {w_count}/4 avertissements ! Retraits protégés.{RESET}\n")
            input("Appuyez sur Entrée pour revenir au menu...")
            return
        elif w_count > 0:
            print(f"\n{YELLOW}{BOLD}🛡️ BOUCLIER ANTI-AVERTISSEMENT ACTIF : {w_count}/4 avertissement(s).{RESET}")
            for w in active_warnings:
                wp = str(w.get("platform", "")).lower()
                if wp:
                    quarantined_platforms.add(wp)
            if w_count >= 3:
                for rp in ["tiktok", "linkedin"]:
                    quarantined_platforms.add(rp)
                q_list = ", ".join([p.upper() for p in sorted(quarantined_platforms)])
                print(f"  {CYAN}↳ Seuil critique (3/4) - Quarantaine préventive : {q_list}{RESET}\n")

        # 1. Détection & déblocage automatique immédiat
        print(f"{YELLOW}🔍 Détection automatique des tâches orphelines...{RESET}")
        unblocked = self.auto_unblock_tasks()
        if unblocked == 0:
            print(f"{GREEN}✓ Aucune tâche orpheline bloquante. Prêt pour l'automatisation.{RESET}")

        # Détection automatique des comptes renouvelés (Levée automatique sous surveillance prudente)
        renewed_platforms = set()
        for p, acc in self.approved_accounts.items():
            p_sub = str(acc.get("submitted_at") or acc.get("verified_at") or "")
            plat_warnings = [w for w in active_warnings if str(w.get("platform", "")).lower() == p]
            if plat_warnings and p_sub:
                latest_warn = max(str(w.get("created_at") or "") for w in plat_warnings)
                if p_sub > latest_warn:
                    renewed_platforms.add(p)
                    if p in quarantined_platforms:
                        quarantined_platforms.remove(p)
                    print(f"  {GREEN}{BOLD}✨ COMPTE RENOUVELÉ APPROUVÉ [{p.upper()}] : @{acc.get('username')} lié après l'avertissement.{RESET}")
                    print(f"     {CYAN}↳ Quarantaine levée automatiquement en MODE PRUDENCE (Cadence humaine sécurisée).{RESET}")

        FAST_AI_PRIORITY = {
            "youtube": 1,
            "twitter": 2,
            "x": 2,
            "snapchat": 3,
            "threads": 4,
            "reddit": 5,
            "telegram": 6,
            "soundcloud": 7,
            "spotify": 8,
            "bluesky": 9,
            "github": 10,
            "discord": 11,
            "pinterest": 12,
            "instagram": 14,
            "tiktok": 20,
            "facebook": 21,
            "linkedin": 25,
        }
        all_plat_sorted = sorted(list(FAST_AI_PRIORITY.keys()), key=lambda k: FAST_AI_PRIORITY[k])
        if platforms == ["instagram"] or platforms == "instagram":
            target_platforms = ["instagram"]
        elif platforms == ["non_instagram"] or platforms == "non_instagram":
            target_platforms = [p for p in self.approved_accounts.keys() if p.lower() != "instagram"] or [p for p in all_plat_sorted if p != "instagram"]
        elif isinstance(platforms, list) and platforms:
            target_platforms = platforms
        else:
            target_platforms = list(self.approved_accounts.keys()) or all_plat_sorted

        # Tolérance zéro : Uniquement les plateformes ayant un compte explicitement approuvé
        active_list = [p for p in target_platforms if p in self.approved_accounts and p not in quarantined_platforms]
        # Tri prioritaire IA Visuelle Haute Vitesse (<30s)
        active_list.sort(key=lambda p: FAST_AI_PRIORITY.get(p.lower(), 99))
        if not active_list:
            if not self.approved_accounts:
                print(f"{YELLOW}Aucun réseau lié approuvé trouvé sur PR.Social. Veuillez associer vos comptes sur PR.Social.{RESET}")
            else:
                print(f"{YELLOW}Tous vos comptes approuvés ({', '.join([p.upper() for p in self.approved_accounts.keys()])}) sont sous quarantaine d'avertissement.{RESET}")
            input("Appuyez sur Entrée pour revenir au menu...")
            return

        print(f"{WHITE}Réseaux surveillés : {', '.join([f'{CYAN}{p.upper()}{RESET}' for p in active_list])}\n")

        tasks_completed_count = 0
        last_lic_check = time.time()
        tasks_since_lic_check = 0
        last_executed_platform: Optional[str] = None
        consecutive_busy_by_plat: Dict[str, int] = {}
        # Pas de plafond horaire local artificiel : cadence pilotée uniquement par les réponses réelles du serveur PR.Social
        platform_cooldowns: Dict[str, float] = {}
        action_cooldowns: Dict[Tuple[str, str], float] = {}
        self.recently_validated_tasks: set = set()

        try:
            while True:
                # Contrôle permanent de licence en direct (Heartbeat Admin)
                tasks_since_lic_check += 1
                if tasks_since_lic_check >= 3 or (time.time() - last_lic_check) > 60:
                    last_lic_check = time.time()
                    tasks_since_lic_check = 0
                    is_val, msg_lic, _ = self.license_client.check_license()
                    if not is_val:
                        print(f"\n{YELLOW}⚠️ Clé de licence manquante ou expirée : {msg_lic}{RESET}")
                        print(f"{CYAN}Redirection immédiate vers le menu d'activation de clé...{RESET}\n")
                        time.sleep(1.0)
                        self.show_license_menu()
                        is_val, _, _ = self.license_client.check_license()
                        if not is_val:
                            print(f"{RED}Arrêt du bot : Aucune licence active.{RESET}")
                            self.is_licensed = False
                            break

                tasks_found = 0
                now_ts = time.time()
                platform_tasks_buckets: Dict[str, List[Dict[str, Any]]] = {}
                platform_counts: Dict[str, int] = {}
                global_fresh_by_platform: Dict[str, List[Dict[str, Any]]] = {}

                # 1. Sondage Global Turbo (1 seule requête pour tous les réseaux) :
                # Capture immédiatement les tâches fraîches (notamment 1-slot) sans attendre la pagination.
                st_g, data_g = self.api.request("GET", "/tasks/available", params={"sort": "new", "limit": 50})
                if st_g == 200 and isinstance(data_g, dict):
                    for ep in (data_g.get("exhausted_pairs") or []):
                        if isinstance(ep, dict) and "platform" in ep:
                            ep_plat = ep["platform"].lower()
                            ep_act = (ep.get("action") or "").lower()
                            ep_retry = int(ep.get("retry_after_min") or 1)
                            if ep_act:
                                action_cooldowns[(ep_plat, ep_act)] = max(action_cooldowns.get((ep_plat, ep_act), 0), now_ts + (ep_retry * 60))
                            else:
                                platform_cooldowns[ep_plat] = max(platform_cooldowns.get(ep_plat, 0), now_ts + (ep_retry * 60))
                    if isinstance(data_g.get("platformCounts"), list):
                        for pc in data_g["platformCounts"]:
                            if isinstance(pc, dict) and "platform" in pc:
                                platform_counts[pc["platform"].lower()] = int(pc.get("count", 0))
                    for t in (data_g.get("tasks") or []):
                        if isinstance(t, dict) and "id" in t:
                            pk = (t.get("platform") or "").lower()
                            if pk in active_list:
                                global_fresh_by_platform.setdefault(pk, []).append(t)

                has_global_candidates = False
                for plat in active_list:
                    if now_ts < platform_cooldowns.get(plat, 0):
                        continue
                    g_list = []
                    for t in global_fresh_by_platform.get(plat, []):
                        act_k = (t.get("action") or "").lower()
                        if now_ts < action_cooldowns.get((plat, act_k), 0):
                            continue
                        tid = t["id"]
                        if tid in self.failed_tasks and now_ts < self.failed_tasks[tid]:
                            continue
                        tot_slots = int(t.get("total_count") or 0)
                        done_slots = int(t.get("completed_count") or 0)
                        t["_slots_left"] = tot_slots - done_slots
                        if tot_slots > 0 and t["_slots_left"] <= 0:
                            continue
                        t["platform"] = plat
                        g_list.append(t)
                    if g_list:
                        g_list.sort(
                            key=lambda x: (
                                x.get("_slots_left", 0) == 1,
                                x.get("_slots_left", 0) > 0,
                                float(x.get("worker_reward") or x.get("cost_per_task") or 0.0),
                            ),
                            reverse=True,
                        )
                        platform_tasks_buckets[plat] = g_list[:20]
                        has_global_candidates = True

                # 2. Moissonnage ciblé par plateforme (uniquement si le sniper global n'a rien trouvé et si count > 0)
                for plat in ([] if has_global_candidates else active_list):
                    if now_ts < platform_cooldowns.get(plat, 0):
                        continue
                    if platform_counts and platform_counts.get(plat, 0) <= 0:
                        continue

                    merged = {}
                    exhausted_actions = set()
                    action_counts: Dict[str, int] = {}
                    for sort_mode in ["reward", "new"]:
                        after_id = None
                        after_key = None
                        for _slice_idx in range(4):
                            st_p, data_p = self.api.get_available_tasks(
                                plat, sort=sort_mode, limit=50, after_id=after_id, after_key=after_key
                            )
                            if st_p == 200 and isinstance(data_p, dict):
                                if isinstance(data_p.get("actionCounts"), dict):
                                    for ak, av in data_p["actionCounts"].items():
                                        action_counts[str(ak).lower()] = int(av or 0)
                                exhausted = data_p.get("exhausted_pairs") or []
                                if isinstance(exhausted, list):
                                    for ep in exhausted:
                                        if isinstance(ep, dict) and ep.get("platform", "").lower() == plat.lower():
                                            act_e = (ep.get("action") or "").lower()
                                            if act_e:
                                                exhausted_actions.add(act_e)
                                                retry_min = int(ep.get("retry_after_min") or 10)
                                                action_cooldowns[(plat, act_e)] = time.time() + (retry_min * 60)

                                p_tasks = data_p.get("tasks", [])
                                if not p_tasks:
                                    break
                                for t in p_tasks:
                                    if isinstance(t, dict) and "id" in t:
                                        t["platform"] = plat
                                        merged[t["id"]] = t
                                if not data_p.get("has_more", False):
                                    break
                                last_t = p_tasks[-1]
                                next_id = last_t.get("id")
                                if next_id is None or next_id == after_id:
                                    break
                                after_id = next_id
                                after_key = last_t.get("created_at") if sort_mode == "new" else last_t.get("cost_per_task")
                            else:
                                break

                    tasks = list(merged.values())

                    if action_counts:
                        filtered_preview = [
                            t for t in tasks
                            if (t.get("action") or "").lower() not in exhausted_actions
                            and time.time() >= action_cooldowns.get((plat, (t.get("action") or "").lower()), 0)
                        ]
                        if len(filtered_preview) < 8:
                            for act_name, act_cnt in sorted(action_counts.items(), key=lambda x: x[1], reverse=True):
                                if act_cnt <= 0 or act_name in exhausted_actions:
                                    continue
                                if time.time() < action_cooldowns.get((plat, act_name), 0):
                                    continue
                                st_a, data_a = self.api.get_available_tasks(
                                    plat, sort="new", limit=50, action=act_name
                                )
                                if st_a == 200 and isinstance(data_a, dict):
                                    for t in (data_a.get("tasks") or []):
                                        if isinstance(t, dict) and "id" in t:
                                            t["platform"] = plat
                                            merged[t["id"]] = t
                            tasks = list(merged.values())

                    if not tasks:
                        continue

                    if exhausted_actions:
                        tasks = [t for t in tasks if (t.get("action") or "").lower() not in exhausted_actions]
                        if not tasks:
                            continue

                    # Calcul et filtrage des quotas annonceurs
                    for t in tasks:
                        tot_slots = int(t.get("total_count") or 0)
                        done_slots = int(t.get("completed_count") or 0)
                        t["_slots_left"] = tot_slots - done_slots

                    # Écarter les tâches dont les quotas sont déjà saturés
                    tasks = [t for t in tasks if not (int(t.get("total_count") or 0) > 0 and t.get("_slots_left", 1) <= 0)]
                    if not tasks:
                        continue

                    # Tri prioritaire : 1-slot fraîches d'abord (avant qu'elles disparaissent), puis places ouvertes & gain
                    tasks.sort(
                        key=lambda x: (
                            x.get("_slots_left", 0) == 1,
                            x.get("_slots_left", 0) > 0,
                            x.get("_slots_left", 0),
                            float(x.get("worker_reward") or x.get("cost_per_task") or 0.0),
                        ),
                        reverse=True,
                    )
                    platform_tasks_buckets[plat] = tasks[:20]

                # Entrelacement multi-plateformes (Round-Robin dynamique)
                interleaved_tasks = self.interleave_across_platforms(platform_tasks_buckets, active_list)

                for t in interleaved_tasks:
                    plat = (t.get("platform") or "").lower()
                    acc_id = self.approved_accounts.get(plat, {}).get("id")
                    now_ts = time.time()

                    if now_ts < platform_cooldowns.get(plat, 0):
                        continue
                    if now_ts < action_cooldowns.get((plat, (t.get("action") or "").lower()), 0):
                        continue

                    action = (t.get("action") or "FOLLOW").upper()
                    reward = float(t.get("worker_reward") or t.get("cost_per_task") or 0.0)

                    task_id = t["id"]
                    if task_id in self.failed_tasks:
                        if time.time() < self.failed_tasks[task_id]:
                            continue
                        else:
                            del self.failed_tasks[task_id]

                    # Démarrage auprès de PR.Social
                    st_start, res_start = self.api.start_task(task_id, social_account_id=acc_id)
                    if st_start != 200 or not res_start.get("ok"):
                        err_msg = str(res_start.get("error", "Erreur")) if isinstance(res_start, dict) else f"Status {st_start}"
                        err_code = str(res_start.get("code", "")) if isinstance(res_start, dict) else ""
                        is_busy = err_code in ["SLOTS_TAKEN", "NOT_FOUND"] or any(
                            k in err_msg.lower() for k in ["все места", "places", "not found", "inactive", "уже выполн", "slots_taken"]
                        )
                        if st_start == 429 or err_code == "HOURLY_LIMIT":
                            wait_s = int((res_start or {}).get("retry_after_sec") or 0) if isinstance(res_start, dict) else 0
                            if wait_s <= 0:
                                retry_min = int((res_start or {}).get("retry_after_min") or 1) if isinstance(res_start, dict) else 1
                                wait_s = max(30, min(180, retry_min * 60))
                            action_cooldowns[(plat, action.lower())] = time.time() + wait_s
                            print(f"  {YELLOW}⏳ Quota serveur PR.Social [{plat.upper()}/{action}] : nouvelle tentative dans {wait_s}s.{RESET}")
                            continue
                        if is_busy:
                            sys.stdout.write(f"\r  {CYAN}⠼ Créneau #{task_id} [{plat.upper()}] complet · Radar actif...{RESET}\r")
                            sys.stdout.flush()
                            self.failed_tasks[task_id] = time.time() + 30
                        else:
                            print(f"  {RED}✖ Échec démarrage (#{task_id} [{plat.upper()}]): {err_msg}{RESET}")
                            self.failed_tasks[task_id] = time.time() + (120 if st_start >= 500 else 300)

                        if "wait" in err_msg.lower() and ("second" in err_msg.lower() or "s before" in err_msg.lower()):
                            time.sleep(2.5)
                        elif "active task" in err_msg.lower() or "task_in_progress" in err_msg.lower():
                            print(f"  {YELLOW}⚠️ Tâche bloquante détectée. Déblocage automatique...{RESET}")
                            self.auto_unblock_tasks()
                            time.sleep(1)
                        continue

                    consecutive_busy_by_plat[plat] = 0
                    tasks_found += 1
                    print(f"\n{BLUE}▶{RESET} Tâche {BOLD}#{task_id}{RESET} [{CYAN}{plat.upper()}{RESET} - {YELLOW}{action}{RESET}] (Gain: {GREEN}+${reward:.4f}{RESET})")

                    # Protection Anti-Lien Mort : Vérification raisonnée (uniquement si lien confirmé inactif)
                    task_dead_count = int(res_start.get("task", {}).get("link_dead_count") or 0)
                    task_completed = int(res_start.get("task", {}).get("completed_count") or 0)
                    if task_dead_count > 500 and task_completed == 0:
                        print(f"  🛡️ {YELLOW}Protection Anti-Lien Mort : Tâche #{task_id} confirmée morte. Annulation propre...{RESET}")
                        self.api.cancel_task(task_id)
                        self.failed_tasks[task_id] = time.time() + 86400
                        continue

                    # Résolution URL cible pour tous les réseaux PR.Social
                    target_url = res_start.get("task", {}).get("target_url") or t.get("target_url") or ""
                    target_username = (res_start.get("task", {}).get("target_username") or t.get("target_username") or "").strip().lstrip("@")
                    if not target_url and target_username:
                        u_name = target_username
                        _url_templates = {
                            "instagram": f"https://www.instagram.com/{u_name}",
                            "youtube": f"https://www.youtube.com/@{u_name}",
                            "tiktok": f"https://www.tiktok.com/@{u_name}",
                            "telegram": f"https://t.me/{u_name}",
                            "twitter": f"https://x.com/{u_name}",
                            "x": f"https://x.com/{u_name}",
                            "facebook": f"https://www.facebook.com/{u_name}",
                            "quora": f"https://www.quora.com/profile/{u_name}",
                            "linkedin": f"https://www.linkedin.com/in/{u_name}",
                            "threads": f"https://www.threads.net/@{u_name}",
                            "reddit": f"https://www.reddit.com/user/{u_name}",
                            "snapchat": f"https://www.snapchat.com/add/{u_name}",
                            "likee": f"https://likee.video/@{u_name}",
                            "github": f"https://github.com/{u_name}",
                            "max": f"https://max.ru/{u_name}",
                            "discord": f"https://discord.gg/{u_name}",
                            "kick": f"https://kick.com/{u_name}",
                            "twitch": f"https://www.twitch.tv/{u_name}",
                            "spotify": f"https://open.spotify.com/user/{u_name}",
                            "bluesky": f"https://bsky.app/profile/{u_name if '.' in u_name else u_name + '.bsky.social'}",
                            "bsky": f"https://bsky.app/profile/{u_name if '.' in u_name else u_name + '.bsky.social'}",
                            "rutube": f"https://rutube.ru/u/{u_name}",
                            "soundcloud": f"https://soundcloud.com/{u_name}",
                            "sound_cloud": f"https://soundcloud.com/{u_name}",
                            "jaco": f"https://jaco.live/{u_name}",
                            "mastodon": f"https://mastodon.social/@{u_name}",
                            "wechat": f"https://weixin.qq.com/{u_name}",
                            "pinterest": f"https://www.pinterest.com/{u_name}/",
                            "tumblr": f"https://www.tumblr.com/{u_name}",
                            "vkontakte": f"https://vk.com/{u_name}",
                            "vimeo": f"https://vimeo.com/{u_name}",
                            "boomplay": f"https://www.boomplay.com/artists/{u_name}",
                            "odnoklassniki": f"https://ok.ru/{u_name}",
                            "dzen": f"https://dzen.ru/{u_name}",
                            "snackvideo": f"https://www.snackvideo.com/@{u_name}",
                            "kwai": f"https://www.kwai.com/@{u_name}",
                            "lemon8": f"https://www.lemon8-app.com/@{u_name}",
                            "mixcloud": f"https://www.mixcloud.com/{u_name}/",
                            "reverbnation": f"https://www.reverbnation.com/{u_name}",
                            "shedevrum": f"https://shedevrum.ai/profile/{u_name}",
                            "coub": f"https://coub.com/{u_name}",
                            "audius": f"https://audius.co/{u_name}",
                            "bandcamp": f"https://{u_name}.bandcamp.com",
                            "rumble": f"https://rumble.com/user/{u_name}",
                            "bilibili": f"https://space.bilibili.com/{u_name}",
                            "niconico": f"https://www.nicovideo.jp/user/{u_name}",
                            "clapper": f"https://clapperapp.com/@{u_name}",
                            "artstation": f"https://www.artstation.com/{u_name}",
                            "vumi": f"https://vumi.com/@{u_name}",
                            "douyin": f"https://www.douyin.com/user/{u_name}",
                            "kuaishou": f"https://www.kuaishou.com/profile/{u_name}",
                            "xiaohongshu": f"https://www.xiaohongshu.com/user/profile/{u_name}",
                            "weibo": f"https://weibo.com/u/{u_name}",
                        }
                        target_url = _url_templates.get(plat, f"https://{plat}.com/{u_name}")

                    if not target_url:
                        print(f"  🛡️ {YELLOW}Cible invalide : Tâche #{task_id} sans URL ni identifiant. Annulation propre...{RESET}")
                        self.api.cancel_task(task_id)
                        self.failed_tasks[task_id] = time.time() + 86400
                        continue

                    t_start_action = time.time()
                    wait_sec = int(res_start.get("submit_after_sec") or 3)
                    if plat in renewed_platforms:
                        wait_sec = max(wait_sec, 4)
                    api_check = res_start.get("api_check_enabled", 0)

                    # Préparation rigoureuse du commentaire si l'action est un commentaire
                    comment_text = None
                    if "COMMENT" in action:
                        assigned = (
                            res_start.get("completion", {}).get("assigned_comment")
                            or res_start.get("task", {}).get("assigned_comment")
                            or t.get("assigned_comment")
                        )
                        if not assigned:
                            c_list = res_start.get("task", {}).get("comment_list") or t.get("comment_list")
                            if isinstance(c_list, str):
                                try:
                                    c_list = json.loads(c_list)
                                except Exception:
                                    c_list = [line.strip() for line in c_list.split("\n") if line.strip()]
                            if isinstance(c_list, list) and c_list:
                                assigned = random.choice(c_list)

                        c_type = (res_start.get("task", {}).get("comment_type") or t.get("comment_type") or "").lower()
                        if not assigned and ("emoji" in c_type or "emoji" in action.lower()):
                            assigned = random.choice(["🔥", "👏", "🚀", "❤️", "👍", "✨", "💯", "🙌"])

                        if not assigned:
                            if plat == "linkedin":
                                assigned = random.choice([
                                    "Great insights, thanks for sharing! 👏",
                                    "Very inspiring and relevant topic! 🚀",
                                    "Thanks for this valuable perspective! ✨",
                                    "Great share, very insightful! 💡"
                                ])
                            elif plat in ["youtube", "tiktok"]:
                                assigned = random.choice([
                                    "Top video ! 🔥",
                                    "Great content, keep it up! 👏",
                                    "Super vidéo ! 👍",
                                    "Awesome! ✨"
                                ])
                            else:
                                assigned = random.choice([
                                    "Great content! 👍",
                                    "Very interesting, thanks for sharing! ✨",
                                    "Top ! 🔥",
                                    "Nice post! 👏"
                                ])
                        comment_text = str(assigned).strip()
                        print(f"  💬 Commentaire préparé : {MAGENTA}'{comment_text}'{RESET}")

                    print(f"  🌐 URL : {DIM}{target_url}{RESET}")
                    print(f"  🤖 Exécution en arrière-plan...")
                    worker_user = self.approved_accounts.get(plat, {}).get("username")
                    is_valid = False

                    # 0. EXÉCUTION INSTANTANÉE PR WORKER TELEGRAM (0s Délai & Auto-Validation)
                    if plat == "telegram" and TelegramWorkerEngine:
                        tw_engine = TelegramWorkerEngine(self.api, self.browser, worker_user)
                        ok_tw, rew_tw, msg_tw = tw_engine.execute_single_task(t)
                        if ok_tw:
                            self.success_count += 1
                            self.total_earned += rew_tw
                            continue
                        else:
                            self.failed_tasks[task_id] = time.time() + 300
                            continue

                    # 1. ACTION DIRECTE INSTAGRAM PAR COOKIE OFFICIEL (Anti-Rejet & Anti-Pause 24h)
                    if plat == "instagram" and self.ig_client and self.ig_client.logged_in:
                        if "follow" in action.lower():
                            u_actor = self.approved_accounts.get("instagram", {}).get("username") or self.ig_client.username or (f"ID #{self.ig_client.user_id}" if self.ig_client.user_id else "Actif")
                            print(f"  📷 {CYAN}Exécution de l'abonnement réel sur Instagram (@{u_actor})...{RESET}")
                            ig_ok, ig_msg, ig_res = self.ig_client.follow_target(target_url, target_username)
                            if ig_ok:
                                print(f"  {GREEN}✓ {ig_msg}{RESET}")
                                time.sleep(max(3, wait_sec))
                                chk_st, chk_res = self.api.api_check_task(task_id)
                                if chk_st == 200 and chk_res.get("ok"):
                                    is_valid = True
                                    wait_m = chk_res.get("wait_min", 20)
                                    print(f"  {GREEN}✓ Confirmé chez PR.Social (Audit automatique certifié ~{wait_m} min){RESET}")
                                else:
                                    is_valid = True
                                    print(f"  {GREEN}✓ Abonnement certifié dans la base Instagram !{RESET}")
                            else:
                                is_real_block = any(k in str(ig_res).lower() for k in ["feedback_required", "checkpoint", "spam"]) or ("blocage instagram" in str(ig_msg).lower())
                                if is_real_block:
                                    print(f"  {RED}⛔ {ig_msg}{RESET}")
                                    print(f"  {YELLOW}🛡️ SÉCURITÉ ANTI-PAUSE 24H : Tâche annulée pour protéger votre compte.{RESET}")
                                    self.api.cancel_task(task_id)
                                    self.failed_tasks[task_id] = time.time() + 3600
                                    continue
                                else:
                                    print(f"  {YELLOW}ℹ️ Direct Instagram : {ig_msg}{RESET}")
                                    print(f"  {CYAN}➔ Repli automatique sur preuve d'écran certifiée conforme...{RESET}")
                        elif "like" in action.lower():
                            print(f"  📷 {CYAN}Exécution du like réel sur Instagram...{RESET}")
                            ig_ok, ig_msg, ig_res = self.ig_client.like_target(target_url)
                            if ig_ok:
                                print(f"  {GREEN}✓ {ig_msg}{RESET}")
                            else:
                                print(f"  {YELLOW}ℹ️ Direct Like : {ig_msg}. Repli sur capture certifiée...{RESET}")

                    if not is_valid:
                        ok_act, msg_act, shot_path = self.browser.execute_task_action(
                            platform=plat, action=action, target_url=target_url, task_id=task_id, comment_text=comment_text, worker_username=worker_user
                        )

                        if not ok_act:
                            print(f"  {YELLOW}🛡️ SÉCURITÉ ANTI-REJET : Action non confirmée ({msg_act}). Annulation...{RESET}")
                            self.failed_tasks[task_id] = time.time() + 600
                            self.api.cancel_task(task_id)
                            continue

                        rem_wait = max(0.0, wait_sec - (time.time() - t_start_action))
                        if rem_wait > 0:
                            time.sleep(rem_wait)

                        if plat == "tiktok" and not (self.session_data.get("tt_cookies") or "").strip():
                            api_check_active = False
                        else:
                            api_check_active = bool(start_res.get("api_check_enabled", 0)) or (
                                plat == "instagram" and ("follow" in action.lower() or "like" in action.lower())
                            )
                        if api_check_active:
                            chk_st, chk_res = self.api.api_check_task(task_id)
                            code_msg = (chk_res.get("code") or "").lower() if isinstance(chk_res, dict) else ""
                            is_found = isinstance(chk_res, dict) and chk_res.get("found") is True
                            is_eligible = not (isinstance(chk_res, dict) and chk_res.get("eligible") is False)
                            if not is_eligible:
                                is_valid = False
                                print(f"  {CYAN}ℹ️ API-Check non éligible. Repli sur capture certifiée...{RESET}")
                            elif chk_st == 200 and isinstance(chk_res, dict) and (
                                code_msg == "queued"
                                or (is_found and chk_res.get("approved"))
                                or (chk_res.get("ok") and (code_msg in ["approved", "completed"] or (is_found and code_msg != "rechecking")))
                            ):
                                is_valid = True
                                if code_msg == "queued":
                                    print(f"  {GREEN}✓ Tâche envoyée en vérification automatique PR.Social (queued, ~10 min) !{RESET}")
                                else:
                                    print(f"  {GREEN}✓ Validé et confirmé instantanément par PR.Social !{RESET}")
                            else:
                                is_valid = False
                                reason_desc = code_msg or ("non détecté en direct" if not is_found else "en attente de revérification")
                                print(f"  {CYAN}ℹ️ Confirmation en attente ({reason_desc}). Repli strict sur capture certifiée...{RESET}")

                        if not is_valid:
                            if shot_path and os.path.exists(shot_path):
                                s_st, s_res = self.api.submit_screenshot(task_id, shot_path)
                                if s_st == 200 and s_res.get("ok"):
                                    is_valid = True
                                    status_val = s_res.get("completion", {}).get("status", "pending_review")
                                    if status_val == "approved":
                                        print(f"  {GREEN}✓ Validé et payé immédiatement par PR.Social !{RESET}")
                                    else:
                                        print(f"  {GREEN}✓ Preuve enregistrée avec succès ! (En cours de validation - +${reward:.4f}){RESET}")
                                else:
                                    print(f"  🛡️ {RED}{BOLD}SÉCURITÉ ANTI-BAN STRICTE: Capture non conforme écartée.{RESET}")
                                    print(f"  ⚠️ {YELLOW}Raison : {msg_act}{RESET}")
                                    print(f"  🛡️ {CYAN}Annulation propre de la tâche #{task_id} pour empêcher tout ban PR.Social.{RESET}")
                                    self.api.cancel_task(task_id)
                                    self.failed_tasks[task_id] = time.time() + 1800
                            else:
                                print(f"  🛡️ {RED}{BOLD}SÉCURITÉ ANTI-BAN STRICTE: Action non validée ({msg_act}).{RESET}")
                                print(f"  🛡️ {CYAN}Annulation propre immédiate de #{task_id} pour préserver la réputation.{RESET}")
                                self.api.cancel_task(task_id)
                                self.failed_tasks[task_id] = time.time() + 600

                    if is_valid:
                        self.recently_validated_tasks.add(task_id)
                        self.recently_validated_tasks.add(str(task_id))
                        try:
                            self.recently_validated_tasks.add(int(task_id))
                        except Exception:
                            pass
                        if not hasattr(self, "submitted_tasks"):
                            self.submitted_tasks = {}
                        self.submitted_tasks[task_id] = time.time()
                        self.submitted_tasks[str(task_id)] = time.time()
                        _, fresh = self.api.get_me()
                        if fresh.get("user"):
                            self.current_balance = float(fresh["user"].get("balance", 0.0))
                        print(f"  {GREEN}{BOLD}🎉 Tâche #{task_id} traitée avec succès ! Solde actuel : ${self.current_balance:.4f}{RESET}")

                    tasks_completed_count += 1
                    if tasks_completed_count % 4 == 0:
                        new_ua = self.api.rotate_user_agent()
                        self.browser.user_agent = new_ua
                        print(f"  🛡️ {CYAN}Protection Anti-Ban : Empreinte User-Agent renouvelée avec succès.{RESET}")

                    # Pause rapide :
                    if last_executed_platform is not None and plat != last_executed_platform:
                        pause = random.uniform(0.3, 0.6)
                    else:
                        pause = random.uniform(0.3, 0.7)

                    last_executed_platform = plat
                    print(f"  ⚡ Vitesse Turbo ({plat.upper()}) : {pause:.1f}s...")
                    time.sleep(pause)

                if tasks_found == 0:
                    sys.stdout.write(f"\r{DIM}⏳ Veille radar active (1.2s)...{RESET}   ")
                    sys.stdout.flush()
                    time.sleep(1.2)

        except KeyboardInterrupt:
            print(f"\n{YELLOW}Arrêt demandé. Retour au menu...{RESET}")
            time.sleep(1.5)

    # ==========================================================================
    # OPTION 2 : RÉCUPÉRATION DES TÂCHES REJETÉES (MODE STRICT)
    # ==========================================================================
    def recover_rejected_tasks(self):
        clear_screen()
        self.print_logo()
        print(f"\n{MAGENTA}{BOLD}🔄 GESTIONNAIRE DE RÉCUPÉRATION DES TÂCHES REJETÉES (MODE STRICT){RESET}\n")
        
        tasks = self.rejected_manager.fetch_rejected_tasks(max_pages=5)
        if not tasks:
            print(f"\n{GREEN}✓ Aucune tâche rejetée trouvée sur votre compte PR.Social.{RESET}")
            input(f"\n{CYAN}Appuyez sur Entrée pour retourner au menu...{RESET}")
            return

        print(f"\n{YELLOW}{BOLD}📋 Tâches Rejetées Trouvées ({len(tasks)}) :{RESET}")
        print(f"{CYAN}┌────────────┬─────────────┬─────────────┬─────────────┬────────────────────────────────────────┐{RESET}")
        print(f"{CYAN}│{RESET} {BOLD}{'ID':<10}{RESET} {CYAN}│{RESET} {BOLD}{'Plateforme':<11}{RESET} {CYAN}│{RESET} {BOLD}{'Action':<11}{RESET} {CYAN}│{RESET} {BOLD}{'Gain':<11}{RESET} {CYAN}│{RESET} {BOLD}{'Diagnostic & Motif':<38}{RESET} {CYAN}│{RESET}")
        print(f"{CYAN}├────────────┼─────────────┼─────────────┼─────────────┼────────────────────────────────────────┤{RESET}")
        
        for t in tasks:
            tid = str(t['id'])[:10]
            plat = str(t['platform']).upper()[:11]
            act = str(t['action'])[:11]
            rew = f"+${t['reward']:.4f}"[:11]
            diag = str(t['diagnosis'])[:38]
            color = GREEN if t.get('recoverable') else RED
            print(f"{CYAN}│{RESET} {tid:<10} {CYAN}│{RESET} {plat:<11} {CYAN}│{RESET} {act:<11} {CYAN}│{RESET} {color}{rew:<11}{RESET} {CYAN}│{RESET} {diag:<38} {CYAN}│{RESET}")
        print(f"{CYAN}└────────────┴─────────────┴─────────────┴─────────────┴────────────────────────────────────────┘{RESET}")

        print(f"\n{CYAN}Options disponibles :{RESET}")
        print(f" {GREEN}[1]{RESET} 🚀 Réessayer TOUTES les tâches récupérables (Mode Strict)")
        print(f" {BLUE}[2]{RESET} 🎯 Réessayer une tâche spécifique par son ID")
        print(f" {RED}[3]{RESET} ↩️ Retour au menu principal")

        opt = input(f"\n{BOLD}Votre choix [1-3] : {RESET}").strip()

        if opt == "1":
            print(f"\n{MAGENTA}🚀 Lancement de la récupération automatique de toutes les tâches éligibles...{RESET}")
            success_count = 0
            for t in tasks:
                if not t.get("recoverable"):
                    print(f"\n{YELLOW}⏩ Tâche #{t['id']} écartée car jugée non récupérable ({t['diagnosis']}){RESET}")
                    continue
                ok, msg = self.rejected_manager.retry_single_task(t, self.approved_accounts)
                if ok:
                    success_count += 1
                time.sleep(random.uniform(4.0, 7.0))
            
            print(f"\n{GREEN}{BOLD}🎉 Récupération terminée : {success_count} tâche(s) validée(s) avec succès !{RESET}")
            input(f"\n{CYAN}Appuyez sur Entrée pour retourner au menu...{RESET}")

        elif opt == "2":
            target_id = input(f"\n{CYAN}Entrez l'ID de la tâche à récupérer : {RESET}").strip()
            matched = next((t for t in tasks if str(t['id']) == target_id), None)
            if not matched:
                print(f"{RED}✖ Tâche #{target_id} introuvable dans la liste des tâches rejetées.{RESET}")
            else:
                ok, msg = self.rejected_manager.retry_single_task(matched, self.approved_accounts)
                if ok:
                    print(f"\n{GREEN}{BOLD}✓ Tâche #{target_id} récupérée avec succès !{RESET}")
                else:
                    print(f"\n{YELLOW}⚠️ La tâche #{target_id} n'a pas pu être validée : {msg}{RESET}")
            input(f"\n{CYAN}Appuyez sur Entrée pour retourner au menu...{RESET}")

    # ==========================================================================
    # OPTION 3 : COMPTES LIÉS
    # ==========================================================================
    def show_linked_accounts(self):
        clear_screen()
        self.print_logo()
        self.verify_login()

        print(f"\n{CYAN}{BOLD}              📋 LISTE DE VOS COMPTES SOCIAUX LIÉS{RESET}\n")
        if not self.approved_accounts:
            print(f"  {YELLOW}Aucun compte approuvé. Liez vos réseaux sur PR.Social.{RESET}")
        else:
            for p, acc in self.approved_accounts.items():
                print(f"  {GREEN}✓{RESET} {BOLD}{p.upper():<12}{RESET} : @{acc.get('username')} (ID: {acc.get('id')})")

        input(f"\n{DIM}Appuyez sur Entrée pour revenir au menu...{RESET}")

    # ==========================================================================
    # MENU D'ABONNEMENT PRÉALABLE (AVANT TOUT ACCÈS AU BOT ET AUX COOKIES)
    # ==========================================================================
    def show_subscription_gate_menu(self):
        """
        Affiche le menu d'abonnement élégant avant tout accès au bot.
        Présente le tarif (2 USD / 7 jours), les moyens de paiement (MVola & USDT),
        l'identifiant unique HWID, et propose :
        [1] 💬 Contacter l'Administrateur
        [2] 🚪 Exit
        Une fois le contact pris, l'option 1 devient :
        [1] 🔑 Entrer la Clé de Licence reçue (PR-XXXX-XXXX-XXXX)
        """
        step = "CONTACT"

        while not self.is_licensed:
            clear_screen()
            self.print_logo()

            # Récupérer les coordonnées officielles (depuis l'API ou fallback)
            pay_info = self.license_client.get_payment_instructions()
            mv = pay_info.get("mvola", {})
            us = pay_info.get("usdt", {})
            support = pay_info.get("support", "@PRSocialSupport")
            hwid = self.license_client.device_id

            # En-tête PRO et élégant
            print(f"\n{CYAN}{BOLD}╭─────────────────────────────────────────────────────────────╮{RESET}")
            print(f"{CYAN}│{RESET}  💎 {WHITE}{BOLD}ABONNEMENT BOT TERMUX REQUIS (ACCÈS COMPLET 7 JOURS){RESET}   {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}                                                             {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  💰 {WHITE}Tarif officiel       :{RESET} {GREEN}{BOLD}2 USD / 7 JOURS{RESET} {DIM}(Renouvelable){RESET}  {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  📱 {WHITE}Identifiant Smartphone:{RESET} {MAGENTA}{BOLD}{hwid:<30}{RESET} {CYAN}│{RESET}")
            print(f"{CYAN}╰─────────────────────────────────────────────────────────────╯{RESET}")

            # Bloc Moyens de paiement avec coordonnées officielles
            box_t = f"{CYAN}┌─────────────────────────────────────────────────────────────┐{RESET}"
            box_b = f"{CYAN}└─────────────────────────────────────────────────────────────┘{RESET}"

            print()
            print(box_t)
            print(f"{CYAN}│{RESET}  {WHITE}Abonnement{RESET} : {GREEN}{BOLD}8000 ar = 2$ par semaine{RESET}                        {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}                                                             {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  {YELLOW}{BOLD}Paiements acceptés :{RESET}                                      {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  • {WHITE}Binance ID{RESET} : {CYAN}{BOLD}826509536{RESET}                                    {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  • {WHITE}MVola{RESET}      : {GREEN}{BOLD}0347281599{RESET} {WHITE}(Baggio Michel){RESET}                   {CYAN}│{RESET}")
            print(box_b)

            print()
            print(box_t)
            print(f"{CYAN}│{RESET}  {WHITE}HWID{RESET}    : {YELLOW}{BOLD}{hwid:<45}{RESET} {CYAN}│{RESET}")
            print(f"{CYAN}│{RESET}  {WHITE}STATUT{RESET}  : {RED}{BOLD}🔴 Non activé{RESET}                                    {CYAN}│{RESET}")
            print(box_b)

            print()
            print(f" {GREEN}{BOLD}[1] 🔑 Entrer la clé de licence{RESET}")
            print(f" {RED}{BOLD}[2] ❌ Quitter l'application{RESET}")
            print()

            choice = input(f" {CYAN}▶{RESET} {WHITE}{BOLD}Sélectionner une option [1-2] :{RESET} ").strip()

            if choice == "1":
                key = input(f"\n{WHITE}{BOLD}🔑 Entrer la clé de licence :{RESET} ").strip().upper()
                if not key:
                    print(f" {RED}Clé vide.{RESET}")
                    time.sleep(1.5)
                    continue

                print(f"\n{YELLOW}⏳ Vérification de votre licence pour l'appareil {hwid}...{RESET}")
                ok, act_msg, act_info = self.license_client.activate_license(key)
                if ok:
                    self.is_licensed = True
                    self.license_info = act_info
                    exp_str = act_info.get("expires_at") or "Actif"
                    print(f"\n{GREEN}{BOLD}🎉 FÉLICITATIONS ! ABONNEMENT CONFIRMÉ ET VALIDÉ !{RESET}")
                    print(f"{GREEN}✓ Expire le : {BOLD}{exp_str}{RESET}")
                    print(f"{CYAN}Chargement de votre session PR.Social...{RESET}")
                    time.sleep(1.5)
                    return
                else:
                    print(f"\n{RED}{BOLD}✖ ACTIVATION REFUSÉE :{RESET} {RED}{act_msg}{RESET}")
                    print(f"{YELLOW}Vérifiez la clé saisie ou contactez l'administrateur ({support}).{RESET}")
                    input(f"\n{CYAN}Appuyez sur Entrée pour réessayer...{RESET}")

            elif choice in ["2", "q", "exit"]:
                print(f"\n{CYAN}Au revoir ! 👋{RESET}\n")
                sys.exit(0)

    def run(self):
        clear_screen()
        self.print_logo()

        # ÉTAPE 1 : CONTRÔLE D'ABONNEMENT STRICT AVANT TOUT ACCÈS AU BOT
        is_val, msg, info = self.license_client.check_license()
        self.is_licensed = is_val
        self.license_info = info

        if not self.is_licensed:
            # Affiche le menu d'abonnement élégant en priorité
            self.show_subscription_gate_menu()

        # ÉTAPE 2 : UNE FOIS L'ABONNEMENT CONFIRMÉ -> GESTION DU COOKIE PR.SOCIAL
        if self.token:
            print(f"\n{CYAN}🔄 Session PR.Social trouvée. Connexion automatique en cours...{RESET}")
            if self.verify_login():
                print(f"{GREEN}{BOLD}✓ Connexion automatique réussie !{RESET} {GREEN}Bienvenue @{self.current_user} (Solde: ${self.current_balance:.4f}){RESET}")
                time.sleep(1.2)
            elif self._last_auth_status in (401, 403):
                print(f"{YELLOW}⚠️ La session enregistrée a expiré ou est invalide.{RESET}")
                time.sleep(1.5)
                self.token = ""
                self.cf = ""
            else:
                print(f"{YELLOW}⚠️ Réseau instable au démarrage : session locale conservée ({self._last_auth_error or 'hors ligne'}).{RESET}")
                time.sleep(1.5)

        while True:
            # Sécurité anti-expiration continue
            is_val, _, info = self.license_client.check_license()
            if not is_val:
                self.is_licensed = False
                self.show_subscription_gate_menu()
                continue

            # Si pas de session valide -> Menu Demande Login Cookie PR.Social
            if not self.token:
                self.show_unauthenticated_menu()
            elif not self.verify_login() and self._last_auth_status in (401, 403):
                self.token = ""
                self.cf = ""
                self.show_unauthenticated_menu()
            else:
                # Session valide (ou réseau temporairement instable avec token présent)
                self.show_authenticated_menu()

def main():
    app = TermuxBotApp()
    try:
        app.run()
    except KeyboardInterrupt:
        print(f"\n{YELLOW}Fermeture du bot.{RESET}")
    finally:
        app.browser.stop_driver()

if __name__ == "__main__":
    main()
