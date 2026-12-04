//! Команды без окна: справка, состояние, регистрация, список, загрузка, отзыв.
//!
//! Графический интерфейс запускается, если среди аргументов нет ни одной команды.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;

use crate::api::{Api, DownloadOutcome, CLIENT_VERSION};
use crate::config::{self, ClientConfig, ThemeChoice};
use crate::model::{
    format_bytes, format_registration_code, CatalogItem, InstallStatus, RegisterRequest,
};
use crate::secret;

const COMMANDS: &[&str] = &[
    "help",
    "--help",
    "-h",
    "version",
    "--version",
    "-V",
    "status",
    "privacy",
    "register",
    "assignments",
    "catalog",
    "download",
    "heartbeat",
    "logout",
    "revoke",
];

/// Разобранные аргументы командной строки.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Options {
    pub command: String,
    pub positional: Vec<String>,
    pub server: Option<String>,
    pub name: Option<String>,
    pub dest: Option<String>,
    pub accept_consent: bool,
}

fn next_value<'a>(iter: &mut std::slice::Iter<'a, String>, flag: &str) -> Result<&'a str, String> {
    iter.next()
        .map(String::as_str)
        .ok_or_else(|| format!("Параметр {flag} требует значения"))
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
                "--accept-consent" => options.accept_consent = true,
                "--help" | "-h" | "--version" | "-V" => {
                    if command_seen {
                        return Err(format!(
                            "Параметр {arg} указывается до команды: arc-client {arg}"
                        ));
                    }
                    options.command = arg.clone();
                    command_seen = true;
                }
                other if other.starts_with('-') => {
                    return Err(format!("Неизвестный параметр: {other}"))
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

/// Выполняет команду без окна.
pub fn run(args: &[String]) -> Result<(), String> {
    let options = Options::parse(args)?;
    let dir = config::config_dir();
    let mut config = ClientConfig::load(&dir);
    let portable = config::Portable::detect();
    let (server_url, server_source) = config::resolve_server_url(
        options.server.as_deref(),
        &portable.config.server_url,
        &config.server_url,
    );
    config.server_url = server_url;

    match options.command.as_str() {
        "help" | "--help" | "-h" => {
            print_help();
            Ok(())
        }
        "version" | "--version" | "-V" => {
            println!("arc-client {}", crate::VERSION);
            Ok(())
        }
        "status" => {
            print_status(&dir, &config, server_source, &portable);
            Ok(())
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
            Ok(())
        }
        "register" => {
            let code = options
                .positional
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
            println!("Устройство зарегистрировано: {}", reply.device_id);
            println!("Токен сохранён в {}", dir.display());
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
            Ok(())
        }
        "assignments" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let token = require_token(&dir)?;
            let items = api.assignments(&token).map_err(|err| err.message)?;
            print_items("Назначенные приложения", &items);
            Ok(())
        }
        "catalog" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let items = api.catalog().map_err(|err| err.message)?;
            print_items("Каталог", &items);
            Ok(())
        }
        "download" => {
            let slug = options
                .positional
                .first()
                .ok_or("Укажите приложение: arc-client download <slug>")?;
            let api = api_for(options.server.as_deref(), &config)?;
            let token = secret::load_token(&dir).ok().flatten();
            let mut items: Vec<CatalogItem> = Vec::new();
            if let Some(token) = token.as_deref() {
                if let Ok(list) = api.assignments(token) {
                    items = list;
                }
            }
            if items.is_empty() {
                items = api.catalog().map_err(|err| err.message)?;
            }
            let item = items
                .iter()
                .find(|item| item.slug == *slug)
                .ok_or_else(|| format!("Приложение «{slug}» не найдено"))?;
            let version = item
                .latest
                .as_ref()
                .ok_or("У приложения нет опубликованной версии")?;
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
            let mut last_step = -1i64;
            let mut progress = |downloaded: u64, total: u64| {
                if total == 0 {
                    return;
                }
                let step = (downloaded * 10 / total) as i64;
                if step != last_step {
                    last_step = step;
                    print!(
                        "\r  {:>3}%  {} из {}",
                        step * 10,
                        format_bytes(downloaded),
                        format_bytes(total)
                    );
                    let _ = std::io::stdout().flush();
                }
            };
            println!("Загрузка: {} v{}", item.name, version.version);
            let outcome = api
                .download_file(file, &dest_dir, &mut progress, &cancel)
                .map_err(|err| err.to_string())?;
            println!();
            println!("Готово: {}", outcome.path().display());
            if matches!(outcome, DownloadOutcome::Cached(_)) {
                println!("Файл уже был на диске и прошёл проверку контрольной суммы.");
            }
            if let Some(token) = token.as_deref() {
                let _ = api.install_event(
                    token,
                    &version.id,
                    InstallStatus::Downloaded,
                    "файл загружен из командной строки",
                );
                let _ = api.install_event(
                    token,
                    &version.id,
                    InstallStatus::Verified,
                    "контрольная сумма SHA-256 совпала",
                );
            }
            println!("Установка не запускается автоматически: откройте файл вручную.");
            Ok(())
        }
        "heartbeat" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let token = require_token(&dir)?;
            let reply = api.heartbeat(&token).map_err(|err| err.message)?;
            println!(
                "Отметка принята: heartbeat_enabled={}, интервал {} с",
                reply.heartbeat_enabled, reply.heartbeat_interval_seconds
            );
            Ok(())
        }
        "logout" => {
            secret::clear_token(&dir)?;
            println!("Токен удалён с компьютера. Регистрация на сервере сохранена.");
            Ok(())
        }
        "revoke" => {
            let api = api_for(options.server.as_deref(), &config)?;
            let token = require_token(&dir)?;
            api.revoke(&token).map_err(|err| err.message)?;
            secret::clear_token(&dir)?;
            println!("Регистрация устройства отозвана, токен удалён.");
            Ok(())
        }
        other => Err(format!(
            "Неизвестная команда: {other}. Справка: arc-client --help"
        )),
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
        "Устройство не зарегистрировано: выполните arc-client register <код>".to_owned()
    })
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
                format!("v{} ({size})", version.version)
            })
            .unwrap_or_else(|| "нет версии".to_owned());
        println!("  {:<28} {:<20} {}", item.slug, version, item.name);
    }
}

fn print_status(
    dir: &Path,
    config: &ClientConfig,
    server_source: config::ServerSource,
    portable: &config::Portable,
) {
    let token = secret::load_token(dir).ok().flatten();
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
            "нет"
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
}

fn print_help() {
    println!(
        "ARC Client {} — клиент ARC для Windows.

Запуск без аргументов открывает окно приложения.

Команды:
  --help, -h                 эта справка
  --version, -V              версия клиента
  status                     настройки, сервер, наличие токена
  privacy                    сведения о передаваемых данных
  register <код>             регистрация устройства по одноразовому коду
  assignments                назначенные приложения
  catalog                    опубликованный каталог
  download <slug>            скачать и проверить файл (установка не запускается)
  heartbeat                  отправить одну отметку активности
  logout                     удалить токен с компьютера
  revoke                     отозвать регистрацию на сервере

Параметры:
  --server <адрес>           адрес сервера (перекрывает сохранённый)
  --name <имя>               имя устройства при регистрации
  --dest <папка>             папка для загрузки файла
  --accept-consent           подтвердить согласие при регистрации

Адрес сервера берётся по убыванию приоритета: из --server, из файла arc-client.json
рядом с программой, из сохранённых настроек, затем по умолчанию ({default}).",
        crate::VERSION,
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
            "--server",
            "https://arc.example.org",
            "--dest",
            "/tmp/arc",
        ]))
        .unwrap();
        assert_eq!(options.command, "download");
        assert_eq!(options.positional, vec!["demo".to_owned()]);
        assert_eq!(options.server.as_deref(), Some("https://arc.example.org"));
        assert_eq!(options.dest.as_deref(), Some("/tmp/arc"));
        assert!(!options.accept_consent);
    }

    #[test]
    fn flags_without_values_and_unknown_flags_are_errors() {
        assert!(Options::parse(&args(&["register", "--server"])).is_err());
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
}
