//! macOS: профиль `sandbox-exec` (раздел 10.1).
//!
//! Текст профиля не содержит ни одного пути: пути приходят параметрами `-D KEY=значение` и
//! читаются через `(param "KEY")`, поэтому пробел, кириллица, кавычка или скобка в пути не
//! ломают профиль. Сборка профиля и параметров — чистые функции, доступные на любой платформе.

use std::ffi::OsString;
use std::path::{Path, PathBuf};

/// Профиль образца `protokol.sh` (решение Р4) с предками каталогов вместо жёстких путей.
/// Запись в `/private/var/folders` оставлена как в образце: там `$TMPDIR`, work-папка и
/// пользовательский кэш Darwin (см. результат живой проверки Metal-кэша в заметках).
const PROFILE_HEAD: &str = "(version 1)
(allow default)
(deny network*)
(deny file-read* (subpath \"/Users\") (subpath \"/Volumes\"))
(allow file-read-metadata)
(allow file-read* (subpath (param \"BIN\")) (subpath (param \"MODELS\")) (subpath (param \"WORK\"))";

const PROFILE_TAIL: &str = ")
(deny file-write*)
(allow file-write* (subpath (param \"WORK\")) (subpath \"/private/var/folders\") (literal \"/dev/null\"))
";

/// Каталоги-предки `paths`, лежащие внутри `/Users` или `/Volumes` (сами `/Users` и `/Volumes`
/// включаются), без повторов и в стабильном порядке.
pub fn ancestors(paths: &[&Path]) -> Vec<PathBuf> {
    let mut found: Vec<PathBuf> = Vec::new();
    for path in paths {
        let mut chain: Vec<&Path> = path
            .ancestors()
            .skip(1)
            .filter(|a| a.starts_with("/Users") || a.starts_with("/Volumes"))
            .collect();
        chain.reverse();
        for ancestor in chain {
            if !found.iter().any(|f| f == ancestor) {
                found.push(ancestor.to_path_buf());
            }
        }
    }
    found
}

/// Текст профиля для `ancestor_count` предков: только имена параметров `ANC0`…
pub fn profile(ancestor_count: usize) -> String {
    let mut text = String::from(PROFILE_HEAD);
    for index in 0..ancestor_count {
        text.push_str(&format!(" (literal (param \"ANC{index}\"))"));
    }
    text.push_str(PROFILE_TAIL);
    text
}

/// Аргументы `sandbox-exec` до команды: `-p <профиль> -D BIN=… -D MODELS=… -D WORK=… -D ANCi=…`.
/// Пути должны быть уже приведены через `realpath`.
pub fn sandbox_args(bin: &Path, models: &Path, work: &Path) -> Vec<OsString> {
    let ancestors = ancestors(&[bin, models, work]);
    let mut args: Vec<OsString> = vec!["-p".into(), profile(ancestors.len()).into()];
    let mut define = |key: &str, value: &Path| {
        let mut item = OsString::from(format!("-D{key}="));
        item.push(value);
        args.push(item);
    };
    define("BIN", bin);
    define("MODELS", models);
    define("WORK", work);
    for (index, ancestor) in ancestors.iter().enumerate() {
        define(&format!("ANC{index}"), ancestor);
    }
    args
}

#[cfg(target_os = "macos")]
pub use imp::wrap;

#[cfg(target_os = "macos")]
mod imp {
    use super::sandbox_args;
    use crate::isolation::{Launch, Mode, Wrapped};
    use crate::prepare::Failure;
    use crate::protocol::ErrorCode;
    use std::process::{Command, Stdio};

    const SANDBOX_EXEC: &str = "/usr/bin/sandbox-exec";

    fn fail(message: &'static str) -> Failure {
        Failure::new(ErrorCode::Isolation, message)
    }

    /// Оборачивает запуск в `sandbox-exec`. Любой сбой — `E_ISOLATION` (fail-closed): сначала
    /// профиль применяется к заведомо безвредной команде, и только при успехе запускается
    /// настоящая.
    pub fn wrap(launch: &Launch<'_>) -> Result<Wrapped, Failure> {
        let real = |path: &std::path::Path| {
            std::fs::canonicalize(path).map_err(|_| fail("isolation path is not available"))
        };
        let bin = real(launch.bin_dir)?;
        let models = real(launch.models_dir)?;
        let work = real(launch.work)?;
        let program = real(launch.program)?;
        let prefix = sandbox_args(&bin, &models, &work);

        let status = Command::new(SANDBOX_EXEC)
            .args(&prefix)
            .arg("/usr/bin/true")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map_err(|_| fail("sandbox-exec cannot be started"))?;
        if !status.success() {
            return Err(fail("sandbox profile cannot be applied"));
        }

        let mut args = prefix;
        args.push(program.into_os_string());
        args.extend(launch.args.iter().cloned());
        Ok(Wrapped {
            mode: Mode::SandboxExec,
            reason: None,
            program: SANDBOX_EXEC.into(),
            args,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn profile_has_no_paths_only_parameter_names() {
        let text = profile(2);
        assert!(text.contains("(literal (param \"ANC0\")) (literal (param \"ANC1\"))"));
        assert!(!text.contains("ANC2"));
        assert!(text.contains("(deny network*)"));
        assert!(text.contains("(subpath (param \"WORK\"))"));
        // балансировка скобок
        let open = text.matches('(').count();
        let close = text.matches(')').count();
        assert_eq!(open, close);
    }

    /// Путь внутри `/Users`; литерал целиком не пишется, чтобы в исходниках не было домашних путей.
    fn home(rest: &str) -> PathBuf {
        Path::new("/Users").join("me").join(rest)
    }

    #[cfg(unix)]
    #[test]
    fn ancestors_cover_users_and_volumes_only() {
        let found = ancestors(&[
            Path::new("/Volumes/CodeOS/app/bin"),
            &home("Applications/D/models"),
            Path::new("/private/var/folders/x/work"),
        ]);
        let names: Vec<_> = found
            .iter()
            .map(|p| p.to_str().unwrap().to_owned())
            .collect();
        assert_eq!(
            names,
            [
                "/Volumes".to_owned(),
                "/Volumes/CodeOS".to_owned(),
                "/Volumes/CodeOS/app".to_owned(),
                "/Users".to_owned(),
                home("").to_str().unwrap().trim_end_matches('/').to_owned(),
                home("Applications").to_str().unwrap().to_owned(),
                home("Applications/D").to_str().unwrap().to_owned(),
            ]
        );
    }

    #[test]
    fn ancestors_skip_duplicates() {
        let found = ancestors(&[&home("b/bin"), &home("b/models")]);
        assert_eq!(found.len(), 3);
    }

    #[test]
    fn awkward_paths_travel_only_as_defines() {
        let work = home("раб \"кав\" (ск) x/work");
        let args = sandbox_args(Path::new("/b"), Path::new("/m"), &work);
        assert_eq!(args[0], "-p");
        let text = args[1].to_str().unwrap();
        assert!(!text.contains("раб"));
        assert!(!text.contains("кав"));
        let defines: Vec<_> = args[2..]
            .iter()
            .map(|a| a.to_str().unwrap().to_owned())
            .collect();
        assert!(defines.contains(&format!("-DWORK={}", work.display())));
        assert!(defines.contains(&"-DANC0=/Users".to_owned()));
    }
}
