//! Локальные настройки клиента: адрес сервера, идентификатор устройства, вид.

use std::env;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

const FILE_NAME: &str = "client.json";

/// Файл настроек рядом с программой: адрес сервера, заданный тем, кто её распространяет.
pub const PORTABLE_FILE_NAME: &str = "arc-client.json";

/// Адрес сервера, который используется, если нигде не задан другой.
pub const DEFAULT_SERVER_URL: &str = "https://fog.wisp.uno";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum ThemeChoice {
    #[default]
    System,
    Light,
    Dark,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ClientConfig {
    pub server_url: String,
    /// Случайный идентификатор устройства: не содержит серийных номеров.
    pub device_uid: String,
    pub device_name: String,
    pub theme: ThemeChoice,
    pub animations: bool,
    pub heartbeat_enabled: bool,
    pub heartbeat_interval_seconds: u64,
    pub download_dir: String,
    pub consent_version: String,
}

impl Default for ClientConfig {
    fn default() -> Self {
        Self {
            server_url: DEFAULT_SERVER_URL.to_owned(),
            device_uid: new_device_uid(),
            device_name: default_device_name(),
            theme: ThemeChoice::System,
            animations: true,
            heartbeat_enabled: true,
            heartbeat_interval_seconds: 300,
            download_dir: default_download_dir().to_string_lossy().into_owned(),
            consent_version: String::new(),
        }
    }
}

impl ClientConfig {
    /// Читает настройки; отсутствующий или испорченный файл заменяется значениями по умолчанию.
    pub fn load(dir: &Path) -> Self {
        let path = dir.join(FILE_NAME);
        let Ok(text) = fs::read_to_string(&path) else {
            return Self::default();
        };
        match serde_json::from_str::<Self>(&text) {
            Ok(config) if config.device_uid.len() >= 16 => config,
            _ => {
                // Испорченный файл не теряем: сохраняем рядом для разбора.
                let _ = fs::rename(&path, dir.join(format!("{FILE_NAME}.bad")));
                Self::default()
            }
        }
    }

    /// Сохраняет настройки атомарно: сначала временный файл, затем переименование.
    pub fn save(&self, dir: &Path) -> Result<(), String> {
        fs::create_dir_all(dir)
            .map_err(|err| format!("Не удалось создать папку настроек: {err}"))?;
        let text = serde_json::to_string_pretty(self)
            .map_err(|err| format!("Не удалось подготовить настройки: {err}"))?;
        let tmp = dir.join(format!("{FILE_NAME}.tmp"));
        let mut file = fs::File::create(&tmp)
            .map_err(|err| format!("Не удалось записать настройки: {err}"))?;
        file.write_all(text.as_bytes())
            .and_then(|()| file.sync_all())
            .map_err(|err| format!("Не удалось записать настройки: {err}"))?;
        drop(file);
        restrict_permissions(&tmp);
        fs::rename(&tmp, dir.join(FILE_NAME))
            .map_err(|err| format!("Не удалось сохранить настройки: {err}"))
    }
}

/// Настройки из файла рядом с программой (`arc-client.json`).
///
/// В файле важен только адрес сервера: остальные настройки личные, они хранятся
/// в `client.json` в папке пользователя и не зависят от места запуска программы.
/// Неизвестные поля игнорируются, чтобы файл из будущих версий не ломал запуск.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct PortableConfig {
    pub server_url: String,
}

impl PortableConfig {
    /// Читает файл из папки программы.
    ///
    /// Отсутствие файла — норма (`Ok(None)`). Испорченный файл не изменяется
    /// и не используется: его не переименовывают, чтобы не трогать чужую папку.
    pub fn load(dir: &Path) -> Result<Option<Self>, String> {
        let path = dir.join(PORTABLE_FILE_NAME);
        let text = match fs::read_to_string(&path) {
            Ok(text) => text,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(err) => return Err(format!("Не удалось прочитать {}: {err}", path.display())),
        };
        // Блокнот Windows может сохранить файл с меткой порядка байтов (BOM).
        let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
        serde_json::from_str::<Self>(text)
            .map(Some)
            .map_err(|err| format!("Файл {} не разобран: {err}", path.display()))
    }
}

/// Откуда взят адрес сервера.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ServerSource {
    /// Параметр `--server`.
    CommandLine,
    /// Файл `arc-client.json` рядом с программой.
    PortableFile,
    /// Сохранённые настройки пользователя.
    Saved,
    /// Встроенный адрес по умолчанию.
    Default,
}

impl ServerSource {
    pub fn label(&self) -> &'static str {
        match self {
            Self::CommandLine => "параметр --server",
            Self::PortableFile => "файл arc-client.json рядом с программой",
            Self::Saved => "сохранённые настройки",
            Self::Default => "адрес по умолчанию",
        }
    }

    /// Адрес задан файлом рядом с программой: в окне его не меняют.
    pub fn locked(&self) -> bool {
        *self == Self::PortableFile
    }
}

/// Итоговый адрес сервера и его источник.
///
/// Приоритет: `--server`, файл рядом с программой, сохранённые настройки,
/// встроенный адрес. Пустые значения пропускаются.
pub fn resolve_server_url(
    cli: Option<&str>,
    portable: &str,
    saved: &str,
) -> (String, ServerSource) {
    let candidates = [
        (cli.unwrap_or_default(), ServerSource::CommandLine),
        (portable, ServerSource::PortableFile),
        (saved, ServerSource::Saved),
    ];
    for (value, source) in candidates {
        let trimmed = value.trim();
        if !trimmed.is_empty() {
            // Настройки по умолчанию тоже содержат адрес: если файла ещё нет,
            // источником остаётся умолчание, а не «сохранённые настройки».
            let source = if source == ServerSource::Saved && trimmed == DEFAULT_SERVER_URL {
                ServerSource::Default
            } else {
                source
            };
            return (trimmed.to_owned(), source);
        }
    }
    (DEFAULT_SERVER_URL.to_owned(), ServerSource::Default)
}

/// Папка, из которой запущена программа.
pub fn exe_dir() -> Option<PathBuf> {
    env::current_exe()
        .ok()
        .and_then(|path| path.parent().map(Path::to_path_buf))
}

/// Что известно о файле настроек рядом с программой.
#[derive(Debug, Clone, Default)]
pub struct Portable {
    /// Путь к файлу, если он существует.
    pub path: Option<PathBuf>,
    pub config: PortableConfig,
    /// Предупреждение, если файл есть, но не прочитан или не разобран.
    pub warning: Option<String>,
}

impl Portable {
    /// Ищет `arc-client.json` рядом с запущенной программой.
    pub fn detect() -> Self {
        match exe_dir() {
            Some(dir) => Self::from_dir(&dir),
            None => Self::default(),
        }
    }

    pub fn from_dir(dir: &Path) -> Self {
        match PortableConfig::load(dir) {
            Ok(Some(config)) => Self {
                path: Some(dir.join(PORTABLE_FILE_NAME)),
                config,
                warning: None,
            },
            Ok(None) => Self::default(),
            Err(warning) => Self {
                path: Some(dir.join(PORTABLE_FILE_NAME)),
                config: PortableConfig::default(),
                warning: Some(warning),
            },
        }
    }
}

/// Папка с настройками и токеном устройства.
///
/// Переменная `ARC_CLIENT_HOME` позволяет задать другую папку (переносной запуск, тесты).
pub fn config_dir() -> PathBuf {
    if let Some(home) = env::var_os("ARC_CLIENT_HOME").filter(|value| !value.is_empty()) {
        return PathBuf::from(home);
    }
    #[cfg(windows)]
    {
        if let Some(appdata) = env::var_os("APPDATA").filter(|value| !value.is_empty()) {
            return PathBuf::from(appdata).join("ARC");
        }
        if let Some(profile) = env::var_os("USERPROFILE").filter(|value| !value.is_empty()) {
            return PathBuf::from(profile)
                .join("AppData")
                .join("Roaming")
                .join("ARC");
        }
    }
    #[cfg(target_os = "macos")]
    {
        if let Some(home) = home_dir() {
            return home.join("Library").join("Application Support").join("ARC");
        }
    }
    #[cfg(not(any(windows, target_os = "macos")))]
    {
        if let Some(xdg) = env::var_os("XDG_CONFIG_HOME").filter(|value| !value.is_empty()) {
            return PathBuf::from(xdg).join("arc");
        }
        if let Some(home) = home_dir() {
            return home.join(".config").join("arc");
        }
    }
    env::temp_dir().join("arc-client")
}

/// Папка для скачанных файлов: `Загрузки\ARC`.
pub fn default_download_dir() -> PathBuf {
    #[cfg(windows)]
    {
        if let Some(profile) = env::var_os("USERPROFILE").filter(|value| !value.is_empty()) {
            return PathBuf::from(profile).join("Downloads").join("ARC");
        }
    }
    if let Some(home) = home_dir() {
        return home.join("Downloads").join("ARC");
    }
    env::temp_dir().join("arc-downloads")
}

/// Случайный идентификатор устройства: 64 шестнадцатеричных символа.
pub fn new_device_uid() -> String {
    let mut bytes = [0u8; 32];
    if getrandom::getrandom(&mut bytes).is_err() {
        // Криптографический генератор недоступен: используем время и адрес объекта.
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|value| value.as_nanos())
            .unwrap_or(0);
        let seed = nanos ^ ((&bytes as *const _ as usize) as u128);
        for (index, slot) in bytes.iter_mut().enumerate() {
            *slot = (seed >> ((index % 16) * 8)) as u8 ^ (index as u8).wrapping_mul(31);
        }
    }
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// Имя устройства по умолчанию — имя компьютера, которое пользователь может изменить.
pub fn default_device_name() -> String {
    for key in ["ARC_DEVICE_NAME", "COMPUTERNAME", "HOSTNAME"] {
        if let Some(value) = env::var_os(key).filter(|value| !value.is_empty()) {
            let name = value.to_string_lossy().trim().to_owned();
            if !name.is_empty() {
                return name.chars().take(100).collect();
            }
        }
    }
    "Устройство".to_owned()
}

fn home_dir() -> Option<PathBuf> {
    env::var_os("HOME")
        .or_else(|| env::var_os("USERPROFILE"))
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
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

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = env::temp_dir().join(format!("arc-client-test-{name}-{}", new_device_uid()));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn defaults_are_valid() {
        let config = ClientConfig::default();
        assert_eq!(config.server_url, DEFAULT_SERVER_URL);
        assert_eq!(config.device_uid.len(), 64);
        assert!(config.device_uid.chars().all(|ch| ch.is_ascii_hexdigit()));
        assert!(config.animations);
        assert_eq!(config.theme, ThemeChoice::System);
    }

    #[test]
    fn config_round_trips() {
        let dir = temp_dir("roundtrip");
        let config = ClientConfig {
            server_url: "https://arc.example.org".to_owned(),
            theme: ThemeChoice::Dark,
            animations: false,
            ..ClientConfig::default()
        };
        config.save(&dir).unwrap();
        let loaded = ClientConfig::load(&dir);
        assert_eq!(loaded.server_url, "https://arc.example.org");
        assert_eq!(loaded.theme, ThemeChoice::Dark);
        assert!(!loaded.animations);
        assert_eq!(loaded.device_uid, config.device_uid);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn missing_and_broken_files_fall_back_to_defaults() {
        let dir = temp_dir("broken");
        let fresh = ClientConfig::load(&dir);
        assert_eq!(fresh.device_uid.len(), 64);

        fs::write(dir.join(FILE_NAME), "{ это не json").unwrap();
        let recovered = ClientConfig::load(&dir);
        assert_eq!(recovered.device_uid.len(), 64);
        assert!(dir.join(format!("{FILE_NAME}.bad")).exists());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn server_url_precedence() {
        let (url, source) = resolve_server_url(
            Some(" https://cli.example.org "),
            "https://file.example.org",
            "https://saved.example.org",
        );
        assert_eq!(url, "https://cli.example.org");
        assert_eq!(source, ServerSource::CommandLine);

        let (url, source) = resolve_server_url(
            None,
            "https://file.example.org",
            "https://saved.example.org",
        );
        assert_eq!(url, "https://file.example.org");
        assert_eq!(source, ServerSource::PortableFile);
        assert!(source.locked());
        assert!(!ServerSource::Saved.locked());

        let (url, source) = resolve_server_url(None, "  ", "https://saved.example.org");
        assert_eq!(url, "https://saved.example.org");
        assert_eq!(source, ServerSource::Saved);

        // Пустой адрес в старом файле настроек не мешает адресу по умолчанию.
        let (url, source) = resolve_server_url(None, "", "");
        assert_eq!(url, DEFAULT_SERVER_URL);
        assert_eq!(source, ServerSource::Default);
        assert!(!source.label().is_empty());

        // Пока файла настроек нет, там лежит адрес по умолчанию — он и остаётся источником.
        let fresh = ClientConfig::default();
        let (url, source) = resolve_server_url(None, "", &fresh.server_url);
        assert_eq!(url, DEFAULT_SERVER_URL);
        assert_eq!(source, ServerSource::Default);
    }

    #[test]
    fn portable_file_is_optional_and_never_modified() {
        let dir = temp_dir("portable");
        let path = dir.join(PORTABLE_FILE_NAME);
        assert!(PortableConfig::load(&dir).unwrap().is_none());
        assert!(Portable::from_dir(&dir).path.is_none());

        fs::write(&path, "{ это не json").unwrap();
        assert!(PortableConfig::load(&dir).is_err());
        let broken = Portable::from_dir(&dir);
        assert_eq!(broken.path.as_deref(), Some(path.as_path()));
        assert!(broken.warning.is_some());
        assert!(broken.config.server_url.is_empty());
        assert!(path.exists(), "испорченный файл остаётся на месте");

        fs::write(&path, "\u{feff}{\"server_url\": \"https://fog.wisp.uno\"}").unwrap();
        let loaded = PortableConfig::load(&dir).unwrap().unwrap();
        assert_eq!(loaded.server_url, DEFAULT_SERVER_URL);
        assert!(Portable::from_dir(&dir).warning.is_none());

        fs::write(&path, "{\"future\": 1}").unwrap();
        let loaded = PortableConfig::load(&dir).unwrap().unwrap();
        assert!(loaded.server_url.is_empty());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn shipped_portable_file_matches_the_default() {
        let config: PortableConfig =
            serde_json::from_str(include_str!("../arc-client.json")).unwrap();
        assert_eq!(config.server_url, DEFAULT_SERVER_URL);
    }

    #[test]
    fn unknown_fields_are_ignored() {
        let dir = temp_dir("unknown");
        let uid = new_device_uid();
        fs::write(
            dir.join(FILE_NAME),
            format!(r#"{{"device_uid": "{uid}", "theme": "light", "future_field": 1}}"#),
        )
        .unwrap();
        let loaded = ClientConfig::load(&dir);
        assert_eq!(loaded.device_uid, uid);
        assert_eq!(loaded.theme, ThemeChoice::Light);
        let _ = fs::remove_dir_all(&dir);
    }
}
