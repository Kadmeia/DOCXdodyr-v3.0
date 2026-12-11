// -*- coding: utf-8 -*-
// Чистые функции вкладки «Аудио». Запуск: node --test tests/frontend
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
    assert.equal(AudioTab.errorMessage('E_ASR_FAILED', 'access_violation').includes('C++ Runtime'), true);
    assert.equal(AudioTab.errorMessage('E_ASR_FAILED', 'dll_not_found').includes('Visual C++'), true);
    assert.equal(AudioTab.errorMessage('E_ASSETS'), 'Компоненты распознавания не найдены. Переустановите приложение.');
    assert.equal(AudioTab.errorMessage('E_USAGE'), AudioTab.errorMessage('E_INTERNAL'));
    assert.equal(AudioTab.errorMessage('E_CANCELLED'), 'Отменено.');
    assert.equal(AudioTab.errorMessage('E_NEIZVESTNO'), 'Внутренняя ошибка. Подробности в журнале.');
});

test('normalizeState: устойчив к мусору и обрезает до 50 завершённых', () => {
    assert.deepEqual(AudioTab.normalizeState(null), { running: null, jobs: [], folders: [] });
    assert.deepEqual(AudioTab.normalizeState({ jobs: 'x' }), { running: null, jobs: [], folders: [] });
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

test('папка: общий прогресс и сводка', () => {
    const folder = AudioTab.normalizeState({ folders: [{ id: 'f1', name: 'Записи', total: 4, done: 1, skipped: 1, errors: 1 }] }).folders[0];
    assert.deepEqual(AudioTab.folderProgress(folder), { finished: 3, percent: 75 });
    assert.equal(AudioTab.folderSummary(folder), 'Готово 2 из 4 · пропущено готовых: 1 · с ошибкой: 1');
    assert.equal(AudioTab.folderProgress({ total: 0, done: 0, skipped: 0, errors: 0, cancelled: 0 }).percent, 0);
});

const speaker = (index, name, named) => ({ index, default: 'Говорящий ' + (index + 1), name: named ? name : 'Говорящий ' + (index + 1), named, spoke_ms: 1000, turns: 1, snippets: [] });
const group = () => ({
    folder_id: 'f1', title: 'П', records: [
        { result_id: 'a', name: 'A', speakers: [speaker(0, 'Анна', true), speaker(1, '', false)] },
        { result_id: 'b', name: 'B', speakers: [speaker(0, '', false), speaker(1, '', false)] },
        { result_id: 'c', name: 'C', speakers: [speaker(0, '', false), speaker(1, 'Борис', true)] }
    ]
});

test('записи папки: подписана, не подписана, есть правки', () => {
    const g = group();
    assert.equal(AudioTab.recordStatus(g.records[0], {}), 'unsigned');
    assert.equal(AudioTab.recordStatus(g.records[1], { b: { 0: 'Олег' } }), 'dirty');
    g.records[0].speakers[1] = speaker(1, 'Ира', true);
    assert.equal(AudioTab.recordStatus(g.records[0], {}), 'signed');
    assert.deepEqual(AudioTab.groupCounts(g, {}), { total: 3, signed: 1 });
});

test('подсказки имён из других записей папки', () => {
    const g = group();
    assert.deepEqual(AudioTab.suggestNames(g, { b: { 0: 'Олег' } }), ['Анна', 'Олег', 'Борис']);
});

test('«Для всех записей»: только неназванные и без конфликта имён', () => {
    const g = group();
    const plan = AudioTab.propagateName(g, 'a', 0, 'Анна', {});
    assert.deepEqual(plan.drafts, { b: '0', c: '0' });
    assert.equal(plan.applied, 2);
    // имя уже занято другим говорящим записи c
    const clash = AudioTab.propagateName(g, 'a', 0, 'Борис', {});
    assert.deepEqual(clash.drafts, { b: '0' });
    assert.equal(clash.skipped, 1);
    // уже введённые правки не затираются
    const kept = AudioTab.propagateName(g, 'a', 0, 'Анна', { b: { 0: 'Олег' } });
    assert.deepEqual(kept.drafts, { c: '0' });
    assert.equal(AudioTab.propagateName(g, 'a', 0, '  ', {}).applied, 0);
});

test('карточка папки и записи показывают подпапку и общий прогресс', () => {
    const state = AudioTab.normalizeState({
        folders: [{ id: 'f1', name: 'Записи', total: 2, done: 1, decoder: 'Дешифратор.json' }],
        jobs: [{ id: 'j1', name: 'a.m4a', status: 'done', folder_id: 'f1', rel_dir: 'Встречи/Июнь', result_id: 'r1' }]
    });
    const html = AudioTab.renderFolderCard(state.folders[0], state.jobs);
    assert.ok(html.includes('Папка «Записи»'));
    assert.ok(html.includes('Подпапка: Встречи/Июнь'));
    assert.ok(html.includes('aria-valuenow="50"'));
    assert.ok(html.includes('Дешифратор.json'));
    assert.ok(html.includes('data-audio-cancel-folder="f1"'));
});

test('closeSuggestionsWithin: отвязывает подсказки от полей и снимает фокус перед перерисовкой', () => {
    const removed = [];
    let blurred = 0;
    const input = { removeAttribute(name) { removed.push(name); }, blur() { blurred += 1; } };
    const box = { querySelectorAll: (sel) => (sel === 'input[list]' ? [input, input] : []), contains: (node) => node === input };
    assert.equal(AudioTab.closeSuggestionsWithin(box, { activeElement: input }), 2);
    assert.deepEqual(removed, ['list', 'list']);
    assert.equal(blurred, 1);
    assert.equal(AudioTab.closeSuggestionsWithin(box, { activeElement: { blur() { throw new Error('чужое поле'); } } }), 2);
    assert.equal(AudioTab.closeSuggestionsWithin(null, { activeElement: input }), 0);
});
