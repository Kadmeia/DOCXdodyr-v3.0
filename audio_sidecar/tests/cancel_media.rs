//! Отмена `prepare` и `bleep` (раздел 5): строка `cancel` и закрытый stdin дают `E_CANCELLED`
//! (код 8), дочерний ffmpeg убивается, частичные файлы не остаются.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::Value;

const LIMIT: Duration = Duration::from_secs(5);

fn scratch(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("docxdodyr-cm-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// Синтетический WAV: тон заданной длины (длинный — чтобы отмена пришла в середине работы).
fn write_wav(path: &Path, rate: u32, channels: u16, seconds: u32) {
    let spec = hound::WavSpec {
        channels,
        sample_rate: rate,
        bits_per_sample: 16,
        sample_format: hound::SampleFormat::Int,
    };
    let mut writer = hound::WavWriter::create(path, spec).unwrap();
    for n in 0..rate * seconds {
        let value = ((n % 109) as i16 - 54) * 200;
        for _ in 0..channels {
            writer.write_sample(value).unwrap();
        }
    }
    writer.finalize().unwrap();
}

struct Run {
    child: Child,
    lines: BufReader<std::process::ChildStdout>,
}

impl Run {
    fn start(command: &mut Command) -> Run {
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let lines = BufReader::new(child.stdout.take().unwrap());
        Run { child, lines }
    }

    fn event(&mut self) -> Value {
        let mut line = String::new();
        self.lines.read_line(&mut line).unwrap();
        serde_json::from_str(&line).expect("строка JSON")
    }

    /// Ждёт завершения: код выхода и последнее событие.
    fn finish(mut self) -> (Option<i32>, Value) {
        let started = Instant::now();
        let status = loop {
            if let Some(status) = self.child.try_wait().unwrap() {
                break status;
            }
            assert!(
                started.elapsed() < LIMIT,
                "сайдкар не завершился после отмены"
            );
            std::thread::sleep(Duration::from_millis(10));
        };
        let mut last = Value::Null;
        for line in self.lines.lines() {
            last = serde_json::from_str(&line.unwrap()).expect("строка JSON");
        }
        (status.code(), last)
    }

    fn send_cancel(&mut self) {
        let stdin = self.child.stdin.as_mut().unwrap();
        stdin.write_all(b"cancel\n").unwrap();
        stdin.flush().unwrap();
    }

    fn close_stdin(&mut self) {
        drop(self.child.stdin.take());
    }
}

fn assert_cancelled(result: (Option<i32>, Value)) {
    let (code, last) = result;
    assert_eq!(code, Some(8), "{last}");
    assert_eq!(last["event"], "error");
    assert_eq!(last["code"], "E_CANCELLED");
}

fn prepare_command(input: &Path, work: &Path, assets: &Path, decoder: &str) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"));
    command
        .args(["prepare", "--input"])
        .arg(input)
        .arg("--work")
        .arg(work)
        .arg("--assets")
        .arg(assets)
        .args(["--force-decoder", decoder]);
    command
}

fn bleep_command(input: &Path, dir: &Path, assets: &Path, decoder: &str) -> (Command, PathBuf) {
    let intervals = dir.join("intervals.json");
    std::fs::write(&intervals, r#"[{"from_ms": 1000, "to_ms": 2000}]"#).unwrap();
    let out = dir.join("out.wav");
    let mut command = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"));
    command
        .args(["bleep", "--input"])
        .arg(input)
        .arg("--intervals")
        .arg(&intervals)
        .arg("--out")
        .arg(&out)
        .arg("--work")
        .arg(dir.join("work"))
        .arg("--assets")
        .arg(assets)
        .args(["--force-decoder", decoder]);
    std::fs::create_dir_all(dir.join("work")).unwrap();
    (command, out)
}

// ---------------------------------------------------------------------------
// native: флаг проверяется в цикле декодирования.
// ---------------------------------------------------------------------------

#[test]
fn prepare_native_cancel_stops_decoding() {
    let dir = scratch("prep-native");
    let input = dir.join("long.wav");
    write_wav(&input, 48_000, 2, 600);
    let work = dir.join("work");
    let mut run = Run::start(&mut prepare_command(&input, &work, &dir, "native"));
    assert_eq!(run.event()["event"], "progress");
    let started = Instant::now();
    run.send_cancel();
    assert_cancelled(run.finish());
    assert!(started.elapsed() < LIMIT);
    assert!(!work.join("audio16k.wav").exists());
    assert!(!work.join("audio16k.wav.part").exists());
}

#[test]
fn prepare_native_closed_stdin_cancels() {
    let dir = scratch("prep-native-eof");
    let input = dir.join("long.wav");
    write_wav(&input, 48_000, 2, 600);
    let work = dir.join("work");
    let mut run = Run::start(&mut prepare_command(&input, &work, &dir, "native"));
    assert_eq!(run.event()["event"], "progress");
    run.close_stdin();
    assert_cancelled(run.finish());
    assert!(!work.join("audio16k.wav").exists());
}

#[test]
fn bleep_native_cancel_stops_decoding() {
    let dir = scratch("bleep-native");
    let input = dir.join("long.wav");
    write_wav(&input, 48_000, 2, 600);
    let (mut command, out) = bleep_command(&input, &dir, &dir, "native");
    let mut run = Run::start(&mut command);
    assert_eq!(run.event()["event"], "progress");
    let started = Instant::now();
    run.send_cancel();
    assert_cancelled(run.finish());
    assert!(started.elapsed() < LIMIT);
    assert!(!out.exists(), "частичный результат должен быть удалён");
}

#[test]
fn bleep_native_closed_stdin_cancels() {
    let dir = scratch("bleep-native-eof");
    let input = dir.join("long.wav");
    write_wav(&input, 48_000, 2, 600);
    let (mut command, out) = bleep_command(&input, &dir, &dir, "native");
    let mut run = Run::start(&mut command);
    assert_eq!(run.event()["event"], "progress");
    run.close_stdin();
    assert_cancelled(run.finish());
    assert!(!out.exists());
}

// ---------------------------------------------------------------------------
// ffmpeg: дочерний процесс убивается. Нужен `DOCXDODYR_TEST_FFMPEG`; ffmpeg запускается через
// обёртку с `-re`, чтобы обработка шла в реальном времени и отмена приходила посреди работы.
// ---------------------------------------------------------------------------

#[cfg(unix)]
fn slow_ffmpeg_assets(dir: &Path) -> (PathBuf, PathBuf) {
    use std::os::unix::fs::PermissionsExt;
    let real = std::env::var_os("DOCXDODYR_TEST_FFMPEG").expect("задайте DOCXDODYR_TEST_FFMPEG");
    let assets = dir.join("audio assets");
    std::fs::create_dir_all(assets.join("bin")).unwrap();
    let pid_file = dir.join("ffmpeg.pid");
    let script = assets.join("bin").join("ffmpeg");
    std::fs::write(
        &script,
        format!(
            "#!/bin/sh\necho $$ > '{}'\nexec '{}' -re \"$@\"\n",
            pid_file.display(),
            Path::new(&real).display()
        ),
    )
    .unwrap();
    std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
    (assets, pid_file)
}

#[cfg(unix)]
fn wait_pid(pid_file: &Path) -> i32 {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if let Ok(text) = std::fs::read_to_string(pid_file) {
            if let Ok(pid) = text.trim().parse::<i32>() {
                // Даём ffmpeg дойти до `exec` и начать работу.
                std::thread::sleep(Duration::from_millis(300));
                return pid;
            }
        }
        assert!(Instant::now() < deadline, "ffmpeg не запущен");
        std::thread::sleep(Duration::from_millis(20));
    }
}

#[cfg(unix)]
fn assert_dead(pid: i32) {
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        // SAFETY: сигнал 0 только проверяет существование процесса.
        if unsafe { libc::kill(pid, 0) } != 0 {
            return;
        }
        assert!(Instant::now() < deadline, "ffmpeg остался жив");
        std::thread::sleep(Duration::from_millis(20));
    }
}

#[cfg(unix)]
#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn prepare_ffmpeg_cancel_kills_child() {
    let dir = scratch("prep-ffmpeg");
    let input = dir.join("slow.wav");
    write_wav(&input, 16_000, 1, 60);
    let (assets, pid_file) = slow_ffmpeg_assets(&dir);
    let work = dir.join("work");
    let mut run = Run::start(&mut prepare_command(&input, &work, &assets, "ffmpeg"));
    assert_eq!(run.event()["event"], "progress");
    let pid = wait_pid(&pid_file);
    let started = Instant::now();
    run.send_cancel();
    assert_cancelled(run.finish());
    assert!(started.elapsed() < LIMIT);
    assert_dead(pid);
    assert!(!work.join("audio16k.wav").exists());
    assert!(!work.join("audio16k.wav.part").exists());
}

#[cfg(unix)]
#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn prepare_ffmpeg_closed_stdin_kills_child() {
    let dir = scratch("prep-ffmpeg-eof");
    let input = dir.join("slow.wav");
    write_wav(&input, 16_000, 1, 60);
    let (assets, pid_file) = slow_ffmpeg_assets(&dir);
    let work = dir.join("work");
    let mut run = Run::start(&mut prepare_command(&input, &work, &assets, "ffmpeg"));
    assert_eq!(run.event()["event"], "progress");
    let pid = wait_pid(&pid_file);
    run.close_stdin();
    assert_cancelled(run.finish());
    assert_dead(pid);
}

#[cfg(unix)]
#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn bleep_ffmpeg_cancel_kills_child() {
    let dir = scratch("bleep-ffmpeg");
    let input = dir.join("slow.wav");
    write_wav(&input, 16_000, 1, 60);
    let (assets, pid_file) = slow_ffmpeg_assets(&dir);
    let (mut command, out) = bleep_command(&input, &dir, &assets, "ffmpeg");
    let mut run = Run::start(&mut command);
    assert_eq!(run.event()["event"], "progress");
    let pid = wait_pid(&pid_file);
    let started = Instant::now();
    run.send_cancel();
    assert_cancelled(run.finish());
    assert!(started.elapsed() < LIMIT);
    assert_dead(pid);
    assert!(!out.exists(), "частичный результат должен быть удалён");
}

#[cfg(unix)]
#[test]
#[ignore = "нужен DOCXDODYR_TEST_FFMPEG"]
fn bleep_ffmpeg_closed_stdin_kills_child() {
    let dir = scratch("bleep-ffmpeg-eof");
    let input = dir.join("slow.wav");
    write_wav(&input, 16_000, 1, 60);
    let (assets, pid_file) = slow_ffmpeg_assets(&dir);
    let (mut command, out) = bleep_command(&input, &dir, &assets, "ffmpeg");
    let mut run = Run::start(&mut command);
    assert_eq!(run.event()["event"], "progress");
    let pid = wait_pid(&pid_file);
    run.close_stdin();
    assert_cancelled(run.finish());
    assert_dead(pid);
    assert!(!out.exists());
}
