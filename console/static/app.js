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
let toastTimer;
let lastDetailTrigger;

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
  content.append(node('div', 'empty-symbol', '▤'), node('h3', '', title), node('p', '', text));
  if (withAction) {
    const link = node('a', 'button secondary', '导入第一条资料 →');
    link.href = '#sources'; content.append(link);
  }
  $(target).replaceChildren(content);
}

function sourceGlyph(connectorId) {
  if (connectorId === 'notion') return 'N';
  if (connectorId === 'local_md') return 'M';
  if (connectorId === 'manual') return '≡';
  return '▦';
}

function evidenceRow(item) {
  const button = node('button', 'evidence-row');
  button.type = 'button';
  button.setAttribute('aria-label', `打开证据：${item.title || item.item_id}`);
  const icon = node('span', 'evidence-icon', sourceGlyph(item.connector_id));
  const info = node('div', 'evidence-info');
  info.append(node('h3', '', item.title || '未命名资料'));
  if (item.snippet) {
    info.append(node('p', 'evidence-snippet', item.snippet));
  }
  const meta = node('div', 'evidence-meta');
  meta.append(node('span', 'source-tag', sourceNames[item.connector_id] || item.connector_id));
  if (item.collection) meta.append(node('span', 'collection-tag', item.collection));
  if (item.demo) meta.append(node('span', 'demo-tag', '演示资料'));
  else if (item.doc_status) meta.append(node('span', 'status-tag', docStatusNames[item.doc_status] || item.doc_status));
  else if (item.provenance === 'export') meta.append(node('span', '', '用户资料'));
  meta.append(node('span', '', date(item.captured_at)));
  info.append(meta);
  button.append(icon, info, node('span', 'row-arrow', '↗'));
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
  let current = { heading: '', level: 0, lines: [] };
  let inFence = false;
  let fence = '';
  for (const line of lines) {
    const fenceMatch = line.match(/^\s*(```|~~~)/);
    if (fenceMatch) {
      if (!inFence) { inFence = true; fence = fenceMatch[1]; }
      else if (fenceMatch[1] === fence) { inFence = false; fence = ''; }
      current.lines.push(line);
      continue;
    }
    if (!inFence) {
      const headingMatch = line.match(/^(#{1,3})\s+(.+?)\s*#*\s*$/);
      if (headingMatch) {
        if (current.heading || current.lines.join('').trim()) sections.push(current);
        current = { heading: headingMatch[2].trim(), level: headingMatch[1].length, lines: [] };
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
    $('nav-count').textContent = status.total;
    $('demo-note').hidden = !status.demo_count;
    $('demo-note').textContent = `${status.demo_count} 条演示`;
    $('connection-text').textContent = '本机服务运行中';
    $('connection-dot').classList.remove('offline');
    $('last-sync').textContent = status.last_ingested_at ? `最近保存 ${date(status.last_ingested_at)}` : '尚未导入资料 · 本地工作空间';

    const localMd = status.local_md || { ok: false, partial_ready: false, root_count: 0, roots: [] };
    if (!localMd.root_count) {
      $('local-md-state').textContent = '○ 尚未配置 · 完成下方设置后重启服务';
    } else if (localMd.ok) {
      $('local-md-state').textContent = `● 已配置 ${localMd.root_count} 个本地目录 · 可以一键增量同步`;
    } else if (localMd.partial_ready) {
      $('local-md-state').textContent = `◐ 已配置 ${localMd.root_count} 个目录（部分不可访问）· 请检查路径权限`;
    } else {
      $('local-md-state').textContent = '○ 已配置的目录当前不可访问 · 请检查路径与权限';
    }
    $('sync-local-md').disabled = !localMd.partial_ready;
    $('local-md-setup').hidden = localMd.ok;
    const rootList = $('local-md-roots');
    rootList.replaceChildren();
    for (const root of localMd.roots || []) {
      const row = node('div', 'root-item');
      row.append(node('strong', '', root.alias), node('span', root.readable ? 'root-ok' : 'root-bad', root.readable ? '可读' : '不可访问'));
      rootList.append(row);
    }

    $('notion-state').textContent = status.notion.ok ? '● 已配置 · 可以同步已授权页面' : '○ 尚未配置 · 完成下方设置后重启服务';
    $('sync-notion').disabled = !status.notion.ok;
    $('notion-setup').hidden = status.notion.ok;

    const sourceOptions = [...new Set(status.sources.map((s) => s.connector_id))].map((id) => [id, sourceNames[id] || id]);
    const collectionOptions = buildCollectionOptions(status.collections);
    populateSelect('search-source', '全部来源', sourceOptions);
    populateSelect('pack-source', '全部来源', sourceOptions);
    populateSelect('search-collection', '全部集合', collectionOptions);
    populateSelect('pack-collection', '全部集合', collectionOptions);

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
  $('recent-items').replaceChildren(...data.items.map(evidenceRow));
  if (!data.items.length) empty('recent-items', '从第一条证据开始', '同步本地 Markdown 目录，或留下一段笔记。');
}

async function loadLibrary() {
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
  $('search-summary').textContent = '正在查找…';
  const data = await api(`search?${params}`);
  if (sequence !== searchSequence) return;
  $('library-items').replaceChildren(...data.items.map(evidenceRow));
  $('search-summary').textContent = `共 ${data.total} 条证据`;
  $('sort-caption').textContent = sort === 'recent' ? '按资料时间排序' : (sort === 'relevance' || q.trim()) ? '按 BM25 相关度排序' : '按资料时间排序';
  $('prev-page').disabled = offset === 0;
  $('next-page').disabled = !data.has_more;
  $('page-label').textContent = data.total ? `${offset + 1}–${offset + data.count} / ${data.total}` : '0 条';
  if (!data.items.length) empty('library-items', '还没有找到相关证据', '换个关键词或调整集合/时间筛选，也可以先同步本地目录。', !status?.total);
}

async function openItem(id, trigger) {
  try {
    const item = await api(`item?id=${encodeURIComponent(id)}`);
    lastDetailTrigger = trigger || document.activeElement;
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
    const bodyWrap = node('div', 'detail-body');
    if (headings.length >= 2) {
      const toc = node('details', 'detail-toc');
      toc.open = headings.length <= 12;
      toc.append(node('summary', '', `章节目录（${headings.length} 节）`));
      const tocList = node('div', 'toc-list');
      const sectionEls = [];
      sections.forEach((sec, idx) => {
        const block = node('section', 'detail-section');
        if (sec.heading) {
          const h = node('h3', `sec-h${sec.level}`, sec.heading);
          block.append(h);
          const jump = node('button', `toc-link toc-l${sec.level}`, sec.heading);
          jump.type = 'button';
          jump.addEventListener('click', () => block.scrollIntoView({ behavior: 'smooth', block: 'start' }));
          tocList.append(jump);
        }
        const text = sec.lines.join('\n').trim();
        if (text) block.append(node('div', 'section-text', text));
        sectionEls.push(block);
      });
      toc.append(tocList);
      content.append(toc);
      bodyWrap.append(...sectionEls);
    } else {
      bodyWrap.textContent = item.text || '这条资料没有正文。';
    }
    content.append(bodyWrap);

    try {
      const url = new URL(item.source_url);
      if (['http:', 'https:'].includes(url.protocol)) {
        const link = node('a', 'button secondary detail-source', '打开原始来源 ↗');
        link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; content.append(link);
      }
    } catch { /* Notes without an external source have no link. */ }

    const details = node('details', 'detail-integrity');
    details.append(
      node('summary', '', '查看证据标识与完整性信息'),
      node('pre', '', `ID: ${item.item_id}\nSHA-256: ${item.content_sha256 || '历史资料未记录'}\nRAW: ${item.raw_uri || '历史资料未记录'}`),
    );
    content.append(details);
    if (!$('detail-dialog').open) $('detail-dialog').showModal();
    $('close-detail').focus();
  } catch (error) { toast(error.message, true); }
}

async function route() {
  const view = location.hash.slice(1) || 'overview';
  currentView = names[view] ? view : 'overview';
  for (const key of Object.keys(names)) $(`view-${key}`).hidden = key !== currentView;
  document.querySelectorAll('[data-view]').forEach((link) => {
    const active = link.dataset.view === currentView;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    link.setAttribute('aria-label', names[link.dataset.view]);
  });
  $('breadcrumb-current').textContent = names[currentView];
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

$('search-form').addEventListener('submit', (event) => { event.preventDefault(); offset = 0; loadLibrary().catch((e) => toast(e.message, true)); });
for (const id of ['search-source', 'search-collection', 'search-days', 'search-sort']) {
  $(id).addEventListener('change', () => $('search-form').requestSubmit());
}
$('prev-page').addEventListener('click', () => { offset = Math.max(0, offset - 30); loadLibrary().catch((e) => toast(e.message, true)); });
$('next-page').addEventListener('click', () => { offset += 30; loadLibrary().catch((e) => toast(e.message, true)); });
$('close-detail').addEventListener('click', () => $('detail-dialog').close());
$('detail-dialog').addEventListener('close', () => lastDetailTrigger?.focus());
$('detail-dialog').addEventListener('click', (event) => { if (event.target === $('detail-dialog') && event.clientX < $('detail-dialog').getBoundingClientRect().left) $('detail-dialog').close(); });

document.querySelectorAll('[data-tab]').forEach((button) => button.addEventListener('click', () => {
  document.querySelectorAll('[data-tab]').forEach((tab) => {
    const selected = tab === button;
    tab.setAttribute('aria-selected', String(selected));
    $(`tab-${tab.dataset.tab}`).hidden = !selected;
  });
}));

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

$('pack-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  await busy($('generate-pack'), async () => {
    const params = new URLSearchParams({
      budget: $('pack-budget').value,
      days: $('pack-days').value,
      q: $('pack-query').value,
      source: $('pack-source').value,
      collection: $('pack-collection').value,
    });
    const pack = await api(`pack?${params}`);
    packText = pack.text;
    $('pack-empty').hidden = true;
    $('pack-meta').hidden = false;
    const windowText = pack.since_days ? `最近 ${pack.since_days} 天` : '全部时间';
    const topicText = pack.q ? ` · 主题「${pack.q}」` : '';
    $('pack-meta').textContent = `${pack.item_count} 条证据 · 估算 ${pack.token_estimate} / ${pack.budget_tokens} tokens · ${windowText}${topicText}`;
    $('pack-text').textContent = pack.item_count ? pack.text : '当前筛选条件下暂无匹配证据。请调整主题、集合或时间范围。';
    $('pack-text').hidden = false;
    $('copy-pack').disabled = !pack.item_count;
    $('pack-citations').hidden = !pack.cites.length;
    $('citation-items').replaceChildren(...pack.cites.map((cite, index) => {
      const button = node('button', 'citation-button');
      const secSuffix = cite.section ? ` · ${cite.section}` : '';
      const demoSuffix = cite.demo ? ' · 演示' : '';
      button.append(node('span', '', `${String(index + 1).padStart(2, '0')}  ${cite.title}${secSuffix}${demoSuffix}`), node('span', '', '↗'));
      button.addEventListener('click', () => openItem(cite.item_id, button));
      return button;
    }));
    return pack;
  }, (r) => r.item_count ? '上下文已生成，引用可逐条回查' : '当前范围内暂无匹配证据');
});
$('copy-pack').addEventListener('click', async () => {
  try { await navigator.clipboard.writeText(packText); toast('已复制上下文正文'); }
  catch { toast('无法访问剪贴板，请选择正文后复制', true); }
});

window.addEventListener('hashchange', route);
refreshStatus().then(route).catch((error) => toast(error.message, true));
