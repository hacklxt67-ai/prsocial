import os
import base64
import hashlib
from typing import Tuple, Dict, Any
from database import get_db_connection
from services.task_engine import TaskDistributionEngine

class VerificationEngine:
    MIN_ACTION_SECONDS = 3.0
    REFERRAL_RATE = 0.10

    @classmethod
    def _validate_screenshot_proof(cls, proof_data: str) -> Tuple[bool, str]:
        """Valide une capture (base64 image PNG/JPG/WEBP ou hex hash >= 32 car.) et renvoie son empreinte SHA-256."""
        raw = (proof_data or "").strip()
        if raw.startswith("data:image/"):
            try:
                b64 = raw.split(",", 1)[1]
                img_bytes = base64.b64decode(b64, validate=True)
                is_img = (
                    img_bytes.startswith(b"\x89PNG\r\n\x1a\n")
                    or img_bytes.startswith(b"\xff\xd8\xff")
                    or (img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP")
                )
                if not is_img or len(img_bytes) < 512:
                    return False, ""
                return True, hashlib.sha256(img_bytes).hexdigest()
            except Exception:
                return False, ""
        if len(raw) < 32:
            return False, ""
        return True, hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def verify_execution(
        cls,
        execution_id: int,
        worker_id: int,
        proof_type: str = "api_check",
        proof_data: str = "",
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Soumet une preuve d'exécution (sans paiement automatique aveugle).
        Passe la tâche à 'submitted' pour revue humaine/annonceur/admin afin d'empêcher tout auto-paiement non vérifié.
        """
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            TaskDistributionEngine._expire_stale_claims(cur)

            exec_record = cur.execute("""
                SELECT te.*, c.reward_per_action, c.cost_per_action, c.status as campaign_status,
                       u.trust_score, u.is_banned
                FROM task_executions te
                JOIN campaigns c ON te.campaign_id = c.id
                JOIN users u ON te.worker_id = u.id
                WHERE te.id = ? AND te.worker_id = ?
            """, (execution_id, worker_id)).fetchone()

            if not exec_record:
                conn.rollback()
                return False, "Mission introuvable ou non attribuée.", {}
            if exec_record["is_banned"]:
                conn.rollback()
                return False, "Compte suspendu pour non-respect des règles.", {}
            if exec_record["status"] == "verified":
                conn.rollback()
                return True, "Cette mission a déjà été vérifiée et payée.", {"already_paid": True, "status": "verified"}
            if exec_record["status"] == "submitted":
                conn.rollback()
                return True, "Preuve déjà soumise, en attente de validation.", {"status": "submitted"}
            if exec_record["status"] != "claimed":
                conn.rollback()
                return False, f"Impossible de soumettre (statut actuel : {exec_record['status']}).", {}
            if exec_record["campaign_status"] != "active":
                conn.rollback()
                return False, "La campagne associée n'est plus active.", {}

            stored_proof = (proof_data or "").strip()
            if proof_type == "screenshot":
                ok_img, proof_hash = cls._validate_screenshot_proof(stored_proof)
                if not ok_img:
                    conn.rollback()
                    return False, "Preuve de capture d'écran invalide ou corrompue.", {}
                dup = cur.execute(
                    "SELECT id FROM task_executions WHERE proof_data = ? AND status IN ('submitted', 'verified') AND id != ?",
                    (proof_hash, execution_id)
                ).fetchone()
                if dup:
                    cur.execute(
                        "UPDATE task_executions SET status = 'rejected', rejection_reason = ?, fraud_score = 90.0 WHERE id = ?",
                        ("Capture dupliquée détectée.", execution_id)
                    )
                    cur.execute(
                        "INSERT INTO anti_fraud_logs (user_id, event_type, severity, details, ip_address) VALUES (?, 'duplicate_screenshot', 'high', ?, ?)",
                        (worker_id, f"Capture dupliquée avec mission #{dup['id']}", ip_address)
                    )
                    cur.execute("UPDATE users SET warning_strikes = warning_strikes + 1, trust_score = MAX(0.0, trust_score - 25.0) WHERE id = ?", (worker_id,))
                    conn.commit()
                    return False, "Preuve rejetée : capture d'écran dupliquée.", {"fraud_score": 90.0}
                stored_proof = proof_hash
            else:
                if not stored_proof:
                    stored_proof = f"submitted:{proof_type}"

            cur.execute("""
                UPDATE task_executions
                SET status = 'submitted', submitted_at = CURRENT_TIMESTAMP, proof_type = ?, proof_data = ?
                WHERE id = ? AND status = 'claimed'
            """, (proof_type, stored_proof, execution_id))
            if cur.rowcount != 1:
                conn.rollback()
                return False, "Conflit lors de la soumission.", {}

            conn.commit()
            return True, "Preuve soumise avec succès. En attente de vérification pour paiement.", {
                "status": "submitted",
                "execution_id": execution_id
            }
        except Exception as e:
            conn.rollback()
            return False, str(e), {}
        finally:
            conn.close()

    @classmethod
    def approve_execution_atomic(
        cls,
        execution_id: int,
        reviewer_id: int,
        is_admin: bool = False,
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Valide et paie une tâche de façon 100% atomique (BEGIN IMMEDIATE) :
        transition verified + décrément cost_per_action + crédit travailleur + commission parrain + audit.
        """
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")

            ex = cur.execute("""
                SELECT te.*, c.advertiser_id, c.reward_per_action, c.cost_per_action,
                       c.remaining_budget, c.completed_quantity, c.target_quantity, c.status as campaign_status
                FROM task_executions te
                JOIN campaigns c ON te.campaign_id = c.id
                WHERE te.id = ?
            """, (execution_id,)).fetchone()
            if not ex:
                conn.rollback()
                return False, "Exécution introuvable.", {}

            if not is_admin and ex["advertiser_id"] != reviewer_id:
                conn.rollback()
                return False, "Accès refusé : cette mission n'appartient pas à votre campagne.", {}

            if ex["status"] == "verified":
                conn.rollback()
                return False, "Mission déjà validée et payée.", {"already_paid": True}
            if ex["status"] != "submitted":
                conn.rollback()
                return False, f"Seule une mission soumise ('submitted') peut être approuvée (statut actuel : {ex['status']}).", {}

            if ex["campaign_status"] not in ("active", "paused", "cancelled"):
                conn.rollback()
                return False, f"Campagne non approuvable (statut : {ex['campaign_status']}).", {}

            cost = float(ex["cost_per_action"])
            reward = float(ex["reward_per_action"])
            camp_id = ex["campaign_id"]
            worker_id = ex["worker_id"]

            if float(ex["remaining_budget"]) < cost or int(ex["completed_quantity"]) >= int(ex["target_quantity"]):
                conn.rollback()
                return False, "Budget ou places de la campagne épuisés.", {}

            # 1. Verrouiller l'exécution -> verified (strictement depuis 'submitted')
            cur.execute("""
                UPDATE task_executions
                SET status = 'verified', verified_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'submitted'
            """, (execution_id,))
            if cur.rowcount != 1:
                conn.rollback()
                return False, "Conflit de validation concurrente.", {}

            # 2. Décrémenter budget (cost_per_action) et incrémenter complétions
            cur.execute("""
                UPDATE campaigns
                SET completed_quantity = completed_quantity + 1,
                    remaining_budget = ROUND(MAX(0.0, remaining_budget - ?), 6)
                WHERE id = ? AND remaining_budget >= ? AND completed_quantity < target_quantity
            """, (cost, camp_id, cost))
            if cur.rowcount != 1:
                conn.rollback()
                return False, "Impossible de décompter le budget de la campagne.", {}

            cur.execute("""
                UPDATE campaigns
                SET status = 'completed'
                WHERE id = ? AND (completed_quantity >= target_quantity OR remaining_budget < cost_per_action)
            """, (camp_id,))

            # 3. Créditer le travailleur + score de confiance
            w_row = cur.execute("SELECT balance, referred_by FROM users WHERE id = ?", (worker_id,)).fetchone()
            if not w_row:
                conn.rollback()
                return False, "Travailleur introuvable.", {}

            new_w_bal = round(float(w_row["balance"]) + reward, 6)
            cur.execute("UPDATE users SET balance = ?, trust_score = MIN(100.0, trust_score + 0.5) WHERE id = ?", (new_w_bal, worker_id))
            cur.execute("""
                INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description)
                VALUES (?, 'task_reward', ?, ?, 'completed', ?, ?)
            """, (worker_id, reward, new_w_bal, str(execution_id), f"Rémunération Mission #{execution_id}"))

            # 4. Commission parrain atomique dans la même transaction
            sponsor_id = w_row["referred_by"]
            if sponsor_id:
                commission = round(reward * cls.REFERRAL_RATE, 6)
                if commission > 0.000001:
                    s_row = cur.execute("SELECT balance FROM users WHERE id = ?", (sponsor_id,)).fetchone()
                    if s_row:
                        new_s_bal = round(float(s_row["balance"]) + commission, 6)
                        cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_s_bal, sponsor_id))
                        cur.execute("""
                            INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description)
                            VALUES (?, 'referral_commission', ?, ?, 'completed', ?, ?)
                        """, (sponsor_id, commission, new_s_bal, str(execution_id), f"Commission 10% Filleul #{worker_id} (Mission #{execution_id})"))

            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'task_execution_approved', 'task_execution', ?, ?, ?)
            """, (reviewer_id, execution_id, f"campaign={camp_id} worker={worker_id} reward={reward:.4f}", ip_address))

            conn.commit()
            return True, f"Mission #{execution_id} validée et payée (+${reward:.4f}).", {
                "reward": reward,
                "status": "verified",
                "execution_id": execution_id
            }
        except Exception as e:
            conn.rollback()
            return False, str(e), {}
        finally:
            conn.close()
