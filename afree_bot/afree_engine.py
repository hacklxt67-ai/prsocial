"""Isolated AFree account storage and background shorts-like worker (+1 star per short)."""

import json
import os
import random
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from afree_bot.afree_api import AFreeAPI, STARS_PER_USDT


def get_afree_data_dir() -> str:
    env_dir = os.environ.get("AFREE_DATA_DIR")
    if env_dir:
        os.makedirs(env_dir, exist_ok=True)
        return env_dir
    base = os.path.join(os.path.expanduser("~"), "afree_bot_data")
    os.makedirs(base, exist_ok=True)
    return base


def _accounts_dir() -> str:
    d = os.path.join(get_afree_data_dir(), "accounts")
    os.makedirs(d, exist_ok=True)
    return d


def load_afree_accounts() -> List[Dict[str, Any]]:
    root = _accounts_dir()
    out: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(root)):
        cfg_path = os.path.join(root, name, "config.json")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, encoding="utf-8") as f:
                    cfg = json.load(f)
                out.append({"name": name, "config_path": cfg_path, "config": cfg})
            except Exception:
                pass
    return out


def save_afree_account(name: str, cfg: Dict[str, Any]) -> str:
    safe_name = "".join(c for c in str(name or "") if c.isalnum() or c in ("-", "_")).strip()
    if not safe_name:
        raise ValueError("Nom de profil AFree invalide.")
    p_dir = os.path.join(_accounts_dir(), safe_name)
    os.makedirs(p_dir, exist_ok=True)
    cfg_path = os.path.join(p_dir, "config.json")
    tmp_path = cfg_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, cfg_path)
    return cfg_path


def delete_afree_account(name: str) -> bool:
    safe_name = "".join(c for c in str(name or "") if c.isalnum() or c in ("-", "_")).strip()
    if not safe_name:
        return False
    p_dir = os.path.join(_accounts_dir(), safe_name)
    if not os.path.isdir(p_dir):
        return False
    import shutil
    shutil.rmtree(p_dir, ignore_errors=False)
    return True


def _extract_stars_value(stars_data: Dict[str, Any]) -> Optional[float]:
    if not isinstance(stars_data, dict):
        return None
    for k in ("stars", "balance", "totalStars", "starCount", "availableStars"):
        val = stars_data.get(k)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                pass
    return None


ALL_EARN_ACTIONS = (
    "follow_channel",
    "follow_user",
    "comment",
    "like_short",
    "like_long",
    "react",
)

DEFAULT_COMMENTS = (
    "Super vidéo ! 🔥",
    "Très intéressant 👍",
    "J'adore ce contenu ✨",
    "Top qualité 👏",
    "Merci pour le partage !",
    "Incroyable 💯",
)

POST_REACTIONS = ("❤️", "🔥", "👍", "👏", "😍")


def _item_id(item: Dict[str, Any]) -> Any:
    if not isinstance(item, dict):
        return None
    for k in ("id", "_id", "videoId", "postId", "channelId"):
        if item.get(k) is not None:
            return item.get(k)
    return None


SPEED_PRESETS: Dict[str, tuple] = {
    "normal": (2.2, 3.8),
    "rapide": (1.2, 2.2),
    "turbo": (0.10, 0.22),
}


class AFreeWorkerManager:
    """Runs isolated per-account multi-action earning loops (+5★ & +1★) with duplicate protection."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.workers: Dict[str, Dict[str, Any]] = {}

    def status(self) -> Dict[str, Any]:
        with self.lock:
            now = time.time()
            out: Dict[str, Any] = {}
            for name, w in self.workers.items():
                elapsed_h = max((now - float(w.get("started_at") or now)) / 3600.0, 1.0 / 240.0)
                stars_sess = int(w.get("stars_session") or 0)
                out[name] = {
                    "running": bool(w.get("running")),
                    "likes_done": int(w.get("likes_done") or 0),
                    "actions_done": int(w.get("actions_done") or 0),
                    "stars_session": stars_sess,
                    "stars_per_hour": round(stars_sess / elapsed_h, 0) if stars_sess > 0 else 0,
                    "speed": w.get("speed") or "rapide",
                    "actions": list(w.get("actions") or []),
                    "stars": w.get("stars"),
                    "usdt": round(float(w["stars"]) / STARS_PER_USDT, 4) if isinstance(w.get("stars"), (int, float)) else None,
                    "logs": list(w.get("logs") or []),
                }
            return out

    def start(
        self,
        name: str,
        max_likes: int = 0,
        actions: Optional[List[str]] = None,
        speed: str = "rapide",
        sort_order: str = "newest",
    ) -> bool:
        accounts = {a["name"]: a for a in load_afree_accounts()}
        acc = accounts.get(name)
        if not acc:
            raise ValueError(f"Profil AFree [{name}] introuvable.")
        cfg = acc["config"]
        if not cfg.get("token") or not cfg.get("userId"):
            raise ValueError(f"Profil [{name}] non connecté (token/userId manquant).")

        selected_actions = [a for a in (actions or list(ALL_EARN_ACTIONS)) if a in ALL_EARN_ACTIONS]
        if not selected_actions:
            selected_actions = list(ALL_EARN_ACTIONS)
        speed_key = speed if speed in SPEED_PRESETS else "rapide"
        oldest_mode = (str(sort_order or "newest").strip().lower() == "oldest")

        with self.lock:
            existing = self.workers.get(name)
            if existing and existing.get("running"):
                return False
            stop_ev = threading.Event()
            state = {
                "running": True,
                "stop_event": stop_ev,
                "started_at": time.time(),
                "speed": speed_key,
                "likes_done": 0,
                "actions_done": 0,
                "stars_session": 0,
                "actions": selected_actions,
                "stars": cfg.get("last_stars"),
                "logs": deque(maxlen=250),
            }
            self.workers[name] = state

        def _log(msg: str) -> None:
            ts = time.strftime("%H:%M:%S")
            with self.lock:
                w = self.workers.get(name)
                if w:
                    w["logs"].append(f"[{ts}] {msg}")

        def _run() -> None:
            api = AFreeAPI(token=cfg.get("token", ""), user_id=cfg.get("userId"), proxy=cfg.get("proxy", ""))
            username = str(cfg.get("username") or cfg.get("phone") or f"user_{cfg.get('userId')}")
            enabled = set(selected_actions)
            seen_map: Dict[str, set] = {
                "liked_ids": set(str(x) for x in (cfg.get("liked_ids") or [])),
                "liked_long_ids": set(str(x) for x in (cfg.get("liked_long_ids") or [])),
                "commented_ids": set(str(x) for x in (cfg.get("commented_ids") or [])),
                "reacted_post_ids": set(str(x) for x in (cfg.get("reacted_post_ids") or [])),
                "followed_user_ids": set(str(x) for x in (cfg.get("followed_user_ids") or [])),
                "followed_channel_ids": set(str(x) for x in (cfg.get("followed_channel_ids") or [])),
            }
            d_min, d_max = SPEED_PRESETS[speed_key]
            likes_done = 0
            actions_done = 0
            stars_session = 0
            network_failures = 0
            comment_idx = 0
            dirty_saves = 0
            last_known_stars: Optional[float] = None
            zero_streak: Dict[str, int] = {}
            cooldown_until: Dict[str, float] = {}
            offsets = {"shorts": 0, "longs": 0, "posts": 0, "channels": 0}
            rate_limit_streak = 0
            feed_cache: Dict[str, tuple] = {}

            def _handle_rate_limit(action_key: Optional[str], label: str, res: Any = None) -> bool:
                """Exponential 429 backoff + endpoint cooldown so 429 never loops. Returns True if aborted."""
                nonlocal rate_limit_streak, d_min, d_max
                rate_limit_streak += 1
                retry_after = 0.0
                if isinstance(res, dict):
                    try:
                        retry_after = float(res.get("_retry_after") or res.get("retryAfter") or 0.0)
                    except (TypeError, ValueError):
                        retry_after = 0.0
                base_wait = min(180.0, 30.0 * (2 ** min(rate_limit_streak - 1, 2)))
                wait_s = max(base_wait, retry_after)
                d_min = min(5.0, max(2.0, d_min * 1.35))
                d_max = min(8.0, max(d_min + 1.0, d_max * 1.35))
                if action_key:
                    cooldown_until[action_key] = time.time() + max(90.0, wait_s + 30.0)
                _log(
                    f"HTTP 429 sur {label} (palier {rate_limit_streak}) — "
                    f"pause {wait_s:.0f}s, bascule autre méthode, cadence {d_min:.2f}-{d_max:.2f}s"
                )
                return stop_ev.wait(wait_s)

            def _get_live_stars(force_log: bool = False) -> Optional[float]:
                nonlocal last_known_stars
                try:
                    st_s, s_data = api.get_stars()
                except Exception:
                    return None
                if st_s == 200:
                    sv = _extract_stars_value(s_data)
                    if sv is not None:
                        last_known_stars = sv
                        with self.lock:
                            if name in self.workers:
                                self.workers[name]["stars"] = sv
                        cfg["last_stars"] = sv
                        if force_log:
                            _log(f"Solde vérifié : {sv:.0f} ★ ({sv / STARS_PER_USDT:.4f} USDT)")
                        return sv
                return None

            def _is_in_cooldown(action_key: str) -> bool:
                return time.time() < cooldown_until.get(action_key, 0.0)

            def _perform(
                action_key: str,
                label: str,
                target_id: Any,
                seen_key: str,
                call_fn: Any,
                count_as_like: bool = False,
            ) -> str:
                """Execute one earning request and count only verified real star gains."""
                nonlocal likes_done, actions_done, stars_session, network_failures, d_min, d_max, dirty_saves, rate_limit_streak
                if stop_ev.is_set() or _is_in_cooldown(action_key):
                    return "skip"
                if max_likes > 0 and actions_done >= max_likes:
                    _log(f"Objectif atteint ({actions_done} actions · +{stars_session} ★ réels).")
                    stop_ev.set()
                    return "abort"

                before_stars = last_known_stars if last_known_stars is not None else _get_live_stars()
                try:
                    st_code, res = call_fn()
                except (requests.ConnectionError, requests.Timeout) as exc:
                    network_failures += 1
                    pause = min(60.0, 2.0 ** min(network_failures, 6))
                    _log(f"Connexion interrompue ({label} #{target_id}) : {exc}. Pause {pause:.0f}s sans renvoi.")
                    stop_ev.wait(pause)
                    return "retry_later"
                network_failures = 0
                if st_code in (401, 403):
                    _log(f"Session/accès refusé sur {label} (HTTP {st_code}). Arrêt de protection.")
                    stop_ev.set()
                    return "abort"
                if st_code == 429:
                    if _handle_rate_limit(action_key, label, res):
                        return "abort"
                    return "skip"
                if st_code in (200, 201):
                    rate_limit_streak = 0
                    seen_map[seen_key].add(str(target_id))
                    cfg[seen_key] = list(seen_map[seen_key])[-2000:]

                    inline_stars = _extract_stars_value(res) if isinstance(res, dict) else None
                    after_stars = inline_stars if inline_stars is not None else _get_live_stars()
                    real_gain = 0
                    if before_stars is not None and after_stars is not None:
                        real_gain = max(0, int(round(after_stars - before_stars)))

                    if real_gain > 0:
                        zero_streak[action_key] = 0
                        actions_done += 1
                        stars_session += real_gain
                        if count_as_like:
                            likes_done += 1
                        with self.lock:
                            if name in self.workers:
                                self.workers[name]["likes_done"] = likes_done
                                self.workers[name]["actions_done"] = actions_done
                                self.workers[name]["stars_session"] = stars_session
                                self.workers[name]["stars"] = after_stars
                        cfg["last_stars"] = after_stars
                        _log(
                            f"✓ {label} #{target_id} (+{real_gain} ★) | "
                            f"Solde: {after_stars:.0f} ★ (+{stars_session})"
                        )
                        _maybe_auto_withdraw(after_stars)
                    else:
                        streak = zero_streak.get(action_key, 0) + 1
                        zero_streak[action_key] = streak
                        _log(f"{label} #{target_id} : +0 ★ réel (déjà validé ou plafond) — ignoré")
                        if streak >= 3:
                            cooldown_until[action_key] = time.time() + 600.0
                            zero_streak[action_key] = 0
                            _log(f"{label} suspendu 10 min (3× +0 ★) — passage aux autres méthodes.")
                    dirty_saves += 1
                    if dirty_saves >= 5:
                        dirty_saves = 0
                        save_afree_account(name, cfg)
                else:
                    err = res.get("error") if isinstance(res, dict) else str(res)
                    _log(f"Ignoré {label} #{target_id} (HTTP {st_code}): {err}")

                pause = random.uniform(d_min, d_max)
                if stop_ev.wait(pause):
                    return "abort"
                return "ok"

            last_withdraw_attempt = 0.0

            def _maybe_auto_withdraw(current_stars: Optional[float]) -> None:
                nonlocal last_withdraw_attempt, last_known_stars
                if not cfg.get("auto_withdraw_enabled") or current_stars is None:
                    return
                wallet = str(cfg.get("usdt_wallet") or "").strip()
                network = str(cfg.get("usdt_network") or "TRC20").strip().upper()
                if network not in ("TRC20", "ERC20"):
                    network = "TRC20"
                try:
                    min_usdt = max(50.0, float(cfg.get("withdraw_min_usdt") or 50.0))
                except (TypeError, ValueError):
                    min_usdt = 50.0
                required_stars = min_usdt * STARS_PER_USDT
                if current_stars < required_stars or len(wallet) < 20:
                    return
                now_w = time.time()
                if now_w - last_withdraw_attempt < 600.0:
                    return
                last_withdraw_attempt = now_w
                try:
                    api.save_usdt_wallet(wallet, network)
                    st_w, w_res = api.request_withdrawal(wallet, network, amount_usdt=min_usdt)
                    if st_w in (200, 201):
                        _log(f"💸 Retrait automatique envoyé : {min_usdt:.2f} USDT ({network}) → {wallet}")
                        cfg["last_withdraw_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        cfg["last_withdraw_amount"] = min_usdt
                        cfg["last_withdraw_network"] = network
                        save_afree_account(name, cfg)
                        last_known_stars = None
                    else:
                        err_w = w_res.get("error") if isinstance(w_res, dict) else str(w_res)
                        _log(f"Retrait automatique refusé (HTTP {st_w}) : {err_w}")
                except Exception as exc:
                    _log(f"Erreur retrait automatique ({network}) : {exc}")

            try:
                mode_lbl = "Plus anciennes d'abord (Janv. 2026+)" if oldest_mode else "Sniper Page 0 + Profondeur"
                _log(f"Mode [{speed_key.upper()}] ({d_min:.2f}-{d_max:.2f}s) · Tri : {mode_lbl} · Méthodes : {', '.join(selected_actions)}")
                init_stars = _get_live_stars(force_log=True)
                _maybe_auto_withdraw(init_stars)
                empty_page_streak = 0
                last_posts_fetch = 0.0
                deep_offsets = (
                    {"shorts": 0, "longs": 0, "posts": 0, "channels": 0}
                    if oldest_mode
                    else {"shorts": 25, "longs": 20, "posts": 50, "channels": 50}
                )

                while not stop_ev.is_set():
                    did_work = False
                    shorts: List[Dict[str, Any]] = []
                    longs: List[Dict[str, Any]] = []
                    posts: List[Dict[str, Any]] = []
                    channels: List[Dict[str, Any]] = []

                    try:
                        now_ts = time.time()
                        need_shorts = any(not _is_in_cooldown(m) for m in (enabled & {"like_short", "comment", "follow_user"}))
                        need_longs = any(not _is_in_cooldown(m) for m in (enabled & {"like_long", "comment", "follow_user"}))
                        need_posts = (
                            any(not _is_in_cooldown(m) for m in (enabled & {"react", "follow_user"}))
                            and (now_ts - last_posts_fetch >= 20.0)
                        )
                        need_channels = ("follow_channel" in enabled and not _is_in_cooldown("follow_channel"))

                        # En mode "oldest", balayage continu vers l'avant (0 -> 25 -> 50 ... -> 5000) ;
                        # en mode "newest", alternance Sniper Page 0 + Chasse Profonde.
                        use_deep = True if oldest_mode else (empty_page_streak > 0 and empty_page_streak % 2 == 0)
                        short_start = deep_offsets["shorts"] if use_deep else 0
                        long_start = deep_offsets["longs"] if use_deep else 0
                        post_start = deep_offsets["posts"] if use_deep else 0
                        chan_start = deep_offsets["channels"] if use_deep else 0

                        only_like_shorts = (
                            "like_short" in enabled
                            and not _is_in_cooldown("like_short")
                            and ("comment" not in enabled or _is_in_cooldown("comment"))
                            and ("follow_user" not in enabled or _is_in_cooldown("follow_user"))
                        )
                        only_like_longs = (
                            "like_long" in enabled
                            and not _is_in_cooldown("like_long")
                            and ("comment" not in enabled or _is_in_cooldown("comment"))
                            and ("follow_user" not in enabled or _is_in_cooldown("follow_user"))
                        )

                        short_pages = 4 if oldest_mode else 1
                        short_limit = 50 if oldest_mode else 25
                        long_pages = 4 if oldest_mode else 1
                        long_limit = 50 if oldest_mode else 20
                        step_s = short_pages * short_limit
                        step_l = long_pages * long_limit

                        def _fetch_shorts():
                            return api.get_newest_shorts(
                                pages=short_pages,
                                limit=short_limit,
                                exclude_liked=only_like_shorts,
                                exclude_own=True,
                                start_offset=short_start,
                                newest_first=not oldest_mode,
                            )

                        def _fetch_longs():
                            return api.get_newest_longvideos(
                                pages=long_pages,
                                limit=long_limit,
                                exclude_liked=only_like_longs,
                                exclude_own=True,
                                start_offset=long_start,
                                newest_first=not oldest_mode,
                            )

                        def _fetch_posts():
                            return api.get_posts(start=post_start, limit=50, newest_first=not oldest_mode)

                        def _fetch_channels():
                            return api.get_channels(start=chan_start, limit=50)

                        max_deep = 5000 if oldest_mode else 1500
                        base_deep_s = 0 if oldest_mode else 25
                        base_deep_l = 0 if oldest_mode else 20
                        base_deep_p = 0 if oldest_mode else 50

                        def _safe_call(fn, label_feed: str):
                            for attempt in range(2):
                                try:
                                    return fn()
                                except (requests.ConnectionError, requests.Timeout) as exc:
                                    try:
                                        api.session.close()
                                    except Exception:
                                        pass
                                    if attempt == 0:
                                        continue
                                    _log(f"Délai réseau sur {label_feed} — ignoré pour ce cycle ({exc.__class__.__name__}).")
                                    return None

                        rate_limited = False
                        auth_failed = False
                        all_timed_out = True
                        if True:
                            res_s = _safe_call(_fetch_shorts, "shorts") if need_shorts else None
                            res_l = _safe_call(_fetch_longs, "vidéos longues") if (need_longs and not auth_failed) else None
                            res_p = _safe_call(_fetch_posts, "posts") if (need_posts and not auth_failed) else None
                            res_ch = _safe_call(_fetch_channels, "chaînes") if (need_channels and not auth_failed) else None
                            if need_shorts:
                                if res_s is not None:
                                    all_timed_out = False
                                    st_v, shorts = res_s
                                    if st_v in (401, 403):
                                        _log(f"Session refusée (HTTP {st_v}). Reconnectez ce compte.")
                                        auth_failed = True
                                    elif st_v == 429:
                                        if _handle_rate_limit(None, "lecture shorts"):
                                            auth_failed = True
                                        else:
                                            rate_limited = True
                                    offsets["shorts"] = short_start
                                    if use_deep:
                                        raw_s = int(getattr(api, "last_raw_counts", {}).get("shorts", len(shorts)))
                                        deep_offsets["shorts"] = base_deep_s if (raw_s == 0 or deep_offsets["shorts"] + step_s >= max_deep) else deep_offsets["shorts"] + step_s
                            if not auth_failed and not rate_limited and need_longs:
                                if res_l is not None:
                                    all_timed_out = False
                                    st_l, longs = res_l
                                    if st_l == 429:
                                        if _handle_rate_limit(None, "lecture vidéos longues"):
                                            auth_failed = True
                                        else:
                                            rate_limited = True
                                    offsets["longs"] = long_start
                                    if use_deep:
                                        raw_l = int(getattr(api, "last_raw_counts", {}).get("longs", len(longs)))
                                        deep_offsets["longs"] = base_deep_l if (raw_l == 0 or deep_offsets["longs"] + step_l >= max_deep) else deep_offsets["longs"] + step_l
                            if not auth_failed and not rate_limited and need_posts:
                                if res_p is not None:
                                    all_timed_out = False
                                    st_p, posts = res_p
                                    last_posts_fetch = time.time() if not posts else 0.0
                                    if st_p == 429:
                                        if _handle_rate_limit(None, "lecture posts"):
                                            auth_failed = True
                                        else:
                                            rate_limited = True
                                    elif st_p == 404 or st_p == 410:
                                        cooldown_until["react"] = time.time() + 300.0
                                        _log(f"Posts AFree indisponibles (HTTP {st_p}) — Réaction post en pause 5 min.")
                                    elif st_p != 200:
                                        _log(f"Lecture posts impossible (HTTP {st_p}).")
                                    offsets["posts"] = post_start
                                    if use_deep:
                                        deep_offsets["posts"] = base_deep_p if (not posts or deep_offsets["posts"] + 50 >= max_deep) else deep_offsets["posts"] + 50
                            if not auth_failed and not rate_limited and need_channels:
                                if res_ch is not None:
                                    all_timed_out = False
                                    st_ch, channels = res_ch
                                    if st_ch == 429:
                                        if _handle_rate_limit("follow_channel", "lecture chaînes"):
                                            auth_failed = True
                                    elif st_ch in (404, 410):
                                        cooldown_until["follow_channel"] = time.time() + 300.0
                                        _log(f"Chaînes AFree indisponibles (HTTP {st_ch}) — Abo chaîne en pause 5 min.")
                                    offsets["channels"] = chan_start
                                    if use_deep:
                                        deep_offsets["channels"] = base_deep_p if (not channels or deep_offsets["channels"] + 50 >= max_deep) else deep_offsets["channels"] + 50
                        if auth_failed:
                            break
                        if rate_limited:
                            continue
                        if all_timed_out and (need_shorts or need_longs or need_posts or need_channels):
                            raise requests.Timeout("Tous les flux AFree ont expiré (timeout)")
                    except (requests.ConnectionError, requests.Timeout) as exc:
                        network_failures += 1
                        try:
                            api.session.close()
                        except Exception:
                            pass
                        pause = min(8.0, 2.0 * network_failures)
                        _log(f"Réseau instable ({exc.__class__.__name__}) — reconnexion propre dans {pause:.0f}s.")
                        if stop_ev.wait(pause):
                            break
                        continue
                    network_failures = 0

                    # 1) PRIORITÉ ABSOLUE : +1★ J'aime vidéos courtes
                    if "like_short" in enabled and not _is_in_cooldown("like_short") and not stop_ev.is_set():
                        done_ls = 0
                        max_batch_ls = 200 if oldest_mode else 25
                        for v in shorts:
                            if done_ls >= max_batch_ls or _is_in_cooldown("like_short") or stop_ev.is_set():
                                break
                            vid = _item_id(v)
                            if vid is None or str(vid) in seen_map["liked_ids"]:
                                continue
                            if bool(v.get("isLiked") or v.get("liked")):
                                seen_map["liked_ids"].add(str(vid))
                                continue
                            did_work = True
                            done_ls += 1
                            status = _perform(
                                "like_short",
                                "J'aime short",
                                vid,
                                "liked_ids",
                                lambda vid=vid: api.like_short(vid),
                                count_as_like=True,
                            )
                            if status in ("abort", "retry_later"):
                                break

                    # 2) PRIORITÉ ABSOLUE : +1★ J'aime vidéos longues
                    if "like_long" in enabled and not _is_in_cooldown("like_long") and not stop_ev.is_set():
                        done_ll = 0
                        max_batch_ll = 200 if oldest_mode else 20
                        for v in longs:
                            if done_ll >= max_batch_ll or _is_in_cooldown("like_long") or stop_ev.is_set():
                                break
                            vid = _item_id(v)
                            if vid is None or str(vid) in seen_map["liked_long_ids"]:
                                continue
                            if bool(v.get("isLiked") or v.get("liked")):
                                seen_map["liked_long_ids"].add(str(vid))
                                continue
                            did_work = True
                            done_ll += 1
                            status = _perform(
                                "like_long",
                                "J'aime vidéo longue",
                                vid,
                                "liked_long_ids",
                                lambda vid=vid: api.like_longvideo(vid),
                                count_as_like=True,
                            )
                            if status in ("abort", "retry_later"):
                                break

                    # 3) +1★ Réactions sur posts
                    if "react" in enabled and not _is_in_cooldown("react") and not stop_ev.is_set():
                        done_r = 0
                        for p in posts:
                            if done_r >= 20 or _is_in_cooldown("react") or stop_ev.is_set():
                                break
                            pid = _item_id(p)
                            owner = p.get("userId") or p.get("authorId")
                            if pid is None or (owner is not None and str(owner) == str(cfg.get("userId"))):
                                continue
                            if str(pid) in seen_map["reacted_post_ids"]:
                                continue
                            if api.has_user_reacted_post(p):
                                seen_map["reacted_post_ids"].add(str(pid))
                                continue
                            did_work = True
                            done_r += 1
                            emoji = random.choice(POST_REACTIONS)
                            status = _perform(
                                "react",
                                "Réaction post",
                                pid,
                                "reacted_post_ids",
                                lambda pid=pid, emoji=emoji: api.react_post(pid, emoji=emoji),
                            )
                            if status in ("abort", "retry_later"):
                                break

                    # 4) +5★ Abonnement chaîne
                    if "follow_channel" in enabled and not _is_in_cooldown("follow_channel") and not stop_ev.is_set():
                        done_ch = 0
                        for ch in channels:
                            if done_ch >= 15 or _is_in_cooldown("follow_channel") or stop_ev.is_set():
                                break
                            cid = _item_id(ch)
                            owner = ch.get("userId") or ch.get("ownerId") or ch.get("creatorId")
                            if cid is None or (owner is not None and str(owner) == str(cfg.get("userId"))):
                                continue
                            if str(cid) in seen_map["followed_channel_ids"]:
                                continue
                            if bool(ch.get("isFollowing") or ch.get("following") or ch.get("isSubscribed") or ch.get("subscribed") or ch.get("isFollowed")):
                                seen_map["followed_channel_ids"].add(str(cid))
                                continue
                            did_work = True
                            done_ch += 1
                            status = _perform(
                                "follow_channel",
                                "Abonnement chaîne",
                                cid,
                                "followed_channel_ids",
                                lambda cid=cid: api.follow_channel(cid, follow=True),
                            )
                            if status in ("abort", "retry_later"):
                                break

                    # 5) +5★ Abonnement utilisateur (vérification stricte GET /api/follow/status)
                    if "follow_user" in enabled and not _is_in_cooldown("follow_user") and not stop_ev.is_set():
                        candidate_uids: List[Any] = []
                        seen_cand = set()
                        for src in (*shorts, *longs, *posts):
                            uid = src.get("userId") or src.get("authorId")
                            if uid is None or str(uid) == str(cfg.get("userId")):
                                continue
                            if str(uid) in seen_map["followed_user_ids"] or str(uid) in seen_cand:
                                continue
                            if bool(src.get("isFollowing") or src.get("following")):
                                seen_map["followed_user_ids"].add(str(uid))
                                continue
                            seen_cand.add(str(uid))
                            candidate_uids.append(uid)
                        done_u = 0
                        checked_u = 0
                        for uid in candidate_uids:
                            if done_u >= 15 or checked_u >= 12 or _is_in_cooldown("follow_user") or stop_ev.is_set():
                                break
                            checked_u += 1
                            try:
                                if api.is_following_user(uid):
                                    seen_map["followed_user_ids"].add(str(uid))
                                    continue
                            except Exception:
                                pass
                            did_work = True
                            done_u += 1
                            status = _perform(
                                "follow_user",
                                "Abonnement utilisateur",
                                uid,
                                "followed_user_ids",
                                lambda uid=uid: api.follow_user(uid, follow=True),
                            )
                            if status in ("abort", "retry_later"):
                                break

                    # 6) +5★ Commentaires (vérification stricte GET /comments avant envoi)
                    if "comment" in enabled and not _is_in_cooldown("comment") and not stop_ev.is_set():
                        comment_targets = [(v, False) for v in shorts] + [(v, True) for v in longs]
                        done_c = 0
                        checked_c = 0
                        for v, is_long in comment_targets:
                            if done_c >= 12 or checked_c >= 12 or _is_in_cooldown("comment") or stop_ev.is_set():
                                break
                            vid = _item_id(v)
                            c_key = f"{'L' if is_long else 'S'}:{vid}"
                            if vid is None or c_key in seen_map["commented_ids"] or str(vid) in seen_map["commented_ids"]:
                                continue
                            checked_c += 1
                            try:
                                if api.has_user_commented(vid, is_long=is_long):
                                    seen_map["commented_ids"].add(c_key)
                                    continue
                            except Exception:
                                pass
                            did_work = True
                            done_c += 1
                            text = DEFAULT_COMMENTS[comment_idx % len(DEFAULT_COMMENTS)]
                            comment_idx += 1
                            status = _perform(
                                "comment",
                                "Commentaire",
                                c_key,
                                "commented_ids",
                                lambda vid=vid, text=text, is_long=is_long: api.comment_video(
                                    vid, text, username=username, is_long=is_long
                                ),
                            )
                            if status in ("abort", "retry_later"):
                                break

                    if did_work:
                        empty_page_streak = 0
                    elif not stop_ev.is_set():
                        empty_page_streak = locals().get("empty_page_streak", 0) + 1
                        active_methods = [m for m in enabled if not _is_in_cooldown(m)]
                        if not active_methods:
                            soonest = min((max(1.0, cooldown_until.get(m, 0.0) - time.time()) for m in enabled), default=15.0)
                            wait_s = min(30.0, max(4.0, soonest))
                            _log(f"Toutes les méthodes sont en pause (cooldown) — reprise dans {wait_s:.0f}s...")
                        elif oldest_mode:
                            wait_s = 0.15
                            if empty_page_streak % 25 == 0:
                                _log(f"Exploration anciennes tâches (shorts={deep_offsets['shorts']}/{max_deep}, longs={deep_offsets['longs']}/{max_deep})...")
                        elif empty_page_streak % 2 == 0:
                            wait_s = 0.3
                            if empty_page_streak % 26 == 0:
                                _log(
                                    f"Chasse profonde (shorts={deep_offsets['shorts']}/1500, longs={deep_offsets['longs']}/1500)..."
                                )
                        else:
                            wait_s = 0.8
                            if empty_page_streak == 1 or empty_page_streak % 25 == 0:
                                _log("Veille Page 0 en cours...")
                        if stop_ev.wait(wait_s):
                            break
            except Exception as exc:
                _log(f"Erreur worker : {exc}")
            finally:
                try:
                    save_afree_account(name, cfg)
                except Exception:
                    pass
                with self.lock:
                    if name in self.workers:
                        self.workers[name]["running"] = False
                _log("Worker AFree arrêté.")

        t = threading.Thread(target=_run, name=f"afree-worker-{name}", daemon=True)
        t.start()
        return True

    def stop(self, name: str) -> bool:
        with self.lock:
            w = self.workers.get(name)
            if not w or not w.get("running"):
                return False
            w["stop_event"].set()
            return True

    def stop_all(self) -> List[str]:
        stopped: List[str] = []
        with self.lock:
            for name, w in self.workers.items():
                if w.get("running"):
                    w["stop_event"].set()
                    stopped.append(name)
        return stopped


afree_worker_mgr = AFreeWorkerManager()
