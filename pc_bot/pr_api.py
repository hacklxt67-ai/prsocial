import os
import time
import requests
from typing import Optional, Dict, Any, Tuple

BASE_URL = "https://pr.social/api"
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"

class PrSocialAPI:
    def __init__(self, token: str = "", cf_clearance: str = "", user_agent: str = DEFAULT_UA):
        self.session = requests.Session()
        self.user_agent = user_agent
        self.token = token.strip()
        self.cf_clearance = cf_clearance.strip()
        self._update_headers()

    def update_credentials(self, token: str, cf_clearance: str = ""):
        self.token = token.strip()
        if cf_clearance:
            self.cf_clearance = cf_clearance.strip()
        self._update_headers()

    def _update_headers(self):
        tok = self.token
        if tok.startswith("token="):
            tok = tok[6:]
        self.token = tok.strip()

        cookies = []
        if self.token:
            cookies.append(f"token={self.token}")
        if self.cf_clearance:
            cf = self.cf_clearance
            if cf.startswith("cf_clearance="):
                cf = cf[13:]
            cookies.append(f"cf_clearance={cf.strip()}")

        cookie_str = "; ".join(cookies)
        self.session.headers.update({
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
            "Origin": "https://pr.social",
            "Referer": "https://pr.social/tasks",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Cookie": cookie_str
        })

    def request(self, method: str, path: str, json_data: Optional[Dict] = None, params: Optional[Dict] = None, timeout: int = 35, retries: int = 3) -> Tuple[int, Dict[str, Any]]:
        url = BASE_URL + path
        last_error = ""
        max_attempts = max(1, int(retries or 1))
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self.session.request(
                    method=method,
                    url=url,
                    json=json_data,
                    params=params,
                    timeout=timeout
                )
                try:
                    data = resp.json()
                except Exception:
                    data = {"raw_text": resp.text, "error": f"Invalid JSON response (Status {resp.status_code})"}
                return resp.status_code, data
            except requests.exceptions.RequestException as e:
                last_error = str(e)
                # Drop stale keep-alive sockets (e.g. RemoteDisconnected) before retrying.
                try:
                    self.session.close()
                except Exception:
                    pass
                if attempt < max_attempts:
                    time.sleep(min(2.0, 0.7 * attempt))
                continue
        return 0, {"error": f"Erreur de connexion ({max_attempts} tentatives): {last_error}"}

    def get_me(self) -> Tuple[int, Dict[str, Any]]:
        return self.request("GET", "/auth/me")

    def get_socials(self) -> Tuple[int, Dict[str, Any]]:
        return self.request("GET", "/profile/socials")

    def get_available_tasks(self, platform: str, sort: str = "reward", limit: int = 50, page: int = 1, after_id: Optional[int] = None, after_key: Optional[Any] = None, action: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        params: Dict[str, Any] = {"platform": platform, "sort": sort, "limit": limit}
        if after_id is not None:
            params["after_id"] = after_id
        if after_key is not None:
            params["after_key"] = after_key
        if action and action != "all":
            params["action"] = action
        if page > 1 and after_id is None:
            params["page"] = page
        return self.request("GET", "/tasks/available", params=params)

    def get_active_tasks(self) -> Tuple[int, Dict[str, Any]]:
        return self.request("GET", "/tasks/my/list", params={"status": "in_progress"})

    def start_task(self, task_id: int, social_account_id: Optional[int] = None) -> Tuple[int, Dict[str, Any]]:
        body = {}
        if social_account_id is not None:
            body["social_account_id"] = social_account_id
        return self.request("POST", f"/tasks/{task_id}/start", json_data=body)

    def get_warnings(self) -> Tuple[int, Dict[str, Any]]:
        """Récupère l'état officiel des avertissements du compte PR.Social."""
        return self.request("GET", "/profile/warnings")

    def api_check_task(self, task_id: int) -> Tuple[int, Dict[str, Any]]:
        """Appelle l'endpoint de vérification automatique /api/tasks/{task_id}/api-check (bouton Confirmer de PR.Social)."""
        return self.request("POST", f"/tasks/{task_id}/api-check", json_data={})

    def is_api_check_enabled(self) -> bool:
        return True

    def submit_screenshot(self, task_id: int, screenshot_path: str) -> Tuple[int, Dict[str, Any]]:
        if not os.path.exists(screenshot_path):
            return 0, {"error": f"Fichier screenshot introuvable: {screenshot_path}"}

        upload_path = screenshot_path
        mime_type = "image/png"
        filename = "screenshot.png"

        # Optimisation RAM Nginx : si > 9500 octets, compression WebP pour rester sous le tampon RAM de 10 Ko
        try:
            if os.path.getsize(screenshot_path) > 9500:
                from PIL import Image
                im = Image.open(screenshot_path)
                w, h = im.size
                ratio = 540 / float(w)
                new_h = int(h * ratio)
                im_resized = im.resize((540, new_h), Image.Resampling.LANCZOS)
                
                opt_path = screenshot_path + ".ram_opt.webp"
                im_resized.save(opt_path, format="WEBP", quality=45, method=6)
                if os.path.getsize(opt_path) > 9500:
                    im_resized.save(opt_path, format="WEBP", quality=35, method=6)
                
                upload_path = opt_path
                mime_type = "image/webp"
                filename = "screenshot.webp"
        except Exception:
            upload_path = screenshot_path

        url = f"{BASE_URL}/tasks/{task_id}/submit"
        headers = dict(self.session.headers)
        headers.pop("Content-Type", None)

        try:
            with open(upload_path, "rb") as f:
                files = {"screenshot": (filename, f, mime_type)}
                resp = self.session.post(url, files=files, headers=headers, timeout=35)
                try:
                    data = resp.json()
                except Exception:
                    data = {"raw_text": resp.text, "error": f"Status {resp.status_code}"}
                return resp.status_code, data
        except Exception as e:
            return 0, {"error": f"Erreur lors de l'upload de la capture: {str(e)}"}

    def cancel_task(self, task_id: int) -> Tuple[int, Dict[str, Any]]:
        for ep in [f"/tasks/{task_id}/cancel", f"/tasks/{task_id}/abandon", f"/tasks/{task_id}/skip"]:
            status, res = self.request("POST", ep)
            if status in [200, 201]:
                return status, res
        return 0, {"error": "Impossible d'annuler la tâche sur tous les endpoints."}

    def report_task(self, task_id: int) -> Tuple[int, Dict[str, Any]]:
        return self.request("POST", f"/tasks/{task_id}/report-task", json_data={})

    def get_rejected_tasks(self, page: int = 1, limit: int = 50, scope: str = "manual") -> Tuple[int, Dict[str, Any]]:
        """Récupère la liste des tâches rejetées pour le compte actuel."""
        return self.request("GET", "/tasks/my/list", params={"status": "rejected", "scope": scope, "page": page, "limit": limit})

    def get_task_details(self, task_id: int) -> Tuple[int, Dict[str, Any]]:
        """Récupère les détails complets d'une tâche (incluant la completion et la raison du rejet ai_reason)."""
        return self.request("GET", f"/tasks/{task_id}")

    def start_social_verify(self, platform: str, username: str) -> Tuple[int, Dict[str, Any]]:
        """Démarre la liaison d'un compte social (retourne account_id et code bio)."""
        return self.request(
            "POST",
            "/profile/socials/start-verify",
            json_data={"platform": (platform or "").strip().lower(), "username": (username or "").strip().lstrip("@")},
        )

    def bio_verify_social(self, account_id: int, platform: str, username: str) -> Tuple[int, Dict[str, Any]]:
        """Vérifie le code bio placé sur le profil social."""
        return self.request(
            "POST",
            "/profile/socials/bio-verify",
            json_data={
                "account_id": int(account_id),
                "platform": (platform or "").strip().lower(),
                "username": (username or "").strip().lstrip("@"),
            },
        )

    def cancel_social_verify(self, account_id: int) -> Tuple[int, Dict[str, Any]]:
        """Annule une demande de liaison en attente."""
        return self.request("DELETE", "/profile/socials/cancel-verify", json_data={"account_id": int(account_id)})

