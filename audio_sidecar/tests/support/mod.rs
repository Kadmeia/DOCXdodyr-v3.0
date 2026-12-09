//! Общие помощники интеграционных тестов `transcribe` и отмены: каталог ассетов с подставным
//! crispasr и запуск сайдкара с открытым stdin.
#![allow(dead_code)]

use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::time::{Duration, Instant};

use serde_json::Value;

pub const SPEECH_MARK: &str = "СЕКРЕТНАЯ РЕЧЬ";

pub fn scratch(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("docxdodyr-tr-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir.canonicalize().unwrap()
}

pub fn exe_name(base: &str) -> String {
    if cfg!(windows) {
        format!("{base}.exe")
    } else {
        base.to_owned()
    }
}

pub struct Env {
    pub root: PathBuf,
    pub assets: PathBuf,
    pub work: PathBuf,
}

/// Ассеты с подставным crispasr в `bin/crispasr` и (по желанию) `bin/crispasr-legacy`.
pub fn env(tag: &str, with_legacy: bool, flags: &str) -> Env {
    let root = scratch(tag);
    let assets = root.join("audio assets").join("кириллица");
    let work = root.join("work dir");
    std::fs::create_dir_all(&work).unwrap();
    std::fs::create_dir_all(assets.join("models")).unwrap();
    for model in [
        "gigaam-v4-e2e-rnnt-q8_0.gguf",
        "Nemotron-3-Diarization.q8_0.gguf",
        "ggml-silero-v6.2.0.bin",
    ] {
        std::fs::write(assets.join("models").join(model), b"model").unwrap();
    }
    std::fs::write(work.join("audio16k.wav"), b"RIFF").unwrap();
    let mut dirs = vec!["crispasr"];
    if with_legacy {
        dirs.push("crispasr-legacy");
    }
    for dir in dirs {
        let target_dir = assets.join("bin").join(dir);
        std::fs::create_dir_all(&target_dir).unwrap();
        std::fs::copy(
            env!("CARGO_BIN_EXE_fake_crispasr"),
            target_dir.join(exe_name("crispasr")),
        )
        .unwrap();
        std::fs::write(target_dir.join("fake_flags.txt"), flags).unwrap();
    }
    Env { root, assets, work }
}

pub fn sidecar_command(env: &Env, extra: &[&str]) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"));
    command
        .arg("transcribe")
        .arg("--work")
        .arg(&env.work)
        .arg("--assets")
        .arg(&env.assets)
        .args(extra);
    command
}

/// Запущенный сайдкар: stdin открыт, строки stdout приходят через канал.
pub struct Session {
    pub child: Child,
    pub stdin: Option<ChildStdin>,
    lines: Receiver<String>,
    pub seen: Vec<Value>,
}

impl Session {
    pub fn start(mut command: Command) -> Session {
        command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            // Как Python с `start_new_session`: сайдкар — лидер своей группы процессов.
            command.process_group(0);
        }
        let mut child = command.spawn().unwrap();
        let stdin = child.stdin.take();
        let stdout = child.stdout.take().unwrap();
        let (sender, lines) = mpsc::channel();
        std::thread::spawn(move || {
            use std::io::{BufRead, BufReader};
            for line in BufReader::new(stdout).lines() {
                match line {
                    Ok(line) => {
                        if sender.send(line).is_err() {
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
        });
        Session {
            child,
            stdin,
            lines,
            seen: Vec::new(),
        }
    }

    /// Ждёт событие, подходящее под предикат; остальные копятся в `seen`.
    pub fn wait_for(&mut self, what: &str, pred: impl Fn(&Value) -> bool) -> Value {
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let left = deadline.saturating_duration_since(Instant::now());
            match self.lines.recv_timeout(left) {
                Ok(line) => {
                    let value: Value = serde_json::from_str(&line)
                        .unwrap_or_else(|_| panic!("not JSON: {line:?}"));
                    self.seen.push(value.clone());
                    if pred(&value) {
                        return value;
                    }
                }
                Err(RecvTimeoutError::Timeout) => panic!("timeout waiting for {what}"),
                Err(RecvTimeoutError::Disconnected) => {
                    panic!("stdout closed while waiting for {what}: {:?}", self.seen)
                }
            }
        }
    }

    /// Дочитывает stdout до конца и возвращает код выхода (с ожиданием не дольше `limit`).
    pub fn finish(&mut self, limit: Duration) -> (Option<i32>, Vec<Value>, Duration) {
        let started = Instant::now();
        loop {
            if let Some(status) = self.child.try_wait().unwrap() {
                while let Ok(line) = self.lines.recv_timeout(Duration::from_millis(500)) {
                    self.seen.push(serde_json::from_str(&line).unwrap());
                }
                return (status.code(), self.seen.clone(), started.elapsed());
            }
            if started.elapsed() > limit {
                let _ = self.child.kill();
                panic!("sidecar did not exit in {limit:?}: {:?}", self.seen);
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }
}

/// Полный прогон: stdin держится открытым до завершения.
pub fn run_to_end(env: &Env, extra: &[&str], envs: &[(&str, &str)]) -> (i32, Vec<Value>) {
    let mut command = sidecar_command(env, extra);
    for (key, value) in envs {
        command.env(key, value);
    }
    let mut session = Session::start(command);
    let (code, events, _) = session.finish(Duration::from_secs(60));
    drop(session.stdin.take());
    (code.expect("exit code"), events)
}

/// Аргументы каждого запуска crispasr: `(сборка, [аргументы])`.
pub fn argv_runs(work: &Path) -> Vec<(String, Vec<String>)> {
    let text = std::fs::read_to_string(work.join("fake_argv.txt")).unwrap_or_default();
    let mut runs: Vec<(String, Vec<String>)> = Vec::new();
    for line in text.lines() {
        if let Some(build) = line.strip_prefix("# ") {
            runs.push((build.to_owned(), Vec::new()));
        } else if let Some(last) = runs.last_mut() {
            last.1.push(line.to_owned());
        }
    }
    runs
}

pub fn read_pids(work: &Path) -> Option<(u32, u32)> {
    let text = std::fs::read_to_string(work.join("fake_pids.txt")).ok()?;
    let mut main = None;
    let mut child = None;
    for line in text.lines() {
        if let Some(v) = line.strip_prefix("main ") {
            main = v.parse().ok();
        }
        if let Some(v) = line.strip_prefix("child ") {
            child = v.parse().ok();
        }
    }
    Some((main?, child?))
}

pub fn pid_alive(pid: u32) -> bool {
    #[cfg(unix)]
    {
        // SAFETY: kill с сигналом 0 только проверяет существование процесса.
        unsafe { libc::kill(pid as libc::pid_t, 0) == 0 }
    }
    #[cfg(windows)]
    {
        let output = Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH"])
            .output()
            .unwrap();
        String::from_utf8_lossy(&output.stdout).contains(&pid.to_string())
    }
}

pub fn wait_dead(pids: &[u32], limit: Duration) -> bool {
    let started = Instant::now();
    while started.elapsed() < limit {
        if pids.iter().all(|p| !pid_alive(*p)) {
            return true;
        }
        std::thread::sleep(Duration::from_millis(25));
    }
    false
}
