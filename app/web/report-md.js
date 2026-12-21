/* 会议纪要渲染（首页详情与管理后台共用）
 * 只覆盖纪要会用到的语法（标题 / 列表 / 粗体 / 行内代码）。
 * 先把内容整体转义、再做标签替换，模型输出再怎么野也带不进 HTML。
 * 另外把腾讯会议同步过来的「一、… 1. …」整段长文还原成分节 / 分条 / 要点。
 */
(function () {
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
  }

  function mdInline(s) {
    return esc(s)
      .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
      .replace(/`([^`]+)`/g, '<code>$1</code>');
  }

  /* ---------- 整段长文还原成「分节 / 分条 / 要点」 ---------- */
  /* 腾讯会议同步过来的「主要内容」是元宝纪要的原样文本：
     一、二、分节、1. 2. 分条、「标签：说明」成句，全部挤在一行里没有任何换行，
     直接按段落渲染就是一大坨。这里按标记切层，还原成小标题 + 要点列表。 */

  const REP_SEC_RE = /[一二三四五六七八九十]{1,3}、/g;
  const REP_NO_RE = /\d{1,2}\s*[.、．](?!\d)/g;
  const REP_EDGE = /[。；;：:）)」』】\s]/;

  /* 是不是一坨没有结构的长文（自己写的 Markdown 不碰） */
  function repIsBlob(s) {
    const t = String(s || '').trim();
    if (t.length < 80) return false;
    if (/^#{1,6}\s/.test(t) || /^[>*-]\s/.test(t)) return false;
    REP_SEC_RE.lastIndex = 0;
    if (REP_SEC_RE.test(t)) return true;
    REP_NO_RE.lastIndex = 0;
    return REP_NO_RE.test(t) && /[。；]/.test(t);
  }

  /* 只在句读/空白之后切，避免把「150万」之类数字里的点当分隔 */
  function repSplit(text, re) {
    const out = [];
    let last = 0;
    let m;
    re.lastIndex = 0;
    while ((m = re.exec(text)) !== null) {
      const i = m.index;
      if (i > last && REP_EDGE.test(text.charAt(i - 1))) {
        out.push(text.slice(last, i));
        last = i;
      }
    }
    if (last < text.length) out.push(text.slice(last));
    return out.map((x) => x.trim()).filter(Boolean);
  }

  function repSents(text) {
    const out = [];
    const re = /[^。；;！？!?\n]+[。；;！？!?]*/g;
    let m;
    while ((m = re.exec(text)) !== null) {
      const s = m[0].trim();
      if (s) out.push(s);
    }
    return out;
  }

  /* 「标签：说明」→ 一条要点；标签太长或不是冒号开头就当普通句子 */
  function repLabel(sent) {
    const m = String(sent).match(/^([^，。；：:]{2,16})[：:]\s*([\s\S]*)$/);
    if (!m) return null;
    return { k: m[1].trim(), v: m[2] };
  }

  /* 分条的小标题与正文之间通常用一个空格隔开，形如「1. 客户核心诉求 统一接口改造预算：…」 */
  function repNoHead(rest) {
    const m = String(rest).match(/^([^。；：:\s]{2,20})[ \u3000]+([\s\S]+)$/);
    if (m) return { h: m[1], b: m[2] };
    return { h: '', b: String(rest) };
  }

  function repBodyHtml(body) {
    const out = [];
    let items = [];
    let para = [];
    const flushItems = () => {
      if (!items.length) return;
      out.push('<ul class="rep-items">'
        + items.map((x) => '<li>' + x + '</li>').join('') + '</ul>');
      items = [];
    };
    const flushPara = () => {
      if (!para.length) return;
      out.push('<p class="rep-p">' + mdInline(para.join('')) + '</p>');
      para = [];
    };
    repSents(body).forEach((s) => {
      const lb = repLabel(s);
      if (lb) {
        flushPara();
        items.push('<span class="rep-k">' + mdInline(lb.k) + '：</span>'
          + '<span class="rep-v">' + mdInline(lb.v) + '</span>');
      } else {
        flushItems();
        para.push(s);
      }
    });
    flushItems();
    flushPara();
    return out.join('');
  }

  function repOutlineHtml(text) {
    const out = [];
    const secRe = /^([一二三四五六七八九十]{1,3})、\s*([\s\S]*)$/;
    repSplit(text, REP_SEC_RE).forEach((chunk) => {
      const sm = chunk.match(secRe);
      const secNo = sm ? sm[1] : '';
      const blocks = repSplit(sm ? sm[2] : chunk, REP_NO_RE);
      /* 分条之前的短句才是本节标题（形如「一、接口改造费用方案背景」） */
      let title = '';
      if (blocks.length && !/^\d/.test(blocks[0])
          && blocks[0].length <= 24 && !/[。；]/.test(blocks[0])) {
        title = blocks.shift();
      }
      if (secNo || title) {
        out.push('<div class="rep-sec">'
          + (secNo ? '<span class="rep-sec-n">' + secNo + '</span>' : '')
          + '<span class="rep-sec-t">' + mdInline(title) + '</span></div>');
      }
      blocks.forEach((blk) => {
        const nm = blk.match(/^(\d{1,2})\s*[.、．]\s*([\s\S]*)$/);
        let body = blk;
        if (nm) {
          const nh = repNoHead(nm[2]);
          body = nh.b;
          if (nh.h) {
            out.push('<div class="rep-sub"><span class="rep-sub-n">' + nm[1] + '</span>'
              + '<span class="rep-sub-t">' + mdInline(nh.h) + '</span></div>');
          }
        }
        const inner = repBodyHtml(body);
        if (inner) out.push(inner);
      });
    });
    return '<div class="rep-ol">' + out.join('') + '</div>';
  }

  /* 会议概览：会议主题 ｜ 发言人 ｜ 会议摘要 挤成一行，拆成几行小表 */
  function repMetaHtml(line) {
    const parts = String(line).split(/\s*[｜|]\s*/).filter(Boolean);
    if (parts.length < 2) return '';
    const rows = [];
    for (const p of parts) {
      const m = p.match(/^([^：:]{2,8})[：:]\s*([\s\S]*)$/);
      if (!m) return '';
      rows.push('<div class="rep-row"><span class="rep-rk">' + mdInline(m[1]) + '</span>'
        + '<span class="rep-rv">' + mdInline(m[2]) + '</span></div>');
    }
    return '<div class="rep-meta">' + rows.join('') + '</div>';
  }

  /* ---------- Markdown 表格 ---------- */
  /* | 表头 | 表头 | / |---|---|  / | 单元格 | 单元格 |
     模型（尤其待办事项）经常输出 GFM 表格，之前被当普通段落原样显示成竖线长文。 */

  function tblSplit(line) {
    let s = String(line).trim();
    if (s.startsWith('|')) s = s.slice(1);
    if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
    const cells = [];
    let buf = '';
    for (let i = 0; i < s.length; i += 1) {
      const ch = s.charAt(i);
      if (ch === '\\' && s.charAt(i + 1) === '|') { buf += '|'; i += 1; continue; }
      if (ch === '|') { cells.push(buf.trim()); buf = ''; continue; }
      buf += ch;
    }
    cells.push(buf.trim());
    return cells;
  }

  function tblIsSep(line) {
    const s = String(line).trim();
    if (!s.includes('|') && !/^:?-+:?$/.test(s)) return false;
    if (!s.includes('-')) return false;
    return tblSplit(s).every((c) => /^:?-+:?$/.test(c));
  }

  /* 是表格起始行：本行含竖线，下一行是分隔行 */
  function tblStartAt(lines, i) {
    const cur = lines[i];
    if (!cur || !cur.includes('|')) return false;
    const next = lines[i + 1];
    if (next == null || !tblIsSep(next)) return false;
    return tblSplit(cur).length >= tblSplit(next).length;
  }

  function tblHtml(lines, i) {
    const head = tblSplit(lines[i]);
    const seps = tblSplit(lines[i + 1]);
    const align = head.map((_, k) => {
      const s = seps[k] || '';
      if (/^:-+:$/.test(s)) return 'center';
      if (/^-+:$/.test(s)) return 'right';
      if (/^:-+$/.test(s)) return 'left';
      return '';
    });
    const rows = [];
    let j = i + 2;
    while (j < lines.length) {
      const ln = lines[j].trim();
      if (!ln || !ln.includes('|')) break;
      if (/^#{1,6}\s/.test(ln)) break;
      if (tblIsSep(ln)) { j += 1; continue; }
      rows.push(tblSplit(ln));
      j += 1;
    }
    const cell = (tag, txt, k) => {
      const a = align[k] ? ' class="al-' + align[k] + '"' : '';
      return '<' + tag + a + '>' + mdInline(txt || '') + '</' + tag + '>';
    };
    const thead = '<thead><tr>' + head.map((c, k) => cell('th', c, k)).join('') + '</tr></thead>';
    const tbody = '<tbody>' + rows.map((r) => '<tr>'
      + head.map((_, k) => cell('td', r[k] || '', k)).join('') + '</tr>').join('') + '</tbody>';
    return {
      html: '<div class="md-table-wrap"><table class="md-table">' + thead + tbody + '</table></div>',
      next: j,
    };
  }

  function mdRender(src) {
    const lines = String(src || '').replace(/\r\n?/g, '\n').split('\n');
    const out = [];
    let para = [];
    let list = null;
    let ptNo = 0;

    const flushPara = () => {
      if (!para.length) return;
      out.push('<p>' + para.map(mdInline).join('<br>') + '</p>');
      para = [];
    };
    const flushList = () => {
      if (!list) return;
      const hasCard = list.some((x) => x.card);
      out.push('<ul class="md-list' + (hasCard ? ' pt-list' : '') + '">'
        + list.map((x) => x.html).join('') + '</ul>');
      list = null;
      ptNo = 0;
    };
    const flushAll = () => { flushPara(); flushList(); };

    for (let i = 0; i < lines.length; i += 1) {
      const line = String(lines[i]).replace(/\s+$/, '');
      if (!line.trim()) { flushAll(); continue; }

      /* 表格：整块吃掉，不与段落 / 列表 / 概览混在一起 */
      if (tblStartAt(lines, i)) {
        flushAll();
        const t = tblHtml(lines, i);
        out.push(t.html);
        i = t.next - 1;
        continue;
      }

      const h = line.match(/^(#{1,6})\s+(.+)$/);
      if (h) {
        flushAll();
        const lv = Math.min(h[1].length, 5);
        const txt = h[2].trim();
        /* 文档自带的一级标题与页面标题重复，不重复渲染 */
        if (lv === 1 && /^(会议纪要|会议记录|会议摘要|纪要)$/.test(txt)) continue;
        out.push('<div class="md-h lv' + lv + '">' + mdInline(txt) + '</div>');
        continue;
      }

      const li = line.match(/^\s*[-*+]\s+(.+)$/);
      if (li) {
        flushPara();
        if (!list) { list = []; ptNo = 0; }
        const body = li[1];
        const card = body.match(/^\*\*(.+?)\*\*\s*[：:]\s*([\s\S]*)$/);
        if (card) {
          ptNo += 1;
          /* 长要点常把好几位发言人的话串成一大段：按句读拆开，一句一行 */
          const txt = String(card[2]).trim();
          let segs = [txt];
          if (txt.length > 60) {
            segs = [];
            let buf = '';
            for (const ch of txt) {
              buf += ch;
              if (ch === '。' || ch === '；' || ch === ';') { segs.push(buf); buf = ''; }
            }
            if (buf.trim()) segs.push(buf);
            segs = segs.map((x) => x.trim().replace(/[；;]$/, '')).filter(Boolean);
          }
          const inner = segs
            .map((x) => '<p>' + mdInline(x)
              .replace(/^(说话人\s*\d+)/, '<span class="who">$1</span>') + '</p>')
            .join('');
          list.push({
            card: true,
            html: '<li class="pt"><div class="pt-h">'
              + '<span class="pt-n">' + String(ptNo).padStart(2, '0') + '</span>'
              + '<span class="pt-t">' + mdInline(card[1]) + '</span></div>'
              + '<div class="pt-b">' + inner + '</div></li>',
          });
        } else {
          list.push({ card: false, html: '<li>' + mdInline(body) + '</li>' });
        }
        continue;
      }

      /* 普通行：连续几行并成一段 */
      flushList();
      const txt = line.trim();
      /* 概览那种「主题 ｜ 发言人 ｜ 摘要」一行三段的，拆成三行 */
      if (txt.length > 40 && /[｜|]/.test(txt)) {
        const meta = repMetaHtml(txt);
        if (meta) { flushPara(); out.push(meta); continue; }
      }
      /* 挤成一坨的提纲长文，还原成分节 + 要点 */
      if (repIsBlob(txt)) {
        flushPara();
        out.push(repOutlineHtml(txt));
        continue;
      }
      para.push(txt);
    }
    flushAll();
    return out.join('');
  }

  /* 同一套切分，输出可读的 Markdown：导出的 .md 与页面看到的分层一致 */
  function mdNormalize(src) {
    const out = [];
    const secRe = /^([一二三四五六七八九十]{1,3})、\s*([\s\S]*)$/;
    String(src || '').replace(/\r\n?/g, '\n').split('\n').forEach((raw) => {
      const line = raw.trim();
      /* 表格行原样保留（否则长表格行可能被当成「挤成一坨的提纲」拆坏） */
      if (line.includes('|') && (line.startsWith('|') || /^:?-+:?(\s*\|\s*:?-+:?)+$/.test(line))) {
        out.push(raw);
        return;
      }
      if (!repIsBlob(line)) { out.push(raw); return; }
      repSplit(line, REP_SEC_RE).forEach((chunk) => {
        const sm = chunk.match(secRe);
        const secNo = sm ? sm[1] : '';
        const blocks = repSplit(sm ? sm[2] : chunk, REP_NO_RE);
        let title = '';
        if (blocks.length && !/^\d/.test(blocks[0])
            && blocks[0].length <= 24 && !/[。；]/.test(blocks[0])) {
          title = blocks.shift();
        }
        if (secNo || title) {
          out.push('', '### ' + (secNo ? secNo + '、' : '') + title, '');
        }
        blocks.forEach((blk) => {
          const nm = blk.match(/^(\d{1,2})\s*[.、．]\s*([\s\S]*)$/);
          let body = blk;
          if (nm) {
            const nh = repNoHead(nm[2]);
            body = nh.b;
            if (nh.h) out.push('', '#### ' + nm[1] + '. ' + nh.h, '');
          }
          repSents(body).forEach((s) => {
            const lb = repLabel(s);
            out.push(lb ? '- **' + lb.k + '**：' + lb.v : s);
          });
          out.push('');
        });
      });
    });
    return out.join('\n').replace(/\n{3,}/g, '\n\n').trim() + '\n';
  }

  window.mdInline = mdInline;
  window.mdRender = mdRender;
  window.mdNormalize = mdNormalize;
})();
