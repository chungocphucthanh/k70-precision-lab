'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const MODULE_DIR = path.join(ROOT, 'module', 'k70p_runtime');
const APP_JS_PATH = path.join(MODULE_DIR, 'webroot', 'app.js');
const PROFILES_PATH = path.join(MODULE_DIR, 'data', 'profiles.json');
const MODULE_PROP_PATH = path.join(MODULE_DIR, 'module.prop');

const appSource = fs.readFileSync(APP_JS_PATH, 'utf8');
const app = require(APP_JS_PATH);

let passed = 0;
const tests = [];

function test(name, fn) {
  tests.push({ name, fn });
}

function getCallbackNames() {
  return Object.keys(globalThis).filter((k) => k.startsWith('__k70p_cb_'));
}

test('module ID parity across app.js, module.prop, and profiles.json', async () => {
  assert.strictEqual(app.MODULE_ID, 'k70p_runtime');
  const prop = fs.readFileSync(MODULE_PROP_PATH, 'utf8');
  assert.ok(prop.includes('id=k70p_runtime'));
  const profiles = JSON.parse(fs.readFileSync(PROFILES_PATH, 'utf8'));
  assert.strictEqual(profiles.module_id, 'k70p_runtime');
});

test('app.js static shell safety: no .join("; "), no do;/then;, uses sh "$d/..." and immediate exit 0', async () => {
  assert.ok(!appSource.includes(".join('; ')"));
  assert.ok(!appSource.includes('.join("; ")'));
  assert.ok(!appSource.includes('do;'));
  assert.ok(!appSource.includes('then;'));
  assert.ok(!appSource.includes('<<'));
  assert.ok(!/\$\{[^}]*\|[^}]*\}/.test(appSource));

  const modCmd = app.buildModuleCmd('action.sh', 'set-mode auto');
  assert.ok(modCmd.includes('/data/adb/modules/k70p_runtime'));
  assert.ok(modCmd.includes('/data/adb/ap/modules/k70p_runtime'));
  assert.ok(modCmd.includes('sh "$d/action.sh" set-mode auto'));
  assert.ok(modCmd.includes('\n    exit 0\n'));
  assert.ok(!modCmd.includes('do;') && !modCmd.includes('then;'));

  const readCmd = app.buildReadDataCmd('data/runtime_state.json');
  assert.ok(readCmd.includes('cat "$d/data/runtime_state.json"'));
  assert.ok(readCmd.includes('\n    exit 0\n'));
});

test('ksuExec enforces 3-arg signature and cleans up callback on success', async () => {
  const recorded = [];
  globalThis.ksu = {
    exec(cmd, optsJson, cbName) {
      recorded.push({ cmd, optsJson, cbName, argCount: arguments.length });
      assert.strictEqual(typeof cmd, 'string');
      assert.strictEqual(typeof optsJson, 'string');
      assert.deepStrictEqual(JSON.parse(optsJson), { cwd: '/data/adb' });
      assert.strictEqual(typeof globalThis[cbName], 'function');
      setImmediate(() => {
        globalThis[cbName](0, '{"ok":true}', '');
      });
    }
  };

  const res = await app.ksuExec('echo ok', { cwd: '/data/adb' }, 1000);
  assert.strictEqual(res.errno, 0);
  assert.strictEqual(res.stdout, '{"ok":true}');
  assert.strictEqual(recorded.length, 1);
  assert.strictEqual(recorded[0].argCount, 3);
  assert.strictEqual(getCallbackNames().length, 0);
  delete globalThis.ksu;
});

test('ksuExec cleans up callback on non-zero errno rejection', async () => {
  globalThis.ksu = {
    exec(cmd, optsJson, cbName) {
      assert.strictEqual(typeof globalThis[cbName], 'function');
      setImmediate(() => {
        globalThis[cbName](1, '', 'permission denied');
      });
    }
  };

  await assert.rejects(() => app.ksuExec('bad cmd', {}, 1000), /permission denied/);
  assert.strictEqual(getCallbackNames().length, 0);
  delete globalThis.ksu;
});

test('ksuExec cleans up callback on synchronous throw', async () => {
  globalThis.ksu = {
    exec() {
      throw new Error('bridge crashed');
    }
  };

  await assert.rejects(() => app.ksuExec('boom', {}, 1000), /bridge crashed/);
  assert.strictEqual(getCallbackNames().length, 0);
  delete globalThis.ksu;
});

test('ksuExec cleans up callback on timeout', async () => {
  globalThis.ksu = {
    exec(cmd, optsJson, cbName) {
      assert.strictEqual(typeof globalThis[cbName], 'function');
      // Intentionally never invoke callback
    }
  };

  await assert.rejects(() => app.ksuExec('hang', {}, 40), /timeout after 40ms/);
  assert.strictEqual(getCallbackNames().length, 0);
  delete globalThis.ksu;
});

test('setMode, resetStock, addGame, removeGame invoke exact action.sh subcommands and validate inputs', async () => {
  const cmds = [];
  globalThis.ksu = {
    exec(cmd, optsJson, cbName) {
      cmds.push(cmd);
      setImmediate(() => globalThis[cbName](0, 'ok', ''));
    }
  };

  await app.setMode('tec_cooler');
  assert.ok(cmds[0].includes('sh "$d/action.sh" set-mode tec_cooler'));

  await app.resetStock();
  assert.ok(cmds[1].includes('sh "$d/action.sh" reset-stock'));

  await app.addGame('com.kurogame.wutheringwaves');
  assert.ok(cmds[2].includes('sh "$d/action.sh" add-game com.kurogame.wutheringwaves'));

  await app.removeGame('com.miHoYo.GenshinImpact');
  assert.ok(cmds[3].includes('sh "$d/action.sh" remove-game com.miHoYo.GenshinImpact'));

  await assert.rejects(() => app.setMode('invalid_mode'), /Invalid mode/);
  await assert.rejects(() => app.addGame('com.bad;rm -rf /'), /Invalid package name/);
  await assert.rejects(() => app.removeGame('notapkg'), /Invalid package name/);

  assert.strictEqual(getCallbackNames().length, 0);
  delete globalThis.ksu;
});

test('fetchRuntimeState and fetchProfiles parse JSON from ksu.exec stdout', async () => {
  const sampleState = {
    schema_version: '1.0.0',
    daemon_pid: 4242,
    timestamp: 1764088200,
    screen_on: true,
    active_mode: 'auto',
    foreground_pkg: 'com.miHoYo.GenshinImpact',
    is_game: true,
    active_stage: 'stage_1_sweetspot',
    t_batt_c: 41.3,
    t_skin_c: 40.1,
    t_soc_c: 69.4,
    last_error: null
  };
  const sampleProfiles = JSON.parse(fs.readFileSync(PROFILES_PATH, 'utf8'));

  globalThis.ksu = {
    exec(cmd, optsJson, cbName) {
      const payload = cmd.includes('runtime_state.json')
        ? JSON.stringify(sampleState)
        : JSON.stringify(sampleProfiles);
      setImmediate(() => globalThis[cbName](0, payload, ''));
    }
  };

  const state = await app.fetchRuntimeState();
  assert.strictEqual(state.daemon_pid, 4242);
  assert.strictEqual(state.active_stage, 'stage_1_sweetspot');

  const profiles = await app.fetchProfiles();
  assert.strictEqual(profiles.module_id, 'k70p_runtime');
  assert.ok(Array.isArray(profiles.game_packages));
  delete globalThis.ksu;
});

test('renderState and renderGames update mocked DOM elements cleanly', async () => {
  const elements = {};
  function makeEl(id, extra = {}) {
    const el = {
      id,
      textContent: '',
      innerHTML: '',
      value: '',
      children: [],
      className: '',
      attrs: {},
      listeners: {},
      classList: {
        _set: new Set(),
        add(c) { this._set.add(c); },
        remove(c) { this._set.delete(c); },
        contains(c) { return this._set.has(c); }
      },
      getAttribute(k) { return this.attrs[k] || null; },
      addEventListener(ev, fn) { this.listeners[ev] = fn; },
      appendChild(child) { this.children.push(child); }
    };
    Object.assign(el, extra);
    elements[id] = el;
    return el;
  }

  const modeBtns = ['auto', 'tec_cooler', 'cool', 'stock'].map((m) =>
    makeEl('mode_' + m, { attrs: { 'data-mode': m } })
  );
  [
    'active-mode-badge', 'daemon-dot', 'daemon-status-text', 'context-badge',
    'tel-fg-pkg', 'tel-stage', 'tel-tbatt', 'tel-tskin', 'tel-tsoc', 'tel-pid',
    'tel-error', 'game-packages-list', 'game-count-badge', 'toast-bar'
  ].forEach((id) => makeEl(id));

  globalThis.document = {
    getElementById(id) { return elements[id] || null; },
    querySelectorAll(sel) { return sel === '.mode-btn' ? modeBtns : []; },
    createElement(tag) { return makeEl('_dyn_' + tag + '_' + Math.random()); },
    addEventListener() {}
  };

  app.renderState({
    daemon_pid: 9001,
    screen_on: true,
    active_mode: 'tec_cooler',
    foreground_pkg: 'com.HoYoverse.Nap',
    is_game: true,
    active_stage: 'tec_cooler',
    t_batt_c: 42.5,
    t_skin_c: 39.2,
    t_soc_c: 71.0,
    last_error: null
  });

  assert.strictEqual(elements['active-mode-badge'].textContent, 'tec_cooler');
  assert.strictEqual(elements['context-badge'].textContent, 'GAME');
  assert.strictEqual(elements['tel-fg-pkg'].textContent, 'com.HoYoverse.Nap');
  assert.strictEqual(elements['tel-tbatt'].textContent, '42.5 °C');
  assert.strictEqual(elements['tel-pid'].textContent, '9001');
  assert.ok(modeBtns[1].classList.contains('active'));
  assert.ok(!modeBtns[0].classList.contains('active'));

  app.renderGames(['com.miHoYo.GenshinImpact', 'com.HoYoverse.Nap']);
  assert.strictEqual(elements['game-count-badge'].textContent, '2');
  assert.strictEqual(elements['game-packages-list'].children.length, 2);

  delete globalThis.document;
});

async function runAll() {
  for (const t of tests) {
    try {
      await t.fn();
      passed += 1;
      console.log(`PASS: ${t.name}`);
    } catch (err) {
      console.error(`FAIL: ${t.name}`);
      console.error(err);
      process.exitCode = 1;
    }
  }
  console.log(`\nSummary: ${passed}/${tests.length} tests passed`);
}

runAll();
