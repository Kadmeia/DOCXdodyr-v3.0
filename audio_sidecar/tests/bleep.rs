//! Подкоманда `bleep` (раздел 5.4): основной (native) путь на синтетических файлах.

mod open_stdin;

use std::f64::consts::PI;
use std::path::{Path, PathBuf};
use std::process::Command;

use open_stdin::OutputOpenStdin;

use serde_json::Value;

fn media() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/audio/media")
}

fn scratch(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("docxdodyr-bleep-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

struct Outcome {
    code: i32,
    events: Vec<Value>,
    out: PathBuf,
}

fn run_bleep(input: &Path, intervals: &str, tag: &str, decoder: &str) -> Outcome {
    let dir = scratch(tag);
    let work = dir.join("work dir");
    let assets = dir.join("audio assets");
    std::fs::create_dir_all(work.clone()).unwrap();
    std::fs::create_dir_all(assets.join("bin")).unwrap();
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
    let intervals_path = work.join("intervals.json");
    std::fs::write(&intervals_path, intervals).unwrap();
    let out = dir.join("результат запикан.wav");
    let output = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
        .arg("bleep")
        .arg("--input")
        .arg(input)
        .arg("--intervals")
        .arg(&intervals_path)
        .arg("--out")
        .arg(&out)
        .arg("--work")
        .arg(&work)
        .arg("--assets")
        .arg(&assets)
        .args(["--force-decoder", decoder])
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
        out,
    }
}

fn last(outcome: &Outcome) -> &Value {
    outcome.events.last().expect("at least one event")
}

/// Исходный сигнал: у каждого канала своя частота и амплитуда, чтобы замену было видно.
fn source_samples(rate: u32, channels: u16, frames: usize) -> Vec<i16> {
    let mut samples = Vec::with_capacity(frames * channels as usize);
    for n in 0..frames {
        for c in 0..channels {
            let freq = 300.0 + 170.0 * c as f64;
            let value = (2.0 * PI * freq * n as f64 / rate as f64).sin() * 9_000.0
                + ((n * 7 + c as usize) % 13) as f64;
            samples.push(value as i16);
        }
    }
    samples
}

fn write_wav(path: &Path, rate: u32, channels: u16, samples: &[i16]) {
    let spec = hound::WavSpec {
        channels,
        sample_rate: rate,
        bits_per_sample: 16,
        sample_format: hound::SampleFormat::Int,
    };
    let mut writer = hound::WavWriter::create(path, spec).unwrap();
    for &s in samples {
        writer.write_sample(s).unwrap();
    }
    writer.finalize().unwrap();
}

fn read_wav(path: &Path) -> (hound::WavSpec, Vec<i16>) {
    let mut reader = hound::WavReader::open(path).unwrap();
    let spec = reader.spec();
    let samples = reader.samples::<i16>().map(Result::unwrap).collect();
    (spec, samples)
}

fn pos(ms: u64, rate: u32) -> usize {
    (ms as f64 * rate as f64 / 1000.0).round() as usize
}

fn channel(samples: &[i16], channels: usize, c: usize) -> Vec<f64> {
    samples
        .iter()
        .skip(c)
        .step_by(channels)
        .map(|&s| s as f64)
        .collect()
}

fn rms_db(values: &[f64]) -> f64 {
    let mean = values.iter().map(|v| v * v).sum::<f64>() / values.len() as f64;
    20.0 * (mean.sqrt() / 32768.0).log10()
}

/// Входной WAV во временной папке; возвращает путь и исходные сэмплы.
fn make_input(tag: &str, rate: u32, channels: u16, frames: usize) -> (PathBuf, Vec<i16>) {
    let dir = scratch(&format!("{tag}-src"));
    let path = dir.join("исходник запись.wav");
    let samples = source_samples(rate, channels, frames);
    write_wav(&path, rate, channels, &samples);
    (path, samples)
}

#[test]
fn keeps_rate_channels_and_length() {
    for (rate, channels) in [(16_000u32, 1u16), (44_100, 2), (48_000, 2), (8_000, 1)] {
        let tag = format!("fmt-{rate}-{channels}");
        let (input, source) = make_input(&tag, rate, channels, rate as usize * 2);
        let outcome = run_bleep(&input, r#"[{"from_ms":500,"to_ms":900}]"#, &tag, "native");
        assert_eq!(outcome.code, 0, "events: {:?}", outcome.events);
        let (spec, samples) = read_wav(&outcome.out);
        assert_eq!(spec.sample_rate, rate);
        assert_eq!(spec.channels, channels);
        assert_eq!(spec.bits_per_sample, 16);
        assert_eq!(spec.sample_format, hound::SampleFormat::Int);
        assert_eq!(samples.len(), source.len(), "{tag}");
    }
}

#[test]
fn interval_is_a_1khz_beep_and_rest_is_byte_identical() {
    let rate = 44_100u32;
    let channels = 2usize;
    let (input, source) = make_input("beep", rate, channels as u16, rate as usize * 3);
    let outcome = run_bleep(
        &input,
        r#"[{"from_ms":1000,"to_ms":1500},{"from_ms":2000,"to_ms":2100}]"#,
        "beep",
        "native",
    );
    assert_eq!(outcome.code, 0, "events: {:?}", outcome.events);
    let (_, samples) = read_wav(&outcome.out);
    let spans = [
        (pos(1000, rate), pos(1500, rate)),
        (pos(2000, rate), pos(2100, rate)),
    ];
    // Вне интервалов сэмплы равны исходным.
    for frame in 0..samples.len() / channels {
        if spans.iter().any(|&(a, b)| frame >= a && frame < b) {
            continue;
        }
        for c in 0..channels {
            let i = frame * channels + c;
            assert_eq!(samples[i], source[i], "frame {frame} channel {c}");
        }
    }
    // Внутри: синус 1 кГц с уровнем -12 dBFS (RMS) без рампы.
    let ramp = pos(5, rate);
    for &(a, b) in &spans {
        for c in 0..channels {
            let beep = channel(&samples, channels, c);
            let core = &beep[a + ramp..b - ramp];
            let level = rms_db(core);
            assert!((level + 12.0).abs() <= 0.5, "RMS {level} dBFS");
            let crossings = core.windows(2).filter(|w| (w[0] < 0.0) != (w[1] < 0.0));
            let seconds = core.len() as f64 / rate as f64;
            let freq = crossings.count() as f64 / 2.0 / seconds;
            assert!((freq - 1000.0).abs() < 20.0, "frequency {freq}");
        }
    }
}

#[test]
fn beep_has_linear_ramps_at_edges() {
    let rate = 48_000u32;
    let (input, _) = make_input("ramp", rate, 1, rate as usize);
    let outcome = run_bleep(&input, r#"[{"from_ms":200,"to_ms":600}]"#, "ramp", "native");
    assert_eq!(outcome.code, 0);
    let (_, samples) = read_wav(&outcome.out);
    let a = pos(200, rate);
    let b = pos(600, rate);
    let ramp = pos(5, rate);
    let peak_of = |range: std::ops::Range<usize>| {
        samples[range]
            .iter()
            .map(|s| s.unsigned_abs())
            .max()
            .unwrap() as f64
    };
    let full = peak_of(a + ramp..b - ramp);
    // Первый отсчёт рампы почти нулевой, середина рампы — примерно половина амплитуды.
    assert!((samples[a] as f64).abs() < full * 0.05);
    let half = ramp / 2;
    let mid = peak_of(a + half - 8..a + half + 8);
    assert!(
        mid > full * 0.35 && mid < full * 0.65,
        "mid {mid} full {full}"
    );
    // Конец интервала затухает до нуля.
    assert!((samples[b - 1] as f64).abs() < full * 0.05);
    let tail = peak_of(b - ramp..b - ramp + 24);
    assert!(tail > full * 0.85, "tail {tail}");
    // Рампа не выходит за интервал: соседние отсчёты исходные.
    assert_ne!(samples[a - 1], 0);
}

#[test]
fn intervals_at_start_and_at_end_of_file() {
    let rate = 16_000u32;
    let (input, source) = make_input("edges", rate, 1, rate as usize);
    let outcome = run_bleep(
        &input,
        r#"[{"from_ms":0,"to_ms":100},{"from_ms":900,"to_ms":1000}]"#,
        "edges",
        "native",
    );
    assert_eq!(outcome.code, 0, "events: {:?}", outcome.events);
    let (_, samples) = read_wav(&outcome.out);
    assert_eq!(samples.len(), source.len());
    assert_eq!(
        &samples[pos(100, rate)..pos(900, rate)],
        &source[pos(100, rate)..pos(900, rate)]
    );
    assert_ne!(&samples[..pos(100, rate)], &source[..pos(100, rate)]);
    assert_ne!(&samples[pos(900, rate)..], &source[pos(900, rate)..]);
}

#[test]
fn interval_past_the_end_is_clamped() {
    let rate = 16_000u32;
    let (input, source) = make_input("past", rate, 1, rate as usize);
    let outcome = run_bleep(
        &input,
        r#"[{"from_ms":800,"to_ms":5000},{"from_ms":9000,"to_ms":9500}]"#,
        "past",
        "native",
    );
    assert_eq!(outcome.code, 0, "events: {:?}", outcome.events);
    let (_, samples) = read_wav(&outcome.out);
    assert_eq!(samples.len(), source.len());
    assert_eq!(&samples[..pos(800, rate)], &source[..pos(800, rate)]);
    assert_eq!(last(&outcome)["intervals"], 2);
}

#[test]
fn empty_intervals_copy_the_audio() {
    let rate = 22_050u32;
    let (input, source) = make_input("none", rate, 2, rate as usize);
    let outcome = run_bleep(&input, "[]", "none", "native");
    assert_eq!(outcome.code, 0, "events: {:?}", outcome.events);
    let (_, samples) = read_wav(&outcome.out);
    assert_eq!(samples, source);
    assert_eq!(last(&outcome)["intervals"], 0);
}

#[test]
fn touching_intervals_are_allowed() {
    let rate = 16_000u32;
    let (input, source) = make_input("touch", rate, 1, rate as usize);
    let outcome = run_bleep(
        &input,
        r#"[{"from_ms":100,"to_ms":200},{"from_ms":200,"to_ms":300}]"#,
        "touch",
        "native",
    );
    assert_eq!(outcome.code, 0, "events: {:?}", outcome.events);
    let (_, samples) = read_wav(&outcome.out);
    assert_eq!(samples.len(), source.len());
}

#[test]
fn bad_intervals_are_usage_errors() {
    let (input, _) = make_input("bad", 16_000, 1, 16_000);
    for (index, text) in [
        r#"[{"from_ms":500,"to_ms":600},{"from_ms":100,"to_ms":200}]"#, // не отсортирован
        r#"[{"from_ms":100,"to_ms":300},{"from_ms":200,"to_ms":400}]"#, // пересечение
        r#"[{"from_ms":300,"to_ms":300}]"#,                             // пустой
        r#"[{"from_ms":400,"to_ms":300}]"#,                             // обратный
        r#"[{"from_ms":-5,"to_ms":300}]"#,                              // отрицательный
        r#"[{"from_ms":1.5,"to_ms":300}]"#,                             // не целое
        r#"[{"from_ms":1}]"#,                                           // нет поля
        r#"{"from_ms":1,"to_ms":2}"#,                                   // не массив
        "not json",
        "",
    ]
    .iter()
    .enumerate()
    {
        let outcome = run_bleep(&input, text, &format!("bad{index}"), "native");
        assert_eq!(outcome.code, 2, "case {index}: {:?}", outcome.events);
        let event = last(&outcome);
        assert_eq!(event["code"], "E_USAGE", "case {index}");
        assert!(
            !outcome.out.exists(),
            "case {index}: no output on usage error"
        );
    }
}

#[test]
fn missing_intervals_file_or_arguments_are_usage_errors() {
    let (input, _) = make_input("args", 16_000, 1, 16_000);
    let dir = scratch("args-run");
    let base = |extra: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
            .arg("bleep")
            .arg("--input")
            .arg(&input)
            .arg("--out")
            .arg(dir.join("o.wav"))
            .arg("--work")
            .arg(&dir)
            .arg("--assets")
            .arg(&dir)
            .args(extra)
            .output_open()
            .unwrap()
    };
    // Нет --intervals.
    assert_eq!(base(&["--force-decoder", "native"]).status.code(), Some(2));
    // Файл intervals не существует.
    let output = base(&[
        "--intervals",
        dir.join("нет.json").to_str().unwrap(),
        "--force-decoder",
        "native",
    ]);
    assert_eq!(output.status.code(), Some(2));
    // Нет --force-decoder.
    let output = base(&["--intervals", dir.join("нет.json").to_str().unwrap()]);
    assert_eq!(output.status.code(), Some(2));
}

#[test]
fn fixtures_keep_original_rate_and_length() {
    for (name, expected_frames, tolerance) in [
        ("sine.wav", 44_100i64, 0i64),
        ("sine.flac", 44_100, 0),
        ("sine.mp3", 44_100, 2_400),
        ("sine.m4a", 44_100, 2_400),
        ("sine.ogg", 44_100, 2_400),
    ] {
        let outcome = run_bleep(
            &media().join(name),
            r#"[{"from_ms":300,"to_ms":400}]"#,
            name,
            "native",
        );
        assert_eq!(outcome.code, 0, "{name}: {:?}", outcome.events);
        let (spec, samples) = read_wav(&outcome.out);
        assert_eq!(spec.sample_rate, 44_100, "{name}");
        let frames = (samples.len() / spec.channels as usize) as i64;
        assert!(
            (frames - expected_frames).abs() <= tolerance,
            "{name}: {frames} frames"
        );
    }
}

#[test]
fn length_matches_prepare_for_the_same_track() {
    // Время bleep и prepare должно совпадать: те же декодер, дорожка и gapless.
    for name in ["sine.mp3", "sine.m4a", "sine.flac"] {
        let dir = scratch(&format!("sync-{name}"));
        let work = dir.join("w");
        let assets = dir.join("a");
        std::fs::create_dir_all(&work).unwrap();
        std::fs::create_dir_all(&assets).unwrap();
        let prepared = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
            .args(["prepare", "--input"])
            .arg(media().join(name))
            .arg("--work")
            .arg(&work)
            .arg("--assets")
            .arg(&assets)
            .args(["--force-decoder", "native"])
            .output_open()
            .unwrap();
        assert!(prepared.status.success(), "{name}");
        let prepared_ms = serde_json::from_str::<Value>(
            String::from_utf8(prepared.stdout)
                .unwrap()
                .lines()
                .last()
                .unwrap(),
        )
        .unwrap()["duration_ms"]
            .as_i64()
            .unwrap();
        let outcome = run_bleep(
            &media().join(name),
            "[]",
            &format!("sync-{name}-b"),
            "native",
        );
        let (spec, samples) = read_wav(&outcome.out);
        let bleep_ms =
            (samples.len() / spec.channels as usize) as i64 * 1000 / spec.sample_rate as i64;
        assert!(
            (bleep_ms - prepared_ms).abs() <= 1,
            "{name}: {bleep_ms} vs {prepared_ms}"
        );
    }
}

#[test]
fn video_without_audio_track_is_no_audio() {
    let outcome = run_bleep(&media().join("silent_video.mp4"), "[]", "silent", "native");
    assert_eq!(outcome.code, 5);
    assert_eq!(last(&outcome)["code"], "E_NO_AUDIO");
    assert!(!outcome.out.exists());
}

#[test]
fn garbage_is_decode_error_and_leaves_no_output() {
    let dir = scratch("garbage-src");
    let input = dir.join("мусор.mp3");
    std::fs::write(&input, b"plain text, not audio at all".repeat(40)).unwrap();
    let outcome = run_bleep(&input, "[]", "garbage", "native");
    assert_eq!(outcome.code, 4);
    assert_eq!(last(&outcome)["code"], "E_DECODE");
    assert!(!outcome.out.exists());
}

#[test]
fn missing_input_is_reported() {
    let outcome = run_bleep(
        Path::new("/nonexistent/нет файла.wav"),
        "[]",
        "missing",
        "native",
    );
    assert_eq!(outcome.code, 3);
    assert_eq!(last(&outcome)["code"], "E_INPUT_MISSING");
}

#[test]
fn forced_native_does_not_fall_back() {
    // Opus symphonia не читает; принудительный native — ошибка, без запасного пути.
    let outcome = run_bleep(&media().join("sine.opus"), "[]", "forced-native", "native");
    assert_eq!(outcome.code, 4);
    assert_eq!(last(&outcome)["code"], "E_DECODE");
    assert!(!outcome.out.exists());
}

#[test]
fn event_stream_is_well_formed() {
    let (input, _) = make_input("events", 16_000, 1, 32_000);
    let outcome = run_bleep(
        &input,
        r#"[{"from_ms":100,"to_ms":200}]"#,
        "events",
        "native",
    );
    assert_eq!(outcome.code, 0);
    let (done, progress) = outcome.events.split_last().unwrap();
    assert_eq!(done["event"], "done");
    assert_eq!(done["intervals"], 1);
    assert!(done["elapsed_ms"].is_u64());
    for event in progress {
        assert_eq!(event["event"], "progress");
        assert_eq!(event["stage"], "bleep");
        let percent = &event["percent"];
        assert!(percent.is_null() || (0..=100).contains(&percent.as_i64().unwrap()));
    }
}

#[test]
fn existing_output_is_written_as_is() {
    // Сайдкар пишет в --out как есть (неперезапись обеспечивает Python).
    let (input, _) = make_input("exist", 16_000, 1, 16_000);
    let outcome = run_bleep(&input, "[]", "exist", "native");
    assert_eq!(outcome.code, 0);
    assert!(outcome.out.is_file());
}
