//! Подкоманда `turns` (раздел 5.3): `work/result.json` → `work/turns.json`.

use std::collections::BTreeMap;
use std::io::Write;
use std::path::Path;

use serde_json::{json, Value};

use crate::protocol::{error_event, to_line, ErrorCode};

const EM_DASH: char = '\u{2014}';
const EN_DASH: char = '\u{2013}';

#[derive(Debug, PartialEq, Eq)]
struct Word {
    text: String,
    from: Option<i64>,
    to: Option<i64>,
}

#[derive(Debug, PartialEq, Eq)]
struct Turn {
    speaker: Option<u32>,
    from_ms: i64,
    to_ms: i64,
    text: String,
    words: Vec<Word>,
    segment_ids: Vec<usize>,
}

/// Итог разбора: реплики, длительность и сводка по говорящим.
#[derive(Debug, PartialEq)]
pub struct Built {
    turns: Vec<Turn>,
    duration_ms: i64,
}

fn offset_opt(value: &Value, key: &str) -> Option<i64> {
    value
        .get("offsets")
        .and_then(|o| o.get(key))
        .and_then(Value::as_i64)
        .map(|v| v.max(0))
}

fn offset(value: &Value, key: &str) -> i64 {
    offset_opt(value, key).unwrap_or(0)
}

/// Число из строки вида `(speaker 0) `: первая группа цифр.
fn parse_speaker(raw: Option<&Value>) -> Option<u32> {
    let text = raw?.as_str()?;
    let digits: String = text
        .chars()
        .skip_while(|c| !c.is_ascii_digit())
        .take_while(char::is_ascii_digit)
        .collect();
    digits.parse().ok()
}

fn clean(text: &str) -> String {
    text.trim().replace(EM_DASH, &EN_DASH.to_string())
}

fn parse_words(segment: &Value) -> Vec<Word> {
    let Some(items) = segment.get("words").and_then(Value::as_array) else {
        return Vec::new();
    };
    items
        .iter()
        .filter_map(|item| {
            let text = clean(item.get("text")?.as_str()?);
            if text.is_empty() {
                return None;
            }
            Some(Word {
                text,
                from: offset_opt(item, "from"),
                to: offset_opt(item, "to"),
            })
        })
        .collect()
}

/// Строит реплики из разобранного `result.json`. `None` — речи нет.
pub fn build(input: &Value) -> Option<Built> {
    let segments = input.get("transcription")?.as_array()?;
    let mut turns: Vec<Turn> = Vec::new();
    let mut duration_ms = 0;
    for (id, segment) in segments.iter().enumerate() {
        duration_ms = duration_ms.max(offset(segment, "to"));
        let text = clean(segment.get("text").and_then(Value::as_str).unwrap_or(""));
        if text.is_empty() {
            continue;
        }
        let speaker = parse_speaker(segment.get("speaker"));
        let from_ms = offset(segment, "from");
        let to_ms = offset(segment, "to");
        let words = parse_words(segment);
        match turns.last_mut() {
            Some(last) if last.speaker == speaker => {
                last.to_ms = to_ms;
                last.text.push(' ');
                last.text.push_str(&text);
                last.words.extend(words);
                last.segment_ids.push(id);
            }
            _ => turns.push(Turn {
                speaker,
                from_ms,
                to_ms,
                text,
                words,
                segment_ids: vec![id],
            }),
        }
    }
    if turns.is_empty() {
        return None;
    }
    Some(Built { turns, duration_ms })
}

impl Built {
    /// `[{index, spoke_ms, turns}]` по возрастанию индекса; `null` — последним.
    pub fn speakers(&self) -> Value {
        let mut stats: BTreeMap<u32, (i64, u32)> = BTreeMap::new();
        let mut unknown = (0_i64, 0_u32);
        for turn in &self.turns {
            let span = (turn.to_ms - turn.from_ms).max(0);
            let entry = match turn.speaker {
                Some(index) => stats.entry(index).or_insert((0, 0)),
                None => &mut unknown,
            };
            entry.0 += span;
            entry.1 += 1;
        }
        let mut list: Vec<Value> = stats
            .into_iter()
            .map(|(index, (spoke_ms, turns))| {
                json!({"index": index, "spoke_ms": spoke_ms, "turns": turns})
            })
            .collect();
        list.push(json!({"index": null, "spoke_ms": unknown.0, "turns": unknown.1}));
        Value::Array(list)
    }

    pub fn turns_count(&self) -> usize {
        self.turns.len()
    }

    /// Содержимое `turns.json`.
    pub fn to_json(&self) -> Value {
        let turns: Vec<Value> = self
            .turns
            .iter()
            .map(|turn| {
                let words: Vec<Value> = turn
                    .words
                    .iter()
                    .map(|w| json!({"t": w.text, "from": w.from, "to": w.to}))
                    .collect();
                json!({
                    "speaker": turn.speaker,
                    "from_ms": turn.from_ms,
                    "to_ms": turn.to_ms,
                    "text": turn.text,
                    "words": words,
                    "segment_ids": turn.segment_ids,
                })
            })
            .collect();
        json!({
            "version": 1,
            "duration_ms": self.duration_ms,
            "turns": turns,
            "speakers": self.speakers(),
        })
    }

    /// Событие `result`: только сводка, без текста.
    pub fn result_event(&self) -> Value {
        json!({
            "event": "result",
            "version": 1,
            "duration_ms": self.duration_ms,
            "turns_count": self.turns_count(),
            "speakers": self.speakers(),
            "path": "turns.json",
        })
    }
}

fn fail(out: &mut impl Write, code: ErrorCode, message: &str) -> i32 {
    let _ = writeln!(out, "{}", to_line(&error_event(code, message, None)));
    let _ = out.flush();
    code.exit_code()
}

/// Выполняет `turns` в каталоге `work`, печатает события, возвращает код выхода.
pub fn run(work: &Path, out: &mut impl Write) -> i32 {
    let bytes = match std::fs::read(work.join("result.json")) {
        Ok(bytes) => bytes,
        Err(_) => return fail(out, ErrorCode::InputMissing, "result.json is not readable"),
    };
    let Ok(input) = serde_json::from_slice::<Value>(&bytes) else {
        return fail(out, ErrorCode::Internal, "result.json is not valid JSON");
    };
    let Some(built) = build(&input) else {
        return fail(out, ErrorCode::NoSpeech, "no speech found");
    };
    let Ok(body) = serde_json::to_vec(&built.to_json()) else {
        return fail(out, ErrorCode::Internal, "cannot serialize turns");
    };
    let temp = work.join("turns.json.tmp");
    let target = work.join("turns.json");
    if std::fs::write(&temp, body)
        .and_then(|()| std::fs::rename(&temp, &target))
        .is_err()
    {
        let _ = std::fs::remove_file(&temp);
        return fail(out, ErrorCode::OutWrite, "cannot write turns.json");
    }
    let _ = writeln!(out, "{}", to_line(&built.result_event()));
    let _ = out.flush();
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn seg(speaker: Option<&str>, text: &str, from: i64, to: i64) -> Value {
        let mut v = json!({"text": text, "offsets": {"from": from, "to": to}});
        if let Some(s) = speaker {
            v["speaker"] = json!(s);
        }
        v
    }

    fn input(segments: Vec<Value>) -> Value {
        json!({"transcription": segments})
    }

    #[test]
    fn speaker_number_is_parsed_or_null() {
        assert_eq!(parse_speaker(Some(&json!("(speaker 12) "))), Some(12));
        assert_eq!(parse_speaker(Some(&json!(""))), None);
        assert_eq!(parse_speaker(Some(&json!("(speaker ?)"))), None);
        assert_eq!(parse_speaker(None), None);
        assert_eq!(parse_speaker(Some(&json!(3))), None);
    }

    #[test]
    fn word_without_offsets_gets_null_times() {
        let mut segment = seg(Some("(speaker 0)"), "раз два", 100, 900);
        segment["words"] = json!([
            {"text": "раз", "offsets": {"from": 100, "to": 400}},
            {"text": "два"},
            {"text": "три", "offsets": {"from": 500}},
        ]);
        let built = build(&input(vec![segment])).unwrap();
        let words = built.to_json()["turns"][0]["words"].clone();
        assert_eq!(words[0], json!({"t": "раз", "from": 100, "to": 400}));
        assert_eq!(words[1], json!({"t": "два", "from": null, "to": null}));
        assert_eq!(words[2], json!({"t": "три", "from": 500, "to": null}));
    }

    #[test]
    fn empty_text_skipped_and_dash_replaced() {
        let built = build(&input(vec![
            seg(Some("(speaker 0)"), "  ", 0, 10),
            seg(Some("(speaker 0)"), "а \u{2014} б", 10, 20),
        ]))
        .unwrap();
        assert_eq!(built.turns.len(), 1);
        assert_eq!(built.turns[0].text, "а \u{2013} б");
        assert_eq!(built.turns[0].segment_ids, vec![1]);
    }

    #[test]
    fn same_speaker_merges_different_does_not() {
        let built = build(&input(vec![
            seg(Some("(speaker 0)"), "раз", 0, 10),
            seg(Some("(speaker 1)"), "два", 10, 20),
            seg(Some("(speaker 1)"), "три", 20, 30),
            seg(Some("(speaker 0)"), "четыре", 30, 40),
        ]))
        .unwrap();
        assert_eq!(built.turns.len(), 3);
        assert_eq!(built.turns[1].text, "два три");
        assert_eq!((built.turns[1].from_ms, built.turns[1].to_ms), (10, 30));
    }

    #[test]
    fn empty_input_is_none() {
        assert!(build(&input(vec![])).is_none());
        assert!(build(&json!({})).is_none());
        assert!(build(&input(vec![seg(None, " ", 0, 5)])).is_none());
    }

    #[test]
    fn unknown_speaker_is_last_in_summary() {
        let built = build(&input(vec![
            seg(None, "а", 0, 10),
            seg(Some("(speaker 2)"), "б", 10, 30),
            seg(Some("(speaker 0)"), "в", 30, 35),
        ]))
        .unwrap();
        let speakers = built.speakers();
        let indexes: Vec<&Value> = speakers
            .as_array()
            .unwrap()
            .iter()
            .map(|s| &s["index"])
            .collect();
        assert_eq!(indexes, vec![&json!(0), &json!(2), &json!(null)]);
        assert_eq!(speakers[2]["spoke_ms"], 10);
    }
}
