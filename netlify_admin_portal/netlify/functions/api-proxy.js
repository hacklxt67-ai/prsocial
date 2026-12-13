const crypto = require('node:crypto');
const { getStore } = require('@netlify/blobs');
let store;
const KEY = 'database-v1';
const SIGNING_KEY = Buffer.from('PR_SOCIAL_ADMIN_MASTER_SECRET_KEY_2026_BAGIO67');
const defaults = { licenses: [], payments: [], clients: [], settings: { price_usd: '2.00', duration_days: '7', mvola_rate_mga: '9500', usdt_network: 'TRC-20 (Tron)' }, deleted: [], nextLicenseId: 1, nextPaymentId: 1, nextClientId: 1 };
const json = (statusCode, data, more = {}) => ({ statusCode, headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store', ...more }, body: JSON.stringify(data) });
const now = () => new Date().toISOString().replace('T', ' ').slice(0, 19);
const bodyOf = (event) => { try { return JSON.parse(event.body || '{}'); } catch { return {}; } };
const partsPath = (p) => p.split('/').filter(Boolean);
const statusError = (detail, status = 400) => ({ status, detail });

async function readDb() {
  const item = await store.getWithMetadata(KEY, { type: 'json', consistency: 'strong' });
  return { db: item.data || structuredClone(defaults), etag: item.etag };
}
async function updateDb(mutator) {
  for (let attempt = 0; attempt < 8; attempt++) {
    const { db, etag } = await readDb();
    const result = await mutator(db);
    try {
      const write = await store.setJSON(KEY, db, etag ? { onlyIfMatch: etag } : { onlyIfNew: true });
      if (write.modified) return result;
    } catch (e) { if (attempt === 7) throw e; }
  }
}
function tokenFor(user) {
  const payload = Buffer.from(JSON.stringify({ user, exp: Math.floor(Date.now() / 1000) + 604800, nonce: crypto.randomBytes(8).toString('hex') })).toString('base64url');
  return `${payload}.${crypto.createHmac('sha256', process.env.ADMIN_TOKEN_SECRET).update(payload).digest('base64url')}`;
}
function authUser(event) {
  const token = (event.headers.authorization || '').replace(/^Bearer\s+/i, '');
  const [payload, signature] = token.split('.');
  if (!payload || !signature || !process.env.ADMIN_TOKEN_SECRET) return null;
  const expected = crypto.createHmac('sha256', process.env.ADMIN_TOKEN_SECRET).update(payload).digest();
  let actual; try { actual = Buffer.from(signature, 'base64url'); } catch { return null; }
  if (actual.length !== expected.length || !crypto.timingSafeEqual(actual, expected)) return null;
  try { const p = JSON.parse(Buffer.from(payload, 'base64url').toString()); return p.exp > Date.now() / 1000 ? p.user : null; } catch { return null; }
}
function makeHardware(deviceId, days) {
  const parts = String(deviceId || '').trim().toUpperCase().split('-');
  const code = parts.length >= 2 ? parts[1] : parts[0];
  if (!/^[A-F0-9]{4}$/.test(code)) throw statusError('Identifiant appareil invalide : le code court doit contenir 4 caractères hexadécimaux.');
  const expiry = new Date(Date.now() + Number(days) * 86400000).toISOString().slice(0, 10).replaceAll('-', '');
  const nonce = crypto.randomBytes(5).toString('hex').toUpperCase();
  const payload = `PR-KEY2:${code}:${expiry}:${nonce}`;
  const signature = crypto.createHmac('sha256', SIGNING_KEY).update(payload).digest('hex').slice(0, 12).toUpperCase();
  return `PR-KEY2-${code}-${expiry}-${nonce}-${signature}`;
}
function standardKey() {
  const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  const block = () => Array.from({ length: 4 }, () => chars[crypto.randomInt(chars.length)]).join('');
  return `PR-${block()}-${block()}-${block()}`;
}
function safeLicense(l) { return { ...l }; }

exports.handler = async (event) => {
  try {
    const blobContext = JSON.parse(Buffer.from(event.blobs || '', 'base64').toString('utf8'));
    store = getStore('pr-social-license-data', {
      consistency: 'strong',
      siteID: event.headers['x-nf-site-id'],
      token: blobContext.token,
      apiURL: 'https://api.netlify.com'
    });
    const path = event.path || '';
    const marker = '/api-proxy/';
    const apiPath = path.includes(marker) ? `/api/${path.split(marker, 2)[1]}` : path;
    const method = (event.httpMethod || 'GET').toUpperCase();
    const body = bodyOf(event);
    const route = partsPath(apiPath);

    if (apiPath === '/api/v1/health' && method === 'GET') return json(200, { status: 'ok', service: 'PR.Social License Server', version: '1.0.0' });
    if (apiPath === '/api/admin/login' && method === 'POST') {
      if (!process.env.ADMIN_USERNAME || !process.env.ADMIN_PASSWORD || !process.env.ADMIN_TOKEN_SECRET) return json(503, { detail: 'Configuration administrateur manquante.' });
      const a = Buffer.from(String(body.username || '')); const b = Buffer.from(process.env.ADMIN_USERNAME);
      const validUser = a.length === b.length && crypto.timingSafeEqual(a, b);
      const pass = Buffer.from(String(body.password || '')); const expected = Buffer.from(process.env.ADMIN_PASSWORD);
      const validPass = pass.length === expected.length && crypto.timingSafeEqual(pass, expected);
      if (!validUser || !validPass) return json(401, { detail: 'Identifiants administrateur incorrects.' });
      return json(200, { ok: true, token: tokenFor(body.username), username: body.username });
    }

    if (apiPath === '/api/v1/payment/instructions' && method === 'GET') {
      const { db } = await readDb(); const s = db.settings;
      return json(200, { ok: true, price_usd: Number(s.price_usd || 2), duration_days: Number(s.duration_days || 7), mvola: { number: s.mvola_number || '', name: s.mvola_name || '', rate_mga: s.mvola_rate_mga || '9500', amount_to_pay: `${s.mvola_rate_mga || '9500'} MGA` }, usdt: { address: s.usdt_address || '', network: s.usdt_network || 'TRC-20 (Tron)', amount_to_pay: `${s.price_usd || '2.00'} USDT` }, support: s.support_telegram || '' });
    }
    if (apiPath === '/api/v1/license/verify' && method === 'POST') {
      const { db } = await readDb(); const key = String(body.license_key || '').trim().toUpperCase(); const lic = db.licenses.find(x => x.license_key === key);
      if (db.deleted.includes(key)) return json(200, { ok: false, is_valid: false, message: 'Cette licence a été supprimée.', info: { status: 'DELETED' } });
      if (!lic) return json(200, { ok: false, is_valid: false, message: 'Clé de licence introuvable.', info: { status: 'NOT_FOUND' } });
      if (lic.status === 'REVOKED') return json(200, { ok: false, is_valid: false, message: 'Licence révoquée.', info: { status: 'REVOKED' } });
      if (lic.status === 'UNUSED') return json(200, { ok: false, is_valid: false, message: "Cette licence n'a pas encore été activée.", info: { status: 'UNUSED', duration_days: lic.duration_days } });
      if (lic.device_id && lic.device_id.toUpperCase() !== String(body.device_id || '').toUpperCase()) return json(200, { ok: false, is_valid: false, message: 'Licence verrouillée sur un autre appareil.', info: { status: 'DEVICE_MISMATCH' } });
      const exp = new Date((lic.expires_at || '').replace(' ', 'T') + 'Z');
      if (!lic.expires_at || exp < new Date()) return json(200, { ok: false, is_valid: false, message: `Licence expirée${lic.expires_at ? ` le ${lic.expires_at}` : ''}.`, info: { status: 'EXPIRED', expires_at: lic.expires_at || null, seconds_left: 0 } });
      const seconds = Math.floor((exp - Date.now()) / 1000);
      return json(200, { ok: true, is_valid: true, message: 'Licence active et valide.', info: { status: 'ACTIVE', license_key: key, expires_at: lic.expires_at, seconds_left: seconds, days_left: Math.floor(seconds / 86400), hours_left: Math.floor(seconds % 86400 / 3600), duration_days: lic.duration_days } });
    }
    if (apiPath === '/api/v1/license/activate' && method === 'POST') {
      let output;
      await updateDb(db => {
        const lic = db.licenses.find(x => x.license_key === String(body.license_key || '').trim().toUpperCase());
        if (!lic || db.deleted.includes(String(body.license_key || '').trim().toUpperCase())) { output = { ok: false, message: 'Clé de licence invalide.', info: {} }; return; }
        if (lic.status === 'REVOKED') { output = { ok: false, message: 'Licence révoquée.', info: {} }; return; }
        const device = String(body.device_id || '').trim().toUpperCase();
        if (lic.device_id && lic.device_id.toUpperCase() !== device) { output = { ok: false, message: 'Cette licence est déjà verrouillée sur un autre appareil.', info: {} }; return; }
        const time = now(); let expires;
        if (lic.status === 'UNUSED') { expires = new Date(Date.now() + Number(lic.duration_days || 7) * 86400000); lic.activated_at = time; lic.device_id = device; }
        else { const previous = new Date((lic.expires_at || '').replace(' ', 'T') + 'Z'); expires = new Date(Math.max(Date.now(), previous.getTime()) + Number(lic.duration_days || 7) * 86400000); }
        lic.status = 'ACTIVE'; lic.expires_at = expires.toISOString().replace('T', ' ').slice(0, 19); if (body.contact) lic.client_contact = body.contact;
        const client = db.clients.find(x => x.device_id === device);
        if (client) { client.last_seen = time; client.device_info ||= body.device_info || ''; client.contact ||= body.contact || ''; }
        else db.clients.push({ id: db.nextClientId++, device_id: device, device_info: body.device_info || '', contact: body.contact || '', first_seen: time, last_seen: time, username: '', email: '', license_key: lic.license_key, license_expires_at: lic.expires_at });
        output = { ok: true, message: 'Licence activée ou prolongée.', info: { license_key: lic.license_key, status: lic.status, activated_at: lic.activated_at, expires_at: lic.expires_at } };
      });
      return json(200, output);
    }
    if (apiPath === '/api/v1/client/login-record' && method === 'POST') {
      await updateDb(db => { const id = String(body.device_id || `WEB-${body.email || body.username || 'client'}`); const c = db.clients.find(x => x.device_id === id || (body.email && x.email === body.email.toLowerCase())); const time = now(); if (c) Object.assign(c, { username: body.username || c.username, email: body.email || c.email, license_key: body.license_key || c.license_key, license_expires_at: body.license_expires_at || c.license_expires_at, device_info: body.device_info || c.device_info, last_seen: time }); else db.clients.push({ id: db.nextClientId++, device_id: id, device_info: body.device_info || '', contact: body.email || '', username: body.username || '', email: body.email || '', license_key: body.license_key || '', license_expires_at: body.license_expires_at || '', first_seen: time, last_seen: time }); });
      return json(200, { ok: true });
    }
    if (apiPath === '/api/v1/payment/submit' && method === 'POST') {
      let result;
      await updateDb(db => { const ref = String(body.transaction_ref || '').trim(); if (!ref || db.payments.some(p => p.transaction_ref === ref)) { result = null; return; } const p = { id: db.nextPaymentId++, method: String(body.method || '').toUpperCase(), amount_usd: Number(body.amount_usd || 2), amount_local: body.amount_local || '', transaction_ref: ref, sender_contact: body.sender_contact || '', status: 'PENDING', license_id: null, created_at: now(), approved_at: null, notes: body.notes || '' }; db.payments.push(p); result = p; });
      return result ? json(200, { ok: true, message: 'Paiement enregistré en attente de validation.', payment: result }) : json(400, { detail: 'Référence invalide ou déjà soumise.' });
    }

    const user = authUser(event);
    if (apiPath.startsWith('/api/admin/') && apiPath !== '/api/admin/login' && !user) return json(401, { detail: 'Session expirée ou token non reconnu.' });
    if (apiPath === '/api/admin/licenses' && method === 'GET') { const { db } = await readDb(); return json(200, { ok: true, licenses: db.licenses.slice().sort((a,b) => b.id-a.id) }); }
    if (apiPath === '/api/admin/clients' && method === 'GET') { const { db } = await readDb(); return json(200, { ok: true, clients: db.clients.slice().sort((a,b) => String(b.last_seen).localeCompare(String(a.last_seen))) }); }
    if (apiPath === '/api/admin/payments' && method === 'GET') { const { db } = await readDb(); return json(200, { ok: true, payments: db.payments.slice().sort((a,b) => b.id-a.id).map(p => ({ ...p, license_key: db.licenses.find(l => l.id === p.license_id)?.license_key || null })) }); }
    if (apiPath === '/api/admin/settings' && method === 'GET') { const { db } = await readDb(); return json(200, { ok: true, settings: db.settings }); }
    if (apiPath === '/api/admin/settings' && method === 'POST') { let settings; await updateDb(db => { Object.assign(db.settings, body.settings || {}); settings = db.settings; }); return json(200, { ok: true, message: 'Paramètres mis à jour.', settings }); }
    if (apiPath === '/api/admin/licenses/generate' && method === 'POST') {
      const count = Math.min(50, Math.max(1, Number(body.count || 1))); const days = Math.max(1, Number(body.duration_days || 7)); let created;
      await updateDb(db => { created = []; for (let i=0;i<count;i++) { let key; do { key = standardKey(); } while (db.licenses.some(x => x.license_key === key)); const l = { id: db.nextLicenseId++, license_key: key, duration_days: days, status: 'UNUSED', created_at: now(), activated_at: null, expires_at: null, device_id: null, client_contact: body.client_contact || '', notes: body.notes || `Généré par ${user}` }; db.licenses.push(l); created.push(l); } });
      return json(200, { ok: true, created, count: created.length });
    }
    if (apiPath === '/api/admin/licenses/generate-hardware' && method === 'POST') {
      let created; try { const days = Math.max(1, Number(body.duration_days || 7)); const device = String(body.device_id || '').trim().toUpperCase(); const key = makeHardware(device, days); const exp = new Date(Date.now() + days*86400000); exp.setUTCHours(23,59,59,0); await updateDb(db => { created = { id: db.nextLicenseId++, license_key: key, duration_days: days, status: 'ACTIVE', created_at: now(), activated_at: now(), expires_at: exp.toISOString().replace('T',' ').slice(0,19), device_id: device, client_contact: body.client_contact || '', notes: body.notes || `Clé matérielle générée par ${user}` }; db.licenses.push(created); }); } catch (e) { if (e.status) return json(e.status, { detail: e.detail }); throw e; }
      return json(200, { ok: true, created: [created], count: 1 });
    }
    if (route[0] === 'api' && route[1] === 'admin' && route[2] === 'licenses' && /^\d+$/.test(route[3] || '')) {
      const id = Number(route[3]); let result = null;
      if (route.length === 5 && route[4] === 'extend' && method === 'POST') { await updateDb(db => { const l = db.licenses.find(x => x.id === id); if (!l) return; const base = l.expires_at ? Math.max(Date.now(), new Date(l.expires_at.replace(' ','T')+'Z').getTime()) : Date.now(); l.expires_at = new Date(base + Math.max(1,Number(body.extra_days||7))*86400000).toISOString().replace('T',' ').slice(0,19); l.status='ACTIVE'; result=l; }); return result ? json(200,{ok:true,message:'Licence prolongée.',license:result}) : json(404,{detail:'Licence introuvable.'}); }
      if (route.length === 5 && ['revoke','reactivate'].includes(route[4]) && method === 'POST') { await updateDb(db => { const l=db.licenses.find(x=>x.id===id); if(l){l.status=route[4]==='revoke'?'REVOKED':'ACTIVE';result=l;} }); return result ? json(200,{ok:true,message:`Licence #${id} ${route[4]==='revoke'?'révoquée':'réactivée'}.`}) : json(404,{detail:'Licence introuvable.'}); }
      if (route.length === 4 && method === 'DELETE') { await updateDb(db => { const i=db.licenses.findIndex(x=>x.id===id); if(i>=0){const [l]=db.licenses.splice(i,1);db.deleted.push(l.license_key);result=l;} }); return result ? json(200,{ok:true,message:'Licence supprimée.'}) : json(404,{detail:'Licence introuvable.'}); }
    }
    if (apiPath === '/api/admin/stats' && method === 'GET') {
      const { db } = await readDb(); const ls=db.licenses, ps=db.payments, cs=db.clients, totalRevenue=ps.filter(x=>x.status==='APPROVED').reduce((s,x)=>s+Number(x.amount_usd||0),0); const pending=ps.filter(x=>x.status==='PENDING');
      return json(200,{ok:true,stats:{active_licenses:ls.filter(x=>x.status==='ACTIVE').length,unused_licenses:ls.filter(x=>x.status==='UNUSED').length,expired_licenses:ls.filter(x=>x.status==='EXPIRED').length,revoked_licenses:ls.filter(x=>x.status==='REVOKED').length,total_licenses:ls.length,pending_payments:pending.length,approved_payments:ps.filter(x=>x.status==='APPROVED').length,rejected_payments:ps.filter(x=>x.status==='REJECTED').length,pending_mvola:pending.filter(x=>x.method==='MVOLA').length,pending_usdt:pending.filter(x=>x.method==='USDT').length,total_clients:cs.length,new_clients_this_month:cs.filter(x=>(x.first_seen||'').startsWith(new Date().toISOString().slice(0,7))).length,expiring_this_week:ls.filter(x=>x.status==='ACTIVE'&&x.expires_at&&new Date(x.expires_at.replace(' ','T')+'Z')-Date.now()<604800000&&new Date(x.expires_at.replace(' ','T')+'Z')>new Date()).length,total_revenue_usd:totalRevenue,revenue_this_month:totalRevenue,sales_7_days:[],distribution:{total_usdt:0,total_mvola:0,total:totalRevenue,pct_usdt:0,pct_mvola:0}}});
    }
    if (route[0] === 'api' && route[1] === 'admin' && route[2] === 'payments' && /^\d+$/.test(route[3]||'')) {
      const id=Number(route[3]); let result;
      await updateDb(db=>{const p=db.payments.find(x=>x.id===id); if(!p)return; if(route[4]==='reject'){p.status='REJECTED';p.notes=`${p.notes||''} Rejeté: ${body.reason||''}`;result={ok:true,message:`Paiement #${id} rejeté.`};} else if(route[4]==='approve'){if(p.status==='APPROVED'){result={ok:false,message:'Paiement déjà validé.'};return;}p.status='APPROVED';p.approved_at=now();let key;do{key=standardKey();}while(db.licenses.some(l=>l.license_key===key));const l={id:db.nextLicenseId++,license_key:key,duration_days:7,status:'UNUSED',created_at:now(),activated_at:null,expires_at:null,device_id:null,client_contact:p.sender_contact,notes:`Générée via paiement #${id}`};db.licenses.push(l);p.license_id=l.id;result={ok:true,message:'Paiement approuvé et licence créée.',license_key:key};}});
      return result ? json(result.ok===false?400:200,result) : json(404,{detail:'Paiement introuvable.'});
    }
    return json(404, { detail: 'Route inconnue' });
  } catch (error) {
    console.error('API function error:', error && error.message);
    return json(500, { detail: 'Erreur interne de l’API.' });
  }
};
