//! Ярлыки на рабочем столе.
//!
//! Ярлык создаётся через COM-интерфейс `IShellLinkW`: у него правильная рабочая
//! папка, описание и значок, а запуск ничем не отличается от двойного щелчка в
//! Проводнике. Для установщиков `.msi` ярлык запускает установку (`msiexec /i`).
//! Пути ко всем созданным ярлыкам записываются в `shortcuts.json`, чтобы при
//! чистом выходе удалить только то, что создал клиент.

use std::fs;
use std::path::{Path, PathBuf};

const MANIFEST: &str = "shortcuts.json";
const MAX_STEM: usize = 80;

/// Рабочий стол пользователя.
pub fn desktop_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        if let Some(path) = windows_desktop() {
            return Some(path);
        }
    }
    let profile = std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .filter(|value| !value.is_empty())?;
    Some(PathBuf::from(profile).join("Desktop"))
}

#[cfg(windows)]
fn windows_desktop() -> Option<PathBuf> {
    use windows::Win32::Foundation::HANDLE;
    use windows::Win32::System::Com::{CoTaskMemFree, CoUninitialize};
    use windows::Win32::UI::Shell::{FOLDERID_Desktop, SHGetKnownFolderPath, KF_FLAG_DEFAULT};
    unsafe {
        let initialized = windows::Win32::System::Com::CoInitializeEx(
            None,
            windows::Win32::System::Com::COINIT_APARTMENTTHREADED,
        )
        .is_ok();
        let result = SHGetKnownFolderPath(&FOLDERID_Desktop, KF_FLAG_DEFAULT, None::<&HANDLE>);
        let path = match result {
            Ok(pwstr) => {
                let text = pwstr.to_string().ok().filter(|value| !value.is_empty());
                CoTaskMemFree(Some(pwstr.0 as *const std::ffi::c_void));
                text.map(PathBuf::from)
            }
            Err(_) => None,
        };
        if initialized {
            CoUninitialize();
        }
        path
    }
}

/// Имя ярлыка без недопустимых символов Windows.
pub fn sanitize_stem(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|ch| match ch {
            '\\' | '/' | ':' | '*' | '?' | '"' | '<' | '>' | '|' => '_',
            ch if ch.is_control() => '_',
            ch => ch,
        })
        .collect();
    let trimmed = cleaned.trim().trim_matches('.').trim();
    if trimmed.is_empty() {
        return "Файл".to_owned();
    }
    trimmed.chars().take(MAX_STEM).collect()
}

/// Свободное имя файла ярлыка: «Имя.lnk», «Имя (2).lnk», «Имя (3).lnk»…
pub fn unique_path(dir: &Path, stem: &str, extension: &str) -> PathBuf {
    let first = dir.join(format!("{stem}.{extension}"));
    if !first.exists() {
        return first;
    }
    for index in 2..1000 {
        let candidate = dir.join(format!("{stem} ({index}).{extension}"));
        if !candidate.exists() {
            return candidate;
        }
    }
    dir.join(format!(
        "{stem} ({}).{extension}",
        crate::config::new_device_uid()
    ))
}

/// Создаёт ярлык на файл `path` и запоминает его в списке созданных клиентом.
pub fn create_for_file(
    path: &Path,
    name: &str,
    description: &str,
    config_dir: &Path,
) -> Result<PathBuf, String> {
    if !path.is_file() {
        return Err("Файл не найден: сначала скачайте его".to_owned());
    }
    let dir = desktop_dir().ok_or("Не удалось определить папку рабочего стола")?;
    create_in(&dir, path, name, description, config_dir)
}

/// Создаёт ярлык в указанной папке (используется в тестах и для особых случаев).
pub fn create_in(
    dir: &Path,
    path: &Path,
    name: &str,
    description: &str,
    config_dir: &Path,
) -> Result<PathBuf, String> {
    fs::create_dir_all(dir).map_err(|err| format!("Не удалось создать папку: {err}"))?;
    let link = unique_path(dir, &sanitize_stem(name), "lnk");
    let parent = path.parent().unwrap_or(dir);
    #[cfg(windows)]
    {
        if crate::installer::classify(&path.to_string_lossy()) == crate::installer::PackageKind::Msi
        {
            let system_root =
                std::env::var("SystemRoot").unwrap_or_else(|_| "C:\\Windows".to_owned());
            let msiexec = PathBuf::from(system_root)
                .join("System32")
                .join("msiexec.exe");
            let arguments = format!("/i \"{}\"", path.display());
            windows_link(&link, &msiexec, Some(&arguments), parent, description)?;
        } else {
            windows_link(&link, path, None, parent, description)?;
        }
    }
    #[cfg(not(windows))]
    {
        let _ = (description, parent);
        // На других системах ярлык — обычный файл-заглушка: он не запускает программу,
        // но позволяет проверить имена и учёт созданных ярлыков.
        fs::write(
            &link,
            format!(
                "[Desktop Entry]\nType=Application\nExec={}\n",
                path.display()
            ),
        )
        .map_err(|err| format!("Не удалось создать ярлык: {err}"))?;
    }
    record(config_dir, &link);
    Ok(link)
}

#[cfg(windows)]
fn windows_link(
    link: &Path,
    target: &Path,
    arguments: Option<&str>,
    working_dir: &Path,
    description: &str,
) -> Result<(), String> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use windows::core::{ComInterface, GUID, PCWSTR};
    use windows::Win32::Foundation::TRUE;
    use windows::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoUninitialize, IPersistFile, CLSCTX_INPROC_SERVER,
        COINIT_APARTMENTTHREADED,
    };
    use windows::Win32::UI::Shell::IShellLinkW;

    // CLSID_ShellLink: {00021401-0000-0000-C000-000000000046}
    const CLSID_SHELL_LINK: GUID = GUID::from_u128(0x00021401_0000_0000_c000_000000000046);

    fn wide(value: &OsStr) -> Vec<u16> {
        value.encode_wide().chain(std::iter::once(0)).collect()
    }

    let target_w = wide(target.as_os_str());
    let dir_w = wide(working_dir.as_os_str());
    let link_w = wide(link.as_os_str());
    let description_w = wide(OsStr::new(description));
    let arguments_w = arguments.map(|value| wide(OsStr::new(value)));

    fn fail(what: &str, err: windows::core::Error) -> String {
        format!("Не удалось {what}: {err}")
    }

    unsafe {
        let initialized = CoInitializeEx(None, COINIT_APARTMENTTHREADED).is_ok();
        let result = (|| -> Result<(), String> {
            let shell: IShellLinkW = CoCreateInstance(
                &CLSID_SHELL_LINK,
                None::<&windows::core::IUnknown>,
                CLSCTX_INPROC_SERVER,
            )
            .map_err(|err| fail("создать ярлык", err))?;
            shell
                .SetPath(PCWSTR(target_w.as_ptr()))
                .map_err(|err| fail("указать программу ярлыка", err))?;
            shell
                .SetWorkingDirectory(PCWSTR(dir_w.as_ptr()))
                .map_err(|err| fail("указать рабочую папку", err))?;
            shell
                .SetDescription(PCWSTR(description_w.as_ptr()))
                .map_err(|err| fail("задать описание ярлыка", err))?;
            if let Some(arguments) = arguments_w.as_ref() {
                shell
                    .SetArguments(PCWSTR(arguments.as_ptr()))
                    .map_err(|err| fail("задать параметры запуска", err))?;
            }
            let persist: IPersistFile = shell
                .cast()
                .map_err(|err| fail("подготовить сохранение", err))?;
            persist
                .Save(PCWSTR(link_w.as_ptr()), TRUE)
                .map_err(|err| fail("сохранить ярлык", err))?;
            Ok(())
        })();
        if initialized {
            CoUninitialize();
        }
        result
    }
}

/// Ярлыки, созданные клиентом (из `shortcuts.json`).
pub fn load_manifest(config_dir: &Path) -> Vec<PathBuf> {
    let Ok(text) = fs::read_to_string(config_dir.join(MANIFEST)) else {
        return Vec::new();
    };
    let Ok(paths) = serde_json::from_str::<Vec<String>>(&text) else {
        return Vec::new();
    };
    paths.into_iter().map(PathBuf::from).collect()
}

fn save_manifest(config_dir: &Path, paths: &[PathBuf]) -> Result<(), String> {
    fs::create_dir_all(config_dir)
        .map_err(|err| format!("Не удалось создать папку настроек: {err}"))?;
    let list: Vec<String> = paths
        .iter()
        .map(|path| path.to_string_lossy().into_owned())
        .collect();
    let text = serde_json::to_string_pretty(&list)
        .map_err(|err| format!("Не удалось подготовить список ярлыков: {err}"))?;
    fs::write(config_dir.join(MANIFEST), text)
        .map_err(|err| format!("Не удалось сохранить список ярлыков: {err}"))
}

/// Запоминает созданный ярлык.
pub fn record(config_dir: &Path, link: &Path) {
    let mut paths = load_manifest(config_dir);
    if paths.iter().any(|path| path == link) {
        return;
    }
    paths.push(link.to_path_buf());
    if let Err(message) = save_manifest(config_dir, &paths) {
        log::warn!("{message}");
    }
}

/// Удаляет ярлыки, созданные клиентом. Возвращает описания ошибок.
pub fn remove_all(config_dir: &Path) -> Vec<String> {
    let mut errors = Vec::new();
    for link in load_manifest(config_dir) {
        match fs::remove_file(&link) {
            Ok(()) => {}
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
            Err(err) => errors.push(format!("{}: {err}", link.display())),
        }
    }
    let _ = fs::remove_file(config_dir.join(MANIFEST));
    errors
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::new_device_uid;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("arc-shortcut-{name}-{}", new_device_uid()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn stems_are_sanitized() {
        assert_eq!(sanitize_stem("Мой файл: v2"), "Мой файл_ v2");
        assert_eq!(sanitize_stem("  ...  "), "Файл");
        assert_eq!(sanitize_stem("a/b\\c*d?e\"f<g>h|i"), "a_b_c_d_e_f_g_h_i");
        assert_eq!(sanitize_stem(&"я".repeat(200)).chars().count(), MAX_STEM);
    }

    #[test]
    fn existing_names_get_a_number() {
        let dir = temp_dir("unique");
        let first = unique_path(&dir, "Программа", "lnk");
        assert_eq!(first.file_name().unwrap(), "Программа.lnk");
        std::fs::write(&first, b"x").unwrap();
        assert_eq!(
            unique_path(&dir, "Программа", "lnk").file_name().unwrap(),
            "Программа (2).lnk"
        );
        std::fs::write(dir.join("Программа (2).lnk"), b"x").unwrap();
        assert_eq!(
            unique_path(&dir, "Программа", "lnk").file_name().unwrap(),
            "Программа (3).lnk"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn manifest_tracks_created_shortcuts() {
        let config = temp_dir("manifest-config");
        let desktop = temp_dir("manifest-desktop");
        let target = desktop.join("program.exe");
        std::fs::write(&target, b"MZ").unwrap();
        assert!(load_manifest(&config).is_empty());
        let first = create_in(&desktop, &target, "Программа", "Описание", &config).unwrap();
        let second = create_in(&desktop, &target, "Программа", "Описание", &config).unwrap();
        assert_ne!(first, second);
        assert_eq!(load_manifest(&config), vec![first.clone(), second.clone()]);
        // Повторная запись того же пути не дублируется.
        record(&config, &first);
        assert_eq!(load_manifest(&config).len(), 2);
        assert!(remove_all(&config).is_empty());
        assert!(!first.exists() && !second.exists());
        assert!(target.exists(), "исходный файл не должен удаляться");
        assert!(load_manifest(&config).is_empty());
        let _ = std::fs::remove_dir_all(&config);
        let _ = std::fs::remove_dir_all(&desktop);
    }

    #[test]
    fn missing_target_is_reported() {
        let config = temp_dir("missing-config");
        let err =
            create_for_file(Path::new("/нет/такого/файла.exe"), "X", "", &config).unwrap_err();
        assert!(err.contains("не найден"));
        let _ = std::fs::remove_dir_all(&config);
    }

    #[test]
    fn broken_manifest_is_ignored() {
        let config = temp_dir("broken");
        std::fs::write(config.join(MANIFEST), "{").unwrap();
        assert!(load_manifest(&config).is_empty());
        let _ = std::fs::remove_dir_all(&config);
    }
}
