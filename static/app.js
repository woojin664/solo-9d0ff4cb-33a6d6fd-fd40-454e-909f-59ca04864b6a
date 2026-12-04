/* 交换机相机帧提前转发演练台 —— 前端逻辑（原生 JS，无外部依赖） */
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const PORT_COLORS = { A: '#2563eb', B: '#0d9488' };
const STATUS_META = {
  delivered:              { label: '好帧送达',                bar: '#16a34a', text: '#15803d' },
  bad_receiver_drop:      { label: '坏帧已发完·接收端丢弃',  bar: '#dc2626', text: '#b91c1c' },
  bad_pre_drop:           { label: '坏帧收齐即弃·未开传',   bar: '#f59e0b', text: '#b45309' },
  full_new:               { label: '槽满·丢弃新帧',          bar: '#94a3b8', text: '#475569' },
  evicted:                { label: '槽满·被抢占丢弃',        bar: '#ea580c', text: '#c2410c' },
};

const state = {
  rates: { a: '100', b: '100', e: '100' },
  slots: '4',
  policy: 'drop_new',
  frames: { A: [], B: [] },
  uid: 1,
};

let lastResult = null;
let lastPayload = null;
let activeMode = 'cut';
let initialRunDone = false;
let runSeq = 0;

/* ---------------- ⑤ 抓包时差核对状态 ---------------- */
const MATCH_MAX_ROWS = 80;
const matchState = {
  mode: 'cut',
  tol: '0.05',
  rows: [],          // {id, t, len, bad}
  uid: 1,
  runSeq: 0,
  lastReport: null,  // 最近一次 /api/match 响应
  chosenOffset: null,// 点选区间代表值（ms 数值/字符串），随下一次请求带上
  autoDemoDelta: null,
};

/* ---------------- 工具 ---------------- */

function escapeHtml(v) {
  return String(v ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function fmtMs(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—';
  const n = Number(v);
  const d = Math.abs(n) >= 1 ? 3 : Math.abs(n) >= 0.01 ? 4 : 6;
  return String(parseFloat(n.toFixed(d)));
}

function niceTicks(max, count = 8) {
  if (!(max > 0)) return { ticks: [0], step: 1 };
  const raw = max / count;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  let step;
  if (norm < 1.5) step = 1 * mag;
  else if (norm < 3) step = 2 * mag;
  else if (norm < 7) step = 5 * mag;
  else step = 10 * mag;
  const ticks = [];
  for (let v = 0; v <= max + step * 0.25; v += step) {
    ticks.push(Math.round(v * 1e9) / 1e9);
  }
  return { ticks, step };
}

function orderedFrames(res) {
  return [...res.frames].sort((a, b) => a.port_index - b.port_index || a.row - b.row);
}

function sharedTimeMax(data) {
  const vals = [0];
  for (const mode of ['saf', 'cut']) {
    for (const f of data.results[mode].frames) {
      for (const k of ['t0_ms', 'hdr_end_ms', 'rx_end_ms', 'tx_start_ms', 'tx_end_ms', 'drop_time_ms']) {
        if (f[k] !== null && f[k] !== undefined) vals.push(Number(f[k]));
      }
    }
  }
  return Math.max(...vals) * 1.06 || 1;
}

/* ---------------- 帧表 ---------------- */

function rowHTML(port, row, idx) {
  const crcCls = row.crc ? 'ok' : 'bad';
  return `
    <tr data-idx="${idx}">
      <td class="col-idx">${idx + 1}</td>
      <td><input type="text" inputmode="decimal" data-field="t" value="${escapeHtml(row.t)}" placeholder="0.000" aria-label="${port} 口第 ${idx + 1} 帧到达时刻 ms"></td>
      <td><input type="number" min="14" step="1" data-field="len" value="${escapeHtml(row.len)}" aria-label="${port} 口第 ${idx + 1} 帧长度字节"></td>
      <td>
        <select class="crc-select ${crcCls}" data-field="crc" aria-label="${port} 口第 ${idx + 1} 帧 CRC">
          <option value="true"${row.crc ? ' selected' : ''}>✓ 正确</option>
          <option value="false"${!row.crc ? ' selected' : ''}>✗ 错误</option>
        </select>
      </td>
      <td class="col-op"><button class="del-btn" data-del="${port}" data-idx="${idx}" title="删除该帧" aria-label="删除 ${port} 口第 ${idx + 1} 帧">✕</button></td>
    </tr>`;
}

function renderTables(onlyPort) {
  for (const p of ['A', 'B']) {
    if (onlyPort && onlyPort !== p) continue;
    const tbody = $(`#tbody-${p}`);
    const rows = state.frames[p];
    if (!rows.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="5">暂无帧，点击下方「＋ 添加 ${p} 帧」</td></tr>`;
    } else {
      tbody.innerHTML = rows.map((r, i) => rowHTML(p, r, i)).join('');
    }
    $(`#count-${p}`).textContent = `${rows.length} 帧`;
  }
}

function syncParamInputs() {
  $('#rate-a').value = state.rates.a;
  $('#rate-b').value = state.rates.b;
  $('#rate-e').value = state.rates.e;
  $('#slots').value = state.slots;
  const radio = document.querySelector(`input[name="policy"][value="${state.policy}"]`);
  if (radio) radio.checked = true;
}

function loadSample(sample) {
  state.rates = {
    a: String(sample.rates.a ?? '100'),
    b: String(sample.rates.b ?? '100'),
    e: String(sample.rates.e ?? '100'),
  };
  state.slots = String(sample.slots ?? 4);
  state.policy = sample.policy || 'drop_new';
  state.frames = { A: [], B: [] };
  for (const f of sample.frames || []) {
    const p = f.port === 'B' || f.port === 1 ? 'B' : 'A';
    state.frames[p].push({
      id: ++state.uid,
      t: String(f.t_ms ?? f.t ?? ''),
      len: String(f.length ?? 1500),
      crc: f.crc ?? f.crc_ok ?? true,
    });
  }
  syncParamInputs();
  renderTables();
}

function collectPayload() {
  state.rates.a = $('#rate-a').value.trim();
  state.rates.b = $('#rate-b').value.trim();
  state.rates.e = $('#rate-e').value.trim();
  state.slots = $('#slots').value.trim();
  const policyRadio = document.querySelector('input[name="policy"]:checked');
  state.policy = policyRadio ? policyRadio.value : 'drop_new';

  const frames = [];
  for (const p of ['A', 'B']) {
    state.frames[p].forEach((r) => {
      frames.push({
        port: p,
        t_ms: r.t,
        length: r.len === '' ? null : Number(r.len),
        crc: r.crc,
      });
    });
  }
  return {
    rates: { a: state.rates.a, b: state.rates.b, e: state.rates.e },
    slots: state.slots === '' ? null : Number(state.slots),
    policy: state.policy,
    frames,
  };
}

/* ---------------- 结果渲染 ---------------- */

function showError(msg) {
  const box = $('#error-box');
  box.hidden = false;
  box.textContent = msg;
}
function hideError() {
  const box = $('#error-box');
  box.hidden = true;
  box.textContent = '';
}

function buildCallout(data) {
  const cut = data.results.cut.summary;
  const saf = data.results.saf.summary;
  const lines = [];

  if (cut.bad_after_tx_receiver_drop > 0) {
    lines.push(
      `直通（边收边发）有 <b class="text-bad">${cut.bad_after_tx_receiver_drop}</b> 个 CRC 坏帧在整帧收齐前就已开传` +
      `（${cut.bad_after_tx_ids.map(escapeHtml).join('、')}），只能按出口线速把整帧连续发完，累计占线 ` +
      `<b class="text-bad">${fmtMs(cut.bad_egress_occupy_ms)} ms</b>，单帧最长 ` +
      `<b class="text-bad">${fmtMs(cut.bad_egress_max_ms)} ms</b>，发完后由接收端丢弃。`
    );
  } else {
    lines.push('直通模式下本批坏帧均未获得开传（多在出口排队期间 CRC 已确认），坏帧出口占线为 0 ms。');
  }

  lines.push(
    `存储转发（收齐再发）以整帧收齐为可发时刻，而 CRC 恰在收齐时才知道，因此 ` +
    `<b class="text-good">${saf.bad_pre_tx_dropped}</b> 个坏帧全部「未开传即丢」，坏帧出口占线 ` +
    `<b class="text-good">0 ms</b>；代价是好帧开传更晚——好帧首字节到开传的平均延迟：存储转发 ` +
    `<b>${fmtMs(saf.avg_start_delay_ms)} ms</b>，直通 <b>${fmtMs(cut.avg_start_delay_ms)} ms</b>。`
  );

  const cg = cut.good_squeezed_ids;
  const sg = saf.good_squeezed_ids;
  lines.push(
    `缓冲满导致的好帧损失：直通被挤掉 <b class="${cg.length ? 'text-bad' : 'text-good'}">${cg.length}</b> 帧` +
    `（${cg.length ? cg.map(escapeHtml).join('、') : '无'}）；存储转发被挤掉 ` +
    `<b class="${sg.length ? 'text-bad' : 'text-good'}">${sg.length}</b> 帧` +
    `（${sg.length ? sg.map(escapeHtml).join('、') : '无'}）。`
  );

  lines.push(
    `当前满槽策略：<b>${escapeHtml(data.input.policy_label)}</b>；峰值占用槽位：直通 ${cut.peak_slots}/${cut.slots}，` +
    `存储转发 ${saf.peak_slots}/${saf.slots}。可切换上方策略后重新运行，对比抢占行为。`
  );

  return `<div class="callout-title">本批对比要点</div><ul>${lines.map((l) => `<li>${l}</li>`).join('')}</ul>`;
}

function kpiCard(modeKey, s) {
  const meta = modeKey === 'cut'
    ? { cls: 'cut', badge: '边收边发', sub: '直通：14 字节帧头收齐即可排队开传' }
    : { cls: 'saf', badge: '收齐再发', sub: '存储转发：整帧收齐、CRC 可知后才开传' };
  const squeezed = s.good_squeezed_ids;
  return `
  <div class="kpi-card mode-${meta.cls}">
    <div class="kpi-card-head">
      <span class="mode-badge ${meta.cls}">${meta.badge}</span>
      <span class="sub">${meta.sub}</span>
    </div>
    <div class="kpi-main">
      <div class="kpi good"><b>${s.delivered_good}</b><span>好帧送达</span></div>
      <div class="kpi bad"><b>${s.bad_after_tx_receiver_drop}</b><span>坏帧上线·接收端丢</span></div>
      <div class="kpi warn"><b>${s.bad_pre_tx_dropped}</b><span>坏帧未发即弃</span></div>
      <div class="kpi muted"><b>${s.dropped_full_new + s.evicted_old}</b><span>缓冲压力丢帧</span></div>
    </div>
    <ul class="kpi-meta">
      <li>坏帧出口累计占线：<span class="${s.bad_egress_occupy_ms > 0 ? 'hl-bad' : 'hl-good'}">${fmtMs(s.bad_egress_occupy_ms)} ms</span>（最长 ${fmtMs(s.bad_egress_max_ms)} ms）</li>
      <li>好帧被挤掉：<b class="${squeezed.length ? 'hl-bad' : 'hl-good'}">${s.good_squeezed}</b> 帧${squeezed.length ? `（${squeezed.map(escapeHtml).join('、')}）` : '（无）'}</li>
      <li>槽满丢新 ${s.dropped_full_new} 帧${s.full_new_ids.length ? `（${s.full_new_ids.map(escapeHtml).join('、')}）` : ''}；抢占旧帧 ${s.evicted_old} 帧${s.evicted_ids.length ? `（被抢：${s.evicted_ids.map(escapeHtml).join('、')}）` : ''}</li>
      <li>峰值槽位 ${s.peak_slots}/${s.slots}；出口累计忙时 ${fmtMs(s.egress_busy_ms)} ms；末帧发完 ${fmtMs(s.last_tx_end_ms)} ms</li>
    </ul>
  </div>`;
}

function renderResults(data) {
  lastResult = data;
  $('#compare-callout').innerHTML = buildCallout(data);
  $('#kpi-grid').innerHTML = ['cut', 'saf'].map((m) => kpiCard(m, data.results[m].summary)).join('');
  $('#results').hidden = false;
  renderDetail(activeMode);
}

function renderDetail(mode) {
  activeMode = mode;
  $$('#mode-tabs .tab').forEach((t) => {
    const on = t.dataset.mode === mode;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  syncMatchModeRadio(mode);
  const res = lastResult.results[mode];
  const tMax = sharedTimeMax(lastResult);
  const panel = $('#tab-panel');
  panel.innerHTML = `
    <div class="chart-block">
      <p class="chart-title">逐帧收发时序（单位 ms，两种模式共用时间轴）</p>
      <p class="chart-sub">每帧上行细条为入线接收区间（左端竖线为 14 字节帧头收齐时刻）；下行粗条为出口连续发送区间；✕ 为丢弃点。悬停色块可见精确时刻与原因。</p>
      <div class="legend">
        <span class="legend-item"><span class="legend-swatch" style="background:${PORT_COLORS.A};opacity:.45"></span>入口 A 接收</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${PORT_COLORS.B};opacity:.45"></span>入口 B 接收</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.delivered.bar}"></span>好帧出口发送</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.bad_receiver_drop.bar}"></span>坏帧出口发送（接收端丢弃）</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.bad_pre_drop.bar}"></span>坏帧未开传丢弃</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.evicted.bar}"></span>抢占丢弃</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.full_new.bar}"></span>槽满丢新</span>
      </div>
      <div class="svg-scroll">${ganttSVG(res, tMax)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">共享缓冲槽占用曲线</p>
      <p class="chart-sub">每个被接收帧自首字节到达起占 1 槽，丢弃或出口发完释放；红色虚线为槽数上限。</p>
      <div class="svg-scroll">${occupancySVG(res, tMax)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">逐帧明细</p>
      <div class="table-wrap">${detailTableHTML(res)}</div>
    </div>`;
}

/* ---------------- SVG 甘特图 ---------------- */

function ganttSVG(res, tMax) {
  const frames = orderedFrames(res);
  const W = 1080;
  const LW = 60;
  const R = 18;
  const plotW = W - LW - R;
  const rowH = 38;
  const topY = 16;
  const axisGap = 34;
  const H = topY + frames.length * rowH + axisGap;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const { ticks } = niceTicks(tMax, 10);

  let svg = `<svg class="gantt" viewBox="0 0 ${W} ${H}" role="img" aria-label="${escapeHtml(res.mode_label)}逐帧时序图" xmlns="http://www.w3.org/2000/svg">`;
  // 网格 + 时间轴
  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${topY - 6}" x2="${x.toFixed(1)}" y2="${H - axisGap + 6}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  svg += `<line x1="${LW}" y1="${H - axisGap + 6}" x2="${W - R}" y2="${H - axisGap + 6}" stroke="#94a3b8" stroke-width="1"/>`;
  svg += `<text class="axis-label" x="${W - R}" y="${H - 26}" text-anchor="end" style="font-size:11px;font-weight:700;fill:#334155">时间 (ms)</text>`;

  frames.forEach((f, i) => {
    const rowTop = topY + i * rowH;
    const cy = rowTop + rowH / 2;
    const pColor = PORT_COLORS[f.port] || '#64748b';
    const st = STATUS_META[f.status] || STATUS_META.full_new;

    if (i % 2 === 1) {
      svg += `<rect x="${LW}" y="${rowTop + 2}" width="${plotW}" height="${rowH - 4}" rx="6" fill="#f8fafc"/>`;
    }
    // 行标签
    svg += `<circle cx="16" cy="${cy.toFixed(1)}" r="4.5" fill="${pColor}"/>`;
    svg += `<text class="gantt-label" x="26" y="${(cy + 4).toFixed(1)}">${escapeHtml(f.fid)}</text>`;
    if (!f.crc_ok) {
      svg += `<text x="${52}" y="${(cy + 4).toFixed(1)}" font-size="11" fill="#dc2626" font-weight="800">✗</text>`;
    }

    // 入线接收细条（全程按入口线速）
    const rxX = X(f.t0_ms);
    const rxW = Math.max(1.2, X(f.rx_end_ms) - rxX);
    svg += `<rect x="${rxX.toFixed(2)}" y="${(cy - 12).toFixed(1)}" width="${rxW.toFixed(2)}" height="7" rx="2.5" fill="${pColor}" opacity="0.30" stroke="${pColor}" stroke-width="0.8">
      <title>${escapeHtml(`${f.fid}（入口 ${f.port}${f.crc_ok ? '，CRC 正确' : '，CRC 错误'}）入线接收：${fmtMs(f.t0_ms)} → ${fmtMs(f.rx_end_ms)} ms，${f.length} 字节 @ ${f.rate_in_mbps} Mbps`)}</title></rect>`;
    // 帧头收齐刻度
    const hx = X(f.hdr_end_ms);
    svg += `<line x1="${hx.toFixed(2)}" y1="${(cy - 14).toFixed(1)}" x2="${hx.toFixed(2)}" y2="${(cy - 3).toFixed(1)}" stroke="${pColor}" stroke-width="1.6"/>`;

    if (f.tx_start_ms !== null && f.tx_end_ms !== null) {
      const txX = X(f.tx_start_ms);
      const txW = Math.max(2, X(f.tx_end_ms) - txX);
      const tip = `${f.fid} 出口发送：${fmtMs(f.tx_start_ms)} → ${fmtMs(f.tx_end_ms)} ms，连续占线 ${fmtMs(f.tx_duration_ms)} ms（${f.length} 字节）；结果：${f.status_label}${f.drop_reason ? '；' + f.drop_reason : ''}`;
      svg += `<rect x="${txX.toFixed(2)}" y="${(cy + 2).toFixed(1)}" width="${txW.toFixed(2)}" height="14" rx="3.5" fill="${st.bar}">
        <title>${escapeHtml(tip)}</title></rect>`;
      // 时长标签
      const durText = `${fmtMs(f.tx_duration_ms)}`;
      if (txW >= 52) {
        svg += `<text x="${(txX + 6).toFixed(1)}" y="${(cy + 12).toFixed(1)}" font-size="10" font-weight="700" fill="#fff">${durText}</text>`;
      } else if (f.status === 'bad_receiver_drop') {
        svg += `<text class="gantt-dur" x="${(txX + txW + 5).toFixed(1)}" y="${(cy + 12).toFixed(1)}" fill="${st.text}">${durText}ms</text>`;
      }
    } else {
      // 丢弃点 ✕
      const dt = f.drop_time_ms !== null ? f.drop_time_ms : f.t0_ms;
      const dx = X(dt);
      const my = cy + 9;
      const reason = f.drop_reason || f.status_label;
      svg += `<g><title>${escapeHtml(`${f.fid}：${f.status_label}；${reason}`)}</title>
        <circle cx="${dx.toFixed(1)}" cy="${my.toFixed(1)}" r="8" fill="#fff" stroke="${st.bar}" stroke-width="1.6"/>
        <path d="M ${(dx - 3.6).toFixed(1)} ${(my - 3.6).toFixed(1)} L ${(dx + 3.6).toFixed(1)} ${(my + 3.6).toFixed(1)} M ${(dx + 3.6).toFixed(1)} ${(my - 3.6).toFixed(1)} L ${(dx - 3.6).toFixed(1)} ${(my + 3.6).toFixed(1)}"
          stroke="${st.bar}" stroke-width="2" stroke-linecap="round"/></g>`;
    }
  });

  svg += `</svg>`;
  return svg;
}

/* ---------------- 槽位占用曲线 ---------------- */

function occupancySVG(res, tMax) {
  const pts = res.occupancy || [];
  const slots = res.summary.slots;
  const peak = res.summary.peak_slots;
  const W = 1080;
  const LW = 60;
  const R = 18;
  const plotW = W - LW - R;
  const H = 172;
  const top = 18;
  const bottom = 32;
  const plotH = H - top - bottom;
  const yMax = Math.max(slots, peak, 1) + 1;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const Y = (c) => top + (1 - c / yMax) * plotH;
  const { ticks } = niceTicks(tMax, 10);
  const yTicks = niceTicks(yMax, 5);

  let svg = `<svg class="occ" viewBox="0 0 ${W} ${H}" role="img" aria-label="共享缓冲槽占用曲线" xmlns="http://www.w3.org/2000/svg">`;
  // 横向网格 + Y 刻度
  for (const yt of yTicks.ticks) {
    const y = Y(yt);
    svg += `<line class="grid-line" x1="${LW}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}"/>`;
    svg += `<text class="axis-label" x="${LW - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end">${yt}</text>`;
  }
  // X 轴刻度
  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${top}" x2="${x.toFixed(1)}" y2="${top + plotH}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  // 槽数上限线
  const ly = Y(slots);
  svg += `<line class="limit-line" x1="${LW}" y1="${ly.toFixed(1)}" x2="${W - R}" y2="${ly.toFixed(1)}"/>`;
  svg += `<text class="limit-text" x="${W - R}" y="${(ly - 5).toFixed(1)}" text-anchor="end">槽数上限 ${slots}</text>`;

  // 阶梯面积 + 线（post-step：到新时刻先水平再垂直）
  if (pts.length) {
    let line = `M ${X(pts[0][0]).toFixed(2)} ${Y(pts[0][1]).toFixed(2)}`;
    for (let i = 1; i < pts.length; i++) {
      line += ` H ${X(pts[i][0]).toFixed(2)} V ${Y(pts[i][1]).toFixed(2)}`;
    }
    const lastX = X(pts[pts.length - 1][0]);
    const area = `${line} L ${lastX.toFixed(2)} ${Y(0).toFixed(2)} L ${X(pts[0][0]).toFixed(2)} ${Y(0).toFixed(2)} Z`;
    svg += `<path class="occ-area" d="${area}"/>`;
    svg += `<path class="occ-line" d="${line}"/>`;
  }
  svg += `<text class="axis-label" x="${LW}" y="${H - 24}" style="font-size:11px;font-weight:700;fill:#334155">槽数</text>`;
  svg += `</svg>`;
  return svg;
}

/* ---------------- 明细表 ---------------- */

function detailTableHTML(res) {
  const rows = orderedFrames(res);
  const body = rows.map((f) => {
    const st = STATUS_META[f.status] || { label: f.status_label };
    const reason = f.drop_reason
      ? escapeHtml(f.drop_reason)
      : (f.status === 'delivered'
        ? `按出口线速连续发完 ${f.length} 字节（占线 ${fmtMs(f.tx_duration_ms)} ms），接收端 CRC 正确，帧完整送达。`
        : '—');
    return `
    <tr class="row-${f.status}">
      <td class="fid">${escapeHtml(f.fid)}</td>
      <td><span class="port-tag p${f.port_index}">${f.port}</span></td>
      <td>${f.crc_ok ? '<span class="crc ok">✓ 正确</span>' : '<span class="crc bad">✗ 错误</span>'}</td>
      <td class="num">${fmtMs(f.t0_ms)}</td>
      <td class="num">${fmtMs(f.hdr_end_ms)}</td>
      <td class="num">${fmtMs(f.rx_end_ms)}</td>
      <td class="num">${fmtMs(f.tx_start_ms)}</td>
      <td class="num">${fmtMs(f.tx_end_ms)}</td>
      <td class="num">${f.tx_duration_ms === null ? '—' : fmtMs(f.tx_duration_ms)}</td>
      <td class="num">${f.start_delay_ms === null ? '—' : fmtMs(f.start_delay_ms)}</td>
      <td><span class="badge st-${f.status}">${escapeHtml(f.status_label || st.label)}</span></td>
      <td class="reason">${reason}</td>
    </tr>`;
  }).join('');
  return `
  <table class="detail-table frame-table">
    <thead><tr>
      <th>帧号</th><th>入口</th><th>CRC</th>
      <th style="text-align:right">首字节到达<br>(ms)</th>
      <th style="text-align:right">帧头收齐<br>(ms)</th>
      <th style="text-align:right">整帧收齐<br>(ms)</th>
      <th style="text-align:right">发送开始<br>(ms)</th>
      <th style="text-align:right">发送结束<br>(ms)</th>
      <th style="text-align:right">出口占线<br>(ms)</th>
      <th style="text-align:right">开传延迟*<br>(ms)</th>
      <th>送达结果</th><th>丢弃原因 / 说明</th>
    </tr></thead>
    <tbody>${body}</tbody>
  </table>
  <p class="hint" style="margin:8px 2px 0">* 开传延迟 = 发送开始时刻 − 首字节到达时刻（含帧头接收与出口排队等待）。</p>`;
}

/* ---------------- 运行与事件绑定 ---------------- */

async function runSimulation({ scroll = true, autoDemo = false } = {}) {
  const seq = ++runSeq;
  const btn = $('#btn-run');
  const status = $('#run-status');
  btn.disabled = true;
  status.textContent = '正在按离散事件推演两种模式…';
  hideError();
  const payload = collectPayload();
  lastPayload = payload;
  try {
    const resp = await fetch('/api/simulate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => null);
    if (seq !== runSeq) return; // 已有更新的一次运行，本次结果作废
    if (!resp.ok || !data) {
      showError((data && data.error) || `服务返回异常（HTTP ${resp.status}）`);
      return;
    }
    renderResults(data);
    status.textContent = `完成：${data.results.cut.summary.total} 帧 × 2 模式`;
    if (scroll) {
      $('#results').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    if (autoDemo) {
      // 首次打开：用内置样例的直通好帧自动造一组抓包并跑一次时差核对
      fillDemoCapture({ autoRun: true, delta: 25 });
    }
  } catch (err) {
    if (seq !== runSeq) return;
    showError(`无法连接仿真服务（${err.message}）。请确认 Flask 已启动（docker compose up 或 python app.py）。`);
  } finally {
    if (seq === runSeq) {
      btn.disabled = false;
      setTimeout(() => {
        if (seq === runSeq) status.textContent = '';
      }, 4000);
    }
  }
}

async function loadSampleAndRun() {
  try {
    const resp = await fetch('/api/sample');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const sample = await resp.json();
    loadSample(sample);
    hideError();
    await runSimulation();
  } catch (err) {
    showError(`载入样例失败：${err.message}`);
  }
}

function wireEvents() {
  $('#btn-run').addEventListener('click', () => runSimulation());
  $('#btn-sample').addEventListener('click', loadSampleAndRun);
  $('#btn-clear').addEventListener('click', () => {
    state.frames = { A: [], B: [] };
    renderTables();
    hideError();
    $('#results').hidden = true;
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  $$('[data-add]').forEach((btn) => btn.addEventListener('click', () => {
    const p = btn.dataset.add;
    state.frames[p].push({ id: ++state.uid, t: '', len: '1500', crc: true });
    renderTables(p);
    const input = $(`#tbody-${p} tr:last-child input[data-field="t"]`);
    if (input) input.focus();
  }));

  for (const p of ['A', 'B']) {
    const tbody = $(`#tbody-${p}`);
    const syncFromEvent = (e) => {
      const tr = e.target.closest('tr');
      if (!tr) return;
      const idx = Number(tr.dataset.idx);
      const field = e.target.dataset.field;
      const row = state.frames[p][idx];
      if (!row || !field) return;
      if (field === 'crc') {
        row.crc = e.target.value === 'true';
        e.target.classList.toggle('ok', row.crc);
        e.target.classList.toggle('bad', !row.crc);
      } else {
        row[field] = e.target.value;
      }
    };
    tbody.addEventListener('input', syncFromEvent);
    tbody.addEventListener('change', syncFromEvent);
    tbody.addEventListener('click', (e) => {
      const del = e.target.closest('[data-del]');
      if (!del) return;
      const idx = Number(del.dataset.idx);
      state.frames[p].splice(idx, 1);
      renderTables(p);
    });
  }

  $('#mode-tabs').addEventListener('click', (e) => {
    const tab = e.target.closest('.tab');
    if (!tab || !lastResult) return;
    renderDetail(tab.dataset.mode);
  });

  for (const id of ['rate-a', 'rate-b', 'rate-e', 'slots']) {
    $(`#${id}`).addEventListener('input', () => {
      state.rates.a = $('#rate-a').value;
      state.rates.b = $('#rate-b').value;
      state.rates.e = $('#rate-e').value;
      state.slots = $('#slots').value;
    });
  }
  $$('input[name="policy"]').forEach((r) => r.addEventListener('change', () => {
    state.policy = r.value;
  }));

  wireMatchEvents();
}

/* ---------------- ⑤ 抓包时差 / 漏采核对 ---------------- */

const MATCH_MODE_LABELS = { cut: '边收边发（直通）', saf: '收齐再发（存储转发）' };

const MATCH_PLACEHOLDER_HTML = `
  <div class="match-placeholder">
    <svg viewBox="0 0 48 48" width="42" height="42" aria-hidden="true">
      <circle cx="24" cy="24" r="20" fill="#dbeafe" stroke="#93c5fd" stroke-width="2"/>
      <path d="M14 24h20M24 14v20" stroke="#1d4ed8" stroke-width="2.4" stroke-linecap="round"/>
    </svg>
    <p>填好左侧记录与容差后点「运行时差核对」。<br>也可先点「生成示例抓包」，或用两个「自测样例」按钮直接查看<b>分开区间</b>与<b>无解标行</b>效果。</p>
  </div>`;

function matchRowHTML(r, i) {
  const flag = r.bad ? '<span class="row-flag" title="第一条无法与前面记录一起配上的行">!</span>' : '';
  return `
    <tr data-row="${i}"${r.bad ? ' class="match-row-bad"' : ''}>
      <td class="col-idx">${i + 1}${flag}</td>
      <td><input type="text" inputmode="decimal" data-field="t" value="${escapeHtml(r.t)}" placeholder="如 0.24112" aria-label="第 ${i + 1} 条抓包收完时刻 ms"></td>
      <td><input type="number" min="1" step="1" data-field="len" value="${escapeHtml(r.len)}" aria-label="第 ${i + 1} 条抓包帧长字节"></td>
      <td class="col-op"><button class="del-btn" data-match-del="${i}" title="删除该记录" aria-label="删除第 ${i + 1} 条抓包记录">✕</button></td>
    </tr>`;
}

function renderMatchTable() {
  const tbody = $('#tbody-match');
  if (!tbody) return;
  if (!matchState.rows.length) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="4">暂无抓包记录，点击下方「＋ 添加抓包记录」或使用示例按钮</td></tr>`;
  } else {
    tbody.innerHTML = matchState.rows.map((r, i) => matchRowHTML(r, i)).join('');
  }
  $('#match-count').textContent = `${matchState.rows.length} / ${MATCH_MAX_ROWS} 条`;
}

function renderMatchPlaceholder() {
  const box = $('#match-result');
  if (box) box.innerHTML = MATCH_PLACEHOLDER_HTML;
}

function showMatchError(msg) {
  const box = $('#match-error');
  box.hidden = false;
  box.textContent = msg;
}
function hideMatchError() {
  const box = $('#match-error');
  box.hidden = true;
  box.textContent = '';
}
function setMatchStatus(msg) {
  const el = $('#match-status');
  if (el) el.textContent = msg || '';
}

function syncMatchModeRadio(mode) {
  matchState.mode = mode;
  const radio = document.querySelector(`input[name="match-mode"][value="${mode}"]`);
  if (radio && !radio.checked) radio.checked = true;
}

function applyMatchMode(mode) {
  syncMatchModeRadio(mode);
  if (lastResult) renderDetail(mode);
}

function clearMatchBadMarks() {
  matchState.rows.forEach((r) => { r.bad = false; });
  $$('#tbody-match tr.match-row-bad').forEach((tr) => {
    tr.classList.remove('match-row-bad');
    const flag = tr.querySelector('.row-flag');
    if (flag) flag.remove();
  });
}

function markMatchBadRow(row) {
  const idx = Number(row) - 1;
  if (idx < 0 || idx >= matchState.rows.length) return;
  matchState.rows[idx].bad = true;
  const tr = $(`#tbody-match tr[data-row="${idx}"]`);
  if (!tr) return;
  tr.classList.add('match-row-bad');
  const idxTd = tr.querySelector('.col-idx');
  if (idxTd && !idxTd.querySelector('.row-flag')) {
    idxTd.insertAdjacentHTML('beforeend', '<span class="row-flag" title="第一条无法与前面记录一起配上的行">!</span>');
  }
  tr.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function captureTimeText(v) {
  return String(parseFloat(Number(v).toFixed(6)));
}

/* 用当前模式的送达好帧造一组抓包：固定时差 Δ，跳过出口顺序第 4 个好帧（漏采） */
function fillDemoCapture({ autoRun = false, delta = 25 } = {}) {
  if (!lastResult) {
    showMatchError('演练结果尚未就绪，请先在上方运行演练（页面打开时会自动跑内置样例）。');
    return;
  }
  const res = lastResult.results[matchState.mode];
  if (!res) {
    showMatchError('当前模式的演练结果不可用，请重新运行演练。');
    return;
  }
  const goods = res.frames
    .filter((f) => f.status === 'delivered' && f.tx_end_ms !== null && f.tx_end_ms !== undefined)
    .sort((a, b) => Number(a.tx_end_ms) - Number(b.tx_end_ms));
  if (!goods.length) {
    showMatchError(`「${res.mode_label}」没有已送达的好帧，无法生成示例抓包；请换一种转发模式或调整演练批次。`);
    return;
  }
  const skippedOrdinal = 4; // 演示漏采：跳过出口发完顺序第 4 个好帧
  matchState.rows = goods
    .filter((_, i) => i !== skippedOrdinal - 1)
    .map((f) => ({
      id: ++matchState.uid,
      t: captureTimeText(Number(f.tx_end_ms) + delta),
      len: String(f.length),
      bad: false,
    }));
  matchState.tol = '0.05';
  $('#match-tol').value = '0.05';
  matchState.selectedComponentIndex = null;
  hideMatchError();
  renderMatchTable();
  if (autoRun) runMatchAnalysis();
}

/* 自测样例 A：针对内置样例直通好帧，2 条 1500B 记录可落在 4 个分开的时差分量 */
function fillSplitPreset() {
  applyMatchMode('cut');
  matchState.tol = '0.01';
  $('#match-tol').value = '0.01';
  matchState.rows = [
    { id: ++matchState.uid, t: '0.12112', len: '1500', bad: false },
    { id: ++matchState.uid, t: '0.24112', len: '1500', bad: false },
  ];
  matchState.selectedComponentIndex = null;
  hideMatchError();
  renderMatchTable();
  runMatchAnalysis();
}

/* 自测样例 B：64B 记录只能配出口第 8 帧(A6)，1200B 记录只能配第 6 帧(A4)，顺序强制冲突 */
function fillBadPreset() {
  applyMatchMode('cut');
  matchState.tol = '0.01';
  $('#match-tol').value = '0.01';
  matchState.rows = [
    { id: ++matchState.uid, t: '0.94224', len: '64', bad: false },
    { id: ++matchState.uid, t: '0.81712', len: '1200', bad: false },
  ];
  matchState.selectedComponentIndex = null;
  hideMatchError();
  renderMatchTable();
  runMatchAnalysis();
}

function collectMatchSubmitRows() {
  const tol = Number(matchState.tol);
  if (matchState.tol.trim() === '' || !Number.isFinite(tol) || tol < 0) {
    showMatchError('时间容差必须是不小于 0 的数字（单位 ms）。');
    return null;
  }
  if (!matchState.rows.length) {
    showMatchError('请至少填写 1 条抓包记录（收完时刻 + 帧长）。');
    return null;
  }
  if (matchState.rows.length > MATCH_MAX_ROWS) {
    showMatchError(`抓包记录最多 ${MATCH_MAX_ROWS} 条（当前 ${matchState.rows.length} 条）。`);
    return null;
  }
  const rows = [];
  for (let i = 0; i < matchState.rows.length; i += 1) {
    const r = matchState.rows[i];
    const t = String(r.t ?? '').trim();
    const len = Number(r.len);
    if (t === '' || !Number.isFinite(Number(t))) {
      showMatchError(`第 ${i + 1} 条记录的收完时刻「${r.t}」不是合法数字（单位 ms）。`);
      return null;
    }
    if (!Number.isInteger(len) || len < 1) {
      showMatchError(`第 ${i + 1} 条记录的帧长「${r.len}」必须是不小于 1 的整数（字节）。`);
      return null;
    }
    rows.push({ t_ms: t, length: len });
  }
  return { tol, rows };
}

async function runMatchAnalysis(offsetMs, componentIndex) {
  hideMatchError();
  const submitted = collectMatchSubmitRows();
  if (!submitted) return;
  if (!lastPayload) {
    showMatchError('还没有本次演练输入：请先在上方点「运行演练」（页面打开时已自动载入样例并运行）。');
    return;
  }
  const seq = ++matchState.runSeq;
  const btn = $('#btn-match-run');
  btn.disabled = true;
  setMatchStatus('正在精确枚举全部可行时差区间…');
  clearMatchBadMarks();

  const body = {
    mode: matchState.mode,
    tolerance_ms: matchState.tol.trim(),
    records: submitted.rows,
    sim_payload: lastPayload,
  };
  if (offsetMs !== undefined && offsetMs !== null) body.offset_ms = offsetMs;
  if (componentIndex !== undefined && componentIndex !== null) body.component_index = componentIndex;

  try {
    const resp = await fetch('/api/match', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await resp.json().catch(() => null);
    if (seq !== matchState.runSeq) return;
    if (!resp.ok || !data) {
      showMatchError((data && data.error) || `服务返回异常（HTTP ${resp.status}）`);
      return;
    }
    matchState.lastReport = data;
    if (componentIndex === undefined && (offsetMs === undefined || offsetMs === null)) {
      matchState.selectedComponentIndex = data.components.length ? data.components[0].index : null;
    }
    renderMatchReport(data);
    if (!data.feasible && data.first_bad_row) markMatchBadRow(data.first_bad_row);
    setMatchStatus(
      data.feasible
        ? `核对完成：${data.component_count} 个可行分量（区间 ${data.interval_count} / 单点 ${data.point_count}）`
        : `核对完成：无解，第一条坏行是第 ${data.first_bad_row} 行`,
    );
  } catch (err) {
    if (seq !== matchState.runSeq) return;
    showMatchError(`无法连接核对服务（${err.message}）。请确认 Flask 已启动（docker compose up --build）。`);
  } finally {
    if (seq === matchState.runSeq) {
      btn.disabled = false;
      setTimeout(() => {
        if (seq === matchState.runSeq) setMatchStatus('');
      }, 6000);
    }
  }
}

/* ---------------- 核对结果渲染 ---------------- */

function matchStaleChip(d) {
  if (d.mode === matchState.mode) return '';
  return `<span class="stale-chip">当前模式已切到「${escapeHtml(MATCH_MODE_LABELS[matchState.mode] || matchState.mode)}」，下表仍是「${escapeHtml(d.mode_label)}」的结果，请重新运行</span>`;
}

function offsetAxisSVG(comps, chosenDeltaMs) {
  if (!comps || !comps.length) return '';
  const vals = [];
  for (const c of comps) {
    if (c.kind === 'point') vals.push(c.value_ms);
    else vals.push(c.lo_ms, c.hi_ms);
  }
  let lo = Math.min(...vals);
  let hi = Math.max(...vals);
  if (!(hi > lo)) { lo -= 1; hi += 1; }
  const span = hi - lo;
  const pad = Math.max(span * 0.14, Math.abs(hi) * 1e-4, 0.001);
  lo -= pad;
  hi += pad;

  const W = 780;
  const H = 132;
  const ML = 52;
  const MR = 20;
  const TOP = 30;
  const BASE_Y = 72;
  const plotW = W - ML - MR;
  const X = (v) => ML + ((Number(v) - lo) / (hi - lo)) * plotW;

  let svg = `<svg class="offset-axis" viewBox="0 0 ${W} ${H}" role="img" aria-label="全部可行时差分量数轴" xmlns="http://www.w3.org/2000/svg">`;
  const ticks = 5;
  for (let i = 0; i <= ticks; i += 1) {
    const v = lo + ((hi - lo) * i) / ticks;
    const x = X(v);
    svg += `<line class="axis-tick" x1="${x.toFixed(1)}" y1="${BASE_Y - 4}" x2="${x.toFixed(1)}" y2="${BASE_Y + 4}"/>`;
    svg += `<text class="axis-text" x="${x.toFixed(1)}" y="${BASE_Y + 20}" text-anchor="middle">${escapeHtml(fmtMs(v))}</text>`;
  }
  svg += `<line class="axis-base" x1="${ML}" y1="${BASE_Y}" x2="${W - MR}" y2="${BASE_Y}"/>`;
  if (chosenDeltaMs !== null && chosenDeltaMs !== undefined) {
    const xc = X(chosenDeltaMs);
    svg += `<line class="chosen-marker" x1="${xc.toFixed(1)}" y1="${TOP - 8}" x2="${xc.toFixed(1)}" y2="${BASE_Y + 12}"/>`;
    svg += `<text class="chosen-text" x="${xc.toFixed(1)}" y="${TOP - 12}">Δ*</text>`;
  }
  for (const c of comps) {
    const sel = matchState.selectedComponentIndex === c.index ? ' selected' : '';
    if (c.kind === 'point') {
      const x = X(c.value_ms);
      svg += `<circle class="comp-point${sel}" cx="${x.toFixed(1)}" cy="${BASE_Y}" r="7" data-comp-index="${c.index}" role="button" tabindex="0" aria-label="单点时差 ${escapeHtml(c.value_text)} ms，点击查看配对"/>`;
      svg += `<text class="comp-label" x="${x.toFixed(1)}" y="${BASE_Y - 14}">${c.index}</text>`;
    } else {
      const x1 = X(c.lo_ms);
      const x2 = X(c.hi_ms);
      const mid = (x1 + x2) / 2;
      svg += `<line x1="${x1.toFixed(1)}" y1="${BASE_Y}" x2="${x2.toFixed(1)}" y2="${BASE_Y}" stroke="transparent" stroke-width="20" data-comp-index="${c.index}"/>`;
      svg += `<line class="comp-seg${sel}" x1="${x1.toFixed(1)}" y1="${BASE_Y}" x2="${x2.toFixed(1)}" y2="${BASE_Y}" data-comp-index="${c.index}"/>`;
      svg += `<text class="comp-label" x="${mid.toFixed(1)}" y="${BASE_Y - 14}">${escapeHtml(`区间 ${c.index}`)}</text>`;
    }
  }
  svg += `<text class="axis-text" x="${W - MR}" y="${H - 6}" text-anchor="end" style="font-weight:700">时差 Δ (ms)，端点含等号</text>`;
  svg += `</svg>`;
  return `<div class="offset-axis-wrap">${svg}</div>`;
}

function offsetChipsHTML(comps) {
  return `<div class="offset-chip-list">${comps.map((c) => {
    const sel = matchState.selectedComponentIndex === c.index ? ' selected' : '';
    const range = c.kind === 'point'
      ? `Δ = ${escapeHtml(c.value_text)} ms（单点）`
      : `[ ${escapeHtml(c.lo_text)} , ${escapeHtml(c.hi_text)} ] ms`;
    const kindLabel = c.kind === 'point' ? `单点 ${c.index}` : `区间 ${c.index}`;
    const note = c.kind === 'point' ? '退化分量' : '闭区间·含端点';
    return `
      <button type="button" class="offset-chip kind-${c.kind}${sel}" data-comp-index="${c.index}">
        <span class="chip-kind">${kindLabel}</span>
        <span class="chip-range">${range}</span>
        <span class="chip-note">${note} · 点击看此分量配对</span>
      </button>`;
  }).join('')}</div>`;
}

function staticPrefixChipsHTML(comps) {
  return `<div class="offset-chip-list">${comps.map((c) => {
    const range = c.kind === 'point'
      ? `Δ = ${escapeHtml(c.value_text)} ms（单点）`
      : `[ ${escapeHtml(c.lo_text)} , ${escapeHtml(c.hi_text)} ] ms`;
    const kindLabel = c.kind === 'point' ? `单点 ${c.index}` : `区间 ${c.index}`;
    return `
      <div class="offset-chip kind-${c.kind}" style="cursor:default">
        <span class="chip-kind">${kindLabel}</span>
        <span class="chip-range">${range}</span>
        <span class="chip-note">前 ${matchState.lastReport ? matchState.lastReport.prefix_row_count : ''} 行可行分量</span>
      </div>`;
  }).join('')}</div>`;
}

function pairingTableHTML(d) {
  const body = d.pairing.map((p) => `
    <tr>
      <td class="num">${p.record_row}</td>
      <td class="num">${escapeHtml(p.record_t_text)}</td>
      <td class="num">${p.record_length}</td>
      <td class="arrow">→</td>
      <td class="num">${p.frame_ordinal}</td>
      <td class="fid">${escapeHtml(p.fid)}</td>
      <td class="num">${p.frame_length}</td>
      <td class="num">${escapeHtml(p.tx_end_text)}</td>
      <td class="num">${escapeHtml(p.residual_text)}</td>
      <td class="num"><span class="resid-ok">✓ ${fmtMs(p.abs_residual_ms)}</span></td>
    </tr>`).join('');
  return `
  <div class="table-wrap">
    <table class="match-pair-table frame-table">
      <thead><tr>
        <th style="text-align:right">抓包行</th>
        <th style="text-align:right">收完时刻<br>(ms)</th>
        <th style="text-align:right">记录帧长</th>
        <th></th>
        <th style="text-align:right">出口序号</th>
        <th>帧号</th>
        <th style="text-align:right">出口帧长</th>
        <th style="text-align:right">出口发完<br>(ms)</th>
        <th style="text-align:right">校正差*<br>(ms)</th>
        <th style="text-align:right">|差|≤ε</th>
      </tr></thead>
      <tbody>${body}</tbody>
    </table>
  </div>
  <p class="hint" style="margin:8px 2px 0">* 校正差 = 收完时刻 − Δ − 出口发完时刻；本次 Δ = ${escapeHtml(d.chosen_delta_text)} ms，容差 ε = ${escapeHtml(d.tolerance_text)} ms。出口序号是该模式送达好帧按发完顺序的编号。</p>`;
}

function skippedHTML(d) {
  if (!d.skipped_frames.length) {
    return '<p class="hint" style="margin:0">全部候选好帧都被配对使用，没有需要解释的漏采帧。</p>';
  }
  return `<div class="skip-chips">${d.skipped_frames.map((s) => `
    <span class="skip-chip" title="该出口好帧未被任何抓包记录配对，可解释为接收端漏采">
      <span class="skip-tag">漏采?</span>#${s.ordinal} <b>${escapeHtml(s.fid)}</b>
      · ${s.length}B · 发完 ${escapeHtml(s.tx_end_text)}ms
    </span>`).join('')}</div>`;
}

function candidatesDetailsHTML(d) {
  const rows = d.candidates.map((c) => `
    <tr>
      <td class="num">${c.ordinal}</td>
      <td class="fid">${escapeHtml(c.fid)}</td>
      <td class="num">${c.length}</td>
      <td class="num">${escapeHtml(c.tx_end_text)}</td>
      <td>${c.paired
        ? '<span class="paired-mark">✓ 已配对</span>'
        : '<span class="unpaired-mark">— 未配对（漏采）</span>'}</td>
    </tr>`).join('');
  return `
  <details class="match-details">
    <summary>查看该模式全部 ${d.candidate_count} 个已送达好帧（出口发完顺序）</summary>
    <div class="table-wrap">
      <table class="match-pair-table frame-table">
        <thead><tr><th style="text-align:right">出口序号</th><th>帧号</th><th style="text-align:right">帧长(字节)</th><th style="text-align:right">发完时刻(ms)</th><th>配对情况</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
  </details>`;
}

function renderMatchReport(d) {
  const box = $('#match-result');
  if (!box) return;
  const stale = matchStaleChip(d);

  if (!d.feasible) {
    let prefixBlock = '';
    if (d.prefix_components && d.prefix_components.length) {
      prefixBlock = `
        <div class="match-section-title">前面 ${d.prefix_row_count} 行仍可共用时差的分量<span class="count-pill">区间 ${d.prefix_interval_count} · 单点 ${d.prefix_point_count}</span></div>
        ${offsetAxisSVG(d.prefix_components, null)}
        ${staticPrefixChipsHTML(d.prefix_components)}`;
    }
    box.innerHTML = `
      <div class="match-summary bad">
        <h4>✗ 无解：第 ${d.first_bad_row} 条记录无法与前面 ${d.prefix_row_count} 条一起配上 ${stale}</h4>
        <p>${escapeHtml(d.first_bad_reason)}</p>
        <p>左侧记录表中第 <b>${d.first_bad_row}</b> 行已标红。可核对该行收完时刻/帧长、适当放大容差，或改选另一种转发模式后重新运行。</p>
      </div>
      ${prefixBlock}
      <div class="match-section-title">本次候选与记录规模</div>
      <p class="hint" style="margin:0">记录 ${d.record_count} 条；所选模式「${escapeHtml(d.mode_label)}」送达好帧 ${d.candidate_count} 个；容差 ε = ${escapeHtml(d.tolerance_text)} ms。</p>
      ${candidatesDetailsHTML(d)}`;
    return;
  }

  box.innerHTML = `
    <div class="match-summary ok">
      <h4>✓ 存在可行时差 ${stale}
        <span class="count-pill">分开区间 ${d.interval_count}</span>
        <span class="count-pill">单点 ${d.point_count}</span>
      </h4>
      <p>全部 <b>${d.record_count}</b> 条记录均已按抓包顺序与同帧长出口好帧严格递增配对；本次配对使用 <b>${d.paired_frame_ordinals.length}</b> 个出口帧，未配对 <b>${d.skipped_count}</b> 个（可解释为漏采）。</p>
      <p>给出一个可行时差：<span class="big-delta">Δ = ${escapeHtml(d.chosen_delta_text)} ms</span>，对应逐条帧号见下方配对表。</p>
    </div>

    <div class="match-section-title">全部可行时差分量<span class="count-pill">共 ${d.component_count} 个 · 闭区间含端点</span></div>
    ${offsetAxisSVG(d.components, d.chosen_delta_ms)}
    ${offsetChipsHTML(d.components)}

    <div class="match-section-title">推荐时差 Δ = ${escapeHtml(d.chosen_delta_text)} ms 的逐条配对</div>
    ${pairingTableHTML(d)}

    <div class="match-section-title">未配对的出口好帧（漏采解释）<span class="count-pill">${d.skipped_count}</span></div>
    ${skippedHTML(d)}
    ${candidatesDetailsHTML(d)}`;
}

function wireMatchEvents() {
  renderMatchTable();
  renderMatchPlaceholder();

  $('#btn-match-run').addEventListener('click', () => runMatchAnalysis());
  $('#btn-match-add').addEventListener('click', () => {
    if (matchState.rows.length >= MATCH_MAX_ROWS) {
      setMatchStatus(`抓包记录最多 ${MATCH_MAX_ROWS} 条`);
      return;
    }
    matchState.rows.push({ id: ++matchState.uid, t: '', len: '1500', bad: false });
    renderMatchTable();
    const input = $(`#tbody-match tr:last-child input[data-field="t"]`);
    if (input) input.focus();
  });
  $('#btn-match-clear').addEventListener('click', () => {
    matchState.rows = [];
    matchState.lastReport = null;
    matchState.selectedComponentIndex = null;
    hideMatchError();
    setMatchStatus('');
    renderMatchTable();
    renderMatchPlaceholder();
  });
  $('#btn-match-demo').addEventListener('click', () => fillDemoCapture({ autoRun: true, delta: 25 }));
  $('#btn-match-preset-split').addEventListener('click', fillSplitPreset);
  $('#btn-match-preset-bad').addEventListener('click', fillBadPreset);

  $('#match-tol').addEventListener('input', (e) => { matchState.tol = e.target.value; });

  $$('input[name="match-mode"]').forEach((radio) => {
    radio.addEventListener('change', () => {
      matchState.mode = radio.value;
      renderDetail(radio.value); // 与上方明细 Tab 双向联动
      if (matchState.lastReport) renderMatchReport(matchState.lastReport);
    });
  });

  const tbody = $('#tbody-match');
  const syncRow = (e) => {
    const tr = e.target.closest('tr');
    if (!tr) return;
    const idx = Number(tr.dataset.row);
    const field = e.target.dataset.field;
    const row = matchState.rows[idx];
    if (!row || !field) return;
    row[field] = e.target.value;
    if (row.bad) {
      row.bad = false;
      tr.classList.remove('match-row-bad');
      const flag = tr.querySelector('.row-flag');
      if (flag) flag.remove();
    }
  };
  tbody.addEventListener('input', syncRow);
  tbody.addEventListener('change', syncRow);
  tbody.addEventListener('click', (e) => {
    const del = e.target.closest('[data-match-del]');
    if (!del) return;
    const idx = Number(del.dataset.matchDel);
    matchState.rows.splice(idx, 1);
    renderMatchTable();
  });

  // 点数轴/分量卡片 → 按该分量的精确代表时差重新取逐条配对
  $('#match-result').addEventListener('click', (e) => {
    const el = e.target.closest('[data-comp-index]');
    if (!el || !matchState.lastReport) return;
    const idx = Number(el.dataset.compIndex);
    const comp = matchState.lastReport.components.find((c) => c.index === idx);
    if (!comp) return;
    matchState.selectedComponentIndex = idx;
    runMatchAnalysis(undefined, idx);
  });
}

async function init() {
  wireEvents();
  renderTables();
  try {
    const resp = await fetch('/api/sample');
    if (resp.ok) {
      const sample = await resp.json();
      loadSample(sample);
    }
  } catch (_) {
    /* 离线/直开场景：保留空表，用户可手动添加 */
  }
  // 打开页面即按样例跑一遍，结果直接可见；并自动演示一次时差核对
  await runSimulation({ scroll: !initialRunDone, autoDemo: true });
  initialRunDone = true;
}

init();
