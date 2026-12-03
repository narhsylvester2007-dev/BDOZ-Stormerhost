const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '..', 'templates', '_christmas_music.html'), 'utf8');
const script = template.match(/<script>([\s\S]*?)<\/script>/)[1];

function openWidget(storage, blocked = false, musicName = 'Christmas music') {
    const listeners = {};
    const buttonListeners = {};
    const status = { textContent: '' };
    const classes = new Set();
    const button = {
        disabled: false,
        classList: { toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); } },
        setAttribute(name, value) { this[name] = value; },
        addEventListener(name, callback) { buttonListeners[name] = callback; },
        click() { buttonListeners.click(); },
    };
    const audio = {
        paused: true,
        calls: 0,
        blocked,
        addEventListener(name, callback) { listeners[name] = callback; },
        play() {
            this.calls++;
            if (this.blocked) {
                const error = new Error('blocked');
                error.name = 'NotAllowedError';
                return Promise.reject(error);
            }
            this.paused = false;
            listeners.play();
            return Promise.resolve();
        },
        pause() { this.paused = true; listeners.pause(); },
    };
    const elements = { audio, button, '.christmas-music-status': status };
    const document = { querySelector: () => ({ dataset: { musicName }, querySelector: (selector) => elements[selector] }) };
    vm.runInNewContext(script, { document, localStorage: storage });
    return { audio, button, status, classes };
}

function storage() {
    const values = new Map();
    return { getItem: (key) => values.has(key) ? values.get(key) : null, setItem: (key, next) => { values.set(key, next); } };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

test('plays by default and remembers an explicit pause across pages', async () => {
    const preferences = storage();
    const first = openWidget(preferences);
    await settle();
    assert.equal(first.audio.calls, 1);
    assert.equal(first.button['aria-label'], 'Pause Christmas music');
    assert.equal(first.classes.has('is-playing'), true);
    first.button.click();
    assert.equal(first.audio.paused, true);
    assert.equal(first.classes.has('is-playing'), false);
    assert.equal(first.button['aria-label'], 'Play Christmas music');
    const next = openWidget(preferences);
    await settle();
    assert.equal(next.audio.calls, 0);
    next.button.click();
    await settle();
    assert.equal(next.audio.calls, 1);
    assert.equal(openWidget(preferences).audio.calls, 1);
});

test('shows an actionable message when the browser blocks autoplay', async () => {
    const widget = openWidget(storage(), true);
    await settle();
    assert.match(widget.status.textContent, /blocked automatic playback/);
    assert.equal(widget.button.disabled, false);
    assert.equal(widget.button['aria-label'], 'Play Christmas music');
    widget.audio.blocked = false;
    widget.button.click();
    await settle();
    assert.equal(widget.audio.calls, 2);
    assert.equal(widget.button['aria-label'], 'Pause Christmas music');
    assert.equal(widget.status.textContent, '');
});

test('reports unavailable browser storage while still attempting playback', async () => {
    const widget = openWidget({
        getItem() { throw new Error('denied'); },
        setItem() { throw new Error('denied'); },
    });
    await settle();
    assert.equal(widget.audio.calls, 1);
    assert.match(widget.status.textContent, /could not be loaded/);
    widget.button.click();
    assert.match(widget.status.textContent, /could not be saved/);
});

test('pause choice persists across different seasonal tracks', async () => {
    const preferences = storage();
    preferences.setItem('bdoz_seasonal_music_volume', '12');
    const christmas = openWidget(preferences);
    await settle();
    assert.equal(christmas.audio.volume, 0.35);
    christmas.button.click();
    const celebration = openWidget(preferences, false, 'celebration music');
    await settle();
    assert.equal(celebration.audio.calls, 0);
    assert.equal(celebration.audio.volume, 0.35);
    celebration.button.click();
    await settle();
    assert.equal(celebration.button['aria-label'], 'Pause celebration music');
});
