/* Owner-first Weight presentation. Analytics/canonical semantics unchanged; UI only translates. */
(function () {
  const STATE_LABELS = {
    present: "Данные доступны",
    partial: "Данные доступны частично",
    confirmed_empty: "За период записей нет",
    unknown: "Состояние данных не определено",
    unavailable: "Источник данных недоступен",
    insufficient: "Недостаточно данных",
    not_requested: "Не запрашивалось",
    loading: "Загрузка данных",
    error: "Не удалось выполнить запрос",
    no_change: "Изменений не обнаружено"
  };

  const REASON_TEXT = {
    no_data: "Нет подтверждённых измерений.",
    no_data_in_window: "В выбранном окне нет подтверждённых измерений.",
    insufficient_observations: "Недостаточно измерений для надёжного показателя.",
    insufficient_span: "Недостаточно охвата по времени для надёжного показателя.",
    insufficient_evidence: "Принятых данных недостаточно для этого показателя.",
    not_enough_points: "Недостаточно измерений для надёжного показателя.",
    no_canonical_run: "Нет принятого расчёта.",
    database_unavailable: "Локальное хранилище не готово.",
    missing_session: "Нет подходящей сессии измерений.",
    missing_weight: "Нет веса для сравнения.",
    missing_composition_evidence: "Нет подходящих данных состава тела.",
    cross_session: "Измерения из разных сессий нельзя объединять.",
    conflicting_observed_date: "Даты измерений не совпадают.",
    incompatible_algorithm_group: "Другой алгоритм; сравнение через границу недоступно.",
    insufficient_gap: "Интервал между измерениями меньше 28 дней.",
    weight_diff_exceeds_threshold: "Вес отличается более чем на 1%.",
    source_muscle_not_lean: "Мышцы источника — не сухая масса."
  };

  const dataNode = document.getElementById("dashboard-data");
  if (dataNode) {
    const payload = JSON.parse(dataNode.textContent);
    renderDashboard(payload);
  }
  bindReview();

  function renderDashboard(payload) {
    const series = payload.series || {};
    const summary = payload.summary || {};
    bindWeightWindows(series);
    renderWeightAge(payload.current || series.current || {});
    renderTrendStatus(series);
    renderRate(summary.rate || {});
    renderCoverage(summary.coverage);
    renderSimilar(summary.similar_weight || {});
    const history = weightHistory(series);
    renderWeightHistory(history);
    renderCompositionGroups(series.composition_by_group || {}, history);
  }

  function renderWeightAge(current) {
    const node = document.getElementById('weight-age');
    if (!node || !current.available) return;
    // Source-local calendar date, compared with today's Moscow calendar date.
    const today = Math.floor((Date.now() + 3 * 3600000) / 86400000);
    const observed = Date.parse(current.observed_date) / 86400000;
    const days = today - observed;
    if (!Number.isInteger(days) || days < 0) return;
    node.textContent = days === 0 ? 'Сегодня' : days + ' ' +
      window.healthcheckOwnerFormat.plural(days, 'день', 'дня', 'дней') + ' назад';
  }

  function bindWeightWindows(series) {
    const buttons = Array.from(document.querySelectorAll('[data-weight-window]'));
    // The window ends at the latest loaded date, including historical/filtered pages.
    // Filter existing values only: never recompute a trend on the truncated series.
    const dates = (series.raw_points || []).concat(series.trend_points || [])
      .map(point => point.observed_date).sort();
    const end = dates[dates.length - 1];
    function draw(value) {
      const start = value === 'all' || !end ? null :
        new Date(Date.parse(end) - (Number(value) - 1) * 86400000).toISOString().slice(0, 10);
      const keep = point => !start || point.observed_date >= start;
      const filtered = Object.assign({}, series, {
        raw_points: (series.raw_points || []).filter(keep),
        trend_points: (series.trend_points || []).filter(keep)
      });
      buttons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.weightWindow === value)));
      const period = document.getElementById('weight-chart-period');
      if (period) period.textContent = end ? readableDate(start || dates[0]) + ' — ' + readableDate(end) : 'Нет дат измерений';
      drawWeightChart(filtered);
    }
    buttons.forEach(button => button.addEventListener('click', () => draw(button.dataset.weightWindow)));
    draw('all');
  }

  function fmt(value, digits) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) {
      return "недоступно";
    }
    return window.healthcheckOwnerFormat.number(Number(value), digits);
  }

  function ownerState(available, reason) {
    if (available === true) return "present";
    const token = String(reason || "unknown");
    if (["insufficient_observations", "insufficient_span", "insufficient_evidence", "not_enough_points", "insufficient_gap"].includes(token)) {
      return "insufficient";
    }
    if (["unknown", "", "none", "None"].includes(token)) return "unknown";
    return "unavailable";
  }

  function reasonText(reason) {
    const token = String(reason || "");
    if (REASON_TEXT[token]) return REASON_TEXT[token];
    if (token.startsWith("missing_")) return "Нет подходящих данных.";
    if (token.startsWith("invalid_")) return "Данные непригодны для этого показателя.";
    return "Подробности доступны в технических данных.";
  }

  function chip(state) {
    const key = STATE_LABELS[state] ? state : "unknown";
    return '<span class="status-chip owner-state ' + key + '" data-owner-state="' + key + '">' + STATE_LABELS[key] + "</span>";
  }

  function renderTrendStatus(series) {
    const node = document.getElementById("trend-status");
    if (!node) return;
    if (series.trend_available) {
      node.textContent =
        "Тренд доступен · " +
        (series.input_count || 0) +
        " подтверждённых наблюдений";
    } else {
      const state = ownerState(false, series.trend_reason);
      node.innerHTML =
        chip(state) +
        " <span>" + reasonText(series.trend_reason) + " Это не означает ноль.</span>";
    }
  }

  function renderRate(rate) {
    const node = document.getElementById("rate-panel");
    if (!node) return;
    if (!rate.available) {
      node.innerHTML =
        "<p>" + chip(ownerState(false, rate.reason)) + "</p><p class=\"muted\">" +
        reasonText(rate.reason) +
        " Отсутствующий темп не показан как 0.</p>";
      return;
    }
    let change = window.healthcheckOwnerFormat.number(rate.slope_kg_per_week, 1, true);
    if (!change.includes(',')) change += ',0';
    node.innerHTML =
      '<p class="weight-rate-value">' + change +
      ' <span>кг в неделю</span></p>' +
      '<p class="muted">Расчёт Health-Check · ' +
      rate.observation_count +
      " " + window.healthcheckOwnerFormat.plural(rate.observation_count, "измерение", "измерения", "измерений") + " · " +
      window.healthcheckOwnerDate(rate.window_start_date) +
      " — " +
      window.healthcheckOwnerDate(rate.window_end_date) +
      "</p>";
  }

  function renderCoverage(coverage) {
    const node = document.getElementById("coverage-panel");
    if (!node) return;
    if (!coverage) {
      node.innerHTML =
        "<p>" + chip("unavailable") + "</p><p class=\"muted\">" +
        reasonText("no_data") +
        " Это не означает ноль.</p>";
      return;
    }
    const counts = coverage.status_counts || {};
    const missing = function (value) {
      return value === null || value === undefined ? "недоступно" : value;
    };
    node.innerHTML =
      "<ul>" +
      "<li>Даты наблюдений: " +
      (coverage.observed_dates ? coverage.observed_dates.length : 0) +
      "</li>" +
      "<li>Закрытые интервалы: " +
      missing(coverage.covered_bin_count) +
      " / " +
      missing(coverage.expected_bin_count) +
      "</li>" +
      "<li>Свежесть (дней): " +
      missing(coverage.freshness_days) +
      "</li>" +
      "<li>Самый длинный пропуск (дней): " +
      missing(coverage.longest_gap_days) +
      "</li>" +
      "<li>Состояния — доступно " +
      (counts.present || 0) +
      ", неизвестно " +
      (counts.unknown || 0) +
      ", недоступно " +
      (counts.unavailable || 0) +
      ", сбой " +
      (counts.failed || 0) +
      ", пусто " +
      (counts.confirmed_empty || 0) +
      "</li>" +
      "</ul>";
  }

  function renderSimilar(item) {
    const node = document.getElementById("similar-panel");
    if (!node) return;
    if (!item.available) {
      node.innerHTML =
        "<p>" + chip(ownerState(false, item.reason)) + "</p><p class=\"muted\">" +
        reasonText(item.reason) +
        "</p>";
      return;
    }
    node.innerHTML =
      "<p>" +
      escapeHtml(readableDate(item.earlier_date)) +
      " → " +
      escapeHtml(readableDate(item.later_date)) +
      " (" +
      item.days_apart +
      " дней)</p>" +
      "<p>Вес " +
      fmt(item.earlier_weight_kg, 2) +
      " → " +
      fmt(item.later_weight_kg, 2) +
      " кг</p>" +
      "<p>Жир " +
      fmt(item.earlier_body_fat_pct, 1) +
      " → " +
      fmt(item.later_body_fat_pct, 1) +
      " % · весы</p>" +
      "<p class=\"muted\">Один метод расчёта. Не утверждение о реальном росте мышц или потере жира.</p>";
  }

  function compositionIndex(groups) {
    const index = new Map();
    Object.entries(groups).forEach(function ([group, points], methodIndex) {
      points.forEach(function (point) {
        if (!point.weight_measurement_id) return;
        const entries = index.get(point.weight_measurement_id) || [];
        entries.push({ point, group, methodIndex });
        index.set(point.weight_measurement_id, entries);
      });
    });
    return index;
  }

  function methodLabel(point, provenance, index) {
    const methods = {
      xiaomi_home_s400_unknown_version: 'Xiaomi Home · S400 (версия метода неизвестна)',
      xiaomi_s400_unknown_app_algorithm: 'Xiaomi · S400 (приложение и метод неизвестны)',
      openscale_brozek: 'openScale · Brozek',
      openscale_s400_composition_unknown: 'openScale · S400 (алгоритм состава неизвестен)',
      openscale_s400_weight: 'openScale · S400 · вес',
      xiaomi_s400_weight: 'Xiaomi · S400 · вес'
    };
    const code = point ? point.algorithm_code : provenance && provenance.algorithm_code;
    const source = provenance ? [provenance.provider_display_name, provenance.device_display_name].filter(Boolean).join(' · ') : '';
    return (methods[code] || source || (point ? 'Оценка состава тела' : 'Подтверждённый вес')) +
      (point ? ' · метод ' + (index + 1) : '');
  }

  function weightHistory(series) {
    const groups = series.composition_by_group || {};
    const index = compositionIndex(groups);
    const seen = new Set();
    const rows = [];
    (series.raw_points || []).forEach(function (weight) {
      seen.add(weight.evidence_id);
      const matches = index.get(weight.evidence_id) || [];
      (matches.length ? matches : [null]).forEach(function (entry) {
        rows.push({ date: weight.observed_date, weight: weight.value_kg, raw: weight,
          composition: entry && entry.point,
          method: methodLabel(entry && entry.point, weight.provenance, entry && entry.methodIndex) });
      });
    });
    // Composition without a weight identity remains a distinct accepted session;
    // never attach it to a date/nearby/equal-weight observation.
    Object.entries(groups).forEach(function ([group, points], methodIndex) {
      points.forEach(function (point) {
        if (point.weight_measurement_id && seen.has(point.weight_measurement_id)) return;
        rows.push({ date: point.observed_date, weight: point.weight_kg, raw: null,
          composition: point, method: methodLabel(point, null, methodIndex) });
      });
    });
    return rows.sort(function (a, b) { return a.date.localeCompare(b.date); });
  }

  function renderWeightHistory(rows) {
    function displayNumber(value, digits) {
      if (value === null || value === undefined) return '—';
      if (typeof value !== 'number' || !Number.isFinite(value)) return String(value);
      if (value === 0) return '0'; // Normalize negative zero only in this display.
      const rounded = value.toFixed(digits);
      const trimFraction = function (text) { return text.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, ''); };
      // A small nonzero observation must not look like an explicit source zero.
      if (Number(rounded) === 0 || Math.abs(value) >= 1e21) {
        const parts = value.toExponential(digits).split('e');
        return trimFraction(parts[0]).replace('.', ',').replace('-', '−') + 'e' + parts[1];
      }
      return window.healthcheckOwnerFormat.number(value, digits);
    }
    const node = document.getElementById('weight-history');
    if (!node) return;
    node.innerHTML = '';
    if (!rows.length) {
      node.innerHTML = '<p class="muted">Нет подтверждённых измерений. Это не означает ноль.</p>';
      return;
    }
    const scroller = document.createElement('div');
    scroller.className = 'table-scroll weight-history-table';
    scroller.tabIndex = 0;
    scroller.setAttribute('role', 'region');
    scroller.setAttribute('aria-label', 'История веса и состава тела, прокрутка таблицы');
    const table = document.createElement('table');
    const caption = document.createElement('caption');
    caption.textContent = rows.length + ' ' + window.healthcheckOwnerFormat.plural(rows.length, 'измерение', 'измерения', 'измерений') +
      ' · ' + readableDate(rows[0].date) + ' — ' + readableDate(rows[rows.length - 1].date);
    table.appendChild(caption);
    const head = document.createElement('thead');
    const headings = document.createElement('tr');
    ['Дата', 'Вес, кг', 'Жир, %', 'Жир, кг', 'Без жира, кг',
      'Мышцы, кг', 'Источник/метод'].forEach(function (label) {
      const cell = document.createElement('th');
      cell.scope = 'col';
      cell.textContent = label;
      headings.appendChild(cell);
    });
    head.appendChild(headings);
    table.appendChild(head);
    const body = document.createElement('tbody');
    rows.slice().reverse().forEach(function (row, index) {
      const tr = document.createElement('tr');
      tr.hidden = index >= 5;
      const point = row.composition || {};
      [window.healthcheckOwnerShortDate(row.date), displayNumber(row.weight, 2), displayNumber(point.body_fat_pct, 1),
        displayNumber(point.estimated_fat_mass_kg, 2), displayNumber(point.estimated_lean_mass_kg, 2),
        displayNumber(point.source_muscle_mass_kg, 1)].forEach(function (value) {
        const cell = document.createElement('td');
        cell.textContent = value;
        tr.appendChild(cell);
      });
      const source = document.createElement('td');
      const disclosure = document.createElement('details');
      const title = document.createElement('summary');
      title.textContent = row.method;
      disclosure.appendChild(title);
      const eligibility = document.createElement('p');
      eligibility.textContent = row.raw && row.raw.canonical_selected === false ?
        'Подтверждено источником; не выбрано для канонического тренда.' : 'Принято в текущем расчёте.';
      disclosure.appendChild(eligibility);
      const evidence = document.createElement('pre');
      // Preserve exact payload values, source-local dates, IDs and algorithm notes.
      evidence.textContent = JSON.stringify({ weight: row.raw, composition: row.composition }, null, 2);
      disclosure.appendChild(evidence);
      source.appendChild(disclosure);
      tr.appendChild(source);
      body.appendChild(tr);
    });
    table.appendChild(body);
    scroller.appendChild(table);
    node.appendChild(scroller);
    if (rows.length > 5) {
      const button = document.createElement('button');
      button.type = 'button';
      button.setAttribute('aria-expanded', 'false');
      button.setAttribute('aria-controls', 'weight-history-rows');
      body.id = 'weight-history-rows';
      const label = 'Показать все · ' + rows.length;
      button.textContent = label;
      button.addEventListener('click', function () {
        const expanded = button.getAttribute('aria-expanded') !== 'true';
        Array.from(body.rows).forEach((row, index) => { row.hidden = !expanded && index >= 5; });
        button.setAttribute('aria-expanded', String(expanded));
        button.textContent = expanded ? 'Показать первые 5' : label;
      });
      node.appendChild(button);
    }
  }

  function renderCompositionGroups(groups, history) {
    const node = document.getElementById("composition-groups");
    if (!node) return;
    const names = Object.keys(groups);
    if (!names.length) {
      node.innerHTML = "<p>" + chip("unavailable") + '</p><p class="muted">Нет подтверждённого ряда состава тела. Это не означает ноль.</p>';
      return;
    }
    node.innerHTML = "";
    const wrap = document.createElement('div');
    wrap.className = 'weight-composition-history';
    const legend = document.createElement('ul');
    legend.className = 'weight-method-legend';
    const methodNames = names.map(function (group, index) {
      return methodLabel(groups[group][0], null, index);
    });
    names.forEach(function (group, index) {
      const dates = groups[group].map(function (item) { return item.observed_date; }).sort();
      const item = document.createElement('li');
      item.style.setProperty('--method-color', 'var(--series-' + (index % 4 + 1) + ')');
      item.innerHTML = '<span class="swatch weight-method-swatch"></span>';
      item.appendChild(document.createTextNode(methodNames[index] + ' · ' +
        (dates.length ? readableDate(dates[0]) + ' — ' + readableDate(dates[dates.length - 1]) : 'Нет измерений')));
      legend.appendChild(item);
    });
    wrap.appendChild(legend);
    const label = document.createElement('label');
    label.textContent = 'Показатель ';
    const select = document.createElement('select');
    const metrics = [
      ['body_fat_pct', 'Жир, %', '%'],
      ['estimated_fat_mass_kg', 'Жир, кг', ' кг'],
      ['estimated_lean_mass_kg', 'Без жира, кг', ' кг'],
      ['source_muscle_mass_kg', 'Мышцы, кг', ' кг']
    ];
    metrics.forEach(function (metric) {
      const option = document.createElement('option');
      option.value = metric[0];
      option.textContent = metric[1];
      select.appendChild(option);
    });
    label.appendChild(select);
    wrap.appendChild(label);
    const chart = document.createElement("div");
    chart.className = "chart";
    wrap.appendChild(chart);
    const detail = document.createElement('div');
    detail.id = 'composition-detail';
    detail.setAttribute('role', 'status');
    detail.setAttribute('aria-live', 'polite');
    detail.setAttribute('aria-atomic', 'true');
    wrap.appendChild(detail);
    node.appendChild(wrap);
    function redraw() {
      const metric = metrics[select.selectedIndex];
      drawCompositionChart(chart, groups, metric, detail, history, methodNames);
    }
    select.addEventListener('change', redraw);
    redraw();
  }

  function drawWeightChart(series) {
    const host = document.getElementById("weight-chart");
    if (!host) return;
    const raw = series.raw_points || [];
    const trend = series.trend_points || [];
    if (!raw.length && !trend.length) {
      host.innerHTML = "<p>" + chip("unavailable") + '</p><p class="muted">Нет подтверждённых измерений веса. Это не означает ноль.</p>';
      return;
    }
    const composition = compositionIndex(series.composition_by_group || {});
    const points = raw.map(function (item) {
      // Exact evidence identity only: a date or equal weight cannot prove a session.
      const matches = (composition.get(item.evidence_id) || []).map(function (entry) { return entry.point; });
      return { date: item.observed_date, value: item.value_kg, id: item.evidence_id, kind: "raw", provenance: item.provenance, composition: matches };
    });
    const trendPoints = trend.map(function (item) {
      return { date: item.observed_date, value: item.trend_kg, kind: "trend" };
    });
    const allValues = points.concat(trendPoints).map(function (item) { return item.value; });
    host.innerHTML = "";
    host.appendChild(
      svgSeries(points, trendPoints, null, allValues, function (point) {
        showObservation(point);
      }, null, null, host)
    );
    if (points.length) showObservation(points[points.length - 1]);
  }

  function drawCompositionChart(host, groups, metric, detailNode, history, methodNames) {
    host.innerHTML = '';
    detailNode.innerHTML = '';
    const fat = Object.entries(groups).flatMap(function ([group, points], index) { return points
      .filter(function (item) { return item[metric[0]] !== null && item[metric[0]] !== undefined; })
      .map(function (item) {
        return { date: item.observed_date, value: item[metric[0]], id: item.weight_measurement_id,
          kind: "raw", composition: [item], weight: item.weight_kg, method: methodNames[index],
          color: 'var(--series-' + (index % 4 + 1) + ')' };
      }); }).sort(function (a, b) { return a.date.localeCompare(b.date); });
    if (!fat.length) {
      host.innerHTML = '<p class="muted">Нет подтверждённых значений этого показателя. Это не означает ноль.</p>';
    } else {
      host.appendChild(svgSeries(fat, [], null, fat.map(function (item) { return item.value; }), function (point) {
        showObservation({ date: point.date, value: point.weight, id: point.id,
          method: point.method, composition: point.composition }, detailNode);
      }, metric[2], detailNode.id, host, history.map(function (row) { return row.date; })));
    }
  }

  function showObservation(point, detailNode) {
    const node = detailNode || document.getElementById('observation-detail');
    if (!node) return;
    let html = '<h3>Наблюдение · ' + escapeHtml(readableDate(point.date)) + '</h3><p>Вес ' + fmt(point.value, 2) + ' кг · весы</p>';
    if (point.method) html += '<p>' + escapeHtml(point.method) + '</p>';
    const items = point.composition || [];
    if (!items.length) html += '<p class="muted">Состав тела для этого наблюдения недоступен. Это не означает ноль.</p>';
    items.forEach(function (item, index) {
      if (items.length > 1) html += '<h4>Ряд состава ' + (index + 1) + '</h4>';
      html += '<dl class="weight-composition-values">';
      [
        ['Жир · весы', item.body_fat_pct, ' %'],
        ['Жир · расчёт', item.estimated_fat_mass_kg, ' кг'],
        ['Без жира · расчёт', item.estimated_lean_mass_kg, ' кг'],
        ['Мышцы · весы', item.source_muscle_mass_kg, ' кг']
      ].forEach(function (metric) {
        html += '<div><dt>' + metric[0] + '</dt><dd>' + (metric[1] === null || metric[1] === undefined ? 'недоступно' : fmt(metric[1], 1) + metric[2]) + '</dd></div>';
      });
      html += '</dl>';
    });
    node.innerHTML = html;
    node.classList.add('weight-observation');
    showProvenance(Object.assign({}, point.provenance || { evidence_id: point.id }, { composition: items }));
  }

  function readableDate(date) {
    return window.healthcheckOwnerDate(date);
  }

  function svgSeries(rawPoints, trendPoints, goal, values, onClick, unit, detailId, host, axisDates) {
    let width = Math.max(260, host.clientWidth);
    const height = unit ? 200 : 240;
    const pad = { l: 48, r: 16, t: 16, b: 52 };
    const dates = axisDates ? axisDates.map(Date.parse) : rawPoints.concat(trendPoints).map(function (item) { return Date.parse(item.date); });
    const minX = Math.min.apply(null, dates);
    const maxX = Math.max.apply(null, dates);
    const low = Math.min.apply(null, values);
    const high = Math.max.apply(null, values);
    const margin = Math.max((high - low) * 0.1, 0.5);
    const rawStep = (high - low + 2 * margin) / 3;
    const power = Math.pow(10, Math.floor(Math.log10(rawStep)));
    let step, minY, maxY;
    for (const factor of [1, 2, 2.5, 5, 10, 20, 25, 50]) {
      step = factor * power;
      minY = Math.floor((low - margin) / step) * step;
      maxY = Math.ceil((high + margin) / step) * step;
      if ((maxY - minY) / step <= 3.000001) break;
    }
    const spanY = maxY === minY ? 1 : maxY - minY;
    const spanX = maxX === minX ? 1 : maxX - minX;
    const xOf = function (date) {
      return pad.l + ((Date.parse(date) - minX) / spanX) * (width - pad.l - pad.r);
    };
    const yOf = function (value) {
      return pad.t + (1 - (value - minY) / spanY) * (height - pad.t - pad.b);
    };
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 " + width + " " + height);
    svg.setAttribute("preserveAspectRatio", "none");
    host.classList.add("owner-dynamic-chart");
    svg.setAttribute("role", "group");
    svg.setAttribute('aria-label', unit ? 'Состав тела, ' + unit.trim() : 'Вес, кг');
    svg.innerHTML =
      '<line x1="' +
      pad.l +
      '" y1="' +
      (height - pad.b) +
      '" x2="' +
      (width - pad.r) +
      '" y2="' +
      (height - pad.b) +
      '" style="stroke: var(--line)"/>' +
      '<line x1="' +
      pad.l +
      '" y1="' +
      pad.t +
      '" x2="' +
      pad.l +
      '" y2="' +
      (height - pad.b) +
      '" style="stroke: var(--line)"/>';
    function textLabel(x, y, text, anchor, axis) {
      const label = document.createElementNS('http://www.w3.org/2000/svg', 'text');
      label.setAttribute('x', x);
      label.setAttribute('y', y);
      label.setAttribute('text-anchor', anchor);
      label.setAttribute('class', 'weight-axis');
      label.setAttribute('data-axis', axis);
      label.textContent = text;
      svg.appendChild(label);
    }
    for (let index = 0; index <= Math.round(spanY / step); index++) {
      const value = minY + step * index;
      textLabel(pad.l - 8, yOf(value) + 4, window.healthcheckOwnerFormat.number(value, 3), 'end', 'y');
    }
    textLabel(pad.l, 12, unit ? unit.trim() : 'кг', 'start', 'unit');
    const dayMs = 86400000;
    function drawTimeAxis() {
      svg.querySelectorAll('[data-axis="x"], .weight-time-tick').forEach(function (node) { node.remove(); });
      const days = Math.round((maxX - minX) / dayMs);
      // Date-only points: never invent times or duplicate a day to fill the axis.
      let count = days ? Math.min(5, days + 1, Math.max(2, Math.floor((width - pad.l - pad.r) / 80) + 1)) : 1;
      while (count >= 1) {
        const labels = [];
        for (let index = 0; index < count; index++) {
          const timestamp = count === 1 ? minX : minX + Math.round(days * index / (count - 1)) * dayMs;
          const x = pad.l + ((timestamp - minX) / spanX) * (width - pad.l - pad.r);
          textLabel(x, height - pad.b + 22, '', index === 0 ? 'start' : index === count - 1 ? 'end' : 'middle', 'x');
          const label = svg.lastChild;
          label.setAttribute('data-date', new Date(timestamp).toISOString().slice(0, 10));
          label.textContent = window.healthcheckOwnerShortDate(new Date(timestamp).toISOString().slice(0, 10));
          labels.push(label);
          const tick = document.createElementNS('http://www.w3.org/2000/svg', 'line');
          tick.setAttribute('class', 'weight-time-tick');
          tick.setAttribute('x1', x);
          tick.setAttribute('x2', x);
          tick.setAttribute('y1', height - pad.b);
          tick.setAttribute('y2', height - pad.b + 5);
          tick.style.setProperty('stroke', 'var(--line)');
          svg.appendChild(tick);
        }
        // Measure the actual font, including endpoint anchors and year labels.
        const overlaps = labels.some(function (label, index) {
          if (!index) return false;
          const previous = labels[index - 1].getBBox();
          return previous.x + previous.width + 12 > label.getBBox().x;
        });
        if (!overlaps || count <= 2) break;
        svg.querySelectorAll('[data-axis="x"], .weight-time-tick').forEach(function (node) { node.remove(); });
        count--;
      }
    }
    const observedDates = new Set(rawPoints.map(point => point.date));
    const gapGroup = document.createElementNS('http://www.w3.org/2000/svg', 'g');
    const hatchId = 'weight-gap-' + Math.random().toString(36).slice(2);
    const defs = document.createElementNS('http://www.w3.org/2000/svg', 'defs');
    defs.innerHTML = '<pattern id="' + hatchId + '" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="6" stroke="var(--line-strong)" vector-effect="non-scaling-stroke"/></pattern>';
    svg.appendChild(defs);
    svg.appendChild(gapGroup);
    function drawGaps() {
      gapGroup.replaceChildren();
      const days = Math.round((maxX - minX) / dayMs);
      const cell = (width - pad.l - pad.r) / Math.max(days, 1);
      for (let index = 0; index <= days; index++) {
        const date = new Date(minX + index * dayMs).toISOString().slice(0, 10);
        if (observedDates.has(date)) continue;
        const x = xOf(date);
        const left = Math.max(pad.l, x - cell / 2);
        const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
        rect.setAttribute('x', left);
        rect.setAttribute('y', pad.t);
        rect.setAttribute('width', Math.max(0, Math.min(width - pad.r, x + cell / 2) - left));
        rect.setAttribute('height', height - pad.t - pad.b);
        rect.setAttribute('fill', 'url(#' + hatchId + ')');
        gapGroup.appendChild(rect);
      }
    }
    if (!host.nextElementSibling || !host.nextElementSibling.classList.contains('owner-weight-gap-legend')) {
      const legend = document.createElement('p');
      legend.className = 'owner-chart-legend owner-weight-gap-legend';
      const key = document.createElement('span');
      key.className = 'owner-chart-hatch';
      key.setAttribute('aria-hidden', 'true');
      legend.appendChild(key);
      legend.append(' нет данных');
      host.insertAdjacentElement('afterend', legend);
    }
    if (goal !== null && goal !== undefined) {
      const gy = yOf(goal);
      const goalLine = document.createElementNS("http://www.w3.org/2000/svg", "line");
      goalLine.setAttribute("x1", pad.l);
      goalLine.setAttribute("x2", width - pad.r);
      goalLine.setAttribute("y1", gy);
      goalLine.setAttribute("y2", gy);
      goalLine.style.setProperty("stroke", "var(--series-3)");
      goalLine.setAttribute("stroke-dasharray", "6 4");
      goalLine.setAttribute("data-series", "goal");
      svg.appendChild(goalLine);
    }
    if (trendPoints.length > 1) {
      const d = trendPoints
        .map(function (item, index) {
          return (index ? "L" : "M") + xOf(item.date) + " " + yOf(item.value);
        })
        .join(" ");
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", d);
      path.setAttribute("fill", "none");
      path.style.setProperty("stroke", "var(--series-2)");
      path.setAttribute("stroke-width", "2.5");
      path.setAttribute("data-series", "trend");
      svg.appendChild(path);
    }
    const circles = [];
    function nearestPointer(event) {
      const cursor = new DOMPoint(event.clientX, event.clientY).matrixTransform(svg.getScreenCTM().inverse());
      let nearest = null;
      let distance = Infinity;
      rawPoints.forEach(function (point) {
        const next = Math.hypot(xOf(point.date) - cursor.x, yOf(point.value) - cursor.y);
        if (next < distance) { distance = next; nearest = point; }
      });
      if (nearest && distance <= 27) onClick(nearest);
    }
    if (onClick) svg.addEventListener('pointermove', nearestPointer);
    rawPoints.forEach(function (item, index) {
      const circle = document.createElementNS("http://www.w3.org/2000/svg", "g");
      circle.setAttribute('class', 'weight-point');
      const hit = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
      hit.setAttribute('cx', xOf(item.date));
      hit.setAttribute('cy', yOf(item.value));
      hit.setAttribute('r', 27);
      hit.setAttribute('fill', 'transparent');
      const dot = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
      dot.setAttribute('cx', xOf(item.date));
      dot.setAttribute('cy', yOf(item.value));
      dot.setAttribute('r', 4.5);
      dot.style.setProperty('fill', item.color || 'var(--series-1)');
      dot.setAttribute('class', 'weight-dot');
      circle.appendChild(hit);
      circle.appendChild(dot);
      circle.setAttribute("data-series", "raw");
      circle.setAttribute("data-evidence-id", item.id || "");
      circle.setAttribute("tabindex", "0");
      circle.setAttribute('role', 'button');
      circle.setAttribute('aria-label', readableDate(item.date) + ' · ' + fmt(item.value, unit ? 1 : 2) + (unit || ' кг') + (item.method ? ' · ' + item.method : '') + ' · показать наблюдение');
      circle.setAttribute('aria-controls', detailId || 'observation-detail');
      const title = document.createElementNS("http://www.w3.org/2000/svg", "title");
      title.textContent = readableDate(item.date) + " · " + fmt(item.value, unit ? 1 : 2) + (unit || " кг");
      circle.appendChild(title);
      if (onClick) {
        circle.addEventListener('focus', function () { onClick(item); });
        circle.addEventListener("click", function (event) {
          // Overlapping hit targets must resolve the closest visible dot.
          // Keyboard/assistive activation has no pointer coordinates.
          if (event.detail === 0) onClick(item);
          else nearestPointer(event);
        });
        circle.addEventListener("keydown", function (event) {
          if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onClick(item); }
          if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') {
            event.preventDefault();
            const next = (index + (event.key === 'ArrowRight' ? 1 : -1) + circles.length) % circles.length;
            circles[next].focus();
          }
        });
      }
      svg.appendChild(circle);
      circles.push(circle);
    });
    function resizeChart() {
      width = Math.max(260, host.clientWidth);
      svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
      svg.firstChild.setAttribute('x2', width - pad.r);
      const goalLine = svg.querySelector('[data-series="goal"]');
      if (goalLine) goalLine.setAttribute('x2', width - pad.r);
      const trendPath = svg.querySelector('[data-series="trend"]');
      if (trendPath) trendPath.setAttribute('d', trendPoints.map(function (point, index) {
        return (index ? 'L' : 'M') + xOf(point.date) + ' ' + yOf(point.value);
      }).join(' '));
      circles.forEach(function (circle, index) {
        circle.querySelectorAll('circle').forEach(function (dot) { dot.setAttribute('cx', xOf(rawPoints[index].date)); });
      });
      drawTimeAxis();
      drawGaps();
      window.healthcheckChartLabels(host, svg);
    }
    if (host.weightResizeObserver) host.weightResizeObserver.disconnect();
    host.weightResizeObserver = new ResizeObserver(resizeChart);
    host.weightResizeObserver.observe(host);
    return svg;
  }

  function showProvenance(info) {
    const node = document.getElementById("provenance-panel");
    if (!node) return;
    const missing = "недоступно";
    const lines = [
      "evidence_id: " + (info.evidence_id || ""),
      "provider: " + (info.provider_code || missing) + " (" + (info.provider_display_name || "") + ")",
      "device: " + (info.device_code || missing) + " (" + (info.device_display_name || "") + ")",
      "input_method: " + (info.input_method || missing),
      "source_application: " + (info.source_application || missing),
      "algorithm: " + (info.algorithm_code || missing) + " @ " + (info.algorithm_version || missing),
      "compatibility_group: " + (info.compatibility_group || missing),
      "temporal_precision: " + (info.temporal_precision || missing),
      "source_local_date: " + (info.source_local_date || missing),
      "source_timestamp_utc: " + (info.source_timestamp_utc || "null (date-only, no invented midnight)"),
      "artifact_content_hash: " + (info.artifact_content_hash || missing)
    ];
    (info.composition || []).forEach(function (item, index) {
      lines.push('composition ' + (index + 1) + ': ' + (item.algorithm_code || missing) + ' @ ' + (item.algorithm_version || missing) + ' · ' + (item.compatibility_group || missing));
    });
    node.classList.remove("empty");
    node.textContent = lines.join("\n");
  }

  function bindReview() {
    const boxes = Array.prototype.slice.call(document.querySelectorAll(".candidate-select"));
    if (!boxes.length) return;
    const preview = document.getElementById("commit-preview");
    const confirmIds = document.getElementById("confirm-ids");
    const rejectIds = document.getElementById("reject-ids");
    const confirmButton = document.getElementById("confirm-button");
    const rejectButton = document.getElementById("reject-button");
    function refresh() {
      const selected = boxes.filter(function (box) { return box.checked; });
      if (confirmIds) confirmIds.innerHTML = "";
      if (rejectIds) rejectIds.innerHTML = "";
      selected.forEach(function (box) {
        ["confirm-ids", "reject-ids"].forEach(function (id) {
          const host = document.getElementById(id);
          if (!host) return;
          const input = document.createElement("input");
          input.type = "hidden";
          input.name = "candidate_ids";
          input.value = box.value;
          host.appendChild(input);
        });
      });
      if (confirmButton) confirmButton.disabled = selected.length === 0;
      if (rejectButton) rejectButton.disabled = selected.length === 0;
      if (!preview) return;
      if (!selected.length) {
        preview.classList.add("empty");
        preview.textContent = "Выбери кандидатов, чтобы увидеть итоговые значения.";
        return;
      }
      const items = selected.map(function (box) {
        const row = box.closest(".candidate-row");
        return (
          row.getAttribute("data-metric") +
          ": " +
          row.getAttribute("data-value") +
          " " +
          (row.getAttribute("data-unit") || "") +
          " на " +
          (row.getAttribute("data-date") ? window.healthcheckOwnerDate(row.getAttribute("data-date")) : "неизвестная дата") +
          (row.getAttribute("data-committed") === "true" ? " (уже подтверждено, повтор)" : " (будет подтверждено)")
        );
      });
      preview.classList.remove("empty");
      preview.innerHTML = "<ul>" + items.map(function (item) { return "<li>" + escapeHtml(item) + "</li>"; }).join("") + "</ul>";
    }
    boxes.forEach(function (box) { box.addEventListener("change", refresh); });
    refresh();
  }

  function escapeHtml(value) {
    return String(value || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
})();
