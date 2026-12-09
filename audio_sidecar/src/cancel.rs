//! Канал отмены через stdin (раздел 5): строка `cancel` — отмена, EOF — родитель умер.
//! Остальные строки игнорируются. Чтение идёт в отдельном потоке; основной цикл опрашивает
//! состояние, поэтому отмена не зависит от того, что делает дочерний процесс.

use std::io::{BufRead, BufReader, Read};
use std::sync::atomic::{AtomicU8, Ordering};
use std::sync::Arc;

const IDLE: u8 = 0;
const CANCEL: u8 = 1;
const PARENT_GONE: u8 = 2;

/// Что пришло по каналу отмены.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Signal {
    /// Ничего: работаем дальше.
    Idle,
    /// Получена строка `cancel`.
    Cancel,
    /// stdin закрыт: родительский процесс завершился.
    ParentGone,
}

#[derive(Clone)]
pub struct CancelWatch {
    state: Arc<AtomicU8>,
}

impl CancelWatch {
    /// Слушает настоящий stdin процесса.
    pub fn from_stdin() -> CancelWatch {
        CancelWatch::from_reader(std::io::stdin())
    }

    pub fn from_reader<R: Read + Send + 'static>(reader: R) -> CancelWatch {
        let state = Arc::new(AtomicU8::new(IDLE));
        let shared = Arc::clone(&state);
        std::thread::spawn(move || {
            let mut lines = BufReader::new(reader).split(b'\n');
            loop {
                match lines.next() {
                    Some(Ok(line)) => {
                        if line.trim_ascii() == b"cancel" {
                            shared.store(CANCEL, Ordering::SeqCst);
                            return;
                        }
                    }
                    // EOF или ошибка чтения: канал закрыт.
                    _ => {
                        let _ = shared.compare_exchange(
                            IDLE,
                            PARENT_GONE,
                            Ordering::SeqCst,
                            Ordering::SeqCst,
                        );
                        return;
                    }
                }
            }
        });
        CancelWatch { state }
    }

    /// Никогда не срабатывает (для вызовов без канала отмены).
    pub fn never() -> CancelWatch {
        CancelWatch {
            state: Arc::new(AtomicU8::new(IDLE)),
        }
    }

    pub fn signal(&self) -> Signal {
        match self.state.load(Ordering::SeqCst) {
            CANCEL => Signal::Cancel,
            PARENT_GONE => Signal::ParentGone,
            _ => Signal::Idle,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    use std::time::{Duration, Instant};

    fn wait_for(watch: &CancelWatch, expected: Signal) {
        let started = Instant::now();
        while watch.signal() != expected {
            assert!(started.elapsed() < Duration::from_secs(2), "нет сигнала");
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn cancel_line_is_detected() {
        wait_for(
            &CancelWatch::from_reader(Cursor::new(b"cancel\n".to_vec())),
            Signal::Cancel,
        );
        wait_for(
            &CancelWatch::from_reader(Cursor::new(b"x\r\ncancel\r\n".to_vec())),
            Signal::Cancel,
        );
    }

    #[test]
    fn eof_means_parent_gone() {
        wait_for(
            &CancelWatch::from_reader(Cursor::new(Vec::new())),
            Signal::ParentGone,
        );
        // строка без перевода строки в конце — тоже EOF после неё
        wait_for(
            &CancelWatch::from_reader(Cursor::new(b"hello".to_vec())),
            Signal::ParentGone,
        );
    }

    #[test]
    fn other_lines_are_ignored_until_eof() {
        let watch = CancelWatch::from_reader(Cursor::new(b"hello\n\nnot-cancel\n".to_vec()));
        wait_for(&watch, Signal::ParentGone);
    }

    #[test]
    fn never_stays_idle() {
        assert_eq!(CancelWatch::never().signal(), Signal::Idle);
    }
}
