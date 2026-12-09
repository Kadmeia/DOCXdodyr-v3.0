//! Подкоманда `turns` (раздел 5.3): golden-сравнение на общих фикстурах.

use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::Value;

fn fixtures() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/audio")
}

fn work_with(fixture: &str, tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("docxdodyr-turns-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::copy(fixtures().join(fixture), dir.join("result.json")).unwrap();
    dir
}

fn run_turns(work: &Path) -> (i32, Vec<Value>, Vec<u8>) {
    let output = Command::new(env!("CARGO_BIN_EXE_docxdodyr-audio"))
        .arg("turns")
        .arg("--work")
        .arg(work)
        .output()
        .unwrap();
    let text = String::from_utf8(output.stdout).unwrap();
    assert!(text.is_empty() || text.ends_with('\n'));
    let events = text
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    (output.status.code().unwrap(), events, output.stderr)
}

fn read_json(path: &Path) -> Value {
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

#[test]
fn basic_matches_golden() {
    let work = work_with("crispasr_basic.json", "golden");
    let (code, events, stderr) = run_turns(&work);
    assert_eq!(code, 0);
    assert!(stderr.is_empty());
    let golden = read_json(&fixtures().join("crispasr_basic.turns.json"));
    assert_eq!(read_json(&work.join("turns.json")), golden);
    assert_eq!(events.len(), 1);
    let _ = std::fs::remove_dir_all(&work);
}

#[test]
fn result_event_has_summary_without_text() {
    let work = work_with("crispasr_basic.json", "event");
    let (_, events, _) = run_turns(&work);
    let golden = read_json(&fixtures().join("crispasr_basic.turns.json"));
    let event = &events[0];
    assert_eq!(event["event"], "result");
    assert_eq!(event["version"], 1);
    assert_eq!(event["duration_ms"], golden["duration_ms"]);
    assert_eq!(event["turns_count"], 4);
    assert_eq!(event["speakers"], golden["speakers"]);
    assert_eq!(event["path"], "turns.json");
    let line = event.to_string();
    assert!(!line.contains("Здравствуйте"));
    assert!(event.get("turns").is_none());
    let _ = std::fs::remove_dir_all(&work);
}

#[test]
fn empty_and_blank_results_are_no_speech() {
    for (fixture, tag) in [
        ("crispasr_empty.json", "empty"),
        ("crispasr_blank.json", "blank"),
    ] {
        let work = work_with(fixture, tag);
        let (code, events, _) = run_turns(&work);
        assert_eq!(code, 6, "{fixture}");
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["event"], "error");
        assert_eq!(events[0]["code"], "E_NO_SPEECH");
        assert!(!work.join("turns.json").exists());
        let _ = std::fs::remove_dir_all(&work);
    }
}

#[test]
fn missing_result_is_input_missing() {
    let dir = std::env::temp_dir().join(format!("docxdodyr-turns-{}-missing", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let (code, events, _) = run_turns(&dir);
    assert_eq!(code, 3);
    assert_eq!(events[0]["code"], "E_INPUT_MISSING");
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn broken_json_is_internal_error() {
    let work = work_with("crispasr_basic.json", "broken");
    std::fs::write(work.join("result.json"), b"{not json").unwrap();
    let (code, events, _) = run_turns(&work);
    assert_eq!(code, 70);
    assert_eq!(events[0]["code"], "E_INTERNAL");
    let _ = std::fs::remove_dir_all(&work);
}

#[test]
fn words_do_not_overlap_and_join_to_text_when_present() {
    let work = work_with("crispasr_basic.json", "words");
    run_turns(&work);
    let turns = read_json(&work.join("turns.json"));
    for turn in turns["turns"].as_array().unwrap() {
        let words = turn["words"].as_array().unwrap();
        let mut last = 0;
        for word in words {
            let from = word["from"].as_i64().unwrap();
            assert!(from >= last);
            last = word["to"].as_i64().unwrap();
        }
    }
    let _ = std::fs::remove_dir_all(&work);
}
