//! Изоляция запуска crispasr (раздел 10). Здесь — интерфейс, которым пользуется `transcribe`;
//! режимы `sandbox-exec` и `appcontainer` добавляются в отдельных модулях платформ.

use std::ffi::OsString;
use std::fs::File;
use std::io;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use crate::prepare::Failure;
use crate::proc::Running;

pub mod macos;
pub mod windows;

/// Режим изоляции в событии `isolation`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    SandboxExec,
    AppContainer,
    None,
}

impl Mode {
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::SandboxExec => "sandbox-exec",
            Mode::AppContainer => "appcontainer",
            Mode::None => "none",
        }
    }
}

/// Что нужно запустить и какие каталоги ему доступны.
pub struct Launch<'a> {
    pub program: &'a Path,
    pub args: Vec<OsString>,
    pub work: &'a Path,
    pub bin_dir: &'a Path,
    pub models_dir: &'a Path,
}

/// Итоговая команда запуска: исходная или обёрнутая изоляцией.
pub struct Wrapped {
    pub mode: Mode,
    pub reason: Option<String>,
    pub program: PathBuf,
    pub args: Vec<OsString>,
    /// Windows: подготовленный AppContainer; запуск идёт через `CreateProcessW`
    /// (`windows::spawn`), поля `program` и `args` при этом описывают исходную команду.
    #[cfg(windows)]
    pub container: Option<windows::Container>,
}

/// Запуск без изоляции; `reason` объясняет, почему её нет.
pub fn unisolated(launch: &Launch<'_>, reason: &str) -> Wrapped {
    Wrapped {
        mode: Mode::None,
        reason: Some(reason.to_owned()),
        program: launch.program.to_path_buf(),
        args: launch.args.clone(),
        #[cfg(windows)]
        container: None,
    }
}

/// Оборачивает запуск в изоляцию. Сбой применения изоляции на macOS — `E_ISOLATION`
/// (fail-closed); на Windows и Linux возможен запуск без изоляции с `reason`.
#[cfg(target_os = "macos")]
pub fn wrap(launch: &Launch<'_>) -> Result<Wrapped, Failure> {
    macos::wrap(launch)
}

#[cfg(windows)]
pub fn wrap(launch: &Launch<'_>) -> Result<Wrapped, Failure> {
    Ok(windows::wrap(launch))
}

/// Linux не продуктовая платформа (раздел 10.3): без изоляции.
#[cfg(not(any(target_os = "macos", windows)))]
pub fn wrap(launch: &Launch<'_>) -> Result<Wrapped, Failure> {
    Ok(unisolated(launch, "unsupported_platform"))
}

fn spawn_plain(
    wrapped: &Wrapped,
    work: &Path,
    env: &[(OsString, OsString)],
    log: &File,
) -> io::Result<Running> {
    let mut command = Command::new(&wrapped.program);
    command
        .args(&wrapped.args)
        .current_dir(work)
        .env_clear()
        .envs(env.iter().map(|(k, v)| (k, v)))
        .stdin(Stdio::null())
        .stdout(Stdio::from(log.try_clone()?))
        .stderr(Stdio::from(log.try_clone()?));
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    Running::spawn(&mut command)
}

/// Запускает обёрнутую команду: stdin — пустой, stdout и stderr — `log`, окружение — только
/// `env`, текущий каталог — `work`. Windows: если запуск в AppContainer не удался, процесс
/// запускается без изоляции, а возвращённый `Wrapped` несёт `mode: none` и причину.
pub fn start(
    launch: &Launch<'_>,
    wrapped: Wrapped,
    work: &Path,
    env: &[(OsString, OsString)],
    log: &File,
) -> io::Result<(Running, Wrapped)> {
    #[cfg(windows)]
    {
        if let Some(container) = &wrapped.container {
            return match windows::spawn(container, &wrapped.program, &wrapped.args, work, env, log)
            {
                Ok(raw) => Ok((Running::from_raw(raw), wrapped)),
                Err(error) => {
                    // Только код ошибки ОС, без путей и аргументов.
                    #[cfg(feature = "test-helpers")]
                    eprintln!("appcontainer spawn: os error {:?}", error.raw_os_error());
                    #[cfg(not(feature = "test-helpers"))]
                    let _ = error;
                    let fallback = unisolated(launch, windows::Downgrade::Launch.reason());
                    let running = spawn_plain(&fallback, work, env, log)?;
                    Ok((running, fallback))
                }
            };
        }
    }
    let _ = launch;
    let running = spawn_plain(&wrapped, work, env, log)?;
    Ok((running, wrapped))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mode_names_follow_contract() {
        assert_eq!(Mode::SandboxExec.as_str(), "sandbox-exec");
        assert_eq!(Mode::AppContainer.as_str(), "appcontainer");
        assert_eq!(Mode::None.as_str(), "none");
    }

    #[test]
    fn none_mode_keeps_command_unchanged() {
        let launch = Launch {
            program: Path::new("bin/crispasr"),
            args: vec![OsString::from("-pp")],
            work: Path::new("work"),
            bin_dir: Path::new("bin"),
            models_dir: Path::new("models"),
        };
        let wrapped = unisolated(&launch, "test");
        assert_eq!(wrapped.mode, Mode::None);
        assert_eq!(wrapped.reason.as_deref(), Some("test"));
        assert_eq!(wrapped.program, Path::new("bin/crispasr"));
        assert_eq!(wrapped.args, vec![OsString::from("-pp")]);
    }
}
