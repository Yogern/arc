//! Хранение токена устройства.
//!
//! В Windows токен шифруется DPAPI (ключ текущего пользователя Windows) и лежит
//! в `%APPDATA%\ARC\token.bin`. На других системах — файл с правами `0600`
//! (этот режим нужен только для сборки и проверок вне Windows).

use std::fs;
use std::path::Path;

const FILE_NAME: &str = "token.bin";

pub fn store_token(dir: &Path, token: &str) -> Result<(), String> {
    if token.is_empty() {
        return Err("Пустой токен".to_owned());
    }
    fs::create_dir_all(dir).map_err(|err| format!("Не удалось создать папку настроек: {err}"))?;
    let blob = protect(token.as_bytes())?;
    let tmp = dir.join(format!("{FILE_NAME}.tmp"));
    fs::write(&tmp, &blob).map_err(|err| format!("Не удалось сохранить токен: {err}"))?;
    restrict_permissions(&tmp);
    fs::rename(&tmp, dir.join(FILE_NAME))
        .map_err(|err| format!("Не удалось сохранить токен: {err}"))
}

pub fn load_token(dir: &Path) -> Result<Option<String>, String> {
    let path = dir.join(FILE_NAME);
    if !path.exists() {
        return Ok(None);
    }
    let blob = fs::read(&path).map_err(|err| format!("Не удалось прочитать токен: {err}"))?;
    let plain = unprotect(&blob)?;
    let token = String::from_utf8(plain).map_err(|_| "Токен повреждён".to_owned())?;
    if token.trim().is_empty() {
        return Ok(None);
    }
    Ok(Some(token))
}

pub fn clear_token(dir: &Path) -> Result<(), String> {
    match fs::remove_file(dir.join(FILE_NAME)) {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(err) => Err(format!("Не удалось удалить токен: {err}")),
    }
}

fn restrict_permissions(path: &Path) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
    }
    #[cfg(not(unix))]
    {
        let _ = path;
    }
}

#[cfg(windows)]
fn protect(data: &[u8]) -> Result<Vec<u8>, String> {
    dpapi::protect(data)
}

#[cfg(windows)]
fn unprotect(blob: &[u8]) -> Result<Vec<u8>, String> {
    dpapi::unprotect(blob)
}

#[cfg(not(windows))]
fn protect(data: &[u8]) -> Result<Vec<u8>, String> {
    Ok(data.to_vec())
}

#[cfg(not(windows))]
fn unprotect(blob: &[u8]) -> Result<Vec<u8>, String> {
    Ok(blob.to_vec())
}

#[cfg(windows)]
mod dpapi {
    use std::ptr;

    use windows_sys::Win32::Security::Cryptography::{
        CryptProtectData, CryptUnprotectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
    };
    use windows_sys::Win32::System::Memory::LocalFree;

    /// Шифрует данные ключом текущего пользователя Windows (DPAPI).
    pub fn protect(data: &[u8]) -> Result<Vec<u8>, String> {
        let input = CRYPT_INTEGER_BLOB {
            cbData: data.len() as u32,
            pbData: data.as_ptr() as *mut u8,
        };
        let mut output = CRYPT_INTEGER_BLOB {
            cbData: 0,
            pbData: ptr::null_mut(),
        };
        let ok = unsafe {
            CryptProtectData(
                &input,
                ptr::null(),
                ptr::null(),
                ptr::null(),
                ptr::null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut output,
            )
        };
        if ok == 0 {
            return Err("Не удалось зашифровать токен (DPAPI)".to_owned());
        }
        Ok(copy_and_free(&mut output))
    }

    /// Расшифровывает данные, зашифрованные `protect`.
    pub fn unprotect(blob: &[u8]) -> Result<Vec<u8>, String> {
        let input = CRYPT_INTEGER_BLOB {
            cbData: blob.len() as u32,
            pbData: blob.as_ptr() as *mut u8,
        };
        let mut output = CRYPT_INTEGER_BLOB {
            cbData: 0,
            pbData: ptr::null_mut(),
        };
        let ok = unsafe {
            CryptUnprotectData(
                &input,
                ptr::null_mut(),
                ptr::null(),
                ptr::null(),
                ptr::null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut output,
            )
        };
        if ok == 0 {
            return Err(
                "Не удалось расшифровать токен: он создан другим пользователем Windows".to_owned(),
            );
        }
        Ok(copy_and_free(&mut output))
    }

    fn copy_and_free(blob: &mut CRYPT_INTEGER_BLOB) -> Vec<u8> {
        if blob.pbData.is_null() || blob.cbData == 0 {
            return Vec::new();
        }
        let data =
            unsafe { std::slice::from_raw_parts(blob.pbData, blob.cbData as usize) }.to_vec();
        unsafe { LocalFree(blob.pbData as _) };
        blob.pbData = ptr::null_mut();
        blob.cbData = 0;
        data
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::new_device_uid;
    use std::env;

    #[test]
    fn token_round_trips_and_can_be_cleared() {
        let dir = env::temp_dir().join(format!("arc-secret-{}", new_device_uid()));
        assert_eq!(load_token(&dir).unwrap(), None);
        store_token(&dir, "секретный-токен-123").unwrap();
        assert_eq!(
            load_token(&dir).unwrap().as_deref(),
            Some("секретный-токен-123")
        );
        clear_token(&dir).unwrap();
        assert_eq!(load_token(&dir).unwrap(), None);
        clear_token(&dir).unwrap();
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn empty_token_is_rejected() {
        let dir = env::temp_dir().join(format!("arc-secret-{}", new_device_uid()));
        assert!(store_token(&dir, "").is_err());
        let _ = fs::remove_dir_all(&dir);
    }
}
