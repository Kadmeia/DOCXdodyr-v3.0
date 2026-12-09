//! Изоляция запуска (раздел 10, задача 8): `net_probe` под профилем `sandbox-exec` на macOS и в
//! AppContainer на Windows.
#![cfg(all(feature = "test-helpers", any(target_os = "macos", windows)))]

mod support;

use std::ffi::OsString;
use std::fs::File;
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use docxdodyr_audio::isolation::{self, Launch, Mode, Wrapped};
use docxdodyr_audio::proc::Exit;

fn probe() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_net_probe"))
}

fn scratch(base: &Path, tag: &str) -> PathBuf {
    let dir = base.join(format!("docxdodyr-iso-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir.canonicalize().unwrap()
}

fn tmp_scratch(tag: &str) -> PathBuf {
    scratch(&std::env::temp_dir(), tag)
}

#[cfg(unix)]
fn home_scratch(tag: &str) -> PathBuf {
    let home = PathBuf::from(std::env::var_os("HOME").expect("HOME"));
    scratch(&home, tag)
}

fn base_env(work: &Path) -> Vec<(OsString, OsString)> {
    let mut env = Vec::new();
    if cfg!(windows) {
        for name in ["SystemRoot", "SystemDrive", "windir"] {
            if let Some(value) = std::env::var_os(name) {
                env.push((name.into(), value));
            }
        }
        env.extend(docxdodyr_audio::transcribe::profile_env(work));
    } else {
        let _ = work;
        env.push(("PATH".into(), "/usr/bin:/bin".into()));
    }
    env
}

struct Probe {
    mode: Mode,
    reason: Option<String>,
    exit: Exit,
    output: String,
}

/// Запускает `net_probe <args>` через `isolation` (или напрямую, если `isolated` ложно).
fn run_probe(work: &Path, isolated: bool, args: &[&str]) -> Result<Probe, String> {
    let program = probe();
    let bin_dir = program.parent().unwrap().to_path_buf();
    let launch = Launch {
        program: &program,
        args: args.iter().map(OsString::from).collect(),
        work,
        bin_dir: &bin_dir,
        models_dir: &bin_dir,
    };
    let wrapped: Wrapped = if isolated {
        isolation::wrap(&launch).map_err(|f| format!("{f:?}"))?
    } else {
        isolation::unisolated(&launch, "test")
    };
    let log_path = work.join("probe.log");
    let log = File::create(&log_path).map_err(|e| e.to_string())?;
    let (mut running, wrapped) = isolation::start(&launch, wrapped, work, &base_env(work), &log)
        .map_err(|e| e.to_string())?;
    let started = Instant::now();
    let exit = loop {
        if let Some(exit) = running.poll().map_err(|e| e.to_string())? {
            break exit;
        }
        if started.elapsed() > Duration::from_secs(30) {
            running.kill_tree();
            return Err("net_probe не завершился за 30 с".into());
        }
        std::thread::sleep(Duration::from_millis(20));
    };
    let output = std::fs::read_to_string(&log_path).unwrap_or_default();
    Ok(Probe {
        mode: wrapped.mode,
        reason: wrapped.reason.clone(),
        exit,
        output,
    })
}

fn connected(probe: &Probe) -> bool {
    probe.exit.code == Some(0) && probe.output.trim() == "ok"
}

// ---------------------------------------------------------------------------------------
// macOS: профиль sandbox-exec (10.1).
// ---------------------------------------------------------------------------------------
#[cfg(target_os = "macos")]
mod macos {
    use super::*;

    #[test]
    fn probe_connects_without_profile_and_not_under_it() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap().to_string();
        let work = tmp_scratch("net");

        let free = run_probe(&work, false, &["connect", &addr]).unwrap();
        assert!(
            connected(&free),
            "без профиля соединение должно проходить: {:?}",
            free.output
        );

        let sandboxed = run_probe(&work, true, &["connect", &addr]).unwrap();
        assert_eq!(sandboxed.mode, Mode::SandboxExec);
        assert_eq!(sandboxed.reason, None);
        assert!(
            !connected(&sandboxed),
            "под профилем соединение должно быть запрещено"
        );
        assert_eq!(sandboxed.output.trim(), "blocked");
        let _ = std::fs::remove_dir_all(&work);
    }

    #[test]
    fn write_outside_work_is_denied_but_inside_is_allowed() {
        // Каталог внутри $HOME: /private/var/folders по профилю доступен для записи.
        let outside = home_scratch("outside");
        let work = tmp_scratch("work");
        let target = outside.join("x.txt");

        let control = run_probe(&work, false, &["write", target.to_str().unwrap()]).unwrap();
        assert!(connected(&control));
        std::fs::remove_file(&target).unwrap();

        let denied = run_probe(&work, true, &["write", target.to_str().unwrap()]).unwrap();
        assert!(!connected(&denied));
        assert!(!target.exists(), "файл вне work не должен появиться");

        let inside = work.join("in.txt");
        let allowed = run_probe(&work, true, &["write", inside.to_str().unwrap()]).unwrap();
        assert!(connected(&allowed), "{:?}", allowed.output);
        assert!(inside.exists());
        let _ = std::fs::remove_dir_all(&outside);
        let _ = std::fs::remove_dir_all(&work);
    }

    #[test]
    fn reading_home_is_denied_except_work_chain() {
        let other = home_scratch("other");
        let secret = other.join("secret.txt");
        std::fs::write(&secret, b"s").unwrap();
        let work = home_scratch("workhome");
        let own = work.join("own.txt");
        std::fs::write(&own, b"o").unwrap();

        let control = run_probe(&work, false, &["read", secret.to_str().unwrap()]).unwrap();
        assert!(connected(&control));
        let denied = run_probe(&work, true, &["read", secret.to_str().unwrap()]).unwrap();
        assert!(!connected(&denied), "чтение чужого файла в $HOME запрещено");
        let allowed = run_probe(&work, true, &["read", own.to_str().unwrap()]).unwrap();
        assert!(
            connected(&allowed),
            "work в $HOME доступен через предков: {:?}",
            allowed.output
        );
        let _ = std::fs::remove_dir_all(&other);
        let _ = std::fs::remove_dir_all(&work);
    }

    #[test]
    fn awkward_work_path_does_not_break_profile() {
        let base = home_scratch("awkward");
        let work = base.join("раб \"кав\" (ск) x;y");
        std::fs::create_dir_all(&work).unwrap();
        let target = work.join("файл.txt");
        let result = run_probe(&work, true, &["write", target.to_str().unwrap()]).unwrap();
        assert_eq!(result.mode, Mode::SandboxExec);
        assert!(connected(&result), "{:?}", result.output);
        assert!(target.exists());
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn transcribe_announces_sandbox_exec() {
        let env = support::env("macfull", false, "");
        let (code, events) = support::run_to_end(&env, &[], &[]);
        assert_eq!(code, 0, "{events:?}");
        assert_eq!(events[0]["mode"], "sandbox-exec");
        assert!(events[0]["reason"].is_null());
    }

    #[test]
    fn missing_directory_fails_closed_with_isolation_error() {
        let program = probe();
        let bin_dir = program.parent().unwrap().to_path_buf();
        let work = tmp_scratch("gone");
        let missing = work.join("нет такого");
        let launch = Launch {
            program: &program,
            args: vec![],
            work: &missing,
            bin_dir: &bin_dir,
            models_dir: &bin_dir,
        };
        let failure = isolation::wrap(&launch).err().expect("ожидался отказ");
        let text = format!("{failure:?}");
        assert!(text.contains("Isolation"), "{text}");
        let _ = std::fs::remove_dir_all(&work);
    }
}

// ---------------------------------------------------------------------------------------
// Windows: AppContainer (10.2).
// ---------------------------------------------------------------------------------------
#[cfg(windows)]
mod windows {
    use super::*;
    use std::net::UdpSocket;

    /// IPv4 раннера не из loopback: адрес исходящего интерфейса (пакеты UDP не отправляются).
    fn lan_ip() -> String {
        let socket = UdpSocket::bind("0.0.0.0:0").expect("udp bind");
        socket
            .connect("192.0.2.1:9")
            .expect("маршрут по умолчанию отсутствует");
        let ip = socket.local_addr().unwrap().ip();
        assert!(!ip.is_loopback(), "нет не-loopback адреса: {ip}");
        ip.to_string()
    }

    #[test]
    fn probe_is_isolated_in_appcontainer() {
        let listener = TcpListener::bind("0.0.0.0:0").unwrap();
        let addr = format!("{}:{}", lan_ip(), listener.local_addr().unwrap().port());
        let work = tmp_scratch("ac");

        let free = run_probe(&work, false, &["connect", &addr]).unwrap();
        assert!(
            connected(&free),
            "вне контейнера соединение должно проходить ({addr}): {:?}",
            free.output
        );

        let boxed = run_probe(&work, true, &["connect", &addr]).unwrap();
        assert_eq!(
            boxed.mode,
            Mode::AppContainer,
            "AppContainer не применён, причина: {:?} (служба mpssvc остановлена? R14)",
            boxed.reason
        );
        assert!(
            !connected(&boxed),
            "внутри AppContainer соединение прошло: изоляция не сработала (служба брандмауэра mpssvc/BFE?)"
        );
        let _ = std::fs::remove_dir_all(&work);
    }

    #[test]
    fn work_is_writable_inside_appcontainer() {
        let work = tmp_scratch("acw");
        let target = work.join("out.txt");
        let boxed = run_probe(&work, true, &["write", target.to_str().unwrap()]).unwrap();
        assert_eq!(boxed.mode, Mode::AppContainer, "{:?}", boxed.reason);
        assert!(connected(&boxed), "{:?}", boxed.output);
        let _ = std::fs::remove_dir_all(&work);
    }

    #[test]
    fn transcribe_runs_fake_crispasr_in_appcontainer() {
        let env = support::env("acfull", false, "");
        let (code, events) = support::run_to_end(&env, &[], &[]);
        assert_eq!(code, 0, "{events:?}");
        assert_eq!(
            events[0]["mode"], "appcontainer",
            "изоляция не применена: {:?}",
            events[0]
        );
    }

    #[test]
    fn forced_profile_failure_falls_back_to_none_with_reason() {
        let env = support::env("acfail", false, "");
        let (code, events) =
            support::run_to_end(&env, &[], &[("DOCXDODYR_TEST_FAIL_APPCONTAINER", "1")]);
        assert_eq!(code, 0, "{events:?}");
        assert_eq!(events[0]["mode"], "none");
        assert!(events[0]["reason"].is_string(), "{:?}", events[0]);
    }
}
