// Runs the settings page's inline script against a minimal DOM stub.
//
// Usage: node settings_page_harness.js PAGE.html STEPS.js
//
// STEPS.js is the body of an async function receiving `ctx` (see below); its
// return value is printed as JSON.  Used by tests/test_settings_ui.py.
"use strict";

const fs = require("fs");

const [pagePath, stepsPath] = process.argv.slice(2);
const page = fs.readFileSync(pagePath, "utf8");
const configJson = page.match(
  /<script type="application\/json" id="config-data">([\s\S]*?)<\/script>/,
)[1];
const pageScript = page.match(/<script>([\s\S]*?)<\/script>/)[1];

const elements = new Map();
function element(id) {
  if (!elements.has(id)) {
    elements.set(id, {
      id, value: "", checked: false, disabled: false,
      innerHTML: "", textContent: "", className: "",
      listeners: {},
      addEventListener(type, listener) {
        (this.listeners[type] = this.listeners[type] || []).push(listener);
      },
    });
  }
  return elements.get(id);
}
element("config-data").textContent = configJson;

const requests = [];
globalThis.window = globalThis;
globalThis.document = { getElementById: element, querySelectorAll: () => [] };
globalThis.fetch = (url, options = {}) => {
  const body = options.body ? JSON.parse(options.body) : null;
  requests.push({ url, method: options.method || "GET", body });
  // The real PUT /api/v1/config answers with the saved config.
  const answer = body ? { config: body } : { name: "Product name" };
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(answer) });
};
// Toasts hide themselves after a few seconds; don't keep the process alive.
const realSetTimeout = setTimeout;
globalThis.setTimeout = (callback, ms) => realSetTimeout(callback, ms).unref();

const ctx = {
  element,
  requests,
  /** Dispatch a DOM event to the listeners registered on element *id*. */
  fire(id, type, event = {}) {
    for (const listener of element(id).listeners[type] || []) {
      listener({ preventDefault() {}, ...event });
    }
  },
  /** Click the remove "×" of chip *index* in the chip container *id*. */
  clickChip(id, indexAttribute, index) {
    const remove = { getAttribute: (name) => (name === indexAttribute ? String(index) : null) };
    ctx.fire(id, "click", { target: { closest: () => remove } });
  },
  /** Let pending fetch promise chains settle. */
  async flush() {
    for (let i = 0; i < 10; i++) await new Promise((resolve) => setImmediate(resolve));
  },
};

new Function(pageScript)();

const steps = fs.readFileSync(stepsPath, "utf8");
new Function("ctx", `return (async () => {\n${steps}\n})();`)(ctx)
  .then((result) => process.stdout.write(JSON.stringify(result === undefined ? null : result)))
  .catch((error) => {
    process.stderr.write(String(error && error.stack ? error.stack : error));
    process.exitCode = 1;
  });
