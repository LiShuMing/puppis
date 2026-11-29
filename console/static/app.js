'use strict';

const $ = (id) => document.getElementById(id);
const names = { overview: '概览', library: '证据库', pack: '上下文工作台', sources: '数据接入' };
const sourceNames = { local_md: '本地 Markdown', manual: '手动资料', notion: 'Notion', google_calendar: '日历', github: 'GitHub' };
const docStatusNames = { 'needs-review': '待审阅', 'in-progress': '整理中', finished: '已定稿' };
let status = null;
let currentView = 'overview';
let offset = 0;
let searchSequence = 0;
let packText = '';
let resultScope;
let packSequence = 0;
let toastTimer;
let lastDetailTrigger;
let detailRequest = 0;
let closingDetail = false;

function node(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}

function toast(message, error = false) {
  clearTimeout(toastTimer);
  $('toast').textContent = message;
  $('toast').className = error ? 'error' : '';
  $('toast').hidden = false;
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, error ? 7000 : 4500);
}

async function api(action, data) {
  const response = await fetch(`/api/${action}`, data === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || '工作台暂时不可用，请重试');
  return result;
}

function date(value, short = false) {
  if (!value || Number.isNaN(new Date(value).getTime())) return '时间未记录';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit',
    ...(short ? {} : { year: 'numeric', hour: '2-digit', minute: '2-digit' }),
  }).format(new Date(value));
}

function empty(target, title, text, withAction = true) {
  const content = node('div', 'empty-state');
  content.append(node('h3', '', title), node('p', '', text));
  if (withAction) {
    const link = node('a', 'button secondary', '导入第一条资料 →');
    link.href = '#sources'; content.append(link);
  }
  $(target).replaceChildren(content);
}

function snippetText(item) {
  if (item.connector_id !== 'local_md') return item.snippet;
  const prefix = `# ${item.title} `;
  const excerpt = item.snippet.startsWith(prefix) ? item.snippet.slice(prefix.length) : item.snippet;
  return excerpt
    .replace(/^#{1,6}\s+/, '')
    .replace(/\[([^\]]+)\]\([^\s)]+\)/g, '$1')
    .replace(/\*\*|\x60/g, '');
}

function evidenceRow(item, query = '', compact = false) {
  const button = node('button', 'evidence-row');
  button.type = 'button';
  button.setAttribute('aria-label', `打开证据：${item.title || item.item_id}`);
  const info = node('div', 'evidence-info');
  info.append(node('h3', '', item.title || '未命名资料'));
  if (item.snippet && !compact) {
    const snippet = node('p', 'evidence-snippet');
    const text = snippetText(item);
    const terms = query.match(/[a-zA-Z0-9\u3400-\u9fff]+/g);
    if (terms?.length) {
      const pattern = new RegExp(terms.sort((a, b) => b.length - a.length).join('|'), 'gi');
      let start = 0;
      for (const match of text.matchAll(pattern)) {
        snippet.append(text.slice(start, match.index), node('mark', '', match[0]));
        start = match.index + match[0].length;
      }
      snippet.append(text.slice(start));
    } else snippet.textContent = text;
    info.append(snippet);
  }
  const meta = node('div', 'evidence-meta');
  meta.append(node('span', 'source-tag', sourceNames[item.connector_id] || item.connector_id));
  if (item.collection) meta.append(node('span', 'collection-tag', item.collection));
  if (item.demo) meta.append(node('span', 'demo-tag', '演示资料'));
  else if (item.doc_status) meta.append(node('span', 'status-tag', docStatusNames[item.doc_status] || item.doc_status));
  const saved = node('span', 'row-date', date(item.captured_at, compact));
  info.append(meta);
  button.append(info, saved);
  button.addEventListener('click', () => openItem(item.item_id, button));
  return button;
}

function populateSelect(selectId, defaultLabel, options) {
  const el = $(selectId);
  if (!el) return;
  const previous = el.value;
  el.replaceChildren(new Option(defaultLabel, ''));
  for (const [value, label] of options) {
    el.append(new Option(label, value));
  }
  if ([...el.options].some((opt) => opt.value === previous)) {
    el.value = previous;
  }
}

function buildCollectionOptions(collections) {
  if (!Array.isArray(collections) || !collections.length) return [];
  const topGroups = new Map();
  for (const entry of collections) {
    const col = entry.collection;
    if (!col) continue;
    const top = col.split('/')[0];
    topGroups.set(top, (topGroups.get(top) || 0) + entry.item_count);
  }
  const result = [];
  const seen = new Set();
  for (const [top, count] of topGroups.entries()) {
    const exactMatch = collections.find((c) => c.collection === top);
    if (!exactMatch || exactMatch.item_count < count) {
      result.push([top, `${top}/ (${count})`]);
      seen.add(top);
    }
  }
  for (const entry of collections) {
    if (!seen.has(entry.collection)) {
      result.push([entry.collection, `${entry.collection} (${entry.item_count})`]);
    }
  }
  return result;
}

function parseMarkdownSectionsForDrawer(text) {
  const lines = (text || '').split(/\r?\n/);
  const sections = [];
  const parents = [];
  let current = { heading: '', level: 0, lines: [] };
  let fence = '';
  for (const line of lines) {
    if (fence) {
      if (closesFence(line, fence)) fence = '';
      current.lines.push(line);
      continue;
    }
    const marker = openingFence(line);
    if (marker) fence = marker[1];
    else {
      const headingMatch = line.match(/^(#{1,3})\s+(.+?)\s*#*\s*$/);
      if (headingMatch) {
        if (current.heading || current.lines.join('').trim()) sections.push(current);
        const level = headingMatch[1].length;
        const heading = headingMatch[2].trim();
        while (parents.length && parents.at(-1).level >= level) parents.pop();
        parents.push({ level, heading });
        current = { heading, level, path: parents.map((parent) => parent.heading).join(' > '), lines: [] };
        continue;
      }
    }
    current.lines.push(line);
  }
  if (current.heading || current.lines.join('').trim()) sections.push(current);
  return sections;
}

async function refreshStatus() {
  try {
    status = await api('status');
    $('stat-total').textContent = status.total;
    $('stat-sources').textContent = status.source_count;
    $('demo-note').hidden = !status.demo_count;
    $('demo-note').textContent = `${status.demo_count} 条演示`;
    $('connection-text').textContent = '本机服务运行中';
    $('connection-dot').classList.remove('offline');
    $('last-sync').textContent = status.last_ingested_at ? `最近保存 ${date(status.last_ingested_at)}` : '尚未导入资料 · 本地工作空间';

    const localMd = status.local_md || { ok: false, partial_ready: false, root_count: 0, roots: [] };
    if (localMd.config_error) {
      $('local-md-state').textContent = localMd.config_error;
    } else if (!localMd.root_count) {
      $('local-md-state').textContent = '尚未配置';
    } else if (localMd.ok) {
      $('local-md-state').textContent = `已配置 ${localMd.root_count} 个目录`;
    } else if (localMd.partial_ready) {
      $('local-md-state').textContent = `◐ 已配置 ${localMd.root_count} 个目录（部分不可访问）· 请检查路径权限`;
    } else {
      $('local-md-state').textContent = '○ 已配置的目录当前不可访问 · 请检查路径与权限';
    }
    $('sync-local-md').disabled = !localMd.partial_ready;
    const rootList = $('local-md-roots');
    rootList.replaceChildren();
    for (const root of localMd.roots || []) {
      const row = node('div', 'root-item');
      row.append(node('strong', '', root.alias), node('span', root.readable ? 'root-ok' : 'root-bad', root.readable ? '可读' : '不可访问'));
      rootList.append(row);
    }

    $('notion-state').textContent = status.notion.ok ? '已配置' : '尚未配置';
    $('sync-notion').disabled = !status.notion.ok;
    $('notion-setup').hidden = status.notion.ok;

    const sourceOptions = [...new Set(status.sources.map((s) => s.connector_id))].map((id) => [id, sourceNames[id] || id]);
    const collectionOptions = buildCollectionOptions(status.collections);
    populateSelect('search-source', '全部来源', sourceOptions);
    populateSelect('pack-source', '全部来源', sourceOptions);
    populateSelect('search-collection', '全部集合', collectionOptions);
    populateSelect('pack-collection', '全部集合', collectionOptions);
    updateRanges();

    const collections = $('collection-list');
    collections.replaceChildren();
    for (const entry of (status.collections || []).slice(0, 5)) {
      const button = node('button', 'collection-row');
      button.append(node('span', 'folder-icon'), node('span', '', entry.collection), node('small', '', String(entry.item_count)));
      button.addEventListener('click', () => enterLibrary('', entry.collection));
      collections.append(button);
    }
    if (!collections.childElementCount) collections.append(node('p', 'source-empty', '同步 Markdown 后可按目录浏览。'));

    $('source-list').replaceChildren();
    if (!status.sources.length) $('source-list').append(node('p', 'source-empty', '尚无来源。保存或同步资料后会显示在这里。'));
    for (const source of status.sources) {
      const record = node('div', 'source-record');
      const label = node('div', '', sourceNames[source.connector_id] || source.connector_id);
      const kindDesc = source.source_id.startsWith('demo_')
        ? '演示资料'
        : source.source_id.startsWith('import_')
          ? '文件导入'
          : source.connector_id === 'local_md'
            ? source.source_id.replace(/^src_local_md_/, '目录：')
            : source.connector_id === 'manual'
              ? '手动保存'
              : '已授权接入';
      label.append(node('small', '', kindDesc));
      record.append(label, node('span', '', `${source.item_count} 条`));
      $('source-list').append(record);
    }
  } catch (error) {
    $('connection-text').textContent = '服务连接中断';
    $('connection-dot').classList.add('offline');
    throw error;
  }
}

async function loadRecent() {
  const data = await api('search?limit=5');
  $('recent-items').replaceChildren(...data.items.map((item) => evidenceRow(item, '', true)));
  if (!data.items.length) empty('recent-items', '从第一条证据开始', '同步本地 Markdown 目录，或留下一段笔记。');
}

async function loadLibrary() {
  updateRanges();
  const sequence = ++searchSequence;
  const q = $('search-query').value;
  const sort = $('search-sort').value;
  const params = new URLSearchParams({
    q,
    source: $('search-source').value,
    collection: $('search-collection').value,
    days: $('search-days').value,
    sort,
    limit: '30',
    offset: String(offset),
  });
  $('use-search-pack').disabled = true;
  $('search-summary').textContent = '正在查找…';
  const data = await api(`search?${params}`);
  if (sequence !== searchSequence) return;
  resultScope = params;
  $('use-search-pack').disabled = data.total === 0;
  $('library-items').replaceChildren(...data.items.map((item) => evidenceRow(item, q)));
  $('search-summary').textContent = `共 ${data.total} 条证据`;
  $('sort-caption').textContent = sort === 'recent' ? '按时间' : (sort === 'relevance' || q.trim()) ? '按相关度' : '按时间';
  $('prev-page').disabled = offset === 0;
  $('next-page').disabled = !data.has_more;
  $('page-label').textContent = data.total ? `${offset + 1}–${offset + data.count} / ${data.total}` : '0 条';
  $('page-label').parentElement.hidden = !offset && !data.has_more;
  if (!data.items.length) empty('library-items', '还没有找到相关证据', '换个关键词或调整集合/时间筛选，也可以先同步本地目录。', !status?.total);
}

async function openItem(id, trigger, sectionPath, restoring = false) {
  const request = ++detailRequest;
  const fromView = currentView;
  try {
    const item = await api(`item?id=${encodeURIComponent(id)}`);
    if (request !== detailRequest || fromView !== currentView) return;
    lastDetailTrigger = trigger || document.activeElement;
    $('reader-title').textContent = item.title || '证据详情';
    $('close-detail').textContent = fromView === 'pack' ? '返回 Pack' : '返回列表';
    $('reader-nav').replaceChildren();
    const content = $('detail-content');
    content.replaceChildren();
    const meta = node('div', 'detail-meta');
    meta.append(node('span', 'source-tag', sourceNames[item.connector_id] || item.connector_id));
    if (item.collection) meta.append(node('span', 'collection-tag', item.collection));
    if (item.provenance?.doc_status) meta.append(node('span', 'status-tag', docStatusNames[item.provenance.doc_status] || item.provenance.doc_status));
    meta.append(node('span', '', date(item.captured_at)));
    if (item.provenance?.demo) meta.append(node('span', 'demo-tag', '演示资料'));
    content.append(meta, node('h2', '', item.title || '未命名资料'));

    const sources = { platform: '已授权平台原文', export: '本地 / 用户导入资料', agent: 'Agent 生成资料' };
    const provParts = [
      sources[item.provenance?.source] || '来源未标记',
      item.provenance?.human_reviewed ? '已人工审核' : '未标记人工审核',
    ];
    if (item.provenance?.rel_path) provParts.push(`路径：${item.provenance.rel_path}`);
    content.append(node('div', 'detail-provenance', provParts.join(' · ')));

    const sections = parseMarkdownSectionsForDrawer(item.text || '');
    const headings = sections.filter((s) => s.heading);
    const isMarkdown = item.connector_id === 'local_md';
    const bodyWrap = node('article', isMarkdown ? 'detail-body reading' : 'detail-body plain-text');
    let citedBlock;
    if (headings.length) {
      const toc = node('details', 'detail-toc');
      toc.open = false;
      toc.append(node('summary', '', '目录'));
      const tocList = node('div', 'toc-list');
      const sectionEls = [];
      const matches = sectionPath ? sections.filter((sec) => sec.path === sectionPath) : [];
      sections.forEach((sec) => {
        const block = node('section', 'detail-section');
        if (sec.heading) {
          // The article title already names a matching first heading. Keep its target for citations.
          if (sec !== sections[0] || sec.level !== 1 || sec.heading !== item.title) {
            const h = node('h' + (sec.level + 2), `sec-h${sec.level}`);
            if (isMarkdown) appendReadingInline(h, sec.heading); else h.textContent = sec.heading;
            block.append(h);
          }
          if (matches.length === 1 && sec === matches[0]) {
            block.classList.add('cited-section');
            citedBlock = block;
          }
          const jump = node('button', `toc-link toc-l${sec.level}`, sec.heading);
          jump.type = 'button';
          jump.addEventListener('click', () => {
            toc.open = false;
            block.tabIndex = -1;
            block.focus({ preventScroll: true });
            block.scrollIntoView({ block: 'start' });
          });
          tocList.append(jump);
        }
        const text = sec.lines.join('\n');
        if (text.trim()) block.append(isMarkdown ? readingFragment(text) : node('div', 'plain-text', text));
        sectionEls.push(block);
      });
      toc.append(tocList);
      if (headings.length > 1 || headings[0].heading !== item.title) $('reader-nav').append(toc);
      bodyWrap.append(...sectionEls);
    } else {
      if (isMarkdown && item.text) bodyWrap.append(readingFragment(item.text));
      else bodyWrap.textContent = item.text || '这条资料没有正文。';
    }
    if (sectionPath && !citedBlock) content.append(node('p', 'field-note', '当前正文无法唯一定位引用章节，已显示全文。'));
    content.append(bodyWrap);

    const urls = new Set([item.source_url, ...(item.provenance?.external_urls || [])].filter(Boolean));
    const links = node('div', 'detail-links');
    for (const value of urls) {
      try {
        const url = new URL(value);
        if (!['https:', 'http:'].includes(url.protocol)) continue;
        const link = node('a', 'subtle-link', `${isMarkdown ? '外部参考' : '原始来源'} · ${url.hostname} ↗`);
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        links.append(link);
      } catch { /* Ignore an unusable source address. */ }
    }
    if (links.childElementCount) bodyWrap.before(links);

    const details = node('details', 'detail-integrity');
    details.append(
      node('summary', '', '查看证据标识与完整性信息'),
      node('pre', '', `ID: ${item.item_id}\nSHA-256: ${item.content_sha256 || '历史资料未记录'}\nRAW: ${item.raw_uri || '历史资料未记录'}`),
    );
    content.append(details);
    if (!restoring) history.pushState({ evidplaneReader: { id, sectionPath } }, '');
    if (!$('detail-dialog').open) $('detail-dialog').showModal();
    updateTableHints(content);
    $('close-detail').focus({ preventScroll: true });
    if (citedBlock) citedBlock.scrollIntoView({ block: 'start' });
    else $('detail-dialog').scrollTop = 0;
  } catch (error) { toast(error.message, true); }
}

async function route() {
  const view = location.hash.slice(1) || 'overview';
  currentView = Object.hasOwn(names, view) ? view : 'overview';
  window.scrollTo(0, 0);
  for (const key of Object.keys(names)) $(`view-${key}`).hidden = key !== currentView;
  document.querySelectorAll('[data-view]').forEach((link) => {
    const active = link.dataset.view === currentView;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    link.setAttribute('aria-label', names[link.dataset.view]);
  });
  document.title = `${names[currentView]} · Evidplane`;
  try {
    if (currentView === 'overview') await loadRecent();
    if (currentView === 'library') { offset = 0; await loadLibrary(); }
  } catch (error) { toast(error.message, true); }
}

async function busy(button, work, message) {
  const label = button.textContent;
  button.disabled = true; button.textContent = '处理中…';
  try {
    const result = await work();
    toast(typeof message === 'function' ? message(result) : message);
    await refreshStatus();
    return result;
  } catch (error) { toast(error.message || '操作失败，请重试', true); }
  finally { button.textContent = label; button.disabled = false; }
}

function updateRanges() {
  for (const form of ['search', 'pack']) {
    const keys = form === 'search' ? ['source', 'collection', 'days', 'sort'] : ['source', 'collection', 'days'];
    const labels = [];
    for (const key of keys) {
      const select = $(`${form}-${key}`);
      if (select.value && select.value !== 'all') labels.push(select.selectedOptions[0].text);
    }
    if (form === 'pack') labels.push(`${$('pack-budget').value || '—'} tokens`);
    $(`${form}-range`).textContent = labels.join(' · ');
  }
}

$('pack-form').addEventListener('input', updateRanges);
$('pack-budget').addEventListener('invalid', () => { $('pack-budget').closest('details').open = true; });

function enterLibrary(query, collection) {
  $('search-form').reset();
  $('search-query').value = query;
  $('search-collection').value = collection;
  location.hash = '#library';
}

$('home-search').addEventListener('submit', (event) => {
  event.preventDefault();
  enterLibrary($('home-query').value.trim(), '');
});

$('use-search-pack').addEventListener('click', () => {
  if (!resultScope) return;
  for (const key of ['source', 'collection', 'days']) {
    $(`pack-${key}`).value = resultScope.get(key) || (key === 'days' ? 'all' : '');
  }
  $('pack-query').value = resultScope.get('q');
  updateRanges();
  location.hash = '#pack';
  $('pack-form').requestSubmit();
});

$('search-form').addEventListener('submit', (event) => { event.preventDefault(); offset = 0; loadLibrary().catch((e) => toast(e.message, true)); });
for (const id of ['search-source', 'search-collection', 'search-days', 'search-sort']) {
  $(id).addEventListener('change', () => $('search-form').requestSubmit());
}
$('prev-page').addEventListener('click', () => { offset = Math.max(0, offset - 30); loadLibrary().catch((e) => toast(e.message, true)); });
$('next-page').addEventListener('click', () => { offset += 30; loadLibrary().catch((e) => toast(e.message, true)); });
function leaveReader() {
  if (closingDetail) return;
  if (history.state?.evidplaneReader) {
    closingDetail = true;
    history.back();
  } else $('detail-dialog').close();
}

$('close-detail').addEventListener('click', leaveReader);
$('detail-dialog').addEventListener('cancel', (event) => {
  event.preventDefault();
  if ($('reader-nav').querySelector('details[open]')) {
    $('reader-nav').querySelector('details').open = false;
    $('reader-nav').querySelector('summary').focus();
  } else leaveReader();
});
$('detail-dialog').addEventListener('close', () => lastDetailTrigger?.focus({ preventScroll: true }));
$('detail-dialog').addEventListener('click', (event) => {
  const dialog = $('detail-dialog');
  const toc = $('reader-nav').querySelector('details[open]');
  if (toc && !toc.contains(event.target)) toc.open = false;
  if (event.target !== dialog) return;
  const rect = dialog.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) leaveReader();
});
window.addEventListener('popstate', ({ state }) => {
  closingDetail = false;
  ++detailRequest;
  if (state?.evidplaneReader) {
    const { id, sectionPath } = state.evidplaneReader;
    openItem(id, lastDetailTrigger, sectionPath, true);
  } else if ($('detail-dialog').open) $('detail-dialog').close();
});

document.querySelectorAll('[data-tab]').forEach((button) => button.addEventListener('click', () => {
  document.querySelectorAll('[data-tab]').forEach((tab) => {
    const selected = tab === button;
    tab.setAttribute('aria-selected', String(selected));
    $(`tab-${tab.dataset.tab}`).hidden = !selected;
  });
}));

$('refresh-local-md').addEventListener('click', async ({ currentTarget }) => {
  currentTarget.disabled = true;
  try { await refreshStatus(); toast('目录状态已刷新'); }
  catch (error) { toast(error.message, true); }
  finally { currentTarget.disabled = false; }
});

$('sync-local-md').addEventListener('click', async (event) => {
  const result = await busy(
    event.currentTarget,
    () => api('sync-local-md', {}),
    (r) => {
      const base = `同步完成：新增 ${r.inserted}，更新 ${r.updated}，未变 ${r.unchanged}，移除 ${r.removed}`;
      return r.partial ? `${base}（${r.failed} 个文件跳过，已记录错误）` : base;
    },
  );
  if (result && (result.inserted || result.updated || result.unchanged)) {
    location.hash = '#library';
  }
});

$('text-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const result = await busy(event.submitter, () => api('import-text', { title: $('note-title').value, text: $('note-text').value, url: $('note-url').value || null }), (r) => r.inserted ? '资料已保存，打开证据库即可查看' : '相同资料已存在，已完成去重');
  if (result) { $('text-form').reset(); location.hash = '#library'; }
});
$('import-file').addEventListener('change', () => { $('file-name').textContent = $('import-file').files[0]?.name || '选择需要导入的文件'; });
$('file-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const file = $('import-file').files[0];
  if (!file || file.size > 2 * 1024 * 1024) { toast('请选择不超过 2 MB 的 JSON 文件', true); return; }
  const result = await busy(event.submitter, async () => api('import-file', JSON.parse(await file.text())), (r) => `已导入 ${r.upserted} 条资料（新增 ${r.inserted} 条）`);
  if (result) { $('file-form').reset(); location.hash = '#library'; }
});
$('import-demo').addEventListener('click', async (event) => {
  const result = await busy(event.currentTarget, () => api('import-demo', {}), '演示资料已导入，所有示例均已标记');
  if (result) location.hash = '#library';
});
$('sync-notion').addEventListener('click', (event) => busy(event.currentTarget, () => api('sync-notion', {}), (r) => r.partial ? `部分同步：保存 ${r.upserted} 条，${r.failed} 条失败，请检查源权限后重试` : `同步完成：新增 ${r.inserted} 条，更新 ${r.updated} 条，未变 ${r.unchanged} 条`));

function citationButton(cite, label) {
  const button = node('button', 'citation-button');
  button.type = 'button';
  button.setAttribute('aria-label', `查看引用：${cite.title}${cite.section ? '，' + cite.section : ''}`);
  button.append(node('span', '', label), node('span', 'citation-arrow', '↗'));
  button.addEventListener('click', () => openItem(cite.item_id, button, cite.section));
  return button;
}

// Only simplify complete, uniquely identified generated headers. Truncated or
// unfamiliar formats remain readable in full and the clipboard always uses pack.text.
function packReading(pack) {
  const output = document.createDocumentFragment();
  const blocks = [];
  for (const item of pack.items) {
    const heading = `## [${item.item_id}] ${item.title || item.item_id}\n`;
    const prefix = '\n' + heading;
    const at = pack.text.indexOf(prefix);
    if (at < 0 || pack.text.indexOf(prefix, at + 1) >= 0 || (blocks.length && at <= blocks.at(-1).at)) {
      return readingFragment(pack.text);
    }
    blocks.push({ at, start: at + prefix.length, item });
  }
  blocks.forEach(({ start, item }, index) => {
    const section = node('section', 'pack-passage');
    const title = item.title || item.item_id;
    const cite = pack.cites.find((entry) => entry.item_id === item.item_id);
    const heading = node('h3');
    if (cite) heading.append(citationButton(cite, title)); else heading.textContent = title;
    section.append(heading);
    if (item.demo) section.append(node('span', 'demo-tag', '演示资料'));
    const body = pack.text.slice(start, blocks[index + 1]?.at);
    const meta = body.match(/^- source: [^\n]*\n- source_ref: [^\n]*\n\n/);
    let excerpt = meta ? body.slice(meta[0].length) : body;
    if (cite?.section && excerpt.startsWith(`### ${cite.section}\n`)) {
      // The Pack uses a breadcrumb as its generated section heading.
      const shortPath = cite.section.startsWith(title + ' > ') ? cite.section.slice(title.length + 3) : cite.section;
      if (shortPath !== title) section.append(node('p', 'passage-section', shortPath));
      excerpt = excerpt.slice(5 + cite.section.length);
    }
    section.append(readingFragment(excerpt));
    output.append(section);
  });
  return output;
}

$('pack-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const sequence = ++packSequence;
  const button = $('generate-pack');
  button.disabled = true;
  button.textContent = '正在生成…';
  $('copy-pack').disabled = true;
  $('pack-original').open = false;
  $('pack-original').hidden = $('pack-meta').hidden = $('pack-text').hidden = $('pack-citations').hidden = true;
  $('pack-empty').firstElementChild.textContent = '正在生成…';
  $('pack-empty').hidden = false;
  try {
    const params = new URLSearchParams({
      budget: $('pack-budget').value,
      days: $('pack-days').value,
      q: $('pack-query').value,
      source: $('pack-source').value,
      collection: $('pack-collection').value,
    });
    const pack = await api(`pack?${params}`);
    if (sequence !== packSequence) return;
    packText = pack.text;
    $('pack-empty').hidden = true;
    $('pack-meta').hidden = false;
    const windowText = pack.since_days ? `最近 ${pack.since_days} 天` : '全部时间';
    const topicText = pack.q ? ` · 主题「${pack.q}」` : '';
    $('pack-meta').textContent = `${pack.item_count} 条证据 · 估算 ${pack.token_estimate} / ${pack.budget_tokens} tokens · ${windowText}${topicText}`;
    $('pack-text').replaceChildren(pack.item_count ? packReading(pack) : '这个范围内没有匹配的证据。');
    $('pack-original').querySelector('pre').textContent = pack.text;
    $('pack-original').hidden = !pack.item_count;
    $('pack-text').hidden = false;
    updateTableHints($('pack-text'));
    $('copy-pack').disabled = !pack.item_count;
    const inlineCites = $('pack-text').querySelectorAll('.citation-button').length;
    $('pack-citations').hidden = !pack.cites.length || inlineCites === pack.cites.length;
    $('citation-items').replaceChildren(...($('pack-citations').hidden ? [] : pack.cites.map((cite) => {
      const section = cite.section ? ` · ${cite.section}` : '';
      return citationButton(cite, cite.title + section + (cite.demo ? ' · 演示' : ''));
    })));
    if (currentView === 'pack' && matchMedia('(max-width: 760px)').matches) {
      $('copy-pack').closest('header').scrollIntoView({ block: 'start' });
    }
  } catch (error) {
    if (sequence === packSequence) {
      $('pack-empty').firstElementChild.textContent = '生成失败，可重新生成。';
      toast(error.message, true);
    }
  } finally {
    if (sequence === packSequence) {
      button.disabled = false;
      button.textContent = '生成上下文';
    }
  }
});
$('copy-pack').addEventListener('click', async () => {
  try { await navigator.clipboard.writeText(packText); toast('已复制上下文正文'); }
  catch { toast('无法访问剪贴板，请展开 Markdown 原文后复制', true); }
});

function updateTableHints(container) {
  for (const scroll of container.querySelectorAll('.table-scroll')) {
    const overflow = scroll.clientWidth > 0 && scroll.scrollWidth > scroll.clientWidth + 1;
    scroll.previousElementSibling.hidden = !overflow;
    if (overflow) {
      scroll.tabIndex = 0;
      scroll.setAttribute('role', 'region');
      scroll.setAttribute('aria-label', '可横向滚动的表格');
    } else {
      scroll.removeAttribute('tabindex');
      scroll.removeAttribute('role');
      scroll.removeAttribute('aria-label');
    }
  }
}

const readingResize = new ResizeObserver((entries) => {
  for (const entry of entries) updateTableHints(entry.target);
});
readingResize.observe($('detail-content'));
readingResize.observe($('pack-text'));

window.addEventListener('hashchange', route);
refreshStatus().then(route).then(() => {
  const reader = history.state?.evidplaneReader;
  if (reader) return openItem(reader.id, null, reader.sectionPath, true);
}).catch((error) => toast(error.message, true));
