//! Подкоманда `prepare` (раздел 5.1): любой вход → `work/audio16k.wav` (16 кГц, моно, PCM16).
//!
//! Основной путь — symphonia + rubato; запасной — `bin/ffmpeg` (контейнер не открылся,
//! кодек не поддержан или длительность разошлась с контейнером больше чем на 2 %, R13).

use std::ffi::OsString;
use std::fs::{File, OpenOptions};
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use rubato::{
    Resampler, SincFixedIn, SincInterpolationParameters, SincInterpolationType, WindowFunction,
};
use serde_json::{json, Value};
use symphonia::core::audio::SampleBuffer;
use symphonia::core::codecs::{Decoder as SymphoniaDecoder, DecoderOptions, CODEC_TYPE_NULL};
use symphonia::core::errors::Error as SymphoniaError;
use symphonia::core::formats::{FormatOptions, FormatReader, Track};
use symphonia::core::io::MediaSourceStream;
use symphonia::core::meta::MetadataOptions;
use symphonia::core::probe::Hint;

use crate::cancel::{CancelWatch, Signal};
use crate::proc::Running;
use crate::protocol::{error_event, to_line, ErrorCode};

pub const TARGET_RATE: u32 = 16_000;
/// Допустимое расхождение длительности декодирования и контейнера (доля).
const DURATION_TOLERANCE: f64 = 0.02;
/// Предел размера данных WAV (поля размера — 32 бита).
const MAX_WAV_DATA_BYTES: u64 = u32::MAX as u64 - 36;
const PROGRESS_INTERVAL: Duration = Duration::from_millis(250);
const RESAMPLE_CHUNK: usize = 2048;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Decoder {
    Native,
    Ffmpeg,
}

impl Decoder {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Decoder::Native => "native",
            Decoder::Ffmpeg => "ffmpeg",
        }
    }
}

/// Ошибка с кодом контракта; сообщение без путей и речи.
#[derive(Debug)]
pub struct Failure {
    pub(crate) code: ErrorCode,
    pub(crate) message: &'static str,
    pub(crate) reason: Option<&'static str>,
}

impl Failure {
    pub(crate) fn new(code: ErrorCode, message: &'static str) -> Self {
        Failure {
            code,
            message,
            reason: None,
        }
    }

    pub(crate) fn with_reason(mut self, reason: &'static str) -> Self {
        self.reason = Some(reason);
        self
    }
}

#[derive(Debug, PartialEq, Eq)]
struct Options {
    input: PathBuf,
    force: Option<Decoder>,
}

fn parse_options(rest: &[OsString]) -> Result<Options, &'static str> {
    let mut input = None;
    let mut force = None;
    let mut iter = rest.iter();
    while let Some(arg) = iter.next() {
        match arg.to_str() {
            Some("--input") => {
                let value = iter.next().ok_or("missing value")?;
                input = Some(PathBuf::from(value));
            }
            Some("--force-decoder") => {
                let value = iter.next().ok_or("missing value")?;
                force = Some(match value.to_str() {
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
        force,
    })
}

/// Сведения об исходном звуке для события `prepared`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct SourceInfo {
    channels: u32,
    sample_rate: u32,
}

struct Prepared {
    duration_ms: u64,
    decoder: Decoder,
    source: SourceInfo,
}

/// Помещается ли число выходных сэмплов (моно, PCM16) в WAV до 4 ГиБ.
pub fn fits_wav(frames: u64) -> bool {
    frames.saturating_mul(2) <= MAX_WAV_DATA_BYTES
}

/// Согласуются ли длительности с допуском 2 % (R13). Неизвестная длительность контейнера — да.
pub fn durations_agree(container_ms: Option<f64>, decoded_ms: f64) -> bool {
    match container_ms {
        Some(expected) if expected > 0.0 => {
            (decoded_ms - expected).abs() <= expected * DURATION_TOLERANCE
        }
        _ => true,
    }
}

pub(crate) fn emit(out: &mut impl Write, value: &Value) {
    let _ = writeln!(out, "{}", to_line(value));
    let _ = out.flush();
}

/// Ограничитель событий `progress`: не чаще четырёх раз в секунду.
pub(crate) struct Progress<'a, W: Write> {
    pub(crate) out: &'a mut W,
    pub(crate) stage: &'static str,
    pub(crate) last: Option<Instant>,
}

impl<W: Write> Progress<'_, W> {
    pub(crate) fn report(&mut self, percent: Option<u32>) {
        let now = Instant::now();
        if let Some(last) = self.last {
            if now.duration_since(last) < PROGRESS_INTERVAL {
                return;
            }
        }
        self.last = Some(now);
        emit(
            self.out,
            &json!({"event": "progress", "stage": self.stage, "percent": percent}),
        );
    }
}

/// Отмена (`cancel`) и закрытый stdin (родитель умер) завершают работу с `E_CANCELLED`.
pub(crate) fn check_cancel(cancel: &CancelWatch) -> Result<(), Failure> {
    match cancel.signal() {
        Signal::Idle => Ok(()),
        Signal::Cancel | Signal::ParentGone => Err(Failure::new(ErrorCode::Cancelled, "cancelled")),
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
    let options = match parse_options(rest) {
        Ok(options) => options,
        Err(message) => {
            emit(out, &error_event(ErrorCode::Usage, message, None));
            return ErrorCode::Usage.exit_code();
        }
    };
    match prepare(&options, work, assets, out, cancel) {
        Ok(done) => {
            emit(
                out,
                &json!({
                    "event": "prepared",
                    "duration_ms": done.duration_ms,
                    "decoder": done.decoder.as_str(),
                    "channels": done.source.channels,
                    "sample_rate": done.source.sample_rate,
                }),
            );
            0
        }
        Err(failure) => {
            emit(
                out,
                &error_event(failure.code, failure.message, failure.reason),
            );
            failure.code.exit_code()
        }
    }
}

fn prepare(
    options: &Options,
    work: &Path,
    assets: &Path,
    out: &mut impl Write,
    cancel: &CancelWatch,
) -> Result<Prepared, Failure> {
    if !options.input.is_file() {
        return Err(Failure::new(
            ErrorCode::InputMissing,
            "input is not available",
        ));
    }
    std::fs::create_dir_all(work).map_err(|e| io_failure(&e, "cannot create work directory"))?;
    let target = work.join("audio16k.wav");
    let mut progress = Progress {
        out,
        stage: "prepare",
        last: None,
    };
    progress.report(Some(0));

    match options.force {
        Some(Decoder::Ffmpeg) => {
            return prepare_ffmpeg(options, work, assets, &target, None, cancel)
        }
        Some(Decoder::Native) => {
            return match decode_native(&options.input, &target, &mut progress, cancel) {
                Ok(native) => Ok(native.into_prepared()),
                Err(NativeError::Fatal(failure)) => Err(failure),
                Err(NativeError::Fallback(_)) => Err(Failure::new(
                    ErrorCode::Decode,
                    "native decoder cannot decode input",
                )),
            };
        }
        None => {}
    }

    match decode_native(&options.input, &target, &mut progress, cancel) {
        Ok(native) => {
            if durations_agree(native.container_ms, native.duration_ms as f64) {
                return Ok(native.into_prepared());
            }
            // R13: длительность расходится с контейнером. Результат native остаётся,
            // если запасной путь недоступен или не справился.
            let source = native.source;
            match prepare_ffmpeg(options, work, assets, &target, Some(source), cancel) {
                Ok(done) => Ok(done),
                Err(failure) if failure.code == ErrorCode::Cancelled => Err(failure),
                Err(_) => Ok(native.into_prepared()),
            }
        }
        Err(NativeError::Fatal(failure)) => Err(failure),
        Err(NativeError::Fallback(_)) => {
            prepare_ffmpeg(options, work, assets, &target, None, cancel)
        }
    }
}

pub(crate) fn io_failure(error: &std::io::Error, message: &'static str) -> Failure {
    if error.kind() == std::io::ErrorKind::StorageFull {
        Failure::new(ErrorCode::NoSpace, "no space left on device")
    } else {
        Failure::new(ErrorCode::OutWrite, message)
    }
}

pub(crate) fn hound_failure(error: hound::Error) -> Failure {
    match error {
        hound::Error::IoError(e) => io_failure(&e, "cannot write output"),
        _ => Failure::new(ErrorCode::OutWrite, "cannot write output"),
    }
}

// ---------------------------------------------------------------------------
// Основной путь: symphonia + rubato.
// ---------------------------------------------------------------------------

pub(crate) enum NativeError {
    /// Нужен запасной путь (причина — для отладки).
    Fallback(#[allow(dead_code)] &'static str),
    Fatal(Failure),
}

struct NativeResult {
    duration_ms: u64,
    container_ms: Option<f64>,
    source: SourceInfo,
}

impl NativeResult {
    fn into_prepared(self) -> Prepared {
        Prepared {
            duration_ms: self.duration_ms,
            decoder: Decoder::Native,
            source: self.source,
        }
    }
}

/// Приёмник 16 кГц моно: пропускает задержку ресемплера, ограничивает длину, пишет WAV.
struct Sink {
    writer: hound::WavWriter<BufWriter<File>>,
    skip: usize,
    limit: Option<u64>,
    written: u64,
}

impl Sink {
    fn write(&mut self, samples: &[f32]) -> Result<(), Failure> {
        let mut samples = samples;
        if self.skip > 0 {
            let cut = self.skip.min(samples.len());
            self.skip -= cut;
            samples = &samples[cut..];
        }
        for &sample in samples {
            if self.limit.is_some_and(|limit| self.written >= limit) {
                break;
            }
            if !fits_wav(self.written + 1) {
                return Err(Failure::new(ErrorCode::TooLong, "output exceeds 4 GiB"));
            }
            let value = (sample * 32767.0).round().clamp(-32768.0, 32767.0) as i16;
            self.writer.write_sample(value).map_err(hound_failure)?;
            self.written += 1;
        }
        Ok(())
    }
}

struct Converter {
    resampler: Option<SincFixedIn<f32>>,
    rate: u32,
    pending: Vec<f32>,
    total_in: u64,
    sink: Sink,
}

impl Converter {
    fn new(rate: u32, sink: Sink) -> Result<Self, Failure> {
        let resampler = if rate == TARGET_RATE {
            None
        } else {
            let params = SincInterpolationParameters {
                sinc_len: 128,
                f_cutoff: 0.95,
                interpolation: SincInterpolationType::Linear,
                oversampling_factor: 128,
                window: WindowFunction::BlackmanHarris2,
            };
            let resampler = SincFixedIn::<f32>::new(
                TARGET_RATE as f64 / rate as f64,
                1.0,
                params,
                RESAMPLE_CHUNK,
                1,
            )
            .map_err(|_| Failure::new(ErrorCode::Decode, "unsupported sample rate"))?;
            Some(resampler)
        };
        let mut sink = sink;
        if let Some(r) = &resampler {
            sink.skip = r.output_delay();
        }
        Ok(Converter {
            resampler,
            rate,
            pending: Vec::new(),
            total_in: 0,
            sink,
        })
    }

    fn push(&mut self, mono: &[f32]) -> Result<(), Failure> {
        self.total_in += mono.len() as u64;
        let Some(resampler) = self.resampler.as_mut() else {
            return self.sink.write(mono);
        };
        self.pending.extend_from_slice(mono);
        loop {
            let need = resampler.input_frames_next();
            if self.pending.len() < need {
                return Ok(());
            }
            let output = resampler
                .process(&[&self.pending[..need]], None)
                .map_err(|_| Failure::new(ErrorCode::Decode, "resampling failed"))?;
            self.pending.drain(..need);
            self.sink.write(&output[0])?;
        }
    }

    /// Дописывает хвост и возвращает число записанных кадров.
    fn finish(mut self) -> Result<u64, Failure> {
        let expected =
            (self.total_in as f64 * TARGET_RATE as f64 / self.rate as f64).round() as u64;
        self.sink.limit = Some(expected);
        if let Some(resampler) = self.resampler.as_mut() {
            let mut tail = Some(std::mem::take(&mut self.pending));
            for _ in 0..4 {
                if self.sink.written >= expected {
                    break;
                }
                let output = match tail.take() {
                    Some(rest) if !rest.is_empty() => {
                        resampler.process_partial(Some(&[rest]), None)
                    }
                    _ => resampler.process_partial(None::<&[Vec<f32>]>, None),
                }
                .map_err(|_| Failure::new(ErrorCode::Decode, "resampling failed"))?;
                self.sink.write(&output[0])?;
            }
        }
        let written = self.sink.written;
        self.sink.writer.finalize().map_err(hound_failure)?;
        Ok(written)
    }
}

pub(crate) fn container_duration_ms(track: &Track) -> Option<f64> {
    let params = &track.codec_params;
    let frames = params.n_frames?;
    if let Some(base) = params.time_base {
        let time = base.calc_time(frames);
        return Some((time.seconds as f64 + time.frac) * 1000.0);
    }
    let rate = params.sample_rate?;
    Some(frames as f64 * 1000.0 / rate as f64)
}

fn looks_like_audio(track: &Track) -> bool {
    track.codec_params.sample_rate.is_some() || track.codec_params.channels.is_some()
}

/// Открытый контейнер: формат, выбранная дорожка и её декодер. Общий для `prepare` и `bleep`,
/// чтобы времена совпадали (одна и та же дорожка и одни и те же параметры gapless).
pub(crate) struct OpenedAudio {
    pub(crate) format: Box<dyn FormatReader>,
    pub(crate) track: Track,
    pub(crate) decoder: Box<dyn SymphoniaDecoder>,
}

pub(crate) fn open_audio(input: &Path) -> Result<OpenedAudio, NativeError> {
    let file = File::open(input).map_err(|_| {
        NativeError::Fatal(Failure::new(
            ErrorCode::InputMissing,
            "input is not available",
        ))
    })?;
    let mut hint = Hint::new();
    if let Some(ext) = input.extension().and_then(|e| e.to_str()) {
        hint.with_extension(ext);
    }
    let stream = MediaSourceStream::new(Box::new(file), Default::default());
    let format_options = FormatOptions {
        enable_gapless: true,
        ..Default::default()
    };
    let probed = symphonia::default::get_probe()
        .format(&hint, stream, &format_options, &MetadataOptions::default())
        .map_err(|_| NativeError::Fallback("container not recognised"))?;
    let format = probed.format;

    let track = match format
        .tracks()
        .iter()
        .find(|t| t.codec_params.codec != CODEC_TYPE_NULL)
    {
        Some(track) => track.clone(),
        None => {
            // Дорожки с неизвестным кодеком: звук — запасной путь, иначе звука нет.
            return Err(if format.tracks().iter().any(looks_like_audio) {
                NativeError::Fallback("unsupported audio codec")
            } else {
                NativeError::Fatal(Failure::new(ErrorCode::NoAudio, "no audio track"))
            });
        }
    };
    let decoder = symphonia::default::get_codecs()
        .make(&track.codec_params, &DecoderOptions::default())
        .map_err(|_| NativeError::Fallback("unsupported audio codec"))?;

    Ok(OpenedAudio {
        format,
        track,
        decoder,
    })
}

fn decode_native(
    input: &Path,
    target: &Path,
    progress: &mut Progress<'_, impl Write>,
    cancel: &CancelWatch,
) -> Result<NativeResult, NativeError> {
    let OpenedAudio {
        mut format,
        track,
        mut decoder,
    } = open_audio(input)?;

    let container_ms = container_duration_ms(&track);
    let total_frames = track.codec_params.n_frames;
    let mut container_source = SourceInfo {
        channels: track.codec_params.channels.map_or(0, |c| c.count() as u32),
        sample_rate: track.codec_params.sample_rate.unwrap_or(0),
    };

    let mut converter: Option<Converter> = None;
    let mut buffer: Option<SampleBuffer<f32>> = None;
    let mut decoded_frames: u64 = 0;

    let tmp = target.with_extension("wav.part");
    loop {
        if let Err(cancelled) = check_cancel(cancel) {
            drop(converter.take());
            let _ = std::fs::remove_file(&tmp);
            return Err(NativeError::Fatal(cancelled));
        }
        let packet = match format.next_packet() {
            Ok(packet) => packet,
            Err(SymphoniaError::ResetRequired) => break,
            Err(SymphoniaError::IoError(_)) => break,
            Err(_) if converter.is_none() => {
                return Err(NativeError::Fallback("cannot read packets"));
            }
            Err(_) => break,
        };
        if packet.track_id() != track.id {
            continue;
        }
        let audio = match decoder.decode(&packet) {
            Ok(audio) => audio,
            Err(SymphoniaError::DecodeError(_)) | Err(SymphoniaError::IoError(_)) => continue,
            Err(_) if converter.is_none() => {
                return Err(NativeError::Fallback("decoder failed"));
            }
            Err(_) => break,
        };
        let spec = *audio.spec();
        let channels = spec.channels.count();
        if channels == 0 || audio.frames() == 0 {
            continue;
        }
        if converter.is_none() {
            if container_source.channels == 0 {
                container_source.channels = channels as u32;
            }
            if container_source.sample_rate == 0 {
                container_source.sample_rate = spec.rate;
            }
            let writer = hound::WavWriter::create(
                &tmp,
                hound::WavSpec {
                    channels: 1,
                    sample_rate: TARGET_RATE,
                    bits_per_sample: 16,
                    sample_format: hound::SampleFormat::Int,
                },
            )
            .map_err(|e| NativeError::Fatal(hound_failure(e)))?;
            let sink = Sink {
                writer,
                skip: 0,
                limit: None,
                written: 0,
            };
            converter = Some(Converter::new(spec.rate, sink).map_err(NativeError::Fatal)?);
        }
        if buffer
            .as_ref()
            .is_none_or(|b| b.capacity() < audio.capacity() * channels)
        {
            buffer = Some(SampleBuffer::<f32>::new(audio.capacity() as u64, spec));
        }
        let samples = buffer.as_mut().expect("buffer is set");
        samples.copy_interleaved_ref(audio);
        let mono: Vec<f32> = samples
            .samples()
            .chunks_exact(channels)
            .map(|frame| frame.iter().sum::<f32>() / channels as f32)
            .collect();
        decoded_frames += mono.len() as u64;
        converter
            .as_mut()
            .expect("converter is set")
            .push(&mono)
            .map_err(NativeError::Fatal)?;
        let percent = total_frames
            .filter(|&n| n > 0)
            .map(|n| ((decoded_frames * 100) / n).min(100) as u32);
        progress.report(percent);
    }

    let Some(converter) = converter else {
        return Err(NativeError::Fallback("no samples decoded"));
    };
    let written = converter.finish().map_err(NativeError::Fatal)?;
    if written == 0 {
        let _ = std::fs::remove_file(&tmp);
        return Err(NativeError::Fallback("no samples decoded"));
    }
    std::fs::rename(&tmp, target)
        .map_err(|e| NativeError::Fatal(io_failure(&e, "cannot write output")))?;
    Ok(NativeResult {
        duration_ms: written * 1000 / TARGET_RATE as u64,
        container_ms,
        source: container_source,
    })
}

// ---------------------------------------------------------------------------
// Запасной путь: ffmpeg.
// ---------------------------------------------------------------------------

pub(crate) fn ffmpeg_path(assets: &Path) -> PathBuf {
    let name = if cfg!(windows) {
        "ffmpeg.exe"
    } else {
        "ffmpeg"
    };
    assets.join("bin").join(name)
}

pub(crate) fn run_log(work: &Path) -> std::io::Result<File> {
    OpenOptions::new()
        .create(true)
        .append(true)
        .open(work.join("run.log"))
}

/// Число каналов из раскладки вида `5.1` или `7.1(side)`.
fn layout_channels(part: &str) -> Option<u32> {
    let head = part.split('(').next()?;
    let (a, b) = head.split_once('.')?;
    if a.len() != 1 || b.len() != 1 {
        return None;
    }
    Some(a.parse::<u32>().ok()? + b.parse::<u32>().ok()?)
}

/// Разбирает строку `Stream #0:0: Audio: opus, 48000 Hz, stereo, fltp` из вывода `ffmpeg -i`.
fn parse_stream_info(text: &str) -> Option<SourceInfo> {
    let line = text.lines().find(|l| l.contains("Audio:"))?;
    let after = line.split("Audio:").nth(1)?;
    let mut sample_rate = None;
    let mut channels = None;
    for part in after.split(',').map(str::trim) {
        if let Some(rate) = part.strip_suffix(" Hz") {
            sample_rate = rate.trim().parse::<u32>().ok();
        } else if part == "mono" {
            channels = Some(1);
        } else if part == "stereo" {
            channels = Some(2);
        } else if let Some(n) = part.strip_suffix(" channels") {
            channels = n.trim().parse::<u32>().ok();
        } else if let Some(count) = layout_channels(part) {
            channels = Some(count);
        }
    }
    Some(SourceInfo {
        channels: channels?,
        sample_rate: sample_rate?,
    })
}

fn probe_source(ffmpeg: &Path, input: &Path) -> Option<SourceInfo> {
    let output = Command::new(ffmpeg)
        .args(["-nostdin", "-hide_banner", "-i"])
        .arg(input)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .output()
        .ok()?;
    parse_stream_info(&String::from_utf8_lossy(&output.stderr))
}

fn prepare_ffmpeg(
    options: &Options,
    work: &Path,
    assets: &Path,
    target: &Path,
    known_source: Option<SourceInfo>,
    cancel: &CancelWatch,
) -> Result<Prepared, Failure> {
    let ffmpeg = ffmpeg_path(assets);
    if !ffmpeg.is_file() {
        return Err(Failure::new(ErrorCode::Decode, "cannot decode input")
            .with_reason("ffmpeg-unavailable"));
    }
    let log = run_log(work).map_err(|e| io_failure(&e, "cannot open run.log"))?;
    let log_start = log.metadata().map(|m| m.len()).unwrap_or(0);
    let log_err = log
        .try_clone()
        .map_err(|e| io_failure(&e, "cannot open run.log"))?;
    let tmp = target.with_extension("wav.part");
    let _ = std::fs::remove_file(&tmp);
    let mut command = Command::new(&ffmpeg);
    command
        .args(["-nostdin", "-hide_banner", "-v", "error", "-i"])
        .arg(&options.input)
        .args(["-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000"])
        .args(["-c:a", "pcm_s16le", "-f", "wav"])
        .arg(&tmp)
        .stdin(Stdio::null())
        .stdout(Stdio::from(log))
        .stderr(Stdio::from(log_err));
    let exit = match Running::spawn(&mut command) {
        Ok(mut running) => loop {
            if let Err(cancelled) = check_cancel(cancel) {
                running.kill_tree();
                let _ = std::fs::remove_file(&tmp);
                return Err(cancelled);
            }
            match running.poll() {
                Ok(Some(exit)) => break Some(exit),
                Ok(None) => std::thread::sleep(Duration::from_millis(10)),
                Err(_) => break None,
            }
        },
        Err(_) => None,
    };
    let ok = exit.is_some_and(|e| e.code == Some(0));
    if !ok {
        let _ = std::fs::remove_file(&tmp);
        let text = std::fs::read(work.join("run.log")).unwrap_or_default();
        let text =
            String::from_utf8_lossy(&text[(log_start as usize).min(text.len())..]).to_lowercase();
        return Err(if text.contains("matches no streams") {
            Failure::new(ErrorCode::NoAudio, "no audio track")
        } else {
            Failure::new(ErrorCode::Decode, "cannot decode input")
        });
    }
    let duration_ms = {
        let reader = hound::WavReader::open(&tmp)
            .map_err(|_| Failure::new(ErrorCode::Decode, "cannot decode input"))?;
        reader.duration() as u64 * 1000 / TARGET_RATE as u64
    };
    if !fits_wav(duration_ms * TARGET_RATE as u64 / 1000) {
        let _ = std::fs::remove_file(&tmp);
        return Err(Failure::new(ErrorCode::TooLong, "output exceeds 4 GiB"));
    }
    std::fs::rename(&tmp, target).map_err(|e| io_failure(&e, "cannot write output"))?;
    let source = known_source
        .filter(|s| s.channels > 0 && s.sample_rate > 0)
        .or_else(|| probe_source(&ffmpeg, &options.input))
        .unwrap_or(SourceInfo {
            channels: 1,
            sample_rate: TARGET_RATE,
        });
    Ok(Prepared {
        duration_ms,
        decoder: Decoder::Ffmpeg,
        source,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn os(items: &[&str]) -> Vec<OsString> {
        items.iter().map(OsString::from).collect()
    }

    #[test]
    fn parses_options() {
        let parsed = parse_options(&os(&["--input", "a b.wav", "--force-decoder", "ffmpeg"]));
        assert_eq!(
            parsed,
            Ok(Options {
                input: PathBuf::from("a b.wav"),
                force: Some(Decoder::Ffmpeg)
            })
        );
        assert!(parse_options(&os(&[])).is_err());
        assert!(parse_options(&os(&["--input"])).is_err());
        assert!(parse_options(&os(&["--input", "x", "--force-decoder", "z"])).is_err());
        assert!(parse_options(&os(&["--input", "x", "y"])).is_err());
    }

    #[test]
    fn wav_size_limit_is_four_gib() {
        assert!(fits_wav(1_000_000));
        // 37 часов при 16 кГц помещаются, 38 — нет.
        assert!(fits_wav(37 * 3600 * 16_000));
        assert!(!fits_wav(38 * 3600 * 16_000));
        assert!(!fits_wav(u64::MAX));
    }

    #[test]
    fn duration_tolerance_is_two_percent() {
        assert!(durations_agree(Some(1000.0), 1019.0));
        assert!(durations_agree(Some(1000.0), 981.0));
        assert!(!durations_agree(Some(1000.0), 1021.0));
        assert!(!durations_agree(Some(1000.0), 500.0));
        assert!(durations_agree(None, 5.0));
    }

    #[test]
    fn parses_ffmpeg_stream_line() {
        let text = "Input #0, ogg\n  Stream #0:0: Audio: opus, 48000 Hz, stereo, fltp\n";
        assert_eq!(
            parse_stream_info(text),
            Some(SourceInfo {
                channels: 2,
                sample_rate: 48_000
            })
        );
        let text = "Stream #0:1(und): Audio: amrnb (samr / 0x726D6173), 8000 Hz, mono, fltp";
        assert_eq!(
            parse_stream_info(text),
            Some(SourceInfo {
                channels: 1,
                sample_rate: 8000
            })
        );
        let text = "Stream #0:0: Audio: ac3, 48000 Hz, 5.1(side), fltp, 384 kb/s";
        assert_eq!(parse_stream_info(text).unwrap().channels, 6);
        let text =
            "Stream #0:0[0x100]: Audio: aac (LC), 44100 Hz, mono, fltp, 33 kb/s, start 1.400000";
        assert_eq!(parse_stream_info(text).unwrap().channels, 1);
        assert_eq!(parse_stream_info("no streams here"), None);
    }
}
