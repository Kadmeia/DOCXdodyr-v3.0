//! Подкоманда `transcribe` (раздел 5.2): запуск crispasr с флагами образца, события стадий и
//! прогресса по маркерам `run.log`, выбор сборки (обычная или legacy) на x86_64.
//!
//! Журнал crispasr содержит речь, поэтому читается только построчно по шаблонам маркеров;
//! наружу (stdout, `error.log_tail`) попадают лишь строки из белого списка (решение D10).

use std::ffi::{OsStr, OsString};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde_json::json;

use crate::cancel::{CancelWatch, Signal};
use crate::isolation::{self, Launch};
use crate::prepare::{emit, io_failure, run_log, Failure};
use crate::protocol::{error_event_with_tail, ErrorCode};

const GIGAAM: &str = "gigaam-v4-e2e-rnnt-q8_0.gguf";
const SILERO: &str = "ggml-silero-v6.2.0.bin";
const NEMOTRON: &str = "Nemotron-3-Diarization.q8_0.gguf";
const POLL_INTERVAL: Duration = Duration::from_millis(25);
const PROGRESS_INTERVAL: Duration = Duration::from_millis(250);
const APPCONTAINER_STARTUP_GRACE: Duration = Duration::from_millis(150);
const STATUS_ACCESS_VIOLATION: i32 = 0xC000_0005_u32 as i32;
const STATUS_ILLEGAL_INSTRUCTION: i32 = 0xC000_001D_u32 as i32;
const STATUS_ACCESS_DENIED: i32 = 0xC000_0022_u32 as i32;
const STATUS_INVALID_IMAGE_FORMAT: i32 = 0xC000_007B_u32 as i32;
const STATUS_DLL_NOT_FOUND: i32 = 0xC000_0135_u32 as i32;
const STATUS_DLL_INIT_FAILED: i32 = 0xC000_0142_u32 as i32;
/// Сколько байт журнала разбирается за один опрос.
const LOG_CHUNK: usize = 1 << 20;
/// Сколько байт журнала просматривается в поисках отказа по набору инструкций.
const REFUSAL_SCAN_LIMIT: usize = 256 * 1024;
/// Сколько байт конца журнала читается для `log_tail`.
const TAIL_READ: u64 = 64 * 1024;
const LOG_TAIL_MAX: usize = 2048;
/// Префиксы строк журнала, которые разрешено показывать в `log_tail` (D10, без учёта регистра).
const TAIL_PREFIXES: [&str; 8] = [
    "crispasr", "ggml", "gigaam", "whisper_", "error", "warning", "failed", "usage",
];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Build {
    Normal,
    Legacy,
}

impl Build {
    fn as_str(self) -> &'static str {
        match self {
            Build::Normal => "normal",
            Build::Legacy => "legacy",
        }
    }

    fn dir(self) -> &'static str {
        match self {
            Build::Normal => "crispasr",
            Build::Legacy => "crispasr-legacy",
        }
    }
}

/// Набор инструкций процессора, нужный обычной сборке.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CpuFlags {
    pub avx: bool,
    pub avx2: bool,
    pub fma: bool,
    pub f16c: bool,
}

impl CpuFlags {
    pub const ALL: CpuFlags = CpuFlags {
        avx: true,
        avx2: true,
        fma: true,
        f16c: true,
    };

    fn complete(self) -> bool {
        self.avx && self.avx2 && self.fma && self.f16c
    }
}

/// Платформа запуска: legacy-сборка существует только для x86_64.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Platform {
    pub x86_64: bool,
    pub cpu: CpuFlags,
}

impl Platform {
    pub fn detect() -> Platform {
        #[cfg(feature = "test-helpers")]
        if let Some(value) = std::env::var_os("DOCXDODYR_TEST_X86_FEATURES") {
            return Platform::from_test_value(&value.to_string_lossy());
        }
        Platform::real()
    }

    #[cfg(target_arch = "x86_64")]
    fn real() -> Platform {
        Platform {
            x86_64: true,
            cpu: CpuFlags {
                avx: is_x86_feature_detected!("avx"),
                avx2: is_x86_feature_detected!("avx2"),
                fma: is_x86_feature_detected!("fma"),
                f16c: is_x86_feature_detected!("f16c"),
            },
        }
    }

    #[cfg(not(target_arch = "x86_64"))]
    fn real() -> Platform {
        Platform {
            x86_64: false,
            cpu: CpuFlags::ALL,
        }
    }

    /// Только для тестов: `none` — не x86_64, иначе список флагов через запятую.
    #[cfg(feature = "test-helpers")]
    fn from_test_value(value: &str) -> Platform {
        if value == "none" {
            return Platform {
                x86_64: false,
                cpu: CpuFlags::ALL,
            };
        }
        let has = |name: &str| value.split(',').any(|part| part == name);
        Platform {
            x86_64: true,
            cpu: CpuFlags {
                avx: has("avx"),
                avx2: has("avx2"),
                fma: has("fma"),
                f16c: has("f16c"),
            },
        }
    }
}

/// Какую сборку запускать первой: legacy — сразу, если процессору не хватает набора инструкций.
pub fn select_initial_build(platform: &Platform) -> Build {
    if platform.x86_64 && !platform.cpu.complete() {
        Build::Legacy
    } else {
        Build::Normal
    }
}

/// Повтор с legacy возможен один раз и только после отказа обычной сборки на x86_64.
pub fn may_retry_with_legacy(platform: &Platform, build: Build) -> bool {
    platform.x86_64 && build == Build::Normal
}

/// Строка журнала до начала распознавания говорит об отказе по набору инструкций.
fn is_refusal_line(line: &str) -> bool {
    line.to_lowercase().contains("lacks") || line.contains("compiled for AVX2")
}

fn read_log_prefix(log: &Path, start: u64, limit: usize) -> String {
    let Ok(mut file) = File::open(log) else {
        return String::new();
    };
    if file.seek(SeekFrom::Start(start)).is_err() {
        return String::new();
    }
    let mut buffer = Vec::new();
    if file.take(limit as u64).read_to_end(&mut buffer).is_err() {
        return String::new();
    }
    String::from_utf8_lossy(&buffer).into_owned()
}

fn log_bytes_written(log: &Path, start: u64) -> u64 {
    std::fs::metadata(log)
        .map(|m| m.len().saturating_sub(start))
        .unwrap_or(0)
}

/// Ищет маркеры отказа в начале журнала (до строки `crispasr: audio:`).
fn log_has_refusal(log: &Path, start: u64) -> bool {
    for line in read_log_prefix(log, start, REFUSAL_SCAN_LIMIT).lines() {
        if line.starts_with("crispasr: audio:") {
            return false;
        }
        if is_refusal_line(line) {
            return true;
        }
    }
    false
}

fn log_reached_audio(log: &Path, start: u64) -> bool {
    read_log_prefix(log, start, REFUSAL_SCAN_LIMIT)
        .lines()
        .any(|line| line.starts_with("crispasr: audio:"))
}

fn text_has_no_speech(text: &str) -> bool {
    let lower = text.to_lowercase();
    lower.contains("no speech detected") || lower.contains("final speech segments after filtering: 0")
}

fn log_has_no_speech(log: &Path, start: u64) -> bool {
    text_has_no_speech(&read_log_prefix(log, start, REFUSAL_SCAN_LIMIT))
        || text_has_no_speech(&read_log_tail_raw(log, start))
}

fn is_appcontainer_startup_crash(code: Option<i32>) -> bool {
    matches!(code, Some(STATUS_DLL_INIT_FAILED | STATUS_ACCESS_DENIED))
}

fn is_illegal_instruction(code: Option<i32>) -> bool {
    code == Some(STATUS_ILLEGAL_INSTRUCTION)
}

fn exit_reason(code: Option<i32>) -> Option<&'static str> {
    match code {
        Some(STATUS_ACCESS_VIOLATION) => Some("access_violation"),
        Some(STATUS_DLL_NOT_FOUND) => Some("dll_not_found"),
        Some(STATUS_DLL_INIT_FAILED) => Some("dll_init_failed"),
        Some(STATUS_INVALID_IMAGE_FORMAT) => Some("bad_image"),
        Some(STATUS_ILLEGAL_INSTRUCTION) => Some("illegal_instruction"),
        Some(STATUS_ACCESS_DENIED) => Some("access_denied"),
        _ => None,
    }
}

fn format_exit_line(code: Option<i32>, build: Build, mode: isolation::Mode) -> String {
    match code {
        Some(c) => format!(
            "crispasr: exited with code {c} (0x{:08X}, build={}, isolation={})",
            c as u32,
            build.as_str(),
            mode.as_str()
        ),
        None => format!(
            "crispasr: terminated by signal (build={}, isolation={})",
            build.as_str(),
            mode.as_str()
        ),
    }
}

// ---------------------------------------------------------------------------
// Разбор строк журнала.
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Stage {
    Vad,
    Asr,
    Diarize,
}

impl Stage {
    fn as_str(self) -> &'static str {
        match self {
            Stage::Vad => "vad",
            Stage::Asr => "asr",
            Stage::Diarize => "diarize",
        }
    }
}

/// `crispasr: progress =  25% (1/4 slices)` → 25 (формат проверен на реальном выводе `-pp`).
fn parse_progress(line: &str) -> Option<u32> {
    let rest = line.strip_prefix("crispasr: progress =")?.trim_start();
    let digits: String = rest.chars().take_while(char::is_ascii_digit).collect();
    if digits.is_empty() || !rest[digits.len()..].starts_with('%') {
        return None;
    }
    digits.parse::<u32>().ok().map(|p| p.min(100))
}

fn parse_stage(line: &str) -> Option<Stage> {
    if line.starts_with("crispasr[diarize]") || line.contains("sortformer global pass") {
        Some(Stage::Diarize)
    } else if line.starts_with("crispasr: processing") && line.contains("slice") {
        Some(Stage::Asr)
    } else if line.starts_with("whisper_vad_segments_from_samples")
        || line.starts_with("whisper_vad_detect_speech_impl: detecting")
    {
        Some(Stage::Vad)
    } else {
        None
    }
}

/// Строки белого списка D10, без `failed to enumerate`, не длиннее 2 КБ (берётся конец).
pub fn filter_log_tail(text: &str) -> String {
    let mut kept: Vec<&str> = Vec::new();
    for line in text.lines() {
        let line = line.trim_end();
        let lower = line.trim_start().to_lowercase();
        if lower.contains("failed to enumerate") {
            continue;
        }
        if TAIL_PREFIXES.iter().any(|p| lower.starts_with(p)) {
            kept.push(line.trim_start());
        }
    }
    let mut total = 0usize;
    let mut start = kept.len();
    while start > 0 {
        let add = kept[start - 1].len() + 1;
        if total + add > LOG_TAIL_MAX {
            break;
        }
        total += add;
        start -= 1;
    }
    let mut joined = kept[start..].join("\n");
    if joined.is_empty() {
        if let Some(last) = kept.last() {
            joined = (*last).to_owned();
        }
    }
    if joined.len() > LOG_TAIL_MAX {
        let mut cut = joined.len() - LOG_TAIL_MAX;
        while !joined.is_char_boundary(cut) {
            cut += 1;
        }
        joined = joined[cut..].to_owned();
    }
    joined
}

fn read_log_tail_raw(log: &Path, start: u64) -> String {
    let Ok(mut file) = File::open(log) else {
        return String::new();
    };
    let Ok(len) = file.metadata().map(|m| m.len()) else {
        return String::new();
    };
    let from = len.saturating_sub(TAIL_READ).max(start);
    if file.seek(SeekFrom::Start(from)).is_err() {
        return String::new();
    }
    let mut buffer = Vec::new();
    if file.read_to_end(&mut buffer).is_err() {
        return String::new();
    }
    let text = String::from_utf8_lossy(&buffer);
    // Первая строка могла быть обрезана посередине.
    if from > start {
        text.split_once('\n')
            .map_or("", |(_, rest)| rest)
            .to_owned()
    } else {
        text.into_owned()
    }
}

fn read_log_tail(log: &Path, start: u64) -> String {
    filter_log_tail(&read_log_tail_raw(log, start))
}

fn append_exit_line(mut tail: String, line: &str) -> String {
    if !tail.is_empty() {
        tail.push('\n');
    }
    tail.push_str(line);
    if tail.len() > LOG_TAIL_MAX {
        let mut cut = tail.len() - LOG_TAIL_MAX;
        while !tail.is_char_boundary(cut) {
            cut += 1;
        }
        tail = tail[cut..].to_owned();
    }
    tail
}

/// Читает новые строки `run.log` и превращает маркеры в события.
struct LogWatch {
    path: PathBuf,
    start: u64,
    offset: u64,
    partial: Vec<u8>,
    stage: Option<Stage>,
    last_progress: Option<Instant>,
}

impl LogWatch {
    fn new(path: PathBuf) -> LogWatch {
        let start = std::fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
        LogWatch {
            path,
            start,
            offset: start,
            partial: Vec::new(),
            stage: None,
            last_progress: None,
        }
    }

    fn pump(&mut self, out: &mut impl Write) {
        loop {
            let Ok(mut file) = File::open(&self.path) else {
                return;
            };
            if file.seek(SeekFrom::Start(self.offset)).is_err() {
                return;
            }
            let mut buffer = Vec::new();
            if file
                .take(LOG_CHUNK as u64)
                .read_to_end(&mut buffer)
                .is_err()
                || buffer.is_empty()
            {
                return;
            }
            self.offset += buffer.len() as u64;
            self.partial.extend_from_slice(&buffer);
            while let Some(at) = self.partial.iter().position(|b| *b == b'\n') {
                let raw: Vec<u8> = self.partial.drain(..=at).collect();
                let line = String::from_utf8_lossy(&raw);
                self.handle(line.trim_end_matches(['\n', '\r']), out);
            }
            if buffer.len() < LOG_CHUNK {
                return;
            }
        }
    }

    fn handle(&mut self, line: &str, out: &mut impl Write) {
        if let Some(stage) = parse_stage(line) {
            if self.stage.is_none_or(|current| stage > current) {
                self.stage = Some(stage);
                emit(out, &json!({"event": "stage", "name": stage.as_str()}));
            }
        }
        if let Some(percent) = parse_progress(line) {
            let now = Instant::now();
            let due = self
                .last_progress
                .is_none_or(|last| now.duration_since(last) >= PROGRESS_INTERVAL);
            if due || percent >= 100 {
                self.last_progress = Some(now);
                emit(
                    out,
                    &json!({"event": "progress", "stage": "asr", "percent": percent}),
                );
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Аргументы, окружение, пути.
// ---------------------------------------------------------------------------

#[derive(Debug, PartialEq, Eq)]
struct Options {
    language: String,
    threads: u32,
}

fn parse_options(rest: &[OsString]) -> Result<Options, &'static str> {
    let mut language = "ru".to_owned();
    let mut threads = 4u32;
    let mut iter = rest.iter();
    while let Some(arg) = iter.next() {
        match arg.to_str() {
            Some("--language") => {
                let value = iter
                    .next()
                    .and_then(|v| v.to_str())
                    .ok_or("missing value")?;
                let valid = (2..=8).contains(&value.len())
                    && value.chars().all(|c| c.is_ascii_alphabetic() || c == '-');
                if !valid {
                    return Err("invalid language");
                }
                language = value.to_owned();
            }
            Some("--threads") => {
                let value = iter
                    .next()
                    .and_then(|v| v.to_str())
                    .ok_or("missing value")?;
                threads = value
                    .parse::<u32>()
                    .ok()
                    .filter(|n| (1..=256).contains(n))
                    .ok_or("invalid threads")?;
            }
            _ => return Err("unexpected argument"),
        }
    }
    Ok(Options { language, threads })
}

/// Пути, которые попадают в аргументы crispasr.
struct ArgPaths {
    wav: OsString,
    cache: OsString,
    result: OsString,
    gigaam: OsString,
    silero: OsString,
    nemotron: OsString,
}

/// Аргументы crispasr — флаги образца `protokol.sh` дословно плюс `-pp` (раздел 5.2).
fn build_args(paths: &ArgPaths, options: &Options) -> Vec<OsString> {
    let mut args: Vec<OsString> = Vec::new();
    let mut push = |value: &OsStr| args.push(value.to_owned());
    push("--backend".as_ref());
    push("gigaam".as_ref());
    push("-m".as_ref());
    push(&paths.gigaam);
    push("-f".as_ref());
    push(&paths.wav);
    push("-l".as_ref());
    push(options.language.as_ref());
    push("-t".as_ref());
    push(options.threads.to_string().as_ref());
    push("--vad".as_ref());
    push("-vm".as_ref());
    push(&paths.silero);
    push("-vmsd".as_ref());
    push("20".as_ref());
    push("--cache-dir".as_ref());
    push(&paths.cache);
    push("--diarize".as_ref());
    push("--diarize-method".as_ref());
    push("sortformer".as_ref());
    push("--diarize-model".as_ref());
    push(&paths.nemotron);
    push("-ojf".as_ref());
    push("-of".as_ref());
    push(&paths.result);
    push("-pp".as_ref());
    args
}

type EnvVars = Vec<(OsString, OsString)>;

/// Окружение macOS и Linux (раздел 10.1): ничего лишнего от родителя.
fn unix_env(work: &Path) -> EnvVars {
    vec![
        ("HOME".into(), work.join("home").into_os_string()),
        ("TMPDIR".into(), work.join("tmp").into_os_string()),
        ("PATH".into(), "/usr/bin:/bin".into()),
        ("LANG".into(), "ru_RU.UTF-8".into()),
    ]
}

/// Окружение Windows (разделы 5 и 10.2): пустое окружение ломает Winsock и CRT, поэтому
/// системные переменные берутся явно.
fn windows_env(work: &Path, exe_dir: &Path, get: impl Fn(&str) -> Option<OsString>) -> EnvVars {
    let mut env: EnvVars = Vec::new();
    for name in ["SystemRoot", "SystemDrive", "windir"] {
        if let Some(value) = get(name) {
            env.push((name.into(), value));
        }
    }
    let system_root = get("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    let temp = work.join("tmp").into_os_string();
    env.push(("TEMP".into(), temp.clone()));
    env.push(("TMP".into(), temp));
    // CreateProcessW для AppContainer дописывает в блок пути контейнера и без профильных
    // переменных отвечает ERROR_ENVVAR_NOT_FOUND; настоящий профиль не передаётся.
    for (name, value) in profile_env(work) {
        env.push((name, value));
    }
    let mut path = system_root;
    path.push("\\System32;");
    path.push(exe_dir);
    env.push(("PATH".into(), path));
    for name in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"] {
        env.push((name.into(), "http://127.0.0.1:9".into()));
    }
    env.push(("NO_PROXY".into(), "".into()));
    env.push(("HF_HUB_OFFLINE".into(), "1".into()));
    env
}

/// Профильные переменные Windows, указывающие внутрь `work/profile`.
pub fn profile_env(work: &Path) -> EnvVars {
    let profile = work.join("profile");
    vec![
        ("USERPROFILE".into(), profile.clone().into_os_string()),
        (
            "LOCALAPPDATA".into(),
            profile.join("AppData").join("Local").into_os_string(),
        ),
        (
            "APPDATA".into(),
            profile.join("AppData").join("Roaming").into_os_string(),
        ),
    ]
}

fn child_env(work: &Path, exe_dir: &Path) -> EnvVars {
    if cfg!(windows) {
        windows_env(work, exe_dir, |name| std::env::var_os(name))
    } else {
        unix_env(work)
    }
}

/// Путь модели для crispasr: на Windows не-ASCII пути передаются коротким именем 8.3.
#[cfg(windows)]
fn model_arg(path: &Path) -> Result<OsString, Failure> {
    use std::os::windows::ffi::{OsStrExt, OsStringExt};
    use windows_sys::Win32::Storage::FileSystem::GetShortPathNameW;

    let non_ascii =
        || Failure::new(ErrorCode::Assets, "model path is not ASCII").with_reason("non_ascii_path");
    if path.to_str().is_some_and(str::is_ascii) {
        return Ok(path.as_os_str().to_owned());
    }
    let wide: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
    // SAFETY: wide завершён нулём; буфер достаточного размера проверяется по возвращённой длине.
    let short = unsafe {
        let needed = GetShortPathNameW(wide.as_ptr(), std::ptr::null_mut(), 0);
        if needed == 0 {
            return Err(non_ascii());
        }
        let mut buffer = vec![0u16; needed as usize];
        let written = GetShortPathNameW(wide.as_ptr(), buffer.as_mut_ptr(), needed);
        if written == 0 || written >= needed {
            return Err(non_ascii());
        }
        buffer.truncate(written as usize);
        OsString::from_wide(&buffer)
    };
    if short.to_str().is_some_and(str::is_ascii) {
        Ok(short)
    } else {
        Err(non_ascii())
    }
}

#[cfg(not(windows))]
fn model_arg(path: &Path) -> Result<OsString, Failure> {
    Ok(path.as_os_str().to_owned())
}

fn crispasr_binary(assets: &Path, build: Build) -> PathBuf {
    let name = if cfg!(windows) {
        "crispasr.exe"
    } else {
        "crispasr"
    };
    assets.join("bin").join(build.dir()).join(name)
}

// ---------------------------------------------------------------------------
// Выполнение.
// ---------------------------------------------------------------------------

struct Done {
    peak_rss_bytes: u64,
    elapsed_ms: u128,
    build: Build,
}

struct Fail {
    failure: Failure,
    log_tail: String,
}

impl From<Failure> for Fail {
    fn from(failure: Failure) -> Fail {
        Fail {
            failure,
            log_tail: String::new(),
        }
    }
}

pub fn run(rest: &[OsString], work: &Path, assets: &Path, out: &mut impl Write) -> i32 {
    run_with(
        rest,
        work,
        assets,
        out,
        Platform::detect(),
        &CancelWatch::from_stdin(),
    )
}

pub fn run_with(
    rest: &[OsString],
    work: &Path,
    assets: &Path,
    out: &mut impl Write,
    platform: Platform,
    cancel: &CancelWatch,
) -> i32 {
    let options = match parse_options(rest) {
        Ok(options) => options,
        Err(message) => {
            emit(
                out,
                &error_event_with_tail(ErrorCode::Usage, message, None, ""),
            );
            return ErrorCode::Usage.exit_code();
        }
    };
    match transcribe(&options, work, assets, out, platform, cancel) {
        Ok(done) => {
            emit(
                out,
                &json!({
                    "event": "done",
                    "peak_rss_bytes": done.peak_rss_bytes,
                    "elapsed_ms": done.elapsed_ms as u64,
                    "build": done.build.as_str(),
                }),
            );
            0
        }
        Err(fail) => {
            emit(
                out,
                &error_event_with_tail(
                    fail.failure.code,
                    fail.failure.message,
                    fail.failure.reason,
                    &fail.log_tail,
                ),
            );
            fail.failure.code.exit_code()
        }
    }
}

/// Отмена (`cancel`) и закрытый stdin (родитель умер) завершают работу с `E_CANCELLED`.
fn check_cancel(cancel: &CancelWatch) -> Result<(), Fail> {
    match cancel.signal() {
        Signal::Idle => Ok(()),
        Signal::Cancel | Signal::ParentGone => {
            Err(Failure::new(ErrorCode::Cancelled, "cancelled").into())
        }
    }
}

fn absolute_work(work: &Path) -> Result<PathBuf, Failure> {
    let resolved = if cfg!(windows) {
        std::path::absolute(work)
    } else {
        std::fs::canonicalize(work)
    };
    resolved.map_err(|_| Failure::new(ErrorCode::InputMissing, "work directory is not available"))
}

fn transcribe(
    options: &Options,
    work: &Path,
    assets: &Path,
    out: &mut impl Write,
    platform: Platform,
    cancel: &CancelWatch,
) -> Result<Done, Fail> {
    let started = Instant::now();
    let work = absolute_work(work)?;
    if !work.join("audio16k.wav").is_file() {
        return Err(Failure::new(ErrorCode::InputMissing, "audio16k.wav is not available").into());
    }
    let models = assets.join("models");
    let model_paths = [GIGAAM, SILERO, NEMOTRON].map(|name| models.join(name));
    let mut initial = select_initial_build(&platform);
    if !crispasr_binary(assets, initial).is_file() || model_paths.iter().any(|p| !p.is_file()) {
        return Err(Failure::new(ErrorCode::Assets, "crispasr or models are missing").into());
    }
    for dir in ["home", "tmp", "cache"] {
        std::fs::create_dir_all(work.join(dir))
            .map_err(|e| io_failure(&e, "cannot create work directory"))?;
    }

    let relative = cfg!(windows);
    let work_arg = |name: &str| -> OsString {
        if relative {
            name.into()
        } else {
            work.join(name).into_os_string()
        }
    };
    let [gigaam, silero, nemotron] = model_paths;
    let paths = ArgPaths {
        wav: work_arg("audio16k.wav"),
        cache: work_arg("cache"),
        result: work_arg("result"),
        gigaam: model_arg(&gigaam)?,
        silero: model_arg(&silero)?,
        nemotron: model_arg(&nemotron)?,
    };
    let args = build_args(&paths, options);
    let log_path = work.join("run.log");
    let result_path = work.join("result.json");

    let mut announced = false;
    let mut force_unisolated = false;
    let mut attempts = 0;
    loop {
        attempts += 1;
        check_cancel(cancel)?;
        let build = initial;
        let program = crispasr_binary(assets, build);
        let bin_dir = program.parent().unwrap_or(assets).to_path_buf();
        let launch = Launch {
            program: &program,
            args: args.clone(),
            work: &work,
            bin_dir: &bin_dir,
            models_dir: &models,
        };
        let wrapped = if force_unisolated {
            isolation::unisolated(&launch, "appcontainer_launch")
        } else {
            isolation::wrap(&launch)?
        };

        let mut watch = LogWatch::new(log_path.clone());
        let log_start = watch.start;
        let log = run_log(&work).map_err(|e| io_failure(&e, "cannot open run.log"))?;
        let (mut running, mut wrapped) =
            isolation::start(&launch, wrapped, &work, &child_env(&work, &bin_dir), &log).map_err(
                |e| {
                    if e.kind() == std::io::ErrorKind::NotFound {
                        Failure::new(ErrorCode::Assets, "crispasr cannot be started")
                    } else {
                        Failure::new(ErrorCode::AsrFailed, "crispasr cannot be started")
                    }
                },
            )?;
        drop(log);
        let mut early_exit = None;
        if wrapped.mode == isolation::Mode::AppContainer && !announced {
            // Если AppContainer-процесс падает при инициализации DLL (0xC0000142 / 0xC0000022)
            // ещё до записи в журнал, повторяем без AppContainer и объявляем итоговый режим.
            let grace_start = Instant::now();
            while grace_start.elapsed() < APPCONTAINER_STARTUP_GRACE {
                if let Err(cancelled) = check_cancel(cancel) {
                    running.kill_tree();
                    return Err(cancelled);
                }
                if log_bytes_written(&log_path, log_start) > 0 {
                    break;
                }
                match running.poll() {
                    Ok(Some(exit)) => {
                        if log_bytes_written(&log_path, log_start) == 0
                            && is_appcontainer_startup_crash(exit.code)
                        {
                            force_unisolated = true;
                            let fallback =
                                isolation::unisolated(&launch, "appcontainer_launch");
                            let retry_log =
                                run_log(&work).map_err(|e| io_failure(&e, "cannot open run.log"))?;
                            let (new_running, new_wrapped) = isolation::start(
                                &launch,
                                fallback,
                                &work,
                                &child_env(&work, &bin_dir),
                                &retry_log,
                            )
                            .map_err(|_| {
                                Failure::new(ErrorCode::AsrFailed, "crispasr cannot be started")
                            })?;
                            running = new_running;
                            wrapped = new_wrapped;
                        } else {
                            early_exit = Some(exit);
                        }
                        break;
                    }
                    Ok(None) => std::thread::sleep(POLL_INTERVAL),
                    Err(_) => {
                        running.kill_tree();
                        return Err(
                            Failure::new(ErrorCode::AsrFailed, "crispasr wait failed").into(),
                        );
                    }
                }
            }
        }
        if !announced {
            announced = true;
            emit(
                out,
                &json!({
                    "event": "isolation",
                    "mode": wrapped.mode.as_str(),
                    "reason": wrapped.reason,
                }),
            );
        }

        let exit = if let Some(exit) = early_exit {
            exit
        } else {
            loop {
                if let Err(cancelled) = check_cancel(cancel) {
                    // Убиваем crispasr и всех его потомков, затем выходим с кодом 8.
                    running.kill_tree();
                    return Err(cancelled);
                }
                watch.pump(out);
                match running.poll() {
                    Ok(Some(exit)) => break exit,
                    Ok(None) => std::thread::sleep(POLL_INTERVAL),
                    Err(_) => {
                        running.kill_tree();
                        return Err(
                            Failure::new(ErrorCode::AsrFailed, "crispasr wait failed").into(),
                        );
                    }
                }
            }
        };
        watch.pump(out);

        let has_result = std::fs::metadata(&result_path).is_ok_and(|m| m.len() > 0);
        if exit.code == Some(0) && has_result {
            return Ok(Done {
                peak_rss_bytes: exit.peak_rss_bytes,
                elapsed_ms: started.elapsed().as_millis(),
                build,
            });
        }
        if exit.code == Some(0) && !has_result && log_has_no_speech(&log_path, log_start) {
            return Err(Fail {
                failure: Failure::new(ErrorCode::NoSpeech, "no speech detected"),
                log_tail: read_log_tail(&log_path, log_start),
            });
        }
        let cpu_refused = log_has_refusal(&log_path, log_start)
            || (is_illegal_instruction(exit.code) && !log_reached_audio(&log_path, log_start));
        if attempts == 1
            && may_retry_with_legacy(&platform, build)
            && !has_result
            && exit.code != Some(0)
            && cpu_refused
            && crispasr_binary(assets, Build::Legacy).is_file()
        {
            let _ = std::fs::remove_file(&log_path);
            let _ = std::fs::remove_file(&result_path);
            initial = Build::Legacy;
            continue;
        }
        // Тестовая сборка: код выхода и сырой журнал подставного crispasr (речи там нет).
        #[cfg(feature = "test-helpers")]
        {
            let raw = std::fs::read_to_string(&log_path).unwrap_or_default();
            let tail: String = raw
                .chars()
                .rev()
                .take(1500)
                .collect::<Vec<_>>()
                .into_iter()
                .rev()
                .collect();
            eprintln!(
                "crispasr exit {:?}, mode {}; log: {tail}",
                exit.code,
                wrapped.mode.as_str()
            );
        }
        let mut failure = Failure::new(ErrorCode::AsrFailed, "crispasr failed");
        if let Some(reason) = exit_reason(exit.code) {
            failure = failure.with_reason(reason);
        }
        let exit_line = format_exit_line(exit.code, build, wrapped.mode);
        let log_tail = append_exit_line(read_log_tail(&log_path, log_start), &exit_line);
        return Err(Fail { failure, log_tail });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CPU_NO_AVX2: CpuFlags = CpuFlags {
        avx: true,
        avx2: false,
        fma: true,
        f16c: true,
    };

    #[test]
    fn progress_line_matches_real_crispasr_format() {
        assert_eq!(
            parse_progress("crispasr: progress =  25% (1/4 slices)"),
            Some(25)
        );
        assert_eq!(
            parse_progress("crispasr: progress = 100% (4/4 slices)"),
            Some(100)
        );
        assert_eq!(parse_progress("crispasr: progress = 5%"), Some(5));
        assert_eq!(parse_progress("crispasr: progress = abc%"), None);
        assert_eq!(
            parse_progress("[00:00:01.000 --> 00:00:02.000]  crispasr: progress = 5%"),
            None
        );
        assert_eq!(parse_progress("crispasr: transcribed 61.5s audio"), None);
    }

    #[test]
    fn stage_markers() {
        assert_eq!(
            parse_stage("crispasr: processing 4 slice(s)"),
            Some(Stage::Asr)
        );
        assert_eq!(
            parse_stage("crispasr[diarize]: sortformer global pass — 17 turn(s) over 61.5 s"),
            Some(Stage::Diarize)
        );
        assert_eq!(
            parse_stage(
                "whisper_vad_segments_from_samples: detecting speech timestamps in 984224 samples"
            ),
            Some(Stage::Vad)
        );
        assert_eq!(
            parse_stage("[00:00:00.890 --> 00:00:05.450]  (speaker 0) Доброе утро"),
            None
        );
    }

    #[test]
    fn initial_build_follows_cpu_flags() {
        let arm = Platform {
            x86_64: false,
            cpu: CpuFlags::ALL,
        };
        assert_eq!(select_initial_build(&arm), Build::Normal);
        let modern = Platform {
            x86_64: true,
            cpu: CpuFlags::ALL,
        };
        assert_eq!(select_initial_build(&modern), Build::Normal);
        let old = Platform {
            x86_64: true,
            cpu: CPU_NO_AVX2,
        };
        assert_eq!(select_initial_build(&old), Build::Legacy);
        for missing in 0..4 {
            let mut cpu = CpuFlags::ALL;
            match missing {
                0 => cpu.avx = false,
                1 => cpu.avx2 = false,
                2 => cpu.fma = false,
                _ => cpu.f16c = false,
            }
            let platform = Platform { x86_64: true, cpu };
            assert_eq!(select_initial_build(&platform), Build::Legacy);
        }
        // без x86_64 набор флагов не проверяется
        let odd = Platform {
            x86_64: false,
            cpu: CPU_NO_AVX2,
        };
        assert_eq!(select_initial_build(&odd), Build::Normal);
    }

    #[test]
    fn retry_only_on_x86_normal_build() {
        let x86 = Platform {
            x86_64: true,
            cpu: CpuFlags::ALL,
        };
        let arm = Platform {
            x86_64: false,
            cpu: CpuFlags::ALL,
        };
        assert!(may_retry_with_legacy(&x86, Build::Normal));
        assert!(!may_retry_with_legacy(&x86, Build::Legacy));
        assert!(!may_retry_with_legacy(&arm, Build::Normal));
    }

    #[test]
    fn refusal_markers() {
        assert!(is_refusal_line("crispasr: the CPU lacks avx2"));
        assert!(is_refusal_line("this build was compiled for AVX2 and FMA"));
        assert!(!is_refusal_line("crispasr: audio: 984224 samples"));
    }

    #[test]
    fn tail_keeps_only_whitelisted_lines() {
        let text = "crispasr 0.8\n\
                    ggml_metal_device_init: failed to enumerate devices\n\
                    [00:00:00.890 --> 00:00:05.450]  (speaker 0) Речь\n\
                    Error: boom\n\
                    random\n\
                    WARNING: careful\n\
                    usage: crispasr [options]\n";
        assert_eq!(
            filter_log_tail(text),
            "crispasr 0.8\nError: boom\nWARNING: careful\nusage: crispasr [options]"
        );
    }

    #[test]
    fn tail_is_bounded_and_keeps_the_end() {
        let mut text = String::new();
        for i in 0..500 {
            text.push_str(&format!("crispasr: line number {i:04}\n"));
        }
        let tail = filter_log_tail(&text);
        assert!(tail.len() <= LOG_TAIL_MAX);
        assert!(tail.ends_with("line number 0499"));
        assert!(!tail.contains("line number 0000"));
        let long = format!("error: {}", "я".repeat(5000));
        let tail = filter_log_tail(&long);
        assert!(tail.len() <= LOG_TAIL_MAX);
        assert!(tail.ends_with('я'));
    }

    #[test]
    fn options_defaults_and_validation() {
        let os = |items: &[&str]| items.iter().map(OsString::from).collect::<Vec<_>>();
        assert_eq!(
            parse_options(&[]).unwrap(),
            Options {
                language: "ru".into(),
                threads: 4
            }
        );
        let parsed = parse_options(&os(&["--language", "en", "--threads", "8"])).unwrap();
        assert_eq!((parsed.language.as_str(), parsed.threads), ("en", 8));
        assert!(parse_options(&os(&["--threads", "0"])).is_err());
        assert!(parse_options(&os(&["--threads"])).is_err());
        assert!(parse_options(&os(&["--language", "r"])).is_err());
        assert!(parse_options(&os(&["--language", "ru;"])).is_err());
        assert!(parse_options(&os(&["--x"])).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn unix_env_is_minimal() {
        let env = unix_env(Path::new("/w"));
        let names: Vec<_> = env.iter().map(|(k, _)| k.to_str().unwrap()).collect();
        assert_eq!(names, ["HOME", "TMPDIR", "PATH", "LANG"]);
        assert_eq!(env[0].1, OsString::from("/w/home"));
        assert_eq!(env[2].1, OsString::from("/usr/bin:/bin"));
        assert_eq!(env[3].1, OsString::from("ru_RU.UTF-8"));
    }

    #[test]
    fn windows_env_has_system_vars_and_offline_flags() {
        let get = |name: &str| match name {
            "SystemRoot" => Some(OsString::from("C:\\Windows")),
            "SystemDrive" => Some(OsString::from("C:")),
            "windir" => Some(OsString::from("C:\\Windows")),
            "USERPROFILE" => Some(OsString::from("C:\\Users\\Секрет")),
            _ => None,
        };
        let env = windows_env(Path::new("D:\\w"), Path::new("D:\\bin"), get);
        let value = |name: &str| {
            env.iter()
                .find(|(k, _)| k == name)
                .map(|(_, v)| v.to_string_lossy().into_owned())
        };
        assert_eq!(value("SystemRoot").as_deref(), Some("C:\\Windows"));
        assert_eq!(value("SystemDrive").as_deref(), Some("C:"));
        assert_eq!(value("windir").as_deref(), Some("C:\\Windows"));
        assert_eq!(
            value("PATH").as_deref(),
            Some("C:\\Windows\\System32;D:\\bin")
        );
        assert!(value("TEMP").unwrap().ends_with("tmp"));
        assert_eq!(value("TEMP"), value("TMP"));
        assert_eq!(value("HTTPS_PROXY").as_deref(), Some("http://127.0.0.1:9"));
        assert_eq!(value("NO_PROXY").as_deref(), Some(""));
        assert_eq!(value("HF_HUB_OFFLINE").as_deref(), Some("1"));
        let profile = value("USERPROFILE").unwrap();
        assert!(profile.starts_with("D:\\w"), "{profile}");
        assert!(!profile.contains("Секрет"));
        assert!(value("LOCALAPPDATA").unwrap().starts_with(&profile));
    }

    #[test]
    fn exit_reasons_and_diagnostics_handle_windows_ntstatus() {
        assert_eq!(exit_reason(Some(STATUS_ACCESS_VIOLATION)), Some("access_violation"));
        assert_eq!(exit_reason(Some(STATUS_DLL_NOT_FOUND)), Some("dll_not_found"));
        assert_eq!(exit_reason(Some(STATUS_DLL_INIT_FAILED)), Some("dll_init_failed"));
        assert_eq!(exit_reason(Some(STATUS_INVALID_IMAGE_FORMAT)), Some("bad_image"));
        assert_eq!(exit_reason(Some(STATUS_ILLEGAL_INSTRUCTION)), Some("illegal_instruction"));
        assert_eq!(exit_reason(Some(STATUS_ACCESS_DENIED)), Some("access_denied"));
        assert_eq!(exit_reason(Some(1)), None);
        assert_eq!(exit_reason(None), None);

        assert!(is_appcontainer_startup_crash(Some(STATUS_DLL_INIT_FAILED)));
        assert!(is_appcontainer_startup_crash(Some(STATUS_ACCESS_DENIED)));
        assert!(!is_appcontainer_startup_crash(Some(STATUS_ACCESS_VIOLATION)));
        assert!(is_illegal_instruction(Some(STATUS_ILLEGAL_INSTRUCTION)));

        let line = format_exit_line(
            Some(STATUS_ACCESS_VIOLATION),
            Build::Normal,
            isolation::Mode::AppContainer,
        );
        assert!(line.starts_with("crispasr: exited with code "));
        assert!(line.contains("0xC0000005"));
        assert!(line.contains("build=normal"));
        assert!(line.contains("isolation=appcontainer"));

        let appended = append_exit_line("crispasr 0.8.56".to_owned(), &line);
        assert!(appended.contains("crispasr 0.8.56"));
        assert!(appended.contains("0xC0000005"));
        assert!(appended.len() <= LOG_TAIL_MAX);
    }

    #[test]
    fn no_speech_detection_recognizes_crispasr_markers() {
        assert!(text_has_no_speech("crispasr: warning: no speech detected in 'a.wav'"));
        assert!(text_has_no_speech("whisper_vad_segments_from_probs: Final speech segments after filtering: 0"));
        assert!(!text_has_no_speech("crispasr: transcribed 13.5s audio in 0.98s"));
    }
}
