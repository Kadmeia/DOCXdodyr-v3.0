//! Запуск дочернего процесса и контроль его дерева (раздел 5).
//!
//! Unix: дети остаются в группе процессов сайдкара (без `setsid`/`setpgid`), поэтому `killpg`
//! со стороны Python убивает и их, даже если сайдкар убит `SIGKILL`. Пиковая память — `ru_maxrss`
//! из `wait4`. Windows: дерево держит Job (модуль `job`), пик — `PeakProcessMemoryUsed`.

use std::io;
use std::process::Command;

/// Завершение процесса: код выхода (`None` — убит сигналом) и пик памяти, байт.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Exit {
    pub code: Option<i32>,
    pub peak_rss_bytes: u64,
}

/// Запущенный процесс, который можно опрашивать и убить вместе с потомками.
pub struct Running {
    child: platform::Child,
    exit: Option<Exit>,
}

impl Running {
    pub fn spawn(command: &mut Command) -> io::Result<Running> {
        Ok(Running {
            child: platform::from_std(command.spawn()?),
            exit: None,
        })
    }

    /// Процесс, созданный через `CreateProcessW` (AppContainer).
    #[cfg(windows)]
    pub fn from_raw(child: crate::isolation::windows::RawChild) -> Running {
        Running {
            child: platform::Child::Raw(child),
            exit: None,
        }
    }

    /// Забирает трубу stdout (если процесс создан с `Stdio::piped()`).
    pub fn take_stdout(&mut self) -> Option<std::process::ChildStdout> {
        platform::take_stdout(&mut self.child)
    }

    /// Без блокировки: `Some`, если процесс завершился.
    pub fn poll(&mut self) -> io::Result<Option<Exit>> {
        if self.exit.is_none() {
            self.exit = platform::poll(&mut self.child)?;
        }
        Ok(self.exit)
    }

    /// Убивает процесс и всех его потомков и дожидается завершения.
    pub fn kill_tree(&mut self) {
        if self.exit.is_some() {
            return;
        }
        self.exit = Some(platform::kill_tree(&mut self.child));
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.kill_tree();
    }
}

#[cfg(unix)]
mod platform {
    use super::Exit;
    use std::collections::HashMap;
    use std::io;
    use std::process::{Command, Stdio};

    pub use std::process::Child;

    pub fn from_std(child: Child) -> Child {
        child
    }

    pub fn take_stdout(child: &mut Child) -> Option<std::process::ChildStdout> {
        child.stdout.take()
    }

    #[cfg(target_os = "macos")]
    const RSS_UNIT: u64 = 1; // macOS: байты
    #[cfg(not(target_os = "macos"))]
    const RSS_UNIT: u64 = 1024; // Linux: килобайты

    fn wait4(pid: libc::pid_t, flags: libc::c_int) -> io::Result<Option<Exit>> {
        loop {
            let mut status: libc::c_int = 0;
            // SAFETY: нулевая структура rusage допустима; указатели валидны на время вызова.
            let mut usage: libc::rusage = unsafe { std::mem::zeroed() };
            let result = unsafe { libc::wait4(pid, &mut status, flags, &mut usage) };
            if result == 0 {
                return Ok(None);
            }
            if result < 0 {
                let error = io::Error::last_os_error();
                if error.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(error);
            }
            let code = if libc::WIFEXITED(status) {
                Some(libc::WEXITSTATUS(status))
            } else {
                None
            };
            return Ok(Some(Exit {
                code,
                peak_rss_bytes: (usage.ru_maxrss.max(0) as u64) * RSS_UNIT,
            }));
        }
    }

    pub fn poll(child: &mut Child) -> io::Result<Option<Exit>> {
        wait4(child.id() as libc::pid_t, libc::WNOHANG)
    }

    /// Потомки `root` по таблице процессов (`ps`): дочерние, внучатые и так далее.
    pub fn descendants(root: u32) -> Vec<u32> {
        let output = Command::new("ps")
            .args(["-A", "-o", "pid=,ppid="])
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .output();
        let Ok(output) = output else {
            return Vec::new();
        };
        let text = String::from_utf8_lossy(&output.stdout);
        let mut children: HashMap<u32, Vec<u32>> = HashMap::new();
        for line in text.lines() {
            let mut parts = line.split_whitespace();
            if let (Some(pid), Some(ppid)) = (parts.next(), parts.next()) {
                if let (Ok(pid), Ok(ppid)) = (pid.parse::<u32>(), ppid.parse::<u32>()) {
                    children.entry(ppid).or_default().push(pid);
                }
            }
        }
        let mut found = Vec::new();
        let mut queue = vec![root];
        while let Some(parent) = queue.pop() {
            for &child in children.get(&parent).into_iter().flatten() {
                if !found.contains(&child) {
                    found.push(child);
                    queue.push(child);
                }
            }
        }
        found
    }

    fn signal(pid: u32, sig: libc::c_int) {
        // SAFETY: отправка сигнала процессу; ошибка (процесс уже завершён) не важна.
        unsafe {
            libc::kill(pid as libc::pid_t, sig);
        }
    }

    pub fn kill_tree(child: &mut Child) -> Exit {
        let root = child.id();
        // Остановленный процесс не успеет породить новых потомков, пока снимается список.
        signal(root, libc::SIGSTOP);
        let mut victims = descendants(root);
        for pid in &victims {
            signal(*pid, libc::SIGSTOP);
        }
        // Второй проход ловит потомков, порождённых между SIGSTOP и первым снимком.
        for pid in descendants(root) {
            if !victims.contains(&pid) {
                signal(pid, libc::SIGSTOP);
                victims.push(pid);
            }
        }
        for pid in victims.iter().rev() {
            signal(*pid, libc::SIGKILL);
        }
        signal(root, libc::SIGKILL);
        loop {
            match wait4(root as libc::pid_t, 0) {
                Ok(Some(exit)) => return exit,
                Ok(None) => continue,
                Err(_) => {
                    return Exit {
                        code: None,
                        peak_rss_bytes: 0,
                    }
                }
            }
        }
    }
}

#[cfg(windows)]
mod platform {
    use super::Exit;
    use crate::isolation::windows::RawChild;
    use std::io;

    /// Обычный дочерний процесс или процесс AppContainer, созданный через `CreateProcessW`.
    pub enum Child {
        Std(std::process::Child),
        Raw(RawChild),
    }

    pub fn from_std(child: std::process::Child) -> Child {
        Child::Std(child)
    }

    pub fn take_stdout(child: &mut Child) -> Option<std::process::ChildStdout> {
        match child {
            Child::Std(child) => child.stdout.take(),
            Child::Raw(_) => None,
        }
    }

    fn exit_of(code: Option<i32>) -> Exit {
        Exit {
            code,
            peak_rss_bytes: crate::job::peak_process_memory(),
        }
    }

    pub fn poll(child: &mut Child) -> io::Result<Option<Exit>> {
        match child {
            Child::Std(child) => Ok(child.try_wait()?.map(|s| exit_of(s.code()))),
            Child::Raw(child) => Ok(child.try_wait()?.map(|code| exit_of(Some(code)))),
        }
    }

    /// Потомков добивает Job при завершении сайдкара (он выходит сразу после отмены).
    pub fn kill_tree(child: &mut Child) -> Exit {
        match child {
            Child::Std(child) => {
                let _ = child.kill();
                match child.wait() {
                    Ok(status) => exit_of(status.code()),
                    Err(_) => Exit {
                        code: None,
                        peak_rss_bytes: 0,
                    },
                }
            }
            Child::Raw(child) => {
                child.kill();
                match child.wait() {
                    Ok(code) => exit_of(Some(code)),
                    Err(_) => Exit {
                        code: None,
                        peak_rss_bytes: 0,
                    },
                }
            }
        }
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn reports_exit_code_and_peak_memory() {
        let mut running = Running::spawn(Command::new("sh").args(["-c", "exit 3"])).unwrap();
        let exit = loop {
            if let Some(exit) = running.poll().unwrap() {
                break exit;
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        };
        assert_eq!(exit.code, Some(3));
        assert!(exit.peak_rss_bytes > 0);
    }

    #[test]
    fn kill_tree_kills_grandchildren() {
        // sh порождает фоновый sleep: потомок должен умереть вместе с родителем.
        let mut running =
            Running::spawn(Command::new("sh").args(["-c", "sleep 30 & wait"])).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(300));
        let root = running.child.id();
        let before = platform::descendants(root);
        assert_eq!(before.len(), 1, "{before:?}");
        running.kill_tree();
        std::thread::sleep(std::time::Duration::from_millis(200));
        // SAFETY: сигнал 0 только проверяет существование процесса.
        let alive = unsafe { libc::kill(before[0] as libc::pid_t, 0) } == 0;
        assert!(!alive, "потомок жив");
        assert_eq!(running.exit.unwrap().code, None);
    }
}
