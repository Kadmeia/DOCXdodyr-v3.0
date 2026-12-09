/* Вкладка «Аудио и видео»: очередь заданий, параметры, панель переименования участников.
 * Чистые функции доступны как AudioTab (и через module.exports для проверок в node).
 * Глобальный индикатор прогресса приложения не используется: у вкладки своя панель. */
(function (root) {
    'use strict';

    var OPTIONS_KEY = 'docxdodyr.audio.options';
    var MAX_NAME_LENGTH = 80;
    var MAX_JOBS = 50;
    var TERMINAL = ['done', 'error', 'cancelled'];
    var STATUSES = ['queued', 'preparing', 'recognizing', 'waiting', 'analyzing', 'writing', 'done', 'error', 'cancelled'];

    var STATUS_LABELS = {
        queued: 'В очереди',
        preparing: 'Подготовка звука',
        recognizing: 'Распознавание речи',
        waiting: 'Ожидает завершения обезличивания документов',
        analyzing: 'Поиск персональных данных',
        writing: 'Сохранение результата',
        done: 'Готово',
        cancelled: 'Отменено'
    };

    var INTERNAL_MESSAGE = 'Внутренняя ошибка. Подробности в журнале.';
    var ERROR_MESSAGES = {
        E_INPUT_MISSING: 'Файл не найден или недоступен.',
        E_DECODE: 'Не удалось прочитать запись. Попробуйте другой формат.',
        E_NO_AUDIO: 'В файле нет звуковой дорожки.',
        E_NO_SPEECH: 'Речь в записи не найдена.',
        E_ASR_FAILED: 'Не удалось распознать речь. Подробности в журнале.',
        E_ASSETS: 'Компоненты распознавания не найдены. Переустановите приложение.',
        E_ISOLATION: 'Не удалось включить сетевую изоляцию, запуск отменён.',
        E_NO_SPACE: 'Не хватает места на диске.',
        E_OUT_WRITE: 'Не удалось записать результат.',
        E_TOO_LONG: 'Запись слишком длинная: результат превышает 4 ГБ.',
        E_PULLENTI: 'Не удалось обезличить текст.',
        E_PROTOCOL_FILE: 'Файл не является протоколом DOCXdodyr или повреждён.',
        E_NAMES: 'Имена участников должны быть разными и не длиннее 80 символов.',
        E_OPTIONS: 'Выберите хотя бы один формат.',
        E_USAGE: INTERNAL_MESSAGE,
        E_CANCELLED: 'Отменено.',
        E_INTERNAL: INTERNAL_MESSAGE
    };
    var ASSETS_REASONS = {
        media_foundation: 'В этой редакции Windows нет компонентов мультимедиа. Установите Media Feature Pack из параметров Windows.',
        non_ascii_path: 'Путь к временной папке или приложению содержит символы, которые не поддерживает модуль распознавания. Установите приложение в папку с латинскими буквами в пути.'
    };

    var WARNING_VIDEO = 'Из видео будет сохранена только звуковая дорожка (WAV).';
    var NAMES_MESSAGE = ERROR_MESSAGES.E_NAMES;

    function errorMessage(code, reason) {
        if (code === 'E_ASSETS' && reason && ASSETS_REASONS[reason]) return ASSETS_REASONS[reason];
        return ERROR_MESSAGES[code] || INTERNAL_MESSAGE;
    }

    function pad2(value) { return value < 10 ? '0' + value : String(value); }

    function formatDuration(ms) {
        var n = Number(ms);
        if (!isFinite(n) || n < 0) n = 0;
        var total = Math.floor(n / 1000);
        var hours = Math.floor(total / 3600);
        var minutes = Math.floor((total % 3600) / 60);
        var seconds = total % 60;
        if (hours > 0) return hours + ':' + pad2(minutes) + ':' + pad2(seconds);
        return pad2(minutes) + ':' + pad2(seconds);
    }

    function isFinished(job) { return TERMINAL.indexOf(job && job.status) !== -1; }
    function canCancel(job) { return !!job && STATUSES.indexOf(job.status) !== -1 && !isFinished(job); }

    function statusLabel(job) {
        var status = job && job.status;
        if (status === 'error') {
            var error = job.error || {};
            return error.message || errorMessage(error.code, error.reason);
        }
        if ((status === 'recognizing' || status === 'writing') && job.stage_label) return job.stage_label;
        return STATUS_LABELS[status] || STATUS_LABELS.queued;
    }

    function normalizeJob(raw) {
        var job = raw || {};
        var status = STATUSES.indexOf(job.status) !== -1 ? job.status : 'queued';
        var error = job.error && typeof job.error === 'object' ? job.error : null;
        return {
            id: String(job.id == null ? '' : job.id),
            name: String(job.name == null ? '' : job.name),
            mode: job.mode === 'audio' ? 'audio' : 'text',
            status: status,
            stage_label: typeof job.stage_label === 'string' ? job.stage_label : '',
            percent: typeof job.percent === 'number' && isFinite(job.percent) ? job.percent : null,
            indeterminate: !!job.indeterminate,
            warnings: Array.isArray(job.warnings) ? job.warnings.filter(function (w) { return typeof w === 'string'; }) : [],
            error: error,
            result_id: typeof job.result_id === 'string' ? job.result_id : null,
            files: Array.isArray(job.files) ? job.files.filter(function (f) { return typeof f === 'string'; }) : []
        };
    }

    function normalizeState(raw) {
        var jobs = raw && Array.isArray(raw.jobs) ? raw.jobs : [];
        var list = [];
        for (var i = 0; i < jobs.length; i++) {
            if (jobs[i] && typeof jobs[i] === 'object') list.push(normalizeJob(jobs[i]));
        }
        var active = list.filter(function (j) { return !isFinished(j); });
        var finished = list.filter(isFinished);
        if (finished.length > MAX_JOBS) {
            var keep = finished.slice(finished.length - MAX_JOBS);
            list = list.filter(function (j) { return !isFinished(j) || keep.indexOf(j) !== -1; });
        }
        return { running: raw && typeof raw.running === 'string' ? raw.running : null, jobs: list };
    }

    function progressInfo(job) {
        if (job.status === 'done') return { indeterminate: false, percent: 100 };
        if (job.indeterminate || typeof job.percent !== 'number' || !isFinite(job.percent)) {
            return { indeterminate: true, percent: null };
        }
        return { indeterminate: false, percent: Math.max(0, Math.min(100, Math.round(job.percent))) };
    }

    function defaultOptions() {
        return { mode: 'text', formats: { docx: true, md: true, txt: false }, decoder: true, report: { md: true, txt: false } };
    }

    function normalizeOptions(raw) {
        var base = defaultOptions();
        var src = raw && typeof raw === 'object' ? raw : {};
        function flags(key, names) {
            var given = src[key] && typeof src[key] === 'object' ? src[key] : {};
            var out = {};
            names.forEach(function (name) {
                out[name] = typeof given[name] === 'boolean' ? given[name] : base[key][name];
            });
            return out;
        }
        return {
            mode: src.mode === 'audio' ? 'audio' : 'text',
            formats: flags('formats', ['docx', 'md', 'txt']),
            decoder: typeof src.decoder === 'boolean' ? src.decoder : base.decoder,
            report: flags('report', ['md', 'txt'])
        };
    }

    function optionsError(options) {
        if (options.mode === 'text' && !(options.formats.docx || options.formats.md || options.formats.txt)) {
            return ERROR_MESSAGES.E_OPTIONS;
        }
        return null;
    }

    function loadOptions(storage) {
        try {
            var text = storage && storage.getItem(OPTIONS_KEY);
            if (text) return normalizeOptions(JSON.parse(text));
        } catch (error) { /* битые данные — значения по умолчанию */ }
        return defaultOptions();
    }

    function saveOptions(storage, options) {
        try { if (storage) storage.setItem(OPTIONS_KEY, JSON.stringify(options)); } catch (error) { /* приватный режим */ }
    }

    function modeNote(mode) { return mode === 'audio' ? WARNING_VIDEO : ''; }

    function normalizedName(value) { return String(value == null ? '' : value).trim(); }

    // Проверка имён участников: длина, различие (пустое имя = имя по умолчанию).
    function validateNames(names, speakers) {
        var bad = {};
        var seen = {};
        (speakers || []).forEach(function (speaker) {
            var key = String(speaker.index);
            var typed = normalizedName(names && names[key]);
            var effective = typed || speaker['default'] || ('Говорящий ' + (Number(speaker.index) + 1));
            if (Array.from(typed).length > MAX_NAME_LENGTH) bad[key] = true;
            var folded = effective.toLowerCase();
            if (seen[folded] !== undefined) { bad[key] = true; bad[seen[folded]] = true; } else { seen[folded] = key; }
        });
        var indexes = Object.keys(bad);
        return { ok: indexes.length === 0, indexes: indexes, message: indexes.length ? NAMES_MESSAGE : '' };
    }

    function namesPayload(names) {
        var out = {};
        Object.keys(names || {}).forEach(function (key) { out[String(key)] = normalizedName(names[key]); });
        return out;
    }

    function escapeHtml(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function renderJobCard(rawJob) {
        var job = normalizeJob(rawJob);
        var id = escapeHtml(job.id);
        var label = escapeHtml(statusLabel(job));
        var progress = progressInfo(job);
        var parts = [];
        parts.push('<div class="audio-job audio-job-' + job.status + '" data-audio-job="' + id + '">');
        parts.push('<div class="audio-job-head"><span class="audio-job-name">' + escapeHtml(job.name) + '</span>' +
            '<span class="audio-job-mode">' + (job.mode === 'audio' ? 'Аудио' : 'Текст') + '</span></div>');
        parts.push('<div class="audio-job-stage' + (job.status === 'error' ? ' audio-job-error-text' : '') + '">' + label + '</div>');
        if (!isFinished(job)) {
            var bar = progress.indeterminate
                ? '<div class="audio-progress audio-progress-indeterminate" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-label="' +
                  label + '"><div class="audio-progress-fill"></div></div>'
                : '<div class="audio-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' +
                  progress.percent + '" aria-label="' + label + '"><div class="audio-progress-fill" style="width:' + progress.percent + '%"></div></div>';
            parts.push(bar);
        }
        job.warnings.forEach(function (warning) {
            parts.push('<div class="audio-job-warning" role="note">' + escapeHtml(warning) + '</div>');
        });
        if (job.status === 'done' && job.files.length) {
            parts.push('<ul class="audio-job-files">' + job.files.map(function (file) {
                return '<li>' + escapeHtml(file) + '</li>';
            }).join('') + '</ul>');
        }
        var actions = [];
        if (canCancel(job)) {
            actions.push('<button type="button" class="audio-btn audio-btn-secondary" data-audio-cancel="' + id + '">Отменить</button>');
        }
        if (job.status === 'done' && job.result_id) {
            var rid = escapeHtml(job.result_id);
            actions.push('<button type="button" class="audio-btn" data-audio-reveal="' + rid + '">Открыть папку</button>');
            if (job.mode === 'text') {
                actions.push('<button type="button" class="audio-btn audio-btn-secondary" data-audio-rename="' + rid + '">Переименовать участников</button>');
            }
        }
        if (actions.length) parts.push('<div class="audio-job-actions">' + actions.join('') + '</div>');
        parts.push('</div>');
        return parts.join('');
    }

    var AudioTab = {
        STATUS_LABELS: STATUS_LABELS, ERROR_MESSAGES: ERROR_MESSAGES, MAX_NAME_LENGTH: MAX_NAME_LENGTH,
        formatDuration: formatDuration, statusLabel: statusLabel, errorMessage: errorMessage,
        normalizeState: normalizeState, progressInfo: progressInfo, canCancel: canCancel, isFinished: isFinished,
        validateNames: validateNames, namesPayload: namesPayload,
        defaultOptions: defaultOptions, normalizeOptions: normalizeOptions, optionsError: optionsError,
        loadOptions: loadOptions, saveOptions: saveOptions, modeNote: modeNote,
        escapeHtml: escapeHtml, renderJobCard: renderJobCard
    };

    // ------------------------------------------------------------------ DOM
    var doc = root.document;
    var options = defaultOptions();
    var renameResult = null;
    var renameSpeakers = [];
    var lastStateKey = '';

    function el(id) { return doc.getElementById(id); }
    function api() { return root.pywebview && root.pywebview.api; }

    function call(name) {
        var target = api();
        if (!target || typeof target[name] !== 'function') return Promise.resolve({ ok: false, code: 'E_INTERNAL', message: INTERNAL_MESSAGE });
        try {
            var args = Array.prototype.slice.call(arguments, 1);
            return Promise.resolve(target[name].apply(target, args)).catch(function () {
                return { ok: false, code: 'E_INTERNAL', message: INTERNAL_MESSAGE };
            });
        } catch (error) {
            return Promise.resolve({ ok: false, code: 'E_INTERNAL', message: INTERNAL_MESSAGE });
        }
    }

    function setText(id, text) {
        var node = el(id);
        if (!node) return;
        node.textContent = text || '';
        node.classList.toggle('hidden', !text);
    }

    function applyOptionsToDom() {
        var group = el('audio-mode');
        if (group) {
            Array.prototype.forEach.call(group.querySelectorAll('[data-audio-mode]'), function (radio) {
                var active = radio.getAttribute('data-audio-mode') === options.mode;
                radio.setAttribute('aria-checked', String(active));
                radio.tabIndex = active ? 0 : -1;
                radio.classList.toggle('is-active', active);
            });
        }
        [['audio-fmt-docx', options.formats.docx], ['audio-fmt-md', options.formats.md], ['audio-fmt-txt', options.formats.txt],
            ['audio-decoder', options.decoder], ['audio-report-md', options.report.md], ['audio-report-txt', options.report.txt]
        ].forEach(function (pair) { var box = el(pair[0]); if (box) box.checked = !!pair[1]; });
        var formats = el('audio-formats');
        var report = el('audio-report');
        if (formats) formats.classList.toggle('hidden', options.mode !== 'text');
        if (report) report.classList.toggle('hidden', options.mode !== 'audio');
        var decoder = el('audio-decoder-row');
        if (decoder) decoder.classList.toggle('hidden', options.mode !== 'text');
        setText('audio-mode-note', modeNote(options.mode));
    }

    function readOptionsFromDom() {
        function checked(id, fallback) { var box = el(id); return box ? !!box.checked : fallback; }
        options = normalizeOptions({
            mode: options.mode,
            formats: { docx: checked('audio-fmt-docx', true), md: checked('audio-fmt-md', true), txt: checked('audio-fmt-txt', false) },
            decoder: checked('audio-decoder', true),
            report: { md: checked('audio-report-md', true), txt: checked('audio-report-txt', false) }
        });
    }

    function pushOptions() {
        saveOptions(root.localStorage, options);
        var problem = optionsError(options);
        setText('audio-options-error', problem);
        if (problem) return;
        call('audio_set_options', options).then(function (res) {
            if (res && res.ok === false) setText('audio-options-error', res.message || errorMessage(res.code));
        });
    }

    function setMode(mode) {
        options.mode = mode === 'audio' ? 'audio' : 'text';
        applyOptionsToDom();
        pushOptions();
    }

    function renderState(raw) {
        var state = normalizeState(raw);
        var key = JSON.stringify(state);
        if (key === lastStateKey) return;
        lastStateKey = key;
        var list = el('audio-queue');
        if (!list) return;
        var empty = el('audio-queue-empty');
        if (empty) empty.classList.toggle('hidden', state.jobs.length > 0);
        list.innerHTML = state.jobs.map(renderJobCard).join('');
    }

    function onState(state) { renderState(state); }

    function renderRename(speakers) {
        renameSpeakers = speakers;
        var list = el('audio-rename-list');
        var panel = el('audio-rename-panel');
        if (!list || !panel) return;
        list.innerHTML = speakers.map(function (speaker) {
            var key = escapeHtml(String(speaker.index));
            var spoke = formatDuration(speaker.spoke_ms) + ', реплик: ' + (speaker.turns | 0);
            return '<div class="audio-rename-row"><label class="audio-rename-label" for="audio-name-' + key + '">' +
                escapeHtml(speaker['default']) + ' <span class="audio-rename-meta">(' + escapeHtml(spoke) + ')</span></label>' +
                '<input type="text" id="audio-name-' + key + '" data-audio-name="' + key + '" class="audio-input" maxlength="200" ' +
                'placeholder="' + escapeHtml(speaker['default']) + '" aria-label="Имя участника: ' + escapeHtml(speaker['default']) + '" ' +
                'value="' + escapeHtml(speaker.name === speaker['default'] ? '' : speaker.name) + '"></div>';
        }).join('');
        panel.classList.remove('hidden');
        setText('audio-rename-error', '');
        setText('audio-rename-done', '');
    }

    function loadSpeakers(resultId) {
        renameResult = resultId;
        return call('audio_get_speakers', resultId).then(function (res) {
            if (!res || !res.ok) {
                setText('audio-rename-error', (res && res.message) || errorMessage(res && res.code));
                return;
            }
            renderRename(res.speakers || []);
        });
    }

    function collectNames() {
        var names = {};
        Array.prototype.forEach.call(doc.querySelectorAll('[data-audio-name]'), function (input) {
            names[input.getAttribute('data-audio-name')] = input.value;
        });
        return names;
    }

    function applyNames() {
        var names = collectNames();
        var check = validateNames(names, renameSpeakers);
        Array.prototype.forEach.call(doc.querySelectorAll('[data-audio-name]'), function (input) {
            input.setAttribute('aria-invalid', String(check.indexes.indexOf(input.getAttribute('data-audio-name')) !== -1));
        });
        if (!check.ok) { setText('audio-rename-error', check.message); return; }
        setText('audio-rename-error', '');
        call('audio_apply_names', renameResult, namesPayload(names)).then(function (res) {
            if (!res || !res.ok) {
                setText('audio-rename-error', (res && res.message) || errorMessage(res && res.code));
                return;
            }
            setText('audio-rename-done', 'Имена обновлены в файлах: ' + (res.files || []).join(', '));
        });
    }

    function openProtocol() {
        call('audio_open_protocol').then(function (res) {
            if (!res || !res.ok) {
                if (res && res.code === 'E_CANCELLED') return;
                setText('audio-rename-error', (res && res.message) || errorMessage(res && res.code));
                var panel = el('audio-rename-panel');
                if (panel) panel.classList.remove('hidden');
                return;
            }
            loadSpeakers(res.result_id);
        });
    }

    function onClick(event) {
        var target = event.target && event.target.closest ? event.target.closest('[data-audio-cancel],[data-audio-reveal],[data-audio-rename],[data-audio-mode]') : null;
        if (!target) return;
        if (target.hasAttribute('data-audio-cancel')) call('audio_cancel', target.getAttribute('data-audio-cancel'));
        else if (target.hasAttribute('data-audio-reveal')) call('audio_reveal', target.getAttribute('data-audio-reveal'));
        else if (target.hasAttribute('data-audio-rename')) loadSpeakers(target.getAttribute('data-audio-rename'));
        else if (target.hasAttribute('data-audio-mode')) setMode(target.getAttribute('data-audio-mode'));
    }

    function onModeKey(event) {
        var key = event.key;
        if (key !== 'ArrowLeft' && key !== 'ArrowRight' && key !== 'ArrowUp' && key !== 'ArrowDown') return;
        event.preventDefault();
        setMode(options.mode === 'text' ? 'audio' : 'text');
        var active = el('audio-mode').querySelector('[aria-checked="true"]');
        if (active) active.focus();
    }

    function refreshCapabilities() {
        call('audio_get_capabilities').then(function (cap) {
            var box = el('audio-unavailable');
            if (!box) return;
            var unavailable = !cap || cap.ok === false || cap.available === false;
            box.classList.toggle('hidden', !unavailable);
            if (unavailable) box.textContent = ERROR_MESSAGES.E_ASSETS;
        });
    }

    function init() {
        if (!doc || !el('tab-audio')) return;
        options = loadOptions(root.localStorage);
        applyOptionsToDom();
        var tab = el('tab-audio');
        tab.addEventListener('click', onClick);
        var group = el('audio-mode');
        if (group) group.addEventListener('keydown', onModeKey);
        ['audio-fmt-docx', 'audio-fmt-md', 'audio-fmt-txt', 'audio-decoder', 'audio-report-md', 'audio-report-txt'].forEach(function (id) {
            var box = el(id);
            if (box) box.addEventListener('change', function () { readOptionsFromDom(); pushOptions(); });
        });
        var drop = el('dropzone-audio');
        if (drop) drop.addEventListener('keydown', function (event) {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                call('open_file_dialog', 'audio_media');
            }
        });
        var open = el('btn-audio-open-protocol');
        if (open) open.addEventListener('click', openProtocol);
        var apply = el('btn-audio-apply-names');
        if (apply) apply.addEventListener('click', applyNames);
        if (api()) start(); else root.addEventListener('pywebviewready', start, { once: true });
    }

    function start() {
        refreshCapabilities();
        pushOptions();
        call('audio_get_state').then(function (state) { if (state && state.jobs) renderState(state); });
    }

    root.audioOnState = onState;
    root.AudioTab = AudioTab;
    if (typeof module !== 'undefined' && module.exports) module.exports = AudioTab;
    if (doc) {
        if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', init); else init();
    }
})(typeof window !== 'undefined' ? window : globalThis);
