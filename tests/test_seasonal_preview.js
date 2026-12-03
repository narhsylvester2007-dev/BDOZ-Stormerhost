const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '..', 'templates', '_seasonal_controls.html'), 'utf8');
const script = template.match(/<script>([\s\S]*?)<\/script>/)[1];

test('preview updates the theme and displays custom text without HTML interpretation', () => {
    const handlers = {};
    const theme = { value: 'off', addEventListener: (event, fn) => { handlers[event] = fn; } };
    const greeting = { value: '', addEventListener: (event, fn) => { handlers[event] = fn; } };
    const title = {};
    const message = {};
    const preview = { dataset: {}, querySelector: (selector) => selector === 'strong' ? title : message };
    const fields = { '[name="theme"]': theme, '[name="greeting"]': greeting, '.seasonal-preview': preview };
    vm.runInNewContext(script, { document: { currentScript: { parentElement: { querySelector: (selector) => fields[selector] } } } });
    assert.equal(title.textContent, 'Seasonal theme off');
    theme.value = 'new_year';
    handlers.change();
    assert.equal(preview.dataset.theme, 'new_year');
    assert.equal(title.textContent, 'Happy New Year!');
    greeting.value = '<img src=x onerror=alert(1)>';
    handlers.input();
    assert.equal(message.textContent, greeting.value);
});

test('storefront preview updates its colours and layout', () => {
    const listeners = {};
    function field(name, value) {
        return { value, addEventListener: (event, fn) => { listeners[name + event] = fn; } };
    }
    const theme = field('theme', 'christmas');
    const greeting = field('greeting', '');
    const color = field('color', '#123456');
    const accent = field('accent', '#fedcba');
    const design = field('design', 'glow');
    const title = {};
    const message = {};
    const styles = {};
    const preview = {
        dataset: {},
        style: { setProperty: (name, value) => { styles[name] = value; } },
        querySelector: (selector) => selector === 'strong' ? title : message,
    };
    const fields = {
        '[name="theme"]': theme, '[name="greeting"]': greeting,
        '[name="seasonal_color"]': color, '[name="seasonal_accent"]': accent,
        '[name="seasonal_design"]': design, '.seasonal-preview': preview,
    };
    vm.runInNewContext(script, { document: { currentScript: { parentElement: { querySelector: (selector) => fields[selector] } } } });
    assert.equal(styles['--seasonal-color'], '#123456');
    assert.equal(styles['--seasonal-accent'], '#fedcba');
    color.value = '#abcdef';
    listeners.colorinput();
    design.value = 'centered';
    listeners.designchange();
    assert.equal(styles['--seasonal-color'], '#abcdef');
    assert.equal(preview.dataset.design, 'centered');
});
