//! `transcribe` с подставным crispasr (раздел 5.2, задача 6).
#![cfg(feature = "test-helpers")]

mod support;

use serde_json::Value;
use support::{argv_runs, env, run_to_end, SPEECH_MARK};

fn events_named<'a>(events: &'a [Value], name: &str) -> Vec<&'a Value> {
    events.iter().filter(|e| e["event"] == name).collect()
}

fn expected_args(env: &support::Env) -> Vec<String> {
    let models = env.assets.join("models");
    let model = |name: &str| models.join(name).to_string_lossy().into_owned();
    let (wav, cache, result) = if cfg!(windows) {
        (
            "audio16k.wav".to_owned(),
            "cache".to_owned(),
            "result".to_owned(),
        )
    } else {
        let work = |name: &str| env.work.join(name).to_string_lossy().into_owned();
        (work("audio16k.wav"), work("cache"), work("result"))
    };
    let line = format!(
        "--backend gigaam -m {} -f {wav} -l ru -t 4 --vad -vm {} -vmsd 20 --cache-dir {cache} \
         --diarize --diarize-method sortformer --diarize-model {} -ojf -of {result} -pp",
        model("gigaam-v4-e2e-rnnt-q8_0.gguf"),
        model("ggml-silero-v6.2.0.bin"),
        model("Nemotron-3-Diarization.q8_0.gguf"),
    );
    // Пути с пробелами остаются одним аргументом, поэтому сравнение идёт по склейке.
    vec![line]
}

#[test]
fn passes_exact_argument_set() {
    let env = env("argv", false, "");
    let (code, events) = run_to_end(&env, &[], &[]);
    assert_eq!(code, 0, "{events:?}");
    let runs = argv_runs(&env.work);
    assert_eq!(runs.len(), 1);
    assert_eq!(runs[0].0, "normal");
    // Windows: не-ASCII пути моделей передаются короткими именами 8.3; для сравнения
    // они разворачиваются обратно в полные.
    let actual: Vec<String> = runs[0]
        .1
        .iter()
        .map(|arg| {
            if cfg!(windows) && arg.starts_with(r"\\?\") {
                std::fs::canonicalize(arg)
                    .map(|p| p.to_string_lossy().into_owned())
                    .unwrap_or_else(|_| arg.clone())
            } else {
                arg.clone()
            }
        })
        .collect();
    assert_eq!(vec![actual.join(" ")], expected_args(&env));
    assert!(
        runs[0].1.contains(&"--backend".to_owned()),
        "аргументы — отдельные элементы argv"
    );
    assert!(!runs[0]
        .1
        .iter()
        .any(|a| a == "-ck" || a == "--auto-download"));
    assert!(env.work.join("result.json").is_file());
}

#[test]
fn language_and_threads_are_passed() {
    let env = env("lang", false, "");
    let (code, _) = run_to_end(&env, &["--language", "en", "--threads", "2"], &[]);
    assert_eq!(code, 0);
    let args = &argv_runs(&env.work)[0].1;
    let at = args.iter().position(|a| a == "-l").unwrap();
    assert_eq!(args[at + 1], "en");
    let at = args.iter().position(|a| a == "-t").unwrap();
    assert_eq!(args[at + 1], "2");
}

#[test]
fn bad_options_are_usage_errors() {
    let env = env("usage", false, "");
    for extra in [
        &["--threads", "0"][..],
        &["--threads", "x"],
        &["--language", "ru;rm"],
        &["--bogus"],
    ] {
        let (code, events) = run_to_end(&env, extra, &[]);
        assert_eq!(code, 2, "{extra:?}");
        assert_eq!(events.last().unwrap()["code"], "E_USAGE");
    }
    assert!(argv_runs(&env.work).is_empty());
}

#[test]
fn missing_assets_are_reported() {
    let env = env("noassets", false, "");
    std::fs::remove_file(env.assets.join("models/ggml-silero-v6.2.0.bin")).unwrap();
    let (code, events) = run_to_end(&env, &[], &[]);
    assert_eq!(code, 9);
    assert_eq!(events.last().unwrap()["code"], "E_ASSETS");
    assert!(argv_runs(&env.work).is_empty());

    let env = env_without_binary();
    let (code, events) = run_to_end(&env, &[], &[]);
    assert_eq!(code, 9);
    assert_eq!(events.last().unwrap()["code"], "E_ASSETS");
}

fn env_without_binary() -> support::Env {
    let env = env("nobin", false, "");
    std::fs::remove_dir_all(env.assets.join("bin")).unwrap();
    env
}

#[test]
fn missing_wav_is_input_missing() {
    let env = env("nowav", false, "");
    std::fs::remove_file(env.work.join("audio16k.wav")).unwrap();
    let (code, events) = run_to_end(&env, &[], &[]);
    assert_eq!(code, 3);
    assert_eq!(events.last().unwrap()["code"], "E_INPUT_MISSING");
}

#[test]
fn event_stream_has_isolation_first_then_stages_progress_done() {
    let env = env("events", false, "");
    let (code, events) = run_to_end(&env, &[], &[]);
    assert_eq!(code, 0, "{events:?}");
    assert_eq!(events[0]["event"], "isolation");
    assert!(events[0].get("mode").is_some());
    assert!(events[0].get("reason").is_some());

    let stages: Vec<&str> = events_named(&events, "stage")
        .iter()
        .map(|e| e["name"].as_str().unwrap())
        .collect();
    assert_eq!(stages, ["vad", "asr", "diarize"]);

    let progress = events_named(&events, "progress");
    assert!(!progress.is_empty());
    assert_eq!(progress[0]["stage"], "asr");
    assert_eq!(progress.last().unwrap()["percent"], 100);
    // не чаще четырёх раз в секунду: фиктивный прогон длится ~0,2 с, 25 % и 100 % проходят
    assert!(progress.len() <= 4);

    let done = events.last().unwrap();
    assert_eq!(done["event"], "done");
    assert_eq!(done["build"], "normal");
    assert!(done["peak_rss_bytes"].as_u64().unwrap() > 0);
    assert!(done["elapsed_ms"].as_u64().is_some());
}

#[test]
fn run_log_never_reaches_stdout_and_failure_tail_is_whitelisted() {
    let env = env("tail", false, "--fail");
    let mut command = support::sidecar_command(&env, &[]);
    command.stdin(std::process::Stdio::piped());
    let mut session = support::Session::start(command);
    let (code, events, _) = session.finish(std::time::Duration::from_secs(30));
    assert_eq!(code, Some(7), "{events:?}");
    let raw = serde_json::to_string(&events).unwrap();
    assert!(
        !raw.contains(SPEECH_MARK),
        "речь не должна попадать в stdout"
    );
    let error = events.last().unwrap();
    assert_eq!(error["event"], "error");
    assert_eq!(error["code"], "E_ASR_FAILED");
    let tail = error["log_tail"].as_str().unwrap();
    assert!(tail.contains("error: model load failed"));
    assert!(tail.contains("crispasr 0.8.56"));
    assert!(!tail.contains("failed to enumerate"));
    assert!(!tail.contains(SPEECH_MARK));
    assert!(!tail.contains("Some unrelated line"));
    assert!(tail.len() <= 2048);
    // сам журнал остался в work, и речь в нём есть
    let log = std::fs::read_to_string(env.work.join("run.log")).unwrap();
    assert!(log.contains(SPEECH_MARK));
}

#[test]
fn avx2_refusal_retries_once_with_legacy() {
    let env = env("retry", true, "--fail-avx2");
    let (code, events) = run_to_end(
        &env,
        &[],
        &[("DOCXDODYR_TEST_X86_FEATURES", "avx,avx2,fma,f16c")],
    );
    assert_eq!(code, 0, "{events:?}");
    let runs = argv_runs(&env.work);
    let builds: Vec<&str> = runs.iter().map(|r| r.0.as_str()).collect();
    assert_eq!(builds, ["normal", "legacy"]);
    assert_eq!(events.last().unwrap()["build"], "legacy");
    // журнал и результат отказавшего запуска удалены перед повтором
    let log = std::fs::read_to_string(env.work.join("run.log")).unwrap();
    assert!(!log.contains("compiled for AVX2"));
    // isolation печатается один раз
    assert_eq!(events_named(&events, "isolation").len(), 1);
}

#[test]
fn retry_happens_at_most_once() {
    let env = env("retry2", true, "--fail-avx2-always");
    let (code, events) = run_to_end(
        &env,
        &[],
        &[("DOCXDODYR_TEST_X86_FEATURES", "avx,avx2,fma,f16c")],
    );
    assert_eq!(code, 7, "{events:?}");
    assert_eq!(argv_runs(&env.work).len(), 2);
    assert_eq!(events.last().unwrap()["code"], "E_ASR_FAILED");
}

#[test]
fn non_avx2_refusal_without_marker_is_not_retried() {
    let env = env("noretry", true, "--fail");
    let (code, _) = run_to_end(
        &env,
        &[],
        &[("DOCXDODYR_TEST_X86_FEATURES", "avx,avx2,fma,f16c")],
    );
    assert_eq!(code, 7);
    assert_eq!(argv_runs(&env.work).len(), 1);
}

#[test]
fn x86_without_avx2_goes_straight_to_legacy() {
    let env = env("legacy-direct", true, "");
    let (code, events) = run_to_end(
        &env,
        &[],
        &[("DOCXDODYR_TEST_X86_FEATURES", "avx,fma,f16c")],
    );
    assert_eq!(code, 0, "{events:?}");
    let runs = argv_runs(&env.work);
    assert_eq!(runs.len(), 1);
    assert_eq!(runs[0].0, "legacy");
    assert_eq!(events.last().unwrap()["build"], "legacy");
}

#[test]
fn refusal_is_ignored_when_not_x86() {
    // на arm64 legacy нет: проверка не выполняется, отказ — обычная ошибка
    let env = env("arm", true, "--fail-avx2");
    let (code, _) = run_to_end(&env, &[], &[("DOCXDODYR_TEST_X86_FEATURES", "none")]);
    assert_eq!(code, 7);
    assert_eq!(argv_runs(&env.work).len(), 1);
}
