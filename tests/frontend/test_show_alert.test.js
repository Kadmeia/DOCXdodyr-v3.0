// -*- coding: utf-8 -*-
// showAlert не должен открывать alert() раньше, чем страница перерисуется:
// иначе под сообщением остаётся окно прогресса, скрытое прямо перед вызовом.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.resolve(__dirname, '../../web/script.js'), 'utf8');

function extractShowAlert() {
    const start = source.indexOf('window.showAlert = function');
    assert.notEqual(start, -1, 'showAlert не найден в script.js');
    const end = source.indexOf('\n};\n', start);
    return source.slice(start, end + 3);
}

test('showAlert ждёт перерисовки перед alert()', () => {
    const calls = [];
    const frames = [];
    const timers = [];
    const sandbox = {
        window: {},
        alert: (msg) => calls.push(msg),
        requestAnimationFrame: (fn) => frames.push(fn),
        setTimeout: (fn) => timers.push(fn),
    };
    vm.runInNewContext(extractShowAlert(), sandbox);

    sandbox.window.showAlert('Восстановлено: 1; ошибок: 0');
    assert.deepEqual(calls, [], 'alert() вызван до перерисовки');

    frames.splice(0).forEach((fn) => fn());
    assert.deepEqual(calls, [], 'alert() вызван внутри кадра, до отрисовки');

    timers.splice(0).forEach((fn) => fn());
    assert.deepEqual(calls, ['Восстановлено: 1; ошибок: 0']);
});

test('showAlert работает и без requestAnimationFrame', () => {
    const calls = [];
    const timers = [];
    const sandbox = { window: {}, alert: (msg) => calls.push(msg), setTimeout: (fn) => timers.push(fn) };
    vm.runInNewContext(extractShowAlert(), sandbox);
    sandbox.window.showAlert('x');
    timers.splice(0).forEach((fn) => fn());
    assert.deepEqual(calls, ['x']);
});
