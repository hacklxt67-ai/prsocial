"""AFree HTTP API client for authentication, newest short video feed, likes (+1 star), and star wallet."""

import base64
import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple
import requests

from afree_bot.device_proof import DeviceProofSigner

BASE_URL = "https://afree-socket.cfd:3003"
APP_SIGNING_SECRET = b"4c0109d624e8908a3169ebace4b5ad30957e0cb5797ed703ebd0992611f5c99f"
STARS_PER_USDT = 1000.0


def build_signed_headers(device_id: str, phone: str) -> Dict[str, str]:
    """Build HMAC-signed AFree auth headers matching AFree 3.0.33."""
    ts = str(int(time.time() * 1000))
    msg = f"{ts}.{device_id}.{phone}".encode("utf-8")
    digest = hmac.new(APP_SIGNING_SECRET, msg, hashlib.sha256).digest()
    sign = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return {
        "Content-Type": "application/json",
        "x-afree-device": device_id,
        "x-afree-platform": "android",
        "x-afree-app-version": "3.0.33 (62)",
        "x-afree-os-version": "14",
        "x-afree-model": "Android",
        "x-afree-ts": ts,
        "x-afree-sign": sign,
    }


_REG_DEVICE_PROFILES = (
    ("14", "SM-S918B"),
    ("14", "2312DRA50G"),
    ("13", "CPH2493"),
    ("14", "Pixel 8"),
    ("14", "RMX3771"),
    ("13", "M2101K6G"),
    ("15", "SM-A556E"),
    ("14", "V2317"),
)


def build_email_auth_headers(device_id: str, vary_model: bool = False) -> Dict[str, str]:
    """Headers used by AFree Auto 1.0.34 email authentication requests."""
    os_version = "14"
    model = "Android"
    if vary_model and device_id:
        idx = int(hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:8], 16) % len(_REG_DEVICE_PROFILES)
        os_version, model = _REG_DEVICE_PROFILES[idx]
    else:
        try:
            from java import jclass  # type: ignore

            os_version = str(jclass("android.os.Build$VERSION").RELEASE)
            model = str(jclass("android.os.Build").MODEL)
        except Exception:
            pass
    return {
        # OkHttp's default Accept is */*; match the reference client exactly.
        "Accept": "*/*",
        "Accept-Encoding": "gzip",
        "Content-Type": "application/json",
        "x-afree-device": device_id,
        "x-afree-platform": "android",
        "x-afree-app-version": "3.0.34 (63)",
        "x-afree-os-version": os_version,
        "x-afree-model": model,
    }


def _video_sort_key(video: Dict[str, Any]) -> Tuple[str, int]:
    """Sort key putting newest short videos first using timestamp then numeric id."""
    created = str(
        video.get("createdAt")
        or video.get("created_at")
        or video.get("publishedAt")
        or video.get("updatedAt")
        or ""
    )
    raw_id = video.get("id") if video.get("id") is not None else video.get("_id")
    try:
        num_id = int(raw_id)
    except (TypeError, ValueError):
        num_id = 0
    return (created, num_id)


def _extract_list(data: Any, *keys: str) -> List[Dict[str, Any]]:
    """Extract a list of dict items whether API returns a raw array or a wrapped dict."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in (*keys, "items", "data", "results"):
            val = data.get(k)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _parse_json_response(resp: Any) -> Tuple[int, Any]:
    try:
        data = resp.json()
    except Exception:
        data = {"error": getattr(resp, "text", "")}
    if getattr(resp, "status_code", 0) == 429:
        headers = getattr(resp, "headers", None) or {}
        ra = headers.get("Retry-After") or headers.get("retry-after")
        if ra is not None and isinstance(data, dict):
            try:
                data["_retry_after"] = max(1.0, float(ra))
            except (TypeError, ValueError):
                pass
    return resp.status_code, data


class AFreeAPI:
    """Thread-isolated AFree client with bearer token and optional proxy."""

    def __init__(self, token: str = "", user_id: Any = None, proxy: str = ""):
        self._posts_route_supported: Optional[bool] = None
        self.session = requests.Session()
        try:
            from requests.adapters import HTTPAdapter
            adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10)
            self.session.mount("https://", adapter)
            self.session.mount("http://", adapter)
        except Exception:
            pass
        from requests.adapters import HTTPAdapter
        adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.token = (token or "").strip()
        self.user_id = user_id
        self.last_raw_counts: Dict[str, int] = {"shorts": 0, "longs": 0}
        self.proxy = (proxy or "").strip()
        if self.proxy:
            self.session.proxies.update({"http": self.proxy, "https": self.proxy})
        self._refresh_headers()

    def _refresh_headers(self) -> None:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        self.session.headers.update(headers)

    def update_credentials(self, token: str, user_id: Any = None) -> None:
        self.token = (token or "").strip()
        if user_id is not None:
            self.user_id = user_id
        self._refresh_headers()

    def get_captcha(self, timeout: float = 20.0) -> Tuple[int, Dict[str, Any]]:
        resp = self.session.get(f"{BASE_URL}/api/auth/captcha", timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {"error": resp.text}
        return resp.status_code, data

    def request_code(
        self,
        phone: str,
        captcha_id: str,
        captcha_answer: str,
        device_id: str,
        timeout: float = 60.0,
    ) -> Tuple[int, Dict[str, Any]]:
        resp = self.session.post(
            f"{BASE_URL}/api/auth/request-code",
            headers=build_signed_headers(device_id, phone),
            json={
                "phone": phone,
                "captchaId": captcha_id,
                "captchaAnswer": str(captcha_answer or "").strip(),
            },
            timeout=timeout,
        )
        try:
            data = resp.json()
        except Exception:
            data = {"error": resp.text}
        return resp.status_code, data

    def verify_code(
        self,
        phone: str,
        code: str,
        device_id: str,
        fcm_token: Optional[str] = None,
        timeout: float = 60.0,
    ) -> Tuple[int, Dict[str, Any]]:
        resp = self.session.post(
            f"{BASE_URL}/api/auth/verify",
            headers=build_signed_headers(device_id, phone),
            json={
                "phone": phone,
                "code": str(code or "").strip(),
                "fcmToken": fcm_token or None,
            },
            timeout=timeout,
        )
        try:
            data = resp.json()
        except Exception:
            data = {"error": resp.text}
        return resp.status_code, data

    def get_email_auth_config(self, timeout: float = 20.0) -> Tuple[int, Dict[str, Any]]:
        resp = self.session.get(f"{BASE_URL}/api/auth/config", timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {"error": resp.text}
        return resp.status_code, data

    def _email_device_proof(
        self,
        device_id: str,
        action: str,
        body: Dict[str, Any],
        timeout: float = 30.0,
        vary_model: bool = False,
    ) -> Tuple[int, Dict[str, str]]:
        # The API validates the device challenge against its canonical JSON
        # representation. The AFree client sends object keys in sorted order.
        compact_body = json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        # The APK uses its lowercase byte formatter (%02x) for this digest.
        body_hash = hashlib.sha256(compact_body.encode("utf-8")).hexdigest()
        signer = DeviceProofSigner(device_id=device_id, isolated=vary_model)
        challenge_body = {
            "action": action,
            "deviceId": device_id,
            "publicKey": signer.public_key_base64(),
            "bodyHash": body_hash,
        }
        # A challenge request has no OTP side effect, so retry transient resets
        # once. Never apply this retry to /email/request: the server may already
        # have sent a code before a connection is reset.
        challenge_resp = None
        for attempt in range(2):
            try:
                challenge_resp = self.session.post(
                    f"{BASE_URL}/api/auth/device-challenge",
                    headers=build_email_auth_headers(device_id, vary_model=vary_model),
                    data=json.dumps(challenge_body, ensure_ascii=False, separators=(",", ":")),
                    timeout=timeout,
                )
                break
            except requests.ConnectionError as exc:
                if attempt:
                    raise RuntimeError(f"Connexion interrompue pendant le challenge appareil AFree : {exc}") from exc
                time.sleep(0.4)
            except requests.Timeout as exc:
                if attempt:
                    raise RuntimeError(f"Délai dépassé pendant le challenge appareil AFree : {exc}") from exc
                time.sleep(0.4)
        assert challenge_resp is not None
        try:
            challenge = challenge_resp.json()
        except Exception:
            challenge = {"error": challenge_resp.text}
        if not challenge_resp.ok or not isinstance(challenge, dict):
            raise RuntimeError(
                str(challenge.get("error") or challenge.get("message") or f"device-challenge HTTP {challenge_resp.status_code}")
            )
        challenge_id = str(challenge.get("challengeId") or "").strip()
        signed_payload = str(challenge.get("payload") or "")
        if not challenge_id or not signed_payload:
            raise RuntimeError("AFree n'a pas retourné le challenge de preuve appareil attendu.")
        return challenge_resp.status_code, {
            "challengeId": challenge_id,
            "signature": signer.sign_base64(signed_payload),
        }

    def request_email_code(
        self,
        email: str,
        captcha_id: str,
        captcha_answer: str,
        device_id: str,
        purpose: str = "login",
        language: str = "fr",
        timeout: float = 60.0,
    ) -> Tuple[int, Dict[str, Any]]:
        clean_email = (email or "").strip().lower()
        if purpose not in ("login", "register"):
            raise ValueError("Usage e-mail invalide (login ou register).")
        body: Dict[str, Any] = {
            "email": clean_email,
            "purpose": purpose,
            "captchaId": str(captcha_id or "").strip(),
            "captchaAnswer": str(captcha_answer or "").strip(),
            "language": language,
        }
        _, device_proof = self._email_device_proof(
            device_id, "email-request", body, timeout=min(timeout, 30.0), vary_model=(purpose == "register")
        )
        wire_body = dict(sorted(body.items()))
        wire_body["deviceProof"] = device_proof
        try:
            resp = self.session.post(
                f"{BASE_URL}/api/auth/email/request",
                headers=build_email_auth_headers(device_id, vary_model=(purpose == "register")),
                data=json.dumps(wire_body, ensure_ascii=False, separators=(",", ":")),
                timeout=timeout,
            )
        except requests.ConnectionError as exc:
            raise RuntimeError(
                "Connexion coupée pendant l'envoi OTP par AFree. Le serveur a peut-être déjà envoyé le code ; "
                "vérifiez la boîte e-mail et les courriers indésirables avant de refaire une demande."
            ) from exc
        except requests.Timeout as exc:
            raise RuntimeError(
                "Délai dépassé pendant l'envoi OTP AFree. Vérifiez la boîte e-mail avant de refaire une demande."
            ) from exc
        try:
            data = resp.json()
        except Exception:
            data = {"error": resp.text}
        return resp.status_code, data

    def verify_email_code(
        self,
        email: str,
        code: str,
        challenge_id: str,
        device_id: str,
        purpose: str = "login",
        timeout: float = 60.0,
    ) -> Tuple[int, Dict[str, Any]]:
        clean_email = (email or "").strip().lower()
        clean_code = str(code or "").strip()
        clean_challenge_id = str(challenge_id or "").strip()
        if purpose not in ("login", "register"):
            raise ValueError("Usage e-mail invalide (login ou register).")
        if not clean_email or not clean_code or not clean_challenge_id:
            raise ValueError("E-mail, code OTP et challenge AFree sont obligatoires.")
        body: Dict[str, Any] = {
            "email": clean_email,
            "purpose": purpose,
            "challengeId": clean_challenge_id,
            "code": clean_code,
            "fcmToken": None,
        }
        _, device_proof = self._email_device_proof(
            device_id, "email-verify", body, timeout=min(timeout, 30.0), vary_model=(purpose == "register")
        )
        wire_body = dict(sorted(body.items()))
        wire_body["deviceProof"] = device_proof
        resp = self.session.post(
            f"{BASE_URL}/api/auth/email/verify",
            headers=build_email_auth_headers(device_id, vary_model=(purpose == "register")),
            data=json.dumps(wire_body, ensure_ascii=False, separators=(",", ":")),
            timeout=timeout,
        )
        try:
            data = resp.json()
        except Exception:
            data = {"error": resp.text}
        return resp.status_code, data

    def get_videos_page(self, start: int = 0, limit: int = 10, timeout: float = 20.0) -> Tuple[int, Dict[str, Any]]:
        params: Dict[str, Any] = {"start": int(start), "limit": int(limit)}
        if self.user_id is not None and str(self.user_id).strip():
            params["userId"] = self.user_id
        resp = self.session.get(f"{BASE_URL}/api/videos", params=params, timeout=timeout)
        return _parse_json_response(resp)

    def get_longvideos_page(self, start: int = 0, limit: int = 10, timeout: float = 20.0) -> Tuple[int, Any]:
        params: Dict[str, Any] = {"start": int(start), "limit": int(limit)}
        if self.user_id is not None and str(self.user_id).strip():
            params["userId"] = self.user_id
        resp = self.session.get(f"{BASE_URL}/api/longvideos", params=params, timeout=timeout)
        return _parse_json_response(resp)

    def _collect_newest_videos(
        self,
        fetch_page: Any,
        pages: int = 3,
        limit: int = 10,
        exclude_liked: bool = True,
        exclude_own: bool = True,
        start_offset: int = 0,
        newest_first: bool = True,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """Fetch paginated videos, deduplicate, filter, and sort newest or oldest first."""
        collected: List[Dict[str, Any]] = []
        seen_ids = set()
        last_status = 200
        raw_total = 0
        base = max(0, int(start_offset))

        for page_idx in range(max(1, int(pages))):
            start = base + page_idx * int(limit)
            st, data = fetch_page(start=start, limit=limit)
            last_status = st
            if st != 200:
                break
            videos = _extract_list(data, "videos", "longvideos")
            raw_total += len(videos)
            if not videos:
                break
            for v in videos:
                vid = v.get("id") if v.get("id") is not None else v.get("_id")
                if vid is None or str(vid) in seen_ids:
                    continue
                seen_ids.add(str(vid))
                if exclude_liked and bool(v.get("isLiked") or v.get("liked")):
                    continue
                owner_id = v.get("userId")
                if exclude_own and self.user_id is not None and owner_id is not None and str(owner_id) == str(self.user_id):
                    continue
                collected.append(v)

        collected.sort(key=_video_sort_key, reverse=bool(newest_first))
        self._last_collect_raw = raw_total
        return last_status, collected

    def get_newest_shorts(
        self,
        pages: int = 3,
        limit: int = 10,
        exclude_liked: bool = True,
        exclude_own: bool = True,
        start_offset: int = 0,
        newest_first: bool = True,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """Fetch paginated short videos, deduplicate, filter, and sort newest or oldest first."""
        st, items = self._collect_newest_videos(
            self.get_videos_page, pages, limit, exclude_liked, exclude_own, start_offset, newest_first=newest_first
        )
        self.last_raw_counts["shorts"] = int(getattr(self, "_last_collect_raw", 0))
        return st, items

    def get_newest_longvideos(
        self,
        pages: int = 2,
        limit: int = 10,
        exclude_liked: bool = True,
        exclude_own: bool = True,
        start_offset: int = 0,
        newest_first: bool = True,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """Fetch paginated long videos, deduplicate, filter, and sort newest or oldest first."""
        st, items = self._collect_newest_videos(
            self.get_longvideos_page, pages, limit, exclude_liked, exclude_own, start_offset, newest_first=newest_first
        )
        self.last_raw_counts["longs"] = int(getattr(self, "_last_collect_raw", 0))
        return st, items

    def like_short(self, video_id: Any, timeout: float = 15.0) -> Tuple[int, Dict[str, Any]]:
        """Send +1 star like on a short video."""
        resp = self.session.post(
            f"{BASE_URL}/api/videos/{video_id}/like",
            json={"userId": self.user_id},
            timeout=timeout,
        )
        return _parse_json_response(resp)

    def like_longvideo(self, video_id: Any, timeout: float = 15.0) -> Tuple[int, Dict[str, Any]]:
        """Send +1 star like on a long video."""
        resp = self.session.post(
            f"{BASE_URL}/api/longvideos/{video_id}/like",
            json={"userId": self.user_id},
            timeout=timeout,
        )
        return _parse_json_response(resp)

    def get_video_comments(
        self,
        video_id: Any,
        is_long: bool = False,
        timeout: float = 15.0,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """Fetch existing comments on a short or long video for strict duplicate check."""
        path = "longvideos" if is_long else "videos"
        resp = self.session.get(f"{BASE_URL}/api/{path}/{video_id}/comments", timeout=timeout)
        st, data = _parse_json_response(resp)
        return st, (_extract_list(data, "comments") if st == 200 else [])

    def has_user_commented(self, video_id: Any, is_long: bool = False) -> bool:
        """Return True if current user already commented on this video."""
        if self.user_id is None:
            return False
        st, comments = self.get_video_comments(video_id, is_long=is_long)
        if st != 200:
            return False
        uid_str = str(self.user_id)
        for c in comments:
            cid = c.get("userId") or c.get("authorId")
            if cid is None and isinstance(c.get("user"), dict):
                cid = c["user"].get("id") or c["user"].get("_id")
            if cid is not None and str(cid) == uid_str:
                return True
        return False

    def comment_video(
        self,
        video_id: Any,
        content: str,
        username: str = "",
        is_long: bool = False,
        timeout: float = 15.0,
    ) -> Tuple[int, Dict[str, Any]]:
        """Send +5 star comment on a short or long video."""
        path = "longvideos" if is_long else "videos"
        resp = self.session.post(
            f"{BASE_URL}/api/{path}/{video_id}/comments",
            json={
                "userId": self.user_id,
                "username": str(username or f"user_{self.user_id}"),
                "content": str(content or "").strip(),
            },
            timeout=timeout,
        )
        return _parse_json_response(resp)

    def get_channel_posts(self, channel_id: Any, timeout: float = 15.0) -> Tuple[int, List[Dict[str, Any]]]:
        """Fetch posts/messages inside a specific AFree channel."""
        params: Dict[str, Any] = {}
        if self.user_id is not None and str(self.user_id).strip():
            params["userId"] = self.user_id
        resp = self.session.get(
            f"{BASE_URL}/api/channels/{channel_id}/messages",
            params=params,
            timeout=timeout,
        )
        st, data = _parse_json_response(resp)
        if st != 200:
            return st, []
        items = _extract_list(data, "posts", "messages")
        items.sort(key=_video_sort_key, reverse=True)
        return st, items

    def get_posts(
        self, start: int = 0, limit: int = 20, timeout: float = 20.0, newest_first: bool = True
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """Fetch feed posts for +1 star reactions; falls back to channel messages if /api/posts returns 404."""
        if self._posts_route_supported is not False:
            params: Dict[str, Any] = {"start": int(start), "limit": int(limit)}
            if self.user_id is not None and str(self.user_id).strip():
                params["userId"] = self.user_id
            resp = self.session.get(f"{BASE_URL}/api/posts", params=params, timeout=timeout)
            st, data = _parse_json_response(resp)
            if st == 200:
                self._posts_route_supported = True
                items = _extract_list(data, "posts")
                items.sort(key=_video_sort_key, reverse=bool(newest_first))
                return st, items
            if st not in (404, 410):
                return st, []
            self._posts_route_supported = False

        # Route /api/posts absente (404) : récupérer les posts depuis /api/channels/{id}/messages
        st_ch, channels = self.get_channels(start=start, limit=min(10, max(1, int(limit))))
        if st_ch != 200:
            return st_ch, []
        if not channels:
            return 200, []
        collected: List[Dict[str, Any]] = []
        seen_ids = set()
        target_cids = [ch.get("id") if ch.get("id") is not None else ch.get("_id") for ch in channels[:5]]
        target_cids = [cid for cid in target_cids if cid is not None]
        if not target_cids:
            return 200, []
        with ThreadPoolExecutor(max_workers=min(2, len(target_cids))) as pool:
            for st_m, msgs in pool.map(lambda cid: self.get_channel_posts(cid, timeout=timeout), target_cids):
                if st_m != 200:
                    continue
                for m in msgs:
                    pid = m.get("id") if m.get("id") is not None else m.get("_id")
                    if pid is None or str(pid) in seen_ids:
                        continue
                    seen_ids.add(str(pid))
                    collected.append(m)
        collected.sort(key=_video_sort_key, reverse=bool(newest_first))
        return 200, collected

    def has_user_reacted_post(self, post: Dict[str, Any]) -> bool:
        """Return True if current user already reacted to this post."""
        if not isinstance(post, dict):
            return False
        if post.get("userReaction") or post.get("isReacted") or post.get("reacted"):
            return True
        if self.user_id is not None and isinstance(post.get("reactions"), list):
            uid_str = str(self.user_id)
            for r in post["reactions"]:
                if isinstance(r, dict) and str(r.get("userId") or "") == uid_str:
                    return True
        return False

    def react_post(self, post_id: Any, emoji: str = "❤️", timeout: float = 15.0) -> Tuple[int, Dict[str, Any]]:
        """Send +1 star emoji reaction on a post."""
        resp = self.session.post(
            f"{BASE_URL}/api/posts/{post_id}/react",
            json={"userId": self.user_id, "emoji": emoji},
            timeout=timeout,
        )
        return _parse_json_response(resp)

    def is_following_user(self, target_user_id: Any, timeout: float = 15.0) -> bool:
        """Check GET /api/follow/status before following to prevent duplicate follow."""
        if self.user_id is None or target_user_id is None:
            return False
        resp = self.session.get(
            f"{BASE_URL}/api/follow/status",
            params={"followerId": self.user_id, "followingId": target_user_id},
            timeout=timeout,
        )
        st, data = _parse_json_response(resp)
        if st == 200 and isinstance(data, dict):
            return bool(data.get("isFollowing") or data.get("following"))
        return False

    def follow_user(self, target_user_id: Any, follow: bool = True, timeout: float = 15.0) -> Tuple[int, Dict[str, Any]]:
        """Send +5 star follow on a user."""
        resp = self.session.post(
            f"{BASE_URL}/api/follow",
            json={"followerId": self.user_id, "followingId": target_user_id, "follow": bool(follow)},
            timeout=timeout,
        )
        return _parse_json_response(resp)

    def get_channels(self, start: int = 0, limit: int = 20, timeout: float = 20.0) -> Tuple[int, List[Dict[str, Any]]]:
        """Fetch channels for +5 star channel follows."""
        params: Dict[str, Any] = {"start": int(start), "limit": int(limit)}
        if self.user_id is not None and str(self.user_id).strip():
            params["userId"] = self.user_id
        resp = self.session.get(f"{BASE_URL}/api/channels", params=params, timeout=timeout)
        st, data = _parse_json_response(resp)
        return st, (_extract_list(data, "channels") if st == 200 else [])

    def follow_channel(self, channel_id: Any, follow: bool = True, timeout: float = 15.0) -> Tuple[int, Dict[str, Any]]:
        """Send +5 star follow on a channel."""
        resp = self.session.post(
            f"{BASE_URL}/api/channels/follow",
            json={"userId": self.user_id, "channelId": channel_id, "follow": bool(follow)},
            timeout=timeout,
        )
        return _parse_json_response(resp)

    def get_stars(self, timeout: float = 15.0) -> Tuple[int, Dict[str, Any]]:
        if self.user_id is None:
            return 400, {"error": "userId manquant"}
        resp = self.session.get(f"{BASE_URL}/api/users/{self.user_id}/stars", timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {"error": resp.text}
        return resp.status_code, data

    def get_user_stats(self, timeout: float = 15.0) -> Tuple[int, Dict[str, Any]]:
        if self.user_id is None:
            return 400, {"error": "userId manquant"}
        resp = self.session.get(f"{BASE_URL}/api/userstats/{self.user_id}", timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {"error": resp.text}
        return resp.status_code, data

    def save_usdt_wallet(self, wallet: str, network: str = "TRC20", timeout: float = 15.0) -> Tuple[int, Any]:
        """Save USDT withdrawal address (TRC20 or ERC20) on AFree."""
        if self.user_id is None:
            return 400, {"error": "userId manquant"}
        net = (network or "TRC20").strip().upper()
        if net not in ("TRC20", "ERC20"):
            net = "TRC20"
        resp = self.session.post(
            f"{BASE_URL}/api/users/{self.user_id}/usdt-wallet",
            json={"usdt_wallet": (wallet or "").strip(), "usdt_network": net},
            timeout=timeout,
        )
        return _parse_json_response(resp)

    def request_withdrawal(
        self, wallet: str, network: str = "TRC20", amount_usdt: float = 50.0, timeout: float = 15.0
    ) -> Tuple[int, Any]:
        """Submit a USDT withdrawal request (minimum 50 USDT = 50,000 stars)."""
        if self.user_id is None:
            return 400, {"error": "userId manquant"}
        net = (network or "TRC20").strip().upper()
        if net not in ("TRC20", "ERC20"):
            net = "TRC20"
        resp = self.session.post(
            f"{BASE_URL}/api/users/{self.user_id}/withdrawals",
            json={
                "usdt_wallet": (wallet or "").strip(),
                "usdt_network": net,
                "usdt_amount": round(float(amount_usdt), 2),
            },
            timeout=timeout,
        )
        return _parse_json_response(resp)

    def get_withdrawals(self, timeout: float = 15.0) -> Tuple[int, Any]:
        """Fetch existing withdrawal requests for current user."""
        if self.user_id is None:
            return 400, {"error": "userId manquant"}
        resp = self.session.get(f"{BASE_URL}/api/users/{self.user_id}/withdrawals", timeout=timeout)
        return _parse_json_response(resp)
