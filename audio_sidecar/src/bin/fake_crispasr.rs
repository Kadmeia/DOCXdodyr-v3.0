//! Подставной `crispasr` для тестов сайдкара (feature `test-helpers`, в релиз не входит).
//!
//! Режимы задаются флагами в аргументах или в файле `fake_flags.txt` рядом с исполняемым
//! файлом (сайдкар передаёт фиксированный набор аргументов, поэтому файл — основной способ):
//! `--fail-avx2` — обычная сборка отказывается стартовать (в каталоге `crispasr-legacy` флаг
//! не действует), `--fail-avx2-always` — отказывают обе сборки, `--fail` — общий сбой,
//! `--hang` — не завершаться, `--spawn-child` — запустить дочерний процесс (для проверки
//! убийства дерева). Внутренний режим `--sleeper` — сам дочерний процесс.
//!
//! Каждый запуск дописывает аргументы в `fake_argv.txt` текущего каталога (строка `# <сборка>`,
//! затем по аргументу на строку), pid — в `fake_pids.txt`.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

const SPEECH: &str = "[00:00:00.890 --> 00:00:05.450]  (speaker 0) СЕКРЕТНАЯ РЕЧЬ ДЛЯ ПРОВЕРКИ";

fn sleep_ms(ms: u64) {
    std::thread::sleep(Duration::from_millis(ms));
}

fn own_dir() -> PathBuf {
    let exe = std::env::args_os()
        .next()
        .map(PathBuf::from)
        .unwrap_or_default();
    exe.parent().map(Path::to_path_buf).unwrap_or_default()
}

fn flags(args: &[String], dir: &Path) -> Vec<String> {
    let mut all: Vec<String> = args
        .iter()
        .filter(|a| a.starts_with("--fail") || *a == "--hang" || *a == "--spawn-child")
        .cloned()
        .collect();
    if let Ok(text) = std::fs::read_to_string(dir.join("fake_flags.txt")) {
        all.extend(text.split_whitespace().map(str::to_owned));
    }
    all
}

fn append(path: &str, text: &str) {
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .expect("open fake output");
    file.write_all(text.as_bytes()).expect("write fake output");
}

fn value_after(args: &[String], name: &str) -> Option<String> {
    let at = args.iter().position(|a| a == name)?;
    args.get(at + 1).cloned()
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) == Some("--sleeper") {
        loop {
            sleep_ms(1000);
        }
    }
    let dir = own_dir();
    let legacy = dir
        .file_name()
        .map(|n| n.to_string_lossy().contains("legacy"))
        .unwrap_or(false);
    let flags = flags(&args, &dir);
    let has = |name: &str| flags.iter().any(|f| f == name);

    let mut record = format!("# {}\n", if legacy { "legacy" } else { "normal" });
    for arg in &args {
        record.push_str(arg);
        record.push('\n');
    }
    append("fake_argv.txt", &record);

    if has("--spawn-child") {
        let child = Command::new(std::env::args_os().next().unwrap())
            .arg("--sleeper")
            // Внутри AppContainer устройство NUL открыть нельзя: потомок наследует handle.
            .stdin(Stdio::inherit())
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit())
            .spawn()
            .expect("spawn sleeper");
        append(
            "fake_pids.txt",
            &format!("main {}\nchild {}\n", std::process::id(), child.id()),
        );
        std::mem::forget(child);
    }

    eprintln!("crispasr 0.8.56 (fake) [backends: cpu]");
    eprintln!("ggml_metal_device_init: failed to enumerate devices");

    let avx2_refusal = (has("--fail-avx2") && !legacy) || has("--fail-avx2-always");
    if avx2_refusal {
        eprintln!("crispasr: this build was compiled for AVX2 but the CPU lacks avx2");
        std::process::exit(1);
    }
    if has("--fail") {
        println!("{SPEECH}");
        eprintln!("error: model load failed");
        eprintln!("Some unrelated line");
        std::process::exit(3);
    }

    eprintln!("crispasr: audio: 984224 samples (61.5 s) @ 16000 Hz, 4 threads");
    eprintln!("whisper_vad_segments_from_samples: detecting speech timestamps in 984224 samples");
    eprintln!("whisper_vad_segments_from_probs: Final speech segments after filtering: 16");
    eprintln!("crispasr: processing 4 slice(s)");
    if has("--hang") {
        loop {
            sleep_ms(1000);
        }
    }
    for percent in [25, 50, 75, 100] {
        eprintln!(
            "crispasr: progress = {percent:>3}% ({}/4 slices)",
            percent / 25
        );
        sleep_ms(30);
    }
    eprintln!("crispasr[diarize]: sortformer global pass — 17 turn(s) over 61.5 s");
    eprintln!("crispasr: transcribed 61.5s audio in 0.62s (99.0x realtime)");
    println!("{SPEECH}");

    if let Some(prefix) = value_after(&args, "-of") {
        std::fs::write(
            format!("{prefix}.json"),
            "{\"crispasr\":{\"backend\":\"fake\"},\"transcription\":[]}\n",
        )
        .expect("write result.json");
    }
}
