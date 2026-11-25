from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, Tuple
from database import get_db_connection, query_one, execute_commit
from services.payment_provider import (
    QUANT_6, to_dec, validate_method_currency, validate_withdrawal_coordinates,
    mask_account, compute_usd_conversion
)

class WalletService:
    REFERRAL_RATE = Decimal("0.10")
    DAILY_WITHDRAWAL_LIMIT_USD = Decimal("2000.00")
    WITHDRAWAL_COOLDOWN_SECONDS = 300  # 5 minutes

    @classmethod
    def credit_user(cls, user_id: int, amount: float, tx_type: str, description: str, reference_id: str = "") -> bool:
        """Crédite le solde d'un utilisateur de manière atomique en précision Decimal."""
        amt = to_dec(amount)
        if amt <= 0:
            return False
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            row = cur.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                conn.rollback()
                return False

            new_balance = float((to_dec(row["balance"]) + amt).quantize(QUANT_6, rounding=ROUND_HALF_UP))
            cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_balance, user_id))
            cur.execute("""
                INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description, currency)
                VALUES (?, ?, ?, ?, 'completed', ?, ?, 'USD')
            """, (user_id, tx_type, float(amt), new_balance, reference_id, description))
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
        """Débite le solde d'un utilisateur en précision Decimal sous réserve de fonds suffisants."""
        amt = to_dec(amount)
        if amt <= 0:
            return False
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            row = cur.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row or to_dec(row["balance"]) < amt:
                conn.rollback()
                return False

            new_balance = float((to_dec(row["balance"]) - amt).quantize(QUANT_6, rounding=ROUND_HALF_UP))
            cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_balance, user_id))
            cur.execute("""
                INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description, currency)
                VALUES (?, ?, ?, ?, 'completed', ?, ?, 'USD')
            """, (user_id, tx_type, float(-amt), new_balance, reference_id, description))
            conn.commit()
            return True
        except Exception as e:
            print(f"[!] ERREUR DEBIT_USER: {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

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
        budget_dec = to_dec(total_budget)
        if budget_dec <= 0 or target_quantity <= 0 or to_dec(reward_per_action) <= 0:
            return False, None, "Paramètres budgétaires invalides."
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            row = cur.execute("SELECT balance FROM users WHERE id = ?", (advertiser_id,)).fetchone()
            if not row or to_dec(row["balance"]) < budget_dec:
                conn.rollback()
                return False, None, f"Solde insuffisant. Budget requis : ${float(budget_dec):.4f}"

            new_balance = float((to_dec(row["balance"]) - budget_dec).quantize(QUANT_6, rounding=ROUND_HALF_UP))
            cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_balance, advertiser_id))
            cur.execute("""
                INSERT INTO campaigns (advertiser_id, title, description, platform, action_type, target_url, reward_per_action, cost_per_action, target_quantity, total_budget, remaining_budget, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')
            """, (advertiser_id, title, description, platform, action_type, target_url, reward_per_action, cost_per_action, target_quantity, float(budget_dec), float(budget_dec)))
            camp_id = cur.lastrowid

            cur.execute("""
                INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description, currency)
                VALUES (?, 'campaign_funding', ?, ?, 'completed', ?, ?, 'USD')
            """, (advertiser_id, float(-budget_dec), new_balance, f"camp:{camp_id}", f"Financement Campagne #{camp_id} : {title} ({target_quantity} actions)"))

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

            cur.execute("""
                UPDATE task_executions
                SET status = 'abandoned',
                    rejection_reason = 'Campagne annulée par l annonceur'
                WHERE campaign_id = ? AND status = 'claimed'
            """, (campaign_id,))

            submitted_cnt = cur.execute(
                "SELECT COUNT(*) FROM task_executions WHERE campaign_id = ? AND status = 'submitted'",
                (campaign_id,)
            ).fetchone()[0]
            reserved = (Decimal(submitted_cnt) * to_dec(camp["cost_per_action"])).quantize(QUANT_6, rounding=ROUND_HALF_UP)
            rem = to_dec(camp["remaining_budget"])
            refund_dec = max(Decimal("0"), (rem - reserved).quantize(QUANT_6, rounding=ROUND_HALF_UP))

            cur.execute(
                "UPDATE campaigns SET status = 'cancelled', remaining_budget = ? WHERE id = ? AND status IN ('active', 'paused')",
                (float(min(rem, reserved)), campaign_id)
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, 400, 0.0, "Conflit lors de l'annulation."

            if refund_dec > Decimal("0"):
                adv = cur.execute("SELECT balance FROM users WHERE id = ?", (camp["advertiser_id"],)).fetchone()
                if adv:
                    new_bal = float((to_dec(adv["balance"]) + refund_dec).quantize(QUANT_6, rounding=ROUND_HALF_UP))
                    cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, camp["advertiser_id"]))
                    cur.execute("""
                        INSERT INTO transactions (user_id, type, amount, balance_after, status, reference_id, description, currency)
                        VALUES (?, 'campaign_refund', ?, ?, 'completed', ?, ?, 'USD')
                    """, (camp["advertiser_id"], float(refund_dec), new_bal, f"camp:{campaign_id}", f"Remboursement annulation Campagne #{campaign_id}"))

            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'campaign_cancelled', 'campaign', ?, ?, ?)
            """, (actor_id, campaign_id, f"refund={float(refund_dec):.4f} submitted_reserved={float(reserved):.4f}", ip_address))

            conn.commit()
            return True, 200, float(refund_dec), f"Campagne #{campaign_id} annulée. Remboursement : ${float(refund_dec):.4f}."
        except Exception as e:
            conn.rollback()
            return False, 500, 0.0, str(e)
        finally:
            conn.close()

    @classmethod
    def create_pending_deposit(
        cls,
        user_id: int,
        amount: float,
        currency: str,
        payment_method: str,
        reference_id: str,
        idempotency_key: Optional[str] = None,
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, Optional[Dict[str, Any]], str, bool]:
        """Crée une intention de dépôt idempotente avec devise, taux FX, frais et expiration (+60 min)."""
        amt_cur = to_dec(amount)
        if amt_cur <= 0:
            return False, None, "Montant invalide.", False
        ok_mc, err_mc = validate_method_currency(payment_method, currency)
        if not ok_mc:
            return False, None, err_mc, False

        net_usd, fx_rate, fee_usd = compute_usd_conversion(amt_cur, currency, payment_method)
        if net_usd <= 0:
            return False, None, "Montant net après frais insuffisant.", False

        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=60)).isoformat()
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            if idempotency_key:
                existing = cur.execute(
                    "SELECT * FROM transactions WHERE user_id = ? AND type = 'deposit' AND idempotency_key = ?",
                    (user_id, idempotency_key)
                ).fetchone()
                if existing:
                    conn.rollback()
                    return True, dict(existing), "Intention de dépôt existante (idempotent).", True

            u = cur.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
            if not u:
                conn.rollback()
                return False, None, "Utilisateur introuvable.", False

            cur.execute("""
                INSERT INTO transactions (
                    user_id, type, amount, balance_after, status, reference_id, description,
                    currency, amount_currency, fx_rate, fee_amount, payment_method, idempotency_key, expires_at
                )
                VALUES (?, 'deposit', ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                user_id, float(net_usd), float(u["balance"]), reference_id,
                f"Dépôt en attente ({payment_method.upper()} {float(amt_cur)} {currency.upper()})",
                currency.upper(), float(amt_cur), float(fx_rate), float(fee_usd),
                payment_method, idempotency_key, expires_at
            ))
            tx_id = cur.lastrowid
            tx_row = cur.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()

            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'deposit_intent_created', 'deposit', ?, ?, ?)
            """, (user_id, tx_id, f"net_usd={float(net_usd):.4f} orig={float(amt_cur)} {currency.upper()} method={payment_method}", ip_address))

            conn.commit()
            return True, dict(tx_row), "Intention de dépôt créée.", False
        except Exception as e:
            conn.rollback()
            return False, None, str(e), False
        finally:
            conn.close()

    @classmethod
    def save_deposit_provider_intent(cls, tx_id: int, provider_intent_id: str, invoice_url: str) -> None:
        execute_commit(
            "UPDATE transactions SET provider_intent_id = ?, invoice_url = ? WHERE id = ? AND type = 'deposit'",
            (provider_intent_id, invoice_url, tx_id)
        )

    @classmethod
    def approve_pending_deposit(
        cls,
        tx_id: int,
        provider_ref: str = "",
        event_id: Optional[str] = None,
        payload_hash: Optional[str] = None,
        expected_amount: Optional[float] = None,
        expected_currency: Optional[str] = None,
        reconciliation_notes: str = "",
        actor_id: Optional[int] = None,
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, str, bool, bool]:
        """Valide un dépôt en attente (webhook ou rapprochement admin documenté) de façon atomique et idempotente."""
        if not event_id:
            if len((provider_ref or "").strip()) < 6 or len((reconciliation_notes or "").strip()) < 5:
                return False, "Rapprochement documenté requis (provider_ref >= 6 car. et notes >= 5 car.).", False, False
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

            tx = cur.execute("SELECT * FROM transactions WHERE id = ? AND type = 'deposit'", (tx_id,)).fetchone()
            if not tx:
                conn.rollback()
                return False, "Transaction de dépôt introuvable.", False, False
            if tx["status"] != "pending":
                conn.rollback()
                return False, f"Dépôt déjà traité (statut: {tx['status']}).", False, False

            if tx["expires_at"]:
                try:
                    exp_dt = datetime.fromisoformat(str(tx["expires_at"]))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) > exp_dt:
                        conn.rollback()
                        return False, "Intention de dépôt expirée.", False, False
                except ValueError:
                    pass

            # Séparation des responsabilités : un admin ne peut pas auto-approuver son propre dépôt
            if not event_id and actor_id and actor_id == tx["user_id"]:
                conn.rollback()
                return False, "Séparation des responsabilités : auto-approbation interdite.", False, False

            tx_currency = (tx["currency"] or "USD").upper()
            tx_orig_amt = to_dec(tx["amount_currency"] if tx["amount_currency"] is not None else tx["amount"])
            if expected_currency is not None and expected_currency.strip().upper() != tx_currency:
                conn.rollback()
                return False, f"Devise invalide : attendu {tx_currency}, reçu {expected_currency}.", False, False
            if expected_amount is not None and abs(to_dec(expected_amount) - tx_orig_amt) > Decimal("0.0001"):
                conn.rollback()
                return False, f"Montant invalide : attendu {float(tx_orig_amt):.4f} {tx_currency}, reçu {expected_amount}.", False, False

            u = cur.execute("SELECT balance FROM users WHERE id = ?", (tx["user_id"],)).fetchone()
            if not u:
                conn.rollback()
                return False, "Utilisateur introuvable.", False, False

            credit_usd = to_dec(tx["amount"])
            new_bal = float((to_dec(u["balance"]) + credit_usd).quantize(QUANT_6, rounding=ROUND_HALF_UP))
            cur.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, tx["user_id"]))
            ref_val = provider_ref or tx["reference_id"]
            cur.execute(
                "UPDATE transactions SET status = 'completed', balance_after = ?, reference_id = ?, reconciliation_notes = ? WHERE id = ? AND status = 'pending'",
                (new_bal, ref_val, reconciliation_notes or f"webhook:{event_id}", tx_id)
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "Conflit de concurrence : dépôt déjà traité.", False, False

            if event_id:
                cur.execute(
                    "INSERT INTO webhook_events (event_id, tx_id, amount, currency, payload_hash) VALUES (?, ?, ?, ?, ?)",
                    (event_id, tx_id, float(tx_orig_amt), tx_currency, payload_hash)
                )

            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, ?, 'deposit', ?, ?, ?)
            """, (
                actor_id,
                "webhook_deposit_approved" if event_id else "admin_deposit_approved",
                tx_id,
                f"credited_usd={float(credit_usd):.4f} received={float(tx_orig_amt)} {tx_currency} ref={ref_val}",
                ip_address
            ))

            conn.commit()
            return True, f"Dépôt #{tx_id} confirmé (+${float(credit_usd):.2f}).", False, False
        except Exception as e:
            conn.rollback()
            return False, str(e), False, False
        finally:
            conn.close()

    @classmethod
    def request_withdrawal(
        cls,
        user_id: int,
        amount: float,
        currency: str,
        payment_method: str,
        account_details: str,
        idempotency_key: Optional[str] = None,
        ip_address: str = "127.0.0.1",
        bypass_cooldown: bool = False,
    ) -> Tuple[bool, Optional[int], str, bool]:
        """Valide coordonnées, plafond journalier, cooldown, idempotence et place les fonds en séquestre."""
        amt_dec = to_dec(amount)
        if amt_dec < Decimal("0.50") or amt_dec > Decimal("1000.00"):
            return False, None, "Montant de retrait hors limites ($0.50 - $1000.00).", False
        ok_mc, err_mc = validate_method_currency(payment_method, currency)
        if not ok_mc:
            return False, None, err_mc, False
        ok_coord, cleaned_coord = validate_withdrawal_coordinates(payment_method, account_details)
        if not ok_coord:
            return False, None, cleaned_coord, False

        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            if idempotency_key:
                existing = cur.execute(
                    "SELECT id FROM transactions WHERE user_id = ? AND type = 'withdrawal' AND idempotency_key = ?",
                    (user_id, idempotency_key)
                ).fetchone()
                if existing:
                    conn.rollback()
                    return True, existing["id"], "Demande de retrait existante (idempotent).", True

            if not bypass_cooldown:
                recent_wd = cur.execute("""
                    SELECT created_at FROM transactions
                    WHERE user_id = ? AND type = 'withdrawal' AND created_at > datetime('now', '-5 minutes')
                    ORDER BY id DESC LIMIT 1
                """, (user_id,)).fetchone()
                if recent_wd:
                    conn.rollback()
                    return False, None, "Veuillez patienter 5 minutes entre deux demandes de retrait.", False

            day_sum_row = cur.execute("""
                SELECT COALESCE(SUM(ABS(amount)), 0) as s FROM transactions
                WHERE user_id = ? AND type = 'withdrawal' AND status != 'rejected' AND status != 'failed'
                  AND created_at > datetime('now', '-24 hours')
            """, (user_id,)).fetchone()
            day_sum = to_dec(day_sum_row["s"] if day_sum_row else 0)
            if (day_sum + amt_dec) > cls.DAILY_WITHDRAWAL_LIMIT_USD:
                conn.rollback()
                return False, None, f"Plafond journalier de retrait dépassé (${float(cls.DAILY_WITHDRAWAL_LIMIT_USD):.2f}/24h).", False

            u = cur.execute("SELECT balance, hold_balance FROM users WHERE id = ?", (user_id,)).fetchone()
            if not u or to_dec(u["balance"]) < amt_dec:
                conn.rollback()
                return False, None, "Solde insuffisant pour ce montant.", False

            new_bal = float((to_dec(u["balance"]) - amt_dec).quantize(QUANT_6, rounding=ROUND_HALF_UP))
            new_hold = float((to_dec(u["hold_balance"] or 0) + amt_dec).quantize(QUANT_6, rounding=ROUND_HALF_UP))
            masked = mask_account(cleaned_coord)
            cur.execute("UPDATE users SET balance = ?, hold_balance = ? WHERE id = ?", (new_bal, new_hold, user_id))
            cur.execute("""
                INSERT INTO transactions (
                    user_id, type, amount, balance_after, status, reference_id, description,
                    currency, amount_currency, fx_rate, fee_amount, payment_method, idempotency_key, payout_address
                )
                VALUES (?, 'withdrawal', ?, ?, 'pending', 'PENDING_PAYOUT', ?, ?, ?, 1.0, 0.0, ?, ?, ?)
            """, (
                user_id, float(-amt_dec), new_bal,
                f"Retrait ({payment_method}) -> {masked}",
                currency.upper(), float(amt_dec), payment_method, idempotency_key, cleaned_coord
            ))
            tx_id = cur.lastrowid

            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'withdrawal_requested', 'withdrawal', ?, ?, ?)
            """, (user_id, tx_id, f"amount={float(amt_dec):.4f} {currency.upper()} method={payment_method} dest={masked}", ip_address))

            conn.commit()
            return True, tx_id, "Votre demande de retrait est en séquestre (statut: pending).", False
        except Exception as e:
            conn.rollback()
            return False, None, str(e), False
        finally:
            conn.close()

    @classmethod
    def save_deposit_provider_intent(cls, tx_id: int, provider_intent_id: str, invoice_url: str) -> None:
        execute_commit(
            "UPDATE transactions SET provider_intent_id = ?, invoice_url = ? WHERE id = ? AND type = 'deposit'",
            (provider_intent_id, invoice_url, tx_id)
        )

    @classmethod
    def claim_withdrawal_for_dispatch(
        cls, tx_id: int, actor_id: int, ip_address: str = "127.0.0.1"
    ) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """Réserve atomiquement un retrait crypto_usdt (pending -> dispatching) avant l'appel API prestataire."""
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            tx = cur.execute("SELECT * FROM transactions WHERE id = ? AND type = 'withdrawal'", (tx_id,)).fetchone()
            if not tx:
                conn.rollback()
                return False, None, "Retrait introuvable."
            if tx["status"] != "pending":
                conn.rollback()
                return False, None, f"Retrait non disponible pour lancement (statut: {tx['status']})."
            if (tx["payment_method"] or "") != "crypto_usdt" or (tx["currency"] or "").upper() not in ("USD", "USDT"):
                conn.rollback()
                return False, None, "Le dispatch automatique NOWPayments est réservé aux retraits crypto_usdt (USD/USDT)."
            if not str(tx["payout_address"] or "").strip():
                conn.rollback()
                return False, None, "Adresse de destination absente."

            cur.execute(
                "UPDATE transactions SET status = 'dispatching' WHERE id = ? AND type = 'withdrawal' AND status = 'pending'",
                (tx_id,)
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, None, "Conflit : retrait déjà en cours de lancement."
            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'withdrawal_dispatch_started', 'withdrawal', ?, 'locked_for_provider_dispatch', ?)
            """, (actor_id, tx_id, ip_address))
            conn.commit()
            return True, dict(tx), "Verrouillé pour lancement."
        except Exception as e:
            conn.rollback()
            return False, None, str(e)
        finally:
            conn.close()

    @classmethod
    def finalize_withdrawal_dispatch(
        cls, tx_id: int, actor_id: int, payout_reference: str, provider_response: str, ip_address: str = "127.0.0.1"
    ) -> Tuple[bool, str]:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute(
                "UPDATE transactions SET status = 'processing', reference_id = ?, reconciliation_notes = ? WHERE id = ? AND type = 'withdrawal' AND status = 'dispatching'",
                (payout_reference.strip(), provider_response.strip(), tx_id)
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "Retrait introuvable ou non au statut 'dispatching'."
            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'withdrawal_processing', 'withdrawal', ?, ?, ?)
            """, (actor_id, tx_id, f"ref={payout_reference.strip()} {provider_response.strip()}", ip_address))
            conn.commit()
            return True, f"Retrait #{tx_id} envoyé au prestataire ('processing')."
        except Exception as e:
            conn.rollback()
            return False, str(e)
        finally:
            conn.close()

    @classmethod
    def revert_withdrawal_dispatch(
        cls, tx_id: int, actor_id: int, reason: str, ip_address: str = "127.0.0.1"
    ) -> None:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute(
                "UPDATE transactions SET status = 'pending', reconciliation_notes = ? WHERE id = ? AND type = 'withdrawal' AND status = 'dispatching'",
                (reason[:250], tx_id)
            )
            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'withdrawal_dispatch_failed', 'withdrawal', ?, ?, ?)
            """, (actor_id, tx_id, reason[:250], ip_address))
            conn.commit()
        except Exception:
            conn.rollback()
        finally:
            conn.close()

    @classmethod
    def log_payout_alert(cls, tx_id: int, actor_id: int, raw_status: str, ip_address: str = "127.0.0.1") -> None:
        execute_commit("""
            INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
            VALUES (?, 'payout_unknown_status', 'withdrawal', ?, ?, ?)
        """, (actor_id, tx_id, f"unknown_provider_status={raw_status}", ip_address))

    @classmethod
    def mark_withdrawal_processing(
        cls,
        tx_id: int,
        actor_id: int,
        payout_reference: str = "",
        provider_response: str = "sent_to_provider",
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, str]:
        """Passe un retrait pending -> processing avant/après soumission au prestataire."""
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            if payout_reference.strip():
                cur.execute(
                    "UPDATE transactions SET status = 'processing', reference_id = ?, reconciliation_notes = ? WHERE id = ? AND type = 'withdrawal' AND status = 'pending'",
                    (payout_reference.strip(), provider_response.strip(), tx_id)
                )
            else:
                cur.execute(
                    "UPDATE transactions SET status = 'processing', reconciliation_notes = ? WHERE id = ? AND type = 'withdrawal' AND status = 'pending'",
                    (provider_response.strip(), tx_id)
                )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "Retrait introuvable ou non au statut 'pending'."
            cur.execute("""
                INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, ip_address)
                VALUES (?, 'withdrawal_processing', 'withdrawal', ?, ?, ?)
            """, (actor_id, tx_id, f"ref={payout_reference.strip() or '-'} {provider_response.strip()}", ip_address))
            conn.commit()
            return True, f"Retrait #{tx_id} passé en traitement ('processing')."
        except Exception as e:
            conn.rollback()
            return False, str(e)
        finally:
            conn.close()

    @classmethod
    def resolve_withdrawal(
        cls,
        tx_id: int,
        action: str,  # 'paid', 'rejected', 'failed'
        reason: str = "",
        payout_reference: str = "",
        provider_response: str = "",
        actor_id: Optional[int] = None,
        ip_address: str = "127.0.0.1",
    ) -> Tuple[bool, str]:
        """Résout un retrait (pending/processing -> paid | rejected | failed) avec référence unique et libération atomique du séquestre."""
        if action == "paid" and (len((payout_reference or "").strip()) < 6 or len((provider_response or "").strip()) < 3):
            return False, "payout_reference (>= 6 car.) et provider_response (>= 3 car.) requis pour marquer payé."
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            tx = cur.execute("SELECT * FROM transactions WHERE id = ? AND type = 'withdrawal'", (tx_id,)).fetchone()
            if not tx or tx["status"] not in ("pending", "dispatching", "processing"):
                conn.rollback()
                return False, "Demande de retrait introuvable ou déjà résolue."

            amt = to_dec(abs(float(tx["amount"])))
            u = cur.execute("SELECT balance, hold_balance FROM users WHERE id = ?", (tx["user_id"],)).fetchone()
            if not u:
                conn.rollback()
                return False, "Utilisateur introuvable."

            new_hold = float(max(Decimal("0"), (to_dec(u["hold_balance"] or 0) - amt).quantize(QUANT_6, rounding=ROUND_HALF_UP)))
            if action == "paid":
                dup_ref = cur.execute(
                    "SELECT id FROM transactions WHERE reference_id = ? AND type = 'withdrawal' AND id != ?",
                    (payout_reference.strip(), tx_id)
                ).fetchone()
                if dup_ref:
                    conn.rollback()
                    return False, "Cette référence externe (payout_reference) a déjà été utilisée."
                cur.execute("UPDATE users SET hold_balance = ? WHERE id = ?", (new_hold, tx["user_id"]))
                cur.execute(
                    "UPDATE transactions SET status = 'paid', reference_id = ?, reconciliation_notes = ? WHERE id = ? AND status IN ('pending', 'dispatching', 'processing')",
                    (payout_reference.strip(), provider_response.strip(), tx_id)
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return False, "Conflit de concurrence."
                msg = f"Retrait #{tx_id} confirmé payé ({payout_reference.strip()})."
                audit_action = "admin_withdrawal_paid"
            else:
                final_status = "failed" if action == "failed" else "rejected"
                new_bal = float((to_dec(u["balance"]) + amt).quantize(QUANT_6, rounding=ROUND_HALF_UP))
                cur.execute("UPDATE users SET balance = ?, hold_balance = ? WHERE id = ?", (new_bal, new_hold, tx["user_id"]))
                cur.execute(
                    "UPDATE transactions SET status = ?, balance_after = ?, reference_id = ?, reconciliation_notes = ? WHERE id = ? AND status IN ('pending', 'dispatching', 'processing')",
                    (final_status, new_bal, reason or final_status.upper(), provider_response or reason, tx_id)
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return False, "Conflit de concurrence."
                msg = f"Retrait #{tx_id} {final_status} et séquestre remboursé."
                audit_action = f"admin_withdrawal_{final_status}"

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
