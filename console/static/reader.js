'use strict';

// A display-only Markdown subset. Evidence enters the DOM exclusively as text.
function appendReadingInline(parent, text) {
  // Very long unbroken lines (e.g. embedded data) can be displayed verbatim.
  if (text.length > 8192) { parent.append(text); return; }
  const tokens = /(`[^`\n]+`|\*\*[^*\n]+\*\*|!?\[[^\]\n]+\]\([^()\s]+\))/g;
  let offset = 0;
  for (const match of text.matchAll(tokens)) {
    parent.append(text.slice(offset, match.index));
    const token = match[0];
    if (token.startsWith('`')) parent.append(node('code', '', token.slice(1, -1)));
    else if (token.startsWith('**')) {
      const strong = node('strong');
      appendReadingInline(strong, token.slice(2, -2));
      parent.append(strong);
    } else {
      const [, label, href] = token.match(/!?\[(.+)\]\((.+)\)/);
      if (!token.startsWith('!') && /^https?:\/\//i.test(href)) {
        const link = node('a', '', label);
        link.href = href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        parent.append(link);
      } else if (!token.startsWith('!') && !/^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(href)) {
        const path = node('code', 'link-path', href);
        path.hidden = true;
        const toggle = node('button', 'path-toggle', label);
        toggle.type = 'button';
        toggle.title = href;
        toggle.setAttribute('aria-label', label + '，查看引用路径');
        toggle.setAttribute('aria-expanded', 'false');
        toggle.addEventListener('click', () => {
          path.hidden = !path.hidden;
          toggle.setAttribute('aria-expanded', String(!path.hidden));
        });
        parent.append(toggle, path);
      } else parent.append(token);
    }
    offset = match.index + token.length;
  }
  parent.append(text.slice(offset));
}

function openingFence(line) {
  return line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
}

function closesFence(line, fence) {
  const marker = line.trimEnd().replace(/^ {0,3}/, '');
  return marker.length >= fence.length && [...marker].every((ch) => ch === fence[0]);
}

function tableCells(line) {
  return line.trim().replace(/^\|/, '').replace(/(?<!\\)\|$/, '').split(/(?<!\\)\|/).map((cell) => cell.trim().replace(/\\\|/g, '|'));
}

function readingFragment(text) {
  const output = document.createDocumentFragment();
  const lines = text.split(/\r?\n/);
  const listMarker = /^( *)([-*+] |\d+[.)] )(.+)/;
  let paragraph;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (!line.trim()) { paragraph = null; continue; }
    const fence = openingFence(line);
    const heading = line.match(/^(#{1,6})\s+(.+)/);
    const list = line.match(listMarker);
    if (fence) {
      const code = [];
      while (++i < lines.length && !closesFence(lines[i], fence[1])) code.push(lines[i]);
      const pre = node('pre');
      pre.append(node('code', '', code.join('\n')));
      output.append(pre);
    } else if (line.includes('|') && lines[i + 1]?.includes('|') &&
               tableCells(lines[i + 1]).every((cell) => /^:?-{3,}:?$/.test(cell))) {
      const scroll = node('div', 'table-scroll');
      const table = node('table');
      const head = table.createTHead().insertRow();
      for (const value of tableCells(line)) {
        const cell = node('th');
        cell.scope = 'col';
        appendReadingInline(cell, value);
        head.append(cell);
      }
      i++;
      const body = table.createTBody();
      while (i + 1 < lines.length && lines[i + 1].includes('|') && !openingFence(lines[i + 1])) {
        const row = body.insertRow();
        for (const value of tableCells(lines[++i])) appendReadingInline(row.insertCell(), value);
      }
      scroll.append(table);
      const hint = node('small', 'table-hint', '左右滑动查看更多列');
      hint.hidden = true;
      output.append(hint, scroll);
    } else if (heading) {
      const title = node('h' + Math.min(6, heading[1].length + 1));
      appendReadingInline(title, heading[2]);
      output.append(title);
    } else if (list) {
      const stack = [];
      let entry = list;
      do {
        const depth = entry[1].length;
        const ordered = /^\d/.test(entry[2]);
        const type = ordered ? 'ol' : 'ul';
        while (stack.length && stack.at(-1).depth > depth) stack.pop();
        if (stack.at(-1)?.depth === depth && stack.at(-1).type !== type) stack.pop();
        if (stack.at(-1)?.depth !== depth) {
          const el = node(type);
          (stack.at(-1)?.el.lastElementChild || output).append(el);
          stack.push({ depth, type, el });
        }
        const li = node('li');
        if (ordered) li.value = parseInt(entry[2], 10);
        appendReadingInline(li, entry[3]);
        stack.at(-1).el.append(li);
        entry = lines[i + 1]?.match(listMarker);
        if (entry) i++;
      } while (entry);
    } else if (/^>\s?/.test(line)) {
      const quote = node('blockquote');
      appendReadingInline(quote, line.replace(/^> ?/, ''));
      while (lines[i + 1]?.startsWith('>')) {
        quote.append(node('br'));
        appendReadingInline(quote, lines[++i].replace(/^> ?/, ''));
      }
      output.append(quote);
    } else if (/^ {0,3}(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      output.append(node('hr'));
    } else {
      if (!paragraph) { paragraph = node('p'); output.append(paragraph); }
      else paragraph.append(node('br'));
      appendReadingInline(paragraph, line);
      continue;
    }
    paragraph = null;
  }
  return output;
}
