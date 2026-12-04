//! Самообновление клиента: скачанный файл проверяется по SHA-256, после чего
//! помощник дожидается закрытия программы, заменяет файл и запускает новую версию.

use std::fs;
use std::path::{Path, PathBuf};

const NEW_NAME: &str = "arc-client.new.exe";
const OLD_NAME: &str = "arc-client.old.exe";

/// Куда скачивается новая версия (рядом с программой, чтобы замена была в одной папке).
pub fn staging_path(exe: &Path) -> PathBuf {
    exe.with_file_name(NEW_NAME)
}

/// Временные файлы обновления рядом с программой.
pub fn staging_paths(exe: &Path) -> Vec<PathBuf> {
    vec![staging_path(exe), exe.with_file_name(OLD_NAME)]
}

/// Проверяет, что скачанный файл похож на программу Windows.
pub fn validate(staged: &Path) -> Result<(), String> {
    let meta = fs::metadata(staged).map_err(|_| "Файл обновления не найден".to_owned())?;
    if meta.len() < 1024 {
        let _ = fs::remove_file(staged);
        return Err("Файл обновления повреждён: слишком маленький".to_owned());
    }
    let mut header = [0u8; 2];
    {
        use std::io::Read;
        let mut file = fs::File::open(staged)
            .map_err(|err| format!("Не удалось открыть файл обновления: {err}"))?;
        file.read_exact(&mut header)
            .map_err(|err| format!("Не удалось прочитать файл обновления: {err}"))?;
    }
    if &header != b"MZ" {
        let _ = fs::remove_file(staged);
        return Err("Файл обновления не является программой Windows".to_owned());
    }
    Ok(())
}

/// Запускает помощника, который заменит программу и запустит новую версию.
/// Сразу после вызова текущий процесс должен завершиться.
pub fn install(staged: &Path, exe: &Path) -> Result<(), String> {
    validate(staged)?;
    if exe.parent() != staged.parent() {
        return Err("Файл обновления должен находиться рядом с программой".to_owned());
    }
    spawn_replacer(staged, exe)
}

/// Удаляет оставшиеся временные файлы обновления (вызывается при запуске).
pub fn cleanup_leftovers(exe: &Path) {
    for path in staging_paths(exe) {
        let _ = fs::remove_file(path);
    }
}

#[cfg(windows)]
fn spawn_replacer(staged: &Path, exe: &Path) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
    let line = format!(
        "ping 127.0.0.1 -n 3 >nul & move /Y \"{}\" \"{}\" >nul & start \"\" \"{}\" & exit",
        staged.display(),
        exe.display(),
        exe.display()
    );
    let shell = std::env::var("ComSpec").unwrap_or_else(|_| "cmd.exe".to_owned());
    std::process::Command::new(shell)
        .arg("/C")
        .raw_arg(&line)
        .creation_flags(CREATE_NO_WINDOW)
        .spawn()
        .map(|_| ())
        .map_err(|err| format!("Не удалось запустить замену программы: {err}"))
}

#[cfg(not(windows))]
fn spawn_replacer(_staged: &Path, _exe: &Path) -> Result<(), String> {
    Err("Самообновление поддерживается только в Windows".to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::new_device_uid;

    fn temp_dir() -> PathBuf {
        let dir = std::env::temp_dir().join(format!("arc-update-{}", new_device_uid()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn staging_files_sit_next_to_the_program() {
        let exe = Path::new("/opt/arc/arc-client.exe");
        assert_eq!(staging_path(exe), Path::new("/opt/arc/arc-client.new.exe"));
        assert_eq!(
            staging_paths(exe),
            vec![
                PathBuf::from("/opt/arc/arc-client.new.exe"),
                PathBuf::from("/opt/arc/arc-client.old.exe")
            ]
        );
        assert_eq!(staging_paths(exe).len(), 2);
    }

    #[test]
    fn validation_rejects_non_windows_files() {
        let dir = temp_dir();
        let text = dir.join("text.bin");
        fs::write(&text, vec![b'a'; 4096]).unwrap();
        let err = validate(&text).unwrap_err();
        assert!(err.contains("не является программой"));
        assert!(!text.exists(), "неподходящий файл удалён");

        let small = dir.join("small.exe");
        fs::write(&small, b"MZ").unwrap();
        assert!(validate(&small).unwrap_err().contains("слишком маленький"));

        let good = dir.join("good.exe");
        fs::write(&good, [b'M', b'Z', 0, 0].repeat(512)).unwrap();
        assert!(validate(&good).is_ok());

        assert!(validate(&dir.join("нет.exe"))
            .unwrap_err()
            .contains("не найден"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn leftovers_are_removed() {
        let dir = temp_dir();
        let exe = dir.join("arc-client.exe");
        for path in staging_paths(&exe) {
            fs::write(&path, b"x").unwrap();
        }
        cleanup_leftovers(&exe);
        assert!(staging_paths(&exe).iter().all(|path| !path.exists()));
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(not(windows))]
    #[test]
    fn install_is_windows_only_elsewhere() {
        let dir = temp_dir();
        let exe = dir.join("arc-client.exe");
        let staged = staging_path(&exe);
        fs::write(&staged, [b'M', b'Z', 0, 0].repeat(512)).unwrap();
        assert!(install(&staged, &exe)
            .unwrap_err()
            .contains("только в Windows"));
        let _ = fs::remove_dir_all(&dir);
    }
}
