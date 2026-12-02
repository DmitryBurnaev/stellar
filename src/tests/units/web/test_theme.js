const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

const source = fs.readFileSync("src/static/js/theme.js", "utf8");

function page(saved = null, dark = true, storageFails = false) {
    const callbacks = {};
    const select = { value: "", addEventListener: (name, fn) => { callbacks.select = fn; } };
    const button = {
        setAttribute: (name, value) => { button[name] = value; },
        addEventListener: (name, fn) => { callbacks.toggle = fn; },
    };
    const media = { matches: dark, addEventListener: (name, fn) => { callbacks.system = fn; } };
    const data = { value: saved };
    const storage = {
        getItem: () => { if (storageFails) throw Error(); return data.value; },
        setItem: (key, value) => { if (storageFails) throw Error(); data.value = value; },
        removeItem: () => { if (storageFails) throw Error(); data.value = null; },
    };
    const document = {
        documentElement: { dataset: {} },
        querySelectorAll: (selector) => selector === "[data-theme-toggle]" ? [button] : [select],
        addEventListener: (name, fn) => { callbacks.ready = fn; },
    };
    const window = {
        localStorage: storage,
        matchMedia: () => media,
        addEventListener: (name, fn) => { callbacks.storage = fn; },
    };
    vm.runInNewContext(source, {document, window});
    callbacks.ready();
    return { callbacks, data, document, media, select, button };
}

test("preference persists, overrides the system and can return to system mode", () => {
    const p = page();
    assert.equal(p.document.documentElement.dataset.bsTheme, "dark");
    p.select.value = "light";
    p.callbacks.select();
    assert.equal(p.data.value, "light");
    p.media.matches = false;
    p.callbacks.system();
    p.media.matches = true;
    p.callbacks.system();
    assert.equal(p.document.documentElement.dataset.bsTheme, "light");
    assert.equal(page(p.data.value).select.value, "light");
    p.select.value = "system";
    p.callbacks.select();
    assert.equal(p.data.value, null);
    assert.equal(p.document.documentElement.dataset.bsTheme, "dark");
});

test("storage events synchronize tabs and blocked storage does not prevent choosing", () => {
    const p = page();
    p.callbacks.storage({key: "stellar-theme", newValue: "light"});
    assert.equal(p.select.value, "light");
    const blocked = page(null, false, true);
    blocked.select.value = "dark";
    blocked.callbacks.select();
    assert.equal(blocked.document.documentElement.dataset.bsTheme, "dark");
});

test("sidebar button switches themes and updates its accessible label", () => {
    const p = page(null, false);
    assert.equal(p.button["aria-label"], "Switch to dark theme");
    p.callbacks.toggle();
    assert.equal(p.data.value, "dark");
    assert.equal(p.button["aria-label"], "Switch to light theme");
    p.callbacks.toggle();
    assert.equal(p.data.value, "light");
    assert.equal(p.document.documentElement.dataset.bsTheme, "light");
});
