//! Подкоманда `bleep` (раздел 5.4): замена интервалов сигналом «бип» в исходной частоте и числе
//! каналов. Обработка потоковая: память не зависит от длины записи.
//!
//! Декодер `native` — та же дорожка и те же параметры symphonia, что в `prepare`, без
//! ресемплинга; `ffmpeg` — PCM из pipe с заголовком WAV, где размер `data` не заполнен.

use std::f64::consts::PI;
use std::ffi::OsString;
use std::fs::File;
use std::io::{BufWriter, ErrorKind, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc::{sync_channel, Receiver, RecvTimeoutError};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use symphonia::core::audio::SampleBuffer;
use symphonia::core::errors::Error as SymphoniaError;

use crate::cancel::CancelWatch;
use crate::prepare::{
    check_cancel, emit, ffmpeg_path, hound_failure, io_failure, open_audio, run_log, Decoder,
    Failure, NativeError, OpenedAudio, Progress,
};
use crate::proc::Running;
use crate::protocol::{error_event, ErrorCode};

/// Частота бипа, Гц.
const BEEP_HZ: f64 = 1000.0;
/// Уровень бипа: RMS −12 dBFS (амплитуда синуса — на √2 больше).
const BEEP_RMS_DBFS: f64 = -12.0;
/// Рампа на краях бипа, мс.
const RAMP_MS: f64 = 5.0;
/// Предел размера данных WAV (поля размера — 32 бита).
const MAX_WAV_DATA_BYTES: u64 = u32::MAX as u64 - 36;
const PIPE_CHUNK: usize = 64 * 1024;

#[derive(Debug, PartialEq, Eq)]
struct Options {
    input: PathBuf,
    intervals: PathBuf,
    out: PathBuf,
    decoder: Decoder,
}

fn parse_options(rest: &[OsString]) -> Result<Options, &'static str> {
    let mut input = None;
    let mut intervals = None;
    let mut out = None;
    let mut decoder = None;
    let mut iter = rest.iter();
    while let Some(arg) = iter.next() {
        match arg.to_str() {
            Some("--input") => input = Some(PathBuf::from(iter.next().ok_or("missing value")?)),
            Some("--intervals") => {
                intervals = Some(PathBuf::from(iter.next().ok_or("missing value")?))
            }
            Some("--out") => out = Some(PathBuf::from(iter.next().ok_or("missing value")?)),
            Some("--force-decoder") => {
                decoder = Some(match iter.next().ok_or("missing value")?.to_str() {
                    Some("native") => Decoder::Native,
                    Some("ffmpeg") => Decoder::Ffmpeg,
                    _ => return Err("invalid decoder"),
                });
            }
            _ => return Err("unexpected argument"),
        }
    }
    Ok(Options {
        input: input.ok_or("missing --input")?,
        intervals: intervals.ok_or("missing --intervals")?,
        out: out.ok_or("missing --out")?,
        decoder: decoder.ok_or("missing --force-decoder")?,
    })
}

/// Интервал в миллисекундах: `[from, to)`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Interval {
    pub from_ms: u64,
    pub to_ms: u64,
}

/// Разбирает `intervals.json`: отсортированный массив без пересечений, `from < to`.
pub fn parse_intervals(text: &str) -> Result<Vec<Interval>, &'static str> {
    let value: Value = serde_json::from_str(text).map_err(|_| "invalid intervals file")?;
    let items = value.as_array().ok_or("intervals must be an array")?;
    let mut result: Vec<Interval> = Vec::with_capacity(items.len());
    for item in items {
        let field = |name: &str| item.get(name).and_then(Value::as_u64);
        let (Some(from_ms), Some(to_ms)) = (field("from_ms"), field("to_ms")) else {
            return Err("invalid interval");
        };
        if from_ms >= to_ms {
            return Err("empty or reversed interval");
        }
        if result.last().is_some_and(|prev| from_ms < prev.to_ms) {
            return Err("intervals must be sorted and must not overlap");
        }
        result.push(Interval { from_ms, to_ms });
    }
    Ok(result)
}

/// Позиция в сэмплах: `round(ms * rate / 1000)`.
fn frame_position(ms: u64, rate: u32) -> u64 {
    (ms as f64 * rate as f64 / 1000.0).round() as u64
}

/// Накладывает бип на потоковые данные (чередующиеся каналы).
struct Bleeper {
    writer: hound::WavWriter<BufWriter<File>>,
    channels: usize,
    rate: u32,
    /// Интервалы в кадрах, пустые отброшены.
    spans: Vec<(u64, u64)>,
    next: usize,
    frame: u64,
    amplitude: f64,
    ramp_frames: f64,
}

impl Bleeper {
    fn new(
        out: &Path,
        rate: u32,
        channels: usize,
        intervals: &[Interval],
    ) -> Result<Self, Failure> {
        let writer = hound::WavWriter::create(
            out,
            hound::WavSpec {
                channels: channels as u16,
                sample_rate: rate,
                bits_per_sample: 16,
                sample_format: hound::SampleFormat::Int,
            },
        )
        .map_err(hound_failure)?;
        let spans = intervals
            .iter()
            .map(|i| {
                (
                    frame_position(i.from_ms, rate),
                    frame_position(i.to_ms, rate),
                )
            })
            .filter(|(a, b)| a < b)
            .collect();
        Ok(Bleeper {
            writer,
            channels,
            rate,
            spans,
            next: 0,
            frame: 0,
            amplitude: 32768.0 * 10f64.powf(BEEP_RMS_DBFS / 20.0) * std::f64::consts::SQRT_2,
            ramp_frames: RAMP_MS * rate as f64 / 1000.0,
        })
    }

    /// Значение бипа в кадре `offset` интервала длиной `length` кадров.
    fn beep(&self, offset: u64, length: u64) -> i16 {
        let ramp = self.ramp_frames.min(length as f64 / 2.0).max(1.0);
        let up = offset as f64 / ramp;
        let down = (length - 1 - offset) as f64 / ramp;
        let gain = up.min(down).min(1.0);
        let phase = 2.0 * PI * BEEP_HZ * offset as f64 / self.rate as f64;
        (phase.sin() * gain * self.amplitude)
            .round()
            .clamp(-32768.0, 32767.0) as i16
    }

    fn push(&mut self, samples: &[i16]) -> Result<(), Failure> {
        for frame in samples.chunks_exact(self.channels) {
            while self.next < self.spans.len() && self.frame >= self.spans[self.next].1 {
                self.next += 1;
            }
            let bytes = (self.frame + 1) * self.channels as u64 * 2;
            if bytes > MAX_WAV_DATA_BYTES {
                return Err(Failure::new(ErrorCode::TooLong, "output exceeds 4 GiB"));
            }
            match self.spans.get(self.next) {
                Some(&(a, b)) if self.frame >= a => {
                    let value = self.beep(self.frame - a, b - a);
                    for _ in 0..self.channels {
                        self.writer.write_sample(value).map_err(hound_failure)?;
                    }
                }
                _ => {
                    for &sample in frame {
                        self.writer.write_sample(sample).map_err(hound_failure)?;
                    }
                }
            }
            self.frame += 1;
        }
        Ok(())
    }

    fn finish(self) -> Result<(), Failure> {
        self.writer.finalize().map_err(hound_failure)
    }
}

pub fn run(rest: &[OsString], work: &Path, assets: &Path, out: &mut impl Write) -> i32 {
    run_with(rest, work, assets, out, &CancelWatch::from_stdin())
}

pub fn run_with(
    rest: &[OsString],
    work: &Path,
    assets: &Path,
    out: &mut impl Write,
    cancel: &CancelWatch,
) -> i32 {
    let started = Instant::now();
    let options = match parse_options(rest) {
        Ok(options) => options,
        Err(message) => return fail_usage(out, message),
    };
    let intervals = match std::fs::read_to_string(&options.intervals) {
        Ok(text) => match parse_intervals(&text) {
            Ok(intervals) => intervals,
            Err(message) => return fail_usage(out, message),
        },
        Err(_) => return fail_usage(out, "cannot read intervals file"),
    };
    if !options.input.is_file() {
        return fail(
            out,
            Failure::new(ErrorCode::InputMissing, "input is not available"),
        );
    }
    let mut progress = Progress {
        out,
        stage: "bleep",
        last: None,
    };
    progress.report(Some(0));
    let result = match options.decoder {
        Decoder::Native => bleep_native(&options, &intervals, &mut progress, cancel),
        Decoder::Ffmpeg => bleep_ffmpeg(&options, &intervals, work, assets, cancel),
    };
    let out = progress.out;
    match result {
        Ok(()) => {
            emit(
                out,
                &json!({
                    "event": "done",
                    "elapsed_ms": started.elapsed().as_millis() as u64,
                    "intervals": intervals.len(),
                }),
            );
            0
        }
        Err(failure) => {
            let _ = std::fs::remove_file(&options.out);
            fail(out, failure)
        }
    }
}

fn fail_usage(out: &mut impl Write, message: &'static str) -> i32 {
    emit(out, &error_event(ErrorCode::Usage, message, None));
    ErrorCode::Usage.exit_code()
}

fn fail(out: &mut impl Write, failure: Failure) -> i32 {
    emit(
        out,
        &error_event(failure.code, failure.message, failure.reason),
    );
    failure.code.exit_code()
}

fn native_failure(error: NativeError) -> Failure {
    match error {
        NativeError::Fatal(failure) => failure,
        NativeError::Fallback(_) => {
            Failure::new(ErrorCode::Decode, "native decoder cannot decode input")
        }
    }
}

fn bleep_native(
    options: &Options,
    intervals: &[Interval],
    progress: &mut Progress<'_, impl Write>,
    cancel: &CancelWatch,
) -> Result<(), Failure> {
    let OpenedAudio {
        mut format,
        track,
        mut decoder,
    } = open_audio(&options.input).map_err(native_failure)?;
    let total_frames = track.codec_params.n_frames.filter(|&n| n > 0);

    let mut bleeper: Option<Bleeper> = None;
    let mut buffer: Option<SampleBuffer<i16>> = None;
    let mut done_frames: u64 = 0;
    loop {
        check_cancel(cancel)?;
        let packet = match format.next_packet() {
            Ok(packet) => packet,
            Err(SymphoniaError::ResetRequired) | Err(SymphoniaError::IoError(_)) => break,
            Err(_) if bleeper.is_none() => {
                return Err(native_failure(NativeError::Fallback("cannot read packets")));
            }
            Err(_) => break,
        };
        if packet.track_id() != track.id {
            continue;
        }
        let audio = match decoder.decode(&packet) {
            Ok(audio) => audio,
            Err(SymphoniaError::DecodeError(_)) | Err(SymphoniaError::IoError(_)) => continue,
            Err(_) if bleeper.is_none() => {
                return Err(native_failure(NativeError::Fallback("decoder failed")));
            }
            Err(_) => break,
        };
        let spec = *audio.spec();
        let channels = spec.channels.count();
        if channels == 0 || audio.frames() == 0 {
            continue;
        }
        let bleeper = match bleeper.as_mut() {
            Some(existing) => {
                if existing.channels != channels || existing.rate != spec.rate {
                    return Err(Failure::new(ErrorCode::Decode, "audio format changed"));
                }
                existing
            }
            None => bleeper.insert(Bleeper::new(&options.out, spec.rate, channels, intervals)?),
        };
        if buffer
            .as_ref()
            .is_none_or(|b| b.capacity() < audio.capacity() * channels)
        {
            buffer = Some(SampleBuffer::<i16>::new(audio.capacity() as u64, spec));
        }
        let samples = buffer.as_mut().expect("buffer is set");
        samples.copy_interleaved_ref(audio);
        bleeper.push(samples.samples())?;
        done_frames = bleeper.frame;
        progress.report(total_frames.map(|n| ((done_frames * 100) / n).min(100) as u32));
    }
    let Some(bleeper) = bleeper else {
        return Err(native_failure(NativeError::Fallback("no samples decoded")));
    };
    if done_frames == 0 {
        return Err(native_failure(NativeError::Fallback("no samples decoded")));
    }
    bleeper.finish()
}

// ---------------------------------------------------------------------------
// Путь ffmpeg: PCM из pipe.
// ---------------------------------------------------------------------------

/// Читает stdout ffmpeg в отдельном потоке и отдаёт данные через канал, чтобы ожидание данных
/// можно было прервать отменой. При отмене `read` возвращает ошибку; вызывающий сверяется
/// с каналом отмены и подменяет ею любую другую ошибку.
struct PipeReader<'a> {
    chunks: Receiver<std::io::Result<Vec<u8>>>,
    current: Vec<u8>,
    pos: usize,
    cancel: &'a CancelWatch,
}

impl<'a> PipeReader<'a> {
    fn new(mut source: impl Read + Send + 'static, cancel: &'a CancelWatch) -> Self {
        let (sender, chunks) = sync_channel(8);
        std::thread::spawn(move || {
            let mut buf = vec![0u8; PIPE_CHUNK];
            loop {
                let message = match source.read(&mut buf) {
                    Ok(0) => return,
                    Ok(n) => Ok(buf[..n].to_vec()),
                    Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                    Err(e) => Err(e),
                };
                let failed = message.is_err();
                if sender.send(message).is_err() || failed {
                    return;
                }
            }
        });
        PipeReader {
            chunks,
            current: Vec::new(),
            pos: 0,
            cancel,
        }
    }
}

impl Read for PipeReader<'_> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        if buf.is_empty() {
            return Ok(0);
        }
        while self.pos >= self.current.len() {
            if check_cancel(self.cancel).is_err() {
                return Err(std::io::Error::other("cancelled"));
            }
            match self.chunks.recv_timeout(Duration::from_millis(20)) {
                Ok(Ok(chunk)) => {
                    self.current = chunk;
                    self.pos = 0;
                }
                Ok(Err(e)) => return Err(e),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return Ok(0),
            }
        }
        let n = buf.len().min(self.current.len() - self.pos);
        buf[..n].copy_from_slice(&self.current[self.pos..self.pos + n]);
        self.pos += n;
        Ok(n)
    }
}

struct PcmFormat {
    channels: usize,
    rate: u32,
}

fn read_exact_or_eof(reader: &mut impl Read, buf: &mut [u8]) -> std::io::Result<bool> {
    match reader.read_exact(buf) {
        Ok(()) => Ok(true),
        Err(e) if e.kind() == ErrorKind::UnexpectedEof => Ok(false),
        Err(e) => Err(e),
    }
}

/// Читает заголовок WAV из потока до начала `data`. Размер `data` игнорируется.
/// `Ok(None)` — поток закончился до заголовка.
fn read_wav_header(reader: &mut impl Read) -> Result<Option<PcmFormat>, &'static str> {
    let mut riff = [0u8; 12];
    if !read_exact_or_eof(reader, &mut riff).map_err(|_| "cannot read ffmpeg output")? {
        return Ok(None);
    }
    if &riff[..4] != b"RIFF" || &riff[8..] != b"WAVE" {
        return Err("unexpected ffmpeg output");
    }
    let mut format = None;
    loop {
        let mut head = [0u8; 8];
        if !read_exact_or_eof(reader, &mut head).map_err(|_| "cannot read ffmpeg output")? {
            return Ok(None);
        }
        let size = u32::from_le_bytes([head[4], head[5], head[6], head[7]]) as u64;
        match &head[..4] {
            b"data" => {
                let Some(format) = format else {
                    return Err("unexpected ffmpeg output");
                };
                return Ok(Some(format));
            }
            b"fmt " => {
                if !(16..=4096).contains(&size) {
                    return Err("unexpected ffmpeg output");
                }
                let mut body = vec![0u8; size as usize + (size as usize & 1)];
                reader
                    .read_exact(&mut body)
                    .map_err(|_| "cannot read ffmpeg output")?;
                let tag = u16::from_le_bytes([body[0], body[1]]);
                let channels = u16::from_le_bytes([body[2], body[3]]) as usize;
                let rate = u32::from_le_bytes([body[4], body[5], body[6], body[7]]);
                let bits = u16::from_le_bytes([body[14], body[15]]);
                // 1 — PCM, 0xFFFE — WAVE_FORMAT_EXTENSIBLE (подформат PCM у pcm_s16le).
                if !(tag == 1 || tag == 0xFFFE) || bits != 16 || channels == 0 || rate == 0 {
                    return Err("unexpected ffmpeg output");
                }
                format = Some(PcmFormat { channels, rate });
            }
            _ => {
                // Прочие чанки (LIST и т. п.) пропускаем; разумный предел на размер.
                if size > 1 << 20 {
                    return Err("unexpected ffmpeg output");
                }
                let mut skip = vec![0u8; size as usize + (size as usize & 1)];
                reader
                    .read_exact(&mut skip)
                    .map_err(|_| "cannot read ffmpeg output")?;
            }
        }
    }
}

fn log_since(work: &Path, start: u64) -> String {
    let bytes = std::fs::read(work.join("run.log")).unwrap_or_default();
    String::from_utf8_lossy(&bytes[(start as usize).min(bytes.len())..]).to_lowercase()
}

/// Ждёт завершения ffmpeg, не пропуская отмену.
fn wait_exit(running: &mut Running, cancel: &CancelWatch) -> Result<crate::proc::Exit, Failure> {
    loop {
        check_cancel(cancel)?;
        match running.poll() {
            Ok(Some(exit)) => return Ok(exit),
            Ok(None) => std::thread::sleep(Duration::from_millis(5)),
            Err(_) => return Err(Failure::new(ErrorCode::Decode, "cannot decode input")),
        }
    }
}

fn bleep_ffmpeg(
    options: &Options,
    intervals: &[Interval],
    work: &Path,
    assets: &Path,
    cancel: &CancelWatch,
) -> Result<(), Failure> {
    let mut running = None;
    let result = bleep_ffmpeg_run(options, intervals, work, assets, cancel, &mut running);
    // Отмена важнее любой ошибки чтения, вызванной убитым дочерним процессом.
    match (result, check_cancel(cancel)) {
        (Ok(()), _) => Ok(()),
        (Err(_), Err(cancelled)) => {
            if let Some(mut running) = running.take() {
                Running::kill_tree(&mut running);
            }
            Err(cancelled)
        }
        (Err(failure), Ok(())) => Err(failure),
    }
}

fn bleep_ffmpeg_run(
    options: &Options,
    intervals: &[Interval],
    work: &Path,
    assets: &Path,
    cancel: &CancelWatch,
    slot: &mut Option<Running>,
) -> Result<(), Failure> {
    let ffmpeg = ffmpeg_path(assets);
    if !ffmpeg.is_file() {
        return Err(Failure::new(ErrorCode::Decode, "cannot decode input")
            .with_reason("ffmpeg-unavailable"));
    }
    std::fs::create_dir_all(work).map_err(|e| io_failure(&e, "cannot create work directory"))?;
    let log = run_log(work).map_err(|e| io_failure(&e, "cannot open run.log"))?;
    let log_start = log.metadata().map(|m| m.len()).unwrap_or(0);
    let mut command = Command::new(&ffmpeg);
    command
        .args(["-nostdin", "-hide_banner", "-v", "error", "-i"])
        .arg(&options.input)
        .args([
            "-map",
            "0:a:0",
            "-vn",
            "-c:a",
            "pcm_s16le",
            "-f",
            "wav",
            "pipe:1",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(log));
    let mut running = Running::spawn(&mut command).map_err(|_| {
        Failure::new(ErrorCode::Decode, "cannot decode input").with_reason("ffmpeg-unavailable")
    })?;
    let source = running.take_stdout().expect("stdout is piped");
    let running = slot.insert(running);
    let mut stdout = PipeReader::new(source, cancel);

    let decode_error = || Failure::new(ErrorCode::Decode, "cannot decode input");
    let format = match read_wav_header(&mut stdout) {
        Ok(Some(format)) => format,
        Ok(None) => {
            // Поток закончился до данных: ffmpeg упал (нет звука или не декодирует).
            wait_exit(running, cancel)?;
            return Err(
                if log_since(work, log_start).contains("matches no streams") {
                    Failure::new(ErrorCode::NoAudio, "no audio track")
                } else {
                    decode_error()
                },
            );
        }
        Err(message) => return Err(Failure::new(ErrorCode::Decode, message)),
    };

    let mut bleeper = Bleeper::new(&options.out, format.rate, format.channels, intervals)?;
    let frame_bytes = format.channels * 2;
    let mut raw = vec![0u8; PIPE_CHUNK - PIPE_CHUNK % frame_bytes + frame_bytes];
    let mut carry = 0usize;
    let mut samples: Vec<i16> = Vec::new();
    loop {
        let read = match stdout.read(&mut raw[carry..]) {
            Ok(0) => break,
            Ok(n) => n,
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(_) => return Err(decode_error()),
        };
        let available = carry + read;
        let whole = available - available % frame_bytes;
        samples.clear();
        samples.extend(
            raw[..whole]
                .as_chunks::<2>()
                .0
                .iter()
                .map(|&b| i16::from_le_bytes(b)),
        );
        bleeper.push(&samples)?;
        raw.copy_within(whole..available, 0);
        carry = available - whole;
    }
    let exit = wait_exit(running, cancel)?;
    if exit.code != Some(0) || bleeper.frame == 0 {
        return Err(decode_error());
    }
    bleeper.finish()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_valid_intervals() {
        let parsed = parse_intervals(r#"[{"from_ms":0,"to_ms":10},{"from_ms":10,"to_ms":20}]"#);
        assert_eq!(
            parsed,
            Ok(vec![
                Interval {
                    from_ms: 0,
                    to_ms: 10
                },
                Interval {
                    from_ms: 10,
                    to_ms: 20
                }
            ])
        );
        assert_eq!(parse_intervals("[]"), Ok(vec![]));
    }

    #[test]
    fn rejects_invalid_intervals() {
        for text in [
            r#"[{"from_ms":5,"to_ms":5}]"#,
            r#"[{"from_ms":9,"to_ms":5}]"#,
            r#"[{"from_ms":0,"to_ms":10},{"from_ms":5,"to_ms":20}]"#,
            r#"[{"from_ms":20,"to_ms":30},{"from_ms":0,"to_ms":10}]"#,
            r#"[{"from_ms":-1,"to_ms":5}]"#,
            r#"{}"#,
            "",
        ] {
            assert!(parse_intervals(text).is_err(), "{text}");
        }
    }

    #[test]
    fn rounds_positions_to_samples() {
        assert_eq!(frame_position(1000, 44_100), 44_100);
        assert_eq!(frame_position(1, 44_100), 44); // 44,1 -> 44
        assert_eq!(frame_position(3, 22_050), 66); // 66,15 -> 66
        assert_eq!(frame_position(0, 8000), 0);
    }

    #[test]
    fn parses_options() {
        let args: Vec<OsString> = [
            "--input",
            "a b.wav",
            "--intervals",
            "i.json",
            "--out",
            "o.wav",
            "--force-decoder",
            "native",
        ]
        .iter()
        .map(OsString::from)
        .collect();
        let parsed = parse_options(&args).unwrap();
        assert_eq!(parsed.decoder, Decoder::Native);
        assert!(parse_options(&args[..6]).is_err());
    }

    #[test]
    fn reads_wav_header_with_unset_data_size() {
        let mut bytes = Vec::new();
        bytes.extend_from_slice(b"RIFF\xff\xff\xff\xffWAVE");
        bytes.extend_from_slice(b"LIST\x04\x00\x00\x00abcd");
        bytes.extend_from_slice(b"fmt \x10\x00\x00\x00");
        bytes.extend_from_slice(&[1, 0, 2, 0]);
        bytes.extend_from_slice(&44_100u32.to_le_bytes());
        bytes.extend_from_slice(&176_400u32.to_le_bytes());
        bytes.extend_from_slice(&[4, 0, 16, 0]);
        bytes.extend_from_slice(b"data\xff\xff\xff\xff");
        bytes.extend_from_slice(&[1, 2, 3, 4]);
        let mut reader = &bytes[..];
        let format = read_wav_header(&mut reader).unwrap().unwrap();
        assert_eq!((format.channels, format.rate), (2, 44_100));
        assert_eq!(reader, &[1, 2, 3, 4]);
        assert!(read_wav_header(&mut &b""[..]).unwrap().is_none());
        assert!(read_wav_header(&mut &b"RIFXxxxxWAVE"[..]).is_err());
    }
}
