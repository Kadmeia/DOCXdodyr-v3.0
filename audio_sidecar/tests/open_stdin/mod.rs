//! Запуск сайдкара с открытым stdin: закрытый stdin означает «родитель умер» (раздел 5),
//! а `Command::output` закрывает его сразу.
#![allow(dead_code)]

use std::process::{Command, Output, Stdio};

pub trait OutputOpenStdin {
    fn output_open(&mut self) -> std::io::Result<Output>;
}

impl OutputOpenStdin for Command {
    fn output_open(&mut self) -> std::io::Result<Output> {
        let mut child = self
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;
        let stdin = child.stdin.take();
        let output = child.wait_with_output()?;
        drop(stdin);
        Ok(output)
    }
}
