//! Фоновая работа: запросы к серверу, загрузка и отправка файлов, отметки
//! активности. Интерфейс не блокируется: результаты приходят событиями.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use eframe::egui;

use crate::api::{Api, ApiError, DownloadError, DownloadOutcome, UploadError};
use crate::installer::{self, InstallOutcome};
use crate::model::{
    CatalogItem, ClientLatest, FileInfo, HeartbeatResponse, InstallStatus, PrivacyInfo,
    RegisterRequest, RegisterResponse, SharedFile,
};

/// Что именно выбирает пользователь в системном диалоге.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PickMode {
    /// Существующий файл для отправки.
    Open,
    /// Место для сохранения файла.
    Save,
    /// Папка для загрузок.
    Folder,
}

#[derive(Debug, Clone)]
pub enum Task {
    Privacy {
        base_url: String,
    },
    Register {
        base_url: String,
        request: RegisterRequest,
    },
    Assignments {
        base_url: String,
        token: String,
    },
    Catalog {
        base_url: String,
    },
    Files {
        base_url: String,
        token: Option<String>,
    },
    DeleteFile {
        base_url: String,
        token: String,
        file_id: String,
    },
    ClientLatest {
        base_url: String,
    },
    Report {
        base_url: String,
        token: String,
        version_id: String,
        status: InstallStatus,
        detail: String,
    },
    Install {
        base_url: String,
        token: Option<String>,
        version_id: String,
        path: PathBuf,
    },
    Revoke {
        base_url: String,
        token: String,
    },
}

#[derive(Debug)]
pub enum Event {
    Privacy(Result<PrivacyInfo, ApiError>),
    Registered(Result<RegisterResponse, ApiError>),
    Assignments(Result<Vec<CatalogItem>, ApiError>),
    Catalog(Result<Vec<CatalogItem>, ApiError>),
    Files(Result<Vec<SharedFile>, ApiError>),
    FileDeleted {
        file_id: String,
        result: Result<(), ApiError>,
    },
    ClientLatest(Result<ClientLatest, ApiError>),
    PathPicked {
        mode: PickMode,
        path: Option<PathBuf>,
    },
    Reported {
        version_id: String,
        status: InstallStatus,
        result: Result<(), ApiError>,
    },
    InstallStarted {
        version_id: String,
    },
    Installed {
        version_id: String,
        result: Result<InstallOutcome, String>,
    },
    Revoked(Result<(), ApiError>),
    Heartbeat(Result<HeartbeatResponse, ApiError>),
    DownloadProgress {
        version_id: String,
        downloaded: u64,
        total: u64,
        speed: f64,
    },
    DownloadDone {
        version_id: String,
        result: Result<DownloadOutcome, DownloadError>,
    },
    FileDownloadProgress {
        file_id: String,
        downloaded: u64,
        total: u64,
        speed: f64,
    },
    FileDownloadDone {
        file_id: String,
        result: Result<DownloadOutcome, DownloadError>,
    },
    UploadProgress {
        file_id: String,
        uploaded: u64,
        total: u64,
        speed: f64,
    },
    UploadDone {
        file_id: String,
        result: Result<SharedFile, UploadError>,
    },
    UpdateProgress {
        downloaded: u64,
        total: u64,
        speed: f64,
    },
    UpdateDone {
        result: Result<PathBuf, String>,
    },
}

struct HeartbeatState {
    base_url: String,
    token: String,
    interval: u64,
    enabled: bool,
    generation: u64,
    stop: bool,
}

struct HeartbeatShared {
    state: Mutex<HeartbeatState>,
    changed: Condvar,
}

pub struct Service {
    tasks: Sender<Task>,
    events: Receiver<Event>,
    event_tx: Sender<Event>,
    ctx: egui::Context,
    heartbeat: Arc<HeartbeatShared>,
}

/// Что именно скачивается: от этого зависит, какие события уйдут в интерфейс.
#[derive(Debug, Clone)]
enum Key {
    Version(String),
    Shared(String),
    Update,
}

#[derive(Debug, Clone)]
enum Target {
    /// Папка: файл сохраняется под своим именем.
    Dir(PathBuf),
    /// Точный путь («Сохранить как…», обновление клиента).
    Exact(PathBuf),
}

impl Service {
    pub fn new(ctx: egui::Context) -> Self {
        let (tasks, task_rx) = channel::<Task>();
        let (event_tx, events) = channel::<Event>();
        let shared = Arc::new(HeartbeatShared {
            state: Mutex::new(HeartbeatState {
                base_url: String::new(),
                token: String::new(),
                interval: 300,
                enabled: false,
                generation: 0,
                stop: false,
            }),
            changed: Condvar::new(),
        });
        let task_rx = Arc::new(Mutex::new(task_rx));
        for index in 0..2 {
            let rx = Arc::clone(&task_rx);
            let tx = event_tx.clone();
            let ctx = ctx.clone();
            let _ = thread::Builder::new()
                .name(format!("arc-worker-{index}"))
                .spawn(move || worker_loop(rx, tx, ctx));
        }
        let heartbeat = Arc::clone(&shared);
        let tx = event_tx.clone();
        let beat_ctx = ctx.clone();
        let _ = thread::Builder::new()
            .name("arc-heartbeat".to_owned())
            .spawn(move || heartbeat_loop(heartbeat, tx, beat_ctx));
        Self {
            tasks,
            events,
            event_tx,
            ctx,
            heartbeat: shared,
        }
    }

    pub fn context(&self) -> egui::Context {
        self.ctx.clone()
    }

    pub fn send(&self, task: Task) {
        let _ = self.tasks.send(task);
    }

    pub fn try_recv(&self) -> Option<Event> {
        self.events.try_recv().ok()
    }

    /// Скачивание версии приложения в папку загрузок.
    pub fn start_download(
        &self,
        base_url: String,
        token: Option<String>,
        version_id: String,
        file: FileInfo,
        dest_dir: PathBuf,
        config_dir: PathBuf,
    ) -> Arc<AtomicBool> {
        self.spawn_download(
            base_url,
            token,
            Key::Version(version_id),
            file,
            Target::Dir(dest_dir),
            config_dir,
        )
    }

    /// Скачивание общего файла в папку загрузок.
    pub fn start_file_download(
        &self,
        base_url: String,
        token: Option<String>,
        file: SharedFile,
        dest_dir: PathBuf,
        config_dir: PathBuf,
    ) -> Arc<AtomicBool> {
        let key = Key::Shared(file.id.clone());
        self.spawn_download(
            base_url,
            token,
            key,
            file.file_info(),
            Target::Dir(dest_dir),
            config_dir,
        )
    }

    /// Скачивание по пути, выбранному пользователем («Сохранить как…»).
    /// Такой файл не считается созданным клиентом и не удаляется при чистом выходе.
    pub fn start_save_as(
        &self,
        base_url: String,
        token: Option<String>,
        file: FileInfo,
        path: PathBuf,
    ) -> Arc<AtomicBool> {
        self.spawn_download(
            base_url,
            token,
            Key::Shared(path.to_string_lossy().into_owned()),
            file,
            Target::Exact(path),
            PathBuf::new(),
        )
    }

    /// Скачивание новой версии клиента рядом с программой.
    pub fn start_update(&self, base_url: String, file: FileInfo) -> Arc<AtomicBool> {
        let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("arc-client.exe"));
        self.spawn_download(
            base_url,
            None,
            Key::Update,
            file,
            Target::Exact(crate::update::staging_path(&exe)),
            PathBuf::new(),
        )
    }

    fn spawn_download(
        &self,
        base_url: String,
        token: Option<String>,
        key: Key,
        file: FileInfo,
        target: Target,
        config_dir: PathBuf,
    ) -> Arc<AtomicBool> {
        let cancel = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&cancel);
        let tx = self.event_tx.clone();
        let ctx = self.ctx.clone();
        let spawned = thread::Builder::new()
            .name("arc-download".to_owned())
            .spawn(move || {
                download_job(
                    base_url, token, key, file, target, config_dir, flag, tx, ctx,
                )
            });
        if spawned.is_err() {
            cancel.store(true, Ordering::Relaxed);
        }
        cancel
    }

    /// Отправка файла на сервер. `file_id` — ключ для событий интерфейса.
    pub fn start_upload(
        &self,
        base_url: String,
        token: String,
        file_id: String,
        path: PathBuf,
        title: String,
        public: bool,
    ) -> Arc<AtomicBool> {
        let cancel = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&cancel);
        let tx = self.event_tx.clone();
        let ctx = self.ctx.clone();
        let spawned = thread::Builder::new()
            .name("arc-upload".to_owned())
            .spawn(move || {
                upload_job(base_url, token, file_id, path, title, public, flag, tx, ctx)
            });
        if spawned.is_err() {
            cancel.store(true, Ordering::Relaxed);
        }
        cancel
    }

    /// Системный диалог выбора в отдельном потоке: окно клиента не замирает.
    pub fn pick_path(&self, mode: PickMode, suggested: String) {
        let tx = self.event_tx.clone();
        let ctx = self.ctx.clone();
        let _ = thread::Builder::new()
            .name("arc-dialog".to_owned())
            .spawn(move || {
                let path = match mode {
                    PickMode::Save => {
                        crate::dialogs::pick_save_path("Сохранить файл как", &suggested)
                    }
                    PickMode::Open => crate::dialogs::pick_file("Выберите файл для отправки"),
                    PickMode::Folder => crate::dialogs::pick_folder("Выберите папку для загрузок"),
                };
                emit(&tx, &ctx, Event::PathPicked { mode, path });
            });
    }

    pub fn set_heartbeat(&self, base_url: &str, token: &str, interval: u64, enabled: bool) {
        let mut state = self.heartbeat.state.lock().unwrap();
        state.base_url = base_url.to_owned();
        state.token = token.to_owned();
        state.interval = interval.clamp(15, 3600);
        state.enabled = enabled && !token.is_empty();
        state.generation += 1;
        self.heartbeat.changed.notify_all();
    }

    pub fn stop_heartbeat(&self) {
        let mut state = self.heartbeat.state.lock().unwrap();
        state.token.clear();
        state.enabled = false;
        state.generation += 1;
        self.heartbeat.changed.notify_all();
    }
}

impl Drop for Service {
    fn drop(&mut self) {
        if let Ok(mut state) = self.heartbeat.state.lock() {
            state.stop = true;
            self.heartbeat.changed.notify_all();
        }
    }
}

fn emit(tx: &Sender<Event>, ctx: &egui::Context, event: Event) {
    let _ = tx.send(event);
    ctx.request_repaint();
}

fn worker_loop(tasks: Arc<Mutex<Receiver<Task>>>, tx: Sender<Event>, ctx: egui::Context) {
    loop {
        let task = {
            let guard = tasks.lock().unwrap();
            guard.recv()
        };
        let Ok(task) = task else {
            return;
        };
        match task {
            Task::Privacy { base_url } => {
                let result = Api::new(&base_url).and_then(|api| api.privacy());
                emit(&tx, &ctx, Event::Privacy(result));
            }
            Task::Register { base_url, request } => {
                let result = Api::new(&base_url).and_then(|api| api.register(&request));
                emit(&tx, &ctx, Event::Registered(result));
            }
            Task::Assignments { base_url, token } => {
                let result = Api::new(&base_url).and_then(|api| api.assignments(&token));
                emit(&tx, &ctx, Event::Assignments(result));
            }
            Task::Catalog { base_url } => {
                let result = Api::new(&base_url).and_then(|api| api.catalog());
                emit(&tx, &ctx, Event::Catalog(result));
            }
            Task::Files { base_url, token } => {
                let result = Api::new(&base_url).and_then(|api| api.files(token.as_deref()));
                emit(&tx, &ctx, Event::Files(result));
            }
            Task::DeleteFile {
                base_url,
                token,
                file_id,
            } => {
                let result = Api::new(&base_url).and_then(|api| api.delete_file(&token, &file_id));
                emit(&tx, &ctx, Event::FileDeleted { file_id, result });
            }
            Task::ClientLatest { base_url } => {
                let result = Api::new(&base_url).and_then(|api| api.client_latest());
                emit(&tx, &ctx, Event::ClientLatest(result));
            }
            Task::Report {
                base_url,
                token,
                version_id,
                status,
                detail,
            } => {
                let result = Api::new(&base_url)
                    .and_then(|api| api.install_event(&token, &version_id, status, &detail))
                    .map(|_| ());
                emit(
                    &tx,
                    &ctx,
                    Event::Reported {
                        version_id,
                        status,
                        result,
                    },
                );
            }
            Task::Install {
                base_url,
                token,
                version_id,
                path,
            } => {
                let launched = installer::launch(&path);
                match launched {
                    Err(message) => emit(
                        &tx,
                        &ctx,
                        Event::Installed {
                            version_id,
                            result: Err(message),
                        },
                    ),
                    Ok(launched) => {
                        report(
                            &base_url,
                            token.as_deref(),
                            &version_id,
                            InstallStatus::InstallStarted,
                            "пользователь запустил установку",
                        );
                        emit(
                            &tx,
                            &ctx,
                            Event::InstallStarted {
                                version_id: version_id.clone(),
                            },
                        );
                        match launched.wait() {
                            Err(message) => emit(
                                &tx,
                                &ctx,
                                Event::Installed {
                                    version_id,
                                    result: Err(message),
                                },
                            ),
                            Ok(InstallOutcome::Finished { exit_code }) => {
                                let (status, detail) = if exit_code == 0 {
                                    (
                                        InstallStatus::InstallerFinished,
                                        "установщик завершился успешно",
                                    )
                                } else {
                                    (InstallStatus::Failed, "установщик завершился с ошибкой")
                                };
                                report(&base_url, token.as_deref(), &version_id, status, detail);
                                emit(
                                    &tx,
                                    &ctx,
                                    Event::Installed {
                                        version_id,
                                        result: Ok(InstallOutcome::Finished { exit_code }),
                                    },
                                );
                            }
                            Ok(InstallOutcome::Untracked) => emit(
                                &tx,
                                &ctx,
                                Event::Installed {
                                    version_id,
                                    result: Ok(InstallOutcome::Untracked),
                                },
                            ),
                        }
                    }
                }
            }
            Task::Revoke { base_url, token } => {
                let result = Api::new(&base_url).and_then(|api| api.revoke(&token));
                emit(&tx, &ctx, Event::Revoked(result));
            }
        }
    }
}

fn report(
    base_url: &str,
    token: Option<&str>,
    version_id: &str,
    status: InstallStatus,
    detail: &str,
) {
    if let Some(token) = token {
        if let Ok(api) = Api::new(base_url) {
            if let Err(err) = api.install_event(token, version_id, status, detail) {
                log::warn!("не удалось передать статус {}: {err}", status.as_str());
            }
        }
    }
}

/// Счётчик скорости: события отправляются не чаще пяти раз в секунду.
struct Speed {
    last_time: Instant,
    last_bytes: u64,
    value: f64,
}

impl Speed {
    fn new() -> Self {
        Self {
            last_time: Instant::now(),
            last_bytes: 0,
            value: 0.0,
        }
    }

    fn tick(&mut self, done: u64, total: u64) -> Option<f64> {
        let elapsed = self.last_time.elapsed().as_secs_f64();
        if elapsed < 0.2 && !(total > 0 && done >= total) {
            return None;
        }
        let instant = done.saturating_sub(self.last_bytes) as f64 / elapsed.max(1e-3);
        self.value = if self.value <= 0.0 {
            instant
        } else {
            self.value * 0.7 + instant * 0.3
        };
        self.last_time = Instant::now();
        self.last_bytes = done;
        Some(self.value)
    }
}

#[allow(clippy::too_many_arguments)]
fn download_job(
    base_url: String,
    token: Option<String>,
    key: Key,
    file: FileInfo,
    target: Target,
    config_dir: PathBuf,
    cancel: Arc<AtomicBool>,
    tx: Sender<Event>,
    ctx: egui::Context,
) {
    let mut speed = Speed::new();
    let mut progress = |downloaded: u64, total: u64| {
        let Some(speed) = speed.tick(downloaded, total) else {
            return;
        };
        let event = match &key {
            Key::Version(version_id) => Event::DownloadProgress {
                version_id: version_id.clone(),
                downloaded,
                total,
                speed,
            },
            Key::Shared(file_id) => Event::FileDownloadProgress {
                file_id: file_id.clone(),
                downloaded,
                total,
                speed,
            },
            Key::Update => Event::UpdateProgress {
                downloaded,
                total,
                speed,
            },
        };
        let _ = tx.send(event);
        ctx.request_repaint();
    };
    let result = match Api::new(&base_url) {
        Err(err) => Err(DownloadError::Api(err)),
        Ok(api) => {
            let outcome = match &target {
                Target::Dir(dir) => {
                    api.download_file(&file, dir, token.as_deref(), &mut progress, &cancel)
                }
                Target::Exact(path) => api.download_to_path(
                    &file,
                    path.clone(),
                    false,
                    token.as_deref(),
                    &mut progress,
                    &cancel,
                ),
            };
            // Файлы, скачанные в папку клиента, запоминаются: при чистом выходе
            // удаляются именно они, а не всё, что лежит рядом.
            if let (Ok(outcome), Target::Dir(_)) = (&outcome, &target) {
                if !config_dir.as_os_str().is_empty() {
                    crate::cleanup::record_download(&config_dir, outcome.path());
                }
            }
            outcome
        }
    };
    if let (Key::Version(version_id), Some(token)) = (&key, token.as_deref()) {
        match &result {
            Ok(_) => {
                report(
                    &base_url,
                    Some(token),
                    version_id,
                    InstallStatus::Downloaded,
                    "файл загружен клиентом",
                );
                report(
                    &base_url,
                    Some(token),
                    version_id,
                    InstallStatus::Verified,
                    "контрольная сумма SHA-256 совпала",
                );
            }
            Err(DownloadError::Cancelled) => {
                report(
                    &base_url,
                    Some(token),
                    version_id,
                    InstallStatus::Cancelled,
                    "пользователь отменил загрузку",
                );
            }
            Err(err) => {
                report(
                    &base_url,
                    Some(token),
                    version_id,
                    InstallStatus::Failed,
                    &err.to_string(),
                );
            }
        }
    }
    match key {
        Key::Version(version_id) => emit(&tx, &ctx, Event::DownloadDone { version_id, result }),
        Key::Shared(file_id) => emit(&tx, &ctx, Event::FileDownloadDone { file_id, result }),
        Key::Update => {
            let result = result
                .map(|outcome| outcome.path().to_path_buf())
                .map_err(|err| err.to_string())
                .and_then(|path| {
                    crate::update::validate(&path)?;
                    Ok(path)
                });
            emit(&tx, &ctx, Event::UpdateDone { result });
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn upload_job(
    base_url: String,
    token: String,
    file_id: String,
    path: PathBuf,
    title: String,
    public: bool,
    cancel: Arc<AtomicBool>,
    tx: Sender<Event>,
    ctx: egui::Context,
) {
    let mut speed = Speed::new();
    let mut progress = |uploaded: u64, total: u64| {
        let Some(speed) = speed.tick(uploaded, total) else {
            return;
        };
        let _ = tx.send(Event::UploadProgress {
            file_id: file_id.clone(),
            uploaded,
            total,
            speed,
        });
        ctx.request_repaint();
    };
    let result = match Api::new(&base_url) {
        Err(err) => Err(UploadError::Api(err)),
        Ok(api) => api.upload_file(&token, &path, &title, public, &mut progress, &cancel),
    };
    emit(&tx, &ctx, Event::UploadDone { file_id, result });
}

fn heartbeat_loop(shared: Arc<HeartbeatShared>, tx: Sender<Event>, ctx: egui::Context) {
    let mut seen = u64::MAX;
    let mut deadline: Option<Instant> = None;
    loop {
        let mut state = shared.state.lock().unwrap();
        if state.stop {
            return;
        }
        if state.generation != seen {
            seen = state.generation;
            deadline = if state.enabled && !state.token.is_empty() {
                Some(Instant::now() + Duration::from_secs(3))
            } else {
                None
            };
        }
        let wait = match deadline {
            Some(at) => at.saturating_duration_since(Instant::now()),
            None => Duration::from_secs(3600),
        };
        let (guard, timeout) = shared.changed.wait_timeout(state, wait).unwrap();
        state = guard;
        if state.stop {
            return;
        }
        if state.generation != seen {
            continue;
        }
        if !timeout.timed_out() || deadline.is_none() {
            continue;
        }
        let base_url = state.base_url.clone();
        let token = state.token.clone();
        drop(state);
        let result = Api::new(&base_url).and_then(|api| api.heartbeat(&token));
        let mut state = shared.state.lock().unwrap();
        match &result {
            Ok(reply) => {
                state.interval = reply.heartbeat_interval_seconds.clamp(15, 3600);
                if !reply.heartbeat_enabled {
                    state.enabled = false;
                }
            }
            Err(err) if err.unauthorized() => {
                state.enabled = false;
                state.token.clear();
            }
            Err(_) => {}
        }
        let next = state.interval.clamp(15, 3600);
        let still_enabled = state.enabled;
        drop(state);
        deadline = if still_enabled {
            Some(Instant::now() + Duration::from_secs(next))
        } else {
            None
        };
        emit(&tx, &ctx, Event::Heartbeat(result));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::RegisterRequest;

    #[test]
    fn tasks_are_processed_and_events_returned() {
        let ctx = egui::Context::default();
        let service = Service::new(ctx);
        service.send(Task::Catalog {
            base_url: "http://127.0.0.1:1".to_owned(),
        });
        let event = wait_for(&service, |event| matches!(event, Event::Catalog(_)));
        assert!(matches!(event, Event::Catalog(Err(_))));
    }

    #[test]
    fn heartbeat_configuration_is_stored() {
        let ctx = egui::Context::default();
        let service = Service::new(ctx);
        service.set_heartbeat("https://arc.example.org", "token", 5, true);
        {
            let state = service.heartbeat.state.lock().unwrap();
            assert_eq!(state.interval, 15);
            assert!(state.enabled);
            assert_eq!(state.token, "token");
        }
        service.stop_heartbeat();
        let state = service.heartbeat.state.lock().unwrap();
        assert!(!state.enabled);
        assert!(state.token.is_empty());
    }

    #[test]
    fn register_request_serializes_with_required_fields() {
        let request = RegisterRequest {
            code: String::new(),
            device_uid: "a".repeat(32),
            name: String::new(),
            client_version: "0.4.0".to_owned(),
            consent: true,
            consent_version: String::new(),
        };
        let json = serde_json::to_string(&request).unwrap();
        assert!(json.contains("\"code\":\"\""));
        assert!(json.contains("\"device_uid\""));
        assert!(json.contains("\"consent\":true"));
    }

    #[test]
    fn speed_counter_reports_after_the_interval() {
        let mut speed = Speed::new();
        // Сразу после создания события не отправляются: не чаще пяти раз в секунду.
        assert!(speed.tick(0, 100).is_none());
        let mut speed = Speed {
            last_time: Instant::now() - Duration::from_millis(400),
            last_bytes: 0,
            value: 0.0,
        };
        let first = speed.tick(40, 100).expect("скорость после интервала");
        assert!(first > 0.0);
        assert!(speed.tick(41, 100).is_none());
        // Завершение загрузки сообщается всегда.
        assert!(speed.tick(100, 100).is_some());
    }

    /// Ожидает событие из фонового потока (сеть недоступна, ответ приходит быстро).
    fn wait_for(service: &Service, wanted: impl Fn(&Event) -> bool) -> Event {
        (0..600)
            .filter_map(|_| {
                std::thread::sleep(Duration::from_millis(10));
                service.try_recv()
            })
            .find(|event| wanted(event))
            .expect("событие получено")
    }

    #[test]
    fn update_job_fails_fast_without_a_server() {
        let ctx = egui::Context::default();
        let service = Service::new(ctx);
        let cancel = service.start_update(
            "http://127.0.0.1:1".to_owned(),
            FileInfo {
                filename: "arc-client.exe".to_owned(),
                size: 10,
                sha256: "00".to_owned(),
                content_type: String::new(),
                download_url: "/d/00/arc-client.exe".to_owned(),
                signature: Default::default(),
                antivirus: String::new(),
            },
        );
        let event = wait_for(&service, |event| matches!(event, Event::UpdateDone { .. }));
        assert!(matches!(event, Event::UpdateDone { result: Err(_) }));
        assert!(!cancel.load(Ordering::Relaxed));
    }
}
