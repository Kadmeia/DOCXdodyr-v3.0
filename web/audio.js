/* Вкладка «Аудио»: очередь заданий и папок, параметры, имена говорящих по записям.
 * Чистые функции доступны как AudioTab (и через module.exports для проверок в node).
 * Глобальный индикатор прогресса приложения не используется: у вкладки своя панель. */
(function (root) {
    'use strict';

    var MAX_NAME_LENGTH = 80;
    var MAX_JOBS = 500;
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
    var ASR_REASONS = {
        dll_not_found: 'Не найдены системные библиотеки распознавания речи (Microsoft Visual C++ Redistributable x64). Переустановите приложение или установите пакет VC++ Redistributable.',
        dll_init_failed: 'Не удалось инициализировать модуль распознавания речи в среде Windows. Подробности в журнале.',
        access_violation: 'Модуль распознавания речи завершился аварийно (сбой библиотек C++ Runtime или памяти). Обновите Microsoft Visual C++ Redistributable x64 и перезапустите приложение.',
        bad_image: 'Повреждена или несовместима библиотека модуля распознавания речи. Переустановите приложение.',
        illegal_instruction: 'Процессор не поддерживает инструкции, требуемые модулем распознавания речи.',
        access_denied: 'Операционная система заблокировала запуск модуля распознавания речи. Подробности в журнале.'
    };


    var WARNING_VIDEO = 'Из видео будет сохранена только звуковая дорожка (WAV).';
    var NAMES_MESSAGE = ERROR_MESSAGES.E_NAMES;
    var MODE_TITLES = { text: 'Протокол', audio: 'Запикивание' };

    function errorMessage(code, reason) {
        if (code === 'E_ASSETS' && reason && ASSETS_REASONS[reason]) return ASSETS_REASONS[reason];
        if (code === 'E_ASR_FAILED' && reason && ASR_REASONS[reason]) return ASR_REASONS[reason];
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
        if (status === 'done' && job.skipped) return 'Уже готово, пропущена';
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
            files: Array.isArray(job.files) ? job.files.filter(function (f) { return typeof f === 'string'; }) : [],
            folder_id: typeof job.folder_id === 'string' ? job.folder_id : null,
            rel_dir: typeof job.rel_dir === 'string' ? job.rel_dir : '',
            skipped: !!job.skipped
        };
    }

    function num(value) { return typeof value === 'number' && isFinite(value) && value >= 0 ? Math.floor(value) : 0; }

    function normalizeFolder(raw) {
        var f = raw || {};
        return {
            id: String(f.id == null ? '' : f.id),
            name: String(f.name == null ? '' : f.name),
            mode: f.mode === 'audio' ? 'audio' : 'text',
            total: num(f.total), done: num(f.done), skipped: num(f.skipped), errors: num(f.errors), cancelled: num(f.cancelled),
            finished: !!f.finished, 'continue': !!f['continue'],
            output_name: typeof f.output_name === 'string' ? f.output_name : 'Обезличенные записи',
            decoder: typeof f.decoder === 'string' ? f.decoder : null
        };
    }

    function normalizeState(raw) {
        var jobs = raw && Array.isArray(raw.jobs) ? raw.jobs : [];
        var list = [];
        for (var i = 0; i < jobs.length; i++) {
            if (jobs[i] && typeof jobs[i] === 'object') list.push(normalizeJob(jobs[i]));
        }
        var finished = list.filter(isFinished);
        if (finished.length > MAX_JOBS) {
            var keep = finished.slice(finished.length - MAX_JOBS);
            list = list.filter(function (j) { return !isFinished(j) || keep.indexOf(j) !== -1; });
        }
        var folders = raw && Array.isArray(raw.folders) ? raw.folders.filter(function (f) { return f && typeof f === 'object'; }).map(normalizeFolder) : [];
        return { running: raw && typeof raw.running === 'string' ? raw.running : null, jobs: list, folders: folders };
    }

    function progressInfo(job) {
        if (job.status === 'done') return { indeterminate: false, percent: 100 };
        if (job.indeterminate || typeof job.percent !== 'number' || !isFinite(job.percent)) {
            return { indeterminate: true, percent: null };
        }
        return { indeterminate: false, percent: Math.max(0, Math.min(100, Math.round(job.percent))) };
    }

    // Общий прогресс папки: сколько записей уже закончено (готово, пропущено, с ошибкой, отменено).
    function folderProgress(folder) {
        var finished = folder.done + folder.skipped + folder.errors + folder.cancelled;
        var percent = folder.total > 0 ? Math.round(100 * Math.min(finished, folder.total) / folder.total) : 0;
        return { finished: finished, percent: percent };
    }

    function folderSummary(folder) {
        var progress = folderProgress(folder);
        var parts = [];
        parts.push((folder.finished ? 'Обработано ' : 'Готово ') + (folder.done + folder.skipped) + ' из ' + folder.total);
        if (folder.skipped) parts.push('пропущено готовых: ' + folder.skipped);
        if (folder.errors) parts.push('с ошибкой: ' + folder.errors);
        if (folder.cancelled) parts.push('отменено: ' + folder.cancelled);
        return parts.join(' · ');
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

    // ---- имена говорящих по записям папки

    function savedName(speaker) { return speaker.named ? speaker.name : ''; }

    function draftValue(record, speaker, drafts) {
        var own = drafts && drafts[record.result_id];
        if (own && Object.prototype.hasOwnProperty.call(own, String(speaker.index))) return own[String(speaker.index)];
        return savedName(speaker);
    }

    function isDirty(record, drafts) {
        return record.speakers.some(function (speaker) {
            return normalizedName(draftValue(record, speaker, drafts)) !== savedName(speaker);
        });
    }

    // 'signed' — все говорящие названы и сохранены; 'dirty' — есть несохранённые правки; 'unsigned' — не подписана.
    function recordStatus(record, drafts) {
        if (isDirty(record, drafts)) return 'dirty';
        if (record.speakers.length && record.speakers.every(function (s) { return s.named; })) return 'signed';
        return 'unsigned';
    }

    function groupCounts(group, drafts) {
        var signed = 0;
        group.records.forEach(function (record) { if (recordStatus(record, drafts) === 'signed') signed += 1; });
        return { total: group.records.length, signed: signed };
    }

    // Подсказки: имена, уже сохранённые или введённые для других записей этой же папки.
    function suggestNames(group, drafts) {
        var seen = {};
        var out = [];
        function add(value) {
            var name = normalizedName(value);
            if (!name || seen[name.toLowerCase()]) return;
            seen[name.toLowerCase()] = true;
            out.push(name);
        }
        group.records.forEach(function (record) {
            record.speakers.forEach(function (speaker) {
                add(savedName(speaker));
                add(draftValue(record, speaker, drafts));
            });
        });
        return out;
    }

    // «Применить ко всем записям»: то же имя получает говорящий с тем же номером в тех записях папки,
    // где он ещё не назван и правки не вносились. Имена внутри записи остаются разными.
    function propagateName(group, sourceId, index, name, drafts) {
        var typed = normalizedName(name);
        var result = { applied: 0, skipped: 0, drafts: {} };
        if (!typed) return result;
        group.records.forEach(function (record) {
            if (record.result_id === sourceId) return;
            var target = record.speakers.filter(function (s) { return s.index === index; })[0];
            if (!target || target.named) { result.skipped += 1; return; }
            var existing = drafts && drafts[record.result_id] && drafts[record.result_id][String(index)];
            if (existing) { result.skipped += 1; return; }
            var clash = record.speakers.some(function (s) {
                return s.index !== index && normalizedName(draftValue(record, s, drafts)).toLowerCase() === typed.toLowerCase();
            });
            if (clash) { result.skipped += 1; return; }
            result.drafts[record.result_id] = String(index);
            result.applied += 1;
        });
        return result;
    }

    function escapeHtml(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function renderJobCard(rawJob, opts) {
        var job = normalizeJob(rawJob);
        var compact = !!(opts && opts.compact);
        var id = escapeHtml(job.id);
        var label = escapeHtml(statusLabel(job));
        var progress = progressInfo(job);
        var parts = [];
        parts.push('<div class="audio-job audio-job-' + job.status + (compact ? ' audio-job-compact' : '') + '" role="listitem" data-audio-job="' + id + '">');
        parts.push('<div class="audio-job-head"><span class="audio-job-name">' + escapeHtml(job.name) + '</span>' +
            '<span class="audio-job-mode">' + MODE_TITLES[job.mode] + '</span></div>');
        if (job.rel_dir) parts.push('<div class="audio-job-rel">Подпапка: ' + escapeHtml(job.rel_dir) + '</div>');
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
        if (job.status === 'done' && job.files.length && !compact) {
            parts.push('<ul class="audio-job-files">' + job.files.map(function (file) {
                return '<li>' + escapeHtml(file) + '</li>';
            }).join('') + '</ul>');
        }
        var actions = [];
        if (canCancel(job)) {
            actions.push('<button type="button" class="audio-btn audio-btn-secondary" data-audio-cancel="' + id + '">Отменить</button>');
        }
        if (job.status === 'done' && job.result_id && !job.folder_id) {
            var rid = escapeHtml(job.result_id);
            actions.push('<button type="button" class="audio-btn" data-audio-reveal="' + rid + '">Открыть папку</button>');
        }
        if (actions.length) parts.push('<div class="audio-job-actions">' + actions.join('') + '</div>');
        parts.push('</div>');
        return parts.join('');
    }

    function renderFolderCard(folder, jobs) {
        var id = escapeHtml(folder.id);
        var progress = folderProgress(folder);
        var summary = escapeHtml(folderSummary(folder));
        var parts = [];
        parts.push('<div class="audio-folder-card" data-audio-folder="' + id + '">');
        parts.push('<div class="audio-job-head"><span class="audio-folder-title">Папка «' + escapeHtml(folder.name) + '»</span>' +
            '<span class="audio-job-mode">' + MODE_TITLES[folder.mode] + '</span></div>');
        parts.push('<div class="audio-folder-sub">' + summary + (folder['continue'] ? ' · продолжение комплекта' : '') + '</div>');
        parts.push('<div class="audio-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + progress.percent +
            '" aria-label="Общий прогресс папки"><div class="audio-progress-fill" style="width:' + progress.percent + '%"></div></div>');
        if (folder.decoder) {
            parts.push('<div class="audio-folder-sub">Общий дешифратор: ' + escapeHtml(folder.decoder) + ' (в выбранной папке)</div>');
        }
        parts.push('<div class="audio-folder-sub">Результаты — в подпапке «' + escapeHtml(folder.output_name) + '» внутри выбранной папки.</div>');
        var actions = [];
        if (!folder.finished) actions.push('<button type="button" class="audio-btn audio-btn-secondary" data-audio-cancel-folder="' + id + '">Отменить всю папку</button>');
        if (folder.done > 0) actions.push('<button type="button" class="audio-btn" data-audio-reveal-folder="' + id + '">Открыть папку с результатами</button>');
        if (actions.length) parts.push('<div class="audio-job-actions">' + actions.join('') + '</div>');
        parts.push('<div class="audio-folder-jobs flex flex-col gap-2 mt-3" role="list">' +
            jobs.map(function (job) { return renderJobCard(job, { compact: true }); }).join('') + '</div>');
        parts.push('</div>');
        return parts.join('');
    }

    function renderSpeaker(record, speaker, drafts, listId) {
        var rid = escapeHtml(record.result_id);
        var key = escapeHtml(String(speaker.index));
        var spoke = formatDuration(speaker.spoke_ms) + ', реплик: ' + (speaker.turns | 0);
        var value = draftValue(record, speaker, drafts);
        var out = ['<div class="audio-speaker" data-audio-speaker="' + rid + ':' + key + '">'];
        out.push('<div class="audio-speaker-title">' + escapeHtml(speaker['default']) + ' <span class="audio-rename-meta">(' + escapeHtml(spoke) + ')</span></div>');
        (speaker.snippets || []).forEach(function (text) {
            out.push('<p class="audio-snippet">«' + escapeHtml(text) + '»</p>');
        });
        out.push('<div class="audio-speaker-controls">');
        if (record.can_listen) {
            out.push('<button type="button" class="audio-btn audio-btn-secondary" data-audio-play="' + rid + ':' + key + '" aria-label="Послушать фрагмент голоса: ' + escapeHtml(speaker['default']) + '">Слушать</button>');
        }
        out.push('<input type="text" class="audio-input" maxlength="200" list="' + listId + '" data-audio-name="' + rid + ':' + key + '" ' +
            'placeholder="' + escapeHtml(speaker['default']) + '" aria-label="Имя: ' + escapeHtml(speaker['default']) + ', запись ' + escapeHtml(record.name) + '" value="' + escapeHtml(value) + '">');
        out.push('<button type="button" class="audio-btn audio-btn-secondary" data-audio-propagate="' + rid + ':' + key + '" title="Подставить это имя говорящему с тем же номером в остальных записях папки, где он ещё не назван">Для всех записей</button>');
        out.push('</div>');
        out.push('<div class="audio-note-error text-xs mt-1 hidden" data-audio-voice-msg="' + rid + ':' + key + '" role="status"></div>');
        out.push('</div>');
        return out.join('');
    }

    function renderRecord(record, drafts, listId, open) {
        var rid = escapeHtml(record.result_id);
        var out = ['<div class="audio-record" role="listitem" data-audio-record="' + rid + '" data-open="' + (open ? 'true' : 'false') + '">'];
        out.push('<button type="button" class="audio-record-head" data-audio-toggle="' + rid + '" aria-expanded="' + (open ? 'true' : 'false') + '">' +
            '<svg class="audio-chevron" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><path fill-rule="evenodd" d="M7.3 4.3a1 1 0 011.4 0l5 5a1 1 0 010 1.4l-5 5a1 1 0 01-1.4-1.4L11.6 10 7.3 5.7a1 1 0 010-1.4z" clip-rule="evenodd"/></svg>' +
            '<span class="audio-record-name">' + escapeHtml(record.name) + (record.rel_dir ? '<span class="audio-job-rel"> · ' + escapeHtml(record.rel_dir) + '</span>' : '') + '</span>' +
            '<span class="audio-badge" data-audio-badge="' + rid + '"></span></button>');
        out.push('<div class="audio-record-body">');
        if (record.error) {
            out.push('<p class="audio-note-error text-xs mt-2">' + escapeHtml(errorMessage(record.error)) + '</p>');
        } else {
            if (!record.speakers.length) out.push('<p class="text-xs text-slate-500 dark:text-slate-400 mt-2">В записи нет разделённых говорящих.</p>');
            record.speakers.forEach(function (speaker) { out.push(renderSpeaker(record, speaker, drafts, listId)); });
            out.push('<p class="audio-note-error text-xs mt-1 hidden" data-audio-record-error="' + rid + '" role="alert"></p>');
            out.push('<div class="audio-record-actions"><button type="button" class="audio-btn" data-audio-save="' + rid + '">Сохранить имена этой записи</button></div>');
        }
        out.push('</div></div>');
        return out.join('');
    }

    // Перерисовка блока удаляет поля, к которым открыт встроенный список подсказок (datalist);
    // WebKit оставляет такой список висеть поверх окна даже после снятия фокуса. Отвязка
    // списка от полей заранее закрывает его.
    function closeSuggestionsWithin(box, document_) {
        if (!box || typeof box.querySelectorAll !== 'function') return 0;
        var inputs = box.querySelectorAll('input[list]');
        Array.prototype.forEach.call(inputs, function (input) { input.removeAttribute('list'); });
        var active = document_ && document_.activeElement;
        if (active && typeof box.contains === 'function' && box.contains(active) && typeof active.blur === 'function') active.blur();
        return inputs.length;
    }

    var AudioTab = {
        STATUS_LABELS: STATUS_LABELS, ERROR_MESSAGES: ERROR_MESSAGES, MAX_NAME_LENGTH: MAX_NAME_LENGTH,
        formatDuration: formatDuration, statusLabel: statusLabel, errorMessage: errorMessage,
        normalizeState: normalizeState, progressInfo: progressInfo, canCancel: canCancel, isFinished: isFinished,
        folderProgress: folderProgress, folderSummary: folderSummary,
        validateNames: validateNames, namesPayload: namesPayload,
        isDirty: isDirty, recordStatus: recordStatus, groupCounts: groupCounts, suggestNames: suggestNames,
        propagateName: propagateName, draftValue: draftValue,
        defaultOptions: defaultOptions, normalizeOptions: normalizeOptions, optionsError: optionsError, modeNote: modeNote,
        escapeHtml: escapeHtml, renderJobCard: renderJobCard, renderFolderCard: renderFolderCard, renderRecord: renderRecord,
        closeSuggestionsWithin: closeSuggestionsWithin
    };

    // ------------------------------------------------------------------ DOM
    var doc = root.document;
    var options = defaultOptions();
    var roster = { groups: [] };
    var drafts = {};
    var openRecords = {};
    var rosterKey = '';
    var lastStateKey = '';
    var player = { audio: null, key: null };
    var propagateArmed = { key: null, timer: null };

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
        Array.prototype.forEach.call(doc.querySelectorAll('[data-audio-mode]'), function (radio) {
            radio.checked = radio.getAttribute('data-audio-mode') === options.mode;
        });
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
        var selected = doc.querySelector('[data-audio-mode]:checked');
        options = normalizeOptions({
            mode: selected ? selected.getAttribute('data-audio-mode') : options.mode,
            formats: { docx: checked('audio-fmt-docx', true), md: checked('audio-fmt-md', true), txt: checked('audio-fmt-txt', false) },
            decoder: checked('audio-decoder', true),
            report: { md: checked('audio-report-md', true), txt: checked('audio-report-txt', false) }
        });
    }

    // Настройки сохраняются в программе (как форматы в «Обезличивании») и переживают перезапуск.
    function pushOptions() {
        var problem = optionsError(options);
        setText('audio-options-error', problem);
        if (problem) return;
        call('audio_set_options', options).then(function (res) {
            if (res && res.ok === false) setText('audio-options-error', res.message || errorMessage(res.code));
        });
    }

    function onOptionsChanged() {
        readOptionsFromDom();
        applyOptionsToDom();
        pushOptions();
    }

    function renderState(raw) {
        var state = normalizeState(raw);
        var key = JSON.stringify(state);
        if (key === lastStateKey) return;
        lastStateKey = key;
        var list = el('audio-queue');
        var folderBox = el('audio-folders');
        if (!list || !folderBox) return;
        var empty = el('audio-queue-empty');
        if (empty) empty.classList.toggle('hidden', state.jobs.length > 0 || state.folders.length > 0);
        var scrolls = {};
        Array.prototype.forEach.call(folderBox.querySelectorAll('[data-audio-folder]'), function (card) {
            var inner = card.querySelector('.audio-folder-jobs');
            if (inner) scrolls[card.getAttribute('data-audio-folder')] = inner.scrollTop;
        });
        folderBox.innerHTML = state.folders.map(function (folder) {
            return renderFolderCard(folder, state.jobs.filter(function (job) { return job.folder_id === folder.id; }));
        }).join('');
        Array.prototype.forEach.call(folderBox.querySelectorAll('[data-audio-folder]'), function (card) {
            var inner = card.querySelector('.audio-folder-jobs');
            var saved = scrolls[card.getAttribute('data-audio-folder')];
            if (inner && saved) inner.scrollTop = saved;
        });
        list.innerHTML = state.jobs.filter(function (job) { return !job.folder_id; }).map(function (job) { return renderJobCard(job); }).join('');
        var done = state.jobs.filter(function (job) { return job.status === 'done' && job.result_id && !job.skipped && job.mode === 'text'; })
            .map(function (job) { return job.result_id; }).join(',');
        if (done !== rosterKey) { rosterKey = done; refreshRoster(); }
    }

    function onState(state) { renderState(state); }

    // ---------------------------------------------------------- папка
    function audioFolderStatus(text, state) {
        var node = el('audio-folder-status');
        if (!node) return;
        node.textContent = text || '';
        node.classList.toggle('text-amber-700', state === 'working');
        node.classList.toggle('dark:text-amber-400', state === 'working');
        node.classList.toggle('text-red-700', state === 'error');
        node.classList.toggle('dark:text-red-400', state === 'error');
        node.classList.toggle('text-emerald-700', state === 'ready');
        node.classList.toggle('dark:text-emerald-400', state === 'ready');
    }

    function chooseFolder() {
        var toggle = el('cb-audio-continue-folder');
        audioFolderStatus('Выбор папки…', 'working');
        call('audio_choose_folder', !!(toggle && toggle.checked)).then(function (res) {
            if (res && res.ok === false && res.code === 'E_CANCELLED') { audioFolderStatus('Папка не выбрана', 'ready'); return; }
            if (res && res.ok === false) audioFolderStatus(res.message || errorMessage(res.code), 'error');
        });
    }

    // ------------------------------------------------- имена говорящих
    function refreshRoster() {
        return call('audio_get_roster').then(function (res) {
            if (!res || res.ok === false) return;
            roster = { groups: Array.isArray(res.groups) ? res.groups : [] };
            roster.groups.forEach(function (group) {
                group.records = Array.isArray(group.records) ? group.records : [];
                group.records.forEach(function (record) { record.speakers = Array.isArray(record.speakers) ? record.speakers : []; });
            });
            renderRoster();
        });
    }

    function groupKey(group) { return group.folder_id || 'single'; }

    function renderRoster() {
        var box = el('audio-roster');
        var empty = el('audio-roster-empty');
        if (!box) return;
        var total = roster.groups.reduce(function (sum, g) { return sum + g.records.length; }, 0);
        if (empty) empty.classList.toggle('hidden', total > 0);
        closeSuggestionsWithin(box, doc);
        box.innerHTML = roster.groups.map(function (group) {
            var key = escapeHtml(groupKey(group));
            var title = group.folder_id ? 'Папка «' + escapeHtml(group.title || '') + '»' : 'Отдельные записи';
            var out = ['<div data-audio-group="' + key + '">'];
            out.push('<div class="audio-roster-head"><span class="audio-roster-title">' + title +
                ' <span class="audio-rename-meta" data-audio-group-count="' + key + '"></span></span>' +
                '<span class="ml-auto flex flex-wrap gap-2">' +
                '<button type="button" class="audio-btn audio-btn-secondary" data-audio-open-unsigned="' + key + '">Раскрыть неподписанные</button>' +
                '<button type="button" class="audio-btn" data-audio-save-all="' + key + '">Сохранить все имена</button></span></div>');
            out.push('<datalist id="audio-names-' + key + '"></datalist>');
            out.push('<div class="flex flex-col gap-2 mt-2" role="list">');
            group.records.forEach(function (record) {
                out.push(renderRecord(record, drafts, 'audio-names-' + key, !!openRecords[record.result_id]));
            });
            out.push('</div></div>');
            return out.join('');
        }).join('');
        roster.groups.forEach(refreshGroupView);
    }

    function findGroup(key) {
        return roster.groups.filter(function (g) { return groupKey(g) === key; })[0] || null;
    }

    function findRecord(resultId) {
        for (var i = 0; i < roster.groups.length; i++) {
            var hit = roster.groups[i].records.filter(function (r) { return r.result_id === resultId; })[0];
            if (hit) return { group: roster.groups[i], record: hit };
        }
        return null;
    }

    var BADGES = { signed: ['Подписана', 'audio-badge audio-badge-ok'], dirty: ['Есть несохранённые правки', 'audio-badge'], unsigned: ['Не подписана', 'audio-badge'] };

    function refreshGroupView(group) {
        var key = groupKey(group);
        group.records.forEach(function (record) {
            var badge = doc.querySelector('[data-audio-badge="' + record.result_id + '"]');
            if (!badge) return;
            var status = recordStatus(record, drafts);
            badge.textContent = BADGES[status][0];
            badge.className = BADGES[status][1];
        });
        var counts = groupCounts(group, drafts);
        var label = doc.querySelector('[data-audio-group-count="' + key + '"]');
        if (label) label.textContent = '— подписано ' + counts.signed + ' из ' + counts.total;
        var list = el('audio-names-' + key);
        if (list) list.innerHTML = suggestNames(group, drafts).map(function (name) { return '<option value="' + escapeHtml(name) + '"></option>'; }).join('');
    }

    function inputFor(resultId, index) {
        return doc.querySelector('[data-audio-name="' + resultId + ':' + index + '"]');
    }

    function setDraft(resultId, index, value) {
        drafts[resultId] = drafts[resultId] || {};
        drafts[resultId][String(index)] = value;
    }

    function onNameInput(input) {
        var parts = input.getAttribute('data-audio-name').split(':');
        setDraft(parts[0], parts[1], input.value);
        var found = findRecord(parts[0]);
        if (found) refreshGroupView(found.group);
    }

    function recordNames(record) {
        var names = {};
        record.speakers.forEach(function (speaker) { names[String(speaker.index)] = draftValue(record, speaker, drafts); });
        return names;
    }

    function saveRecord(resultId) {
        var found = findRecord(resultId);
        if (!found) return Promise.resolve(false);
        var record = found.record;
        var names = recordNames(record);
        var check = validateNames(names, record.speakers);
        record.speakers.forEach(function (speaker) {
            var input = inputFor(resultId, speaker.index);
            if (input) input.setAttribute('aria-invalid', String(check.indexes.indexOf(String(speaker.index)) !== -1));
        });
        var errorNode = doc.querySelector('[data-audio-record-error="' + resultId + '"]');
        if (!check.ok) {
            if (errorNode) { errorNode.textContent = check.message; errorNode.classList.remove('hidden'); }
            openRecords[resultId] = true;
            var card = doc.querySelector('[data-audio-record="' + resultId + '"]');
            if (card) card.setAttribute('data-open', 'true');
            return Promise.resolve(false);
        }
        if (errorNode) errorNode.classList.add('hidden');
        return call('audio_apply_names', resultId, namesPayload(names)).then(function (res) {
            if (!res || !res.ok) {
                if (errorNode) { errorNode.textContent = (res && res.message) || errorMessage(res && res.code); errorNode.classList.remove('hidden'); }
                return false;
            }
            delete drafts[resultId];
            return true;
        });
    }

    function afterSave(count, failed) {
        return refreshRoster().then(function () {
            setText('audio-rename-error', failed ? 'Не удалось сохранить записей: ' + failed + '. Откройте их и посмотрите сообщение.' : '');
            setText('audio-rename-done', count ? 'Имена сохранены в записях: ' + count + '. Документы и дешифратор обновлены.' : '');
        });
    }

    function saveOne(resultId) {
        saveRecord(resultId).then(function (ok) { afterSave(ok ? 1 : 0, ok ? 0 : 1); });
    }

    function saveAll(key) {
        var group = findGroup(key);
        if (!group) return;
        var targets = group.records.filter(function (record) { return isDirty(record, drafts); });
        if (!targets.length) { setText('audio-rename-done', ''); setText('audio-rename-error', 'Нет несохранённых имён.'); return; }
        var okCount = 0;
        var failed = 0;
        var chain = Promise.resolve();
        targets.forEach(function (record) {
            chain = chain.then(function () {
                return saveRecord(record.result_id).then(function (ok) { if (ok) okCount += 1; else failed += 1; });
            });
        });
        chain.then(function () { afterSave(okCount, failed); });
    }

    function toggleRecord(resultId) {
        var card = doc.querySelector('[data-audio-record="' + resultId + '"]');
        if (!card) return;
        var open = card.getAttribute('data-open') !== 'true';
        card.setAttribute('data-open', String(open));
        openRecords[resultId] = open;
        var head = card.querySelector('[data-audio-toggle]');
        if (head) head.setAttribute('aria-expanded', String(open));
    }

    function openUnsigned(key) {
        var group = findGroup(key);
        if (!group) return;
        group.records.forEach(function (record) {
            if (recordStatus(record, drafts) === 'signed') return;
            openRecords[record.result_id] = true;
            var card = doc.querySelector('[data-audio-record="' + record.result_id + '"]');
            if (card) { card.setAttribute('data-open', 'true'); var head = card.querySelector('[data-audio-toggle]'); if (head) head.setAttribute('aria-expanded', 'true'); }
        });
    }

    // Подставить имя в остальные записи папки — только после второго нажатия: голоса программа не сопоставляет.
    function propagate(button) {
        var spec = button.getAttribute('data-audio-propagate');
        var parts = spec.split(':');
        var input = inputFor(parts[0], parts[1]);
        var typed = input ? normalizedName(input.value) : '';
        if (!typed) { setText('audio-rename-error', 'Сначала введите имя.'); return; }
        if (propagateArmed.key !== spec) {
            if (propagateArmed.timer) clearTimeout(propagateArmed.timer);
            propagateArmed.key = spec;
            button.textContent = 'Точно? Нажмите ещё раз';
            setText('audio-rename-error', 'Говорящий с этим номером в других записях может быть другим человеком. Нажмите кнопку ещё раз, если уверены.');
            propagateArmed.timer = setTimeout(function () { propagateArmed.key = null; button.textContent = 'Для всех записей'; }, 5000);
            return;
        }
        clearTimeout(propagateArmed.timer);
        propagateArmed.key = null;
        button.textContent = 'Для всех записей';
        var found = findRecord(parts[0]);
        if (!found) return;
        var index = Number(parts[1]);
        var plan = propagateName(found.group, parts[0], index, typed, drafts);
        Object.keys(plan.drafts).forEach(function (rid) {
            setDraft(rid, index, typed);
            var other = inputFor(rid, index);
            if (other) other.value = typed;
        });
        refreshGroupView(found.group);
        setText('audio-rename-error', '');
        setText('audio-rename-done', plan.applied
            ? 'Имя подставлено в записей: ' + plan.applied + (plan.skipped ? ' (пропущено: ' + plan.skipped + ' — там говорящий уже назван или имя занято). Проверьте и нажмите «Сохранить все имена».' : '. Проверьте и нажмите «Сохранить все имена».')
            : 'Подставлять некуда: в остальных записях этот говорящий уже назван или имя занято.');
    }

    // Фрагмент голоса из исходной записи (читается локально, в программе).
    function stopPlayer() {
        if (player.audio) { try { player.audio.pause(); } catch (e) { /* уже остановлен */ } }
        var prev = player.key && doc.querySelector('[data-audio-play="' + player.key + '"]');
        if (prev) prev.textContent = 'Слушать';
        player = { audio: null, key: null };
    }

    function play(button) {
        var spec = button.getAttribute('data-audio-play');
        var parts = spec.split(':');
        var message = doc.querySelector('[data-audio-voice-msg="' + spec + '"]');
        if (message) message.classList.add('hidden');
        if (player.key === spec) { stopPlayer(); return; }
        stopPlayer();
        button.textContent = 'Загрузка…';
        player.key = spec;
        call('audio_get_voice_sample', parts[0], Number(parts[1])).then(function (res) {
            if (player.key !== spec) return;
            if (!res || !res.ok || !res.audio) {
                stopPlayer();
                if (message) { message.textContent = 'Фрагмент недоступен: исходная запись не найдена или компоненты звука не установлены.'; message.classList.remove('hidden'); }
                return;
            }
            var audio = new root.Audio(res.audio);
            player.audio = audio;
            button.textContent = 'Стоп';
            audio.addEventListener('ended', stopPlayer);
            var started = audio.play();
            if (started && started.catch) started.catch(function () { stopPlayer(); });
        });
    }

    function openProtocol() {
        call('audio_open_protocol').then(function (res) {
            if (!res || !res.ok) {
                if (res && res.code === 'E_CANCELLED') return;
                setText('audio-rename-error', (res && res.message) || errorMessage(res && res.code));
                return;
            }
            setText('audio-rename-error', '');
            refreshRoster().then(function () { if (res.result_id) { openRecords[res.result_id] = true; renderRoster(); } });
        });
    }

    function openResults() {
        call('audio_open_results_folder').then(function (res) {
            if (!res || !res.ok) {
                if (res && res.code === 'E_CANCELLED') return;
                setText('audio-rename-error', (res && res.message) || errorMessage(res && res.code));
                return;
            }
            setText('audio-rename-error', '');
            setText('audio-rename-done', 'Найдено протоколов: ' + (res.count | 0));
            refreshRoster();
        });
    }

    function onClick(event) {
        var target = event.target && event.target.closest ? event.target.closest('[data-audio-cancel],[data-audio-reveal],[data-audio-cancel-folder],[data-audio-reveal-folder],[data-audio-toggle],[data-audio-save],[data-audio-save-all],[data-audio-open-unsigned],[data-audio-propagate],[data-audio-play]') : null;
        if (!target) return;
        if (target.hasAttribute('data-audio-cancel')) call('audio_cancel', target.getAttribute('data-audio-cancel'));
        else if (target.hasAttribute('data-audio-reveal')) call('audio_reveal', target.getAttribute('data-audio-reveal'));
        else if (target.hasAttribute('data-audio-cancel-folder')) call('audio_cancel_folder', target.getAttribute('data-audio-cancel-folder'));
        else if (target.hasAttribute('data-audio-reveal-folder')) call('audio_reveal_folder', target.getAttribute('data-audio-reveal-folder'));
        else if (target.hasAttribute('data-audio-toggle')) toggleRecord(target.getAttribute('data-audio-toggle'));
        else if (target.hasAttribute('data-audio-save')) saveOne(target.getAttribute('data-audio-save'));
        else if (target.hasAttribute('data-audio-save-all')) saveAll(target.getAttribute('data-audio-save-all'));
        else if (target.hasAttribute('data-audio-open-unsigned')) openUnsigned(target.getAttribute('data-audio-open-unsigned'));
        else if (target.hasAttribute('data-audio-propagate')) propagate(target);
        else if (target.hasAttribute('data-audio-play')) play(target);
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
        applyOptionsToDom();
        var tab = el('tab-audio');
        tab.addEventListener('click', onClick);
        tab.addEventListener('input', function (event) {
            var input = event.target && event.target.closest ? event.target.closest('[data-audio-name]') : null;
            if (input) onNameInput(input);
        });
        ['audio-fmt-docx', 'audio-fmt-md', 'audio-fmt-txt', 'audio-decoder', 'audio-report-md', 'audio-report-txt'].forEach(function (id) {
            var box = el(id);
            if (box) box.addEventListener('change', onOptionsChanged);
        });
        Array.prototype.forEach.call(doc.querySelectorAll('[data-audio-mode]'), function (radio) {
            radio.addEventListener('change', onOptionsChanged);
        });
        var drop = el('dropzone-audio');
        if (drop) drop.addEventListener('keydown', function (event) {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                call('open_file_dialog', 'audio_media');
            }
        });
        if (typeof root.setupDropzone === 'function') {
            root.setupDropzone('dropzone-audio', 'is-drag', 'audio_media');
            root.setupDropzone('audio-folder-dropzone', 'is-drag', 'audio_folder');
        }
        var pick = el('btn-audio-select-folder');
        if (pick) pick.addEventListener('click', chooseFolder);
        var open = el('btn-audio-open-protocol');
        if (open) open.addEventListener('click', openProtocol);
        var results = el('btn-audio-open-results');
        if (results) results.addEventListener('click', openResults);
        if (api()) start(); else root.addEventListener('pywebviewready', start, { once: true });
    }

    function start() {
        refreshCapabilities();
        call('audio_get_options').then(function (res) {
            if (res && res.ok && res.options) { options = normalizeOptions(res.options); applyOptionsToDom(); }
        });
        call('audio_get_state').then(function (state) { if (state && state.jobs) renderState(state); });
    }

    root.audioOnState = onState;
    root.audioFolderStatus = audioFolderStatus;
    root.AudioTab = AudioTab;
    if (typeof module !== 'undefined' && module.exports) module.exports = AudioTab;
    if (doc) {
        if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', init); else init();
    }
})(typeof window !== 'undefined' ? window : globalThis);
