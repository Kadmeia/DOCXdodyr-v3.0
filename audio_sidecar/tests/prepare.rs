//! Подкоманда `prepare` (раздел 5.1): основной (native) путь на синтетических файлах.

mod open_stdin;

use std::f32::consts::PI;
use std::path::{Path, PathBuf};
use std::process::Command;

use open_stdin::OutputOpenStdin;

use serde_json::Value;

fn media() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/audio/media")
}

fn scratch(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("docxdodyr-prepare-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// Ассеты без ffmpeg; с `DOCXDODYR_TEST_FFMPEG` — с ним в `bin/`.
fn assets(dir: &Path, with_ffmpeg: bool) -> PathBuf {
    let assets = dir.join("audio assets");
    std::fs::create_dir_all(assets.join("bin")).unwrap();
    if with_ffmpeg {
        if let Some(ffmpeg) = std::env::var_os("DOCXDODYR_TEST_FFMPEG") {
            let name = if cfg!(windows) {
                "ffmpeg.exe"
            } else {
                "ffmpeg"
            };
            let target = assets.join("bin").join(name);
            #[cfg(unix)]
            std::os::unix::fs::symlink(ffmpeg, target).unwrap();
            #[cfg(not(unix))]
            std::fs::copy(ffmpeg, target).unwrap();
        }
    }
    assets
}

struct Outcome {
    code: i32,
    events: Vec<Value>,
    work: PathBuf,
}

fn run_prepare(input: &Path, tag: &str, extra: &[&str], with_ffmpeg: bool) -> Outcome {
    let dir = scratch(tag);
    let work = dir.join("work dir");
    std::fs::create_dir_all(&work).unwrap();
    let assets = assets(&dir, with_ffmpeg);
    let output = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
        .arg("prepare")
        .arg("--input")
        .arg(input)
        .arg("--work")
        .arg(&work)
        .arg("--assets")
        .arg(&assets)
        .args(extra)
        .output_open()
        .unwrap();
    assert!(output.stderr.is_empty(), "stderr must stay empty");
    let text = String::from_utf8(output.stdout).unwrap();
    assert!(text.is_empty() || text.ends_with('\n'));
    let events = text
        .lines()
        .map(|line| serde_json::from_str(line).expect("valid JSON line"))
        .collect();
    Outcome {
        code: output.status.code().unwrap(),
        events,
        work,
    }
}

fn last(outcome: &Outcome) -> &Value {
    outcome.events.last().expect("at least one event")
}

fn read_wav(work: &Path) -> (hound::WavSpec, Vec<i16>) {
    let mut reader = hound::WavReader::open(work.join("audio16k.wav")).unwrap();
    let spec = reader.spec();
    let samples = reader.samples::<i16>().map(Result::unwrap).collect();
    (spec, samples)
}

fn assert_16k_mono(outcome: &Outcome, expected_ms: i64, tolerance_ms: i64) {
    assert_eq!(outcome.code, 0, "events: {:?}", outcome.events);
    let done = last(outcome);
    assert_eq!(done["event"], "prepared");
    let (spec, samples) = read_wav(&outcome.work);
    assert_eq!(spec.sample_rate, 16_000);
    assert_eq!(spec.channels, 1);
    assert_eq!(spec.bits_per_sample, 16);
    assert_eq!(spec.sample_format, hound::SampleFormat::Int);
    let actual_ms = samples.len() as i64 * 1000 / 16_000;
    assert!(
        (actual_ms - expected_ms).abs() <= tolerance_ms,
        "duration {actual_ms} ms, expected {expected_ms}±{tolerance_ms}"
    );
    let reported = done["duration_ms"].as_i64().unwrap();
    assert!((reported - actual_ms).abs() <= 1, "reported {reported}");
    // Синус 440 Гц: число переходов через ноль на секунду около 880.
    let crossings = samples
        .windows(2)
        .filter(|w| (w[0] < 0) != (w[1] < 0))
        .count() as f64;
    let rate = crossings / (samples.len() as f64 / 16_000.0);
    assert!((rate - 880.0).abs() < 40.0, "zero crossing rate {rate}");
}

fn write_sine_wav(path: &Path, rate: u32, channels: u16) {
    let spec = hound::WavSpec {
        channels,
        sample_rate: rate,
        bits_per_sample: 16,
        sample_format: hound::SampleFormat::Int,
    };
    let mut writer = hound::WavWriter::create(path, spec).unwrap();
    for n in 0..rate {
        let value = (f32::sin(2.0 * PI * 440.0 * n as f32 / rate as f32) * 12_000.0) as i16;
        for _ in 0..channels {
            writer.write_sample(value).unwrap();
        }
    }
    writer.finalize().unwrap();
}

#[test]
fn generated_stereo_wav_44k_is_native() {
    let dir = scratch("gen wav");
    let input = dir.join("синус тест.wav");
    write_sine_wav(&input, 44_100, 2);
    let outcome = run_prepare(&input, "gen-wav", &[], false);
    assert_16k_mono(&outcome, 1000, 10);
    let done = last(&outcome);
    assert_eq!(done["decoder"], "native");
    assert_eq!(done["channels"], 2);
    assert_eq!(done["sample_rate"], 44_100);
}

#[test]
fn generated_mono_wav_16k_passes_through() {
    let dir = scratch("gen wav16");
    let input = dir.join("in.wav");
    write_sine_wav(&input, 16_000, 1);
    let outcome = run_prepare(&input, "gen-wav16", &[], false);
    assert_16k_mono(&outcome, 1000, 10);
    assert_eq!(last(&outcome)["sample_rate"], 16_000);
}

#[test]
fn fixtures_with_native_decoders() {
    for name in ["sine.wav", "sine.flac", "sine.mp3"] {
        let outcome = run_prepare(&media().join(name), name, &[], false);
        assert_16k_mono(&outcome, 1000, 10);
        assert_eq!(last(&outcome)["decoder"], "native", "{name}");
        assert_eq!(last(&outcome)["sample_rate"], 44_100, "{name}");
    }
}

#[test]
fn fixtures_in_other_containers() {
    for name in [
        "sine.m4a", "sine.mp4", "sine.mov", "sine.m4v", "sine.3gp", "sine.mkv", "sine.ogg",
        "sine.oga", "sine.aac",
    ] {
        let outcome = run_prepare(&media().join(name), name, &[], false);
        assert_16k_mono(&outcome, 1000, 60);
        assert_eq!(last(&outcome)["decoder"], "native", "{name}");
    }
}

#[test]
fn he_aac_duration_matches_container_or_uses_ffmpeg() {
    let outcome = run_prepare(&media().join("sine_heaac.m4a"), "heaac", &[], true);
    assert_eq!(outcome.code, 0, "events: {:?}", outcome.events);
    let done = last(&outcome);
    let (_, samples) = read_wav(&outcome.work);
    let actual_ms = samples.len() as f64 * 1000.0 / 16_000.0;
    match done["decoder"].as_str().unwrap() {
        // Контейнер сообщает 1,22 с (секунда звука и задержка кодека), R13: допуск 2 %.
        "native" => assert!(
            (actual_ms - 1220.0).abs() <= 1220.0 * 0.02,
            "native duration {actual_ms} ms"
        ),
        // ffmpeg срезает задержку кодека: остаётся секунда звука.
        "ffmpeg" => assert!((actual_ms - 1000.0).abs() <= 60.0, "ffmpeg {actual_ms} ms"),
        other => panic!("unexpected decoder {other}"),
    }
}

#[test]
fn video_without_audio_track_is_no_audio() {
    let outcome = run_prepare(&media().join("silent_video.mp4"), "silent", &[], false);
    assert_eq!(outcome.code, 5);
    let event = last(&outcome);
    assert_eq!(event["event"], "error");
    assert_eq!(event["code"], "E_NO_AUDIO");
    assert!(!outcome.work.join("audio16k.wav").exists());
}

#[test]
fn garbage_is_decode_error() {
    let dir = scratch("garbage-src");
    let input = dir.join("мусор.mp3");
    std::fs::write(
        &input,
        b"this is not audio, just some plain text".repeat(40),
    )
    .unwrap();
    let outcome = run_prepare(&input, "garbage", &[], false);
    assert_eq!(outcome.code, 4);
    assert_eq!(last(&outcome)["code"], "E_DECODE");
    let message = last(&outcome)["message"].as_str().unwrap();
    assert!(!message.contains("мусор"), "no paths in messages");
}

#[test]
fn missing_input_is_reported() {
    let outcome = run_prepare(
        Path::new("/nonexistent/нет файла.wav"),
        "missing",
        &[],
        false,
    );
    assert_eq!(outcome.code, 3);
    assert_eq!(last(&outcome)["code"], "E_INPUT_MISSING");
}

#[test]
fn missing_input_argument_is_usage_error() {
    let dir = scratch("usage");
    let output = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
        .args(["prepare", "--assets"])
        .arg(&dir)
        .arg("--work")
        .arg(&dir)
        .output_open()
        .unwrap();
    assert_eq!(output.status.code(), Some(2));
    let outcome = run_prepare(&media().join("sine.wav"), "usage2", &["--bogus"], false);
    assert_eq!(outcome.code, 2);
    let outcome = run_prepare(
        &media().join("sine.wav"),
        "usage3",
        &["--force-decoder", "magic"],
        false,
    );
    assert_eq!(outcome.code, 2);
}

#[test]
fn event_stream_is_well_formed() {
    let outcome = run_prepare(&media().join("sine.flac"), "stream", &[], false);
    assert_eq!(outcome.code, 0);
    let (last_event, progress) = outcome.events.split_last().unwrap();
    assert_eq!(last_event["event"], "prepared");
    assert_eq!(last_event["decoder"], "native");
    for event in progress {
        assert_eq!(event["event"], "progress");
        assert_eq!(event["stage"], "prepare");
        let percent = &event["percent"];
        assert!(percent.is_null() || (0..=100).contains(&percent.as_i64().unwrap()));
    }
}

#[test]
fn forced_native_does_not_fall_back() {
    // Opus symphonia не читает: при принудительном native ошибка без запасного пути.
    let outcome = run_prepare(
        &media().join("sine.opus"),
        "forced-native",
        &["--force-decoder", "native"],
        true,
    );
    assert_eq!(outcome.code, 4);
    assert_eq!(last(&outcome)["code"], "E_DECODE");
}

#[test]
fn unsupported_codec_without_ffmpeg_is_decode_error() {
    let outcome = run_prepare(&media().join("sine.opus"), "opus-no-ff", &[], false);
    assert_eq!(outcome.code, 4);
    assert_eq!(last(&outcome)["code"], "E_DECODE");
    assert_eq!(last(&outcome)["reason"], "ffmpeg-unavailable");
}

#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn opus_falls_back_to_ffmpeg() {
    let outcome = run_prepare(&media().join("sine.opus"), "opus", &[], true);
    assert_16k_mono(&outcome, 1000, 60);
    assert_eq!(last(&outcome)["decoder"], "ffmpeg");
}

#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn forced_ffmpeg_on_wav() {
    let outcome = run_prepare(
        &media().join("sine.wav"),
        "forced-ff",
        &["--force-decoder", "ffmpeg"],
        true,
    );
    assert_16k_mono(&outcome, 1000, 10);
    assert_eq!(last(&outcome)["decoder"], "ffmpeg");
}
