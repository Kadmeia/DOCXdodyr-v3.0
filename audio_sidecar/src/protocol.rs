//! События JSON (раздел 5.0) и коды завершения (раздел 5.5).

use serde_json::{json, Value};

/// Версия протокола; Python сверяет её с ожидаемой.
pub const PROTOCOL: u32 = 1;
pub const NAME: &str = "docxdodyr-audio";

/// Код ошибки контракта: строка в событии `error` и код выхода процесса.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ErrorCode {
    Usage,
    InputMissing,
    Decode,
    NoAudio,
    NoSpeech,
    AsrFailed,
    Cancelled,
    Assets,
    Isolation,
    NoSpace,
    OutWrite,
    TooLong,
    Internal,
}

impl ErrorCode {
    pub fn as_str(self) -> &'static str {
        match self {
            ErrorCode::Usage => "E_USAGE",
            ErrorCode::InputMissing => "E_INPUT_MISSING",
            ErrorCode::Decode => "E_DECODE",
            ErrorCode::NoAudio => "E_NO_AUDIO",
            ErrorCode::NoSpeech => "E_NO_SPEECH",
            ErrorCode::AsrFailed => "E_ASR_FAILED",
            ErrorCode::Cancelled => "E_CANCELLED",
            ErrorCode::Assets => "E_ASSETS",
            ErrorCode::Isolation => "E_ISOLATION",
            ErrorCode::NoSpace => "E_NO_SPACE",
            ErrorCode::OutWrite => "E_OUT_WRITE",
            ErrorCode::TooLong => "E_TOO_LONG",
            ErrorCode::Internal => "E_INTERNAL",
        }
    }

    pub fn exit_code(self) -> i32 {
        match self {
            ErrorCode::Usage => 2,
            ErrorCode::InputMissing => 3,
            ErrorCode::Decode => 4,
            ErrorCode::NoAudio => 5,
            ErrorCode::NoSpeech => 6,
            ErrorCode::AsrFailed => 7,
            ErrorCode::Cancelled => 8,
            ErrorCode::Assets | ErrorCode::Isolation => 9,
            ErrorCode::NoSpace | ErrorCode::OutWrite | ErrorCode::TooLong => 10,
            ErrorCode::Internal => 70,
        }
    }
}

/// Ответ на `--version`: порядок полей фиксирован (раздел 5).
pub fn version_line() -> String {
    format!(
        "{{\"name\":\"{NAME}\",\"version\":\"{}\",\"protocol\":{PROTOCOL}}}",
        env!("CARGO_PKG_VERSION")
    )
}

/// Событие `error`. Сообщение — по-английски, без путей и речи.
pub fn error_event(code: ErrorCode, message: &str, reason: Option<&str>) -> Value {
    json!({
        "event": "error",
        "code": code.as_str(),
        "message": message,
        "log_tail": "",
        "reason": reason,
    })
}

/// Событие `error` с хвостом журнала crispasr (только строки по D10).
pub fn error_event_with_tail(
    code: ErrorCode,
    message: &str,
    reason: Option<&str>,
    log_tail: &str,
) -> Value {
    json!({
        "event": "error",
        "code": code.as_str(),
        "message": message,
        "log_tail": log_tail,
        "reason": reason,
    })
}

/// Строка события для stdout: одна JSON-строка без перевода строки.
pub fn to_line(value: &Value) -> String {
    value.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exit_codes_follow_contract() {
        assert_eq!(ErrorCode::Usage.exit_code(), 2);
        assert_eq!(ErrorCode::Cancelled.exit_code(), 8);
        assert_eq!(ErrorCode::Isolation.exit_code(), 9);
        assert_eq!(ErrorCode::TooLong.exit_code(), 10);
        assert_eq!(ErrorCode::Internal.exit_code(), 70);
    }

    #[test]
    fn version_line_is_exact() {
        assert_eq!(
            version_line(),
            r#"{"name":"docxdodyr-audio","version":"1.0.0","protocol":1}"#
        );
    }

    #[test]
    fn error_event_has_all_fields() {
        let v = error_event(ErrorCode::NoSpeech, "no speech", None);
        assert_eq!(v["event"], "error");
        assert_eq!(v["code"], "E_NO_SPEECH");
        assert!(v["reason"].is_null());
        assert_eq!(v["log_tail"], "");
    }
}
