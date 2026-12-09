//! Windows: AppContainer без capabilities (раздел 10.2).
//!
//! Построение командной строки и блока окружения для `CreateProcessW` — чистые функции над
//! UTF-16 (доступны и тестируются на любой платформе). Всё, что обращается к WinAPI, — под
//! `cfg(windows)`.

use std::cmp::Ordering;

/// Имя профиля AppContainer: фиксированное, создаётся один раз и не удаляется.
pub const PROFILE_NAME: &str = "DOCXdodyr.Audio";

/// Служба брандмауэра: сетевую изоляцию AppContainer применяет WFP через неё (R14).
pub const FIREWALL_SERVICE: &str = "mpssvc";

#[cfg(test)]
fn utf16(text: &str) -> Vec<u16> {
    text.encode_utf16().collect()
}

/// Один аргумент командной строки по правилам `CommandLineToArgvW`: кавычки нужны при
/// пробелах, табуляции и пустом значении; обратные слэши перед кавычкой удваиваются.
pub fn quote_arg(arg: &[u16]) -> Vec<u16> {
    const BACKSLASH: u16 = b'\\' as u16;
    const QUOTE: u16 = b'"' as u16;
    let needs_quotes = arg.is_empty()
        || arg
            .iter()
            .any(|&c| c == b' ' as u16 || c == b'\t' as u16 || c == QUOTE);
    if !needs_quotes {
        return arg.to_vec();
    }
    let mut out = vec![QUOTE];
    let mut backslashes = 0usize;
    for &c in arg {
        if c == BACKSLASH {
            backslashes += 1;
            continue;
        }
        if c == QUOTE {
            out.extend(std::iter::repeat_n(BACKSLASH, backslashes * 2 + 1));
            out.push(QUOTE);
        } else {
            out.extend(std::iter::repeat_n(BACKSLASH, backslashes));
            out.push(c);
        }
        backslashes = 0;
    }
    out.extend(std::iter::repeat_n(BACKSLASH, backslashes * 2));
    out.push(QUOTE);
    out
}

/// Командная строка `"program" arg1 arg2` с завершающим нулём.
pub fn command_line(program: &[u16], args: &[Vec<u16>]) -> Vec<u16> {
    let mut line = quote_arg(program);
    for arg in args {
        line.push(b' ' as u16);
        line.extend(quote_arg(arg));
    }
    line.push(0);
    line
}

fn upper(c: u16) -> u16 {
    if (b'a' as u16..=b'z' as u16).contains(&c) {
        c - 32
    } else {
        c
    }
}

fn compare_names(a: &[u16], b: &[u16]) -> Ordering {
    a.iter().map(|&c| upper(c)).cmp(b.iter().map(|&c| upper(c)))
}

/// Блок окружения для `CREATE_UNICODE_ENVIRONMENT`: `имя=значение\0` по порядку имён без учёта
/// регистра и дополнительный `\0` в конце.
pub fn environment_block(env: &[(Vec<u16>, Vec<u16>)]) -> Vec<u16> {
    let mut sorted: Vec<&(Vec<u16>, Vec<u16>)> = env.iter().collect();
    sorted.sort_by(|a, b| compare_names(&a.0, &b.0));
    let mut block = Vec::new();
    for (name, value) in sorted {
        block.extend_from_slice(name);
        block.push(b'=' as u16);
        block.extend_from_slice(value);
        block.push(0);
    }
    if block.is_empty() {
        block.push(0);
    }
    block.push(0);
    block
}

/// Причина запуска без изоляции (Р9, R14), попадающая в событие `isolation`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Downgrade {
    FirewallService,
    Profile,
    Acl,
    Launch,
}

impl Downgrade {
    pub fn reason(self) -> &'static str {
        match self {
            Downgrade::FirewallService => "firewall_service",
            Downgrade::Profile => "appcontainer_profile",
            Downgrade::Acl => "appcontainer_acl",
            Downgrade::Launch => "appcontainer_launch",
        }
    }
}

#[cfg(windows)]
pub use imp::{spawn, wrap, Container, RawChild};

#[cfg(windows)]
mod imp {
    use super::{command_line, environment_block, Downgrade, FIREWALL_SERVICE, PROFILE_NAME};
    use crate::isolation::{unisolated, Launch, Mode, Wrapped};
    use std::ffi::{c_void, OsStr, OsString};
    use std::fs::File;
    use std::io;
    use std::os::windows::ffi::OsStrExt;
    use std::os::windows::io::AsRawHandle;
    use std::path::Path;

    use windows_sys::Win32::Foundation::{
        CloseHandle, LocalFree, SetHandleInformation, HANDLE, HANDLE_FLAG_INHERIT, WAIT_OBJECT_0,
        WAIT_TIMEOUT,
    };
    use windows_sys::Win32::Security::Authorization::{
        ConvertStringSecurityDescriptorToSecurityDescriptorW, GetNamedSecurityInfoW,
        SetEntriesInAclW, SetNamedSecurityInfoW, EXPLICIT_ACCESS_W, GRANT_ACCESS,
        NO_MULTIPLE_TRUSTEE, SE_FILE_OBJECT, TRUSTEE_IS_GROUP, TRUSTEE_IS_SID, TRUSTEE_W,
    };
    use windows_sys::Win32::Security::Isolation::{
        CreateAppContainerProfile, DeriveAppContainerSidFromAppContainerName,
    };
    use windows_sys::Win32::Security::{
        AclSizeInformation, EqualSid, FreeSid, GetAce, GetAclInformation,
        GetSecurityDescriptorSacl, ACE_HEADER, ACL, ACL_SIZE_INFORMATION, CONTAINER_INHERIT_ACE,
        DACL_SECURITY_INFORMATION, INHERIT_ONLY_ACE, LABEL_SECURITY_INFORMATION,
        OBJECT_INHERIT_ACE, PSID, SECURITY_CAPABILITIES, SUB_CONTAINERS_AND_OBJECTS_INHERIT,
    };
    use windows_sys::Win32::Storage::FileSystem::{
        FILE_ALL_ACCESS, FILE_GENERIC_EXECUTE, FILE_GENERIC_READ,
    };
    use windows_sys::Win32::System::Services::{
        CloseServiceHandle, OpenSCManagerW, OpenServiceW, QueryServiceStatus, SC_MANAGER_CONNECT,
        SERVICE_QUERY_STATUS, SERVICE_RUNNING, SERVICE_STATUS,
    };
    use windows_sys::Win32::System::Threading::{
        CreateProcessW, DeleteProcThreadAttributeList, GetExitCodeProcess,
        InitializeProcThreadAttributeList, TerminateProcess, UpdateProcThreadAttribute,
        WaitForSingleObject, CREATE_NO_WINDOW, CREATE_UNICODE_ENVIRONMENT,
        EXTENDED_STARTUPINFO_PRESENT, PROCESS_INFORMATION, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
        PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, STARTF_USESTDHANDLES, STARTUPINFOEXW,
        STARTUPINFOW,
    };

    /// HRESULT_FROM_WIN32(ERROR_ALREADY_EXISTS).
    const HRESULT_ALREADY_EXISTS: i32 = 0x8007_00B7_u32 as i32;
    const ERROR_ACCESS_DENIED: u32 = 5;
    const INFINITE: u32 = 0xFFFF_FFFF;
    /// ACCESS_ALLOWED_ACE_TYPE.
    const ACE_ALLOWED: u8 = 0;
    /// S-1-15-2-1: группа `ALL APPLICATION PACKAGES`.
    const ALL_APPLICATION_PACKAGES: &str = "S-1-15-2-1";

    const READ_EXECUTE: u32 = FILE_GENERIC_READ | FILE_GENERIC_EXECUTE;

    fn wide(text: &OsStr) -> Vec<u16> {
        text.encode_wide().chain(std::iter::once(0)).collect()
    }

    fn wide_str(text: &str) -> Vec<u16> {
        wide(OsStr::new(text))
    }

    /// SID профиля AppContainer; освобождается через `FreeSid`.
    pub struct Container {
        sid: PSID,
    }

    impl Drop for Container {
        fn drop(&mut self) {
            if !self.sid.is_null() {
                // SAFETY: SID получен из CreateAppContainerProfile / Derive… и освобождается один раз.
                unsafe {
                    FreeSid(self.sid);
                }
            }
        }
    }

    impl Container {
        /// Создаёт профиль `DOCXdodyr.Audio` или находит уже существующий.
        pub fn open() -> Result<Container, i32> {
            // Параллельные CreateAppContainerProfile для одного имени дают E_UNEXPECTED:
            // внутри процесса вызовы идут по одному, между процессами — одна повторная попытка.
            static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
            let _guard = LOCK.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
            match Self::open_once() {
                Err(hr) if hr != HRESULT_ALREADY_EXISTS => {
                    std::thread::sleep(std::time::Duration::from_millis(200));
                    Self::open_once()
                }
                result => result,
            }
        }

        fn open_once() -> Result<Container, i32> {
            let name = wide_str(PROFILE_NAME);
            let title = wide_str("DOCXdodyr audio");
            let mut sid: PSID = std::ptr::null_mut();
            // SAFETY: строки оканчиваются нулём; capabilities не передаются (счётчик 0).
            let mut hr = unsafe {
                CreateAppContainerProfile(
                    name.as_ptr(),
                    title.as_ptr(),
                    title.as_ptr(),
                    std::ptr::null(),
                    0,
                    &mut sid,
                )
            };
            if hr == HRESULT_ALREADY_EXISTS {
                // SAFETY: то же, выходной указатель действителен.
                hr = unsafe { DeriveAppContainerSidFromAppContainerName(name.as_ptr(), &mut sid) };
            }
            if hr < 0 || sid.is_null() {
                return Err(hr);
            }
            Ok(Container { sid })
        }

        pub fn sid(&self) -> PSID {
            self.sid
        }
    }

    /// Процесс, созданный через `CreateProcessW`.
    pub struct RawChild {
        handle: HANDLE,
    }

    // SAFETY: handle процесса можно использовать из любого потока.
    unsafe impl Send for RawChild {}

    impl Drop for RawChild {
        fn drop(&mut self) {
            // SAFETY: handle принадлежит этой структуре.
            unsafe {
                CloseHandle(self.handle);
            }
        }
    }

    impl RawChild {
        fn exit_code(&self) -> io::Result<i32> {
            let mut code = 0u32;
            // SAFETY: handle действителен, указатель на локальную переменную.
            if unsafe { GetExitCodeProcess(self.handle, &mut code) } == 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(code as i32)
        }

        /// Без блокировки: код выхода, если процесс завершился.
        pub fn try_wait(&mut self) -> io::Result<Option<i32>> {
            // SAFETY: handle действителен.
            match unsafe { WaitForSingleObject(self.handle, 0) } {
                WAIT_OBJECT_0 => self.exit_code().map(Some),
                WAIT_TIMEOUT => Ok(None),
                _ => Err(io::Error::last_os_error()),
            }
        }

        pub fn kill(&mut self) {
            // SAFETY: ошибка (процесс уже завершён) не важна.
            unsafe {
                TerminateProcess(self.handle, 1);
            }
        }

        pub fn wait(&mut self) -> io::Result<i32> {
            // SAFETY: handle действителен.
            if unsafe { WaitForSingleObject(self.handle, INFINITE) } != WAIT_OBJECT_0 {
                return Err(io::Error::last_os_error());
            }
            self.exit_code()
        }
    }

    // ----- службы (R14) -----------------------------------------------------------------

    /// `true`, если служба запущена. Не удалось выяснить — считается, что не запущена.
    pub fn service_running(name: &str) -> bool {
        let name = wide_str(name);
        // SAFETY: handle'ы закрываются перед выходом; строки оканчиваются нулём.
        unsafe {
            let manager = OpenSCManagerW(std::ptr::null(), std::ptr::null(), SC_MANAGER_CONNECT);
            if manager.is_null() {
                return false;
            }
            let service = OpenServiceW(manager, name.as_ptr(), SERVICE_QUERY_STATUS);
            let running = if service.is_null() {
                false
            } else {
                let mut status = SERVICE_STATUS::default();
                let ok = QueryServiceStatus(service, &mut status) != 0;
                CloseServiceHandle(service);
                ok && status.dwCurrentState == SERVICE_RUNNING
            };
            CloseServiceHandle(manager);
            running
        }
    }

    // ----- ACL --------------------------------------------------------------------------

    /// DACL объекта вместе с буфером дескриптора безопасности.
    struct Dacl {
        acl: *mut ACL,
        descriptor: *mut c_void,
    }

    impl Drop for Dacl {
        fn drop(&mut self) {
            if !self.descriptor.is_null() {
                // SAFETY: буфер выделен GetNamedSecurityInfoW и освобождается через LocalFree.
                unsafe {
                    LocalFree(self.descriptor);
                }
            }
        }
    }

    fn read_dacl(path: &Path) -> Result<Dacl, u32> {
        let wpath = wide(path.as_os_str());
        let mut acl: *mut ACL = std::ptr::null_mut();
        let mut descriptor: *mut c_void = std::ptr::null_mut();
        // SAFETY: путь оканчивается нулём, выходные указатели действительны.
        let status = unsafe {
            GetNamedSecurityInfoW(
                wpath.as_ptr(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut acl,
                std::ptr::null_mut(),
                &mut descriptor,
            )
        };
        if status != 0 {
            return Err(status);
        }
        Ok(Dacl { acl, descriptor })
    }

    /// Вызывает `visit(тип, флаги, маска, SID)` для каждой ACE.
    fn for_each_ace(acl: *const ACL, mut visit: impl FnMut(u8, u8, u32, PSID)) {
        if acl.is_null() {
            return;
        }
        let mut info = ACL_SIZE_INFORMATION {
            AceCount: 0,
            AclBytesInUse: 0,
            AclBytesFree: 0,
        };
        // SAFETY: буфер соответствует классу AclSizeInformation.
        let ok = unsafe {
            GetAclInformation(
                acl,
                &mut info as *mut ACL_SIZE_INFORMATION as *mut c_void,
                std::mem::size_of::<ACL_SIZE_INFORMATION>() as u32,
                AclSizeInformation,
            )
        };
        if ok == 0 {
            return;
        }
        for index in 0..info.AceCount {
            let mut ace: *mut c_void = std::ptr::null_mut();
            // SAFETY: индекс меньше AceCount; для ACCESS_ALLOWED/DENIED раскладка одинакова:
            // ACE_HEADER, маска (u32), затем SID.
            unsafe {
                if GetAce(acl, index, &mut ace) == 0 || ace.is_null() {
                    continue;
                }
                let header = &*(ace as *const ACE_HEADER);
                let mask =
                    *((ace as *const u8).add(std::mem::size_of::<ACE_HEADER>()) as *const u32);
                let sid = (ace as *mut u8).add(std::mem::size_of::<ACE_HEADER>() + 4) as PSID;
                visit(header.AceType, header.AceFlags, mask, sid);
            }
        }
    }

    const INHERIT_BOTH: u8 = (CONTAINER_INHERIT_ACE | OBJECT_INHERIT_ACE) as u8;

    /// Есть ли разрешающая ACE для `sid` с нужной маской и наследованием на подкаталоги и файлы.
    fn has_ace(acl: *const ACL, sid: PSID, mask: u32, inherit: bool) -> bool {
        if acl.is_null() {
            return true; // пустой DACL — доступ у всех
        }
        let mut found = false;
        for_each_ace(acl, |kind, flags, ace_mask, ace_sid| {
            // SAFETY: оба SID действительны на время вызова.
            let same = unsafe { EqualSid(ace_sid, sid) } != 0;
            let inherits =
                flags & INHERIT_BOTH == INHERIT_BOTH && flags & INHERIT_ONLY_ACE as u8 == 0;
            if kind == ACE_ALLOWED && same && ace_mask & mask == mask && (!inherit || inherits) {
                found = true;
            }
        });
        found
    }

    /// Число ACE для `sid` в DACL каталога (для проверки идемпотентности).
    #[cfg(test)]
    pub fn count_aces(path: &Path, sid: PSID) -> Result<usize, u32> {
        let dacl = read_dacl(path)?;
        let mut count = 0;
        for_each_ace(dacl.acl, |_, _, _, ace_sid| {
            // SAFETY: оба SID действительны на время вызова.
            if unsafe { EqualSid(ace_sid, sid) } != 0 {
                count += 1;
            }
        });
        Ok(count)
    }

    /// Ставит ACE `sid` с маской `mask` и наследованием; повторный вызов ничего не добавляет.
    pub fn grant(path: &Path, sid: PSID, mask: u32) -> Result<(), u32> {
        let dacl = read_dacl(path)?;
        if has_ace(dacl.acl, sid, mask, true) {
            return Ok(());
        }
        let entry = EXPLICIT_ACCESS_W {
            grfAccessPermissions: mask,
            grfAccessMode: GRANT_ACCESS,
            grfInheritance: SUB_CONTAINERS_AND_OBJECTS_INHERIT,
            Trustee: TRUSTEE_W {
                pMultipleTrustee: std::ptr::null_mut(),
                MultipleTrusteeOperation: NO_MULTIPLE_TRUSTEE,
                TrusteeForm: TRUSTEE_IS_SID,
                TrusteeType: TRUSTEE_IS_GROUP,
                ptstrName: sid as *mut u16,
            },
        };
        let mut new_acl: *mut ACL = std::ptr::null_mut();
        // SAFETY: одна запись, старый DACL действителен, пока жив `dacl`.
        let status = unsafe { SetEntriesInAclW(1, &entry, dacl.acl, &mut new_acl) };
        if status != 0 {
            return Err(status);
        }
        let wpath = wide(path.as_os_str());
        // SAFETY: новый DACL создан выше и освобождается через LocalFree.
        let status = unsafe {
            let status = SetNamedSecurityInfoW(
                wpath.as_ptr(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                new_acl,
                std::ptr::null(),
            );
            LocalFree(new_acl as *mut c_void);
            status
        };
        if status != 0 {
            return Err(status);
        }
        Ok(())
    }

    /// Группа `ALL APPLICATION PACKAGES` читает и исполняет каталог (так обычно в Program Files).
    fn app_packages_can_read(path: &Path) -> bool {
        let Ok(dacl) = read_dacl(path) else {
            return false;
        };
        let text = wide_str(ALL_APPLICATION_PACKAGES);
        let mut sid: PSID = std::ptr::null_mut();
        // SAFETY: строка оканчивается нулём; SID освобождается через LocalFree.
        let converted = unsafe {
            windows_sys::Win32::Security::Authorization::ConvertStringSidToSidW(
                text.as_ptr(),
                &mut sid,
            )
        };
        if converted == 0 || sid.is_null() {
            return false;
        }
        let allowed = has_ace(dacl.acl, sid, READ_EXECUTE, false);
        // SAFETY: SID выделен ConvertStringSidToSidW.
        unsafe {
            LocalFree(sid);
        }
        allowed
    }

    /// Метка целостности Low с наследованием (`S:(ML;OICI;NW;;;LW)`): процесс AppContainer
    /// работает с уровнем Low и без неё не может писать в каталог с меткой Medium по умолчанию,
    /// что бы ни разрешал DACL.
    pub fn set_low_label(path: &Path) -> Result<(), u32> {
        let sddl = wide_str("S:(ML;OICI;NW;;;LW)");
        let mut descriptor: *mut c_void = std::ptr::null_mut();
        // SAFETY: строка оканчивается нулём; дескриптор освобождается через LocalFree.
        let converted = unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl.as_ptr(),
                1,
                &mut descriptor,
                std::ptr::null_mut(),
            )
        };
        if converted == 0 || descriptor.is_null() {
            return Err(io::Error::last_os_error().raw_os_error().unwrap_or(-1) as u32);
        }
        let mut present = 0;
        let mut defaulted = 0;
        let mut sacl: *mut ACL = std::ptr::null_mut();
        // SAFETY: дескриптор создан выше и действителен до LocalFree.
        let status = unsafe {
            if GetSecurityDescriptorSacl(descriptor, &mut present, &mut sacl, &mut defaulted) == 0
                || sacl.is_null()
            {
                io::Error::last_os_error().raw_os_error().unwrap_or(-1) as u32
            } else {
                let wpath = wide(path.as_os_str());
                SetNamedSecurityInfoW(
                    wpath.as_ptr(),
                    SE_FILE_OBJECT,
                    LABEL_SECURITY_INFORMATION,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    std::ptr::null(),
                    sacl,
                )
            }
        };
        // SAFETY: дескриптор выделен ConvertStringSecurityDescriptorToSecurityDescriptorW.
        unsafe {
            LocalFree(descriptor);
        }
        if status != 0 {
            return Err(status);
        }
        Ok(())
    }

    /// Права на `bin`/`models` (чтение и исполнение) и work (полный доступ). При отказе в доступе
    /// на `bin`/`models` (установка для всех пользователей в Program Files) запуск продолжается,
    /// если каталог читает `ALL APPLICATION PACKAGES`.
    fn grant_all(launch: &Launch<'_>, sid: PSID) -> Result<(), ()> {
        for dir in [launch.bin_dir, launch.models_dir] {
            match grant(dir, sid, READ_EXECUTE) {
                Ok(()) => {}
                Err(ERROR_ACCESS_DENIED) if app_packages_can_read(dir) => {}
                Err(_) => return Err(()),
            }
        }
        grant(launch.work, sid, FILE_ALL_ACCESS).map_err(|_| ())?;
        set_low_label(launch.work).map_err(|_| ())
    }

    fn test_forced_failure() -> bool {
        cfg!(feature = "test-helpers")
            && std::env::var_os("DOCXDODYR_TEST_FAIL_APPCONTAINER").is_some()
    }

    /// Готовит AppContainer; при любом сбое — запуск без изоляции с `reason` (решение Р9).
    pub fn wrap(launch: &Launch<'_>) -> Wrapped {
        let downgrade = |why: Downgrade| unisolated(launch, why.reason());
        if !service_running(FIREWALL_SERVICE) {
            return downgrade(Downgrade::FirewallService);
        }
        if test_forced_failure() {
            return downgrade(Downgrade::Profile);
        }
        let Ok(container) = Container::open() else {
            return downgrade(Downgrade::Profile);
        };
        if grant_all(launch, container.sid()).is_err() {
            return downgrade(Downgrade::Acl);
        }
        Wrapped {
            mode: Mode::AppContainer,
            reason: None,
            program: launch.program.to_path_buf(),
            args: launch.args.clone(),
            container: Some(container),
        }
    }

    fn set_inherit(handle: HANDLE, on: bool) {
        // SAFETY: handle принадлежит открытому файлу.
        unsafe {
            SetHandleInformation(
                handle,
                HANDLE_FLAG_INHERIT,
                if on { HANDLE_FLAG_INHERIT } else { 0 },
            );
        }
    }

    /// Запускает `program` в AppContainer: stdout и stderr — `log`, stdin — `NUL`; наследуются
    /// только эти handle (`PROC_THREAD_ATTRIBUTE_HANDLE_LIST`).
    pub fn spawn(
        container: &Container,
        program: &Path,
        args: &[OsString],
        work: &Path,
        env: &[(OsString, OsString)],
        log: &File,
    ) -> io::Result<RawChild> {
        let nul = File::open("NUL")?;
        let log_handle = log.as_raw_handle() as HANDLE;
        let nul_handle = nul.as_raw_handle() as HANDLE;
        let mut handles = [nul_handle, log_handle];

        let program_w: Vec<u16> = program.as_os_str().encode_wide().collect();
        let args_w: Vec<Vec<u16>> = args.iter().map(|a| a.encode_wide().collect()).collect();
        let mut line = command_line(&program_w, &args_w);
        let env_w: Vec<(Vec<u16>, Vec<u16>)> = env
            .iter()
            .map(|(k, v)| (k.encode_wide().collect(), v.encode_wide().collect()))
            .collect();
        let block = environment_block(&env_w);
        let application = wide(program.as_os_str());
        let cwd = wide(work.as_os_str());

        let mut capabilities = SECURITY_CAPABILITIES {
            AppContainerSid: container.sid(),
            Capabilities: std::ptr::null_mut(),
            CapabilityCount: 0,
            Reserved: 0,
        };

        // Список атрибутов: сначала размер, затем инициализация в выровненном буфере.
        let mut size = 0usize;
        // SAFETY: первый вызов только сообщает размер (ожидаемо возвращает FALSE).
        unsafe {
            InitializeProcThreadAttributeList(std::ptr::null_mut(), 2, 0, &mut size);
        }
        let mut storage = vec![0u64; size.div_ceil(8).max(1)];
        let list = storage.as_mut_ptr() as *mut c_void;
        // SAFETY: буфер не меньше запрошенного размера.
        if unsafe { InitializeProcThreadAttributeList(list, 2, 0, &mut size) } == 0 {
            return Err(io::Error::last_os_error());
        }

        set_inherit(log_handle, true);
        set_inherit(nul_handle, true);
        let result = (|| {
            // SAFETY: значения атрибутов живут до конца замыкания и CreateProcessW.
            unsafe {
                if UpdateProcThreadAttribute(
                    list,
                    0,
                    PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES as usize,
                    &mut capabilities as *mut SECURITY_CAPABILITIES as *const c_void,
                    std::mem::size_of::<SECURITY_CAPABILITIES>(),
                    std::ptr::null_mut(),
                    std::ptr::null(),
                ) == 0
                    || UpdateProcThreadAttribute(
                        list,
                        0,
                        PROC_THREAD_ATTRIBUTE_HANDLE_LIST as usize,
                        handles.as_mut_ptr() as *const c_void,
                        std::mem::size_of_val(&handles),
                        std::ptr::null_mut(),
                        std::ptr::null(),
                    ) == 0
                {
                    return Err(io::Error::last_os_error());
                }
                let mut startup = STARTUPINFOEXW::default();
                startup.StartupInfo.cb = std::mem::size_of::<STARTUPINFOEXW>() as u32;
                startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
                startup.StartupInfo.hStdInput = nul_handle;
                startup.StartupInfo.hStdOutput = log_handle;
                startup.StartupInfo.hStdError = log_handle;
                startup.lpAttributeList = list;
                let mut info = PROCESS_INFORMATION::default();
                let created = CreateProcessW(
                    application.as_ptr(),
                    line.as_mut_ptr(),
                    std::ptr::null(),
                    std::ptr::null(),
                    1,
                    EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
                    block.as_ptr() as *const c_void,
                    cwd.as_ptr(),
                    &startup as *const STARTUPINFOEXW as *const STARTUPINFOW,
                    &mut info,
                );
                if created == 0 {
                    return Err(io::Error::last_os_error());
                }
                CloseHandle(info.hThread);
                Ok(RawChild {
                    handle: info.hProcess,
                })
            }
        })();
        // SAFETY: список инициализирован выше и больше не используется.
        unsafe {
            DeleteProcThreadAttributeList(list);
        }
        set_inherit(log_handle, false);
        set_inherit(nul_handle, false);
        result
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        fn temp_dir(tag: &str) -> std::path::PathBuf {
            let dir =
                std::env::temp_dir().join(format!("docxdodyr-ac-{}-{tag}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            dir
        }

        #[test]
        fn grant_twice_leaves_one_ace() {
            let container = Container::open().expect("профиль AppContainer");
            let dir = temp_dir("ace");
            grant(&dir, container.sid(), READ_EXECUTE).unwrap();
            grant(&dir, container.sid(), READ_EXECUTE).unwrap();
            assert_eq!(count_aces(&dir, container.sid()), Ok(1));
            let _ = std::fs::remove_dir_all(&dir);
        }

        #[test]
        fn profile_can_be_opened_repeatedly() {
            let first = Container::open().expect("первый вызов");
            let second = Container::open().expect("повторный вызов");
            // SAFETY: оба SID действительны.
            assert!(unsafe { EqualSid(first.sid(), second.sid()) } != 0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn u(text: &str) -> Vec<u16> {
        utf16(text)
    }

    fn s(units: &[u16]) -> String {
        String::from_utf16(units).unwrap()
    }

    #[test]
    fn plain_arguments_are_not_quoted() {
        assert_eq!(s(&quote_arg(&u("abc"))), "abc");
        assert_eq!(s(&quote_arg(&u("--vad"))), "--vad");
    }

    #[test]
    fn spaces_and_empty_arguments_are_quoted() {
        assert_eq!(s(&quote_arg(&u("a b"))), "\"a b\"");
        assert_eq!(s(&quote_arg(&u(""))), "\"\"");
        assert_eq!(
            s(&quote_arg(&u("C:\\Users\\Иван\\x y"))),
            "\"C:\\Users\\Иван\\x y\""
        );
    }

    #[test]
    fn quotes_and_trailing_backslashes_follow_argv_rules() {
        assert_eq!(s(&quote_arg(&u("a\"b"))), "\"a\\\"b\"");
        assert_eq!(s(&quote_arg(&u("a b\\"))), "\"a b\\\\\"");
        assert_eq!(s(&quote_arg(&u("a\\\"b"))), "\"a\\\\\\\"b\"");
        assert_eq!(s(&quote_arg(&u("a\\b c"))), "\"a\\b c\"");
    }

    #[test]
    fn command_line_is_nul_terminated() {
        let line = command_line(&u("C:\\p q\\crispasr.exe"), &[u("-t"), u("4"), u("a b")]);
        assert_eq!(*line.last().unwrap(), 0);
        assert_eq!(
            s(&line[..line.len() - 1]),
            "\"C:\\p q\\crispasr.exe\" -t 4 \"a b\""
        );
    }

    #[test]
    fn environment_block_is_sorted_and_double_terminated() {
        let env = vec![
            (u("TEMP"), u("D:\\w\\tmp")),
            (u("path"), u("X")),
            (u("HF_HUB_OFFLINE"), u("1")),
        ];
        let block = environment_block(&env);
        assert_eq!(&block[block.len() - 2..], &[0, 0]);
        let text = s(&block[..block.len() - 1]);
        let items: Vec<&str> = text.split('\0').filter(|i| !i.is_empty()).collect();
        assert_eq!(items, ["HF_HUB_OFFLINE=1", "path=X", "TEMP=D:\\w\\tmp"]);
    }

    #[test]
    fn empty_environment_block_has_two_nuls() {
        assert_eq!(environment_block(&[]), vec![0, 0]);
    }

    #[test]
    fn downgrade_reasons_are_stable() {
        assert_eq!(Downgrade::FirewallService.reason(), "firewall_service");
        assert_eq!(Downgrade::Profile.reason(), "appcontainer_profile");
    }
}
