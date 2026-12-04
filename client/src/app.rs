//! Состояние графического интерфейса: экраны, вкладки, загрузки, диалоги.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use eframe::egui;

use crate::api::{DownloadError, DownloadOutcome, UploadError, CLIENT_VERSION};
use crate::cleanup;
use crate::config::{self, ClientConfig, ServerSource, ThemeChoice};
use crate::eula::EULA_VERSION;
use crate::installer::{self, InstallOutcome};
use crate::model::{
    CatalogItem, FileInfo, InstallStatus, PrivacyInfo, RegisterRequest, SharedFile,
};
use crate::secret;
use crate::service::{Event, PickMode, Service, Task};
use crate::state::{State, WindowGeometry};
use crate::ui::anim::{ease_in_out_cubic, ease_out_cubic, progress};
use crate::ui::icons;
use crate::ui::theme::{apply_style, font, install_fonts, palette, Palette};
use crate::ui::widgets::{ButtonKind, UiKit};

const SPLASH_SECONDS: f64 = 1.1;
const CACHE_FILE: &str = "catalog-cache.json";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Screen {
    Eula,
    Connect,
    Consent,
    Register,
    Main,
    Detail,
    Settings,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tab {
    Catalog,
    Files,
    Assigned,
}

#[derive(Debug, Clone, PartialEq)]
pub enum ItemState {
    Downloading {
        downloaded: u64,
        total: u64,
        speed: f64,
    },
    Ready {
        path: PathBuf,
    },
    Installing {
        path: PathBuf,
    },
    AwaitingConfirmation {
        path: PathBuf,
    },
    Installed {
        path: PathBuf,
    },
    Failed {
        message: String,
    },
    Cancelled,
}

/// Состояние файла на вкладке «Файлы».
#[derive(Debug, Clone, PartialEq)]
pub enum FileState {
    Uploading {
        name: String,
        uploaded: u64,
        total: u64,
        speed: f64,
    },
    Downloading {
        downloaded: u64,
        total: u64,
        speed: f64,
    },
    Ready {
        path: PathBuf,
    },
    Failed {
        message: String,
    },
    Cancelled,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UpdateState {
    Idle,
    Downloading,
    Installing,
}

#[derive(Debug, Clone)]
pub struct UpdateInfo {
    pub version: String,
    pub file: FileInfo,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ToastKind {
    Success,
    Info,
    Error,
}

#[derive(Debug, Clone)]
pub struct Toast {
    pub id: u64,
    pub kind: ToastKind,
    pub title: String,
    pub message: String,
    pub created_at: f64,
    pub ttl: f64,
}

#[derive(Debug, Default)]
pub struct Loading {
    pub privacy: bool,
    pub register: bool,
    pub assignments: bool,
    pub catalog: bool,
    pub files: bool,
    pub latest: bool,
}

impl Loading {
    pub fn any(&self) -> bool {
        self.privacy
            || self.register
            || self.assignments
            || self.catalog
            || self.files
            || self.latest
    }
}

/// Окно подтверждения чистого выхода.
pub struct ExitDialog {
    pub plan: cleanup::Plan,
    pub context: cleanup::Context,
    pub normal_mode: bool,
    /// Галочки, которые пользователь поставил до включения обычного режима.
    pub defaults: Vec<bool>,
}

/// Что клиент делает после успешной проверки адреса сервера.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Pending {
    None,
    /// Привязка устройства к аккаунту по коду.
    Link,
    /// Смена сервера: после проверки адреса клиент продолжит как гость.
    ChangeServer,
}

/// Какой файл ждёт диалога «Сохранить как…».
pub struct PendingSave {
    pub file: FileInfo,
}

pub struct ArcApp {
    pub service: Service,
    pub config: ClientConfig,
    pub config_dir: PathBuf,
    pub registry: State,
    pub token: Option<String>,
    pub guest: bool,
    pub registering_guest: bool,
    pub screen: Screen,
    pub tab: Tab,
    pub now: f64,
    pub started_at: f64,
    pub changed_at: f64,
    pub list_shown_at: f64,
    pub applied_dark: Option<bool>,
    pub privacy: Option<PrivacyInfo>,
    pub assignments: Vec<CatalogItem>,
    pub catalog: Vec<CatalogItem>,
    pub catalog_from_cache: bool,
    pub catalog_error: String,
    pub files: Vec<SharedFile>,
    pub file_states: HashMap<String, FileState>,
    pub file_cancels: HashMap<String, Arc<AtomicBool>>,
    pub save_states: HashMap<String, FileState>,
    pub upload_seq: u64,
    pub selected: Option<String>,
    pub states: HashMap<String, ItemState>,
    pub cancels: HashMap<String, Arc<AtomicBool>>,
    pub loading: Loading,
    pub online: Option<bool>,
    pub last_sync: Option<f64>,
    pub toasts: Vec<Toast>,
    pub toast_seq: u64,
    pub server_input: String,
    pub server_source: ServerSource,
    pub portable_warning: Option<String>,
    pub query: String,
    pub code_input: String,
    pub name_input: String,
    pub consent_checked: bool,
    pub error: String,
    pub confirm_revoke: bool,
    pub confirm_reset: bool,
    pub confirm_logout: bool,
    pub title: String,
    pub card_height: f32,
    pub card_height_screen: Option<Screen>,
    pub update: Option<UpdateInfo>,
    pub update_state: UpdateState,
    pub update_progress: (u64, u64, f64),
    pub exit_dialog: Option<ExitDialog>,
    pub exit_report: Option<cleanup::Report>,
    pub pending_save: Option<PendingSave>,
    pub pending: Pending,
    pub closing: bool,
    pub window_checked_at: f64,
}

pub fn run_gui(args: &[String]) -> Result<(), Box<dyn std::error::Error>> {
    let server_override = args
        .windows(2)
        .find(|pair| pair[0] == "--server")
        .map(|pair| pair[1].clone());

    let icon = egui::IconData {
        rgba: include_bytes!("../res/arc-64.rgba").to_vec(),
        width: 64,
        height: 64,
    };
    // Размер и положение окна берутся из реестра: пользователь возвращается
    // туда, где остановился.
    let state = State::load(&config::config_dir());
    let mut viewport = egui::ViewportBuilder::default()
        .with_min_inner_size([780.0, 540.0])
        .with_title("ARC Client")
        .with_icon(Arc::new(icon));
    viewport = match state.window {
        Some(window) => viewport
            .with_inner_size([window.width as f32, window.height as f32])
            .with_position([window.x as f32, window.y as f32]),
        None => viewport.with_inner_size([980.0, 660.0]),
    };
    let options = eframe::NativeOptions {
        viewport,
        ..Default::default()
    };
    eframe::run_native(
        "ARC Client",
        options,
        Box::new(move |cc| {
            install_fonts(&cc.egui_ctx);
            Ok(Box::new(ArcApp::new(cc, server_override.clone())) as Box<dyn eframe::App>)
        }),
    )?;
    Ok(())
}

impl ArcApp {
    fn new(cc: &eframe::CreationContext<'_>, server_override: Option<String>) -> Self {
        Self::with_context(cc.egui_ctx.clone(), server_override)
    }

    pub fn with_context(ctx: egui::Context, server_override: Option<String>) -> Self {
        let config_dir = config::config_dir();
        let mut config = ClientConfig::load(&config_dir);
        let portable = config::Portable::detect();
        let (server_url, server_source) = config::resolve_server_url(
            server_override.as_deref(),
            &portable.config.server_url,
            &config.server_url,
        );
        config.server_url = server_url;
        let token = secret::load_token(&config_dir).ok().flatten();
        let registry = State::load(&config_dir);
        let server_input = config.server_url.clone();
        let name_input = config.device_name.clone();

        // Последний экран пользователя восстанавливается из реестра.
        let mut screen = Screen::Main;
        let mut tab = Tab::Catalog;
        let mut selected: Option<String> = None;
        if !registry.eula_ok(EULA_VERSION) {
            screen = Screen::Eula;
        } else {
            match registry.last_screen.as_str() {
                "files" => tab = Tab::Files,
                "assigned" => tab = Tab::Assigned,
                "settings" => screen = Screen::Settings,
                value if value.starts_with("detail:") => {
                    selected = Some(value[7..].to_owned());
                    screen = Screen::Detail;
                }
                _ => {}
            }
        }

        let cached_catalog = load_catalog_cache(&config_dir);
        let service = Service::new(ctx.clone());
        let now = ctx.input(|input| input.time);
        let mut app = Self {
            service,
            config,
            config_dir,
            registry,
            token,
            guest: true,
            registering_guest: false,
            screen,
            tab,
            now,
            started_at: now,
            changed_at: now,
            list_shown_at: now,
            applied_dark: None,
            privacy: None,
            assignments: Vec::new(),
            catalog: cached_catalog,
            catalog_from_cache: true,
            catalog_error: String::new(),
            files: Vec::new(),
            file_states: HashMap::new(),
            file_cancels: HashMap::new(),
            save_states: HashMap::new(),
            upload_seq: 0,
            selected,
            states: HashMap::new(),
            cancels: HashMap::new(),
            loading: Loading::default(),
            online: None,
            last_sync: None,
            toasts: Vec::new(),
            toast_seq: 0,
            server_input,
            server_source,
            portable_warning: portable.warning,
            query: String::new(),
            code_input: String::new(),
            name_input,
            consent_checked: false,
            error: String::new(),
            confirm_revoke: false,
            confirm_reset: false,
            confirm_logout: false,
            title: String::new(),
            card_height: 0.0,
            card_height_screen: None,
            update: None,
            update_state: UpdateState::Idle,
            update_progress: (0, 0, 0.0),
            exit_dialog: None,
            exit_report: None,
            pending_save: None,
            pending: Pending::None,
            closing: false,
            window_checked_at: now,
        };
        // На экране согласия ничего не загружается: пользователь ещё не принял условия.
        if app.screen == Screen::Detail {
            let known = app
                .selected
                .as_deref()
                .map(|slug| app.catalog.iter().any(|item| item.slug == slug))
                .unwrap_or(false);
            if !known {
                app.screen = Screen::Main;
                app.selected = None;
            }
        }
        if app.screen != Screen::Eula {
            app.ensure_session();
        }
        app
    }

    pub(crate) fn centered_top(&self, ui: &egui::Ui, screen: Screen, min_top: f32) -> f32 {
        if self.card_height_screen != Some(screen) || self.card_height <= 0.0 {
            return min_top;
        }
        ((ui.available_height() - self.card_height) / 2.0).max(min_top)
    }

    pub(crate) fn remember_card_height(&mut self, screen: Screen, height: f32) {
        self.card_height = height;
        self.card_height_screen = Some(screen);
    }

    pub(crate) fn go(&mut self, screen: Screen) {
        if self.screen == screen {
            return;
        }
        self.screen = screen;
        self.changed_at = self.now;
        self.error.clear();
        if screen == Screen::Main {
            self.list_shown_at = self.now;
        }
        self.remember_screen();
    }

    /// Запоминает экран и вкладку в реестре.
    pub(crate) fn remember_screen(&mut self) {
        if !self.registry.eula_accepted {
            return;
        }
        let value = match (self.screen, self.tab) {
            (Screen::Main, Tab::Files) => "files".to_owned(),
            (Screen::Main, Tab::Assigned) => "assigned".to_owned(),
            (Screen::Main, _) => "main".to_owned(),
            (Screen::Settings, _) => "settings".to_owned(),
            (Screen::Detail, _) => match &self.selected {
                Some(slug) => format!("detail:{slug}"),
                None => "main".to_owned(),
            },
            _ => return,
        };
        if self.registry.last_screen != value {
            self.registry.last_screen = value;
            if let Err(message) = self.registry.save(&self.config_dir) {
                log::warn!("{message}");
            }
        }
    }

    pub(crate) fn save_registry(&mut self) {
        if let Err(message) = self.registry.save(&self.config_dir) {
            self.toast(
                ToastKind::Error,
                "Состояние не сохранено",
                &format!("{message}. Попробуйте ещё раз."),
            );
        }
    }

    pub(crate) fn save_config(&mut self) {
        if let Err(message) = self.config.save(&self.config_dir) {
            self.toast(ToastKind::Error, "Настройки не сохранены", &message);
        }
    }

    pub fn toast(&mut self, kind: ToastKind, title: &str, message: &str) {
        self.toast_seq += 1;
        self.toasts.push(Toast {
            id: self.toast_seq,
            kind,
            title: title.to_owned(),
            message: message.to_owned(),
            created_at: self.now,
            ttl: if kind == ToastKind::Error { 8.0 } else { 4.5 },
        });
        if self.toasts.len() > 4 {
            self.toasts.remove(0);
        }
    }

    fn set_title(&mut self) {
        let host = self
            .config
            .server_url
            .trim_start_matches("https://")
            .trim_start_matches("http://")
            .trim_end_matches('/')
            .to_owned();
        let title = if host.is_empty() {
            "ARC Client".to_owned()
        } else {
            format!("ARC Client — {host}")
        };
        if title != self.title {
            self.title = title.clone();
            self.ctx()
                .send_viewport_cmd(egui::ViewportCommand::Title(title));
        }
    }

    fn ctx(&self) -> egui::Context {
        self.service.context()
    }

    /// Принятие соглашения: записывается в реестр, клиент сразу переходит к каталогу.
    pub(crate) fn accept_eula(&mut self) {
        self.registry.accept_eula(EULA_VERSION);
        self.save_registry();
        self.go(Screen::Main);
        self.ensure_session();
    }

    /// Отказ от соглашения: клиент завершает работу, ничего не сохраняя.
    pub(crate) fn decline_eula(&mut self) {
        std::process::exit(0);
    }

    /// Каталог, файлы и последняя версия клиента загружаются сразу, без токена;
    /// устройство тем временем регистрируется как гость.
    pub(crate) fn ensure_session(&mut self) {
        if self.config.server_url.is_empty() {
            return;
        }
        self.refresh();
        if self.token.is_some() {
            self.start_heartbeat();
        } else {
            self.register_guest();
        }
    }

    fn start_heartbeat(&mut self) {
        if let Some(token) = self.token.clone() {
            self.service.set_heartbeat(
                &self.config.server_url,
                &token,
                self.config.heartbeat_interval_seconds,
                self.config.heartbeat_enabled,
            );
        }
    }

    pub(crate) fn register_guest(&mut self) {
        self.loading.register = true;
        self.registering_guest = true;
        // Имя компьютера не передаётся, если пользователь не менял его сам.
        let name = if self.config.device_name == config::default_device_name() {
            String::new()
        } else {
            self.config.device_name.clone()
        };
        self.service.send(Task::Register {
            base_url: self.config.server_url.clone(),
            request: RegisterRequest {
                code: String::new(),
                device_uid: self.config.device_uid.clone(),
                name,
                client_version: CLIENT_VERSION.to_owned(),
                consent: true,
                consent_version: String::new(),
            },
        });
    }

    /// Токен недействителен: клиент молча переподключается как гость.
    fn recover_session(&mut self) {
        self.token = None;
        let _ = secret::clear_token(&self.config_dir);
        self.service.stop_heartbeat();
        self.assignments.clear();
        self.guest = true;
        if self.loading.register {
            return;
        }
        self.toast(
            ToastKind::Info,
            "Регистрация обновлена",
            "Устройство снова подключено как гость",
        );
        self.register_guest();
    }

    pub(crate) fn refresh(&mut self) {
        if self.config.server_url.is_empty() {
            return;
        }
        if self.token.is_some() {
            self.loading.assignments = true;
            self.service.send(Task::Assignments {
                base_url: self.config.server_url.clone(),
                token: self.token.clone().unwrap_or_default(),
            });
        }
        self.loading.catalog = true;
        self.loading.files = true;
        self.loading.latest = true;
        let base_url = self.config.server_url.clone();
        let token = self.token.clone();
        self.service.send(Task::Catalog {
            base_url: base_url.clone(),
        });
        self.service.send(Task::Files {
            base_url: base_url.clone(),
            token,
        });
        self.service.send(Task::ClientLatest { base_url });
    }

    pub(crate) fn check_update(&mut self) {
        if self.config.server_url.is_empty() {
            return;
        }
        self.loading.latest = true;
        self.service.send(Task::ClientLatest {
            base_url: self.config.server_url.clone(),
        });
    }

    fn clear_token(&mut self) {
        self.token = None;
        let _ = secret::clear_token(&self.config_dir);
        self.service.stop_heartbeat();
        self.assignments.clear();
        self.online = None;
        self.last_sync = None;
        self.privacy = None;
        self.consent_checked = false;
        self.code_input.clear();
    }

    pub(crate) fn submit_server(&mut self) {
        let server = self.server_input.trim().to_owned();
        if server.is_empty() {
            self.error = "Укажите адрес сервера ARC".to_owned();
            return;
        }
        self.error.clear();
        self.loading.privacy = true;
        self.config.server_url = server.clone();
        self.save_config();
        self.service.send(Task::Privacy { base_url: server });
    }

    /// Смена сервера: старый токен больше не подходит, клиент продолжит как гость.
    pub(crate) fn change_server(&mut self) {
        self.clear_token();
        self.guest = true;
        self.pending = Pending::ChangeServer;
        self.server_input = self.config.server_url.clone();
        self.go(Screen::Connect);
    }

    pub(crate) fn submit_consent(&mut self) {
        if !self.consent_checked {
            self.error = "Для продолжения нужно подтвердить согласие".to_owned();
            return;
        }
        self.error.clear();
        self.go(Screen::Register);
    }

    /// Привязка устройства к аккаунту по коду (необязательно).
    pub(crate) fn submit_registration(&mut self) {
        let Some(privacy) = self.privacy.clone() else {
            self.go(Screen::Connect);
            return;
        };
        let code = crate::model::format_registration_code(&self.code_input);
        if code.len() != 14 {
            self.error = "Код состоит из 12 символов: например, ABCD-EFGH-IJKL".to_owned();
            return;
        }
        let name = self.name_input.trim().to_owned();
        self.config.device_name = if name.is_empty() {
            config::default_device_name()
        } else {
            name.chars().take(100).collect()
        };
        self.error.clear();
        self.loading.register = true;
        self.registering_guest = false;
        self.service.send(Task::Register {
            base_url: self.config.server_url.clone(),
            request: RegisterRequest {
                code,
                device_uid: self.config.device_uid.clone(),
                name: self.config.device_name.clone(),
                client_version: CLIENT_VERSION.to_owned(),
                consent: true,
                consent_version: privacy.consent_version.clone(),
            },
        });
    }

    /// Привязка к аккаунту прямо из настроек: сначала читаем сведения о сервисе.
    pub(crate) fn begin_link(&mut self) {
        self.error.clear();
        self.pending = Pending::Link;
        self.loading.privacy = true;
        self.service.send(Task::Privacy {
            base_url: self.config.server_url.clone(),
        });
    }

    pub(crate) fn start_download(&mut self, version_id: String, file: FileInfo) {
        if self.cancels.contains_key(&version_id) {
            return;
        }
        let dest = PathBuf::from(&self.config.download_dir);
        let flag = self.service.start_download(
            self.config.server_url.clone(),
            self.token.clone(),
            version_id.clone(),
            file,
            dest,
            self.config_dir.clone(),
        );
        self.cancels.insert(version_id.clone(), flag);
        self.states.insert(
            version_id,
            ItemState::Downloading {
                downloaded: 0,
                total: 0,
                speed: 0.0,
            },
        );
    }

    /// «Сохранить как…»: пользователь выбирает место, файл не считается созданным клиентом.
    pub(crate) fn save_as(&mut self, file: FileInfo) {
        self.pending_save = Some(PendingSave { file });
        let suggested = self
            .pending_save
            .as_ref()
            .map(|pending| pending.file.filename.clone())
            .unwrap_or_default();
        self.service.pick_path(PickMode::Save, suggested);
    }

    pub(crate) fn cancel_download(&mut self, version_id: &str) {
        if let Some(flag) = self.cancels.get(version_id) {
            flag.store(true, Ordering::Relaxed);
        }
    }

    pub(crate) fn start_install(&mut self, version_id: String, path: PathBuf) {
        self.states.insert(
            version_id.clone(),
            ItemState::Installing { path: path.clone() },
        );
        self.service.send(Task::Install {
            base_url: self.config.server_url.clone(),
            token: self.token.clone(),
            version_id,
            path,
        });
    }

    pub(crate) fn confirm_install(&mut self, version_id: String, path: PathBuf) {
        self.report(
            &version_id,
            InstallStatus::InstallerFinished,
            "пользователь подтвердил завершение установки",
        );
        self.states
            .insert(version_id, ItemState::Installed { path });
    }

    pub(crate) fn report(&mut self, version_id: &str, status: InstallStatus, detail: &str) {
        if let Some(token) = self.token.clone() {
            self.service.send(Task::Report {
                base_url: self.config.server_url.clone(),
                token,
                version_id: version_id.to_owned(),
                status,
                detail: detail.to_owned(),
            });
        }
    }

    pub(crate) fn revoke_device(&mut self) {
        self.confirm_revoke = false;
        let Some(token) = self.token.clone() else {
            return;
        };
        self.service.send(Task::Revoke {
            base_url: self.config.server_url.clone(),
            token,
        });
    }

    /// Выход из аккаунта: устройство остаётся подключённым как гость.
    pub(crate) fn sign_out(&mut self) {
        self.clear_token();
        self.guest = true;
        if self.screen == Screen::Settings {
            self.go(Screen::Main);
        }
        self.toast(
            ToastKind::Info,
            "Устройство отвязано от аккаунта",
            "Каталог и файлы остаются доступны",
        );
        self.register_guest();
    }

    pub(crate) fn reset_settings(&mut self) {
        self.confirm_reset = false;
        let uid = self.config.device_uid.clone();
        self.config = ClientConfig {
            server_url: self.config.server_url.clone(),
            device_uid: uid,
            ..ClientConfig::default()
        };
        self.save_config();
        self.toast(
            ToastKind::Info,
            "Настройки сброшены",
            "Адрес сервера и регистрация сохранены",
        );
    }

    /// Ярлык на рабочем столе для скачанного файла.
    pub(crate) fn make_shortcut(&mut self, path: &Path, name: &str, description: &str) {
        match crate::shortcut::create_for_file(path, name, description, &self.config_dir) {
            Ok(link) => self.toast(
                ToastKind::Success,
                "Ярлык создан",
                &link.file_name().unwrap_or_default().to_string_lossy(),
            ),
            Err(message) => self.toast(ToastKind::Error, "Не удалось создать ярлык", &message),
        }
    }

    /// Открывает файл системным обработчиком — как двойной щелчок в Проводнике.
    pub(crate) fn open_path(&mut self, path: &Path) {
        if let Err(message) = installer::open_file(path) {
            self.toast(ToastKind::Error, "Не удалось открыть файл", &message);
        }
    }

    /// Выбор папки, в которую клиент скачивает файлы.
    pub(crate) fn pick_folder(&mut self) {
        self.service.pick_path(PickMode::Folder, String::new());
    }

    pub(crate) fn pick_upload(&mut self) {
        if self.token.is_none() {
            self.toast(
                ToastKind::Info,
                "Подключение…",
                "Дождитесь подключения к серверу и повторите",
            );
            return;
        }
        self.service.pick_path(PickMode::Open, String::new());
    }

    fn start_upload(&mut self, path: PathBuf) {
        let Some(token) = self.token.clone() else {
            return;
        };
        self.upload_seq += 1;
        let key = format!("upload-{}", self.upload_seq);
        let title = path
            .file_name()
            .map(|name| name.to_string_lossy().into_owned())
            .unwrap_or_else(|| "file".to_owned());
        let flag = self.service.start_upload(
            self.config.server_url.clone(),
            token,
            key.clone(),
            path,
            title.clone(),
            true,
        );
        self.file_cancels.insert(key.clone(), flag);
        self.file_states.insert(
            key,
            FileState::Uploading {
                name: title,
                uploaded: 0,
                total: 0,
                speed: 0.0,
            },
        );
    }

    pub(crate) fn download_file(&mut self, file: &SharedFile) {
        if self.file_cancels.contains_key(&file.id) {
            return;
        }
        let flag = self.service.start_file_download(
            self.config.server_url.clone(),
            self.token.clone(),
            file.clone(),
            PathBuf::from(&self.config.download_dir),
            self.config_dir.clone(),
        );
        self.file_cancels.insert(file.id.clone(), flag);
        self.file_states.insert(
            file.id.clone(),
            FileState::Downloading {
                downloaded: 0,
                total: 0,
                speed: 0.0,
            },
        );
    }

    pub(crate) fn cancel_file(&mut self, key: &str) {
        if let Some(flag) = self.file_cancels.get(key) {
            flag.store(true, Ordering::Relaxed);
        }
    }

    pub(crate) fn delete_file(&mut self, file_id: String) {
        let Some(token) = self.token.clone() else {
            return;
        };
        self.service.send(Task::DeleteFile {
            base_url: self.config.server_url.clone(),
            token,
            file_id,
        });
    }

    pub(crate) fn start_update(&mut self) {
        let Some(info) = self.update.clone() else {
            return;
        };
        if self.update_state != UpdateState::Idle {
            return;
        }
        self.update_state = UpdateState::Downloading;
        self.update_progress = (0, info.file.size, 0.0);
        self.service
            .start_update(self.config.server_url.clone(), info.file);
    }

    /// Пользователь закрывает окно или нажимает «Завершить работу».
    pub(crate) fn request_exit(&mut self) {
        self.save_window(true);
        if self.registry.clean_exit && self.registry.eula_accepted {
            let own_files = self
                .files
                .iter()
                .filter(|file| file.mine)
                .map(|file| file.id.clone())
                .collect();
            let context = cleanup::context(
                &self.config_dir,
                &self.config,
                self.token.clone(),
                own_files,
            );
            let plan = cleanup::build_plan(&context);
            let defaults = plan.items.iter().map(|item| item.selected).collect();
            self.exit_dialog = Some(ExitDialog {
                plan,
                context,
                normal_mode: false,
                defaults,
            });
        } else {
            self.close_now();
        }
    }

    fn close_now(&mut self) {
        self.closing = true;
        self.ctx().send_viewport_cmd(egui::ViewportCommand::Close);
    }

    /// Подтверждение чистого выхода: выполняем план и завершаем работу.
    pub(crate) fn confirm_exit(&mut self, dialog: ExitDialog) {
        if dialog.normal_mode {
            self.close_now();
            return;
        }
        let report = cleanup::execute(&dialog.context, &dialog.plan);
        if report.has_problems() {
            self.exit_report = Some(report);
        } else {
            std::process::exit(0);
        }
    }

    fn window_geometry(&self) -> Option<WindowGeometry> {
        self.ctx().input(|input| {
            let viewport = input.viewport();
            let inner = viewport.inner_rect?;
            let outer = viewport.outer_rect?;
            Some(WindowGeometry {
                width: inner.width().round() as u32,
                height: inner.height().round() as u32,
                x: outer.min.x.round() as i32,
                y: outer.min.y.round() as i32,
            })
        })
    }

    /// Сохраняет размер и положение окна в реестре.
    pub(crate) fn save_window(&mut self, force: bool) {
        if !self.registry.eula_accepted || self.closing {
            return;
        }
        let Some(geometry) = self.window_geometry() else {
            return;
        };
        if !force && self.registry.window == Some(geometry) {
            return;
        }
        self.registry.window = Some(geometry);
        if let Err(message) = self.registry.save(&self.config_dir) {
            log::warn!("{message}");
        }
    }

    fn name_of_version(&self, version_id: &str) -> String {
        self.assignments
            .iter()
            .chain(self.catalog.iter())
            .find(|item| {
                item.latest.as_ref().map(|version| version.id.as_str()) == Some(version_id)
                    || item.versions.iter().any(|version| version.id == version_id)
            })
            .map(|item| item.name.clone())
            .unwrap_or_else(|| "Программа".to_owned())
    }

    fn handle(&mut self, event: Event) {
        match event {
            Event::Privacy(Ok(info)) => {
                self.loading.privacy = false;
                self.error.clear();
                self.privacy = Some(info);
                match self.pending {
                    Pending::ChangeServer => {
                        self.pending = Pending::None;
                        self.go(Screen::Main);
                        self.ensure_session();
                    }
                    Pending::Link | Pending::None => {
                        self.pending = Pending::None;
                        self.go(Screen::Consent);
                    }
                }
            }
            Event::Privacy(Err(err)) => {
                self.loading.privacy = false;
                self.toast(ToastKind::Error, "Сервер недоступен", &err.message);
                self.error = err.message;
            }
            Event::Registered(Ok(reply)) => {
                self.loading.register = false;
                self.error.clear();
                if let Err(message) = secret::store_token(&self.config_dir, &reply.token) {
                    self.toast(ToastKind::Error, "Токен не сохранён", &message);
                }
                self.token = Some(reply.token);
                self.guest = reply.guest;
                self.registering_guest = false;
                self.config.heartbeat_interval_seconds =
                    reply.heartbeat_interval_seconds.clamp(15, 3600);
                self.config.heartbeat_enabled = true;
                if let Some(privacy) = &self.privacy {
                    self.config.consent_version = privacy.consent_version.clone();
                }
                self.save_config();
                if matches!(
                    self.screen,
                    Screen::Eula | Screen::Connect | Screen::Consent | Screen::Register
                ) {
                    self.go(Screen::Main);
                }
                self.online = Some(true);
                self.start_heartbeat();
                self.refresh();
                if reply.guest {
                    self.toast(
                        ToastKind::Success,
                        "Готово к работе",
                        "Каталог и файлы доступны без регистрации",
                    );
                } else {
                    self.toast(
                        ToastKind::Success,
                        "Устройство привязано к аккаунту",
                        "Персональные назначения загружены",
                    );
                }
            }
            Event::Registered(Err(err)) => {
                self.loading.register = false;
                if self.registering_guest {
                    self.registering_guest = false;
                    self.online = Some(false);
                    self.toast(
                        ToastKind::Error,
                        "Нет связи с сервером",
                        &format!("{}\nПовторите попытку кнопкой «Обновить».", err.message),
                    );
                } else {
                    self.error = err.message;
                }
            }
            Event::Assignments(Ok(items)) => {
                self.loading.assignments = false;
                self.online = Some(true);
                self.last_sync = Some(self.now);
                self.assignments = items;
            }
            Event::Assignments(Err(err)) => {
                self.loading.assignments = false;
                if err.unauthorized() {
                    self.recover_session();
                } else {
                    self.online = Some(false);
                    self.error = err.message;
                }
            }
            Event::Catalog(Ok(items)) => {
                self.loading.catalog = false;
                self.catalog_error.clear();
                self.catalog_from_cache = false;
                save_catalog_cache(&self.config_dir, &items);
                self.catalog = items;
            }
            Event::Catalog(Err(err)) => {
                self.loading.catalog = false;
                self.catalog_error = err.message.clone();
                if err.status.is_none() {
                    self.online = Some(false);
                }
            }
            Event::Files(Ok(items)) => {
                self.loading.files = false;
                self.online = Some(true);
                self.files = items;
            }
            Event::Files(Err(err)) => {
                self.loading.files = false;
                if err.unauthorized() {
                    self.recover_session();
                } else if err.status.is_none() {
                    self.online = Some(false);
                }
            }
            Event::FileDeleted { file_id, result } => match result {
                Ok(()) => {
                    self.files.retain(|file| file.id != file_id);
                    self.file_states.remove(&file_id);
                    self.toast(ToastKind::Info, "Файл удалён", "Файл убран с сервера");
                }
                Err(err) if err.unauthorized() => self.recover_session(),
                Err(err) => self.toast(ToastKind::Error, "Не удалось удалить файл", &err.message),
            },
            Event::ClientLatest(Ok(latest)) => {
                self.loading.latest = false;
                let update = latest
                    .version
                    .filter(|_| latest.available)
                    .and_then(|version| {
                        let file = version.file?;
                        if crate::model::is_newer(&version.version, crate::VERSION) {
                            Some(UpdateInfo {
                                version: version.version,
                                file,
                            })
                        } else {
                            None
                        }
                    });
                // Во время скачивания обновления список не сбрасывается.
                if update.is_some() || self.update_state == UpdateState::Idle {
                    self.update = update;
                }
            }
            Event::ClientLatest(Err(_)) => {
                self.loading.latest = false;
            }
            Event::PathPicked { mode, path } => {
                let Some(path) = path else {
                    self.pending_save = None;
                    return;
                };
                if mode == PickMode::Folder {
                    let folder = path.to_string_lossy().into_owned();
                    self.config.download_dir = folder.clone();
                    self.save_config();
                    self.toast(ToastKind::Success, "Папка загрузок изменена", &folder);
                } else if mode == PickMode::Save {
                    if let Some(pending) = self.pending_save.take() {
                        let key = path.to_string_lossy().into_owned();
                        let flag = self.service.start_save_as(
                            self.config.server_url.clone(),
                            self.token.clone(),
                            pending.file,
                            path.clone(),
                        );
                        self.file_cancels.insert(key.clone(), flag);
                        self.save_states.insert(
                            key,
                            FileState::Downloading {
                                downloaded: 0,
                                total: 0,
                                speed: 0.0,
                            },
                        );
                    }
                } else {
                    self.start_upload(path);
                }
            }
            Event::Reported { .. } => {}
            Event::InstallStarted { version_id } => {
                if let Some(ItemState::Installing { path }) = self.states.get(&version_id).cloned()
                {
                    self.states
                        .insert(version_id, ItemState::Installing { path });
                }
            }
            Event::Installed { version_id, result } => match result {
                Ok(InstallOutcome::Finished { exit_code }) => {
                    let path = self.path_of(&version_id);
                    if exit_code == 0 {
                        self.states
                            .insert(version_id, ItemState::Installed { path });
                        self.toast(
                            ToastKind::Success,
                            "Установка завершена",
                            "Установщик закрылся без ошибок",
                        );
                    } else {
                        let message = format!("Установщик завершился с кодом {exit_code}");
                        self.states.insert(
                            version_id,
                            ItemState::Failed {
                                message: message.clone(),
                            },
                        );
                        self.toast(ToastKind::Error, "Установка не завершена", &message);
                    }
                }
                Ok(InstallOutcome::Untracked) => {
                    let path = self.path_of(&version_id);
                    self.states
                        .insert(version_id, ItemState::AwaitingConfirmation { path });
                    self.toast(
                        ToastKind::Info,
                        "Файл открыт",
                        "Подтвердите завершение в клиенте, когда окно программы закроется",
                    );
                }
                Err(message) => {
                    self.states.insert(
                        version_id,
                        ItemState::Failed {
                            message: message.clone(),
                        },
                    );
                    self.toast(ToastKind::Error, "Не удалось запустить файл", &message);
                }
            },
            Event::Revoked(Ok(())) => {
                self.clear_token();
                self.guest = true;
                self.toast(
                    ToastKind::Info,
                    "Регистрация отозвана",
                    "Устройство отключено от сервера",
                );
                self.register_guest();
            }
            Event::Revoked(Err(err)) => {
                if err.unauthorized() {
                    self.recover_session();
                } else {
                    self.toast(
                        ToastKind::Error,
                        "Не удалось отозвать регистрацию",
                        &err.message,
                    );
                }
            }
            Event::Heartbeat(Ok(reply)) => {
                self.online = Some(true);
                let interval = reply.heartbeat_interval_seconds.clamp(15, 3600);
                if interval != self.config.heartbeat_interval_seconds || !reply.heartbeat_enabled {
                    self.config.heartbeat_interval_seconds = interval;
                    if !reply.heartbeat_enabled && self.config.heartbeat_enabled {
                        self.config.heartbeat_enabled = false;
                        self.toast(
                            ToastKind::Info,
                            "Heartbeat отключён",
                            "Пользователь отключил отметки активности в личном кабинете",
                        );
                    }
                    self.save_config();
                }
            }
            Event::Heartbeat(Err(err)) => {
                if err.unauthorized() {
                    self.recover_session();
                } else {
                    self.online = Some(false);
                }
            }
            Event::DownloadProgress {
                version_id,
                downloaded,
                total,
                speed,
            } => {
                self.states.insert(
                    version_id,
                    ItemState::Downloading {
                        downloaded,
                        total,
                        speed,
                    },
                );
            }
            Event::DownloadDone { version_id, result } => {
                self.cancels.remove(&version_id);
                match result {
                    Ok(outcome) => {
                        let path = outcome.path().to_path_buf();
                        let message = if matches!(outcome, DownloadOutcome::Cached(_)) {
                            "Файл уже скачан и проверен"
                        } else if outcome.resumed() {
                            "Загрузка продолжена с места остановки"
                        } else {
                            "Контрольная сумма совпала"
                        };
                        self.states
                            .insert(version_id.clone(), ItemState::Ready { path: path.clone() });
                        self.toast(ToastKind::Success, "Файл готов", message);
                        let name = self.name_of_version(&version_id);
                        self.make_shortcut(&path, &name, &format!("{name} — скачано через ARC"));
                    }
                    Err(DownloadError::Cancelled) => {
                        self.states.insert(version_id, ItemState::Cancelled);
                        self.toast(
                            ToastKind::Info,
                            "Загрузка отменена",
                            "Скачивание можно продолжить позже",
                        );
                    }
                    Err(err) => {
                        self.states.insert(
                            version_id,
                            ItemState::Failed {
                                message: err.to_string(),
                            },
                        );
                        self.toast(
                            ToastKind::Error,
                            "Не удалось скачать файл",
                            &err.to_string(),
                        );
                    }
                }
            }
            Event::FileDownloadProgress {
                file_id,
                downloaded,
                total,
                speed,
            } => {
                let state = FileState::Downloading {
                    downloaded,
                    total,
                    speed,
                };
                match self.save_states.entry(file_id) {
                    std::collections::hash_map::Entry::Occupied(mut slot) => {
                        slot.insert(state);
                    }
                    std::collections::hash_map::Entry::Vacant(slot) => {
                        self.file_states.insert(slot.key().clone(), state);
                    }
                }
            }
            Event::FileDownloadDone { file_id, result } => {
                self.file_cancels.remove(&file_id);
                let saved_outside = self.save_states.remove(&file_id).is_some();
                match result {
                    Ok(outcome) => {
                        let path = outcome.path().to_path_buf();
                        if saved_outside {
                            self.toast(
                                ToastKind::Success,
                                "Файл сохранён",
                                &path.display().to_string(),
                            );
                        } else {
                            self.file_states
                                .insert(file_id, FileState::Ready { path: path.clone() });
                            self.toast(
                                ToastKind::Success,
                                "Файл готов",
                                "Контрольная сумма совпала",
                            );
                            let name = path
                                .file_stem()
                                .map(|stem| stem.to_string_lossy().into_owned())
                                .unwrap_or_else(|| "Файл".to_owned());
                            self.make_shortcut(&path, &name, "Скачано через ARC");
                        }
                    }
                    Err(DownloadError::Cancelled) => {
                        if !saved_outside {
                            self.file_states.insert(file_id, FileState::Cancelled);
                        }
                    }
                    Err(err) => {
                        let message = err.to_string();
                        let state = FileState::Failed {
                            message: message.clone(),
                        };
                        if saved_outside {
                            self.save_states.insert(file_id, state);
                        } else {
                            self.file_states.insert(file_id, state);
                        }
                        self.toast(ToastKind::Error, "Не удалось скачать файл", &message);
                    }
                }
            }
            Event::UploadProgress {
                file_id,
                uploaded,
                total,
                speed,
            } => {
                let name = match self.file_states.get(&file_id) {
                    Some(FileState::Uploading { name, .. }) => name.clone(),
                    _ => String::new(),
                };
                self.file_states.insert(
                    file_id,
                    FileState::Uploading {
                        name,
                        uploaded,
                        total,
                        speed,
                    },
                );
            }
            Event::UploadDone { file_id, result } => {
                self.file_cancels.remove(&file_id);
                self.file_states.remove(&file_id);
                match result {
                    Ok(file) => {
                        self.toast(
                            ToastKind::Success,
                            "Файл отправлен",
                            &format!("{} — ссылка готова", file.filename),
                        );
                        self.files.retain(|known| known.id != file.id);
                        self.files.insert(0, file);
                    }
                    Err(UploadError::Cancelled) => {
                        self.toast(ToastKind::Info, "Отправка отменена", "");
                    }
                    Err(err) => {
                        if matches!(&err, UploadError::Api(api) if api.unauthorized()) {
                            self.recover_session();
                        }
                        self.toast(
                            ToastKind::Error,
                            "Не удалось отправить файл",
                            &err.to_string(),
                        );
                    }
                }
            }
            Event::UpdateProgress {
                downloaded,
                total,
                speed,
            } => {
                self.update_progress = (downloaded, total, speed);
            }
            Event::UpdateDone { result } => match result {
                Ok(staged) => {
                    let exe =
                        std::env::current_exe().unwrap_or_else(|_| PathBuf::from("arc-client.exe"));
                    match crate::update::install(&staged, &exe) {
                        Ok(()) => {
                            self.update_state = UpdateState::Installing;
                            // Новая версия запускается помощником сразу после выхода.
                            std::process::exit(0);
                        }
                        Err(message) => {
                            self.update_state = UpdateState::Idle;
                            self.toast(ToastKind::Error, "Не удалось обновить", &message);
                        }
                    }
                }
                Err(message) => {
                    self.update_state = UpdateState::Idle;
                    self.toast(ToastKind::Error, "Не удалось скачать обновление", &message);
                }
            },
        }
    }

    fn path_of(&self, version_id: &str) -> PathBuf {
        match self.states.get(version_id) {
            Some(ItemState::Installing { path })
            | Some(ItemState::Ready { path })
            | Some(ItemState::AwaitingConfirmation { path })
            | Some(ItemState::Installed { path }) => path.clone(),
            _ => PathBuf::new(),
        }
    }

    fn draw_splash(&mut self, ui: &mut egui::Ui, p: Palette) {
        let t = progress(self.now, self.started_at, SPLASH_SECONDS * 0.8);
        let size = 92.0;
        let center = ui.available_size() / 2.0;
        let rect =
            egui::Rect::from_center_size(egui::pos2(center.x, center.y), egui::vec2(size, size));
        icons::logo(ui.painter(), rect, p.text, p.layer, ease_in_out_cubic(t));
        let alpha = ease_out_cubic(progress(self.now, self.started_at + 0.25, 0.5));
        ui.painter().text(
            rect.center() + egui::vec2(0.0, size / 2.0 + 18.0),
            egui::Align2::CENTER_TOP,
            "ARC",
            font(700, 24.0),
            p.text.gamma_multiply(alpha),
        );
        ui.painter().text(
            rect.center() + egui::vec2(0.0, size / 2.0 + 52.0),
            egui::Align2::CENTER_TOP,
            "Клиент",
            font(400, 14.0),
            p.text_muted.gamma_multiply(alpha),
        );
        ui.ctx().request_repaint_after(Duration::from_millis(16));
    }

    pub(crate) fn draw_header(&mut self, ui: &mut egui::Ui, p: Palette) {
        let width = ui.available_width();
        let (rect, _) = ui.allocate_exact_size(egui::vec2(width, 60.0), egui::Sense::hover());
        let painter = ui.painter().clone();
        painter.rect_filled(rect, egui::Rounding::ZERO, p.layer);
        painter.line_segment(
            [rect.left_bottom(), rect.right_bottom()],
            egui::Stroke::new(1.0_f32, p.border),
        );
        let inner = rect.shrink2(egui::vec2(20.0, 10.0));
        let mut header_ui = ui.new_child(egui::UiBuilder::new().max_rect(inner));
        let ui = &mut header_ui;
        {
            let mut kit = UiKit::new(ui, p, 1.0, self.config.animations);
            kit.row(|kit| {
                let (logo_rect, _) = kit
                    .ui
                    .allocate_exact_size(egui::vec2(38.0, 38.0), egui::Sense::hover());
                icons::logo(kit.ui.painter(), logo_rect, p.text, p.layer, 1.0);
                kit.text("ARC", 700, 18.0, p.text);
                kit.ui.add_space(6.0);
                let syncing = self.loading.assignments || self.loading.catalog;
                let connected = match (self.online, self.token.is_some(), self.guest) {
                    (Some(true), true, true) => "Подключено · гость",
                    (Some(true), true, false) => "Подключено · аккаунт",
                    _ => "Подключение…",
                };
                let (dot_color, pulsing, label) = match (self.online, syncing) {
                    (_, true) => (p.info, true, "Синхронизация…"),
                    (Some(true), false) => (p.ok, true, connected),
                    (Some(false), false) => (p.danger, false, "Нет связи"),
                    (None, false) => (p.text_faint, false, "Не подключено"),
                };
                kit.status_dot(dot_color, pulsing);
                kit.text(label, 400, 13.0, p.text_muted);
                kit.spacer_for(&[36.0, 36.0]);
                if kit
                    .icon_button(
                        "header-refresh",
                        icons::refresh,
                        "Обновить список",
                        !syncing,
                    )
                    .clicked()
                {
                    self.refresh();
                    if self.token.is_none() && !self.loading.register {
                        self.register_guest();
                    }
                }
                if kit
                    .icon_button(
                        "header-settings",
                        icons::gear,
                        "Настройки",
                        self.screen != Screen::Settings,
                    )
                    .clicked()
                {
                    self.go(Screen::Settings);
                }
            });
        }
    }

    pub(crate) fn draw_toasts(&mut self, ctx: &egui::Context, p: Palette) {
        if self.toasts.is_empty() {
            return;
        }
        let now = self.now;
        let animations = self.config.animations;
        egui::Area::new(egui::Id::new("arc-toasts"))
            .anchor(egui::Align2::RIGHT_BOTTOM, egui::vec2(-20.0, -20.0))
            .show(ctx, |ui| {
                for toast in self.toasts.iter().rev() {
                    let appear = if animations {
                        ease_out_cubic(progress(now, toast.created_at, 0.28))
                    } else {
                        1.0
                    };
                    let vanish = 1.0 - progress(now, toast.created_at + toast.ttl - 0.3, 0.3);
                    let alpha = appear * vanish;
                    ui.with_layout(egui::Layout::top_down(egui::Align::Max), |ui| {
                        ui.add_space((1.0 - appear) * 36.0);
                        let color = match toast.kind {
                            ToastKind::Success => p.ok,
                            ToastKind::Info => p.info,
                            ToastKind::Error => p.danger,
                        };
                        let kit = UiKit::new(ui, p, alpha, animations);
                        kit.card()
                            .rounding(egui::Rounding::same(12.0))
                            .show(kit.ui, |ui| {
                                ui.set_width(320.0);
                                ui.with_layout(egui::Layout::top_down(egui::Align::Min), |ui| {
                                    let mut kit = UiKit::new(ui, p, alpha, animations);
                                    kit.row(|kit| {
                                        kit.icon(
                                            match toast.kind {
                                                ToastKind::Success => icons::check,
                                                ToastKind::Info => icons::info,
                                                ToastKind::Error => icons::warning,
                                            },
                                            18.0,
                                            color,
                                        );
                                        kit.text(&toast.title, 600, 14.0, p.text);
                                    });
                                    if !toast.message.is_empty() {
                                        kit.paragraph(&toast.message, 400, 13.0, p.text_muted);
                                    }
                                });
                            });
                    });
                }
            });
    }

    pub(crate) fn draw_exit_dialog(&mut self, ctx: &egui::Context, p: Palette) {
        let Some(mut dialog) = self.exit_dialog.take() else {
            return;
        };
        let mut confirm = false;
        let mut cancel = false;
        let mut normal = dialog.normal_mode;
        egui::Window::new("Завершение работы")
            .collapsible(false)
            .resizable(false)
            .anchor(egui::Align2::CENTER_CENTER, egui::vec2(0.0, 0.0))
            .show(ctx, |ui| {
                ui.set_width(560.0);
                let mut kit = UiKit::new(ui, p, 1.0, false);
                kit.paragraph(
                    "Режим «Чистый выход»: всё, что создал клиент, будет удалено, а программа удалит себя с компьютера.",
                    400,
                    13.5,
                    p.text,
                );
                kit.ui.add_space(6.0);
                for (index, item) in dialog.plan.items.iter_mut().enumerate() {
                    let title = item.title.clone();
                    let detail = item.detail.clone();
                    if item.locked {
                        // Пункт нельзя снять: иначе «чистый выход» теряет смысл.
                        item.selected = true;
                        kit.row(|kit| {
                            kit.icon(icons::check, 16.0, p.ok);
                            kit.column(|kit| {
                                kit.text(&title, 500, 13.0, p.text);
                                if !detail.is_empty() {
                                    kit.paragraph(&detail, 400, 12.0, p.text_faint);
                                }
                            });
                        });
                    } else {
                        // Выбор пользователя хранится в `defaults`: при обычном
                        // режиме галочки снимаются, а после возврата возвращаются.
                        let mut value = !normal && dialog.defaults.get(index).copied().unwrap_or(true);
                        let mut changed = false;
                        kit.row(|kit| {
                            if kit.toggle(("exit-item", index), &mut value) {
                                changed = true;
                            }
                            kit.column(|kit| {
                                kit.text(&title, 500, 13.0, p.text);
                                if !detail.is_empty() {
                                    kit.paragraph(&detail, 400, 12.0, p.text_faint);
                                }
                            });
                        });
                        if changed {
                            if let Some(slot) = dialog.defaults.get_mut(index) {
                                *slot = value;
                            }
                        }
                        item.selected = !normal && dialog.defaults.get(index).copied().unwrap_or(true);
                    }
                }
                kit.ui.add_space(6.0);
                kit.divider();
                kit.row(|kit| {
                    kit.column(|kit| {
                        kit.text("Обычный режим — ничего не удалять", 500, 13.0, p.text);
                        kit.paragraph(
                            "Программа, настройки и скачанные файлы останутся на компьютере.",
                            400,
                            12.0,
                            p.text_faint,
                        );
                    });
                    kit.spacer_for(&[44.0]);
                    kit.toggle("exit-normal", &mut normal);
                });
                kit.ui.add_space(8.0);
                kit.row(|kit| {
                    let (cancel_width, confirm_width) = (
                        kit.button_width("Отмена"),
                        kit.button_width(if normal {
                            "Выйти"
                        } else {
                            "Удалить и выйти"
                        }),
                    );
                    kit.spacer_for(&[cancel_width, confirm_width]);
                    if kit
                        .button("exit-cancel", "Отмена", ButtonKind::Ghost, true)
                        .clicked()
                    {
                        cancel = true;
                    }
                    if kit
                        .button(
                            "exit-confirm",
                            if normal {
                                "Выйти"
                            } else {
                                "Удалить и выйти"
                            },
                            if normal {
                                ButtonKind::Primary
                            } else {
                                ButtonKind::Danger
                            },
                            true,
                        )
                        .clicked()
                    {
                        confirm = true;
                    }
                });
            });
        dialog.normal_mode = normal;
        if cancel {
            return;
        }
        if confirm {
            self.confirm_exit(dialog);
        } else {
            self.exit_dialog = Some(dialog);
        }
    }

    pub(crate) fn draw_exit_report(&mut self, ctx: &egui::Context, p: Palette) {
        let Some(report) = self.exit_report.take() else {
            return;
        };
        let mut close = false;
        egui::Window::new("Не всё удалось удалить")
            .collapsible(false)
            .resizable(false)
            .anchor(egui::Align2::CENTER_CENTER, egui::vec2(0.0, 0.0))
            .show(ctx, |ui| {
                ui.set_width(560.0);
                let mut kit = UiKit::new(ui, p, 1.0, false);
                kit.paragraph(
                    "Программа закроется, а помощник удалит файл программы и папку настроек. Перечисленное ниже удалить не удалось — удалите вручную.",
                    400,
                    13.0,
                    p.text,
                );
                for problem in &report.failed {
                    kit.row(|kit| {
                        kit.icon(icons::warning, 16.0, p.danger);
                        kit.paragraph(problem, 400, 12.5, p.text_muted);
                    });
                }
                if let Some(message) = &report.helper_error {
                    kit.row(|kit| {
                        kit.icon(icons::warning, 16.0, p.danger);
                        kit.paragraph(message, 400, 12.5, p.text_muted);
                    });
                }
                kit.ui.add_space(8.0);
                kit.row(|kit| {
                    kit.spacer_for(&[kit.button_width("Закрыть программу")]);
                    if kit
                        .button("exit-close", "Закрыть программу", ButtonKind::Primary, true)
                        .clicked()
                    {
                        close = true;
                    }
                });
            });
        if close {
            std::process::exit(0);
        } else {
            self.exit_report = Some(report);
        }
    }

    fn is_dark(&self, system_dark: bool) -> bool {
        match self.config.theme {
            ThemeChoice::System => system_dark,
            ThemeChoice::Light => false,
            ThemeChoice::Dark => true,
        }
    }
}

impl eframe::App for ArcApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.draw(ctx);
    }
}

impl ArcApp {
    pub fn draw(&mut self, ctx: &egui::Context) {
        while let Some(event) = self.service.try_recv() {
            self.handle(event);
        }
        self.now = ctx.input(|input| input.time);
        self.toasts
            .retain(|toast| self.now - toast.created_at < toast.ttl);
        if ctx.input(|input| input.viewport().close_requested()) && !self.closing {
            // Закрытие окна перехватывается: сначала показываем список удаления.
            ctx.send_viewport_cmd(egui::ViewportCommand::CancelClose);
            self.request_exit();
        }
        if self.now - self.window_checked_at >= 1.0 {
            self.window_checked_at = self.now;
            self.save_window(false);
        }
        let system_dark = ctx
            .system_theme()
            .map(|theme| theme == egui::Theme::Dark)
            .unwrap_or_else(|| ctx.style().visuals.dark_mode);
        let dark = self.is_dark(system_dark);
        if self.applied_dark != Some(dark) {
            apply_style(ctx, dark);
            self.applied_dark = Some(dark);
        }
        self.set_title();
        let p = palette(dark);
        egui::CentralPanel::default()
            .frame(egui::Frame::none().fill(p.bg))
            .show(ctx, |ui| {
                if self.now - self.started_at < SPLASH_SECONDS {
                    self.draw_splash(ui, p);
                    return;
                }
                let t = if self.config.animations {
                    ease_out_cubic(progress(self.now, self.changed_at, 0.26))
                } else {
                    1.0
                };
                let alpha = t;
                ui.add_space((1.0 - t) * 10.0);
                if matches!(
                    self.screen,
                    Screen::Main | Screen::Detail | Screen::Settings
                ) {
                    self.draw_header(ui, p);
                }
                let max_width = ui.available_width().min(920.0);
                ui.with_layout(egui::Layout::top_down(egui::Align::Center), |ui| {
                    ui.set_width(max_width);
                    ui.with_layout(egui::Layout::top_down(egui::Align::Min), |ui| {
                        egui::ScrollArea::vertical()
                            .auto_shrink([false, false])
                            .show(ui, |ui| {
                                ui.set_width(max_width);
                                ui.add_space(18.0);
                                match self.screen {
                                    Screen::Eula => self.draw_eula(ui, p, alpha),
                                    Screen::Connect => self.draw_connect(ui, p, alpha),
                                    Screen::Consent => self.draw_consent(ui, p, alpha),
                                    Screen::Register => self.draw_register(ui, p, alpha),
                                    Screen::Main => self.draw_main(ui, p, alpha),
                                    Screen::Detail => self.draw_detail(ui, p, alpha),
                                    Screen::Settings => self.draw_settings(ui, p, alpha),
                                }
                                ui.add_space(28.0);
                            });
                    });
                });
            });
        self.draw_toasts(ctx, p);
        self.draw_exit_dialog(ctx, p);
        self.draw_exit_report(ctx, p);
        ctx.request_repaint_after(Duration::from_millis(250));
    }
}

/// Последний сохранённый каталог: показывается, пока сервер недоступен.
fn load_catalog_cache(dir: &Path) -> Vec<CatalogItem> {
    let Ok(text) = std::fs::read_to_string(dir.join(CACHE_FILE)) else {
        return Vec::new();
    };
    serde_json::from_str(&text).unwrap_or_default()
}

fn save_catalog_cache(dir: &Path, items: &[CatalogItem]) {
    if std::fs::create_dir_all(dir).is_err() {
        return;
    }
    if let Ok(text) = serde_json::to_string(items) {
        let _ = std::fs::write(dir.join(CACHE_FILE), text);
    }
}

pub(crate) fn confirm_row(
    kit: &mut UiKit<'_>,
    id: &str,
    question: &str,
    yes: &str,
    no: &str,
) -> Option<bool> {
    let mut answer = None;
    kit.paragraph(question, 400, 13.0, kit.p.text_muted);
    kit.ui.add_space(4.0);
    let (no_width, yes_width) = (kit.button_width(no), kit.button_width(yes));
    kit.row(|kit| {
        kit.spacer_for(&[no_width, yes_width]);
        if kit
            .button((id, "no"), no, ButtonKind::Ghost, true)
            .clicked()
        {
            answer = Some(false);
        }
        if kit
            .button((id, "yes"), yes, ButtonKind::Danger, true)
            .clicked()
        {
            answer = Some(true);
        }
    });
    answer
}

pub(crate) fn error_line(kit: &mut UiKit<'_>, message: &str) {
    if message.is_empty() {
        return;
    }
    kit.row(|kit| {
        kit.icon(icons::warning, 16.0, kit.p.danger);
        kit.paragraph(message, 400, 13.0, kit.p.danger);
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn item_state_holds_paths() {
        let path = PathBuf::from("/tmp/arc/demo.exe");
        let state = ItemState::Ready { path: path.clone() };
        assert_eq!(state, ItemState::Ready { path });
        assert_ne!(state, ItemState::Cancelled);
    }

    #[test]
    fn loading_reports_activity() {
        let mut loading = Loading::default();
        assert!(!loading.any());
        loading.files = true;
        assert!(loading.any());
    }

    #[test]
    fn network_errors_have_no_status() {
        let err = crate::api::ApiError::local("нет связи");
        assert!(err.status.is_none());
        assert!(!err.unauthorized());
    }

    #[test]
    fn catalog_cache_round_trips() {
        let dir = std::env::temp_dir().join(format!("arc-cache-{}", config::new_device_uid()));
        std::fs::create_dir_all(&dir).unwrap();
        let items: Vec<CatalogItem> =
            serde_json::from_str(r#"[{"slug":"demo","name":"Демо","latest":null}]"#).unwrap();
        save_catalog_cache(&dir, &items);
        assert_eq!(load_catalog_cache(&dir).len(), 1);
        std::fs::write(dir.join(CACHE_FILE), "{").unwrap();
        assert!(load_catalog_cache(&dir).is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn update_info_is_only_set_for_newer_versions() {
        assert!(crate::model::is_newer("0.4.1", "0.4.0"));
        assert!(!crate::model::is_newer("0.4.0", "0.4.0"));
    }
}
