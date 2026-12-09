//! Отмена и дерево процессов (раздел 5, задача 7): crispasr зависает и порождает дочерний процесс.
#![cfg(feature = "test-helpers")]

mod support;

use std::io::Write;
use std::time::{Duration, Instant};

use support::{env, pid_alive, read_pids, sidecar_command, wait_dead, Session};

const LIMIT: Duration = Duration::from_secs(3);

/// Запускает сайдкар с зависшим crispasr и его потомком, ждёт стадию распознавания.
fn start_hanging(tag: &str) -> (support::Env, Session, u32, u32) {
    let env = env(tag, false, "--hang --spawn-child");
    let command = sidecar_command(&env, &[]);
    let mut session = Session::start(command);
    session.wait_for("stage asr", |e| e["event"] == "stage" && e["name"] == "asr");
    let deadline = Instant::now() + Duration::from_secs(10);
    let (main, child) = loop {
        if let Some(pids) = read_pids(&env.work) {
            break pids;
        }
        assert!(Instant::now() < deadline, "fake_pids.txt не появился");
        std::thread::sleep(Duration::from_millis(20));
    };
    assert!(pid_alive(main) && pid_alive(child));
    (env, session, main, child)
}

fn assert_cancelled(session: &mut Session, started: Instant, main: u32, child: u32) {
    let (code, events, _) = session.finish(LIMIT);
    assert_eq!(code, Some(8), "{events:?}");
    assert!(
        started.elapsed() <= LIMIT,
        "отмена заняла {:?}",
        started.elapsed()
    );
    let last = events.last().unwrap();
    assert_eq!(last["event"], "error");
    assert_eq!(last["code"], "E_CANCELLED");
    assert!(
        wait_dead(&[main, child], Duration::from_secs(2)),
        "процессы crispasr остались живы"
    );
}

#[test]
fn cancel_line_kills_whole_tree_with_code_8() {
    let (_env, mut session, main, child) = start_hanging("cancel");
    let started = Instant::now();
    let stdin = session.stdin.as_mut().unwrap();
    stdin.write_all(b"cancel\n").unwrap();
    stdin.flush().unwrap();
    assert_cancelled(&mut session, started, main, child);
}

#[test]
fn closed_stdin_means_parent_died() {
    let (_env, mut session, main, child) = start_hanging("eof");
    let started = Instant::now();
    drop(session.stdin.take());
    assert_cancelled(&mut session, started, main, child);
}

#[test]
fn unrelated_stdin_lines_do_not_cancel() {
    let (_env, mut session, main, child) = start_hanging("noise");
    let stdin = session.stdin.as_mut().unwrap();
    stdin.write_all(b"hello\n\nnot-cancel\n").unwrap();
    stdin.flush().unwrap();
    std::thread::sleep(Duration::from_millis(400));
    assert!(pid_alive(main) && pid_alive(child));
    assert!(session.child.try_wait().unwrap().is_none());
    let started = Instant::now();
    session
        .stdin
        .as_mut()
        .unwrap()
        .write_all(b"cancel\n")
        .unwrap();
    assert_cancelled(&mut session, started, main, child);
}

#[cfg(unix)]
#[test]
fn children_stay_in_sidecar_process_group_and_die_with_killpg() {
    let (_env, mut session, main, child) = start_hanging("sigkill");
    let sidecar_pid = session.child.id() as libc::pid_t;
    // SAFETY: getpgid только читает группу процесса.
    let (group_main, group_child) = unsafe {
        (
            libc::getpgid(main as libc::pid_t),
            libc::getpgid(child as libc::pid_t),
        )
    };
    assert_eq!(group_main, sidecar_pid, "crispasr вне группы сайдкара");
    assert_eq!(group_child, sidecar_pid, "потомок вне группы сайдкара");

    // Сайдкар убит SIGKILL: он не успевает ничего сделать, группу убивает родитель.
    session.child.kill().unwrap();
    let _ = session.child.wait();
    // SAFETY: убиваем группу, созданную тестом (process_group(0)).
    unsafe {
        libc::killpg(sidecar_pid, libc::SIGKILL);
    }
    assert!(wait_dead(&[main, child], Duration::from_secs(3)));
}

#[cfg(windows)]
#[test]
fn terminating_sidecar_kills_tree_through_job() {
    let (_env, mut session, main, child) = start_hanging("terminate");
    session.child.kill().unwrap();
    let _ = session.child.wait();
    assert!(
        wait_dead(&[main, child], Duration::from_secs(5)),
        "Job не убил потомков"
    );
}
