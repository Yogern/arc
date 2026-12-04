//! Состояние клиента, которое переживает перезапуск: принятие EULA, последний
//! экран, размер и положение окна, режим завершения работы.
//!
//! В Windows всё это хранится в реестре `HKCU\Software\ARC\Client` и читается
//! напрямую через Win32 API. На других системах (и в тестах) используется файл
//! `registry.json` в папке настроек — поведение клиента от этого не меняется.

#[cfg(not(windows))]
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};

/// Ветка реестра со значениями клиента.
pub const SUBKEY: &str = "Software\\ARC\\Client";
/// Ветка реестра целиком (удаляется при чистом выходе).
pub const ROOT_KEY: &str = "Software\\ARC";
/// Имя файла-заменителя реестра на других системах.
pub const FILE_NAME: &str = "registry.json";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct WindowGeometry {
    pub width: u32,
    pub height: u32,
    pub x: i32,
    pub y: i32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct State {
    pub eula_accepted: bool,
    pub eula_version: String,
    pub eula_accepted_at: String,
    pub last_screen: String,
    pub window: Option<WindowGeometry>,
    /// Чистый выход: после работы клиент удаляет всё, что создал, и самого себя.
    pub clean_exit: bool,
}

impl Default for State {
    fn default() -> Self {
        Self {
            eula_accepted: false,
            eula_version: String::new(),
            eula_accepted_at: String::new(),
            last_screen: String::new(),
            window: None,
            clean_exit: true,
        }
    }
}

impl State {
    /// Читает состояние (реестр Windows или файл на других системах).
    pub fn load(dir: &Path) -> Self {
        backend::load(dir)
    }

    /// Сохраняет состояние. Запись повторяется несколько раз: принятие EULA
    /// не должно потеряться из-за случайного сбоя.
    pub fn save(&self, dir: &Path) -> Result<(), String> {
        let mut last = String::new();
        for attempt in 0..3 {
            match backend::save(self, dir) {
                Ok(()) => return Ok(()),
                Err(message) => {
                    last = message;
                    if attempt < 2 {
                        std::thread::sleep(Duration::from_millis(60));
                    }
                }
            }
        }
        Err(last)
    }

    /// Удаляет всё сохранённое состояние (ветку реестра или файл).
    pub fn clear(dir: &Path) -> Result<(), String> {
        backend::clear(dir)
    }

    /// Принято ли соглашение именно этой версии.
    pub fn eula_ok(&self, version: &str) -> bool {
        self.eula_accepted && self.eula_version == version
    }

    /// Отмечает принятие соглашения текущей версии.
    pub fn accept_eula(&mut self, version: &str) {
        self.eula_accepted = true;
        self.eula_version = version.to_owned();
        self.eula_accepted_at = utc_now_iso();
    }
}

/// Текущее время в формате `ГГГГ-ММ-ДДTЧЧ:ММ:ССZ` (UTC).
pub fn utc_now_iso() -> String {
    let seconds = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|value| value.as_secs() as i64)
        .unwrap_or(0);
    let days = seconds.div_euclid(86_400);
    let time = seconds.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        time / 3600,
        (time % 3600) / 60,
        time % 60
    )
}

/// Дата по числу суток от 1 января 1970 года (алгоритм Говарда Хиннанта).
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

#[cfg(not(windows))]
mod backend {
    use super::*;

    pub fn load(dir: &Path) -> State {
        let Ok(text) = fs::read_to_string(dir.join(FILE_NAME)) else {
            return State::default();
        };
        serde_json::from_str(&text).unwrap_or_default()
    }

    pub fn save(state: &State, dir: &Path) -> Result<(), String> {
        fs::create_dir_all(dir)
            .map_err(|err| format!("Не удалось создать папку настроек: {err}"))?;
        let text = serde_json::to_string_pretty(state)
            .map_err(|err| format!("Не удалось подготовить состояние: {err}"))?;
        let tmp = dir.join(format!("{FILE_NAME}.tmp"));
        fs::write(&tmp, text).map_err(|err| format!("Не удалось записать состояние: {err}"))?;
        fs::rename(&tmp, dir.join(FILE_NAME))
            .map_err(|err| format!("Не удалось сохранить состояние: {err}"))
    }

    pub fn clear(dir: &Path) -> Result<(), String> {
        match fs::remove_file(dir.join(FILE_NAME)) {
            Ok(()) => Ok(()),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(err) => Err(format!("Не удалось удалить состояние: {err}")),
        }
    }
}

#[cfg(windows)]
mod backend {
    use super::*;
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS};
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegCreateKeyExW, RegDeleteTreeW, RegOpenKeyExW, RegQueryValueExW,
        RegSetValueExW, HKEY, HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_SET_VALUE, REG_DWORD, REG_SZ,
    };

    fn wide(text: &str) -> Vec<u16> {
        std::ffi::OsStr::new(text)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect()
    }

    fn open(path: &str) -> Option<HKEY> {
        let name = wide(path);
        let mut key: HKEY = std::ptr::null_mut();
        let code = unsafe {
            RegOpenKeyExW(
                HKEY_CURRENT_USER,
                name.as_ptr(),
                0,
                KEY_QUERY_VALUE,
                &mut key,
            )
        };
        if code == ERROR_SUCCESS {
            Some(key)
        } else {
            None
        }
    }

    fn create(path: &str) -> Result<HKEY, String> {
        let name = wide(path);
        let mut key: HKEY = std::ptr::null_mut();
        let mut disposition = 0u32;
        let code = unsafe {
            RegCreateKeyExW(
                HKEY_CURRENT_USER,
                name.as_ptr(),
                0,
                std::ptr::null(),
                0,
                KEY_SET_VALUE | KEY_QUERY_VALUE,
                std::ptr::null(),
                &mut key,
                &mut disposition,
            )
        };
        if code == ERROR_SUCCESS {
            Ok(key)
        } else {
            Err(format!(
                "Не удалось открыть ветку реестра HKCU\\{path} (код {code})"
            ))
        }
    }

    fn read_string(key: HKEY, name: &str) -> Option<String> {
        let name = wide(name);
        let mut kind = 0u32;
        let mut size = 0u32;
        let code = unsafe {
            RegQueryValueExW(
                key,
                name.as_ptr(),
                std::ptr::null(),
                &mut kind,
                std::ptr::null_mut(),
                &mut size,
            )
        };
        if code != ERROR_SUCCESS || kind != REG_SZ || size < 2 {
            return None;
        }
        let mut buffer = vec![0u16; (size as usize / 2) + 1];
        let mut bytes = (buffer.len() * 2) as u32;
        let code = unsafe {
            RegQueryValueExW(
                key,
                name.as_ptr(),
                std::ptr::null(),
                &mut kind,
                buffer.as_mut_ptr() as *mut u8,
                &mut bytes,
            )
        };
        if code != ERROR_SUCCESS {
            return None;
        }
        let len = buffer
            .iter()
            .position(|&unit| unit == 0)
            .unwrap_or(buffer.len());
        Some(String::from_utf16_lossy(&buffer[..len]))
    }

    fn read_dword(key: HKEY, name: &str) -> Option<u32> {
        let name = wide(name);
        let mut kind = 0u32;
        let mut value = 0u32;
        let mut bytes = 4u32;
        let code = unsafe {
            RegQueryValueExW(
                key,
                name.as_ptr(),
                std::ptr::null(),
                &mut kind,
                &mut value as *mut u32 as *mut u8,
                &mut bytes,
            )
        };
        if code == ERROR_SUCCESS && kind == REG_DWORD {
            Some(value)
        } else {
            None
        }
    }

    fn write_string(key: HKEY, name: &str, value: &str) -> Result<(), String> {
        let name = wide(name);
        let data = wide(value);
        let code = unsafe {
            RegSetValueExW(
                key,
                name.as_ptr(),
                0,
                REG_SZ,
                data.as_ptr() as *const u8,
                (data.len() * 2) as u32,
            )
        };
        if code == ERROR_SUCCESS {
            Ok(())
        } else {
            Err(format!(
                "Не удалось записать {name:?} в реестр (код {code})"
            ))
        }
    }

    fn write_dword(key: HKEY, name: &str, value: u32) -> Result<(), String> {
        let name = wide(name);
        let data = value.to_le_bytes();
        let code = unsafe { RegSetValueExW(key, name.as_ptr(), 0, REG_DWORD, data.as_ptr(), 4) };
        if code == ERROR_SUCCESS {
            Ok(())
        } else {
            Err(format!(
                "Не удалось записать {name:?} в реестр (код {code})"
            ))
        }
    }

    pub fn load(_dir: &Path) -> State {
        let Some(key) = open(SUBKEY) else {
            return State::default();
        };
        let state = State {
            eula_accepted: read_dword(key, "EulaAccepted").unwrap_or(0) == 1,
            eula_version: read_string(key, "EulaVersion").unwrap_or_default(),
            eula_accepted_at: read_string(key, "EulaAcceptedAt").unwrap_or_default(),
            last_screen: read_string(key, "LastScreen").unwrap_or_default(),
            window: match (
                read_dword(key, "WindowWidth"),
                read_dword(key, "WindowHeight"),
                read_dword(key, "WindowX"),
                read_dword(key, "WindowY"),
            ) {
                (Some(width), Some(height), Some(x), Some(y)) if width >= 320 && height >= 240 => {
                    Some(WindowGeometry {
                        width,
                        height,
                        x: x as i32,
                        y: y as i32,
                    })
                }
                _ => None,
            },
            clean_exit: read_dword(key, "CleanExit")
                .map(|value| value == 1)
                .unwrap_or(true),
        };
        unsafe { RegCloseKey(key) };
        state
    }

    pub fn save(state: &State, _dir: &Path) -> Result<(), String> {
        let key = create(SUBKEY)?;
        let result = (|| {
            write_dword(key, "EulaAccepted", u32::from(state.eula_accepted))?;
            write_string(key, "EulaVersion", &state.eula_version)?;
            write_string(key, "EulaAcceptedAt", &state.eula_accepted_at)?;
            write_string(key, "LastScreen", &state.last_screen)?;
            write_dword(key, "CleanExit", u32::from(state.clean_exit))?;
            if let Some(window) = state.window {
                write_dword(key, "WindowWidth", window.width)?;
                write_dword(key, "WindowHeight", window.height)?;
                write_dword(key, "WindowX", window.x as u32)?;
                write_dword(key, "WindowY", window.y as u32)?;
            }
            Ok(())
        })();
        unsafe { RegCloseKey(key) };
        result
    }

    pub fn clear(_dir: &Path) -> Result<(), String> {
        let name = wide(ROOT_KEY);
        let code = unsafe { RegDeleteTreeW(HKEY_CURRENT_USER, name.as_ptr()) };
        if code == ERROR_SUCCESS || code == ERROR_FILE_NOT_FOUND {
            Ok(())
        } else {
            Err(format!(
                "Не удалось удалить ветку реестра HKCU\\{ROOT_KEY} (код {code})"
            ))
        }
    }
}

/// Путь к файлу-заменителю реестра (для диагностики и тестов).
pub fn state_file(dir: &Path) -> PathBuf {
    dir.join(FILE_NAME)
}

#[cfg(test)]
mod tests {
    use super::*;

    // На Windows состояние хранится в реестре, и файловые тесты не собираются.
    #[cfg(not(windows))]
    use crate::config::new_device_uid;

    #[cfg(not(windows))]
    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("arc-state-{name}-{}", new_device_uid()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn default_state_requires_eula_and_cleans_up() {
        let state = State::default();
        assert!(!state.eula_ok("1.0"));
        assert!(state.clean_exit);
        assert!(state.window.is_none());
    }

    #[test]
    fn utc_timestamp_has_iso_shape() {
        let stamp = utc_now_iso();
        assert_eq!(stamp.len(), 20, "{stamp}");
        assert!(stamp.ends_with('Z'));
        assert_eq!(&stamp[4..5], "-");
        assert_eq!(&stamp[10..11], "T");
        let year: i64 = stamp[..4].parse().unwrap();
        assert!((2024..2100).contains(&year));
    }

    #[test]
    fn known_dates_are_converted_correctly() {
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(19_723), (2024, 1, 1));
        assert_eq!(civil_from_days(20_791), (2026, 12, 4));
        assert_eq!(civil_from_days(20_803), (2026, 12, 16));
    }

    #[cfg(not(windows))]
    mod file_backend {
        use super::*;

        #[test]
        fn state_round_trips_through_the_file() {
            let dir = temp_dir("roundtrip");
            let mut state = State::default();
            state.accept_eula("1.0");
            state.last_screen = "files".to_owned();
            state.window = Some(WindowGeometry {
                width: 1024,
                height: 700,
                x: -40,
                y: 12,
            });
            state.clean_exit = false;
            state.save(&dir).unwrap();
            let loaded = State::load(&dir);
            assert_eq!(loaded, state);
            assert!(loaded.eula_ok("1.0"));
            assert!(!loaded.eula_ok("2.0"));
            State::clear(&dir).unwrap();
            assert_eq!(State::load(&dir), State::default());
            State::clear(&dir).unwrap();
            let _ = std::fs::remove_dir_all(&dir);
        }

        #[test]
        fn broken_file_falls_back_to_defaults() {
            let dir = temp_dir("broken");
            std::fs::write(state_file(&dir), "{не json").unwrap();
            assert_eq!(State::load(&dir), State::default());
            // Отсутствующие поля берутся из значений по умолчанию.
            std::fs::write(state_file(&dir), r#"{"last_screen":"settings"}"#).unwrap();
            let state = State::load(&dir);
            assert_eq!(state.last_screen, "settings");
            assert!(state.clean_exit);
            assert!(!state.eula_accepted);
            let _ = std::fs::remove_dir_all(&dir);
        }

        #[test]
        fn save_creates_the_folder() {
            let dir = temp_dir("create").join("nested");
            State::default().save(&dir).unwrap();
            assert!(state_file(&dir).is_file());
            let _ = std::fs::remove_dir_all(dir.parent().unwrap());
        }
    }
}
