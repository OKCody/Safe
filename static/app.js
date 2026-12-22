/* Safe File Archive — Minimal Vanilla JS Client (No Frameworks / No CDN) */
const SafeApp = (() => {
  let state = {
    currentPath: '/',
    currentUser: localStorage.getItem('safe_user') || 'cody',
    userToken: localStorage.getItem('safe_user_token') || '',
    adminToken: localStorage.getItem('safe_admin_token') || '',
    tzMode: localStorage.getItem('safe_tz') || 'utc',
    timelineYear: null,
    timelineBasePath: null,
    lastTimelineData: null,
    reconcileTargets: [],
  };

  function authHeaders(admin = false) {
    const h = {};
    if (admin && state.adminToken) h['X-Safe-Admin-Token'] = state.adminToken;
    if (state.userToken) h['X-Safe-Token'] = state.userToken;
    return h;
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
    return (bytes / Math.pow(1024, i)).toFixed(i >= 2 ? 1 : 0) + ' ' + units[i];
  }

  function escapeHtml(s) {
    return String(s || '').replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
  }

  function updateUserPill() {
    const label = document.getElementById('userPillLabel');
    if (!label) return;
    if (state.adminToken) label.textContent = 'Admin';
    else if (state.userToken) label.textContent = state.currentUser;
    else label.textContent = 'Sign In';
  }

  function openAuthModal() {
    document.getElementById('authModal').classList.add('open');
    document.getElementById('authError').classList.add('hidden');
    document.getElementById('authUsername').value = state.currentUser;
    toggleAuthUserField();
  }

  function closeAuthModal() {
    document.getElementById('authModal').classList.remove('open');
  }

  function toggleAuthUserField() {
    const scope = document.getElementById('authScope').value;
    document.getElementById('authUserGroup').classList.toggle('hidden', scope === 'admin');
  }

  async function submitAuth() {
    const scope = document.getElementById('authScope').value;
    const user = document.getElementById('authUsername').value.trim().toLowerCase();
    const pin = document.getElementById('authPin').value.trim();
    const errEl = document.getElementById('authError');
    errEl.classList.add('hidden');

    const res = await fetch('/api/auth/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope, user, pin }),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      errEl.textContent = data.message || 'Invalid PIN.';
      errEl.classList.remove('hidden');
      return;
    }
    if (scope === 'admin') {
      state.adminToken = data.token;
      localStorage.setItem('safe_admin_token', data.token);
    } else {
      state.userToken = data.token;
      state.currentUser = data.user || user;
      localStorage.setItem('safe_user_token', data.token);
      localStorage.setItem('safe_user', state.currentUser);
    }
    updateUserPill();
    closeAuthModal();
    if (window.location.pathname === '/') {
      browse(state.currentPath);
      refreshStatus();
    } else {
      window.location.reload();
    }
  }

  async function logout() {
    await fetch('/api/auth/logout', { method: 'POST' });
    state.userToken = '';
    state.adminToken = '';
    localStorage.removeItem('safe_user_token');
    localStorage.removeItem('safe_admin_token');
    updateUserPill();
    closeAuthModal();
  }

  function setTimezone(mode) {
    state.tzMode = mode;
    localStorage.setItem('safe_tz', mode);
    document.querySelectorAll('#tzToggle button').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.tz === mode);
    });
    if (state.lastTimelineData) renderTimeline(state.lastTimelineData);
  }

  async function refreshStatus() {
    try {
      const hr = await fetch('/api/health');
      const h = await hr.json();
      const freeEl = document.getElementById('footerPrimaryFree');
      const nameEl = document.getElementById('footerPrimaryName');
      if (freeEl && h.drives && h.drives.primary) {
        nameEl.textContent = h.drives.primary.mounted ? 'Primary' : 'Primary (Offline)';
        freeEl.textContent = h.drives.primary.mounted ? formatBytes(h.primary_free_bytes) + ' free' : 'Unmounted';
      }
    } catch (_) {}

    if (!state.userToken && !state.adminToken) return;
    try {
      const sr = await fetch('/api/archive/status', { headers: authHeaders(true) });
      if (!sr.ok) return;
      const s = await sr.json();
      state.reconcileTargets = s.reconcile_targets || [];
      const banner = document.getElementById('reconcileBanner');
      if (banner) {
        banner.classList.toggle('hidden', !s.reconcile_recommended);
        if (s.reconcile_recommended) {
          document.getElementById('reconcileReasonText').textContent =
            'Reasons: ' + (s.reconcile_reasons || []).join(', ');
        }
      }
    } catch (_) {}
  }

  async function initIndex() {
    updateUserPill();
    setTimezone(state.tzMode);
    setupDropzone();
    await refreshStatus();
    const params = new URLSearchParams(window.location.search);
    if (params.get('view') === 'timeline') {
      await switchToTimeline();
    } else {
      await browse('/' + state.currentUser);
    }
  }

  async function browse(path) {
    state.currentPath = path || '/';
    document.getElementById('dropzoneTarget').textContent = 'Target: ' + state.currentPath;
    document.getElementById('filesView').classList.remove('hidden');
    document.getElementById('timelineView').classList.add('hidden');
    document.getElementById('yearsLabel').classList.add('hidden');
    document.getElementById('yearsList').classList.add('hidden');

    const res = await fetch('/api/browse?path=' + encodeURIComponent(state.currentPath), {
      headers: authHeaders(true),
    });
    if (res.status === 401) {
      openAuthModal();
      return;
    }
    const data = await res.json();
    if (!res.ok) return;

    document.getElementById('currentPathTitle').textContent = data.path || '/';
    document.getElementById('currentPathMeta').textContent = data.timeline_enabled
      ? 'Timeline-enabled directory'
      : 'Standard folder view';
    const tlBtn = document.getElementById('openTimelineBtn');
    if (data.timeline_enabled) {
      state.timelineBasePath = data.path;
      tlBtn.classList.remove('hidden');
    } else {
      tlBtn.classList.add('hidden');
    }

    // Sidebar folder tree
    const tree = document.getElementById('folderTree');
    const items = [];
    if (data.path && data.path !== '/') {
      const parts = data.path.split('/').filter(Boolean);
      parts.pop();
      const parent = '/' + parts.join('/');
      items.push(`<li><button class="tree-item" type="button" onclick="SafeApp.browse('${escapeHtml(parent)}')">&larr; Parent Folder</button></li>`);
    }
    (data.entries || []).filter(e => e.is_dir).forEach(e => {
      const ico = e.timeline_enabled ? '#icon-timeline' : '#icon-files';
      items.push(`<li><button class="tree-item" type="button" onclick="SafeApp.browse('${escapeHtml(e.path)}')">
        <svg class="icon icon-sm"><use href="${ico}"></use></svg>
        <span>${escapeHtml(e.name)}</span>
      </button></li>`);
    });
    if (items.length === 0) {
      items.push(`<li><div class="tree-item muted">No subfolders</div></li>`);
    }
    tree.innerHTML = items.join('');

    // File list table (exception-only status indicators — assume verified by default!)
    const tbody = document.getElementById('filesTableBody');
    const rows = (data.entries || []).map(e => {
      if (e.is_dir) {
        return `<tr>
          <td><button class="btn-icon" type="button" onclick="SafeApp.browse('${escapeHtml(e.path)}')" style="gap:8px;font-weight:600;">
            <svg class="icon icon-sm"><use href="${e.timeline_enabled ? '#icon-timeline' : '#icon-files'}"></use></svg>
            ${escapeHtml(e.name)}/
          </button></td>
          <td class="muted">Folder</td>
          <td class="muted">—</td>
          <td>${e.reconcile_recommended ? '<span class="status-exception">Reconcile</span>' : ''}</td>
          <td style="text-align:right;">—</td>
        </tr>`;
      }
      // Exception-only status badge: render NOTHING for verified files
      let statusHtml = '';
      if (e.status === 'missing') statusHtml = '<span class="status-exception status-error">Missing</span>';
      else if (e.status === 'unindexed') statusHtml = '<span class="status-exception">Unindexed</span>';
      else if (e.status === 'error') statusHtml = '<span class="status-exception status-error">Error</span>';

      const fileUrl = '/api/files/' + e.path.replace(/^\/+/, '');
      return `<tr>
        <td>${escapeHtml(e.name)}</td>
        <td class="muted">${escapeHtml(e.ext || 'file')}</td>
        <td class="muted">${formatBytes(e.size_bytes)}</td>
        <td>${statusHtml}</td>
        <td style="text-align:right;">
          <a class="btn btn-sm" href="${escapeHtml(fileUrl)}" target="_blank">Open</a>
        </td>
      </tr>`;
    });
    tbody.innerHTML = rows.length ? rows.join('') : '<tr><td colspan="5" class="muted">This directory is empty.</td></tr>';
  }

  async function switchToTimeline() {
    document.getElementById('filesView').classList.add('hidden');
    document.getElementById('timelineView').classList.remove('hidden');
    document.getElementById('yearsLabel').classList.remove('hidden');
    document.getElementById('yearsList').classList.remove('hidden');

    const res = await fetch('/api/years?user=' + encodeURIComponent(state.currentUser), {
      headers: authHeaders(true),
    });
    if (res.status === 401) { openAuthModal(); return; }
    const data = await res.json();
    const years = data.years || [];
    const list = document.getElementById('yearsList');
    if (years.length === 0) {
      list.innerHTML = '<li class="tree-item muted">No years yet</li>';
      document.getElementById('timelineContainer').innerHTML =
        '<div class="glass-card muted">No backed-up photos yet in your timeline directory.</div>';
      return;
    }
    state.timelineYear = state.timelineYear || years[0];
    list.innerHTML = years.map(y => `
      <li><button class="tree-item ${y === state.timelineYear ? 'active' : ''}" type="button"
        onclick="SafeApp.selectYear(${y})">${y}</button></li>
    `).join('');
    await loadTimeline();
  }

  function selectYear(y) {
    state.timelineYear = y;
    switchToTimeline();
  }

  async function loadTimeline() {
    if (!state.timelineYear) return;
    const favOnly = document.getElementById('favoritesOnlyToggle').checked;
    const res = await fetch(
      `/api/timeline?user=${encodeURIComponent(state.currentUser)}&year=${state.timelineYear}&favorites_only=${favOnly}`,
      { headers: authHeaders(true) }
    );
    const data = await res.json();
    if (!res.ok) return;
    state.lastTimelineData = data;
    renderTimeline(data);
  }

  function formatGroupDate(isoUtc) {
    if (!isoUtc) return 'Unknown Date';
    const d = new Date(isoUtc);
    if (isNaN(d.getTime())) return isoUtc.slice(0, 10);
    if (state.tzMode === 'local') {
      return d.toLocaleDateString(undefined, { year: 'numeric', month: 'long', day: 'numeric' });
    }
    return d.toLocaleDateString(undefined, { year: 'numeric', month: 'long', day: 'numeric', timeZone: 'UTC' }) + ' UTC';
  }

  function renderTimeline(data) {
    const showThumbs = document.getElementById('showThumbsToggle').checked;
    document.getElementById('timelineTitle').textContent = `${data.year} Timeline`;
    const container = document.getElementById('timelineContainer');
    const months = data.months || [];
    if (!months.length) {
      container.innerHTML = '<div class="glass-card muted">No items match the current filter.</div>';
      return;
    }

    // Regroup dynamically by client UTC/Local toggle within loaded year
    const byDate = {};
    months.forEach(m => (m.days || []).forEach(day => (day.items || []).forEach(item => {
      const key = formatGroupDate(item.creation_ts_utc || (day.date + 'T00:00:00Z'));
      (byDate[key] = byDate[key] || []).push(item);
    })));

    let html = '';
    Object.keys(byDate).forEach(dateLabel => {
      html += `<div class="day-heading">${escapeHtml(dateLabel)}</div><div class="photo-grid">`;
      byDate[dateLabel].forEach(item => {
        const isLive = item.type === 'live_still' && item.clip_url;
        const favCls = item.is_favorite ? 'active' : '';
        const heartCls = item.is_favorite ? 'favorited' : '';
        const thumbHtml = showThumbs && item.thumb_url
          ? `<img src="${escapeHtml(item.thumb_url)}" loading="lazy" alt="${escapeHtml(item.filename)}" onerror="this.style.display='none';this.nextElementSibling.classList.remove('hidden');">
             <div class="photo-placeholder hidden"><svg class="icon"><use href="#icon-files"></use></svg><span>${escapeHtml(item.filename.slice(-14))}</span></div>`
          : `<div class="photo-placeholder"><svg class="icon"><use href="#icon-files"></use></svg><span>${escapeHtml(item.filename.slice(-14))}</span></div>`;
        const videoHtml = isLive
          ? `<video muted loop playsinline preload="none" data-src="${escapeHtml(item.clip_url)}"></video>
             <span class="live-badge"><svg class="icon icon-sm"><use href="#icon-live-photo"></use></svg>LIVE</span>`
          : '';
        html += `<div class="photo-card"
            onmouseenter="SafeApp.startLive(this)" onmouseleave="SafeApp.stopLive(this)"
            ontouchstart="SafeApp.startLive(this)" ontouchend="SafeApp.stopLive(this)">
          ${thumbHtml}
          ${videoHtml}
          <button class="trash-mini-btn" type="button" title="Move to Trash"
            onclick="SafeApp.moveToTrash(${data.year}, '${escapeHtml(item.filename)}')">
            <svg class="icon icon-sm"><use href="#icon-trash"></use></svg>
          </button>
          <button class="fav-btn ${favCls}" type="button" title="Toggle Favorite"
            onclick="SafeApp.toggleFav(${data.year}, '${escapeHtml(item.filename)}', this)">
            <svg class="icon icon-sm icon-heart ${heartCls}"><use href="#icon-favorite"></use></svg>
          </button>
        </div>`;
      });
      html += '</div>';
    });
    container.innerHTML = html;
  }

  function startLive(card) {
    if (!document.getElementById('livePreviewToggle')?.checked) return;
    const vid = card.querySelector('video');
    if (!vid) return;
    if (!vid.src && vid.dataset.src) vid.src = vid.dataset.src;
    card.classList.add('playing');
    vid.play().catch(() => {});
  }

  function stopLive(card) {
    const vid = card.querySelector('video');
    if (!vid) return;
    card.classList.remove('playing');
    vid.pause();
  }

  async function toggleFav(year, filename, btn) {
    const res = await fetch('/api/favorites/toggle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders(true) },
      body: JSON.stringify({ user: state.currentUser, year, filename }),
    });
    const data = await res.json();
    if (res.ok && data.ok) {
      btn.classList.toggle('active', data.is_favorite);
      btn.querySelector('.icon-heart').classList.toggle('favorited', data.is_favorite);
    }
  }

  async function moveToTrash(year, filename) {
    if (!confirm(`Move ${filename} to Trash?`)) return;
    const res = await fetch('/api/trash/move', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders(true) },
      body: JSON.stringify({ user: state.currentUser, year, filename }),
    });
    if (res.ok) await loadTimeline();
  }

  async function runReconcile() {
    const target = state.reconcileTargets[0] || { user: state.currentUser, year: state.timelineYear || new Date().getUTCFullYear() };
    const res = await fetch('/api/reconcile', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders(true) },
      body: JSON.stringify(target),
    });
    const data = await res.json();
    alert(res.ok ? `Reconcile complete: ${data.newly_indexed} added, ${data.marked_missing} missing.` : (data.message || 'Reconcile failed.'));
    await refreshStatus();
    if (state.timelineYear) await loadTimeline();
  }

  async function regenerateDb() {
    if (!state.timelineYear) return;
    if (!confirm(`Regenerate index.sqlite for ${state.currentUser} / ${state.timelineYear}?`)) return;
    const res = await fetch('/api/index/rebuild', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders(true) },
      body: JSON.stringify({ user: state.currentUser, year: state.timelineYear, preserve_from_backup: true }),
    });
    const data = await res.json();
    alert(res.ok ? `Rebuilt ${data.rebuilt_files} files (${data.preserved_metadata} preserved).` : (data.message || 'Rebuild failed.'));
    await loadTimeline();
  }

  function exportCsv() {
    if (!state.timelineYear) return;
    window.location.href = `/api/index/export?user=${encodeURIComponent(state.currentUser)}&year=${state.timelineYear}&format=csv`;
  }

  function setupDropzone() {
    const dz = document.getElementById('uploadDropzone');
    const input = document.getElementById('webFileInput');
    if (!dz || !input) return;
    ['dragenter', 'dragover'].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.add('dragover'); }));
    ['dragleave', 'drop'].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.remove('dragover'); }));
    dz.addEventListener('drop', e => uploadWebFiles(e.dataTransfer.files));
    input.addEventListener('change', e => uploadWebFiles(e.target.files));
  }

  async function uploadWebFiles(fileList) {
    if (!fileList || !fileList.length) return;
    const fd = new FormData();
    fd.append('user', state.currentUser);
    fd.append('target_path', state.currentPath);
    for (const f of fileList) fd.append('files', f);

    const out = document.getElementById('uploadResult');
    out.textContent = `Uploading ${fileList.length} file(s)...`;
    out.classList.remove('hidden');

    const res = await fetch('/api/upload/web', {
      method: 'POST',
      headers: authHeaders(true),
      body: fd,
    });
    const data = await res.json();
    if (res.ok) {
      const okCount = (data.results || []).filter(r => r.ok).length;
      const errCount = (data.results || []).filter(r => !r.ok).length;
      out.textContent = `Uploaded ${okCount} file(s)` + (errCount ? `, ${errCount} failed.` : '.');
      await browse(state.currentPath);
    } else {
      out.textContent = data.message || 'Upload failed.';
    }
  }

  return {
    initIndex, browse, switchToTimeline, selectYear, loadTimeline, setTimezone,
    openAuthModal, closeAuthModal, toggleAuthUserField, submitAuth, logout,
    refreshStatus, runReconcile, regenerateDb, exportCsv,
    startLive, stopLive, toggleFav, moveToTrash,
    authHeaders, formatBytes, escapeHtml,
  };
})();
