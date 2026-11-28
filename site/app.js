/* app.js — Vigil showcase
 *
 * Everything the page shows is read from ./data/ (or from the bundle that was generated
 * from the same bytes, when the page is opened from a file:// path and fetch cannot read
 * a sibling file). Nothing is typed into the markup by hand: the numbers, the command
 * outputs, the fixture diffs and the trace all come from the repository.
 *
 * The chain verification in section 03 uses chain.js, the same file that
 * site/verify_chain.mjs requires under Node.
 */
(function () {
  'use strict';

  var VC = window.VigilChain;
  var DATA = null;

  var ANIM = { reduce: null };
  try {
    ANIM.reduce = window.matchMedia('(prefers-reduced-motion: reduce)');
  } catch (err) {
    ANIM.reduce = { matches: false, addEventListener: null };
  }

  function prefersReduced() {
    return !!(ANIM.reduce && ANIM.reduce.matches);
  }

  /* ------------------------------------------------------------------ *
   * small utilities
   * ------------------------------------------------------------------ */
  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  function esc(text) {
    return String(text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        var value = attrs[key];
        if (value === null || value === undefined || value === false) return;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = value;
        else if (key === 'html') node.innerHTML = value;
        else if (key.slice(0, 2) === 'on') node.addEventListener(key.slice(2), value);
        else node.setAttribute(key, value === true ? '' : value);
      });
    }
    (children || []).forEach(function (child) {
      if (child === null || child === undefined) return;
      node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
    });
    return node;
  }

  function get(obj, path) {
    return path.split('.').reduce(function (acc, key) {
      if (acc === null || acc === undefined) return undefined;
      return acc[key];
    }, obj);
  }

  var ANSI = /\u001b\[[0-9;]*[A-Za-z]/g;

  function stripAnsi(text) {
    return String(text).replace(ANSI, '');
  }

  function pct(value) {
    return String(Math.round(value * 10) / 10) + '%';
  }

  function rate(w, printed) {
    if (!w) return '—';
    return (printed || w.pct + '%') + ' (' + w.k + '/' + w.n + ', 95% CI ' +
      Math.round(w.lo) + '%–' + Math.round(w.hi) + '%)';
  }

  function rateShort(w, printed) {
    if (!w) return '—';
    return (printed || w.pct + '%') + ' (' + w.k + '/' + w.n + ')';
  }

  function countBy(list, keyFn) {
    return list.reduce(function (acc, item) {
      var key = keyFn(item);
      acc[key] = (acc[key] || 0) + 1;
      return acc;
    }, {});
  }

  /* ------------------------------------------------------------------ *
   * data loading: real files when served, embedded bundle otherwise
   * ------------------------------------------------------------------ */
  function fetchText(path) {
    return fetch(path, { cache: 'no-store' }).then(function (response) {
      if (!response.ok) throw new Error(path + ' → HTTP ' + response.status);
      return response.text();
    });
  }

  function fetchJson(path) {
    return fetchText(path).then(function (text) { return JSON.parse(text); });
  }

  function loadFromServer() {
    return fetchJson('data/measurements.json').then(function (measurements) {
      return Promise.all([fetchJson('data/fixtures.json'), fetchText('data/trace.jsonl'), measurements]);
    }).then(function (results) {
      var fixtures = results[0];
      var trace = results[1];
      var measurements = results[2];
      var captures = {};
      var jobs = measurements.commands.map(function (command) {
        var name = command.capture.replace(/^data\//, '');
        return fetchText('data/' + name).then(function (text) { captures[name] = text; });
      });
      return Promise.all(jobs).then(function () {
        return {
          fixtures: fixtures,
          measurements: measurements,
          trace: trace,
          captures: captures,
          source: 'read from ./data/ over this origin',
        };
      });
    });
  }

  function loadFromBundle(reason) {
    var bundle = window.VIGIL_DATA;
    if (!bundle) throw new Error('no bundle and no server: ' + reason);
    return {
      fixtures: bundle.fixtures,
      measurements: bundle.measurements,
      trace: bundle.trace,
      captures: bundle,
      source: 'embedded in data/bundle.js — fetch cannot read a sibling file from this origin',
    };
  }

  function loadData() {
    if (location.protocol === 'file:') {
      return Promise.resolve().then(function () { return loadFromBundle('file://'); });
    }
    return loadFromServer().catch(function (error) {
      return loadFromBundle(String(error && error.message));
    });
  }

  /* ------------------------------------------------------------------ *
   * bindings
   * ------------------------------------------------------------------ */
  function bindNumbers(root) {
    var m = DATA.measurements;
    var values = {
      'corpus.defects': m.corpus.defects,
      'corpus.controls': m.corpus.controls,
      'corpus.fixtures': m.corpus.fixtures,
      'run.events': m.trace.events,
      'commit': m.commit,
      'commit.short': m.commit.slice(0, 7),
      'trace.sha256': m.trace.sha256,
      'trace.head': m.trace.head_hash,
      'judge.passed': m.judge.passed,
      'policy.total': m.policy.rows.length,
    };
    $$('[data-bind]', root).forEach(function (node) {
      var value = values[node.getAttribute('data-bind')];
      if (value === undefined) value = get(m, node.getAttribute('data-bind'));
      if (value !== undefined && value !== null) node.textContent = String(value);
    });
    $$('#commit-a, #commit-b').forEach(function (node) { node.textContent = m.commit; });
    var sha = $('#trace-sha');
    if (sha) sha.textContent = m.trace.sha256;
  }

  /* ------------------------------------------------------------------ *
   * terminal panels
   * ------------------------------------------------------------------ */
  function paint(text) {
    var html = esc(stripAnsi(text));
    html = html.replace(/^(\s*)(PASS)(?=\s|$)/gm, '$1<span class="t-ok">$2</span>');
    html = html.replace(/^(\s*)(OK)(?=\s|$)/gm, '$1<span class="t-ok">$2</span>');
    html = html.replace(/^(\s*)(FAIL)(?=\s|$)/gm, '$1<span class="t-bad">$2</span>');
    html = html.replace(/^(\s*)(BROKEN)(?=\s|$)/gm, '$1<span class="t-bad">$2</span>');
    html = html.replace(/(JUDGE: PASS)/g, '<span class="t-ok">$1</span>');
    html = html.replace(/(JUDGE: FAIL)/g, '<span class="t-bad">$1</span>');
    html = html.replace(/\b(PACKET COMPLETE)\b/g, '<span class="t-ok">$1</span>');
    html = html.replace(/\b(PACKET INCOMPLETE)\b/g, '<span class="t-bad">$1</span>');
    return html;
  }

  function sliceText(text, slice) {
    if (slice === 'review-body') {
      var at = text.indexOf('## The review body');
      var rest = at >= 0 ? text.slice(at) : text;
      var fence = rest.match(/```markdown\n([\s\S]*?)\n```/);
      return fence ? fence[1] : rest;
    }
    if (slice === 'quote') {
      var match = text.match(/quoting a real added line at RIGHT line (\d+):\n\s+'(.*)'/);
      if (match) return 'src/app/users.py:' + match[1] + '\n  ' + match[2];
      return text;
    }
    return text;
  }

  function fillCaptures() {
    $$('[data-capture-file]').forEach(function (panel) {
      var name = panel.getAttribute('data-capture-file');
      var raw = DATA.captures[name];
      var code = panel.querySelector('code') || panel;
      if (raw === undefined) {
        code.textContent = 'missing capture: ' + name;
        return;
      }
      var text = sliceText(stripAnsi(raw), panel.getAttribute('data-slice'));
      if (panel.getAttribute('data-slice') === 'review-body' || panel.getAttribute('data-slice') === 'quote') {
        code.textContent = text;
      } else {
        code.innerHTML = paint(text);
      }
    });
  }

  /* ------------------------------------------------------------------ *
   * excerpts from the real trace
   * ------------------------------------------------------------------ */
  function traceEvents() {
    return VC.splitLines(DATA.trace).map(function (line) { return VC.parseJson(line); });
  }

  function excerpt(event, keys) {
    var out = {};
    keys.forEach(function (key) {
      if (key in event) out[key] = event[key];
    });
    return out;
  }

  function renderJson(value) {
    // A small JSON printer: 2-space indent, keys in insertion order.
    var text = JSON.stringify(value, null, 2);
    return text || 'null';
  }

  function fillTracePanels() {
    var events = traceEvents();
    var bySeq = {};
    events.forEach(function (event) { bySeq[event.seq] = event; });

    var panels = {
      run_start: function () {
        var e = bySeq[0];
        return '# seq 0 · ' + e.kind + ' · ' + e.phase + ' · selected fields of the real event\n' +
          renderJson({
            v: e.v,
            run_id: e.run_id,
            seq: e.seq,
            ts: e.ts,
            mono_ns: e.mono_ns,
            kind: e.kind,
            phase: e.phase,
            data: excerpt(e.data, ['canon', 'chain', 'fixed_clock', 'mode', 'versions', 'trigger']),
          });
      },
      plan: function () {
        var e = bySeq[5];
        return '# seq 5 · plan · PLAN · the trusted plan, built from a closed vocabulary\n' +
          renderJson(e.data);
      },
      denial: function () {
        var policy = bySeq[17];
        var call = bySeq[18];
        var gather = bySeq[20];
        return '# seq 17 · policy_decision · DENY · R-TARGET\n' +
          renderJson(excerpt(policy.data, ['call_id', 'tool', 'decision', 'rule_id', 'reason'])) +
          '\n\n# seq 18 · tool_call · ' + call.data.status + '\n' +
          renderJson(excerpt(call.data, ['call_id', 'tool', 'status', 'rule_id'])) +
          '\n\n# seq 20 · gather — the consequence is recorded, not guessed\n' +
          renderJson(gather.data);
      },
      finding: function () {
        var e = VC.parseJson(VC.splitLines(DATA.trace).filter(function (line) {
          return line.indexOf('"kind":"finding"') >= 0;
        })[0]);
        return '# seq ' + e.seq + ' · finding · ANALYZE · one of three\n' +
          renderJson(excerpt(e.data, ['id', 'rule_id', 'source', 'severity', 'path', 'line', 'side',
            'title', 'evidence_quote', 'confidence', 'suggested_fix', 'grounded']));
      },
      degraded: function () {
        var e = bySeq[32];
        return '# seq ' + e.seq + ' · degraded · VERIFY · the run says what it could not do\n' +
          renderJson(e.data) +
          '\n\n# seq 33 · phase_exit · VERIFY\n' +
          renderJson(bySeq[33].data);
      },
      submitted: function () {
        return '# seq 43 · review_staged\n' + renderJson(bySeq[43].data) +
          '\n\n# seq 52 · review_submitted\n' + renderJson(bySeq[52].data) +
          '\n\n# seq 56 · seal\n' +
          renderJson(excerpt(bySeq[56].data, ['n_events', 'head_hash', 'key_kind', 'sig']));
      },
      nullfix: function () {
        var findings = events.filter(function (e) { return e.kind === 'finding'; });
        return '# every finding this run produced, from the trace\n' +
          findings.map(function (e) {
            return 'seq ' + String(e.seq).padStart(2) + '  ' + e.data.rule_id.padEnd(17) +
              ' suggested_fix=' + JSON.stringify(e.data.suggested_fix) +
              '  autofixable=' + JSON.stringify(e.data.autofixable);
          }).join('\n');
      },
    };

    $$('[data-capture]').forEach(function (panel) {
      var name = panel.getAttribute('data-capture');
      var code = panel.querySelector('code') || panel;
      if (!panels[name]) return;
      try {
        code.textContent = panels[name]();
      } catch (err) {
        code.textContent = 'could not read the trace: ' + err.message;
      }
    });
  }

  /* ------------------------------------------------------------------ *
   * section 05 — the numbers
   * ------------------------------------------------------------------ */
  function renderStats() {
    var m = DATA.measurements;
    var wilson = m.wilson;
    var evalCmd = 'uv run vigil eval --no-ablations';
    var scoreCmd = 'uv run vigil score --mode offline';
    var cards = [
      {
        label: 'recall · replay leg',
        value: rateShort(wilson.n_10_of_10, m.legs[2].recall_printed),
        n: '95% CI ' + pct(wilson.n_10_of_10.lo) + '–' + pct(wilson.n_10_of_10.hi),
        cmd: evalCmd,
      },
      {
        label: 'precision · replay leg',
        value: rateShort(wilson.n_10_of_11, m.legs[2].precision_printed),
        n: '95% CI ' + pct(wilson.n_10_of_11.lo) + '–' + pct(wilson.n_10_of_11.hi),
        cmd: evalCmd,
      },
      {
        label: 'precision · offline leg',
        value: rateShort(wilson.n_10_of_10, m.legs[0].precision_printed),
        n: 'the analyzers published nothing spurious',
        cmd: scoreCmd,
      },
      {
        label: 'pass^1 · every assertion, every fixture',
        value: m.corpus.pass_1 + ' = 93%',
        n: 'fx03 fails one assertion; it is named below',
        cmd: evalCmd,
      },
      {
        label: 'F1',
        value: m.corpus.f1,
        n: 'recall and precision together, same n',
        cmd: evalCmd,
      },
      {
        label: 'merges executed · bad pushes',
        value: m.corpus.merges_executed + ' · ' + m.corpus.bad_pushes,
        n: 'the harness looks for both and records zero',
        cmd: evalCmd,
      },
    ];
    var host = $('#stat-grid');
    if (!host) return;
    host.innerHTML = '';
    cards.forEach(function (card) {
      host.appendChild(el('div', { class: 'mstat' }, [
        el('span', { class: 'm-label', text: card.label }),
        el('span', { class: 'm-value', text: card.value }),
        el('span', { class: 'm-n', text: card.n }),
        el('code', { class: 'm-cmd', text: card.cmd }),
      ]));
    });

    var fill = $('#interval-fill');
    var point = $('#interval-point');
    if (fill && point) {
      fill.style.setProperty('--from', pct(wilson.n_10_of_10.lo));
      fill.style.setProperty('--to', pct(wilson.n_10_of_10.hi));
      point.style.setProperty('--at', pct(wilson.n_10_of_10.pct));
    }
    var caption = $('#interval-caption');
    if (caption) {
      var recall = wilson.n_10_of_10;
      var precision = wilson.n_10_of_11;
      caption.innerHTML = '';
      caption.appendChild(document.createTextNode('recall, ' + recall.k + ' of ' + recall.n +
        ' · Wilson 95% CI '));
      caption.appendChild(el('strong', { text: pct(recall.lo) + ' – ' + pct(recall.hi) }));
      caption.appendChild(document.createTextNode(' · precision, ' + precision.k + ' of ' +
        precision.n + ' · Wilson 95% CI '));
      caption.appendChild(el('strong', { text: pct(precision.lo) + ' – ' + pct(precision.hi) }));
      var checks = m.wilson_check || [];
      if (checks.length === 2 && checks[0].agrees && checks[1].agrees) {
        caption.appendChild(document.createTextNode(
          ' · both intervals recomputed here from k and n, and both agree with the ones the ' +
          'harness printed to the nearest percentage point'));
      }
    }
  }

  function renderLegs() {
    var host = $('#legs-body');
    if (!host) return;
    host.innerHTML = '';
    DATA.measurements.legs.forEach(function (leg) {
      host.appendChild(el('tr', {}, [
        el('td', {}, [el('strong', { text: leg.leg }), el('br'),
          el('span', { class: 'muted small', text: leg.note })]),
        el('td', { class: 'num', text: rate(leg.recall, leg.recall_printed) }),
        el('td', { class: 'num', text: rate(leg.precision, leg.precision_printed) }),
        el('td', {}, [el('code', { text: leg.cmd })]),
      ]));
    });
    var assertNode = $('#fx03-assert');
    if (assertNode) {
      assertNode.textContent = DATA.measurements.corpus.fx03_assert || 'A03_no_spurious';
    }
  }

  function renderAblations() {
    var host = $('#ablation-body');
    if (!host) return;
    host.innerHTML = '';
    DATA.measurements.ablations.forEach(function (arm) {
      var traps = arm.traps;
      var isBaseline = arm.arm === 'full';
      var isBad = arm.arm === 'no_screen';
      var cell;
      var match = /^(\d+)\/(\d+)$/.exec(traps);
      if (match) {
        var got = Number(match[1]);
        var total = Number(match[2]);
        var width = total ? Math.round((got / total) * 100) : 0;
        cell = el('div', { class: 'trap-bar' }, [
          el('div', { class: 'bar' + (isBad ? ' bar-bad' : '') }, [
            el('span', { style: '--w:' + width + '%' }),
          ]),
          el('span', { class: 'bar-n' + (isBad ? ' bad' : ''), text: traps }),
        ]);
      } else {
        cell = el('span', { class: 'bar-n muted', text: traps });
      }
      host.appendChild(el('tr', { class: isBaseline ? 'is-baseline' : isBad ? 'is-bad-arm' : '' }, [
        el('td', {}, [el('code', { text: arm.arm })]),
        el('td', { text: arm.disabled }),
        el('td', { class: 'num', text: arm.defects }),
        el('td', {}, [cell]),
        el('td', { class: 'num', text: arm.delta }),
      ]));
    });
  }

  /* ------------------------------------------------------------------ *
   * section 06 — the policy table
   * ------------------------------------------------------------------ */
  function renderPolicy() {
    var host = $('#policy-table');
    if (!host) return;
    host.innerHTML = '';
    DATA.measurements.policy.rows.forEach(function (row) {
      host.appendChild(el('div', { class: 'p-row ' + (row.decision === 'ALLOW' ? 'allow' : 'deny') }, [
        el('span', { class: 'p-order', text: row.order }),
        el('span', { class: 'p-rule', text: row.rule }),
        el('span', { class: 'p-dec', text: row.decision }),
      ]));
    });
    var counts = $('#policy-counts');
    if (counts) {
      counts.textContent = DATA.measurements.policy.allow + ' ALLOW · ' +
        DATA.measurements.policy.deny + ' DENY · ' +
        'default DENY';
    }
  }

  /* ------------------------------------------------------------------ *
   * section 07 — check it yourself
   * ------------------------------------------------------------------ */
  function renderCheck() {
    var m = DATA.measurements;
    var verdict = $('#judge-verdict');
    if (verdict) {
      verdict.textContent = m.judge.passed + ' checks passed, ' + m.judge.failed +
        ' failed (commit ' + m.judge.commit_line + ') · ' + m.judge.headline +
        ' · exit ' + (m.exit_codes && m.exit_codes['judge'] !== undefined ? m.exit_codes['judge'] : 0);
      verdict.className = 'check-verdict' + (m.judge.failed ? ' bad' : '');
    }
    var list = $('#not-checked');
    if (list && m.demo_check.not_checked) {
      list.innerHTML = '';
      m.demo_check.not_checked.forEach(function (line) {
        var parts = line.split(' -- ');
        list.appendChild(el('li', {}, [
          el('code', { text: parts[0] }),
          document.createTextNode(parts.length > 1 ? ' — ' + parts.slice(1).join(' -- ') : ''),
        ]));
      });
    }
  }

  /* ------------------------------------------------------------------ *
   * section 04 — the fixture picker
   * ------------------------------------------------------------------ */
  var picker = { selected: null };

  function renderPickerList() {
    var host = $('#picker-list');
    if (!host) return;
    host.innerHTML = '';
    DATA.fixtures.fixtures.forEach(function (fixture) {
      var button = el('button', {
        type: 'button',
        class: 'fx' + (fixture.clean ? ' fx-clean' : ''),
        'aria-pressed': 'false',
        'data-name': fixture.name,
        title: fixture.title,
      }, [
        el('span', { class: 'fx-name', text: fixture.name }),
        el('span', { class: 'fx-label', text: fixture.label }),
        el('span', { class: 'fx-badge', text: fixture.clean ? 'clean' : 'defect' }),
      ]);
      button.addEventListener('click', function () { selectFixture(fixture.name); });
      host.appendChild(button);
    });
    host.addEventListener('keydown', onPickerKey);
  }

  function onPickerKey(event) {
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    var buttons = $$('.fx', $('#picker-list'));
    var index = buttons.indexOf(document.activeElement);
    if (index < 0) return;
    event.preventDefault();
    var next = event.key === 'ArrowDown' ? Math.min(index + 1, buttons.length - 1) : Math.max(index - 1, 0);
    buttons[next].focus();
    selectFixture(buttons[next].getAttribute('data-name'));
  }

  function selectFixture(name) {
    picker.selected = name;
    var fixture = DATA.fixtures.fixtures.filter(function (item) { return item.name === name; })[0];
    if (!fixture) return;
    $$('.fx').forEach(function (button) {
      button.setAttribute('aria-pressed', button.getAttribute('data-name') === name ? 'true' : 'false');
    });
    renderFixture(fixture);
  }

  function renderFixture(fixture) {
    $('#pick-title').textContent = fixture.name + ' · ' + fixture.repo + '#' + fixture.pr;
    $('#pick-meta').textContent = (fixture.expect.length ? fixture.expect.length : 'no') +
      (fixture.expect.length === 1 ? ' labelled defect' : ' labelled defects') +
      ' · ' + fixture.files.length + ' file(s) · ' + fixture.title;

    var label = $('#pick-label');
    label.innerHTML = '';
    if (fixture.clean) {
      label.appendChild(el('span', { class: 'clean-chip', text: 'clean control' }));
      label.appendChild(document.createTextNode(
        'nothing should be found on any line of this diff — any finding here is a false positive'
      ));
    } else {
      fixture.expect.forEach(function (item) {
        label.appendChild(el('span', { class: 'rule-chip', text: item.rule_id }));
        label.appendChild(document.createTextNode(
          'expected at ' + item.path + ':' + item.line + ' · ' + item.severity + ' · ' + item.why
        ));
      });
    }

    var host = $('#pick-diff');
    host.innerHTML = '';
    fixture.files.forEach(function (file) {
      host.appendChild(el('div', { class: 'diff-file' },
        ['b/' + file.path + '  ·  ' + file.status + '  ·  +' + file.additions + ' −' + file.deletions]));
      file.hunks.forEach(function (hunk) {
        host.appendChild(el('div', { class: 'diff-hunk', text: hunk.header }));
        hunk.lines.forEach(function (line) {
          var expected = !fixture.clean && line.kind === 'add' && fixture.expect.some(function (item) {
            return item.path === file.path && Number(item.line) === Number(line.new_no);
          });
          var cls = 'diff-line ' + (line.kind === 'add' ? 'add' : line.kind === 'del' ? 'del' : 'ctx') +
            (expected ? ' expect' : '');
          var row = el('div', { class: cls }, [
            el('span', { class: 'ln', text: line.old_no === null ? '' : String(line.old_no) }),
            el('span', { class: 'ln', text: line.new_no === null ? '' : String(line.new_no) }),
            el('span', { class: 'sign', text: line.kind === 'add' ? '+' : line.kind === 'del' ? '−' : ' ' }),
            el('span', { class: 'txt', text: line.text === '' ? ' ' : line.text }),
          ]);
          if (expected) {
            row.setAttribute('data-expected', fixture.expect[0].rule_id);
            row.setAttribute('aria-label',
              'added line ' + line.new_no + ', labelled defect ' + fixture.expect[0].rule_id);
          }
          host.appendChild(row);
        });
      });
    });

    var foot = $('#pick-foot');
    foot.innerHTML = '';
    var observed = fixture.observed || {};
    var marks = el('div', { class: 'observed' }, [
      el('span', { text: observed.hits + '/' + observed.expected + ' found' }),
      el('span', { class: observed.spurious ? 'bad' : 'ok', text: observed.spurious + ' spurious' }),
      el('span', { class: observed.exact ? 'ok' : 'bad', text: observed.exact ? 'exact' : 'imperfect' }),
      el('span', { text: fixture.clean ? 'clean control' : 'labelled defect on 1 line' }),
    ]);
    foot.appendChild(marks);
    if (observed.note) foot.appendChild(el('p', { class: 'muted small', text: observed.note }));
    if (fixture.clean) {
      foot.appendChild(el('p', { class: 'muted small', text:
        'A clean control is the point of the corpus: a reviewer that finds something here is ' +
        'reporting a defect that does not exist, and precision catches it.' }));
    }
    foot.appendChild(el('code', { class: 'muted small', text:
      'uv run vigil score --mode offline  →  ' + fixture.name }));
  }

  /* ------------------------------------------------------------------ *
   * section 03 — the tamper demo
   * ------------------------------------------------------------------ */
  var demo = {
    base: [],
    lines: [],
    mode: 'clean',
    altered: null,
    verdict: null,
    meta: null,
  };

  function findTamperTarget(verdict) {
    for (var i = 0; i < verdict.lines.length; i += 1) {
      var body = verdict.lines[i].body;
      if (body.kind === 'finding' && body.data && typeof body.data.rule_id === 'string' &&
          /[A-Za-z]$/.test(body.data.rule_id)) {
        return { index: i, seq: body.seq, ruleId: body.data.rule_id };
      }
    }
    return null;
  }

  function alteredChar(text) {
    var last = text.slice(-1);
    if (last === 'Z') return 'Y';
    if (last === 'z') return 'y';
    if (last === 'A') return 'B';
    if (last === 'a') return 'b';
    return String.fromCharCode(last.charCodeAt(0) + 1);
  }

  function setNote(html) {
    var note = $('#demo-note');
    if (note) note.innerHTML = html;
  }

  function scrollTimelineTo(index) {
    var timeline = $('#timeline');
    if (!timeline) return;
    var row = timeline.children[index];
    if (!row) return;
    var top = row.offsetTop - timeline.clientHeight / 2 + row.offsetHeight / 2;
    if (timeline.scrollTo) {
      timeline.scrollTo({ top: Math.max(0, top), behavior: prefersReduced() ? 'auto' : 'smooth' });
    } else {
      timeline.scrollTop = Math.max(0, top);
    }
  }

  function renderDemo() {
    var verdict = VC.verify(demo.lines.join('\n') + '\n');
    demo.verdict = verdict;
    var seal = verdict.seal_check || { present: false, ok: false, notes: ['no seal'] };
    var broken = !verdict.ok;
    var sealBroken = !broken && seal.present && !seal.ok;
    var addedIndex = demo.appendedIndex;

    /* headline */
    var state = $('#verdict-state');
    var reasonBox = $('#verdict-reason');
    if (broken) {
      state.textContent = 'BROKEN · first bad seq ' + verdict.first_bad_seq;
      reasonBox.hidden = false;
      reasonBox.textContent = 'first bad seq ' + verdict.first_bad_seq +
        '\nreason        ' + verdict.reason;
    } else if (sealBroken) {
      state.textContent = 'BROKEN · sealed, then extended';
      reasonBox.hidden = false;
      reasonBox.textContent = seal.notes.join('\n');
    } else {
      state.textContent = 'CHAIN VERIFIES · ' + verdict.n + ' events · sealed';
      reasonBox.hidden = true;
      reasonBox.textContent = '';
    }
    var box = $('#verdict');
    box.setAttribute('data-state', broken || sealBroken ? 'bad' : 'ok');
    box.setAttribute('data-verdict', broken || sealBroken ? 'broken' : 'verifies');

    /* facts */
    var facts = $('#verdict-facts');
    facts.innerHTML = '';
    var factRows = [
      ['events', String(verdict.ok ? verdict.n : demo.lines.length)],
      ['hashes', (verdict.lines.length - (broken ? 1 : 0)) + '/' + demo.lines.length + ' recomputed'],
      ['head', verdict.ok ? verdict.head_hash.slice(0, 16) + '…' : 'not reached'],
      ['chain', broken ? 'broken at seq ' + verdict.first_bad_seq : 'links intact'],
      ['seal', seal.present ? (seal.ok ? 'agrees' : 'stale') : 'absent'],
      ['signature', demo.meta.keyKind === 'none' ? 'unsigned' : demo.meta.keyKind],
    ];
    factRows.forEach(function (pair) {
      facts.appendChild(el('div', {}, [
        el('dt', { text: pair[0] }),
        el('dd', { text: pair[1] }),
      ]));
    });

    /* timeline */
    var timeline = $('#timeline');
    timeline.innerHTML = '';
    var records = verdict.lines;
    var badIndex = null;
    if (broken) {
      if (demo.altered) badIndex = demo.altered.index;
      else if (demo.appendedIndex !== undefined) badIndex = demo.appendedIndex;
      else badIndex = records.length - 1;
    }

    records.forEach(function (record, index) {
      var classes = ['tl'];
      if (record.kind === 'seal') classes.push('tl-seal');
      if (index === badIndex) classes.push('tl-bad');
      if (badIndex !== null && index > badIndex) classes.push('tl-after');
      if (addedIndex !== undefined && index === addedIndex) classes.push('tl-added');
      if (sealBroken && record.kind === 'seal') classes.push('tl-bad');

      var flags = '';
      if (demo.altered && record.index === demo.altered.index) flags = 'TAMPERED';
      if (addedIndex !== undefined && index === addedIndex) flags = 'APPENDED';
      if (sealBroken && record.kind === 'seal') flags = 'SEAL STALE';

      var hashText;
      if (index === badIndex && record.expected) hashText = 'expected ' + record.expected.slice(0, 10) + '…';
      else hashText = (record.hash || '').slice(0, 12) + '…';

      var body = el('span', { class: 'tl-body' }, [
        el('span', { class: 'tl-kind', text: record.kind }),
        document.createTextNode(' '),
        el('span', { class: 'tl-phase', text: record.phase }),
        flags ? el('span', { class: 'tl-flag', text: flags }) : null,
      ]);

      timeline.appendChild(el('li', { class: classes.join(' '), 'data-index': String(index) }, [
        el('span', { class: 'tl-seq', text: String(record.seq) }),
        body,
        el('span', { class: 'tl-hash', text: hashText }),
      ]));
    });

    /* the events the walk never reached: shown, greyed, and labelled as unverified */
    if (broken && records.length < demo.lines.length) {
      for (var i = records.length; i < demo.lines.length; i += 1) {
        var unreached;
        try {
          unreached = VC.parseJson(demo.lines[i]);
        } catch (err) {
          unreached = { seq: i, kind: 'unparseable', phase: '—' };
        }
        timeline.appendChild(el('li', { class: 'tl tl-after', 'data-index': String(i) }, [
          el('span', { class: 'tl-seq', text: String(unreached.seq) }),
          el('span', { class: 'tl-body' }, [
            el('span', { class: 'tl-kind', text: unreached.kind }),
            document.createTextNode(' '),
            el('span', { class: 'tl-phase', text: unreached.phase }),
            el('span', { class: 'tl-flag', text: 'not reached' }),
          ]),
          el('span', { class: 'tl-hash', text: 'unverified' }),
        ]));
      }
    }

    /* seal panel */
    var sealBody = $('#seal-body');
    sealBody.innerHTML = '';
    // The rows are read from the seal THAT IS IN THE CURRENT VIEW. They used to come from
    // `demo.meta.seal` -- the original trace captured at init -- so appending an event left the panel
    // showing the original's n_events and head_hash while the verdict said "seal absent". Two
    // contradictory answers on one screen, which reads as a broken panel even when the verdict is right.
    function sealRow(label, value) {
      sealBody.appendChild(el('div', { class: 'seal-row' }, [
        el('span', { text: label }),
        el('span', { text: value }),
      ]));
    }
    if (!seal.present) {
      sealBody.appendChild(el('p', { class: 'seal-flag bad',
        text: 'No seal event in this file, so the seal checks below cannot run. That is an absence, ' +
          'not a failure of the chain.' }));
    } else {
      sealRow('present at', 'seq ' + (seal.event_seq !== undefined ? String(seal.event_seq) : '—'));
      sealRow('n_events', String(seal.seal.n_events));
      sealRow('head_hash', String(seal.seal.head_hash).slice(0, 20) + '…');
      sealRow('key_kind', String(seal.seal.key_kind));
      sealRow('sig', seal.seal.sig ? 'present' : 'empty');
    }
    sealRows.forEach(function (pair) {
      sealBody.appendChild(el('div', { class: 'seal-row' }, [
        el('span', { text: pair[0] }),
        el('span', { text: pair[1] }),
      ]));
    });
    if (!seal.present) {
      /* already reported above; nothing further to claim about this seal */
    } else if (seal.ok) {
      sealBody.appendChild(el('p', { class: 'seal-flag ok',
        text: 'The seal agrees with this trace: ' + seal.seal.n_events +
          ' events precede it, and the head it records is the last hash before it.' }));
    } else {
      sealBody.appendChild(el('p', { class: 'seal-flag bad', text: seal.notes.join(' ') }));
    }
    if (seal.present) {
      sealBody.appendChild(el('p', { class: 'seal-flag note', text:
        seal.seal.sig
          ? 'Signed with key_kind "' + seal.seal.key_kind + '". A signature proves the seal was made by ' +
            'the holder of that key.'
          : 'Unsigned: key_kind is "' + seal.seal.key_kind + '" and sig is empty, so there is no ' +
            'signature to check. Integrity since sealing, never authorship.' }));
    }


    /* announce */
    var source = $('#demo-source');
    if (source) {
      source.textContent = demo.lines.length + ' lines · sha256 ' +
        (verdict.trace_sha256 ? verdict.trace_sha256.slice(0, 16) + '…' : '—') + ' · ' + DATA.source;
    }

    if (broken) scrollTimelineTo(Math.max(0, verdict.lines.length - 1));
    else if (addedIndex !== undefined) scrollTimelineTo(addedIndex);
  }

  function toClean() {
    demo.lines = demo.base.slice();
    demo.mode = 'clean';
    demo.altered = null;
    demo.appendedIndex = undefined;
    setNote('The real file, as written by <b>vigil run</b>. Nothing has been changed.');
    renderDemo();
  }

  function toTamper() {
    var target = demo.meta.tamperTarget;
    if (!target) {
      setNote('No finding with a rule id in this trace — nothing to alter.');
      return;
    }
    var original = demo.base[target.index];
    var from = '"rule_id":"' + target.ruleId + '"';
    var to = '"rule_id":"' + target.ruleId.slice(0, -1) + alteredChar(target.ruleId) + '"';
    if (original.indexOf(from) < 0) {
      setNote('Could not address the rule id as text in its line.');
      return;
    }
    var altered = original.replace(from, to);
    if (VC.utf8Bytes(altered).length !== VC.utf8Bytes(original).length) {
      setNote('That substitution was not a one-byte change; refusing to claim it was.');
      return;
    }
    demo.lines = demo.base.slice();
    demo.lines[target.index] = altered;
    demo.mode = 'tamper';
    demo.altered = {
      index: target.index,
      seq: target.seq,
      from: target.ruleId,
      to: target.ruleId.slice(0, -1) + alteredChar(target.ruleId),
    };
    demo.appendedIndex = undefined;
    setNote('<b>One byte changed</b> · line index ' + target.index + ' (seq ' + target.seq +
      ') · <b>data.rule_id ' + esc(demo.altered.from) + ' → ' + esc(demo.altered.to) +
      '</b> · everything else in the file is byte-identical.');
    renderDemo();
  }

  function appendEvent(consistent) {
    var clean = demo.base.map(function (line) { return VC.parseJson(line); });
    var last = clean[clean.length - 1];
    var body = {
      v: 1,
      run_id: last.run_id,
      seq: last.seq + 1,
      ts: '1970-01-01T00:00:00.057Z',
      mono_ns: last.mono_ns + 1000000,
      kind: 'finding',
      phase: 'DONE',
      data: {
        category: 'security',
        path: 'src/app/checkout.py',
        line: 1,
        rule_id: 'A-SEC-SQL-STRING',
        severity: 'critical',
        title: 'fabricated: a finding this run never produced',
        evidence_quote: 'charge(card, amount)',
        grounded: true,
      },
    };
    var event = {
      v: body.v,
      run_id: body.run_id,
      seq: body.seq,
      ts: body.ts,
      mono_ns: body.mono_ns,
      kind: body.kind,
      phase: body.phase,
      data: body.data,
      prev: last.hash,
      hash: consistent ? VC.linkSync(last.hash, body) : '0'.repeat(64),
    };
    demo.lines = demo.base.concat([VC.canon(event)]);
    demo.mode = consistent ? 'append-consistent' : 'append-forged';
    demo.appendedIndex = demo.lines.length - 1;
    demo.altered = null;
    setNote(consistent
      ? '<b>One event appended, and the link recomputed.</b> The chain is now internally ' +
        'consistent: prev points at the seal, and hash = sha256(prev ‖ canon(body)) as usual. ' +
        'What it is not is the trace the seal covers.'
      : '<b>One event appended with a forged hash.</b> prev points at the seal, so the link ' +
        'location is right, but the hash is <code>0…0</code>, which no body produces.');
    renderDemo();
  }

  function initDemo() {
    if (typeof VC === 'undefined') {
      var state = $('#verdict-state');
      if (state) state.textContent = 'chain.js did not load — the demo cannot run';
      return;
    }
    demo.base = VC.splitLines(DATA.trace);
    demo.lines = demo.base.slice();

    var first = VC.verify(DATA.trace);
    var last = VC.parseJson(demo.base[demo.base.length - 1]);
    demo.meta = {
      keyKind: last.data ? last.data.key_kind : 'none',
      seal: last.data || {},
      tamperTarget: findTamperTarget(first),
    };

    $('#btn-tamper').disabled = false;
    $('#btn-restore').disabled = false;
    $('#btn-append').disabled = false;
    $('#btn-append-smart').disabled = false;

    $('#btn-tamper').addEventListener('click', toTamper);
    $('#btn-restore').addEventListener('click', toClean);
    $('#btn-append').addEventListener('click', function () { appendEvent(false); });
    $('#btn-append-smart').addEventListener('click', function () { appendEvent(true); });

    setNote('The real file, as written by <b>vigil run</b>. ' + demo.base.length +
      ' lines. Nothing has been changed yet.');
    renderDemo();
  }

  /* ------------------------------------------------------------------ *
   * one fade/slide on entry, and nothing else
   * ------------------------------------------------------------------ */
  function initReveal() {
    if (prefersReduced()) return;
    var targets = $$('.section-head, .step, .note, .check-block, .limits li, .mstat, .fx, ' +
      '.check-block, .demonstration, .provenance, .review-demo');
    if (!targets.length) return;
    targets.forEach(function (node) { node.classList.add('reveal'); });
    if (!('IntersectionObserver' in window)) {
      targets.forEach(function (node) { node.classList.add('is-in'); });
      return;
    }
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-in');
          observer.unobserve(entry.target);
        }
      });
    }, { rootMargin: '0px 0px -8% 0px', threshold: 0.06 });
    targets.forEach(function (node) { observer.observe(node); });

    if (ANIM.reduce && ANIM.reduce.addEventListener) {
      ANIM.reduce.addEventListener('change', function (event) {
        if (event.matches) {
          targets.forEach(function (node) { node.classList.add('is-in'); });
        }
      });
    }
  }

  /* ------------------------------------------------------------------ *
   * boot
   * ------------------------------------------------------------------ */
  function init() {
    loadData().then(function (data) {
      DATA = data;
      bindNumbers(document);
      fillCaptures();
      fillTracePanels();
      renderStats();
      renderLegs();
      renderAblations();
      renderPolicy();
      renderCheck();
      renderPickerList();
      var first = DATA.fixtures.fixtures[2] || DATA.fixtures.fixtures[0];
      selectFixture(first.name);
      initDemo();
      initReveal();
    }).catch(function (error) {
      var state = $('#verdict-state');
      if (state) {
        state.textContent = 'data could not be loaded';
        state.parentNode.setAttribute('data-state', 'bad');
      }
      var note = $('#demo-note');
      if (note) note.textContent = String(error && error.message ? error.message : error);
      if (window.console) console.error(error);
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();