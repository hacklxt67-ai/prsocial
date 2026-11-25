import sqlite3
from typing import Optional, Dict, Any, Tuple
from database import get_db_connection, query_one, execute_commit

class WalletService:
    REFERRAL_RATE = 0.10  # 10% de commission parrainage à vie

    @classmethod
    def credit_user(cls, user_id: int, amount: float, tx_type: str, description: str, reference_id: str = "") -> bool:
        """Crédite le solde d'un utilisateur de manière atomique avec inscription au grand livre."""
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute("SELECT balance FROM users WHERE id = ?", (user_id,))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return False

            old_balance = float(row["balance"])
            new_balance = round(old_balance + amount, 6)

            cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_balance, user_id))
            cur.execute("""
                INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description)
                VALUES (?, ?, ?, ?, 'completed', ?, ?)
            """, (user_id, tx_type, amount, new_balance, reference_id, description))

            conn.commit()
            return True
        except Exception as e:
            print(f"[!] ERREUR CREDIT_USER: {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

    @classmethod
    def debit_user(cls, user_id: int, amount: float, tx_type: str, description: str, reference_id: str = "") -> bool:
        """Débite le solde d'un utilisateur sous réserve de fonds suffisants."""
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute("SELECT balance FROM users WHERE id = ?", (user_id,))
            row = cur.fetchone()
            if not row or float(row["balance"]) < amount:
                conn.rollback()
                return False

            old_balance = float(row["balance"])
            new_balance = round(old_balance - amount, 6)

            cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_balance, user_id))
            cur.execute("""
                INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description)
                VALUES (?, ?, ?, ?, 'completed', ?, ?)
            """, (user_id, tx_type, -amount, new_balance, reference_id, description))

            conn.commit()
            return True
        except Exception as e:
            print(f"[!] ERREUR DEBIT_USER: {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

    @classmethod
    def process_task_reward(cls, worker_id: int, reward: float, task_id: int) -> bool:
        """Distribue la rémunération au travailleur et calcule la commission du parrain."""
        success = cls.credit_user(
            user_id=worker_id,
            amount=reward,
            tx_type="task_reward",
            description=f"Rémunération Mission #{task_id}",
            reference_id=str(task_id)
        )
        if not success:
            return False

        user = query_one("SELECT referred_by FROM users WHERE id = ?", (worker_id,))
        if user and user["referred_by"]:
            sponsor_id = user["referred_by"]
            commission = round(reward * cls.REFERRAL_RATE, 6)
            if commission > 0.000001:
                cls.credit_user(
                    user_id=sponsor_id,
                    amount=commission,
                    tx_type="referral_commission",
                    description=f"Commission 10% Filleul #{worker_id} (Mission #{task_id})",
                    reference_id=str(task_id)
                )

        return True

    @classmethod
    def create_campaign_atomic(
        cls,
        advertiser_id: int,
        title: str,
        description: str,
        platform: str,
        action_type: str,
        target_url: str,
        reward_per_action: float,
        cost_per_action: float,
        target_quantity: int,
        total_budget: float,
    ) -> Tuple[bool, Optional[int], str]:
        """Crée la campagne, débite l'annonceur et journalise la transaction en une seule transaction atomique."""
        if total_budget <= 0 or target_quantity <= 0 or reward_per_action <= 0:
            return False, None, "Paramètres budgétaires invalides."
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute("SELECT balance FROM users WHERE id = ?", (advertiser_id,))
            row = cur.fetchone()
            if not row or float(row["balance"]) < total_budget:
                conn.rollback()
                return False, None, f"Solde insuffisant. Budget requis : ${total_budget:.4f}"

            new_balance = round(float(row["balance"]) - total_budget, 6)
            cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_balance, advertiser_id))
            cur.execute("""
                INSERT INTO campaigns (advertiser_id, title, description, platform, action_type, target_url, reward_per_action, cost_per_action, target_quantity, total_budget, remaining_budget, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')
            """, (advertiser_id, title, description, platform, action_type, target_url, reward_per_action, cost_per_action, target_quantity, total_budget, total_budget))
            camp_id = cur.lastrowid

            cur.execute("""
                INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description)
                VALUES (?, 'campaign_funding', ?, ?, 'completed', ?, ?)
            """, (advertiser_id, -total_budget, new_balance, f"camp:{camp_id}", f"Financement Campagne #{camp_id} : {title} ({target_quantity} actions)"))

            conn.commit()
            return True, camp_id, "Campagne créée et déployée avec succès !"
        except Exception as e:
            conn.rollback()
            return False, None, f"Erreur atomique création campagne : {e}"
        finally:
            conn.close()

    @classmethod
    def cancel_campaign_atomic(
        cls,
        campaign_id: int,
        actor_id: int,
        is_admin: bool = False,
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, int, float, str]:
        """Annule une campagne (active/paused), abandonne les claims en cours et rembourse le budget non consommé atomiquement."""
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            camp = cur.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if not camp:
                conn.rollback()
                return False, 404, 0.0, "Campagne introuvable."
            if not is_admin and camp["advertiser_id"] != actor_id:
                conn.rollback()
                return False, 403, 0.0, "Accès refusé : cette campagne ne vous appartient pas."
            if camp["status"] not in ("active", "paused"):
                conn.rollback()
                return False, 400, 0.0, f"Impossible d'annuler une campagne au statut '{camp['status']}'."

            # Abandonner les tâches simplement réservées ('claimed')
            cur.execute("""
                UPDATE task_executions
                SET status = 'abandoned',
                    rejection_reason = 'Campagne annulée par l annonceur'
                WHERE campaign_id = ? AND status = 'claimed'
            """, (campaign_id,))

            # Réserver le budget nécessaire pour les tâches déjà soumises ('submitted')
            submitted_cnt = cur.execute(
                "SELECT COUNT(*) FROM task_executions WHERE campaign_id = ? AND status = 'submitted'",
                (campaign_id,)
            ).fetchone()[0]
            reserved = round(float(submitted_cnt) * float(camp["cost_per_action"]), 6)
            rem = float(camp["remaining_budget"])
            refund = max(0.0, round(rem - reserved, 6))

            cur.execute(
                "UPDATE campaigns SET status = 'cancelled', remaining_budget = ? WHERE id = ? AND status IN ('active', 'paused')",
                (min(rem, reserved), campaign_id)
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, 400, 0.0, "Conflit lors de l'annulation."

            if refund > 0.0:
                adv = cur.execute("SELECT balance FROM users WHERE id = ?", (camp["advertiser_id"],)).fetchone()
                if adv:
                    new_bal = round(float(adv["balance"]) + refund, 6)
                    cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, camp["advertiser_id"]))
                    cur.execute("""
                        INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description)
                        VALUES (?, 'campaign_refund', ?, ?, 'completed', ?, ?)
                    """, (camp["advertiser_id"], refund, new_bal, f"camp:{campaign_id}", f"Remboursement annulation Campagne #{campaign_id}"))

            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'campaign_cancelled', 'campaign', ?, ?, ?)
            """, (actor_id, campaign_id, f"refund={refund:.4f} submitted_reserved={reserved:.4f}", ip_address))

            conn.commit()
            return True, 200, refund, f"Campagne #{campaign_id} annulée. Remboursement : ${refund:.4f}."
        except Exception as e:
            conn.rollback()
            return False, 500, 0.0, str(e)
        finally:
            conn.close()

    @classmethod
    def create_pending_deposit(cls, user_id: int, amount: float, payment_method: str, reference_id: str, currency: str = "USD") -> Optional[int]:
        """Enregistre une intention de dépôt en attente de confirmation prestataire/admin (sans créditer le solde)."""
        if amount <= 0:
            return None
        user = query_one("SELECT balance FROM users WHERE id = ?", (user_id,))
        if not user:
            return None
        return execute_commit("""
            INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description, currency)
            VALUES (?, 'deposit', ?, ?, 'pending', ?, ?, ?)
        """, (user_id, round(amount, 4), float(user["balance"]), reference_id, f"Dépôt en attente ({payment_method.upper()})", currency.upper()))

    @classmethod
    def approve_pending_deposit(
        cls,
        tx_id: int,
        provider_ref: str = "",
        event_id: Optional[str] = None,
        payload_hash: Optional[str] = None,
        expected_amount: Optional[float] = None,
        expected_currency: Optional[str] = None,
        actor_id: Optional[int] = None,
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, str, bool, bool]:
        """Valide un dépôt en attente de façon atomique, idempotente (webhook_events) et auditée.
        Retourne: (ok, message, idempotent_replay, conflict_409)
        """
        if not event_id and len((provider_ref or "").strip()) < 6:
            return False, "Référence externe vérifiable (provider_ref >= 6 car.) requise.", False, False
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")

            if event_id:
                seen = cur.execute("SELECT event_id, payload_hash FROM webhook_events WHERE event_id = ?", (event_id,)).fetchone()
                if seen:
                    conn.rollback()
                    if payload_hash and seen["payload_hash"] and seen["payload_hash"] != payload_hash:
                        return False, f"Conflit : event_id {event_id} déjà utilisé avec un contenu différent.", False, True
                    return True, f"Événement webhook {event_id} déjà traité (idempotent).", True, False

            cur.execute("SELECT * FROM transactions WHERE id = ? AND type = 'deposit'", (tx_id,))
            tx = cur.fetchone()
            if not tx:
                conn.rollback()
                return False, "Transaction de dépôt introuvable.", False, False
            if tx["status"] != "pending":
                conn.rollback()
                return False, f"Dépôt déjà traité (statut: {tx['status']}).", False, False

            tx_currency = (tx["currency"] or "USD").upper() if "currency" in tx.keys() else "USD"
            if expected_currency is not None and expected_currency.strip().upper() != tx_currency:
                conn.rollback()
                return False, f"Devise invalide : attendu {tx_currency}, reçu {expected_currency}.", False, False

            if expected_amount is not None and abs(float(expected_amount) - float(tx["amount"])) > 1e-6:
                conn.rollback()
                return False, f"Montant invalide : attendu {float(tx['amount']):.4f}, reçu {float(expected_amount):.4f}.", False, False

            cur.execute("SELECT balance FROM users WHERE id = ?", (tx["user_id"],))
            u = cur.fetchone()
            if not u:
                conn.rollback()
                return False, "Utilisateur introuvable.", False, False

            new_bal = round(float(u["balance"]) + float(tx["amount"]), 6)
            cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, tx["user_id"]))
            ref_val = provider_ref or tx["reference_id"]
            cur.execute(
                "UPDATE transactions SET status = 'completed', balance_after = ?, reference_id = ? WHERE id = ? AND status = 'pending'",
                (new_bal, ref_val, tx_id)
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "Conflit de concurrence : dépôt déjà traité.", False, False

            if event_id:
                cur.execute(
                    "INSERT INTO webhook_events (event_id, tx_id, amount, currency, payload_hash) VALUES (?, ?, ?, ?, ?)",
                    (event_id, tx_id, float(tx["amount"]), tx_currency, payload_hash)
                )

            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, ?, 'deposit', ?, ?, ?)
            """, (
                actor_id,
                "webhook_deposit_approved" if event_id else "admin_deposit_approved",
                tx_id,
                f"amount={float(tx['amount']):.4f} {tx_currency} ref={ref_val} event={event_id or 'manual'}",
                ip_address
            ))

            conn.commit()
            return True, f"Dépôt #{tx_id} confirmé (+${float(tx['amount']):.2f}).", False, False
        except Exception as e:
            conn.rollback()
            return False, str(e), False, False
        finally:
            conn.close()

    @classmethod
    def request_withdrawal(cls, user_id: int, amount: float, payment_method: str, account_details: str) -> Tuple[bool, Optional[int], str]:
        """Place les fonds en séquestre (hold_balance) et crée une demande de retrait en attente."""
        if amount <= 0:
            return False, None, "Montant invalide."
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute("SELECT balance, hold_balance FROM users WHERE id = ?", (user_id,))
            u = cur.fetchone()
            if not u or float(u["balance"]) < amount:
                conn.rollback()
                return False, None, "Solde insuffisant pour ce montant."

            new_bal = round(float(u["balance"]) - amount, 6)
            new_hold = round(float(u["hold_balance"] or 0.0) + amount, 6)
            cur.execute("UPDATE users SET balance = ?, hold_balance = ? WHERE id = ?", (new_bal, new_hold, user_id))
            cur.execute("""
                INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description)
                VALUES (?, 'withdrawal', ?, ?, 'pending', 'PENDING_PAYOUT', ?)
            """, (user_id, -amount, new_bal, f"Demande de Retrait ({payment_method}) -> {account_details}"))
            tx_id = cur.lastrowid
            conn.commit()
            return True, tx_id, "Votre demande de retrait est en attente de validation."
        except Exception as e:
            conn.rollback()
            return False, None, str(e)
        finally:
            conn.close()

    @classmethod
    def resolve_withdrawal(
        cls,
        tx_id: int,
        approve: bool,
        reason: str = "",
        payout_reference: str = "",
        actor_id: Optional[int] = None,
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, str]:
        """Approuve (avec preuve de versement) ou rejette (avec remboursement atomique) une demande de retrait."""
        if approve and len((payout_reference or "").strip()) < 6:
            return False, "Référence de versement (payout_reference >= 6 car.) requise pour approuver un retrait."
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute("SELECT * FROM transactions WHERE id = ? AND type = 'withdrawal'", (tx_id,))
            tx = cur.fetchone()
            if not tx or tx["status"] != "pending":
                conn.rollback()
                return False, "Demande de retrait introuvable ou déjà traitée."

            amt = abs(float(tx["amount"]))
            cur.execute("SELECT balance, hold_balance FROM users WHERE id = ?", (tx["user_id"],))
            u = cur.fetchone()
            if not u:
                conn.rollback()
                return False, "Utilisateur introuvable."

            new_hold = max(0.0, round(float(u["hold_balance"] or 0.0) - amt, 6))
            if approve:
                cur.execute("UPDATE users SET hold_balance = ? WHERE id = ?", (new_hold, tx["user_id"]))
                cur.execute("UPDATE transactions SET status = 'completed', reference_id = ? WHERE id = ? AND status = 'pending'", (payout_reference.strip(), tx_id))
                if cur.rowcount != 1:
                    conn.rollback()
                    return False, "Conflit de concurrence : retrait déjà résolu."
                msg = f"Retrait #{tx_id} approuvé et payé ({payout_reference.strip()})."
                audit_action = "admin_withdrawal_approved"
            else:
                new_bal = round(float(u["balance"]) + amt, 6)
                cur.execute("UPDATE users SET balance = ?, hold_balance = ? WHERE id = ?", (new_bal, new_hold, tx["user_id"]))
                cur.execute("UPDATE transactions SET status = 'rejected', balance_after = ?, reference_id = ? WHERE id = ? AND status = 'pending'", (new_bal, reason or "REJECTED", tx_id))
                if cur.rowcount != 1:
                    conn.rollback()
                    return False, "Conflit de concurrence : retrait déjà résolu."
                msg = f"Retrait #{tx_id} rejeté et remboursé."
                audit_action = "admin_withdrawal_rejected"

            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, ?, 'withdrawal', ?, ?, ?)
            """, (actor_id, audit_action, tx_id, msg, ip_address))
            conn.commit()
            return True, msg
        except Exception as e:
            conn.rollback()
            return False, str(e)
        finally:
            conn.close()
