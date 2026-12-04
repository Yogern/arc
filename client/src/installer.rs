//! Запуск установщика — только по явному действию пользователя.
//!
//! Клиент не получает от сервера аргументы запуска: он запускает скачанный файл
//! так, как это делает проводник Windows, и ждёт завершения.

use std::path::Path;
use std::process::Child;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PackageKind {
    /// Установщик Windows Installer.
    Msi,
    /// Исполняемый установщик.
    Exe,
    /// Пакет App Installer (MSIX).
    AppInstaller,
    /// Архив: установки нет, пользователь распаковывает его сам.
    Archive,
    Unknown,
}

/// Тип пакета по расширению файла.
pub fn classify(filename: &str) -> PackageKind {
    let lower = filename.to_ascii_lowercase();
    if lower.ends_with(".msi") {
        PackageKind::Msi
    } else if lower.ends_with(".exe") {
        PackageKind::Exe
    } else if lower.ends_with(".msix") || lower.ends_with(".msixbundle") {
        PackageKind::AppInstaller
    } else if lower.ends_with(".zip") {
        PackageKind::Archive
    } else {
        PackageKind::Unknown
    }
}

/// Можно ли запустить установку этого пакета.
pub fn is_installable(filename: &str) -> bool {
    matches!(
        classify(filename),
        PackageKind::Msi | PackageKind::Exe | PackageKind::AppInstaller
    )
}

/// Запущенный установщик.
#[derive(Debug)]
pub enum Launched {
    /// Процесс, завершения которого клиент ждёт.
    Process(Child),
    /// Установщик запущен через оболочку Windows (например, с запросом прав
    /// администратора): завершение отследить нельзя, его подтверждает пользователь.
    Untracked,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InstallOutcome {
    /// Установщик завершился с кодом возврата.
    Finished { exit_code: i32 },
    /// Установщик запущен без отслеживания завершения.
    Untracked,
}

/// Запускает установщик и возвращает управление сразу после запуска.
pub fn launch(path: &Path) -> Result<Launched, String> {
    if !path.is_file() {
        return Err("Файл не найден. Скачайте его заново.".to_owned());
    }
    match classify(&path.to_string_lossy()) {
        // Установщики запускаются с отслеживанием завершения, остальные файлы —
        // через системный обработчик, как при двойном щелчке в Проводнике.
        PackageKind::Msi | PackageKind::Exe => launch_process(path),
        _ => open_file(path).map(|()| Launched::Untracked),
    }
}

/// Открывает любой файл системным обработчиком (как двойной щелчок в Проводнике).
pub fn open_file(path: &Path) -> Result<(), String> {
    if !path.is_file() {
        return Err("Файл не найден. Скачайте его заново.".to_owned());
    }
    let _folder = path.parent().unwrap_or(path);
    #[cfg(windows)]
    {
        shell_execute_in("open", path, Some(_folder))
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg(path)
            .spawn()
            .map_err(|err| format!("Не удалось открыть файл: {err}"))?;
        Ok(())
    }
    #[cfg(not(any(windows, target_os = "macos")))]
    {
        std::process::Command::new("xdg-open")
            .arg(path)
            .spawn()
            .map_err(|err| format!("Не удалось открыть файл: {err}"))?;
        Ok(())
    }
}

impl Launched {
    /// Ждёт завершения установщика. Для `Untracked` возвращает соответствующий исход.
    pub fn wait(self) -> Result<InstallOutcome, String> {
        match self {
            Self::Process(mut child) => {
                let status = child
                    .wait()
                    .map_err(|err| format!("Не удалось дождаться установщика: {err}"))?;
                Ok(InstallOutcome::Finished {
                    exit_code: status.code().unwrap_or(-1),
                })
            }
            Self::Untracked => Ok(InstallOutcome::Untracked),
        }
    }
}

/// Открывает папку с файлом в проводнике.
pub fn reveal(path: &Path) -> Result<(), String> {
    let folder = path.parent().unwrap_or(path);
    #[cfg(windows)]
    {
        std::process::Command::new("explorer")
            .arg(folder)
            .spawn()
            .map_err(|err| format!("Не удалось открыть папку: {err}"))?;
        Ok(())
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg(folder)
            .spawn()
            .map_err(|err| format!("Не удалось открыть папку: {err}"))?;
        Ok(())
    }
    #[cfg(not(any(windows, target_os = "macos")))]
    {
        std::process::Command::new("xdg-open")
            .arg(folder)
            .spawn()
            .map_err(|err| format!("Не удалось открыть папку: {err}"))?;
        Ok(())
    }
}

/// Открывает ссылку в браузере по умолчанию.
pub fn open_url(url: &str) -> Result<(), String> {
    if !(url.starts_with("https://") || url.starts_with("http://")) {
        return Err("Недопустимая ссылка".to_owned());
    }
    #[cfg(windows)]
    {
        shell_execute("open", Path::new(url))
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg(url)
            .spawn()
            .map_err(|err| format!("Не удалось открыть ссылку: {err}"))?;
        Ok(())
    }
    #[cfg(not(any(windows, target_os = "macos")))]
    {
        std::process::Command::new("xdg-open")
            .arg(url)
            .spawn()
            .map_err(|err| format!("Не удалось открыть ссылку: {err}"))?;
        Ok(())
    }
}

#[cfg(windows)]
fn launch_process(path: &Path) -> Result<Launched, String> {
    use std::process::Command;

    let mut command = if classify(&path.to_string_lossy()) == PackageKind::Msi {
        let mut command = Command::new("msiexec");
        command.arg("/i").arg(path);
        command
    } else {
        Command::new(path)
    };
    // Рабочая папка установщика — папка с файлом: так он находит свои ресурсы
    // и не зависит от того, откуда запущен клиент.
    if let Some(folder) = path.parent() {
        command.current_dir(folder);
    }
    match command.spawn() {
        Ok(child) => Ok(Launched::Process(child)),
        // 740 (ERROR_ELEVATION_REQUIRED): установщику нужны права администратора.
        Err(err) if err.raw_os_error() == Some(740) => {
            shell_execute("runas", path).map(|()| Launched::Untracked)
        }
        Err(err) => Err(format!("Не удалось запустить установщик: {err}")),
    }
}

#[cfg(not(windows))]
fn launch_process(_path: &Path) -> Result<Launched, String> {
    Err("Установка поддерживается только в Windows.".to_owned())
}

#[cfg(windows)]
fn shell_execute(verb: &str, target: &Path) -> Result<(), String> {
    shell_execute_in(verb, target, None)
}

#[cfg(windows)]
fn shell_execute_in(verb: &str, target: &Path, folder: Option<&Path>) -> Result<(), String> {
    use std::os::windows::ffi::OsStrExt;

    use windows_sys::Win32::UI::Shell::ShellExecuteW;

    let operation: Vec<u16> = verb.encode_utf16().chain(std::iter::once(0)).collect();
    let file: Vec<u16> = target
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let directory: Vec<u16> = folder
        .map(|path| {
            path.as_os_str()
                .encode_wide()
                .chain(std::iter::once(0))
                .collect()
        })
        .unwrap_or_default();
    // SW_SHOWNORMAL = 1
    let result = unsafe {
        ShellExecuteW(
            std::ptr::null_mut(),
            operation.as_ptr(),
            file.as_ptr(),
            std::ptr::null(),
            if directory.is_empty() {
                std::ptr::null()
            } else {
                directory.as_ptr()
            },
            1,
        )
    };
    if result as isize > 32 {
        Ok(())
    } else {
        Err(format!(
            "Не удалось открыть файл через оболочку Windows (код {})",
            result as isize
        ))
    }
}

#[cfg(not(windows))]
#[allow(dead_code)]
fn shell_execute(_verb: &str, _target: &Path) -> Result<(), String> {
    Err("Эта операция поддерживается только в Windows.".to_owned())
}

#[cfg(not(windows))]
#[allow(dead_code)]
fn shell_execute_in(_verb: &str, _target: &Path, _folder: Option<&Path>) -> Result<(), String> {
    Err("Эта операция поддерживается только в Windows.".to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn packages_are_classified_by_extension() {
        assert_eq!(classify("Demo.MSI"), PackageKind::Msi);
        assert_eq!(classify("setup.exe"), PackageKind::Exe);
        assert_eq!(classify("app.msix"), PackageKind::AppInstaller);
        assert_eq!(classify("app.MSIXBUNDLE"), PackageKind::AppInstaller);
        assert_eq!(classify("sources.zip"), PackageKind::Archive);
        assert_eq!(classify("readme.txt"), PackageKind::Unknown);
        assert!(is_installable("setup.exe"));
        assert!(!is_installable("sources.zip"));
        assert!(!is_installable("readme.txt"));
    }

    #[test]
    fn missing_file_is_reported() {
        let err = launch(Path::new("нет-такого-файла.exe")).unwrap_err();
        assert!(err.contains("не найден"));
    }

    #[test]
    fn archives_are_not_installed() {
        let dir =
            std::env::temp_dir().join(format!("arc-installer-{}", crate::config::new_device_uid()));
        std::fs::create_dir_all(&dir).unwrap();
        let archive = dir.join("sources.zip");
        std::fs::write(&archive, b"PK").unwrap();
        // Обработчик может отсутствовать в тестовой среде — важно лишь, что клиент
        // не отказывает по типу файла и не запускает архив как программу.
        match launch(&archive) {
            Ok(Launched::Untracked) => {}
            Ok(Launched::Process(_)) => panic!("архив не должен запускаться как программа"),
            Err(message) => assert!(!message.contains("архив"), "{message}"),
        }
        assert!(open_file(&dir.join("нет.txt"))
            .unwrap_err()
            .contains("не найден"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn links_must_be_http() {
        assert!(open_url("file:///C:/Windows").is_err());
        assert!(open_url("javascript:alert(1)").is_err());
    }
}
