// -*- coding: utf-8 -*-
// Чистые функции вкладки «Аудио и видео». Запуск: node --test tests/frontend
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const AudioTab = require(path.resolve(__dirname, '../../web/audio.js'));

test('formatDuration: мм:сс и ч:мм:сс', () => {
    assert.equal(AudioTab.formatDuration(0), '00:00');
    assert.equal(AudioTab.formatDuration(61000), '01:01');
    assert.equal(AudioTab.formatDuration(59999), '00:59');
    assert.equal(AudioTab.formatDuration(3600000 + 125000), '1:02:05');
    assert.equal(AudioTab.formatDuration(-5), '00:00');
    assert.equal(AudioTab.formatDuration(null), '00:00');
    assert.equal(AudioTab.formatDuration('abc'), '00:00');
});

test('метки статусов по 9.2', () => {
    assert.equal(AudioTab.statusLabel({ status: 'queued' }), 'В очереди');
    assert.equal(AudioTab.statusLabel({ status: 'preparing' }), 'Подготовка звука');
    assert.equal(AudioTab.statusLabel({ status: 'recognizing' }), 'Распознавание речи');
    assert.equal(AudioTab.statusLabel({ status: 'recognizing', stage_label: 'Разделение по говорящим' }),
        'Разделение по говорящим');
    assert.equal(AudioTab.statusLabel({ status: 'waiting' }), 'Ожидает завершения обезличивания документов');
    assert.equal(AudioTab.statusLabel({ status: 'analyzing' }), 'Поиск персональных данных');
    assert.equal(AudioTab.statusLabel({ status: 'writing' }), 'Сохранение результата');
    assert.equal(AudioTab.statusLabel({ status: 'writing', stage_label: 'Замена участков звука' }),
        'Замена участков звука');
    assert.equal(AudioTab.statusLabel({ status: 'done' }), 'Готово');
    assert.equal(AudioTab.statusLabel({ status: 'cancelled' }), 'Отменено');
    assert.equal(AudioTab.statusLabel({ status: 'error', error: { code: 'E_NO_AUDIO', message: 'Текст бэкенда.' } }),
        'Текст бэкенда.');
    assert.equal(AudioTab.statusLabel({ status: 'error', error: { code: 'E_NO_AUDIO' } }),
        'В файле нет звуковой дорожки.');
    assert.equal(AudioTab.statusLabel({ status: 'error' }), 'Внутренняя ошибка. Подробности в журнале.');
});

test('errorMessage: коды и причины', () => {
    assert.equal(AudioTab.errorMessage('E_ASSETS', 'media_foundation').startsWith('В этой редакции Windows'), true);
    assert.equal(AudioTab.errorMessage('E_ASSETS', 'non_ascii_path').startsWith('Путь к временной папке'), true);
    assert.equal(AudioTab.errorMessage('E_ASSETS'), 'Компоненты распознавания не найдены. Переустановите приложение.');
    assert.equal(AudioTab.errorMessage('E_USAGE'), AudioTab.errorMessage('E_INTERNAL'));
    assert.equal(AudioTab.errorMessage('E_CANCELLED'), 'Отменено.');
    assert.equal(AudioTab.errorMessage('E_NEIZVESTNO'), 'Внутренняя ошибка. Подробности в журнале.');
});

test('normalizeState: устойчив к мусору и обрезает до 50 завершённых', () => {
    assert.deepEqual(AudioTab.normalizeState(null), { running: null, jobs: [] });
    assert.deepEqual(AudioTab.normalizeState({ jobs: 'x' }), { running: null, jobs: [] });
    const s = AudioTab.normalizeState({ running: 'j2', jobs: [{ id: 'j1', status: 'done', files: ['a.docx', 5] }, 7, { id: 'j2' }] });
    assert.equal(s.running, 'j2');
    assert.equal(s.jobs.length, 2);
    assert.deepEqual(s.jobs[0].files, ['a.docx']);
    assert.equal(s.jobs[1].status, 'queued');
    assert.deepEqual(s.jobs[1].warnings, []);
    assert.equal(s.jobs[1].error, null);
});

test('progressInfo: процент, неопределённая полоса, границы', () => {
    assert.deepEqual(AudioTab.progressInfo({ status: 'recognizing', percent: 37, indeterminate: false }),
        { indeterminate: false, percent: 37 });
    assert.deepEqual(AudioTab.progressInfo({ status: 'recognizing', percent: 37, indeterminate: true }),
        { indeterminate: true, percent: null });
    assert.equal(AudioTab.progressInfo({ status: 'recognizing', percent: 250 }).percent, 100);
    assert.equal(AudioTab.progressInfo({ status: 'recognizing', percent: -3 }).percent, 0);
    assert.equal(AudioTab.progressInfo({ status: 'preparing', percent: null }).indeterminate, true);
    assert.equal(AudioTab.progressInfo({ status: 'done', percent: null }).percent, 100);
});

test('canCancel / isFinished', () => {
    for (const st of ['queued', 'preparing', 'recognizing', 'waiting', 'analyzing', 'writing']) {
        assert.equal(AudioTab.canCancel({ status: st }), true, st);
    }
    for (const st of ['done', 'error', 'cancelled']) {
        assert.equal(AudioTab.canCancel({ status: st }), false, st);
        assert.equal(AudioTab.isFinished({ status: st }), true, st);
    }
});

test('validateNames: пустые, длина, дубликаты (с учётом имён по умолчанию)', () => {
    const speakers = [
        { index: 0, name: 'Говорящий 1', default: 'Говорящий 1' },
        { index: 1, name: 'Говорящий 2', default: 'Говорящий 2' },
    ];
    assert.equal(AudioTab.validateNames({ 0: 'Анна', 1: 'Борис' }, speakers).ok, true);
    assert.equal(AudioTab.validateNames({ 0: 'Анна', 1: '' }, speakers).ok, true);
    const dup = AudioTab.validateNames({ 0: 'Анна', 1: ' анна ' }, speakers);
    assert.equal(dup.ok, false);
    assert.equal(dup.message, 'Имена участников должны быть разными и не длиннее 80 символов.');
    assert.deepEqual(dup.indexes.sort(), ['0', '1']);
    const long = AudioTab.validateNames({ 0: 'я'.repeat(81), 1: '' }, speakers);
    assert.equal(long.ok, false);
    assert.deepEqual(long.indexes, ['0']);
    assert.equal(AudioTab.validateNames({ 0: 'я'.repeat(80), 1: '' }, speakers).ok, true);
    // Имя, совпадающее с именем по умолчанию другого участника, — дубликат.
    assert.equal(AudioTab.validateNames({ 0: 'Говорящий 2', 1: '' }, speakers).ok, false);
});

test('namesPayload: ключи-строки, обрезка пробелов', () => {
    assert.deepEqual(AudioTab.namesPayload({ 0: '  Анна ', 1: '' }), { '0': 'Анна', '1': '' });
});

test('опции: значения по умолчанию, нормализация, хотя бы один формат', () => {
    const d = AudioTab.defaultOptions();
    assert.deepEqual(d, { mode: 'text', formats: { docx: true, md: true, txt: false }, decoder: true,
        report: { md: true, txt: false } });
    assert.equal(AudioTab.normalizeOptions({ mode: 'zzz' }).mode, 'text');
    assert.equal(AudioTab.normalizeOptions({ mode: 'audio' }).mode, 'audio');
    assert.equal(AudioTab.normalizeOptions({ formats: { docx: false } }).formats.md, true);
    assert.equal(AudioTab.optionsError(AudioTab.normalizeOptions({ formats: { docx: false, md: false, txt: false } })),
        'Выберите хотя бы один формат.');
    assert.equal(AudioTab.optionsError(d), null);
    assert.equal(AudioTab.optionsError(AudioTab.normalizeOptions({ mode: 'audio', formats: { docx: false, md: false, txt: false } })), null);
});

test('load/saveOptions через подставное хранилище, битый JSON игнорируется', () => {
    const store = {};
    const storage = { getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } };
    assert.deepEqual(AudioTab.loadOptions(storage), AudioTab.defaultOptions());
    AudioTab.saveOptions(storage, AudioTab.normalizeOptions({ mode: 'audio', decoder: false }));
    const loaded = AudioTab.loadOptions(storage);
    assert.equal(loaded.mode, 'audio');
    assert.equal(loaded.decoder, false);
    store['docxdodyr.audio.options'] = '{не json';
    assert.deepEqual(AudioTab.loadOptions(storage), AudioTab.defaultOptions());
    assert.deepEqual(AudioTab.loadOptions(null), AudioTab.defaultOptions());
});

test('modeNote: предупреждение о видео только в режиме «Аудио»', () => {
    assert.equal(AudioTab.modeNote('audio'), 'Из видео будет сохранена только звуковая дорожка (WAV).');
    assert.equal(AudioTab.modeNote('text'), '');
});

test('escapeHtml', () => {
    assert.equal(AudioTab.escapeHtml('<a href="x">&\'</a>'), '&lt;a href=&quot;x&quot;&gt;&amp;&#39;&lt;/a&gt;');
});

test('renderJobCard: прогрессбар с aria-valuenow, имя экранируется, кнопки по состоянию', () => {
    const html = AudioTab.renderJobCard({ id: 'j1', name: '<b>Запись</b>.m4a', mode: 'text', status: 'recognizing',
        stage_label: 'Распознавание речи', percent: 37, indeterminate: false, warnings: ['Предупреждение'],
        error: null, result_id: null, files: [] });
    assert.match(html, /role="progressbar"/);
    assert.match(html, /aria-valuenow="37"/);
    assert.ok(!html.includes('<b>Запись'));
    assert.match(html, /&lt;b&gt;Запись/);
    assert.match(html, /data-audio-cancel="j1"/);
    assert.match(html, /Предупреждение/);
    const indet = AudioTab.renderJobCard({ id: 'j2', name: 'a.wav', mode: 'audio', status: 'preparing', percent: null,
        indeterminate: true, warnings: [], files: [] });
    assert.ok(!/aria-valuenow/.test(indet));
    const done = AudioTab.renderJobCard({ id: 'j3', name: 'a.wav', mode: 'text', status: 'done', percent: 100,
        warnings: [], files: ['a.docx', 'a.audio.json'], result_id: 'r1' });
    assert.match(done, /a\.docx/);
    assert.match(done, /data-audio-reveal="r1"/);
    assert.ok(!/data-audio-cancel/.test(done));
});
