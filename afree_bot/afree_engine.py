"""Isolated AFree account storage and background shorts-like worker (+1 star per short)."""

import json
import os
import random
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional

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
    "turbo": (0.55, 1.0),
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
                            f"{label} #{target_id} (+{real_gain} ★ réels) · "
                            f"Solde : {after_stars:.0f} ★ · Session : {actions_done} (+{stars_session} ★)"
                        )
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

            try:
                _log(f"Mode [{speed_key.upper()}] ({d_min:.2f}-{d_max:.2f}s) · Méthodes : {', '.join(selected_actions)}")
                _get_live_stars(force_log=True)
                empty_page_streak = 0

                while not stop_ev.is_set():
                    did_work = False
                    shorts: List[Dict[str, Any]] = []
                    longs: List[Dict[str, Any]] = []
                    posts: List[Dict[str, Any]] = []

                    try:
                        now_ts = time.time()
                        need_shorts = any(not _is_in_cooldown(m) for m in (enabled & {"like_short", "comment", "follow_user"}))
                        need_longs = any(not _is_in_cooldown(m) for m in (enabled & {"like_long", "comment", "follow_user"}))
                        need_posts = any(not _is_in_cooldown(m) for m in (enabled & {"react", "follow_user"}))
                        MAX_SHORT_OFFSET = 500
                        MAX_LONG_OFFSET = 400
                        MAX_FEED_OFFSET = 300
                        # Toujours re-scanner start=0 régulièrement pour capter immédiatement les nouvelles tâches
                        if empty_page_streak > 0 and empty_page_streak % 4 == 0:
                            offsets["shorts"] = 0
                            offsets["longs"] = 0
                            offsets["posts"] = 0
                            offsets["channels"] = 0
                        only_like_shorts = (
                            "like_short" in enabled
                            and not _is_in_cooldown("like_short")
                            and _is_in_cooldown("comment")
                            and _is_in_cooldown("follow_user")
                        )
                        only_like_longs = (
                            "like_long" in enabled
                            and not _is_in_cooldown("like_long")
                            and _is_in_cooldown("comment")
                            and _is_in_cooldown("follow_user")
                        )
                        if need_shorts:
                            if offsets["shorts"] >= MAX_SHORT_OFFSET:
                                offsets["shorts"] = 0
                            st_v, shorts = api.get_newest_shorts(
                                pages=2,
                                limit=25,
                                exclude_liked=only_like_shorts,
                                exclude_own=True,
                                start_offset=offsets["shorts"],
                            )
                            if st_v in (401, 403):
                                _log(f"Session refusée (HTTP {st_v}). Reconnectez ce compte.")
                                break
                            if st_v == 429:
                                if _handle_rate_limit(None, "lecture shorts"):
                                    break
                                continue
                            if not shorts:
                                offsets["shorts"] = 0
                            else:
                                next_off = offsets["shorts"] + len(shorts)
                                offsets["shorts"] = 0 if next_off >= MAX_SHORT_OFFSET else next_off
                        if need_longs:
                            if offsets["longs"] >= MAX_LONG_OFFSET:
                                offsets["longs"] = 0
                            st_l, longs = api.get_newest_longvideos(
                                pages=2,
                                limit=20,
                                exclude_liked=only_like_longs,
                                exclude_own=True,
                                start_offset=offsets["longs"],
                            )
                            if st_l == 429:
                                if _handle_rate_limit(None, "lecture vidéos longues"):
                                    break
                                continue
                            if not longs:
                                offsets["longs"] = 0
                            else:
                                next_off = offsets["longs"] + len(longs)
                                offsets["longs"] = 0 if next_off >= MAX_LONG_OFFSET else next_off
                        if need_posts:
                            if offsets["posts"] >= MAX_FEED_OFFSET:
                                offsets["posts"] = 0
                            cached_p = feed_cache.get("posts")
                            if cached_p and now_ts - cached_p[0] < 60.0:
                                posts = cached_p[1]
                            else:
                                st_p, posts = api.get_posts(start=offsets["posts"], limit=50)
                                if st_p == 429:
                                    if _handle_rate_limit(None, "lecture posts"):
                                        break
                                    continue
                                if st_p == 200:
                                    feed_cache["posts"] = (now_ts, posts)
                                    if not posts:
                                        offsets["posts"] = 0
                                    else:
                                        next_off = offsets["posts"] + len(posts)
                                        offsets["posts"] = 0 if next_off >= MAX_FEED_OFFSET else next_off
                    except (requests.ConnectionError, requests.Timeout) as exc:
                        network_failures += 1
                        pause = min(60.0, 2.0 ** min(network_failures, 6))
                        _log(f"Réseau indisponible : {exc}. Nouvelle tentative dans {pause:.0f}s.")
                        if stop_ev.wait(pause):
                            break
                        continue
                    network_failures = 0

                    # 1) +5★ Abonnement chaîne (cache 60s + cooldown 429/0★)
                    if "follow_channel" in enabled and not _is_in_cooldown("follow_channel") and not stop_ev.is_set():
                        cached_c = feed_cache.get("channels")
                        if cached_c and time.time() - cached_c[0] < 60.0:
                            st_ch, channels = 200, cached_c[1]
                        else:
                            try:
                                st_ch, channels = api.get_channels(start=offsets["channels"], limit=50)
                            except (requests.ConnectionError, requests.Timeout):
                                channels = []
                                st_ch = 0
                            if st_ch == 429:
                                if _handle_rate_limit("follow_channel", "lecture chaînes"):
                                    break
                            elif st_ch == 200:
                                feed_cache["channels"] = (time.time(), channels)
                                if not channels:
                                    offsets["channels"] = 0
                                else:
                                    next_ch = offsets["channels"] + len(channels)
                                    offsets["channels"] = 0 if next_ch >= 300 else next_ch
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

                    # 2) +5★ Abonnement utilisateur (vérification stricte GET /api/follow/status)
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

                    # 3) +5★ Commentaires (vérification stricte GET /comments avant envoi)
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

                    # 4) +1★ J'aime vidéos courtes
                    if "like_short" in enabled and not _is_in_cooldown("like_short") and not stop_ev.is_set():
                        done_ls = 0
                        for v in shorts:
                            if done_ls >= 25 or _is_in_cooldown("like_short") or stop_ev.is_set():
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

                    # 5) +1★ J'aime vidéos longues
                    if "like_long" in enabled and not _is_in_cooldown("like_long") and not stop_ev.is_set():
                        done_ll = 0
                        for v in longs:
                            if done_ll >= 15 or _is_in_cooldown("like_long") or stop_ev.is_set():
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

                    # 6) +1★ Réactions sur posts (vérification stricte reactions)
                    if "react" in enabled and not _is_in_cooldown("react") and not stop_ev.is_set():
                        done_r = 0
                        for p in posts:
                            if done_r >= 15 or _is_in_cooldown("react") or stop_ev.is_set():
                                break
                            pid = _item_id(p)
                            if pid is None or str(pid) in seen_map["reacted_post_ids"]:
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

                    if did_work:
                        empty_page_streak = 0
                    elif not stop_ev.is_set():
                        empty_page_streak = locals().get("empty_page_streak", 0) + 1
                        feed_cache.pop("posts", None)
                        feed_cache.pop("channels", None)
                        active_methods = [m for m in enabled if not _is_in_cooldown(m)]
                        if not active_methods:
                            soonest = min((max(1.0, cooldown_until.get(m, 0.0) - time.time()) for m in enabled), default=15.0)
                            wait_s = min(30.0, max(4.0, soonest))
                            _log(f"Toutes les méthodes sont en pause (cooldown) — reprise dans {wait_s:.0f}s...")
                        else:
                            if empty_page_streak % 4 == 0:
                                wait_s = 4.0
                                _log(
                                    f"Retour page 0 (nouvelles tâches · pause {wait_s:.0f}s)..."
                                )
                            else:
                                wait_s = 0.4
                                _log(
                                    f"Saut rapide page suivante "
                                    f"(shorts={offsets['shorts']}/500, longs={offsets['longs']}/400, posts={offsets['posts']}/300)..."
                                )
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
