//! Графический интерфейс клиента ARC: состояние, события, верхняя панель и уведомления.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use eframe::egui;

use crate::api::{DownloadError, DownloadOutcome, CLIENT_VERSION};
use crate::config::{self, ClientConfig, ServerSource, ThemeChoice};
use crate::installer::InstallOutcome;
use crate::model::{CatalogItem, FileInfo, InstallStatus, PrivacyInfo, RegisterRequest};
use crate::secret;
use crate::service::{Event, Service, Task};
use crate::ui::anim::{ease_in_out_cubic, ease_out_cubic, progress};
use crate::ui::icons;
use crate::ui::theme::{apply_style, font, install_fonts, palette, Palette};
use crate::ui::widgets::{ButtonKind, UiKit};

const SPLASH_SECONDS: f64 = 1.1;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Screen {
    Connect,
    Consent,
    Register,
    Main,
    Detail,
    Settings,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tab {
    Assigned,
    Catalog,
}

#[derive(Debug, Clone, PartialEq)]
pub enum ItemState {
    Downloading {
        downloaded: u64,
        total: u64,
        speed: f64,
    },
    /// Файл скачан и проверен.
    Ready {
        path: PathBuf,
    },
    Installing {
        path: PathBuf,
    },
    /// Установщик запущен через оболочку Windows: завершение подтверждает пользователь.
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
}

impl Loading {
    pub fn any(&self) -> bool {
        self.privacy || self.register || self.assignments || self.catalog
    }
}

pub struct ArcApp {
    pub service: Service,
    pub config: ClientConfig,
    pub config_dir: PathBuf,
    pub token: Option<String>,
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
    pub selected: Option<String>,
    pub states: HashMap<String, ItemState>,
    pub cancels: HashMap<String, Arc<AtomicBool>>,
    pub loading: Loading,
    pub online: Option<bool>,
    pub last_sync: Option<f64>,
    pub toasts: Vec<Toast>,
    pub toast_seq: u64,
    pub server_input: String,
    /// Откуда взят адрес сервера: параметр, файл рядом с программой, настройки или умолчание.
    pub server_source: ServerSource,
    /// Предупреждение о файле `arc-client.json` (не прочитан или не разобран).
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
    /// Высота карточки на экранах подключения — для центрирования по вертикали.
    pub card_height: f32,
    pub card_height_screen: Option<Screen>,
}

/// Запускает окно клиента.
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
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([980.0, 660.0])
            .with_min_inner_size([780.0, 540.0])
            .with_title("ARC Client")
            .with_icon(Arc::new(icon)),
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

    /// Создаёт приложение без окна: для проверок и снимков интерфейса.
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
        let server_input = config.server_url.clone();
        let name_input = config.device_name.clone();
        let screen = if token.is_some() && !config.server_url.is_empty() {
            Screen::Main
        } else {
            Screen::Connect
        };
        let service = Service::new(ctx.clone());
        let now = ctx.input(|input| input.time);
        let mut app = Self {
            service,
            config,
            config_dir,
            token,
            screen,
            tab: Tab::Assigned,
            now,
            started_at: now,
            changed_at: now,
            list_shown_at: now,
            applied_dark: None,
            privacy: None,
            assignments: Vec::new(),
            catalog: Vec::new(),
            selected: None,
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
        };
        if app.screen == Screen::Main {
            app.start_session();
        }
        app
    }

    // --- Переходы и служебное ---

    /// Отступ сверху, который центрирует карточку на экране подключения.
    ///
    /// Высота карточки известна только после отрисовки, поэтому берётся из
    /// прошлого кадра; при первом показе карточка рисуется у верхнего края.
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

    /// Сессия с токеном: синхронизация и heartbeat.
    fn start_session(&mut self) {
        let Some(token) = self.token.clone() else {
            return;
        };
        self.refresh();
        self.service.set_heartbeat(
            &self.config.server_url,
            &token,
            self.config.heartbeat_interval_seconds,
            self.config.heartbeat_enabled,
        );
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
        self.service.send(Task::Catalog {
            base_url: self.config.server_url.clone(),
        });
    }

    fn forget_token(&mut self) {
        self.token = None;
        let _ = secret::clear_token(&self.config_dir);
        self.service.stop_heartbeat();
        self.assignments.clear();
        self.catalog.clear();
        self.states.clear();
        self.cancels.clear();
        self.online = None;
        self.last_sync = None;
        self.privacy = None;
        self.consent_checked = false;
        self.code_input.clear();
    }

    fn on_token_revoked(&mut self) {
        self.forget_token();
        self.go(Screen::Connect);
        self.error =
            "Регистрация устройства отозвана. Получите новый код в личном кабинете.".to_owned();
    }

    // --- Действия пользователя ---

    pub(crate) fn submit_server(&mut self) {
        let server = self.server_input.trim().to_owned();
        if server.is_empty() {
            self.error = "Укажите адрес сервера ARC".to_owned();
            return;
        }
        self.error.clear();
        self.loading.privacy = true;
        self.config.server_url = server.clone();
        self.service.send(Task::Privacy { base_url: server });
    }

    pub(crate) fn submit_consent(&mut self) {
        if !self.consent_checked {
            self.error = "Для продолжения нужно подтвердить согласие".to_owned();
            return;
        }
        self.error.clear();
        self.go(Screen::Register);
    }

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

    /// Пользователь подтверждает, что установщик, запущенный через оболочку, завершился.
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

    pub(crate) fn sign_out(&mut self) {
        self.forget_token();
        self.go(Screen::Connect);
        self.toast(
            ToastKind::Info,
            "Вы вышли",
            "Токен устройства удалён с компьютера",
        );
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

    // --- События фоновых потоков ---

    fn handle(&mut self, event: Event) {
        match event {
            Event::Privacy(Ok(info)) => {
                self.loading.privacy = false;
                self.error.clear();
                self.privacy = Some(info);
                self.go(Screen::Consent);
            }
            Event::Privacy(Err(err)) => {
                self.loading.privacy = false;
                self.error = err.message;
            }
            Event::Registered(Ok(reply)) => {
                self.loading.register = false;
                self.error.clear();
                if let Err(message) = secret::store_token(&self.config_dir, &reply.token) {
                    self.error = message;
                    return;
                }
                self.token = Some(reply.token);
                self.config.heartbeat_interval_seconds =
                    reply.heartbeat_interval_seconds.clamp(15, 3600);
                self.config.heartbeat_enabled = true;
                if let Some(privacy) = &self.privacy {
                    self.config.consent_version = privacy.consent_version.clone();
                }
                self.save_config();
                self.go(Screen::Main);
                self.start_session();
                self.toast(
                    ToastKind::Success,
                    "Устройство зарегистрировано",
                    "Назначенные приложения появятся в списке",
                );
            }
            Event::Registered(Err(err)) => {
                self.loading.register = false;
                self.error = err.message;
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
                    self.on_token_revoked();
                } else {
                    self.online = Some(false);
                    self.error = err.message;
                }
            }
            Event::Catalog(Ok(items)) => {
                self.loading.catalog = false;
                self.catalog = items;
            }
            Event::Catalog(Err(err)) => {
                self.loading.catalog = false;
                if err.status.is_none() {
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
                        self.states.insert(version_id, ItemState::Ready { path });
                        self.toast(ToastKind::Success, "Файл готов", message);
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
                        "Установщик запущен",
                        "Подтвердите завершение установки в клиенте, когда окно установщика закроется",
                    );
                }
                Err(message) => {
                    self.states.insert(
                        version_id,
                        ItemState::Failed {
                            message: message.clone(),
                        },
                    );
                    self.toast(ToastKind::Error, "Не удалось запустить установку", &message);
                }
            },
            Event::Reported { .. } => {}
            Event::Revoked(Ok(())) => {
                self.forget_token();
                self.go(Screen::Connect);
                self.toast(
                    ToastKind::Info,
                    "Регистрация отозвана",
                    "Устройство отключено от сервера",
                );
            }
            Event::Revoked(Err(err)) => {
                if err.unauthorized() {
                    self.on_token_revoked();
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
                    self.on_token_revoked();
                } else {
                    self.online = Some(false);
                }
            }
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

    // --- Отрисовка ---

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
        // `new_child` не выделяет место в родителе: высоту шапки уже выделили выше.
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
                let (dot_color, pulsing, label) = match (self.online, syncing) {
                    (_, true) => (p.info, true, "Синхронизация…"),
                    (Some(true), false) => (p.ok, true, "В сети"),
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

    fn draw_toasts(&mut self, ctx: &egui::Context, p: Palette) {
        if self.toasts.is_empty() {
            return;
        }
        let now = self.now;
        let animations = self.config.animations;
        egui::Area::new(egui::Id::new("arc-toasts"))
            .anchor(egui::Align2::RIGHT_BOTTOM, egui::vec2(-20.0, -20.0))
            .show(ctx, |ui| {
                // Область привязана к правому нижнему углу и растёт вверх за счёт
                // размера прошлого кадра; компоновка снизу вверх здесь нестабильна.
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
                        let (color, soft) = match toast.kind {
                            ToastKind::Success => (p.ok, p.ok_soft),
                            ToastKind::Info => (p.info, p.info_soft),
                            ToastKind::Error => (p.danger, p.danger_soft),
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
                                    let _ = soft;
                                    if !toast.message.is_empty() {
                                        kit.paragraph(&toast.message, 400, 13.0, p.text_muted);
                                    }
                                });
                            });
                    });
                }
            });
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
    /// Один кадр интерфейса: события, тема, экраны, уведомления.
    pub fn draw(&mut self, ctx: &egui::Context) {
        while let Some(event) = self.service.try_recv() {
            self.handle(event);
        }
        self.now = ctx.input(|input| input.time);
        self.toasts
            .retain(|toast| self.now - toast.created_at < toast.ttl);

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
                // `ui.horizontal` выделяет под строку только высоту кнопки, поэтому
                // для прокручиваемой области нужна компоновка на всю высоту.
                let max_width = ui.available_width().min(920.0);
                ui.with_layout(egui::Layout::top_down(egui::Align::Center), |ui| {
                    ui.set_width(max_width);
                    // Внутри колонки текст выравнивается по левому краю.
                    ui.with_layout(egui::Layout::top_down(egui::Align::Min), |ui| {
                        egui::ScrollArea::vertical()
                            .auto_shrink([false, false])
                            .show(ui, |ui| {
                                ui.set_width(max_width);
                                ui.add_space(18.0);
                                match self.screen {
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
        // В покое интерфейс не перерисовывается чаще четырёх раз в секунду.
        ctx.request_repaint_after(Duration::from_millis(250));
    }
}

/// Диалог подтверждения: вопрос и две кнопки под ним.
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

/// Сообщение об ошибке в карточке.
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
        let state = ItemState::Ready {
            path: PathBuf::from("C:/tmp/demo.exe"),
        };
        assert_eq!(
            state,
            ItemState::Ready {
                path: PathBuf::from("C:/tmp/demo.exe")
            }
        );
        assert_ne!(state, ItemState::Cancelled);
    }

    #[test]
    fn loading_reports_activity() {
        let mut loading = Loading::default();
        assert!(!loading.any());
        loading.catalog = true;
        assert!(loading.any());
    }

    #[test]
    fn network_errors_have_no_status() {
        assert_eq!(crate::api::ApiError::local("нет связи").status, None);
        assert_eq!(
            crate::api::ApiError {
                status: Some(500),
                message: "ошибка".to_owned()
            }
            .status,
            Some(500)
        );
    }
}
