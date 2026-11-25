from typing import List, Dict, Any, Optional, Tuple
from database import get_db_connection, query_one, query_all, execute_commit

class TaskDistributionEngine:
    TASK_CLAIM_TIMEOUT_MINUTES = 25
    MAX_RECLAIM_ATTEMPTS = 3

    @classmethod
    def _expire_stale_claims(cls, cur=None):
        """Expire automatiquement les réservations dépassant 25 minutes."""
        sql = """
            UPDATE task_executions
            SET status = 'abandoned',
                rejection_reason = COALESCE(rejection_reason, 'Réservation expirée (> 25 min)')
            WHERE status = 'claimed'
              AND claimed_at < datetime('now', '-25 minutes')
        """
        if cur is not None:
            cur.execute(sql)
        else:
            execute_commit(sql)

    @classmethod
    def get_available_tasks(cls, worker_id: int, platform: Optional[str] = None, sort: str = "reward", limit: int = 50, page: int = 1) -> Dict[str, Any]:
        """Distribution des tâches éligibles (budget aligné sur cost_per_action et places réelles)."""
        cls._expire_stale_claims()
        offset = max(0, (page - 1) * limit)
        params: List[Any] = [worker_id, worker_id]

        platform_filter = ""
        if platform and platform.lower() not in ["all", "tous"]:
            platform_filter = "AND c.platform = ?"
            params.append(platform.lower())

        order_clause = "ORDER BY c.reward_per_action DESC"
        if sort == "newest":
            order_clause = "ORDER BY c.id DESC"

        query = f"""
            SELECT c.*,
                   MAX(0, c.target_quantity - c.completed_quantity - (
                       SELECT COUNT(*) FROM task_executions te2
                       WHERE te2.campaign_id = c.id AND te2.status IN ('claimed', 'submitted')
                   )) as remaining_slots
            FROM campaigns c
            WHERE c.status = 'active'
              AND c.remaining_budget >= c.cost_per_action
              AND (c.completed_quantity + (
                  SELECT COUNT(*) FROM task_executions te3
                  WHERE te3.campaign_id = c.id AND te3.status IN ('claimed', 'submitted')
              )) < c.target_quantity
              AND c.advertiser_id != ?
              AND c.id NOT IN (
                  SELECT campaign_id FROM task_executions
                  WHERE worker_id = ? AND status IN ('claimed', 'submitted', 'verified')
              )
              {platform_filter}
            {order_clause}
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])

        tasks = query_all(query, tuple(params))
        total_row = query_one("""
            SELECT COUNT(*) as cnt FROM campaigns c
            WHERE c.status = 'active'
              AND c.remaining_budget >= c.cost_per_action
              AND c.completed_quantity < c.target_quantity
        """)
        total_count = total_row["cnt"] if total_row else 0

        return {
            "tasks": tasks,
            "total": total_count,
            "page": page,
            "limit": limit
        }

    @classmethod
    def claim_task(cls, campaign_id: int, worker_id: int, social_account_id: Optional[int] = None, ip_address: str = "127.0.0.1") -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Réservation atomique (BEGIN IMMEDIATE) avec expiration 25 min, contrôle de places et reprise après abandon/rejet."""
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")

            cls._expire_stale_claims(cur)

            campaign = cur.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if not campaign or campaign["status"] != "active":
                conn.rollback()
                return False, "Cette tâche n'est plus active ou est terminée.", None

            if float(campaign["remaining_budget"]) < float(campaign["cost_per_action"]):
                conn.rollback()
                return False, "Le budget alloué à cette tâche est épuisé.", None

            if campaign["advertiser_id"] == worker_id:
                conn.rollback()
                return False, "Vous ne pouvez pas exécuter votre propre campagne.", None

            in_flight = cur.execute(
                "SELECT COUNT(*) FROM task_executions WHERE campaign_id = ? AND status IN ('claimed', 'submitted')",
                (campaign_id,)
            ).fetchone()[0]
            if (int(campaign["completed_quantity"]) + int(in_flight)) >= int(campaign["target_quantity"]):
                conn.rollback()
                return False, "Toutes les places de cette campagne sont déjà réservées ou complétées.", None

            # Vérifier l'historique du travailleur sur cette campagne
            prev_rows = cur.execute(
                "SELECT id, status FROM task_executions WHERE campaign_id = ? AND worker_id = ? ORDER BY id DESC",
                (campaign_id, worker_id)
            ).fetchall()

            for r in prev_rows:
                st = r["status"]
                if st == "claimed":
                    exec_row = cur.execute("""
                        SELECT te.*, c.title, c.target_url, c.platform, c.action_type, c.description
                        FROM task_executions te JOIN campaigns c ON te.campaign_id = c.id
                        WHERE te.id = ?
                    """, (r["id"],)).fetchone()
                    conn.commit()
                    return True, "Tâche déjà en cours d'exécution.", dict(exec_row) if exec_row else dict(r)
                if st == "submitted":
                    conn.rollback()
                    return False, "Tâche déjà soumise et en attente de validation.", None
                if st == "verified":
                    conn.rollback()
                    return False, "Vous avez déjà accompli et validé cette tâche.", None

            if len(prev_rows) >= cls.MAX_RECLAIM_ATTEMPTS:
                conn.rollback()
                return False, "Nombre maximal de tentatives atteint pour cette tâche.", None

            cur.execute("""
                INSERT INTO task_executions (campaign_id, worker_id, social_account_id, status, reward_amount, ip_address)
                VALUES (?, ?, ?, 'claimed', ?, ?)
            """, (campaign_id, worker_id, social_account_id, campaign["reward_per_action"], ip_address))
            exec_id = cur.lastrowid

            exec_row = cur.execute("""
                SELECT te.*, c.title, c.target_url, c.platform, c.action_type, c.description
                FROM task_executions te
                JOIN campaigns c ON te.campaign_id = c.id
                WHERE te.id = ?
            """, (exec_id,)).fetchone()
            conn.commit()
            return True, "Tâche réservée avec succès. Vous disposez de 25 minutes pour la valider.", dict(exec_row)
        except Exception as e:
            conn.rollback()
            return False, f"Erreur lors de la réservation : {e}", None
        finally:
            conn.close()

    @classmethod
    def cancel_task(cls, task_execution_id: int, worker_id: int) -> Tuple[bool, str]:
        """Abandonne une tâche réservée en vérifiant l'expiration."""
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cls._expire_stale_claims(cur)

            execution = cur.execute("SELECT * FROM task_executions WHERE id = ? AND worker_id = ?", (task_execution_id, worker_id)).fetchone()
            if not execution:
                conn.rollback()
                return False, "Tâche introuvable."
            if execution["status"] != "claimed":
                conn.commit()
                return False, f"Impossible d'annuler (statut actuel : {execution['status']})."

            cur.execute("UPDATE task_executions SET status = 'abandoned' WHERE id = ? AND status = 'claimed'", (task_execution_id,))
            conn.commit()
            return True, "Tâche abandonnée avec succès."
        except Exception as e:
            conn.rollback()
            return False, str(e)
        finally:
            conn.close()
