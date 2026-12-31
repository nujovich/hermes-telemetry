/**
 * dashboard/plugin_bundle.test.js — where the Hermes dashboard bundle gets Chart.js.
 * Runnable: node --test dashboard/plugin_bundle.test.js (no deps, stdlib only)
 *
 * Runs the SHIPPED dist/index.js in a vm with a minimal stand-in for the Hermes
 * shell: the SDK globals and the classic <script> tag that loads the bundle.
 */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const dir = import.meta.dirname;
const bundleSrc = fs.readFileSync(path.join(dir, 'dist', 'index.js'), 'utf8');

/** Load the bundle as the shell does and mount the analytics:bottom chart. */
function mountChart(bundleUrl) {
  const scripts = [];
  const stateUpdates = [];
  const slots = {};
  const document = {
    currentScript: bundleUrl ? { src: bundleUrl } : null,
    createElement: () => ({}),
    head: { appendChild: (el) => scripts.push(el) },
  };
  const window = {
    __HERMES_PLUGIN_SDK__: {
      React: { createElement: (type, props, ...children) => ({ type, props, children }) },
      components: {},
      hooks: {
        useState: (initial) => [initial, (value) => stateUpdates.push(value)],
        useEffect: (effect) => { effect(); },
        useRef: (current) => ({ current }),
      },
      fetchJSON: async () => ({ daily_cost: [] }),
    },
    __HERMES_PLUGINS__: {
      register() {},
      registerSlot: (_plugin, slot, component) => { slots[slot] = component; },
    },
  };
  vm.runInNewContext(bundleSrc, { window, document, console, URL }, { filename: 'index.js' });
  // Browsers reset currentScript once the script has run; effects run later.
  document.currentScript = null;
  slots['analytics:bottom']();
  return { scripts, stateUpdates };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

describe('Chart.js in the Hermes dashboard bundle', () => {
  const layouts = {
    'default mount': 'http://127.0.0.1:9119/dashboard-plugins/hermes-telemetry/',
    'base path and profile scope':
      'https://example.test/hermes/dashboard-plugins/@work/hermes-telemetry/',
  };
  for (const [name, root] of Object.entries(layouts)) {
    it(`loads the vendored copy next to the bundle (${name})`, () => {
      const { scripts } = mountChart(`${root}dist/index.js`);
      assert.deepEqual(scripts.map((s) => s.src), [`${root}vendor/chart.umd.min.js`]);
    });
  }

  it('ships the vendored copy it points at', () => {
    assert.ok(fs.existsSync(path.join(dir, 'vendor', 'chart.umd.min.js')));
  });

  it('degrades to the text notice, with no remote retry, when the copy fails to load', async () => {
    const { scripts, stateUpdates } = mountChart(`${layouts['default mount']}dist/index.js`);
    scripts[0].onerror();
    await settle();
    assert.equal(scripts.length, 1);
    assert.deepEqual(stateUpdates, [true]);
  });

  it('degrades to the text notice when the bundle URL is unknown', async () => {
    const { scripts, stateUpdates } = mountChart(null);
    await settle();
    assert.equal(scripts.length, 0);
    assert.deepEqual(stateUpdates, [true]);
  });

  it('contains no absolute URL, so it cannot request a third-party host', () => {
    assert.deepEqual(bundleSrc.match(/https?:\/\/[^\s"'`]+/g) ?? [], []);
  });
});
