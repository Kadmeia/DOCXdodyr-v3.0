//! Контракт командной строки сайдкара (раздел 5).

use std::process::Command;

use serde_json::Value;

fn sidecar() -> Command {
    Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
}

fn json_lines(stdout: &[u8]) -> Vec<Value> {
    let text = String::from_utf8(stdout.to_vec()).expect("stdout is UTF-8");
    assert!(
        text.is_empty() || text.ends_with('\n'),
        "no trailing newline"
    );
    text.lines()
        .map(|line| serde_json::from_str(line).expect("every stdout line is valid JSON"))
        .collect()
}

#[test]
fn version_prints_exactly_one_json_line() {
    let output = sidecar().arg("--version").output().unwrap();
    assert_eq!(output.status.code(), Some(0));
    let text = String::from_utf8(output.stdout).unwrap();
    assert_eq!(text.matches('\n').count(), 1);
    assert!(text.ends_with('\n'));
    assert_eq!(
        text,
        "{\"name\":\"docxdodyr-audio\",\"version\":\"1.0.0\",\"protocol\":1}\n"
    );
    assert!(output.stderr.is_empty());
}

#[test]
fn version_has_protocol_one() {
    let output = sidecar().arg("--version").output().unwrap();
    let lines = json_lines(&output.stdout);
    assert_eq!(lines.len(), 1);
    assert_eq!(lines[0]["name"], "docxdodyr-audio");
    assert_eq!(lines[0]["version"], "1.0.0");
    assert_eq!(lines[0]["protocol"], 1);
}

#[test]
fn unknown_subcommand_is_usage_error() {
    let output = sidecar().arg("frobnicate").output().unwrap();
    assert_eq!(output.status.code(), Some(2));
    let lines = json_lines(&output.stdout);
    assert_eq!(lines.len(), 1);
    assert_eq!(lines[0]["event"], "error");
    assert_eq!(lines[0]["code"], "E_USAGE");
    assert!(output.stderr.is_empty());
}

#[test]
fn no_arguments_is_usage_error() {
    let output = sidecar().output().unwrap();
    assert_eq!(output.status.code(), Some(2));
    assert_eq!(json_lines(&output.stdout)[0]["code"], "E_USAGE");
}

#[test]
fn unknown_flag_is_usage_error() {
    let output = sidecar().args(["turns", "--bogus"]).output().unwrap();
    assert_eq!(output.status.code(), Some(2));
    // Неизвестные позиционные аргументы без --work: E_USAGE.
    assert_eq!(json_lines(&output.stdout)[0]["code"], "E_USAGE");
}

#[test]
fn turns_with_assets_is_usage_error() {
    let output = sidecar()
        .args(["turns", "--assets", "a", "--work", "w"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2));
}

#[cfg(feature = "test-helpers")]
#[test]
fn cyrillic_path_with_space_reaches_subcommand_unchanged() {
    let path = "Папка с пробелом/Запись №1 «тест».wav";
    let output = sidecar().args(["__echo-path", path]).output().unwrap();
    assert_eq!(output.status.code(), Some(0));
    let lines = json_lines(&output.stdout);
    assert_eq!(lines.len(), 1);
    assert_eq!(lines[0]["path"], path);
}
