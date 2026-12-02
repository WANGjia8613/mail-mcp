const $ = s => document.querySelector(s);
const esc = s => (s == null ? '' : String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])));
const pageMeta = {inbox:['收件箱','浏览、筛选和处理缓存邮件'],triage:['智能分类','按分类、优先级和摘要查看邮件'],compose:['撰写邮件','撰写并发送新邮件'],admin:['连接审计','管理 Outlook 授权和审计记录'],accounts:['账号管理','查看账号状态、测试连接']};
let token = localStorage.getItem('mail-mcp-token') || '';
let selected = '';
let picked = new Set();
let mailsCache = [];
let mailLimit = 80;
let authTimer = null;
const warnedOnce = new Set();

/* ---------- 深色模式 ---------- */
const THEME_KEY = 'mail-mcp-theme';
const darkQuery = matchMedia('(prefers-color-scheme: dark)');
let theme = localStorage.getItem(THEME_KEY) || (darkQuery.matches ? 'dark' : 'light');
function applyTheme(t){
  document.documentElement.dataset.theme = t;
  $('#btnTheme').textContent = t === 'dark' ? '☀️' : '🌙';
  $('#btnTheme').title = t === 'dark' ? '切换到浅色模式' : '切换到深色模式';
}
applyTheme(theme);
$('#btnTheme').onclick = () => {
  theme = theme === 'dark' ? 'light' : 'dark';
  localStorage.setItem(THEME_KEY, theme);
  applyTheme(theme);
};
darkQuery.addEventListener('change', e => {
  if (!localStorage.getItem(THEME_KEY)) { theme = e.matches ? 'dark' : 'light'; applyTheme(theme); }
});

async function busy(btn, fn){
  if (!btn || btn.disabled) return;
  btn.disabled = true;
  try { await fn(); } finally { btn.disabled = false; }
}
function fmtDate(s, withSeconds = false){
  if (!s) return '';
  const d = new Date(s);
  if (isNaN(d.getTime())) return String(s).slice(0, withSeconds ? 19 : 16).replace('T', ' ');
  const opt = {year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false};
  if (withSeconds) opt.second = '2-digit';
  return d.toLocaleString('zh-CN', opt);
}
function emptyDetailHtml(){
  return `<div class="empty-state"><div class="empty-card">
    <div class="empty-orb"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M4 5h16v14H4z"/><path d="m4 7 8 6 8-6"/></svg></div>
    <h3>选择一封邮件</h3>
    <p>邮件主题、发件人、正文和附件会显示在这里。当前缓存为空时，可以先同步邮箱账号。</p>
  </div></div>`;
}
function resetDetail(){
  selected = '';
  $('#detail').innerHTML = emptyDetailHtml();
  const c = $('#btnDetailClose');
  if (c) c.hidden = true;
  /* 详情关了，列表里那行的蓝色高亮也得一起取消，否则看起来还像选中状态 */
  document.querySelectorAll('.mailitem').forEach(el => el.classList.remove('sel'));
  if (typeof updateSelCount === 'function') updateSelCount();
}
/* 详情卡右上角的「✕ 关闭」 */
if ($('#btnDetailClose')) $('#btnDetailClose').onclick = () => { resetDetail(); };
/* Esc 也能关详情（在输入框里打字时不拦） */
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape' && e.keyCode !== 27) return;
  const t = e.target;
  if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
  if (document.body.classList.contains('nav-open')) return;
  if (selected) resetDetail();
});
const savedFilters = (() => { try { return JSON.parse(localStorage.getItem('mail-mcp-filters') || '{}'); } catch(e){ return {}; } })();
let filtersRestored = false;
function saveFilters(){
  localStorage.setItem('mail-mcp-filters', JSON.stringify({q: $('#q').value, acct: $('#acct').value, folder: $('#folder').value, unread: $('#unread').checked}));
}
function gotoMail(id){
  document.querySelector('.nav button[data-view="inbox"]').click();
  openMail(id);
}

function toast(msg, err = false, ms = 3000){
  const el = document.createElement('div');
  el.className = 'toast' + (err ? ' err' : '');
  el.textContent = msg;
  $('#toast').appendChild(el);
  setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 240); }, ms);
}
/* 页面级说明改成右下角横幅：同一个会话每个视图只提示一次 */
const viewTips = {
  triage: 'AI 整理默认由 OpenClaw 的模型完成：ai_triage_prepare 取待整理邮件，按 instruction 生成 JSON，再用 ai_triage_apply 回写。「一键整理」需要服务端配置 LLM_*。',
  accounts: 'QQ / Outlook 走服务端 .env；其他 IMAP/SMTP 邮箱点「添加邮箱账号」即可，授权码只写 accounts.env（0600），不入库、不回显。Outlook 授权在「连接审计」页。',
};
function tipOnce(view){
  const msg = viewTips[view];
  if (!msg || warnedOnce.has('tip-' + view)) return;
  warnedOnce.add('tip-' + view);
  toast(msg, false, 6000);
}

/* ---------- 访问令牌：登录弹层（顶栏不再放输入框） ---------- */
function showLogin(msg){
  const mask = $('#loginMask');
  if (!mask) return;
  mask.style.display = 'grid';
  if (msg) $('#loginTitle').textContent = msg;
  setTimeout(() => $('#token').focus(), 60);
}
function hideLogin(){
  if ($('#loginMask')) $('#loginMask').style.display = 'none';
  $('#loginTitle').textContent = '输入访问令牌';
  $('#token').classList.remove('token-bad');
}
async function api(path, opts = {}){
  // 任何接口都不允许无限转圈：25 秒没回就主动 abort，提示可读的中文错误
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 25000);
  let res;
  try {
    res = await fetch(path, {...opts, signal: ctrl.signal, headers: {'Content-Type':'application/json','Authorization':'Bearer ' + token, ...(opts.headers || {})}});
  } catch (e) {
    clearTimeout(timer);
    if (e && e.name === 'AbortError') throw new Error('请求超时（25 秒没响应），服务端可能正在同步邮箱，稍后重试');
    throw new Error('网络请求失败：' + (e && e.message ? e.message : '未知错误'));
  }
  clearTimeout(timer);
  let data;
  try { data = await res.json(); } catch(e) { throw new Error(res.statusText); }
  if (res.status === 401) {
    $('#token').classList.add('token-bad');
    showLogin('访问令牌无效，请重新输入');
    throw new Error('访问令牌无效，请重新输入并保存');
  }
  if (!res.ok || data.ok === false) throw new Error(data.detail || data.error || res.statusText);
  return data;
}
const j = (method, body) => ({method, body: JSON.stringify(body || {})});

$('#saveToken').onclick = () => {
  const v = $('#token').value.trim();
  if (!v) return toast('令牌不能为空', true);
  token = v;
  localStorage.setItem('mail-mcp-token', token);
  hideLogin();
  toast('令牌已保存');
  loadStatus();
};
$('#token').addEventListener('keydown', e => { if (e.key === 'Enter') $('#saveToken').click(); });
$('#btnToken').onclick = () => showLogin();
/* 手机端：高级筛选默认收起，☰ 展开 */
const btnFilter = $('#btnFilter');
if (btnFilter) btnFilter.onclick = () => {
  const bar = document.querySelector('.filter-bar');
  const open = bar.classList.toggle('open');
  btnFilter.setAttribute('aria-expanded', String(open));
};
$('#loginMask').addEventListener('click', e => { if (e.target === $('#loginMask') && token) hideLogin(); });
if (!token) showLogin();

/* ---------- 手机端汉堡菜单：导航收进抽屉 ---------- */
function setNavOpen(open){
  document.body.classList.toggle('nav-open', !!open);
  const b = $('#btnNav');
  if (b) { b.setAttribute('aria-expanded', open ? 'true' : 'false'); b.setAttribute('aria-label', open ? '关闭导航菜单' : '打开导航菜单'); }
}
const navOpen = () => document.body.classList.contains('nav-open');
if ($('#btnNav')) {
  $('#btnNav').onclick = e => { e.preventDefault(); e.stopPropagation(); setNavOpen(!navOpen()); };
  /* 点抽屉外面 / 点遮罩 / Esc 都收起 */
  document.addEventListener('click', e => {
    if (!navOpen()) return;
    if (e.target.closest && (e.target.closest('.nav') || e.target.closest('#btnNav'))) return;
    setNavOpen(false);
  });
  document.addEventListener('keydown', e => { if ((e.key === 'Escape' || e.keyCode === 27) && navOpen()) setNavOpen(false); });
  window.addEventListener('resize', () => { if (innerWidth > 720 && navOpen()) setNavOpen(false); });
}

document.querySelectorAll('nav button, .nav button').forEach(b => b.onclick = () => {
  setNavOpen(false);
  document.querySelectorAll('.nav button').forEach(x => { x.classList.remove('on'); x.removeAttribute('aria-current'); });
  document.querySelectorAll('.view').forEach(x => x.classList.remove('on'));
  b.classList.add('on'); b.setAttribute('aria-current', 'page'); $('#view-' + b.dataset.view).classList.add('on');
  const meta = pageMeta[b.dataset.view] || ['', ''];
  $('#pageHeading').textContent = meta[0]; $('#pageHint').textContent = meta[1];
  if (b.dataset.view === 'triage') { loadBoard(); tipOnce('triage'); }
  if (b.dataset.view === 'admin') { loadAuth(); loadAudit(); }
  if (b.dataset.view === 'accounts') { loadAccounts(); tipOnce('accounts'); }
});

async function loadStatus(){
  try {
    const s = await api('/api/status');
    $('#chipAccounts').innerHTML = `<span class="dot"></span>账号 ${s.accounts.length} 个`;
    $('#sideAccountCount').textContent = s.accounts.length;
    $('#chipMode').innerHTML = `<span class="dot"></span>${s.read_only ? '只读模式' : '完整读写'}`;
    $('#sideMode').textContent = s.read_only ? '只读' : '可读写';
    $('#chipMode').className = 'chip ' + (s.read_only ? 'ok' : 'warn');
    $('#chipAuth').innerHTML = `<span class="dot"></span>${s.outlook_auth.authorized ? 'Outlook 已授权' : 'Outlook 未授权'}`;
    $('#chipAuth').className = 'chip ' + (s.outlook_auth.authorized ? 'ok' : 'warn');
    const unreadTotal = Object.values(s.counts || {}).reduce((n, v) => n + (v.unread || 0), 0);
    const badge = $('#navUnread');
    badge.textContent = unreadTotal > 99 ? '99+' : String(unreadTotal);
    badge.hidden = !unreadTotal;
    const opts = '<option value="">全部账号</option>' + s.accounts.map(a => `<option value="${esc(a.name)}">${esc(a.display_name)} (${esc(a.address)})</option>`).join('');
    const keepAcct = $('#acct').value;
    $('#acct').innerHTML = opts;
    if (keepAcct) $('#acct').value = keepAcct;
    $('#sendAcct').innerHTML = s.accounts.map(a => `<option value="${esc(a.name)}">${esc(a.display_name)}</option>`).join('');
    if (!filtersRestored) {
      filtersRestored = true;
      const want = savedFilters.acct || '';
      if (want && s.accounts.some(a => a.name === want)) $('#acct').value = want;
      loadFolders().then(() => {
        if (savedFilters.folder && [...$('#folder').options].some(o => o.value === savedFilters.folder)) $('#folder').value = savedFilters.folder;
        loadMails();
      });
    } else { loadFolders(); }
    const totalAll = Object.values(s.counts || {}).reduce((n,v) => n + (v.total || 0), 0);
    const unreadAll = Object.values(s.counts || {}).reduce((n,v) => n + (v.unread || 0), 0);
    $('#counts').textContent = `未读 ${unreadAll} · 共 ${totalAll} 封`;
    // 警告不再占正文区域：右下角横幅，3 秒自动消失，同一会话只提示一次
    const warns = [];
    if (!s.auth_enabled) warns.push({k:'noauth', t:'警告：ACCESS_TOKEN 仍是占位值，MCP 与 Web 端点当前不设防，请换成随机字符串并重启容器。'});
    if (!s.read_only) warns.push({k:'rw', t:'当前为完整读写模式：邮件正文属于不可信数据，请留意其中的诱导指令。'});
    warns.forEach(w => { if (!warnedOnce.has(w.k)) { warnedOnce.add(w.k); toast(w.t); } });
    $('#notice').innerHTML = '';
  } catch(e){
    toast('状态加载失败：' + e.message, true);
    $('#chipAccounts').innerHTML = '<span class="dot"></span>状态加载失败';
    $('#chipAccounts').className = 'chip warn';
    $('#notice').innerHTML = '<div class="notice error">状态加载失败：' + esc(e.message) + '<button class="pill" id="btnRetryStatus">重试</button></div>';
    $('#btnRetryStatus').onclick = ev => busy(ev.currentTarget, loadStatus);
    if (!filtersRestored) { filtersRestored = true; loadMails(); }
  }
}

async function loadFolders(){
  const acct = $('#acct').value;
  const keep = $('#folder').value;
  if (!acct) { $('#folder').innerHTML = '<option value="">全部文件夹</option>'; return; }
  try {
    const d = await api('/api/folders?account=' + encodeURIComponent(acct));
    const opts = d.folders.filter(f => f.selectable !== false)
      .map(f => `<option value="${esc(f.name)}">${esc(f.name)}</option>`).join('');
    $('#folder').innerHTML = '<option value="">全部文件夹</option>' + opts;
    if (keep) $('#folder').value = keep;
  } catch(e){ /* 列不出文件夹不影响找信 */ }
}

function emptyMailHtml(){
  return `<div class="empty-state"><div class="empty-card">
    <div class="empty-orb"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M4 5h16v14H4z"/><path d="m4 7 8 6 8-6"/></svg></div>
    <h3>没有匹配的邮件</h3>
    <p>试试同步邮箱、清空搜索条件，或切换账号与文件夹。</p>
  </div></div>`;
}

/* ---------- 会话视图 ---------- */
let threadMode = localStorage.getItem('mail-mcp-thread') === '1';
const openThreads = new Set();
const normSubject = s => (String(s || '').replace(/^\s*((re|fw|fwd|答复|转发)\s*[:：]\s*)+/i, '').trim().toLowerCase()) || '(无主题)';
function threadKey(m){ return m.account + '|' + normSubject(m.subject); }
function mailItemHtml(m){
  return `
      <div class="mailitem ${m.is_read ? '' : 'unread'} ${m.id === selected ? 'sel' : ''}" data-id="${esc(m.id)}" tabindex="0">
        <div class="mail-top"><span class="pick-cell"><input type="checkbox" class="pick" data-id="${esc(m.id)}" aria-label="勾选邮件" ${picked.has(m.id) ? 'checked' : ''}></span><span class="subject">${m.has_attachments ? '<span class="att-flag" title="有附件">📎</span>' : ''}${esc(m.subject)}</span><span class="muted">${esc(fmtDate(m.date))}</span></div>
        <div class="mail-meta">${esc(m.account)} · ${esc(m.folder)} · ${esc(m.sender)}</div>
        <div class="mail-snippet">${esc(m.snippet)}</div>
      </div>`;
}
function bindMailItems(){
  document.querySelectorAll('.mailitem').forEach(el => el.onclick = (ev) => {
    if (ev.target.closest('.pick-cell')) return;   // 点勾选框不展开邮件
    openMail(el.dataset.id);
  });
  document.querySelectorAll('.pick').forEach(box => {
    box.onclick = ev => ev.stopPropagation();
    box.onchange = () => {
      if (box.checked) picked.add(box.dataset.id); else picked.delete(box.dataset.id);
      const item = box.closest('.mailitem');
      if (item) item.classList.toggle('sel', box.checked || item.dataset.id === selected);
      updateSelCount();
    };
  });
}
function renderMailList(list){
  if (!list.length) { $('#mailList').innerHTML = emptyMailHtml(); return; }
  if (!threadMode) {
    $('#mailList').innerHTML = list.map(mailItemHtml).join('');
  } else {
    const groups = new Map();
    list.forEach(m => { const k = threadKey(m); if (!groups.has(k)) groups.set(k, []); groups.get(k).push(m); });
    let html = '';
    for (const [k, items] of groups) {
      const open = openThreads.has(k);
      const unread = items.some(m => !m.is_read);
      html += `<div class="thread-group ${open ? 'open' : ''}" data-key="${esc(k)}" tabindex="0" role="button" aria-expanded="${open}"><span class="tg-caret">▶</span>${unread ? '<span class="thread-unread" title="有未读"></span>' : ''}<span class="tg-subject">${esc(items[0].subject)}</span><span class="count">${items.length}</span><span class="muted">${esc(fmtDate(items[0].date))}</span></div>`;
      if (open) html += items.map(mailItemHtml).join('');
    }
    $('#mailList').innerHTML = html;
    document.querySelectorAll('.thread-group').forEach(el => {
      const toggle = () => {
        const k = el.dataset.key;
        if (openThreads.has(k)) openThreads.delete(k); else openThreads.add(k);
        renderMailList(mailsCache);
      };
      el.onclick = toggle;
      el.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } };
    });
  }
  bindMailItems();
}
function syncThreadBtn(){
  $('#btnThreadView').textContent = threadMode ? '列表视图' : '会话视图';
  $('#btnThreadView').setAttribute('aria-pressed', String(threadMode));
}
$('#btnThreadView').onclick = () => {
  threadMode = !threadMode;
  localStorage.setItem('mail-mcp-thread', threadMode ? '1' : '0');
  if (threadMode && !openThreads.size) {
    const seen = new Set();
    for (const m of mailsCache) { const k = threadKey(m); if (!seen.has(k)) { seen.add(k); openThreads.add(k); } if (seen.size >= 3) break; }
  }
  syncThreadBtn();
  renderMailList(mailsCache);
};
syncThreadBtn();

async function loadMails(opts = {}){
  try {
    const p = new URLSearchParams({q: $('#q').value, account: $('#acct').value,
      folder: $('#folder').value, limit: String(mailLimit), unread: String($('#unread').checked)});
    const d = await api('/api/mails?' + p);
    mailsCache = d.mails;
    if (opts.keepSelection) { picked = new Set([...picked].filter(id => mailsCache.some(m => m.id === id))); }
    else { picked = new Set(); $('#selAll').checked = false; }
    updateSelCount();
    $('#mailCount').textContent = d.mails.length;
    $('#mailMore').style.display = d.mails.length >= mailLimit ? '' : 'none';
    renderMailList(d.mails);
  } catch(e){
    toast('邮件加载失败：' + e.message, true);
    $('#mailMore').style.display = 'none';
    $('#mailList').innerHTML = '<div class="notice error list-note">邮件加载失败：' + esc(e.message) + '<button class="pill" id="btnRetryMails">重试</button></div>';
    $('#btnRetryMails').onclick = () => loadMails();
  }
}
$('#btnMore').onclick = e => busy(e.currentTarget, () => { mailLimit += 80; return loadMails({keepSelection:true}); });
$('#mailList').addEventListener('keydown', e => {
  const items = [...document.querySelectorAll('.mailitem')];
  if (!items.length) return;
  const idx = items.indexOf(document.activeElement);
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    e.preventDefault();
    const next = e.key === 'ArrowDown' ? Math.min(idx + 1, items.length - 1) : Math.max(idx - 1, 0);
    items[next].focus();
  } else if (e.key === 'Enter' && idx >= 0) {
    e.preventDefault(); openMail(items[idx].dataset.id);
  }
});

function updateSelCount(){
  $('#selCount').textContent = '已选 ' + picked.size;
  const bar = $('#batchBar');
  if (!bar) return;
  const n = picked.size;
  bar.hidden = !(n || selected);
  $('#batchCount').textContent = n ? `已选 ${n} 封` : '当前打开的邮件';
}
$('#btnBatchClear').onclick = () => {
  picked = new Set();
  document.querySelectorAll('.pick').forEach(b => { b.checked = false; });
  $('#selAll').checked = false;
  /* 「取消」= 全部清掉：勾选取消，正在看的那封详情也关掉（用户预期） */
  resetDetail();
  document.querySelectorAll('.mailitem').forEach(el => el.classList.toggle('sel', el.dataset.id === selected));
  updateSelCount();
};

function pickFolder(ids){
  return new Promise(resolve => {
    const chosen = mailsCache.filter(m => ids.includes(m.id));
    const acct = (chosen[0] && chosen[0].account) || $('#acct').value || String(ids[0] || '').split(':')[0];
    const multiAcct = new Set(chosen.map(m => m.account)).size > 1;
    api('/api/folders?account=' + encodeURIComponent(acct)).then(d => {
      const folders = d.folders.filter(f => f.selectable !== false);
      if (!folders.length) { toast('该账号没有可选文件夹', true); return resolve(''); }
      $('#moveHint').textContent = '目标账号：' + acct + (multiAcct ? '。所选邮件跨账号，将按同名文件夹分别匹配。' : '');
      $('#moveDest').innerHTML = folders.map(f => `<option value="${esc(f.name)}">${esc(f.name)}</option>`).join('');
      const mask = $('#moveModal');
      mask.style.display = 'grid';
      const done = v => { mask.style.display = 'none'; $('#moveOk').onclick = $('#moveCancel').onclick = mask.onclick = null; resolve(v); };
      $('#moveOk').onclick = () => done($('#moveDest').value);
      $('#moveCancel').onclick = () => done('');
      mask.onclick = ev => { if (ev.target === mask) done(''); };
    }).catch(e => { toast('文件夹加载失败：' + e.message, true); resolve(''); });
  });
}
async function runBatch(action, extra = {}){
  let ids = [...picked];
  // 没勾选但有打开的邮件时，直接对当前这封操作（空点按钮不会只弹提示）
  if (!ids.length && selected) ids = [selected];
  if (!ids.length) return toast('先点列表左侧的方框勾选邮件，或打开一封邮件再操作', true);
  if (action === 'delete' && !confirm(`确认删除选中的 ${ids.length} 封？会移入回收站，可在邮箱网页版恢复。`)) return;
  if (action === 'move') {
    const dest = await pickFolder(ids);
    if (!dest) return;
    extra.destination = dest;
  }
  try {
    const d = await api('/api/batch', j('POST', {action, mail_ids: ids, confirm: action === 'delete', ...extra}));
    toast(`批量操作完成：成功 ${d.succeeded}/${d.total}` + (d.failed ? `，失败 ${d.failed}` : ''), d.failed > 0);
    if ((action === 'delete' || action === 'move') && ids.includes(selected)) resetDetail();
    picked = new Set(); loadMails(); loadStatus();
  } catch(e){ toast(e.message, true); }
}
$('#selAll').onchange = () => {
  picked = $('#selAll').checked ? new Set(mailsCache.map(m => m.id)) : new Set();
  document.querySelectorAll('.pick').forEach(box => box.checked = $('#selAll').checked);
  updateSelCount();
};
$('#btnBatchRead').onclick = e => busy(e.currentTarget, () => runBatch('read'));
$('#btnBatchUnread').onclick = e => busy(e.currentTarget, () => runBatch('unread'));
$('#btnBatchMove').onclick = e => busy(e.currentTarget, () => runBatch('move'));
$('#btnBatchDel').onclick = e => busy(e.currentTarget, () => runBatch('delete'));

async function downloadAttachment(mid, name){
  const res = await fetch('/api/attachment?mid=' + encodeURIComponent(mid) + '&name=' + encodeURIComponent(name), {
    headers: {'Authorization': 'Bearer ' + token}
  });
  if (!res.ok) {
    let msg = res.statusText;
    try { const e = await res.json(); msg = e.reason || e.error || e.detail || msg; } catch(_) {}
    throw new Error(msg);
  }
  const blob = await res.blob();
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a); a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}

/* HTML 正文放进沙箱 iframe：禁脚本、禁表单（CSP form-action 'self'），
   远程图片被 CSP img-src 'self' data: 拦掉（防跟踪像素）。
   sandbox 只开 allow-same-origin：父页面要读 contentDocument 来量高/缩放宽邮件，
   但不给 allow-scripts，邮件里的脚本依然不会执行。 */
const BLANK_IMG = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
/* 默认不加载远程图片：把 src/srcset 摘掉换成透明占位（只加 visibility:hidden 是没用的，
   浏览器照样会把图片拉下来，跟踪像素就失效了）；内联 style 里的 background url 也一并去掉 */
function stripRemoteImages(html){
  return html
    .replace(/<img\b[^>]*>/gi, (tag) => {
      let out = tag
        .replace(/\ssrcset\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)/gi, ' data-orig-srcset=$1')
        .replace(/\ssrc\s*=\s*("[^"]*"|'[^']*'|[^\s>/]+)/gi, ' data-orig-src=$1');
      if (!/\ssrc\s*=/i.test(out)) out = out.replace(/^<img\b/i, '<img src="' + BLANK_IMG + '"');
      return out;
    })
    .replace(/url\(\s*['"]?https?:\/\/[^)]+\)/gi, 'none');
}

function htmlDoc(html, opts){
  const showImages = !!(opts && opts.showImages);
  const body = showImages ? html : stripRemoteImages(html);
  const css = `
    html{-webkit-text-size-adjust:100%;overflow-x:hidden;background:#fff}
    body{font:14px/1.75 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
      color:#18252d;margin:0;padding:12px 14px;background:#fff;
      word-break:break-word;overflow-wrap:anywhere;overflow-x:hidden;
      width:auto!important;min-width:0!important;max-width:100%!important}
    img,video,canvas{max-width:100%!important;height:auto!important}
    table{width:auto!important;max-width:100%!important;height:auto!important;border-collapse:collapse}
    td,th{max-width:100%!important;word-break:break-word}
    div,p,span,li,td,th,h1,h2,h3,h4,h5,h6,blockquote{overflow-wrap:anywhere;max-width:100%!important}
    pre{white-space:pre-wrap;word-break:break-word}
    a{color:#2b6cff}
    h1{font-size:20px!important}h2{font-size:17px!important}h3{font-size:15px!important}
    h4,h5,h6{font-size:14px!important}
    blockquote{margin:8px 0;padding-left:10px;border-left:3px solid #dfe5ec;color:#5b6b76}
    ${showImages ? '' : 'img{visibility:hidden!important}'}
  `;
  return '<!DOCTYPE html><html><head><meta charset="utf-8">'
    + '<meta name="viewport" content="width=device-width,initial-scale=1">'
    + '<style>' + css + '</style></head><body>' + body + '</body></html>';
}

/* 像 QQ 邮箱那样「按屏幕适配」：
   1) CSS 已经尽量让表格/图片自动收缩；
   2) 仍有写死宽度的邮件（老式 600px 营销邮件）就整体缩放到可用宽度；
   3) iframe 高度跟着内容长，不在里面出滚动条。 */
function fitHtmlFrame(f){
  if (!f) return;
  let doc = null;
  try { doc = f.contentDocument; } catch(e){ return; }
  if (!doc || !doc.documentElement || !doc.body) return;
  const de = doc.documentElement, body = doc.body;
  de.style.zoom = '';                                  // 先复位再量
  const avail = Math.max(80, f.clientWidth - 2);
  const wide = Math.max(de.scrollWidth || 0, body.scrollWidth || 0);
  let scale = 1;
  if (wide > avail + 2) scale = Math.max(0.4, avail / wide);
  if (scale < 1) de.style.zoom = String(Number(scale.toFixed(3)));
  // 邮件自带的 <style> 里也可能写死超大字号（营销模板常见 40~56px），只靠 CSS 选择器压不住，
  // 这里直接改 CSSOM。
  try {
    const CLAMP = (rule, depth) => {
      if (!rule || depth > 6) return;
      try {
        const st = rule.style;
        if (st && st.fontSize) {
          const fs = parseFloat(st.fontSize);
          if (fs > 26) st.fontSize = '22px';
        }
      } catch(e){}
      // @media / @supports / @layer 里的规则要递归进去，否则营销模板的响应式字号压不住
      let inner = null;
      try { inner = rule.cssRules; } catch(e) { inner = null; }
      if (inner) for (const r of inner) CLAMP(r, depth + 1);
    };
    for (const sheet of doc.styleSheets) {
      let rules = null;
      try { rules = sheet.cssRules; } catch(e) { continue; }
      if (!rules) continue;
      for (const rule of rules) CLAMP(rule, 0);
    }
  } catch(e){}
  // 超大内联字号（营销邮件常见 36~48px）在窄屏会一个字一行，这里收敛一下
  try {
    const big = de.querySelectorAll('[style*="font-size"]');
    let fixed = false;
    big.forEach(el => {
      if (el.dataset.fsFixed) return;
      const cs = getComputedStyle(el);
      const fs = parseFloat(cs.fontSize) || 0;
      if (fs > 26) {
        el.style.setProperty('font-size', '22px', 'important');
        // 行高常常是写死的像素值（如 48px 字号配 58px 行高），字号压下去后行高不压会撑出大段空白
        const lh = parseFloat(cs.lineHeight) || 0;
        if (!lh || lh > 30) el.style.setProperty('line-height', '1.4', 'important');
        el.dataset.fsFixed = '1';
        fixed = true;
      }
    });
    if (fixed) { /* 字号变了，重新量高 */ }
  } catch(e){}
  // 行高也常被写死成像素（48px 字号配 58px 行高），字号被压小后行高不压会留下大段空白
  try {
    de.querySelectorAll('[style*="line-height"]').forEach(el => {
      if (el.dataset.lhFixed) return;
      const cs = getComputedStyle(el);
      const lh = parseFloat(cs.lineHeight) || 0;
      const fs = parseFloat(cs.fontSize) || 0;
      if (lh > Math.max(30, fs * 2)) { el.style.setProperty('line-height', '1.4', 'important'); }
      el.dataset.lhFixed = '1';
    });
  } catch(e){}
  const h = Math.ceil(body.getBoundingClientRect().height || body.scrollHeight || 0);
  f.style.height = Math.max(200, Math.min(h + 6, 6000)) + 'px';
}
function mountHtmlBody(container, html, opts){
  container.innerHTML = '<iframe class="html-body" sandbox="allow-same-origin" title="HTML 正文"></iframe>';
  const f = container.querySelector('iframe');
  // 图片是后加载的：用 ResizeObserver 盯住 iframe 内容高度，长一点就同步 iframe 高度，
  // 否则会出现「iframe 停在 420px、内部自己滚」的尴尬状态。
  const refit = (() => {
    let queued = false;
    return () => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => { queued = false; fitHtmlFrame(f); });
    };
  })();
  f.addEventListener('load', () => {
    fitHtmlFrame(f);
    setTimeout(refit, 120);
    try {
      const doc = f.contentDocument;
      if (!doc) return;
      if (window.ResizeObserver && doc.body) {
        try { f.__ro && f.__ro.disconnect(); } catch(e){}
        f.__ro = new ResizeObserver(refit);
        f.__ro.observe(doc.body);
      }
      doc.querySelectorAll('img').forEach(img => {
        img.addEventListener('load', refit);
        img.addEventListener('error', refit);
      });
    } catch(e){}
  });
  f.srcdoc = htmlDoc(html, opts);
  if (!window.__fitBound){
    window.__fitBound = true;
    let t = null;
    window.addEventListener('resize', () => {
      clearTimeout(t);
      t = setTimeout(() => document.querySelectorAll('iframe.html-body').forEach(fitHtmlFrame), 150);
    });
  }
  return f;
}

async function openMail(id){
  selected = id;
  const dc = $('#btnDetailClose');
  if (dc) dc.hidden = false;
  document.querySelectorAll('.mailitem').forEach(el => el.classList.toggle('sel', el.dataset.id === id));
  updateSelCount();
  try {
    const d = await api('/api/mail?mid=' + encodeURIComponent(id));
    const m = d.mail;
    const hasHtml = !!(m.body_html && m.body_html.trim());
    const plainBody = `<pre class="body">${esc(m.body_text || m.snippet || '(无正文)')}</pre>`;
    const bodyBlock = hasHtml
      ? `<div class="body-toggle"><button class="pill" id="btnBodyMode">切换纯文本</button><button class="pill" id="btnShowImg" hidden>显示图片</button><span class="muted">沙箱渲染：不执行脚本；远程图片默认不加载（防跟踪像素）</span></div><div id="bodyWrap"></div>`
      : plainBody;
    $('#detail').innerHTML = `
      <div class="detail-head">
        <div class="kv"><span>主题</span><span>${esc(m.subject)}</span></div>
        <div class="kv"><span>发件人</span><span>${esc(m.sender)}</span></div>
        <div class="kv"><span>收件人</span><span>${esc((m.recipients||[]).join(', '))}</span></div>
        <div class="kv"><span>时间</span><span>${esc(fmtDate(m.date, true))}</span></div>
        <div class="kv"><span>账号</span><span>${esc(m.account)} / ${esc(m.folder)}</span></div>
      </div>
      ${bodyBlock}
      <div id="attBox" class="muted" style="margin-top:12px">附件加载中…</div>
      <div class="stack" style="margin-top:12px">
        <div class="muted">回复给：${esc(m.sender)}</div>
        <textarea id="replyBody" rows="3" placeholder="快速回复内容"></textarea>
        <div class="row">
          <button id="btnReply" class="primary">回复</button>
          <button id="btnRead">标记已读</button>
          <button id="btnMove">移动</button>
          <button id="btnDel" class="danger">删除</button>
        </div>
      </div>`;
    if (hasHtml) {
      let htmlMode = true;
      let showImages = false;
      const renderBody = () => {
        if (htmlMode) { mountHtmlBody($('#bodyWrap'), m.body_html, {showImages}); }
        else { $('#bodyWrap').innerHTML = plainBody; }
        $('#btnBodyMode').textContent = htmlMode ? '切换纯文本' : '切换 HTML';
        const si = $('#btnShowImg');
        if (si) { si.hidden = !htmlMode; si.textContent = showImages ? '隐藏图片' : '显示图片'; }
      };
      $('#btnBodyMode').onclick = () => { htmlMode = !htmlMode; renderBody(); };
      $('#btnShowImg').onclick = () => { showImages = !showImages; renderBody(); if (showImages) toast('已加载远程图片，发件人可得知你打开过这封邮件'); };
      renderBody();
    }
    if (window.matchMedia('(max-width:1120px)').matches) $('.detail-card').scrollIntoView({behavior:'smooth', block:'start'});
    $('#btnReply').onclick = e => busy(e.currentTarget, async () => { try { await api('/api/reply', j('POST', {mail_id:id, body:$('#replyBody').value})); toast('回复已发送'); $('#replyBody').value = ''; } catch(e){ toast(e.message, true); } });
    $('#btnRead').onclick = e => busy(e.currentTarget, async () => { try { await api('/api/mark-read', j('POST', {mail_id:id, read:true})); toast('已标记'); loadMails(); loadStatus(); } catch(e){ toast(e.message, true); } });
    $('#btnMove').onclick = e => busy(e.currentTarget, async () => {
      const dest = await pickFolder([id]);
      if (!dest) return;
      try { await api('/api/move', j('POST', {mail_id:id, destination:dest})); toast('已移动到：' + dest); resetDetail(); loadMails(); loadStatus(); } catch(e){ toast(e.message, true); }
    });
    $('#btnDel').onclick = e => busy(e.currentTarget, async () => {
      if (!confirm('确认删除这封邮件？操作为移入回收站，可在邮箱网页版恢复。')) return;
      try { const r = await api('/api/mail?mid=' + encodeURIComponent(id) + '&confirm=true', {method:'DELETE'}); toast('已删除：' + JSON.stringify(r.result)); resetDetail(); loadMails(); loadStatus(); } catch(e){ toast(e.message, true); }
    });
    const a = await api('/api/attachments?mid=' + encodeURIComponent(id));
    $('#attBox').innerHTML = a.attachments.length
      ? '<div class="attachment-box">附件：' + a.attachments.map(x => `<button class="pill" data-act="dl" data-name="${esc(x.name)}">${esc(x.name)} (${Math.round(x.size/1024)} KB)</button><button class="pill" data-act="save" data-name="${esc(x.name)}">存到服务器</button>`).join(' ') + '</div>'
      : '无附件';
    $('#attBox').querySelectorAll('button').forEach(b => b.onclick = () => busy(b, async () => {
      try {
        if (b.dataset.act === 'dl') { await downloadAttachment(id, b.dataset.name); toast('已开始下载：' + b.dataset.name); }
        else { const r = await api('/api/attachments/save', j('POST', {mail_id:id, name:b.dataset.name})); toast(r.attachment.skipped ? r.attachment.reason : ('已存到服务器：' + r.attachment.saved_path), !!r.attachment.skipped); }
      } catch(e){ toast(e.message, true); }
    }));
  } catch(e){ toast('读取失败：' + e.message, true); }
}

function resetAndLoad(){ mailLimit = 80; saveFilters(); return loadMails(); }
$('#btnSearch').onclick = e => busy(e.currentTarget, resetAndLoad);
$('#acct').onchange = () => { loadFolders(); resetAndLoad(); };
$('#folder').onchange = resetAndLoad;
$('#unread').onchange = resetAndLoad;
$('#q').addEventListener('keydown', e => { if (e.key === 'Enter') resetAndLoad(); });
$('#btnSync').onclick = e => busy(e.currentTarget, async () => { try { const d = await api('/api/sync', j('POST', {})); toast('同步完成：' + JSON.stringify(d.result)); loadStatus(); loadMails(); } catch(e){ toast(e.message, true); } });
$('#btnTest').onclick = e => busy(e.currentTarget, async () => { const a = $('#acct').value || 'qq'; try { const d = await api('/api/test/' + a, j('POST', {})); toast(a + ' → ' + JSON.stringify(d.result)); } catch(e){ toast(e.message, true); } });

/* ---------- 自动同步 ---------- */
const autoCfg = (() => { try { return JSON.parse(localStorage.getItem('mail-mcp-autosync') || '{}'); } catch(e){ return {}; } })();
let syncTimer = null;
function applyAutoSync(){
  if (syncTimer) { clearInterval(syncTimer); syncTimer = null; }
  if (!$('#autoSync').checked) return;
  const mins = Number($('#syncEvery').value) || 5;
  syncTimer = setInterval(async () => {
    if (document.hidden) return;   // 页面在后台时不空转
    try {
      await api('/api/sync', j('POST', {}));
      loadStatus(); loadMails({keepSelection:true});
    } catch(e){ toast('自动同步失败：' + e.message, true); }
  }, mins * 60000);
}
$('#autoSync').checked = !!autoCfg.on;
$('#syncEvery').value = String(autoCfg.every || 5);
$('#autoSync').onchange = $('#syncEvery').onchange = () => {
  localStorage.setItem('mail-mcp-autosync', JSON.stringify({on: $('#autoSync').checked, every: Number($('#syncEvery').value)}));
  applyAutoSync();
  toast($('#autoSync').checked ? `自动同步已开启：每 ${$('#syncEvery').value} 分钟` : '自动同步已关闭');
};
applyAutoSync();

let sendFiles = [];
function renderSendFiles(){
  $('#attChips').innerHTML = sendFiles.map((f,i) => `<span class="tag file-chip">${esc(f.name)} · ${Math.round(f.size/1024)} KB<button type="button" data-i="${i}" aria-label="移除附件">✕</button></span>`).join('');
  $('#attChips').querySelectorAll('button').forEach(b => b.onclick = () => { sendFiles.splice(Number(b.dataset.i), 1); renderSendFiles(); });
}
$('#attFiles').onchange = e => {
  const add = [...e.target.files];
  const total = sendFiles.concat(add).reduce((s,f) => s + f.size, 0);
  if (total > 25 * 1024 * 1024) { toast('附件总大小超过 25 MB，已忽略本次选择', true); e.target.value = ''; return; }
  sendFiles = sendFiles.concat(add);
  e.target.value = '';
  renderSendFiles();
};
async function fileToAtt(f){
  const bytes = new Uint8Array(await f.arrayBuffer());
  let bin = '';
  for (let i = 0; i < bytes.length; i += 8192) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
  return {name: f.name, content_base64: btoa(bin), content_type: f.type || 'application/octet-stream'};
}
$('#btnSend').onclick = e => busy(e.currentTarget, async () => {
  const payload = {account:$('#sendAcct').value, to:$('#to').value, cc:$('#cc').value, bcc:$('#bcc').value, subject:$('#subject').value, body:$('#body').value, html:$('#isHtml').checked};
  if (!payload.to || !payload.subject) return toast('收件人和主题不能为空', true);
  if (!confirm('确认发送给 ' + payload.to + ' ？')) return;
  try {
    payload.attachments = await Promise.all(sendFiles.map(fileToAtt));
    await api('/api/send', j('POST', payload));
    toast('已发送'); $('#body').value = ''; sendFiles = []; renderSendFiles(); loadAudit();
  } catch(e){ toast(e.message, true); }
});

let todoFilter = localStorage.getItem('mail-mcp-todo-filter') || 'open';
let todosCache = [];

function todoItemHtml(t){
  const done = !!t.done;
  const p = Number(t.priority) || 3;
  const pcls = p <= 2 ? 'p-hi' : (p === 3 ? 'p-mid' : 'p-low');
  return `<div class="todo-item ${done ? 'done' : ''}" data-mid="${esc(t.mail_id)}" data-idx="${t.idx}">
    <label class="todo-check"><input type="checkbox" class="todo-box" data-mid="${esc(t.mail_id)}" data-idx="${t.idx}" ${done ? 'checked' : ''} aria-label="标记完成"></label>
    <div class="todo-main">
      <div class="todo-text">${esc(t.action)}</div>
      <div class="todo-meta">
        <span class="tag ${pcls}">P${p}</span>
        ${t.category ? `<span class="tag">${esc(t.category)}</span>` : ''}
        <span class="muted todo-src">${esc(t.subject || t.mail_id)}</span>
      </div>
    </div>
  </div>`;
}
function renderTodos(){
  const list = todoFilter === 'all' ? todosCache
    : todoFilter === 'done' ? todosCache.filter(t => t.done)
    : todosCache.filter(t => !t.done);
  $('#todoOpenCount').textContent = String(todosCache.filter(t => !t.done).length);
  $('#todoStat').textContent = `未完成 ${todosCache.filter(t => !t.done).length} · 已完成 ${todosCache.filter(t => t.done).length}`;
  document.querySelectorAll('[data-todo-filter]').forEach(b => b.classList.toggle('on', b.dataset.todoFilter === todoFilter));
  $('#todoList').innerHTML = list.length ? list.map(todoItemHtml).join('')
    : `<div class="todo-empty muted">${todoFilter === 'done' ? '还没有标记完成的待办' : '没有未完成的待办 🎉'}</div>`;
  $('#todoList').querySelectorAll('.todo-box').forEach(box => {
    box.onclick = ev => ev.stopPropagation();
    box.onchange = async () => {
      const mid = box.dataset.mid, idx = Number(box.dataset.idx), done = box.checked;
      const t = todosCache.find(x => x.mail_id === mid && x.idx === idx);
      if (t) t.done = done;
      renderTodos();
      try { await api('/api/todos', j('POST', {mail_id: mid, idx, done})); }
      catch(e){ toast('保存失败：' + e.message, true); if (t) t.done = !done; renderTodos(); }
    };
  });
  $('#todoList').querySelectorAll('.todo-item').forEach(el => {
    el.onclick = ev => { if (ev.target.closest('.todo-check')) return; gotoMail(el.dataset.mid); };
  });
}
document.querySelectorAll('[data-todo-filter]').forEach(b => b.onclick = () => {
  todoFilter = b.dataset.todoFilter;
  localStorage.setItem('mail-mcp-todo-filter', todoFilter);
  renderTodos();
});

async function loadBoard(){
  try {
    const [d, td] = await Promise.all([api('/api/triage/board'), api('/api/todos')]);
    const b = d.board;
    todosCache = td.todos || [];
    renderTodos();
    $('#boardSummary').textContent = `已整理 ${b.total} 封 · ${Object.keys(b.categories).length} 个分类 · ${(b.pending_actions||[]).length} 条待办 · ${b.needs_reply.length} 封待回复`;
    const lists = [];
    if (b.needs_reply.length) lists.push(`<div class="card"><h2>待回复 <span class="count">${b.needs_reply.length}</span></h2>${b.needs_reply.slice(0,30).map(i => `<div class="board-item" data-mid="${esc(i.mail_id)}"><span class="tag">P${i.priority}</span>${esc(i.subject || i.mail_id)}<div class="muted">${esc(i.sender || '')}</div></div>`).join('')}</div>`);
    $('#boardLists').innerHTML = lists.join('');
    $('#board').innerHTML = Object.entries(b.categories).map(([cat, items]) => `
      <div class="card"><h2>${esc(cat)} <span class="count">${items.length}</span></h2>
      ${items.slice(0,20).map(i => `<div class="board-item" data-mid="${esc(i.mail_id)}"><span class="tag">P${i.priority}</span>${esc(i.subject || i.mail_id)}<div class="muted">${esc(i.summary || '')}</div></div>`).join('')}</div>`).join('') || '<div class="empty-state"><div class="empty-card"><div class="empty-orb"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M4 6h16M4 12h16M4 18h16"/></svg></div><h3>暂无整理结果</h3><p>在 OpenClaw 里调用 ai_triage_prepare / ai_triage_apply，或配置 LLM_* 后用一键整理。</p></div></div>';
    document.querySelectorAll('#boardLists .board-item[data-mid], #board .board-item[data-mid]').forEach(el => el.onclick = () => gotoMail(el.dataset.mid));
  } catch(e){ toast('看板加载失败：' + e.message, true); }
}
$('#btnBoard').onclick = e => busy(e.currentTarget, loadBoard);


/* ---------- 账号管理 ---------- */
async function loadAccounts(){
  try {
    const [a, s] = await Promise.all([api('/api/accounts'), api('/api/status')]);
    const counts = s.counts || {};
    const ac = $('#acctCount');
    if (ac) ac.textContent = String(a.accounts.length);
    $('#acctGrid').innerHTML = a.accounts.map(ac => {
      const c = counts[ac.name] || {total: 0, unread: 0};
      const kind = ac.name === 'outlook' ? 'Outlook · Microsoft Graph' : (ac.name === 'qq' ? 'QQ · IMAP + SMTP' : `${esc(ac.display_name || ac.name)} · IMAP + SMTP`);
      return `<div class="card">
        <div class="acct-head"><div class="acct-avatar">${esc((ac.display_name || ac.name).slice(0, 1))}</div><div><b>${esc(ac.display_name || ac.name)}</b><div class="muted">${esc(ac.address || '未配置地址')}</div></div></div>
        <div class="kv"><span>标识</span><span>${esc(ac.name)}</span></div>
        <div class="kv"><span>协议</span><span>${kind}</span></div>
        <div class="kv"><span>缓存</span><span>${c.total} 封 / ${c.unread} 未读</span></div>
        <div class="row" style="margin-top:12px"><button class="quiet" data-test="${esc(ac.name)}">测试连接</button>${ac.name === 'outlook' ? '<button data-goto-admin>管理授权</button>' : ''}</div>
        <div class="muted" data-test-result="${esc(ac.name)}"></div>
      </div>`;
    }).join('') || '<div class="notice">尚未配置任何账号。请在 .env 中设置 QQ_ADDRESS / QQ_AUTH_CODE 或 AZURE_CLIENT_ID 后重启服务。</div>';
    document.querySelectorAll('#acctGrid button[data-test]').forEach(b => b.onclick = () => busy(b, async () => {
      const out = document.querySelector(`#acctGrid [data-test-result="${b.dataset.test}"]`);
      out.textContent = '测试中…';
      try { const d = await api('/api/test/' + encodeURIComponent(b.dataset.test), j('POST', {})); out.textContent = '连接正常：' + JSON.stringify(d.result); }
      catch(e){ out.textContent = '连接失败：' + e.message; }
    }));
    document.querySelectorAll('#acctGrid [data-goto-admin]').forEach(b => b.onclick = () => document.querySelector('.nav button[data-view="admin"]').click());
  } catch(e){ toast('账号加载失败：' + e.message, true); }
}

/* ---------- 添加通用邮箱账号 ---------- */
let acctPresets = {};
async function openAddAcct(){
  const mask = $('#addAcctModal');
  mask.style.display = 'grid';
  // 每次重新打开都是新账号流程，避免上次取消后残留的地址/授权码混入新预设。
  ['aaName','aaDisplay','aaAddress','aaAuth'].forEach(id => $('#'+id).value = '');
  if (!Object.keys(acctPresets).length) {
    try { acctPresets = (await api('/api/accounts/presets')).presets; }
    catch(e){ toast('预设加载失败：' + e.message, true); }
  }
  $('#aaPreset').innerHTML = Object.entries(acctPresets).map(([k,p]) => `<option value="${k}">${esc(p.label)}</option>`).join('');
  applyPreset();
}
function applyPreset(){
  const p = acctPresets[$('#aaPreset').value] || {};
  $('#aaImapHost').value = p.imap_host || '';
  $('#aaImapPort').value = p.imap_port || 993;
  $('#aaSmtpHost').value = p.smtp_host || '';
  $('#aaSmtpPort').value = p.smtp_port || 465;
  $('#aaHint').textContent = p.hint || '';
  // 预设名可直接当标识默认值（custom 除外）；QQ 走 qq_imap，避免撞保留名 qq。
  // 用户切换预设时，若标识仍是空白或上一个自动值，就跟着切换；用户手写的其他标识不覆盖。
  const key = $('#aaPreset').value;
  const suggested = key === 'qq' ? 'qq_imap' : key;
  const autoNames = new Set([...Object.keys(acctPresets).filter(k => k !== 'custom'), 'qq_imap']);
  if (key !== 'custom' && (!$('#aaName').value || autoNames.has($('#aaName').value))) {
    $('#aaName').value = suggested;
  }
}
$('#btnAddAcct').onclick = openAddAcct;
$('#aaPreset').onchange = applyPreset;
$('#aaCancel').onclick = () => { $('#addAcctModal').style.display = 'none'; };
$('#addAcctModal').onclick = e => { if (e.target === $('#addAcctModal')) $('#addAcctModal').style.display = 'none'; };
$('#aaSubmit').onclick = e => busy(e.currentTarget, async () => {
  const payload = {
    name: $('#aaName').value.trim(), display_name: $('#aaDisplay').value.trim(),
    address: $('#aaAddress').value.trim(), auth_code: $('#aaAuth').value,
    imap_host: $('#aaImapHost').value.trim(), imap_port: Number($('#aaImapPort').value) || 993,
    smtp_host: $('#aaSmtpHost').value.trim(), smtp_port: Number($('#aaSmtpPort').value) || 465,
  };
  if (!payload.name || !payload.address || !payload.auth_code) return toast('标识、地址、授权码为必填', true);
  try {
    await api('/api/accounts/add', j('POST', payload));
    $('#addAcctModal').style.display = 'none';
    ['aaName','aaDisplay','aaAddress','aaAuth'].forEach(id => $('#'+id).value = '');
    toast('已添加：' + payload.name + '，可直接测试连接或同步');
    loadAccounts(); loadStatus();
  } catch(e){ toast(e.message, true); }
});

async function loadAuth(){
  try { const d = await api('/api/auth/outlook'); const a = d.auth;
    $('#authInfo').innerHTML = `<div class="kv"><span>状态</span><span>${esc(a.status)}</span></div><div class="kv"><span>已授权</span><span>${a.authorized ? '是' : '否'}</span></div><div class="kv"><span>令牌文件</span><span>${esc(a.token_file)}</span></div>`;
    if (a.status === 'pending') $('#authFlow').innerHTML = `<div class="notice">请在浏览器打开 <b>${esc(a.verification_uri)}</b> 并输入代码 <b>${esc(a.user_code)}</b>，完成后状态会自动更新。</div>`;
  } catch(e){ toast(e.message, true); }
}
$('#btnAuthStart').onclick = e => busy(e.currentTarget, async () => { try { const d = await api('/api/auth/outlook/start', j('POST', {})); const a = d.auth;
  $('#authFlow').innerHTML = `<div class="notice">打开 ${esc(a.verification_uri)} ，输入代码 <b>${esc(a.user_code)}</b>。${esc(a.message)}</div>`;
  if (authTimer) clearInterval(authTimer);
  let n = 0; authTimer = setInterval(async () => { n++; try { const s = await api('/api/auth/outlook'); if (s.auth.status !== 'pending' || n > 60) { clearInterval(authTimer); authTimer = null; loadAuth(); loadStatus(); if (s.auth.status === 'success') toast('Outlook 授权成功'); } } catch(e){} }, 3000);
} catch(e){ toast(e.message, true); } });
$('#btnAuthLogout').onclick = e => busy(e.currentTarget, async () => { try { await api('/api/auth/outlook/logout', j('POST', {})); if (authTimer) { clearInterval(authTimer); authTimer = null; } toast('已清除'); loadAuth(); loadStatus(); } catch(e){ toast(e.message, true); } });

async function loadAudit(){
  try { const d = await api('/api/audit?limit=60');
    $('#audit').innerHTML = '<table><tr><th>时间</th><th>工具</th><th>账号</th><th>结果</th></tr>' + d.entries.map(e => `<tr><td>${esc(fmtDate(e.ts, true))}</td><td>${esc(e.tool)}</td><td>${esc(e.account)}</td><td>${esc((e.result||'').slice(0,90))}</td></tr>`).join('') + '</table>';
  } catch(e){ toast(e.message, true); }
}
$('#btnAudit').onclick = e => busy(e.currentTarget, loadAudit);

$('#q').value = savedFilters.q || '';
$('#unread').checked = !!savedFilters.unread;
loadStatus();