//! Системные диалоги выбора файла: «Открыть» для отправки и «Сохранить как…»
//! для скачивания в выбранное пользователем место.

use std::path::PathBuf;

#[cfg(windows)]
const BUFFER: usize = 4096;

/// Диалог выбора существующего файла. `None` — пользователь нажал «Отмена».
pub fn pick_file(title: &str) -> Option<PathBuf> {
    #[cfg(windows)]
    {
        windows_dialog(title, false, "")
    }
    #[cfg(not(windows))]
    {
        let _ = title;
        None
    }
}

/// Диалог сохранения: возвращает полный путь, включая выбранное имя файла.
pub fn pick_save_path(title: &str, suggested: &str) -> Option<PathBuf> {
    #[cfg(windows)]
    {
        windows_dialog(title, true, suggested)
    }
    #[cfg(not(windows))]
    {
        let _ = (title, suggested);
        None
    }
}

/// Диалог выбора папки (для папки загрузок). `None` — пользователь нажал «Отмена».
pub fn pick_folder(title: &str) -> Option<PathBuf> {
    #[cfg(windows)]
    {
        windows_folder(title)
    }
    #[cfg(not(windows))]
    {
        let _ = title;
        None
    }
}

#[cfg(windows)]
fn windows_folder(title: &str) -> Option<PathBuf> {
    use std::os::windows::ffi::OsStrExt;
    use windows::core::{GUID, PCWSTR};
    use windows::Win32::Foundation::HWND;
    use windows::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_INPROC_SERVER,
        COINIT_APARTMENTTHREADED,
    };
    use windows::Win32::UI::Shell::{
        IFileDialog, FILEOPENDIALOGOPTIONS, FOS_FORCEFILESYSTEM, FOS_NOCHANGEDIR,
        FOS_PATHMUSTEXIST, FOS_PICKFOLDERS, SIGDN_FILESYSPATH,
    };

    fn wide(text: &str) -> Vec<u16> {
        std::ffi::OsStr::new(text)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect()
    }

    // CLSID_FileOpenDialog: {DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}
    const CLSID_FILE_OPEN_DIALOG: GUID = GUID::from_u128(0xdc1c5a9c_e88a_4dde_a5a1_60f82a20aef7);

    let title_w = wide(title);
    unsafe {
        let initialized = CoInitializeEx(None, COINIT_APARTMENTTHREADED).is_ok();
        let result = (|| {
            let dialog: IFileDialog = CoCreateInstance(
                &CLSID_FILE_OPEN_DIALOG,
                None::<&windows::core::IUnknown>,
                CLSCTX_INPROC_SERVER,
            )
            .ok()?;
            dialog.SetTitle(PCWSTR(title_w.as_ptr())).ok()?;
            let options = FILEOPENDIALOGOPTIONS(
                FOS_PICKFOLDERS.0 | FOS_FORCEFILESYSTEM.0 | FOS_PATHMUSTEXIST.0 | FOS_NOCHANGEDIR.0,
            );
            dialog.SetOptions(options).ok()?;
            // Родительского окна нет: диалог открывается в отдельном потоке.
            dialog.Show(HWND(0)).ok()?;
            let item = dialog.GetResult().ok()?;
            let name = item.GetDisplayName(SIGDN_FILESYSPATH).ok()?;
            let text = name.to_string().ok();
            CoTaskMemFree(Some(name.0 as *const std::ffi::c_void));
            text.map(PathBuf::from).filter(|path| path.is_dir())
        })();
        if initialized {
            CoUninitialize();
        }
        result
    }
}

#[cfg(windows)]
fn windows_dialog(title: &str, save: bool, suggested: &str) -> Option<PathBuf> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::UI::Controls::Dialogs::{
        GetOpenFileNameW, GetSaveFileNameW, OFN_FILEMUSTEXIST, OFN_NOCHANGEDIR,
        OFN_OVERWRITEPROMPT, OFN_PATHMUSTEXIST, OPENFILENAMEW,
    };

    fn wide(text: &str) -> Vec<u16> {
        std::ffi::OsStr::new(text)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect()
    }

    // Фильтр «Все файлы»: передавать можно любой файл любого вида.
    let mut filter = wide("Все файлы (*.*)");
    filter.extend(wide("*.*"));
    filter.push(0);
    let title_w = wide(title);
    let suggested_w = wide(suggested);
    let mut file_buffer = vec![0u16; BUFFER];
    if !suggested.is_empty() && suggested_w.len() < BUFFER {
        file_buffer[..suggested_w.len()].copy_from_slice(&suggested_w);
    }

    let mut options: OPENFILENAMEW = unsafe { std::mem::zeroed() };
    options.lStructSize = std::mem::size_of::<OPENFILENAMEW>() as u32;
    options.lpstrFilter = filter.as_ptr();
    options.lpstrFile = file_buffer.as_mut_ptr();
    options.nMaxFile = BUFFER as u32;
    options.lpstrTitle = title_w.as_ptr();
    options.Flags = if save {
        OFN_OVERWRITEPROMPT | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR
    } else {
        OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR
    };

    let accepted = unsafe {
        if save {
            GetSaveFileNameW(&mut options) != 0
        } else {
            GetOpenFileNameW(&mut options) != 0
        }
    };
    if !accepted {
        return None;
    }
    let len = file_buffer
        .iter()
        .position(|&unit| unit == 0)
        .unwrap_or(file_buffer.len());
    if len == 0 {
        return None;
    }
    let path = PathBuf::from(String::from_utf16_lossy(&file_buffer[..len]));
    if path.is_file() || save {
        Some(path)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dialogs_do_not_panic_without_a_window() {
        // На системах без диалогов возвращается `None`; на Windows тест не
        // открывает окно и не блокирует выполнение.
        if cfg!(not(windows)) {
            assert!(pick_file("Выберите файл").is_none());
            assert!(pick_save_path("Сохранить как", "file.bin").is_none());
            assert!(pick_folder("Выберите папку").is_none());
        }
    }
}
