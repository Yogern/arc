//! Чистый выход: удаление всего, что создал клиент, и самого клиента.
//!
//! Перед удалением пользователь видит список пунктов и может снять галочки.
//! Файлы, которые пользователь сохранил вне папки клиента, и программы,
//! установленные им из скачанных установщиков, никогда не затрагиваются.

use std::fs;
use std::path::{Path, PathBuf};

use crate::api::Api;
use crate::model::format_bytes;
use crate::state::State;

const DOWNLOADS: &str = "downloads.json";

#[derive(Debug, Clone)]
pub struct Context {
    /// Файл запущенной программы.
    pub exe: PathBuf,
    /// Файл `arc-client.json` рядом с программой (если есть).
    pub portable: Option<PathBuf>,
    /// Папка настроек клиента (`%APPDATA%\ARC`).
    pub config_dir: PathBuf,
    /// Папка, в которую клиент скачивает файлы.
    pub download_dir: PathBuf,
    /// Папка загрузок по умолчанию (её клиент считает своей).
    pub default_download_dir: PathBuf,
    /// Ярлыки, созданные клиентом.
    pub shortcuts: Vec<PathBuf>,
    /// Файлы, скачанные клиентом.
    pub downloads: Vec<PathBuf>,
    /// Адрес сервера и токен устройства (для очистки на сервере).
    pub server_url: String,
    pub token: Option<String>,
    /// Идентификаторы файлов, отправленных этим устройством.
    pub own_files: Vec<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Program,
    Settings,
    Registry,
    Shortcuts,
    Downloads,
    Server,
}

#[derive(Debug, Clone)]
pub struct Item {
    pub kind: Kind,
    pub title: String,
    pub detail: String,
    pub selected: bool,
    /// Пункт нельзя снять: без него режим «Чистый выход» теряет смысл.
    pub locked: bool,
}

#[derive(Debug, Clone)]
pub struct Plan {
    pub items: Vec<Item>,
}

impl Plan {
    pub fn selected(&self, kind: Kind) -> bool {
        self.items
            .iter()
            .any(|item| item.kind == kind && item.selected)
    }
}

#[derive(Debug, Clone, Default)]
pub struct Report {
    /// Что уже удалено.
    pub removed: Vec<String>,
    /// Что удалить не удалось и почему.
    pub failed: Vec<String>,
    /// Что удалит помощник сразу после закрытия программы.
    pub deferred: Vec<String>,
    /// Ошибка запуска помощника (если он не запущен, программа останется на диске).
    pub helper_error: Option<String>,
}

impl Report {
    pub fn has_problems(&self) -> bool {
        !self.failed.is_empty() || self.helper_error.is_some()
    }
}

/// Список того, что будет удалено.
pub fn build_plan(ctx: &Context) -> Plan {
    let mut items = Vec::new();
    let mut program = format!("{}", ctx.exe.display());
    if let Some(portable) = &ctx.portable {
        program.push_str(&format!(", {}", portable.display()));
    }
    items.push(Item {
        kind: Kind::Program,
        title: "Программа и её файлы".to_owned(),
        detail: program,
        selected: true,
        locked: true,
    });
    items.push(Item {
        kind: Kind::Settings,
        title: "Папка настроек и токен устройства".to_owned(),
        detail: ctx.config_dir.display().to_string(),
        selected: true,
        locked: false,
    });
    items.push(Item {
        kind: Kind::Registry,
        title: if cfg!(windows) {
            "Ветка реестра HKCU\\Software\\ARC (соглашение, последний экран, размер окна)"
                .to_owned()
        } else {
            "Сохранённое состояние клиента (соглашение, последний экран, размер окна)".to_owned()
        },
        detail: String::new(),
        selected: true,
        locked: false,
    });
    if !ctx.shortcuts.is_empty() {
        items.push(Item {
            kind: Kind::Shortcuts,
            title: "Ярлыки на рабочем столе".to_owned(),
            detail: format!("{} шт.", ctx.shortcuts.len()),
            selected: true,
            locked: false,
        });
    }
    let existing: Vec<&PathBuf> = ctx
        .downloads
        .iter()
        .filter(|path| path.exists() || part_path(path).exists())
        .collect();
    if !existing.is_empty() {
        let size: u64 = existing
            .iter()
            .filter_map(|path| fs::metadata(path).ok())
            .map(|meta| meta.len())
            .sum();
        items.push(Item {
            kind: Kind::Downloads,
            title: "Скачанные клиентом файлы".to_owned(),
            detail: format!("{} шт., {}", existing.len(), format_bytes(size)),
            selected: true,
            locked: false,
        });
    }
    if ctx.token.is_some() {
        items.push(Item {
            kind: Kind::Server,
            title: "Регистрация устройства и отправленные файлы на сервере".to_owned(),
            detail: if ctx.own_files.is_empty() {
                "отправленных файлов нет".to_owned()
            } else {
                format!("файлов: {}", ctx.own_files.len())
            },
            selected: true,
            locked: false,
        });
    }
    Plan { items }
}

fn part_path(path: &Path) -> PathBuf {
    let mut name = path.file_name().unwrap_or_default().to_os_string();
    name.push(".part");
    path.with_file_name(name)
}

/// Выполняет план. Всё, что не занято процессом, удаляется сразу; файл
/// запущенной программы удаляет помощник, дожидаясь закрытия процесса.
/// Поэтому после вызова программа должна завершиться.
pub fn execute(ctx: &Context, plan: &Plan) -> Report {
    let mut report = Report::default();

    if plan.selected(Kind::Server) {
        clean_server(ctx, &mut report);
    }
    if plan.selected(Kind::Shortcuts) {
        let errors = crate::shortcut::remove_all(&ctx.config_dir);
        if errors.is_empty() {
            report.removed.push("Ярлыки на рабочем столе".to_owned());
        } else {
            report.failed.extend(errors);
        }
    }
    if plan.selected(Kind::Downloads) {
        remove_downloads(ctx, &mut report);
    }
    if plan.selected(Kind::Registry) {
        match State::clear(&ctx.config_dir) {
            Ok(()) => report.removed.push("Записи реестра".to_owned()),
            Err(message) => report.failed.push(message),
        }
    }

    let mut files = Vec::new();
    let mut dirs = Vec::new();
    if plan.selected(Kind::Settings) {
        dirs.push(ctx.config_dir.clone());
    }
    if plan.selected(Kind::Program) {
        files.push(ctx.exe.clone());
        if let Some(portable) = &ctx.portable {
            files.push(portable.clone());
        }
        for leftover in crate::update::staging_paths(&ctx.exe) {
            files.push(leftover);
        }
    }

    // Сначала удаляем сразу всё, что не держит работающий процесс. Файл
    // запущенной программы (и папку, которую она держит) удаляет помощник:
    // он дожидается завершения клиента и повторяет удаление несколько раз.
    let mut locked_files = Vec::new();
    let mut locked_dirs = Vec::new();
    for dir in &dirs {
        match fs::remove_dir_all(dir) {
            Ok(()) => report.removed.push(format!("Папка {}", dir.display())),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
            Err(_) => locked_dirs.push(dir.clone()),
        }
    }
    for file in &files {
        match fs::remove_file(file) {
            Ok(()) => report.removed.push(format!("Файл {}", file.display())),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
            Err(_) => locked_files.push(file.clone()),
        }
    }
    if !locked_files.is_empty() {
        report.deferred.push("Файл программы".to_owned());
    }
    if !locked_dirs.is_empty() {
        report.deferred.push("Папка настроек".to_owned());
    }
    if !locked_files.is_empty() || !locked_dirs.is_empty() {
        if let Err(message) = spawn_helper(&locked_files, &locked_dirs) {
            if cfg!(windows) {
                report.helper_error = Some(message);
            } else {
                // На других системах помощника нет: пробуем ещё раз и сообщаем
                // о том, что удалить не удалось.
                for dir in &locked_dirs {
                    remove_dir(dir, &mut report);
                }
                for file in &locked_files {
                    remove_file(file, &mut report);
                }
            }
        }
    }
    report
}

fn remove_file(path: &Path, report: &mut Report) {
    match fs::remove_file(path) {
        Ok(()) => report.removed.push(format!("Файл {}", path.display())),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(err) => report.failed.push(format!("{}: {err}", path.display())),
    }
}

fn remove_dir(path: &Path, report: &mut Report) {
    match fs::remove_dir_all(path) {
        Ok(()) => report.removed.push(format!("Папка {}", path.display())),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(err) => report.failed.push(format!("{}: {err}", path.display())),
    }
}

fn remove_downloads(ctx: &Context, report: &mut Report) {
    let mut removed = 0usize;
    for path in &ctx.downloads {
        for candidate in [path.clone(), part_path(path)] {
            match fs::remove_file(&candidate) {
                Ok(()) => removed += 1,
                Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
                Err(err) => report
                    .failed
                    .push(format!("{}: {err}", candidate.display())),
            }
        }
    }
    // Папку загрузок удаляем целиком, только если она своя (по умолчанию)
    // или уже пуста. Папку, выбранную пользователем, не трогаем.
    let is_own = same_dir(&ctx.download_dir, &ctx.default_download_dir)
        || ctx.download_dir.starts_with(&ctx.default_download_dir);
    let empty = fs::read_dir(&ctx.download_dir)
        .map(|mut entries| entries.next().is_none())
        .unwrap_or(false);
    if is_own || empty {
        match fs::remove_dir_all(&ctx.download_dir) {
            Ok(()) => report
                .removed
                .push(format!("Папка загрузок {}", ctx.download_dir.display())),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
            Err(err) => report
                .failed
                .push(format!("{}: {err}", ctx.download_dir.display())),
        }
    } else if removed > 0 {
        report
            .removed
            .push(format!("Скачанные файлы: {removed} шт."));
    }
}

fn same_dir(left: &Path, right: &Path) -> bool {
    if left == right {
        return true;
    }
    match (fs::canonicalize(left), fs::canonicalize(right)) {
        (Ok(left), Ok(right)) => left == right,
        _ => false,
    }
}

fn clean_server(ctx: &Context, report: &mut Report) {
    let Some(token) = ctx.token.as_deref() else {
        return;
    };
    if ctx.server_url.trim().is_empty() {
        return;
    }
    let api = match Api::with_timeouts(&ctx.server_url, 3, 5) {
        Ok(api) => api,
        Err(err) => {
            report.failed.push(format!("Сервер: {}", err.message));
            return;
        }
    };
    let mut problems = Vec::new();
    for id in &ctx.own_files {
        match api.delete_file(token, id) {
            Ok(()) => {}
            Err(err) if err.status == Some(404) || err.unauthorized() => {}
            Err(err) => problems.push(format!("файл {id}: {}", err.message)),
        }
    }
    match api.revoke(token) {
        Ok(()) => {}
        Err(err) if err.unauthorized() => {}
        Err(err) => problems.push(format!("регистрация устройства: {}", err.message)),
    }
    if problems.is_empty() {
        report
            .removed
            .push("Регистрация устройства и отправленные файлы на сервере".to_owned());
    } else {
        report.failed.extend(problems);
    }
}

/// Запускает помощника, который дожидается завершения клиента и удаляет файлы.
/// Возвращает `Ok(())`, если помощник запущен.
fn spawn_helper(files: &[PathBuf], dirs: &[PathBuf]) -> Result<(), String> {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
        // Пауза даёт клиенту закрыться; команды повторяются на случай, если
        // антивирус или проводник ненадолго удержали файл.
        let mut line = String::from("ping 127.0.0.1 -n 3 >nul");
        for _ in 0..3 {
            for dir in dirs {
                line.push_str(&format!(" & rmdir /s /q \"{}\"", dir.display()));
            }
            for file in files {
                line.push_str(&format!(" & del /f /q \"{}\"", file.display()));
            }
            line.push_str(" & ping 127.0.0.1 -n 2 >nul");
        }
        line.push_str(" & exit");
        let shell = std::env::var("ComSpec").unwrap_or_else(|_| "cmd.exe".to_owned());
        std::process::Command::new(shell)
            .arg("/C")
            .raw_arg(&line)
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map(|_| ())
            .map_err(|err| format!("Не удалось запустить помощник удаления: {err}"))
    }
    #[cfg(not(windows))]
    {
        let _ = (files, dirs);
        Err("Помощник удаления работает только в Windows".to_owned())
    }
}

/// Файлы, скачанные клиентом (из `downloads.json`).
pub fn load_downloads(config_dir: &Path) -> Vec<PathBuf> {
    let Ok(text) = fs::read_to_string(config_dir.join(DOWNLOADS)) else {
        return Vec::new();
    };
    serde_json::from_str::<Vec<String>>(&text)
        .unwrap_or_default()
        .into_iter()
        .map(PathBuf::from)
        .collect()
}

/// Запоминает скачанный файл, чтобы при чистом выходе удалить именно его.
pub fn record_download(config_dir: &Path, path: &Path) {
    let mut paths = load_downloads(config_dir);
    if paths.iter().any(|known| known == path) {
        return;
    }
    paths.push(path.to_path_buf());
    if let Err(err) = fs::create_dir_all(config_dir) {
        log::warn!("не удалось создать папку настроек: {err}");
        return;
    }
    let list: Vec<String> = paths
        .iter()
        .map(|path| path.to_string_lossy().into_owned())
        .collect();
    match serde_json::to_string_pretty(&list) {
        Ok(text) => {
            if let Err(err) = fs::write(config_dir.join(DOWNLOADS), text) {
                log::warn!("не удалось сохранить список загрузок: {err}");
            }
        }
        Err(err) => log::warn!("не удалось подготовить список загрузок: {err}"),
    }
}

/// Собирает контекст из текущих настроек клиента.
pub fn context(
    config_dir: &Path,
    config: &crate::config::ClientConfig,
    token: Option<String>,
    own_files: Vec<String>,
) -> Context {
    let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("arc-client.exe"));
    let portable = crate::config::exe_dir()
        .map(|dir| dir.join(crate::config::PORTABLE_FILE_NAME))
        .filter(|path| path.is_file());
    Context {
        exe,
        portable,
        config_dir: config_dir.to_path_buf(),
        download_dir: PathBuf::from(&config.download_dir),
        default_download_dir: crate::config::default_download_dir(),
        shortcuts: crate::shortcut::load_manifest(config_dir),
        downloads: load_downloads(config_dir),
        server_url: config.server_url.clone(),
        token,
        own_files,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::new_device_uid;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("arc-cleanup-{name}-{}", new_device_uid()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn context(root: &Path) -> Context {
        let config_dir = root.join("config");
        let download_dir = root.join("downloads");
        fs::create_dir_all(&config_dir).unwrap();
        fs::create_dir_all(&download_dir).unwrap();
        let exe = root.join("program").join("arc-client.exe");
        fs::create_dir_all(exe.parent().unwrap()).unwrap();
        fs::write(&exe, b"MZ").unwrap();
        let portable = exe.with_file_name("arc-client.json");
        fs::write(&portable, b"{}").unwrap();
        let user_file = root.join("user").join("важный.txt");
        fs::create_dir_all(user_file.parent().unwrap()).unwrap();
        fs::write(&user_file, "важно".as_bytes()).unwrap();
        Context {
            exe,
            portable: Some(portable),
            config_dir,
            download_dir,
            default_download_dir: root.join("downloads"),
            shortcuts: Vec::new(),
            downloads: Vec::new(),
            server_url: String::new(),
            token: None,
            own_files: Vec::new(),
        }
    }

    #[test]
    fn plan_lists_everything_and_locks_the_program() {
        let root = temp_dir("plan");
        let mut ctx = context(&root);
        ctx.downloads.push(ctx.download_dir.join("setup.exe"));
        fs::write(&ctx.downloads[0], b"x").unwrap();
        ctx.shortcuts.push(root.join("Desktop").join("setup.lnk"));
        let plan = build_plan(&ctx);
        let kinds: Vec<Kind> = plan.items.iter().map(|item| item.kind).collect();
        assert_eq!(
            kinds,
            vec![
                Kind::Program,
                Kind::Settings,
                Kind::Registry,
                Kind::Shortcuts,
                Kind::Downloads
            ]
        );
        assert!(plan.items[0].locked && plan.items[0].selected);
        assert!(plan.selected(Kind::Downloads));
        assert!(!plan.selected(Kind::Server));
        // В плане нет пункта, который нельзя снять, кроме программы.
        assert_eq!(plan.items.iter().filter(|item| item.locked).count(), 1);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn clean_exit_removes_everything_the_client_created() {
        let root = temp_dir("execute");
        let mut ctx = context(&root);
        let downloaded = ctx.download_dir.join("setup.exe");
        fs::write(&downloaded, b"installer").unwrap();
        fs::write(downloaded.with_file_name("setup.exe.part"), b"part").unwrap();
        ctx.downloads.push(downloaded);
        let desktop = root.join("Desktop");
        let link = crate::shortcut::create_in(
            &desktop,
            &ctx.downloads[0],
            "Программа",
            "Описание",
            &ctx.config_dir,
        )
        .unwrap();
        ctx.shortcuts = crate::shortcut::load_manifest(&ctx.config_dir);
        let mut state = State::default();
        state.accept_eula("1.0");
        state.save(&ctx.config_dir).unwrap();

        let plan = build_plan(&ctx);
        let report = execute(&ctx, &plan);
        assert!(!report.has_problems(), "{:?}", report);
        assert!(!ctx.exe.exists(), "программа удалена");
        assert!(!ctx.portable.as_ref().unwrap().exists());
        assert!(!ctx.config_dir.exists(), "папка настроек удалена");
        assert!(!ctx.download_dir.exists(), "папка загрузок удалена");
        assert!(!link.exists(), "ярлык удалён");
        assert!(root.join("user").join("важный.txt").exists());
        assert_eq!(State::load(&root.join("config")), State::default());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn unchecked_items_are_kept() {
        let root = temp_dir("keep");
        let mut ctx = context(&root);
        let downloaded = ctx.download_dir.join("setup.exe");
        fs::write(&downloaded, b"installer").unwrap();
        ctx.downloads.push(downloaded.clone());
        let mut plan = build_plan(&ctx);
        for item in &mut plan.items {
            if item.kind == Kind::Downloads {
                item.selected = false;
            }
        }
        let report = execute(&ctx, &plan);
        assert!(!report.has_problems());
        assert!(
            downloaded.exists(),
            "скачанный файл оставлен по выбору пользователя"
        );
        assert!(!ctx.exe.exists());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn user_chosen_download_folder_keeps_foreign_files() {
        let root = temp_dir("foreign");
        let mut ctx = context(&root);
        let custom = root.join("Мои программы");
        fs::create_dir_all(&custom).unwrap();
        let foreign = custom.join("чужой.txt");
        fs::write(&foreign, "не трогать".as_bytes()).unwrap();
        let downloaded = custom.join("setup.exe");
        fs::write(&downloaded, b"installer").unwrap();
        ctx.download_dir = custom.clone();
        ctx.downloads.push(downloaded.clone());
        let plan = build_plan(&ctx);
        let report = execute(&ctx, &plan);
        assert!(!report.has_problems(), "{:?}", report);
        assert!(!downloaded.exists(), "скачанный клиентом файл удалён");
        assert!(foreign.exists(), "чужой файл не тронут");
        assert!(custom.is_dir(), "папка пользователя не удалена");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn downloads_manifest_round_trips() {
        let config = temp_dir("manifest");
        let path = PathBuf::from("C:\\Users\\Тест\\Downloads\\ARC\\файл.bin");
        record_download(&config, &path);
        record_download(&config, &path);
        assert_eq!(load_downloads(&config), vec![path]);
        let _ = fs::remove_dir_all(&config);
    }

    #[test]
    fn part_files_are_named_correctly() {
        assert_eq!(
            part_path(Path::new("/tmp/arc/setup.exe")),
            PathBuf::from("/tmp/arc/setup.exe.part")
        );
    }
}
