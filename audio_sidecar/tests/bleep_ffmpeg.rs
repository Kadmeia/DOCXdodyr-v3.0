//! Путь ffmpeg для `prepare` и `bleep` (разделы 5.1, 5.4, 11.3). Нужен `DOCXDODYR_TEST_FFMPEG`.

mod open_stdin;

use std::path::{Path, PathBuf};
use std::process::Command;

use open_stdin::OutputOpenStdin;

use serde_json::Value;

fn media() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/audio/media")
}

fn scratch(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("docxdodyr-ff-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn ffmpeg_binary() -> PathBuf {
    PathBuf::from(std::env::var_os("DOCXDODYR_TEST_FFMPEG").expect("задайте DOCXDODYR_TEST_FFMPEG"))
}

fn assets_with_ffmpeg(dir: &Path) -> PathBuf {
    let assets = dir.join("audio assets");
    std::fs::create_dir_all(assets.join("bin")).unwrap();
    let name = if cfg!(windows) {
        "ffmpeg.exe"
    } else {
        "ffmpeg"
    };
    let target = assets.join("bin").join(name);
    #[cfg(unix)]
    std::os::unix::fs::symlink(ffmpeg_binary(), target).unwrap();
    #[cfg(not(unix))]
    std::fs::copy(ffmpeg_binary(), target).unwrap();
    assets
}

fn events(stdout: Vec<u8>) -> Vec<Value> {
    String::from_utf8(stdout)
        .unwrap()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

fn read_wav(path: &Path) -> (hound::WavSpec, Vec<i16>) {
    let mut reader = hound::WavReader::open(path).unwrap();
    let spec = reader.spec();
    (spec, reader.samples::<i16>().map(Result::unwrap).collect())
}

fn bleep(input: &Path, intervals: &str, tag: &str, decoder: &str) -> (i32, Vec<Value>, PathBuf) {
    let dir = scratch(tag);
    let work = dir.join("work dir");
    std::fs::create_dir_all(&work).unwrap();
    let assets = assets_with_ffmpeg(&dir);
    let intervals_path = work.join("intervals.json");
    std::fs::write(&intervals_path, intervals).unwrap();
    let out = dir.join("out.wav");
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
    assert!(output.stderr.is_empty());
    (output.status.code().unwrap(), events(output.stdout), out)
}

fn prepare(input: &Path, tag: &str) -> (i32, Vec<Value>, PathBuf) {
    let dir = scratch(tag);
    let work = dir.join("work dir");
    std::fs::create_dir_all(&work).unwrap();
    let assets = assets_with_ffmpeg(&dir);
    let output = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
        .arg("prepare")
        .arg("--input")
        .arg(input)
        .arg("--work")
        .arg(&work)
        .arg("--assets")
        .arg(&assets)
        .output_open()
        .unwrap();
    (output.status.code().unwrap(), events(output.stdout), work)
}

/// Файлы фикстур со звуком (`silent_video.mp4` — без звуковой дорожки).
fn audio_fixtures() -> Vec<PathBuf> {
    let mut files: Vec<PathBuf> = std::fs::read_dir(media())
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.is_file())
        .filter(|p| {
            let name = p.file_name().unwrap().to_string_lossy().into_owned();
            name != "make_media.sh" && name != "silent_video.mp4"
        })
        .collect();
    files.sort();
    files
}

#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn ffmpeg_accepts_all_fixtures() {
    // Приёмка сборки ffmpeg (11.3): команда из 5.1 на каждой фикстуре, код 0.
    let files = audio_fixtures();
    assert!(files.len() >= 20, "fixtures found: {}", files.len());
    for input in files {
        let dir = scratch("accept");
        let target = dir.join("audio16k.wav");
        let status = Command::new(ffmpeg_binary())
            .args(["-nostdin", "-hide_banner", "-v", "error", "-i"])
            .arg(&input)
            .args(["-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000"])
            .args(["-c:a", "pcm_s16le", "-f", "wav"])
            .arg(&target)
            .status()
            .unwrap();
        assert!(status.success(), "ffmpeg failed on {:?}", input.file_name());
        let (spec, samples) = read_wav(&target);
        assert_eq!((spec.sample_rate, spec.channels), (16_000, 1));
        assert!(!samples.is_empty(), "{:?}", input.file_name());
    }
}

#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn amr_falls_back_to_ffmpeg() {
    let (code, events, work) = prepare(&media().join("synthetic.amr"), "amr");
    assert_eq!(code, 0, "events: {events:?}");
    let done = events.last().unwrap();
    assert_eq!(done["event"], "prepared");
    assert_eq!(done["decoder"], "ffmpeg");
    assert_eq!(done["sample_rate"], 8000);
    assert_eq!(done["channels"], 1);
    let (spec, samples) = read_wav(&work.join("audio16k.wav"));
    assert_eq!((spec.sample_rate, spec.channels), (16_000, 1));
    // 50 кадров AMR по 20 мс.
    assert!((samples.len() as i64 - 16_000).abs() <= 960);
}

#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn opus_prepare_reports_source_format() {
    let (code, events, _) = prepare(&media().join("sine.opus"), "opus");
    assert_eq!(code, 0, "events: {events:?}");
    let done = events.last().unwrap();
    assert_eq!(done["decoder"], "ffmpeg");
    assert_eq!(done["sample_rate"], 48_000);
}

#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn bleep_reads_wav_from_pipe_with_unset_size() {
    // На wav ffmpeg и native дают одинаковые сэмплы; ffmpeg пишет в pipe без размера data.
    let dir = scratch("pipe-src");
    let input = dir.join("входной файл.wav");
    let rate = 44_100u32;
    let spec = hound::WavSpec {
        channels: 2,
        sample_rate: rate,
        bits_per_sample: 16,
        sample_format: hound::SampleFormat::Int,
    };
    let mut writer = hound::WavWriter::create(&input, spec).unwrap();
    for n in 0..rate * 2 {
        let v = ((n % 200) as i16 - 100) * 50;
        writer.write_sample(v).unwrap();
        writer.write_sample(-v).unwrap();
    }
    writer.finalize().unwrap();
    let intervals = r#"[{"from_ms":500,"to_ms":800}]"#;
    let (code_n, events_n, out_n) = bleep(&input, intervals, "pipe-native", "native");
    let (code_f, events_f, out_f) = bleep(&input, intervals, "pipe-ffmpeg", "ffmpeg");
    assert_eq!(code_n, 0, "{events_n:?}");
    assert_eq!(code_f, 0, "{events_f:?}");
    let (spec_f, samples_f) = read_wav(&out_f);
    let (spec_n, samples_n) = read_wav(&out_n);
    assert_eq!((spec_f.sample_rate, spec_f.channels), (44_100, 2));
    assert_eq!(spec_f, spec_n);
    assert_eq!(samples_f, samples_n);
    assert_eq!(events_f.last().unwrap()["event"], "done");
}

#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn bleep_on_opus_keeps_prepare_timeline() {
    let (code, events, out) = bleep(
        &media().join("sine.opus"),
        r#"[{"from_ms":200,"to_ms":400}]"#,
        "opus-bleep",
        "ffmpeg",
    );
    assert_eq!(code, 0, "{events:?}");
    let (spec, samples) = read_wav(&out);
    assert_eq!(spec.sample_rate, 48_000);
    let (_, prepared, work) = prepare(&media().join("sine.opus"), "opus-prep");
    let prepared_ms = prepared.last().unwrap()["duration_ms"].as_i64().unwrap();
    let _ = work;
    let bleep_ms = (samples.len() / spec.channels as usize) as i64 * 1000 / 48_000;
    assert!(
        (bleep_ms - prepared_ms).abs() <= 2,
        "{bleep_ms} vs {prepared_ms}"
    );
}

#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn bleep_ffmpeg_errors() {
    // Нет звука -> E_NO_AUDIO; мусор -> E_DECODE.
    let (code, events, out) = bleep(
        &media().join("silent_video.mp4"),
        "[]",
        "ff-silent",
        "ffmpeg",
    );
    assert_eq!(code, 5, "{events:?}");
    assert_eq!(events.last().unwrap()["code"], "E_NO_AUDIO");
    assert!(!out.exists());
    let dir = scratch("ff-garbage-src");
    let input = dir.join("мусор.opus");
    std::fs::write(&input, b"plain text, not audio".repeat(50)).unwrap();
    let (code, events, out) = bleep(&input, "[]", "ff-garbage", "ffmpeg");
    assert_eq!(code, 4, "{events:?}");
    assert_eq!(events.last().unwrap()["code"], "E_DECODE");
    assert!(!out.exists());
}

#[test]
fn bleep_ffmpeg_without_binary_is_decode_error() {
    // Без ffmpeg в assets: E_DECODE с причиной ffmpeg-unavailable (в обычном прогоне).
    let dir = scratch("no-ff");
    let work = dir.join("w");
    let assets = dir.join("a");
    std::fs::create_dir_all(&work).unwrap();
    std::fs::create_dir_all(&assets).unwrap();
    let intervals = work.join("intervals.json");
    std::fs::write(&intervals, "[]").unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
        .args(["bleep", "--input"])
        .arg(media().join("sine.opus"))
        .arg("--intervals")
        .arg(&intervals)
        .arg("--out")
        .arg(dir.join("o.wav"))
        .arg("--work")
        .arg(&work)
        .arg("--assets")
        .arg(&assets)
        .args(["--force-decoder", "ffmpeg"])
        .output_open()
        .unwrap();
    assert_eq!(output.status.code(), Some(4));
    let last = events(output.stdout).pop().unwrap();
    assert_eq!(last["code"], "E_DECODE");
    assert_eq!(last["reason"], "ffmpeg-unavailable");
}
