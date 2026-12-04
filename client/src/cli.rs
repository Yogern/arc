//! Команды без окна: справка, состояние, подключение, каталог, файлы, загрузка,
//! обновление и очистка.
//!
//! Каждая команда заканчивается вердиктом: `[УСПЕХ] …` или `[ОШИБКА] …`, а при
//! ошибке добавляется `[ПОДСКАЗКА] …`. Графический интерфейс запускается, если
//! среди аргументов нет ни одной команды.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;

use crate::api::{Api, DownloadOutcome, CLIENT_VERSION};
use crate::cleanup;
use crate::config::{self, ClientConfig, ThemeChoice};
use crate::model::{
    format_bytes, format_registration_code, CatalogItem, RegisterRequest, SharedFile,
};
use crate::secret;
use crate::state::State;

const COMMANDS: &[&str] = &[
    "help",
    "--help",
    "-h",
    "?",
    "помощь",
    "version",
    "--version",
    "-V",
    "status",
    "privacy",
    "connect",
    "register",
    "assignments",
    "catalog",
    "download",
    "files",
    "upload",
    "get",
    "delete-file",
    "update",
    "heartbeat",
    "logout",
    "revoke",
    "clean",
];

/// Разобранные аргументы командной строки.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Options {
    pub command: String,
    pub positional: Vec<String>,
    pub server: Option<String>,
    pub name: Option<String>,
    pub dest: Option<String>,
    pub title: Option<String>,
    pub accept_consent: bool,
    pub private: bool,
    pub yes: bool,
}

fn next_value<'a>(iter: &mut std::slice::Iter<'a, String>, flag: &str) -> Result<&'a str, String> {
    iter.next()
        .map(String::as_str)
        .ok_or_else(|| format!("параметр {flag} требует значения"))
}

impl Options {
    pub fn parse(args: &[String]) -> Result<Self, String> {
        let mut options = Self {
            command: "help".to_owned(),
            ..Self::default()
        };
        let mut command_seen = false;
        let mut iter = args.iter();
        while let Some(arg) = iter.next() {
            match arg.as_str() {
                "--server" => options.server = Some(next_value(&mut iter, "--server")?.to_owned()),
                "--name" => options.name = Some(next_value(&mut iter, "--name")?.to_owned()),
                "--dest" => options.dest = Some(next_value(&mut iter, "--dest")?.to_owned()),
                "--title" => options.title = Some(next_value(&mut iter, "--title")?.to_owned()),
                "--accept-consent" => options.accept_consent = true,
                "--private" => options.private = true,
                "--yes" => options.yes = true,
                "--help" | "-h" | "--version" | "-V" => {
                    if command_seen {
                        return Err(format!(
                            "параметр {arg} указывается до команды: arc-client {arg}"
                        ));
                    }
                    options.command = arg.clone();
                    command_seen = true;
                }
                other if other.starts_with('-') => {
                    return Err(format!("неизвестный параметр {other}"))
                }
                other => {
                    if command_seen {
                        options.positional.push(other.to_owned());
                    } else {
                        options.command = other.to_owned();
                        command_seen = true;
                    }
                }
            }
        }
        Ok(options)
    }
}

/// Есть ли среди аргументов команда (нужно до подключения консоли).
pub fn wants_headless() -> bool {
    std::env::args()
        .skip(1)
        .any(|arg| COMMANDS.contains(&arg.as_str()))
}

/// Запускать ли клиент без окна.
pub fn is_headless(args: &[String]) -> bool {
    args.iter().any(|arg| COMMANDS.contains(&arg.as_str()))
}

/// Подключает консоль родительского процесса (для релизной сборки без окна).
pub fn attach_parent_console() {
    #[cfg(windows)]
    {
        use windows_sys::Win32::Foundation::{GENERIC_WRITE, INVALID_HANDLE_VALUE};
        use windows_sys::Win32::Storage::FileSystem::{
            CreateFileW, FILE_ATTRIBUTE_NORMAL, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
        };
        use windows_sys::Win32::System::Console::{
            AttachConsole, SetStdHandle, ATTACH_PARENT_PROCESS, STD_ERROR_HANDLE, STD_OUTPUT_HANDLE,
        };

        let name: Vec<u16> = "CONOUT$\0".encode_utf16().collect();
        // SAFETY: вызовы Win32 с корректными указателями; строки завершены нулём.
        unsafe {
            if AttachConsole(ATTACH_PARENT_PROCESS) == 0 {
                return;
            }
            let handle = CreateFileW(
                name.as_ptr(),
                GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                std::ptr::null(),
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                std::ptr::null_mut(),
            );
            if handle != INVALID_HANDLE_VALUE && !handle.is_null() {
                SetStdHandle(STD_OUTPUT_HANDLE, handle);
                SetStdHandle(STD_ERROR_HANDLE, handle);
            }
        }
    }
}

/// Строка вердикта: `[УСПЕХ] …` или `[ОШИБКА] …`.
pub fn verdict(ok: bool, message: &str) -> String {
    format!("[{}] {message}", if ok { "УСПЕХ" } else { "ОШИБКА" })
}

/// Строка подсказки.
pub fn hint(message: &str) -> String {
    format!("[ПОДСКАЗКА] {message}")
}

/// Команда, похожая на введённую (по началу или по вхождению).
pub fn suggest(input: &str) -> Option<&'static str> {
    let needle = input.trim().to_lowercase();
    if needle.is_empty() {
        return None;
    }
    COMMANDS
        .iter()
        .copied()
        .find(|command| command.starts_with(&needle))
        .or_else(|| {
            COMMANDS
                .iter()
                .copied()
                .find(|command| command.contains(&needle))
        })
}

/// Выполняет команду без окна. Вердикт печатается всегда.
pub fn run(args: &[String]) -> Result<(), String> {
    let options = match Options::parse(args) {
        Ok(options) => options,
        Err(message) => {
            println!(
                "{}",
                verdict(false, &format!("Команда не разобрана: {message}"))
            );
            println!("{}", hint("Введите arc-client help — список всех команд."));
            return Err(message);
        }
    };
    match execute(&options) {
        Ok(message) => {
            println!("{}", verdict(true, &message));
            Ok(())
        }
        Err(message) => {
            println!("{}", verdict(false, &message));
            println!("{}", hint("Введите arc-client help — список всех команд."));
            Err(message)
        }
    }
}

fn execute(options: &Options) -> Result<String, String> {
    let dir = config::config_dir();
    let mut config = ClientConfig::load(&dir);
    let portable = config::Portable::detect();
    let (server_url, server_source) = config::resolve_server_url(
        options.server.as_deref(),
        &portable.config.server_url,
        &config.server_url,
    );
    config.server_url = server_url;
    let args = &options.positional;

    match options.command.as_str() {
        "help" | "--help" | "-h" | "?" | "помощь" => {
            print_help();
            Ok("Справка показана.".to_owned())
        }
        "version" | "--version" | "-V" => {
            println!("arc-client {}", crate::VERSION);
            Ok(format!("Версия клиента: {}", crate::VERSION))
        }
        "status" => {
            print_status(&dir, &config, server_source, &portable);
            Ok("Состояние показано.".to_owned())
        }
        "privacy" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let info = api.privacy().map_err(|err| err.message)?;
            println!("Сервис: {}", info.service);
            println!("Адрес: {}", info.base_url);
            println!("Версия согласия: {}", info.consent_version);
            println!("Назначение: {}", info.purpose);
            println!("Передаётся:");
            for field in &info.collected_fields {
                println!("  + {field}");
            }
            println!("Не передаётся:");
            for field in &info.not_collected {
                println!("  - {field}");
            }
            println!(
                "Интервал отметок активности: {} с",
                info.heartbeat_interval_seconds
            );
            Ok("Сведения о сервисе получены.".to_owned())
        }
        "connect" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let name = guest_name(options, &config);
            let reply = api
                .register_guest(&config.device_uid, &name)
                .map_err(|err| err.message)?;
            secret::store_token(&dir, &reply.token)?;
            config.server_url = api.base_url().to_owned();
            config.heartbeat_interval_seconds = reply.heartbeat_interval_seconds.clamp(15, 3600);
            config.heartbeat_enabled = true;
            config.save(&dir)?;
            println!("Устройство: {}", reply.device_id);
            println!("Токен сохранён в {}", dir.display());
            Ok("Устройство подключено как гость — код не нужен.".to_owned())
        }
        "register" => {
            let code = args
                .first()
                .ok_or("Укажите код: arc-client register ABCD-EFGH-IJKL --accept-consent")?;
            let api = api_for(options.server.as_deref(), &config)?;
            let privacy = api.privacy().map_err(|err| err.message)?;
            if !options.accept_consent {
                println!("Сервис: {}", privacy.service);
                println!("Назначение: {}", privacy.purpose);
                println!("Передаётся: {}", privacy.collected_fields.join(", "));
                return Err(
                    "Регистрация передаёт перечисленные сведения. Подтвердите согласие флагом --accept-consent."
                        .to_owned(),
                );
            }
            let name = options
                .name
                .clone()
                .unwrap_or_else(|| config.device_name.clone());
            let request = RegisterRequest {
                code: format_registration_code(code),
                device_uid: config.device_uid.clone(),
                name: name.chars().take(100).collect(),
                client_version: CLIENT_VERSION.to_owned(),
                consent: true,
                consent_version: privacy.consent_version.clone(),
            };
            let reply = api.register(&request).map_err(|err| err.message)?;
            secret::store_token(&dir, &reply.token)?;
            config.server_url = api.base_url().to_owned();
            config.device_name = request.name.clone();
            config.consent_version = privacy.consent_version;
            config.heartbeat_interval_seconds = reply.heartbeat_interval_seconds.clamp(15, 3600);
            config.heartbeat_enabled = true;
            config.save(&dir)?;
            println!("Устройство: {}", reply.device_id);
            if server_source.locked() {
                println!(
                    "Адрес сервера задан файлом {} — он главнее сохранённых настроек.",
                    portable
                        .path
                        .as_deref()
                        .map(|path| path.display().to_string())
                        .unwrap_or_else(|| config::PORTABLE_FILE_NAME.to_owned())
                );
            }
            Ok("Устройство привязано к аккаунту.".to_owned())
        }
        "assignments" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let token = require_token(&dir)?;
            let items = api.assignments(&token).map_err(|err| err.message)?;
            print_items("Назначенные приложения", &items);
            Ok(format!("Назначенных приложений: {}", items.len()))
        }
        "catalog" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let items = api.catalog().map_err(|err| err.message)?;
            print_items("Каталог", &items);
            Ok(format!("Приложений в каталоге: {}", items.len()))
        }
        "download" => {
            let slug = args
                .first()
                .ok_or("Укажите приложение: arc-client download <slug> [версия]")?;
            let wanted = args.get(1).map(String::as_str);
            let api = api_for(options.server.as_deref(), &config)?;
            let token = secret::load_token(&dir).ok().flatten();
            let item = api
                .catalog()
                .map_err(|err| err.message)?
                .into_iter()
                .find(|item| item.slug == *slug)
                .ok_or_else(|| format!("Приложение «{slug}» не найдено в каталоге"))?;
            let version = match wanted {
                Some(value) => item
                    .versions
                    .iter()
                    .find(|version| version.version == value)
                    .ok_or_else(|| format!("У приложения «{slug}» нет версии {value}"))?,
                None => item
                    .latest
                    .as_ref()
                    .ok_or("У приложения нет опубликованной версии")?,
            };
            let file = version
                .file
                .as_ref()
                .ok_or("У этой версии нет файла для Windows")?;
            let dest_dir = options
                .dest
                .clone()
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from(&config.download_dir));
            let cancel = AtomicBool::new(false);
            println!("Загрузка: {} v{}", item.name, version.version);
            let outcome = api
                .download_file(
                    file,
                    &dest_dir,
                    token.as_deref(),
                    &mut progress_line("Скачано"),
                    &cancel,
                )
                .map_err(|err| err.to_string())?;
            println!();
            if matches!(outcome, DownloadOutcome::Cached(_)) {
                println!("Файл уже был на диске и прошёл проверку контрольной суммы.");
            }
            if let Some(token) = token.as_deref() {
                let _ = api.install_event(
                    token,
                    &version.id,
                    crate::model::InstallStatus::Downloaded,
                    "файл загружен из командной строки",
                );
                let _ = api.install_event(
                    token,
                    &version.id,
                    crate::model::InstallStatus::Verified,
                    "контрольная сумма SHA-256 совпала",
                );
            }
            println!("Файл: {}", outcome.path().display());
            println!("Установка не запускается автоматически: откройте файл вручную.");
            Ok(format!(
                "Файл скачан и проверен: {}",
                outcome.path().display()
            ))
        }
        "files" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let token = ensure_token(&dir, &config, &api)?;
            let items = api.files(Some(&token)).map_err(|err| err.message)?;
            print_files(&items);
            Ok(format!("Файлов на сервере: {}", items.len()))
        }
        "upload" => {
            let path = args
                .first()
                .ok_or("Укажите файл: arc-client upload <путь> [--title <текст>] [--private]")?;
            let path = PathBuf::from(path);
            if !path.is_file() {
                return Err(format!("Файл не найден: {}", path.display()));
            }
            let api = api_for(options.server.as_deref(), &config)?;
            let token = ensure_token(&dir, &config, &api)?;
            let title = options.title.clone().unwrap_or_else(|| file_name(&path));
            let cancel = AtomicBool::new(false);
            println!("Отправка: {}", path.display());
            let file = api
                .upload_file(
                    &token,
                    &path,
                    &title,
                    !options.private,
                    &mut progress_line("Отправлено"),
                    &cancel,
                )
                .map_err(|err| err.to_string())?;
            println!();
            println!("Файл: {}", file.filename);
            println!("Размер: {}", format_bytes(file.size));
            println!("Ссылка: {}", file.download_url);
            Ok(format!("Файл отправлен: {}", file.download_url))
        }
        "get" => {
            let id = args
                .first()
                .ok_or("Укажите идентификатор: arc-client get <id>")?;
            let api = api_for(options.server.as_deref(), &config)?;
            let token = ensure_token(&dir, &config, &api)?;
            let file = api
                .files(Some(&token))
                .map_err(|err| err.message)?
                .into_iter()
                .find(|file| file.id == *id)
                .ok_or_else(|| format!("Файл {id} не найден"))?;
            let dest_dir = options
                .dest
                .clone()
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from(&config.download_dir));
            let cancel = AtomicBool::new(false);
            println!("Загрузка: {}", file.filename);
            let outcome = api
                .download_file(
                    &file.file_info(),
                    &dest_dir,
                    Some(&token),
                    &mut progress_line("Скачано"),
                    &cancel,
                )
                .map_err(|err| err.to_string())?;
            println!();
            Ok(format!(
                "Файл скачан и проверен: {}",
                outcome.path().display()
            ))
        }
        "delete-file" => {
            let id = args
                .first()
                .ok_or("Укажите идентификатор: arc-client delete-file <id>")?;
            let api = api_for(options.server.as_deref(), &config)?;
            let token = require_token(&dir)?;
            api.delete_file(&token, id).map_err(|err| err.message)?;
            Ok(format!("Файл {id} удалён с сервера."))
        }
        "update" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let latest = api.client_latest().map_err(|err| err.message)?;
            let Some(version) = latest.version.filter(|_| latest.available) else {
                println!("Установлена версия {}", crate::VERSION);
                return Ok("Обновлений нет: установлена последняя версия.".to_owned());
            };
            let file = version
                .file
                .as_ref()
                .ok_or("У обновления нет файла для скачивания")?;
            if !crate::model::is_newer(&version.version, crate::VERSION) {
                return Ok(format!(
                    "Обновлений нет: установлена версия {} (на сервере {}).",
                    crate::VERSION,
                    version.version
                ));
            }
            let exe = std::env::current_exe()
                .map_err(|err| format!("Не удалось определить путь программы: {err}"))?;
            let staged = crate::update::staging_path(&exe);
            let cancel = AtomicBool::new(false);
            println!("Обновление до версии {}", version.version);
            let outcome = api
                .download_to_path(
                    file,
                    staged.clone(),
                    false,
                    None,
                    &mut progress_line("Скачано"),
                    &cancel,
                )
                .map_err(|err| err.to_string())?;
            println!();
            crate::update::validate(outcome.path())?;
            crate::update::install(outcome.path(), &exe)?;
            println!("Новая версия запустится сразу после закрытия этой.");
            Ok(format!("Обновление {} установлено.", version.version))
        }
        "heartbeat" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let token = require_token(&dir)?;
            let reply = api.heartbeat(&token).map_err(|err| err.message)?;
            println!(
                "heartbeat_enabled={}, интервал {} с",
                reply.heartbeat_enabled, reply.heartbeat_interval_seconds
            );
            Ok("Отметка активности принята.".to_owned())
        }
        "logout" => {
            secret::clear_token(&dir)?;
            Ok("Токен удалён с компьютера; регистрация на сервере сохранена.".to_owned())
        }
        "revoke" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let token = require_token(&dir)?;
            api.revoke(&token).map_err(|err| err.message)?;
            secret::clear_token(&dir)?;
            Ok("Регистрация устройства отозвана, токен удалён.".to_owned())
        }
        "clean" => {
            if !options.yes {
                return Err(
                    "Команда удалит программу, настройки, ярлыки и скачанные файлы. Подтвердите флагом --yes."
                        .to_owned(),
                );
            }
            let api = api_for(options.server.as_deref(), &config).ok();
            let token = secret::load_token(&dir).ok().flatten();
            let own_files = match (&api, &token) {
                (Some(api), Some(token)) => api
                    .files(Some(token))
                    .unwrap_or_default()
                    .into_iter()
                    .filter(|file| file.mine)
                    .map(|file| file.id)
                    .collect(),
                _ => Vec::new(),
            };
            let context = cleanup::context(&dir, &config, token, own_files);
            let plan = cleanup::build_plan(&context);
            println!("Будет удалено:");
            for item in &plan.items {
                println!("  - {} ({})", item.title, item.detail);
            }
            let report = cleanup::execute(&context, &plan);
            for line in &report.removed {
                println!("  удалено: {line}");
            }
            for line in &report.deferred {
                println!("  удалит помощник после закрытия: {line}");
            }
            for line in &report.failed {
                println!("  не удалось: {line}");
            }
            if let Some(message) = &report.helper_error {
                println!("  помощник: {message}");
            }
            if report.has_problems() {
                return Err("Не всё удалось удалить — см. список выше.".to_owned());
            }
            Ok("Всё, что создал клиент, удалено; программа закроется.".to_owned())
        }
        other => {
            let mut message = format!("Неизвестная команда «{other}».");
            if let Some(command) = suggest(other) {
                message.push_str(&format!(" Возможно, имелась в виду: {command}."));
            }
            Err(message)
        }
    }
}

fn file_name(path: &Path) -> String {
    path.file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_else(|| "file".to_owned())
}

/// Имя для гостевой регистрации: передаётся только если пользователь задал его сам.
fn guest_name(options: &Options, config: &ClientConfig) -> String {
    if let Some(name) = &options.name {
        return name.chars().take(100).collect();
    }
    if config.device_name == config::default_device_name() {
        String::new()
    } else {
        config.device_name.clone()
    }
}

/// Прогресс в одной строке: шаг 10 %.
fn progress_line(label: &'static str) -> impl FnMut(u64, u64) {
    let mut last_step = -1i64;
    move |done: u64, total: u64| {
        if total == 0 {
            return;
        }
        let step = (done * 10 / total) as i64;
        if step != last_step {
            last_step = step;
            print!(
                "\r  {label}: {:>3}%  {} из {}",
                step * 10,
                format_bytes(done),
                format_bytes(total)
            );
            let _ = std::io::stdout().flush();
        }
    }
}

fn api_for(server: Option<&str>, config: &ClientConfig) -> Result<Api, String> {
    let base = server
        .map(str::to_owned)
        .unwrap_or_else(|| config.server_url.clone());
    if base.trim().is_empty() {
        return Err("Адрес сервера не задан: используйте --server <адрес>".to_owned());
    }
    Api::new(&base).map_err(|err| err.message)
}

fn require_token(dir: &Path) -> Result<String, String> {
    secret::load_token(dir).ok().flatten().ok_or_else(|| {
        "Устройство не подключено: выполните arc-client connect (гость) или arc-client register <код>"
            .to_owned()
    })
}

/// Возвращает сохранённый токен, а если его нет — подключает устройство как гость.
fn ensure_token(dir: &Path, config: &ClientConfig, api: &Api) -> Result<String, String> {
    if let Some(token) = secret::load_token(dir).ok().flatten() {
        return Ok(token);
    }
    let reply = api
        .register_guest(&config.device_uid, &guest_name(&Options::default(), config))
        .map_err(|err| err.message)?;
    secret::store_token(dir, &reply.token)?;
    println!(
        "{}",
        hint("Устройство подключено как гость — код не нужен.")
    );
    Ok(reply.token)
}

fn print_items(title: &str, items: &[CatalogItem]) {
    println!("{title}: {}", items.len());
    for item in items {
        let version = item
            .latest
            .as_ref()
            .map(|version| {
                let size = version
                    .file
                    .as_ref()
                    .map(|file| format_bytes(file.size))
                    .unwrap_or_else(|| "без файла".to_owned());
                format!(
                    "v{} ({size}, версий: {})",
                    version.version,
                    item.versions.len()
                )
            })
            .unwrap_or_else(|| "нет версии".to_owned());
        println!("  {:<28} {:<34} {}", item.slug, version, item.name);
    }
}

fn print_files(items: &[SharedFile]) {
    println!("Файлы: {}", items.len());
    for file in items {
        let access = if file.public {
            "общий"
        } else {
            "закрытый"
        };
        let own = if file.mine { ", мой" } else { "" };
        println!(
            "  {:<36} {:<12} {:<16} {}{}",
            file.id,
            format_bytes(file.size),
            access,
            file.display_name(),
            own
        );
    }
}

fn print_status(
    dir: &Path,
    config: &ClientConfig,
    server_source: config::ServerSource,
    portable: &config::Portable,
) {
    let token = secret::load_token(dir).ok().flatten();
    let state = State::load(dir);
    println!("ARC Client {}", crate::VERSION);
    println!("Настройки:  {}", dir.display());
    println!(
        "Сервер:     {}",
        if config.server_url.is_empty() {
            "не задан"
        } else {
            &config.server_url
        }
    );
    println!("Источник:   {}", server_source.label());
    if let Some(path) = &portable.path {
        println!("Файл:       {}", path.display());
    }
    if let Some(warning) = &portable.warning {
        println!("Внимание:   {warning}");
    }
    println!("Устройство: {}", config.device_name);
    println!(
        "Токен:      {}",
        if token.is_some() {
            "есть"
        } else {
            "нет (гостевой доступ будет получен автоматически)"
        }
    );
    println!("Загрузки:   {}", config.download_dir);
    println!(
        "Тема:       {}",
        match config.theme {
            ThemeChoice::System => "системная",
            ThemeChoice::Light => "светлая",
            ThemeChoice::Dark => "тёмная",
        }
    );
    println!(
        "Heartbeat:  {}",
        if config.heartbeat_enabled {
            format!("включён, {} с", config.heartbeat_interval_seconds)
        } else {
            "выключен".to_owned()
        }
    );
    println!(
        "Соглашение: {}",
        if state.eula_accepted {
            format!(
                "принято (версия {}), {}",
                state.eula_version, state.eula_accepted_at
            )
        } else {
            "ещё не принято".to_owned()
        }
    );
    println!(
        "Последний экран: {}",
        if state.last_screen.is_empty() {
            "не сохранён"
        } else {
            &state.last_screen
        }
    );
    println!(
        "Чистый выход: {}",
        if state.clean_exit {
            "включён — при завершении клиент удалит всё, что создал"
        } else {
            "выключен — программа и файлы остаются"
        }
    );
}

fn print_help() {
    println!(
        "ARC Client {version} — клиент ARC для Windows.

Запуск без аргументов открывает окно приложения. Каждая команда заканчивается
вердиктом [УСПЕХ] или [ОШИБКА]; при ошибке выводится [ПОДСКАЗКА].

Команды:
  help, --help, -h, ?        эта справка
  version, --version, -V     версия клиента
  status                     настройки, сервер, согласие, режим выхода
  privacy                    сведения о передаваемых данных
  connect                    подключиться как гость (код не нужен)
  register <код>             привязать устройство к аккаунту по коду
  assignments                назначенные приложения
  catalog                    опубликованный каталог
  download <slug> [версия]   скачать и проверить файл (установка не запускается)
  files                      список общих файлов
  upload <файл>              отправить любой файл и получить ссылку
  get <id>                   скачать общий файл по идентификатору
  delete-file <id>           удалить свой файл с сервера
  update                     скачать и установить обновление клиента
  heartbeat                  отправить одну отметку активности
  logout                     удалить токен с компьютера
  revoke                     отозвать регистрацию на сервере
  clean --yes                удалить всё, что создал клиент, и саму программу

Параметры:
  --server <адрес>           адрес сервера (перекрывает сохранённый)
  --name <имя>               имя устройства при подключении
  --dest <папка>             папка для загрузки файла
  --title <текст>            название отправляемого файла
  --private                  отправить файл закрытым (не виден другим)
  --accept-consent           подтвердить согласие при регистрации по коду
  --yes                      подтвердить удаление в команде clean

Адрес сервера берётся по убыванию приоритета: из --server, из файла arc-client.json
рядом с программой, из сохранённых настроек, затем по умолчанию ({default}).",
        version = crate::VERSION,
        default = config::DEFAULT_SERVER_URL
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(values: &[&str]) -> Vec<String> {
        values.iter().map(|value| (*value).to_owned()).collect()
    }

    #[test]
    fn headless_detection_uses_known_commands() {
        assert!(is_headless(&args(&["--help"])));
        assert!(is_headless(&args(&["status"])));
        assert!(is_headless(&args(&["files"])));
        assert!(is_headless(&args(&["upload", "report.pdf"])));
        assert!(is_headless(&args(&[
            "--server",
            "https://arc.example.org",
            "catalog"
        ])));
        assert!(!is_headless(&[]));
        assert!(!is_headless(&args(&[
            "--server",
            "https://arc.example.org"
        ])));
    }

    #[test]
    fn options_are_parsed_in_any_order() {
        let options = Options::parse(&args(&[
            "download",
            "demo",
            "1.0",
            "--server",
            "https://arc.example.org",
            "--dest",
            "/tmp/arc",
        ]))
        .unwrap();
        assert_eq!(options.command, "download");
        assert_eq!(
            options.positional,
            vec!["demo".to_owned(), "1.0".to_owned()]
        );
        assert_eq!(options.server.as_deref(), Some("https://arc.example.org"));
        assert_eq!(options.dest.as_deref(), Some("/tmp/arc"));
        assert!(!options.accept_consent);
    }

    #[test]
    fn upload_flags_are_parsed() {
        let options = Options::parse(&args(&[
            "upload",
            "C:\\docs\\report.pdf",
            "--title",
            "Отчёт",
            "--private",
        ]))
        .unwrap();
        assert_eq!(options.command, "upload");
        assert_eq!(options.title.as_deref(), Some("Отчёт"));
        assert!(options.private);
        let options = Options::parse(&args(&["clean", "--yes"])).unwrap();
        assert!(options.yes);
    }

    #[test]
    fn flags_without_values_and_unknown_flags_are_errors() {
        assert!(Options::parse(&args(&["register", "--server"])).is_err());
        assert!(Options::parse(&args(&["upload", "--title"])).is_err());
        assert!(Options::parse(&args(&["--bogus"])).is_err());
        assert!(Options::parse(&args(&["status", "--help"])).is_err());
    }

    #[test]
    fn help_and_version_flags_are_commands() {
        for flag in ["--help", "-h", "--version", "-V"] {
            let options = Options::parse(&args(&[flag])).unwrap();
            assert_eq!(options.command, flag);
        }
        let options =
            Options::parse(&args(&["--server", "https://arc.example.org", "--help"])).unwrap();
        assert_eq!(options.command, "--help");
        assert_eq!(options.server.as_deref(), Some("https://arc.example.org"));
    }

    #[test]
    fn empty_arguments_show_help() {
        assert_eq!(Options::parse(&[]).unwrap().command, "help");
        assert_eq!(
            Options::parse(&args(&["--accept-consent"]))
                .unwrap()
                .command,
            "help"
        );
    }

    #[test]
    fn verdicts_are_explicit() {
        assert_eq!(verdict(true, "Готово"), "[УСПЕХ] Готово");
        assert_eq!(verdict(false, "Сбой"), "[ОШИБКА] Сбой");
        assert_eq!(hint("Введите help"), "[ПОДСКАЗКА] Введите help");
    }

    #[test]
    fn unknown_commands_get_a_suggestion() {
        assert_eq!(suggest("down"), Some("download"));
        assert_eq!(suggest("upl"), Some("upload"));
        assert_eq!(suggest("file"), Some("files"));
        assert_eq!(suggest(""), None);
        assert_eq!(suggest("zzz"), None);
    }

    #[test]
    fn progress_line_ignores_unknown_total() {
        let mut progress = progress_line("Скачано");
        progress(0, 0);
        progress(5, 10);
        progress(10, 10);
    }
}
