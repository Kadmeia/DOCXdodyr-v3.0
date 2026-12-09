//! Сайдкар `docxdodyr-audio`: разбор аргументов и выполнение подкоманд.

pub mod bleep;
pub mod cancel;
pub mod isolation;
#[cfg(windows)]
pub mod job;
pub mod prepare;
pub mod proc;
pub mod protocol;
pub mod transcribe;
pub mod turns;

use std::ffi::OsString;
use std::io::Write;
use std::path::PathBuf;

use protocol::{error_event, to_line, version_line, ErrorCode};

/// Подкоманды контракта (раздел 5).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Subcommand {
    Prepare,
    Transcribe,
    Turns,
    Bleep,
}

/// Разобранная командная строка.
#[derive(Debug, PartialEq, Eq)]
pub enum Invocation {
    Version,
    Run {
        command: Subcommand,
        assets: Option<PathBuf>,
        work: PathBuf,
        rest: Vec<OsString>,
    },
    /// Только для тестов: вернуть путь без искажений.
    #[cfg(feature = "test-helpers")]
    EchoPath(PathBuf),
}

/// Ошибка разбора аргументов: сообщение без путей.
#[derive(Debug, PartialEq, Eq)]
pub struct UsageError(pub &'static str);

/// Разбирает аргументы (без имени программы). Пути остаются `OsString`.
pub fn parse_args<I>(args: I) -> Result<Invocation, UsageError>
where
    I: IntoIterator<Item = OsString>,
{
    let mut iter = args.into_iter();
    let first = iter.next().ok_or(UsageError("missing subcommand"))?;
    let first_str = first.to_str().ok_or(UsageError("unknown subcommand"))?;
    let command = match first_str {
        "--version" => {
            return if iter.next().is_none() {
                Ok(Invocation::Version)
            } else {
                Err(UsageError("unexpected argument"))
            };
        }
        #[cfg(feature = "test-helpers")]
        "__echo-path" => {
            let path = iter.next().ok_or(UsageError("missing path"))?;
            return Ok(Invocation::EchoPath(PathBuf::from(path)));
        }
        "prepare" => Subcommand::Prepare,
        "transcribe" => Subcommand::Transcribe,
        "turns" => Subcommand::Turns,
        "bleep" => Subcommand::Bleep,
        _ => return Err(UsageError("unknown subcommand")),
    };

    let mut assets = None;
    let mut work = None;
    let mut rest = Vec::new();
    while let Some(arg) = iter.next() {
        match arg.to_str() {
            Some("--assets") => {
                if command == Subcommand::Turns {
                    return Err(UsageError("unexpected argument"));
                }
                let value = iter.next().ok_or(UsageError("missing value"))?;
                assets = Some(PathBuf::from(value));
            }
            Some("--work") => {
                let value = iter.next().ok_or(UsageError("missing value"))?;
                work = Some(PathBuf::from(value));
            }
            _ => rest.push(arg),
        }
    }
    let work = work.ok_or(UsageError("missing --work"))?;
    if assets.is_none() && command != Subcommand::Turns {
        return Err(UsageError("missing --assets"));
    }
    Ok(Invocation::Run {
        command,
        assets,
        work,
        rest,
    })
}

fn emit(out: &mut impl Write, value: &serde_json::Value) {
    // Ошибка записи в закрытый stdout не должна приводить к панике.
    let _ = writeln!(out, "{}", to_line(value));
    let _ = out.flush();
}

/// Выполняет вызов, печатает события в `out`, возвращает код выхода.
pub fn run<I>(args: I, out: &mut impl Write) -> i32
where
    I: IntoIterator<Item = OsString>,
{
    match parse_args(args) {
        Err(UsageError(message)) => {
            emit(out, &error_event(ErrorCode::Usage, message, None));
            ErrorCode::Usage.exit_code()
        }
        Ok(Invocation::Version) => {
            let _ = writeln!(out, "{}", version_line());
            let _ = out.flush();
            0
        }
        #[cfg(feature = "test-helpers")]
        Ok(Invocation::EchoPath(path)) => {
            let text = path.to_string_lossy().into_owned();
            emit(out, &serde_json::json!({"event": "echo", "path": text}));
            0
        }
        Ok(Invocation::Run {
            command: Subcommand::Turns,
            work,
            ..
        }) => turns::run(&work, out),
        Ok(Invocation::Run {
            command: Subcommand::Prepare,
            assets: Some(assets),
            work,
            rest,
        }) => prepare::run(&rest, &work, &assets, out),
        Ok(Invocation::Run {
            command: Subcommand::Bleep,
            assets: Some(assets),
            work,
            rest,
        }) => bleep::run(&rest, &work, &assets, out),
        Ok(Invocation::Run {
            command: Subcommand::Transcribe,
            assets: Some(assets),
            work,
            rest,
        }) => transcribe::run(&rest, &work, &assets, out),
        Ok(Invocation::Run { .. }) => {
            emit(
                out,
                &error_event(ErrorCode::Internal, "subcommand not implemented", None),
            );
            ErrorCode::Internal.exit_code()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn os(items: &[&str]) -> Vec<OsString> {
        items.iter().map(OsString::from).collect()
    }

    #[test]
    fn parses_version() {
        assert_eq!(parse_args(os(&["--version"])), Ok(Invocation::Version));
    }

    #[test]
    fn rejects_empty_and_unknown() {
        assert!(parse_args(os(&[])).is_err());
        assert!(parse_args(os(&["frobnicate"])).is_err());
        assert!(parse_args(os(&["--version", "x"])).is_err());
    }

    #[test]
    fn turns_takes_only_work() {
        assert!(parse_args(os(&["turns", "--work", "w"])).is_ok());
        assert!(parse_args(os(&["turns", "--assets", "a", "--work", "w"])).is_err());
        assert!(parse_args(os(&["turns"])).is_err());
    }

    #[test]
    fn other_commands_need_assets_and_work() {
        assert!(parse_args(os(&["prepare", "--work", "w"])).is_err());
        assert!(parse_args(os(&["prepare", "--assets", "a"])).is_err());
        let parsed = parse_args(os(&["prepare", "--assets", "a", "--work", "w", "in.wav"]));
        match parsed {
            Ok(Invocation::Run { rest, .. }) => assert_eq!(rest, os(&["in.wav"])),
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[cfg(unix)]
    #[test]
    fn keeps_non_utf8_paths() {
        use std::os::unix::ffi::OsStringExt;
        let bad = OsString::from_vec(vec![0x66, 0xff, 0x6f]);
        let args = vec![
            OsString::from("turns"),
            OsString::from("--work"),
            bad.clone(),
        ];
        match parse_args(args) {
            Ok(Invocation::Run { work, .. }) => assert_eq!(work.as_os_str(), bad.as_os_str()),
            other => panic!("unexpected: {other:?}"),
        }
    }
}
