// HLP Data: Live Bergdorf Goodman Luxury Market Tracker
// Renders pure SVG time-series charts, sortable brand leaderboard, and recent price moves
// from api/luxury-tracker.json with zero external chart dependencies.

(function () {
  'use strict';

  const root = document.getElementById('luxury-tracker-app');
  if (!root) return;

  const DATA_URL = root.getAttribute('data-src') || 'api/luxury-tracker.json';

  function fmtInt(n) {
    return n === null || n === undefined ? '–' : Number(n).toLocaleString('en-US');
  }

  function fmtUsd(n) {
    if (n === null || n === undefined) return '–';
    const num = Number(n);
    return '$' + (num >= 100 ? Math.round(num).toLocaleString('en-US') : num.toFixed(2));
  }

  function fmtDelta(pp) {
    if (pp === null || pp === undefined) return '–';
    const sign = pp > 0 ? '+' : '';
    return sign + Number(pp).toFixed(1) + ' pp';
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) { node.setAttribute(k, String(attrs[k])); });
    }
    return node;
  }

  function niceDate(iso) {
    return new Date(iso + 'T00:00:00Z').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });
  }

  function segmentText(g) {
    const a = g.points[0].markdown_pct;
    const b = g.points[g.points.length - 1].markdown_pct;
    return niceDate(g.start) + ' to ' + niceDate(g.end) + ': ' + a.toFixed(1) + '% to ' + b.toFixed(1) + '% of the same '
      + fmtInt(g.products) + ' products on markdown.';
  }

  function fmtPct(n) {
    return n === null || n === undefined ? '–' : n.toFixed(1) + '%';
  }

  function populateSummary(s) {
    const map = {
      'latest-date': s.latest_date,
      'date-range': s.first_date + ' to ' + s.latest_date + ' (' + s.days_tracked + ((s.missing_dates || []).length ? ' daily files)' : ' consecutive days)'),
      'total-obs': (s.total_sku_observations / 1e6).toFixed(2) + 'M',
      'latest-products': fmtInt(s.latest_products),
      'latest-skus': fmtInt(s.latest_skus),
      'md-pct': s.latest_markdown_pct.toFixed(1) + '%',
      'md-sub': fmtDelta(s.markdown_delta_30d_pp) + ' in 30 days, same products · ' + fmtInt(s.latest_markdown_products) + ' products',
      'avg-disc': s.latest_avg_discount_pct.toFixed(1) + '%',
      'stockouts-7d': fmtInt(s.stockouts_7d),
      'stockouts-sub': 'vs ' + fmtInt(s.restocks_7d) + ' restocks · ' + fmtInt(s.price_cuts_7d) + ' price cuts',
      'sellout-7d': fmtPct(s.sellout_rate_7d_pct),
      'sellout-sub': s.sellout_rate_7d_pct === null ? 'Not comparable this week: coverage changed'
        : 'of ' + fmtInt(s.sellout_sizes_compared) + ' sizes in stock a week earlier',
      'brands-tracked': fmtInt(s.brands_tracked),
      'qty-filled': s.qty_filled_pct.toFixed(1) + '%',
      'in-stock': s.latest_in_stock_pct.toFixed(1) + '%',
      'new-7d': fmtInt(s.new_products_7d),
      'days-tracked': String(s.days_tracked),
    };
    Object.keys(map).forEach(function (key) {
      document.querySelectorAll('[data-lt="' + key + '"]').forEach(function (n) {
        n.textContent = map[key];
      });
    });
  }

  // ------------------------------------------------------------------
  // 1. Pure SVG Time-Series Chart (same-product view comes ready-made in the HTML; the others are drawn here)
  // ------------------------------------------------------------------
  function initTrendChart(data) {
    const host = document.getElementById('trend-svg-wrap');
    const readout = document.getElementById('trend-readout');
    const caption = document.getElementById('trend-caption');
    const tabs = Array.from(document.querySelectorAll('[data-trend-mode]'));
    if (!host || !data.daily_series || !data.daily_series.length) return;

    const series = data.daily_series;
    const sameView = Array.from(host.childNodes);
    const sameCaption = caption.textContent;
    let mode = 'same';

    function draw() {
      if (mode === 'same') {
        host.replaceChildren.apply(host, sameView);
        caption.textContent = sameCaption;
        readout.textContent = data.same_product_markdown.map(segmentText).join(' ');
        return;
      }
      const W = 960;
      const H = 310;
      const padL = 54;
      const padR = 20;
      const padT = 24;
      const padB = 38;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;

      const svg = svgEl('svg', {
        class: 'lt-svg',
        viewBox: '0 0 ' + W + ' ' + H,
        role: 'img',
        'aria-label': mode === 'markdown'
          ? 'Daily markdown share percentage over ' + series.length + ' days'
          : mode === 'cuts'
            ? 'Daily product price cuts over ' + series.length + ' days'
            : 'Daily SKU stockouts and restocks over ' + series.length + ' days',
      });

      const n = series.length;
      const xOf = function (i) { return padL + (n === 1 ? plotW / 2 : (i / (n - 1)) * plotW); };

      // Helper for horizontal grid + y labels
      function drawYGrid(minV, maxV, fmtFn, ticks) {
        for (let t = 0; t <= ticks; t++) {
          const val = minV + (maxV - minV) * (t / ticks);
          const y = padT + plotH - (t / ticks) * plotH;
          svg.appendChild(svgEl('line', { x1: padL, y1: y.toFixed(1), x2: W - padR, y2: y.toFixed(1), class: 'lt-grid' }));
          const lbl = svgEl('text', { x: padL - 10, y: (y + 4).toFixed(1), class: 'lt-axis', 'text-anchor': 'end' });
          lbl.textContent = fmtFn(val);
          svg.appendChild(lbl);
        }
      }

      // X-axis date ticks (~6 evenly spaced + last date)
      const step = Math.max(1, Math.floor((n - 1) / 5));
      for (let i = 0; i < n; i += step) {
        if (n - 1 - i < step * 0.75) continue;
        const lbl = svgEl('text', { x: xOf(i).toFixed(1), y: H - 10, class: 'lt-axis', 'text-anchor': 'middle' });
        lbl.textContent = series[i].date.slice(5);
        svg.appendChild(lbl);
      }
      const lastLbl = svgEl('text', { x: xOf(n - 1).toFixed(1), y: H - 10, class: 'lt-axis', 'text-anchor': 'end' });
      lastLbl.textContent = series[n - 1].date.slice(5);
      svg.appendChild(lastLbl);

      // Peak price-cut day for annotation
      let peakIdx = -1;
      let peakCuts = 0;
      series.forEach(function (d, i) {
        if (d.price_cuts && d.price_cuts > peakCuts) { peakCuts = d.price_cuts; peakIdx = i; }
      });

      if (mode === 'markdown') {
        const vals = series.map(function (d) { return d.markdown_pct; });
        const minV = Math.max(0, Math.floor(Math.min.apply(null, vals) - 2));
        const maxV = Math.ceil(Math.max.apply(null, vals) + 2);
        const yOf = function (v) { return padT + plotH - ((v - minV) / (maxV - minV || 1)) * plotH; };

        drawYGrid(minV, maxV, function (v) { return v.toFixed(0) + '%'; }, 4);

        // Area under curve
        const pts = series.map(function (d, i) { return xOf(i).toFixed(1) + ',' + yOf(d.markdown_pct).toFixed(1); });
        const areaD = 'M ' + xOf(0).toFixed(1) + ',' + (padT + plotH) + ' L ' + pts.join(' L ') + ' L ' + xOf(n - 1).toFixed(1) + ',' + (padT + plotH) + ' Z';
        svg.appendChild(svgEl('path', { d: areaD, class: 'lt-area' }));
        svg.appendChild(svgEl('path', { d: 'M ' + pts.join(' L '), class: 'lt-line' }));

        // Peak wave vertical marker
        if (peakIdx > 0) {
          const px = xOf(peakIdx);
          svg.appendChild(svgEl('line', { x1: px.toFixed(1), y1: padT, x2: px.toFixed(1), y2: padT + plotH, class: 'lt-marker' }));
          const tag = svgEl('text', { x: Math.min(px + 6, W - 180).toFixed(1), y: padT + 14, class: 'lt-marker-label' });
          tag.textContent = series[peakIdx].date.slice(5) + ' wave (' + fmtInt(peakCuts) + ' cuts)';
          svg.appendChild(tag);
        }

        // The day the crawl's product list widened: the share moves because the base did
        (data.summary.coverage_changes || []).filter(function (c) {
          return c.products_after > c.products_before * 1.5;
        }).slice(-1).forEach(function (c) {
          const i = series.findIndex(function (d) { return d.date === c.date; });
          if (i < 1) return;
          const cx = xOf(i).toFixed(1);
          svg.appendChild(svgEl('line', { x1: cx, y1: padT, x2: cx, y2: padT + plotH, class: 'lt-marker' }));
          const note = svgEl('text', { x: (xOf(i) - 6).toFixed(1), y: padT + plotH - 10, class: 'lt-marker-label', 'text-anchor': 'end' });
          note.textContent = c.date.slice(5) + ' wider coverage (' + fmtInt(c.products_after) + ' products)';
          svg.appendChild(note);
        });

        // Interactive hover points
        series.forEach(function (d, i) {
          const c = svgEl('circle', { cx: xOf(i).toFixed(1), cy: yOf(d.markdown_pct).toFixed(1), r: i === n - 1 ? 4.5 : 3, class: i === n - 1 ? 'lt-dot is-last' : 'lt-dot' });
          c.addEventListener('mouseenter', function () {
            readout.textContent = d.date + ' · ' + d.markdown_pct.toFixed(2) + '% on markdown (' + fmtInt(d.markdown_products) + ' / ' + fmtInt(d.products) + ' products) · avg cut ' + d.avg_discount_pct.toFixed(1) + '%';
          });
          svg.appendChild(c);
        });

        const last = series[n - 1];
        readout.textContent = 'Latest (' + last.date + '): ' + last.markdown_pct.toFixed(2) + '% of ' + fmtInt(last.products) + ' products on markdown · hover any point to inspect a day';
        caption.textContent = 'Share of active Bergdorf Goodman products with selling price below original price. The ' + (peakIdx > 0 ? series[peakIdx].date : 'late-November') + ' wave triggered ' + fmtInt(peakCuts) + ' single-day price cuts.';
      } else if (mode === 'cuts') {
        const vals = series.map(function (d) { return d.price_cuts || 0; });
        const maxV = Math.max(10, Math.ceil(Math.max.apply(null, vals) / 500) * 500);
        const yOf = function (v) { return padT + plotH - (v / maxV) * plotH; };
        drawYGrid(0, maxV, function (v) { return fmtInt(Math.round(v)); }, 4);

        const barW = Math.max(4, (plotW / n) * 0.68);
        series.forEach(function (d, i) {
          const v = d.price_cuts || 0;
          const h = Math.max(v > 0 ? 2 : 0, (v / maxV) * plotH);
          const rect = svgEl('rect', {
            x: (xOf(i) - barW / 2).toFixed(1),
            y: (padT + plotH - h).toFixed(1),
            width: barW.toFixed(1),
            height: h.toFixed(1),
            rx: 1.5,
            class: i === peakIdx ? 'lt-bar is-peak' : 'lt-bar',
          });
          rect.addEventListener('mouseenter', function () {
            readout.textContent = d.date + ' · ' + fmtInt(d.price_cuts) + ' price cuts · ' + fmtInt(d.price_hikes) + ' price increases/resets · ' + fmtInt(d.new_products) + ' new products';
          });
          svg.appendChild(rect);
        });
        readout.textContent = 'Peak wave: ' + fmtInt(peakCuts) + ' price cuts on ' + (peakIdx > 0 ? series[peakIdx].date : '–') + ' · ' + fmtInt(data.summary.price_cuts_7d) + ' cuts in the last 7 days';
        caption.textContent = 'Products whose selling price dropped by at least 2% compared with the prior daily snapshot. First day has no prior baseline.';
      } else {
        const vals = series.map(function (d) { return Math.max(d.stockouts || 0, d.restocks || 0); });
        const maxV = Math.max(100, Math.ceil(Math.max.apply(null, vals) / 100) * 100);
        const yOf = function (v) { return padT + plotH - (v / maxV) * plotH; };
        drawYGrid(0, maxV, function (v) { return fmtInt(Math.round(v)); }, 4);

        const ptsOut = [];
        const ptsIn = [];
        series.forEach(function (d, i) {
          if (d.stockouts === null) return;
          ptsOut.push(xOf(i).toFixed(1) + ',' + yOf(d.stockouts).toFixed(1));
          ptsIn.push(xOf(i).toFixed(1) + ',' + yOf(d.restocks).toFixed(1));
        });
        svg.appendChild(svgEl('path', { d: 'M ' + ptsIn.join(' L '), class: 'lt-line lt-line-teal' }));
        svg.appendChild(svgEl('path', { d: 'M ' + ptsOut.join(' L '), class: 'lt-line' }));

        series.forEach(function (d, i) {
          if (d.stockouts === null) return;
          const c = svgEl('circle', { cx: xOf(i).toFixed(1), cy: yOf(d.stockouts).toFixed(1), r: 3, class: 'lt-dot' });
          c.addEventListener('mouseenter', function () {
            readout.textContent = d.date + ' · ' + fmtInt(d.stockouts) + ' size-SKUs sold out (1->0) · ' + fmtInt(d.restocks) + ' restocked (0->1) · in-stock rate ' + d.in_stock_pct.toFixed(1) + '%';
          });
          svg.appendChild(c);
        });
        readout.textContent = 'Last 7 days: ' + fmtInt(data.summary.stockouts_7d) + ' size-SKU stockouts (blue) vs ' + fmtInt(data.summary.restocks_7d) + ' restocks (teal)';
        caption.textContent = 'Daily count of size-level SKUs transitioning from in-stock to out-of-stock (blue) versus returning to stock (teal).';
      }

      host.replaceChildren(svg);
    }

    tabs.forEach(function (btn) {
      btn.addEventListener('click', function () {
        mode = btn.getAttribute('data-trend-mode');
        tabs.forEach(function (b) { b.setAttribute('aria-pressed', b === btn ? 'true' : 'false'); });
        draw();
      });
    });

    draw();
  }

  // ------------------------------------------------------------------
  // 2. Department Bars
  // ------------------------------------------------------------------
  function renderDepartments(depts) {
    const tbody = document.getElementById('dept-tbody');
    if (!tbody || !depts) return;
    tbody.replaceChildren();
    depts.forEach(function (d) {
      const tr = el('tr');
      tr.appendChild(el('td', 'lt-strong', d.department));
      tr.appendChild(el('td', 'num', fmtInt(d.products)));

      const mdTd = el('td');
      const wrap = el('span', 'fill');
      wrap.appendChild(el('span', 'fill-value', d.markdown_pct.toFixed(1) + '%'));
      const bar = el('span', 'fill-bar');
      const fill = el('span');
      fill.style.setProperty('--pct', Math.min(100, d.markdown_pct) + '%');
      bar.appendChild(fill);
      wrap.appendChild(bar);
      mdTd.appendChild(wrap);
      tr.appendChild(mdTd);

      const deltaCls = d.markdown_delta_30d_pp > 0 ? 'num lt-up' : (d.markdown_delta_30d_pp < 0 ? 'num lt-down' : 'num muted');
      tr.appendChild(el('td', deltaCls, fmtDelta(d.markdown_delta_30d_pp)));
      tr.appendChild(el('td', 'num', d.avg_discount_pct > 0 ? d.avg_discount_pct.toFixed(1) + '%' : '–'));
      tr.appendChild(el('td', 'num', fmtUsd(d.median_price_usd)));
      tr.appendChild(el('td', 'num', d.in_stock_pct.toFixed(1) + '%'));
      tbody.appendChild(tr);
    });
  }

  // ------------------------------------------------------------------
  // 3. Sortable + Searchable Top 25 Luxury Houses Table
  // ------------------------------------------------------------------
  function initBrandsTable(brands) {
    const tbody = document.getElementById('brands-tbody');
    const sortSel = document.getElementById('brand-sort');
    const searchInput = document.getElementById('brand-search');
    const status = document.getElementById('brand-status');
    if (!tbody || !brands) return;

    function render() {
      const key = sortSel ? sortSel.value : 'markdown_pct';
      const q = searchInput ? searchInput.value.trim().toLowerCase() : '';
      const filtered = brands.filter(function (b) {
        return !q || b.brand.toLowerCase().indexOf(q) !== -1;
      });
      filtered.sort(function (a, b) {
        const av = a[key] === null || a[key] === undefined ? -9999 : a[key];
        const bv = b[key] === null || b[key] === undefined ? -9999 : b[key];
        return bv - av || b.products - a.products;
      });

      tbody.replaceChildren();
      filtered.forEach(function (b) {
        const tr = el('tr');
        tr.appendChild(el('td', 'lt-strong', b.brand));
        tr.appendChild(el('td', 'num', fmtInt(b.products)));

        const mdTd = el('td');
        const wrap = el('span', 'fill');
        wrap.appendChild(el('span', 'fill-value', b.markdown_pct.toFixed(1) + '%'));
        const bar = el('span', 'fill-bar');
        const fill = el('span');
        fill.style.setProperty('--pct', Math.min(100, b.markdown_pct) + '%');
        bar.appendChild(fill);
        wrap.appendChild(bar);
        mdTd.appendChild(wrap);
        tr.appendChild(mdTd);

        const dCls = b.markdown_delta_30d_pp > 5 ? 'num lt-up' : (b.markdown_delta_30d_pp < 0 ? 'num lt-down' : 'num');
        tr.appendChild(el('td', dCls, fmtDelta(b.markdown_delta_30d_pp)));
        tr.appendChild(el('td', 'num', b.avg_discount_pct > 0 ? b.avg_discount_pct.toFixed(1) + '%' : '–'));
        tr.appendChild(el('td', 'num', fmtPct(b.sellout_rate_7d_pct)));
        tr.appendChild(el('td', 'num', fmtInt(b.new_products_30d)));
        tr.appendChild(el('td', 'num', fmtUsd(b.median_price_usd)));
        tbody.appendChild(tr);
      });

      if (status) {
        status.textContent = filtered.length === brands.length
          ? 'Showing top ' + brands.length + ' houses (80+ active products)'
          : 'Showing ' + filtered.length + ' of ' + brands.length + ' houses';
      }
    }

    if (sortSel) sortSel.addEventListener('change', render);
    if (searchInput) searchInput.addEventListener('input', render);
    render();
  }

  // ------------------------------------------------------------------
  // 4. Recent Verified Price Moves (Cuts vs Increases/Resets)
  // ------------------------------------------------------------------
  function initMovesTable(data) {
    const tbody = document.getElementById('moves-tbody');
    const btns = Array.from(document.querySelectorAll('[data-moves-tab]'));
    if (!tbody) return;
    let active = 'cuts';

    function render() {
      const rows = active === 'cuts' ? (data.recent_price_cuts || []) : (data.recent_price_hikes || []);
      tbody.replaceChildren();
      rows.forEach(function (r) {
        const tr = el('tr');
        tr.appendChild(el('td', 'num muted', r.date));
        tr.appendChild(el('td', 'lt-strong', r.brand));
        const titleTd = el('td', 'clip', r.title);
        titleTd.title = r.title;
        tr.appendChild(titleTd);
        tr.appendChild(el('td', 'muted', r.category));
        tr.appendChild(el('td', 'num muted', fmtUsd(r.old_price)));
        tr.appendChild(el('td', 'num', fmtUsd(r.new_price)));
        const ch = (r.change_pct > 0 ? '+' : '') + r.change_pct.toFixed(1) + '%';
        tr.appendChild(el('td', r.change_pct < 0 ? 'num lt-down' : 'num lt-up', ch));
        tbody.appendChild(tr);
      });
    }

    btns.forEach(function (b) {
      b.addEventListener('click', function () {
        active = b.getAttribute('data-moves-tab');
        btns.forEach(function (x) { x.setAttribute('aria-pressed', x === b ? 'true' : 'false'); });
        render();
      });
    });

    render();
  }

  fetch(DATA_URL, { cache: 'no-cache' })
    .then(function (res) {
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    })
    .then(function (data) {
      populateSummary(data.summary);
      initTrendChart(data);
      renderDepartments(data.departments);
      initBrandsTable(data.brands);
      initMovesTable(data);
    })
    .catch(function () {
      const readout = document.getElementById('trend-readout');
      if (readout) readout.textContent = 'Could not load live JSON here. Download api/luxury-tracker.json directly.';
    });
})();
