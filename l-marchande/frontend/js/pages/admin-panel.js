// Panneau d'Administration Complet L-Marchande / PR.SOCIAL
Router.register('admin', async (app) => {
  let u = API.user || {};
  if (u.role !== 'admin' && typeof API.refreshMe === 'function') {
    try { u = (await API.refreshMe()) || {}; } catch (_) {}
  }
  if (u.role !== 'admin') {
    Router.navigate('/dashboard');
    return;
  }

  app.innerHTML = `
  <div class="app-layout">
    ${renderSidebar('admin')}
    <main class="main-content">
      <div class="page-header">
        ${renderHamburger()}
        <div class="page-header-text">
          <h1>Administration &amp; Supervision</h1>
          <p>Gestion des utilisateurs, validation des tâches, dépôts/retraits et journal d'audit</p>
        </div>
      </div>
      <div class="page-content" id="admRoot">
        <div style="padding:24px;color:var(--text-muted)">Chargement du panneau d'administration...</div>
      </div>
    </main>
  </div>`;

  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

  async function loadAdmin() {
    const root = document.getElementById('admRoot');
    if (!root) return;
    try {
      const [stats, usersRes, auditRes, finRes, tasksRes] = await Promise.all([
        API.request('GET', '/admin/stats'),
        API.request('GET', '/admin/users'),
        API.request('GET', '/admin/audit-logs?limit=25'),
        API.request('GET', '/admin/pending-finance'),
        API.request('GET', '/admin/pending-tasks'),
      ]);

      const users = usersRes.users || [];
      const logs = auditRes.logs || [];
      const deposits = finRes.deposits || [];
      const withdrawals = finRes.withdrawals || [];
      const submittedTasks = tasksRes.executions || [];

      root.innerHTML = `
        <div class="stats-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:20px">
          <div class="card" style="padding:16px"><div style="font-size:12px;color:var(--text-muted)">Utilisateurs</div><div style="font-size:24px;font-weight:800;color:#22c55e">${stats.total_users}</div></div>
          <div class="card" style="padding:16px"><div style="font-size:12px;color:var(--text-muted)">Campagnes</div><div style="font-size:24px;font-weight:800;color:#4ade80">${stats.total_campaigns}</div></div>
          <div class="card" style="padding:16px"><div style="font-size:12px;color:var(--text-muted)">Exécutions</div><div style="font-size:24px;font-weight:800">${stats.total_executions}</div></div>
          <div class="card" style="padding:16px"><div style="font-size:12px;color:var(--text-muted)">Alertes Sentinel</div><div style="font-size:24px;font-weight:800;color:#f59e0b">${stats.fraud_alerts_triggered}</div></div>
        </div>

        <div class="card" style="margin-bottom:16px;padding:16px">
          <h3 style="margin:0 0 12px;font-size:15px">Tâches soumises en attente de validation (${submittedTasks.length})</h3>
          ${submittedTasks.length ? `<div style="overflow-x:auto"><table class="mt-table" style="width:100%">
            <thead><tr><th>ID</th><th>Travailleur</th><th>Campagne</th><th>Récompense</th><th>Preuve</th><th>Action</th></tr></thead>
            <tbody>${submittedTasks.map(t => `
              <tr>
                <td>#${t.id}</td>
                <td>@${esc(t.username)}</td>
                <td>${esc(t.title)} (${esc(t.platform)})</td>
                <td style="color:#22c55e;font-weight:700">$${Number(t.reward_amount).toFixed(4)}</td>
                <td style="font-size:12px;color:var(--text-muted)">${esc(t.proof_type)}: ${esc(String(t.proof_data || '').slice(0,24))}</td>
                <td><button class="btn btn-primary btn-sm" onclick="admApproveTask(${t.id})">Approuver &amp; Payer</button></td>
              </tr>`).join('')}</tbody>
          </table></div>` : '<p style="color:var(--text-muted);margin:0">Aucune tâche soumise en attente.</p>'}
        </div>

        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px;margin-bottom:16px">
          <div class="card" style="padding:16px">
            <h3 style="margin:0 0 12px;font-size:15px">Dépôts en attente (${deposits.length})</h3>
            ${deposits.length ? deposits.map(d => `
              <div style="display:flex;align-items:center;justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--border)">
                <div><b>#${d.id}</b> · User #${d.user_id} · <span style="color:#22c55e">$${Number(d.amount).toFixed(2)}</span> (${esc(d.currency || 'USD')} ${Number(d.amount_currency || d.amount).toFixed(2)})<div style="font-size:11px;color:var(--text-muted)">${esc(d.reference_id)}</div></div>
                <button class="btn btn-primary btn-sm" onclick="admApproveDep(${d.id}, ${Number(d.amount_currency || d.amount)}, '${esc(d.currency || 'USD')}')">Valider</button>
              </div>`).join('') : '<p style="color:var(--text-muted);margin:0">Aucun dépôt en attente.</p>'}
          </div>

          <div class="card" style="padding:16px">
            <h3 style="margin:0 0 12px;font-size:15px">Retraits en séquestre (${withdrawals.length})</h3>
            ${withdrawals.length ? withdrawals.map(w => `
              <div style="display:flex;align-items:center;justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--border)">
                <div><b>#${w.id}</b> · User #${w.user_id} · <span style="color:#f59e0b">$${Math.abs(Number(w.amount)).toFixed(2)}</span><div style="font-size:11px;color:var(--text-muted)">${esc(w.description)}</div></div>
                <div style="display:flex;gap:6px">
                  ${w.status === 'pending' ? `<button class="btn btn-primary btn-sm" onclick="admDispatchWd(${w.id})">Payer API</button>` : `<button class="btn btn-primary btn-sm" onclick="admSyncWd(${w.id})">Sync API</button>`}
                  <button class="btn btn-sm" onclick="admApproveWd(${w.id})">Confirmer</button>
                  <button class="btn btn-sm" style="background:#ef4444;color:#fff" onclick="admRejectWd(${w.id})">Rejeter</button>
                </div>
              </div>`).join('') : '<p style="color:var(--text-muted);margin:0">Aucun retrait en attente.</p>'}
          </div>
        </div>

        <div class="card" style="margin-bottom:16px;padding:16px">
          <h3 style="margin:0 0 12px;font-size:15px">Utilisateurs (${users.length})</h3>
          <div style="overflow-x:auto"><table class="mt-table" style="width:100%">
            <thead><tr><th>ID</th><th>Pseudo</th><th>E-mail</th><th>Rôle</th><th>Solde</th><th>Score</th><th>Statut</th><th>Action</th></tr></thead>
            <tbody>${users.map(usr => `
              <tr>
                <td>#${usr.id}</td>
                <td><b>@${esc(usr.username)}</b></td>
                <td>${esc(usr.email)}</td>
                <td>${esc(usr.role)}</td>
                <td style="color:#22c55e">$${Number(usr.balance).toFixed(4)}</td>
                <td>${Number(usr.trust_score).toFixed(1)}</td>
                <td>${usr.is_banned ? '<span style="color:#ef4444">Banni</span>' : '<span style="color:#22c55e">Actif</span>'}</td>
                <td>${usr.role !== 'admin' ? (usr.is_banned
                  ? `<button class="btn btn-sm" onclick="admUnban(${usr.id})">Réactiver</button>`
                  : `<button class="btn btn-sm" style="background:#ef4444;color:#fff" onclick="admBan(${usr.id})">Bannir</button>`) : '—'}</td>
              </tr>`).join('')}</tbody>
          </table></div>
        </div>

        <div class="card" style="padding:16px">
          <h3 style="margin:0 0 12px;font-size:15px">Journal d'Audit Récent (${logs.length})</h3>
          <div style="max-height:240px;overflow-y:auto;font-size:12px">
            ${logs.map(l => `<div style="padding:6px 0;border-bottom:1px solid var(--border)"><b>[${esc(l.action)}]</b> #${l.target_id} — ${esc(l.details)} <span style="color:var(--text-muted)">(${esc(l.created_at)})</span></div>`).join('') || '<p style="color:var(--text-muted)">Aucun événement.</p>'}
          </div>
        </div>
      `;
    } catch (e) {
      root.innerHTML = `<div class="card" style="padding:16px;color:#ef4444">Erreur chargement admin : ${esc(e.message)}</div>`;
    }
  }

  window.admApproveTask = async (id) => {
    try { const r = await API.request('POST', `/admin/tasks/${id}/approve`, {}); showToast(r.message || 'Approuvé', 'success'); loadAdmin(); }
    catch (e) { showToast(e.message, 'error'); }
  };
  window.admApproveDep = async (id, defaultAmt, defaultCur) => {
    const ref = prompt('Référence externe de paiement (min 6 car.) :');
    if (!ref) return;
    const amtStr = prompt('Montant réellement reçu :', String(defaultAmt || ''));
    if (!amtStr) return;
    const cur = (prompt('Devise reçue (USD, USDT, EUR, MGA) :', defaultCur || 'USD') || 'USD').trim().toUpperCase();
    const notes = prompt('Notes de rapprochement (min 6 car.) :', `Rapprochement manuel relevé ${ref}`);
    if (!notes) return;
    try {
      const r = await API.request('POST', `/admin/deposits/${id}/approve`, {
        provider_ref: ref.trim(),
        received_amount: Number(amtStr),
        received_currency: cur,
        reconciliation_notes: notes.trim()
      });
      showToast(r.message || 'Validé', 'success'); loadAdmin();
    } catch (e) { showToast(e.message, 'error'); }
  };
  window.admDispatchWd = async (id) => {
    if (!confirm(`Lancer le paiement automatique via NOWPayments pour le retrait #${id} ?`)) return;
    try { const r = await API.request('POST', `/admin/withdrawals/${id}/dispatch`, {}); showToast(r.message || 'Envoyé au prestataire', 'success'); loadAdmin(); }
    catch (e) { showToast(e.message, 'error'); }
  };
  window.admSyncWd = async (id) => {
    try { const r = await API.request('POST', `/admin/withdrawals/${id}/sync`, {}); showToast(r.message || 'Statut synchronisé', 'info'); loadAdmin(); }
    catch (e) { showToast(e.message, 'error'); }
  };
  window.admApproveWd = async (id) => {
    const ref = prompt('Référence de versement (payout_reference, min 6 car.) :');
    if (!ref) return;
    const resp = prompt('Confirmation / réponse du prestataire (min 4 car.) :', `PAID:${ref.trim()}`);
    if (!resp) return;
    try {
      const r = await API.request('POST', `/admin/withdrawals/${id}/approve`, {
        payout_reference: ref.trim(),
        provider_response: resp.trim()
      });
      showToast(r.message || 'Payé', 'success'); loadAdmin();
    } catch (e) { showToast(e.message, 'error'); }
  };
  window.admRejectWd = async (id) => {
    const reason = prompt('Motif du rejet :', 'Refusé par administrateur') || 'Refusé';
    try { const r = await API.request('POST', `/admin/withdrawals/${id}/reject?reason=${encodeURIComponent(reason)}`, {}); showToast(r.message || 'Rejeté', 'success'); loadAdmin(); }
    catch (e) { showToast(e.message, 'error'); }
  };
  window.admBan = async (id) => {
    try { await API.request('POST', `/admin/users/${id}/ban`, {}); showToast('Utilisateur banni', 'success'); loadAdmin(); }
    catch (e) { showToast(e.message, 'error'); }
  };
  window.admUnban = async (id) => {
    try { await API.request('POST', `/admin/users/${id}/unban`, {}); showToast('Utilisateur réactivé', 'success'); loadAdmin(); }
    catch (e) { showToast(e.message, 'error'); }
  };

  loadAdmin();
});
