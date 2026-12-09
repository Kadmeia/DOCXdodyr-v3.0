//! Проверка изоляции (feature `test-helpers`, в релиз не входит).
//!
//! `net_probe connect <ip:port>` — TCP-соединение; `net_probe write <путь>` — создать файл;
//! `net_probe read <путь>` — прочитать файл. Печатает `ok` и выходит с кодом 0 при успехе,
//! иначе печатает `blocked` и выходит с кодом 1; неверные аргументы — код 2.

use std::net::{SocketAddr, TcpStream};
use std::process::ExitCode;
use std::time::Duration;

fn main() -> ExitCode {
    let mut args = std::env::args_os().skip(1);
    let (Some(mode), Some(target), None) = (args.next(), args.next(), args.next()) else {
        eprintln!("usage: net_probe connect <ip:port> | write <path> | read <path>");
        return ExitCode::from(2);
    };
    let outcome = match mode.to_str() {
        Some("connect") => target
            .to_str()
            .and_then(|text| text.parse::<SocketAddr>().ok())
            .map(|addr| TcpStream::connect_timeout(&addr, Duration::from_secs(5)).is_ok()),
        Some("write") => Some(std::fs::write(&target, b"probe").is_ok()),
        Some("read") => Some(std::fs::read(&target).is_ok()),
        _ => None,
    };
    match outcome {
        Some(true) => {
            println!("ok");
            ExitCode::SUCCESS
        }
        Some(false) => {
            println!("blocked");
            ExitCode::from(1)
        }
        None => {
            eprintln!("bad arguments");
            ExitCode::from(2)
        }
    }
}
