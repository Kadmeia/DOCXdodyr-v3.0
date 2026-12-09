//! Точка входа `docxdodyr-audio`: аргументы читаются через `args_os`.

use std::io::stdout;

fn main() {
    // Windows: Job с KILL_ON_JOB_CLOSE — первым действием, до запуска любых дочерних процессов.
    #[cfg(windows)]
    docxdodyr_audio::job::init();
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    let code = docxdodyr_audio::run(args, &mut stdout().lock());
    std::process::exit(code);
}
