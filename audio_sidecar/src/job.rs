//! Windows: Job Object с `KILL_ON_JOB_CLOSE` (раздел 5). Сайдкар помещает в Job **себя**
//! первым действием; все потомки (crispasr и его дочерние процессы) попадают в Job
//! автоматически. Единственный handle держит сайдкар: его смерть, в том числе
//! `TerminateProcess` из Python, убивает всё дерево.

use std::ffi::c_void;
use std::sync::atomic::{AtomicUsize, Ordering};

use windows_sys::Win32::Foundation::HANDLE;
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    QueryInformationJobObject, SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows_sys::Win32::System::Threading::GetCurrentProcess;

/// Handle Job как число (0 — Job не создан). Нигде не закрывается: живёт до конца процесса.
static JOB: AtomicUsize = AtomicUsize::new(0);

/// Создаёт Job и помещает в него текущий процесс. Вложенные Job поддерживаются с Windows 8;
/// при неудаче сайдкар работает без Job (дерево убивается явно при отмене).
pub fn init() {
    // SAFETY: вызовы WinAPI с корректными аргументами; структура инициализирована нулями.
    unsafe {
        let job: HANDLE = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if job.is_null() {
            return;
        }
        let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let configured = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION as *const c_void,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        );
        if configured == 0 || AssignProcessToJobObject(job, GetCurrentProcess()) == 0 {
            return;
        }
        JOB.store(job as usize, Ordering::SeqCst);
    }
}

/// `PeakProcessMemoryUsed` Job в байтах; 0, если Job нет.
pub fn peak_process_memory() -> u64 {
    let job = JOB.load(Ordering::SeqCst);
    if job == 0 {
        return 0;
    }
    let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
    // SAFETY: handle Job действителен, буфер соответствует классу информации.
    let ok = unsafe {
        QueryInformationJobObject(
            job as HANDLE,
            JobObjectExtendedLimitInformation,
            &mut info as *mut JOBOBJECT_EXTENDED_LIMIT_INFORMATION as *mut c_void,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            std::ptr::null_mut(),
        )
    };
    if ok == 0 {
        0
    } else {
        info.PeakProcessMemoryUsed as u64
    }
}
