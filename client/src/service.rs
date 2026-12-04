//! Фоновая работа: сеть, загрузки и heartbeat — вне потока интерфейса.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use eframe::egui;

use crate::api::{Api, ApiError, DownloadError, DownloadOutcome};
use crate::installer::{self, InstallOutcome};
use crate::model::{
    CatalogItem, FileInfo, HeartbeatResponse, InstallStatus, PrivacyInfo, RegisterRequest,
    RegisterResponse,
};

/// Задача для фонового потока.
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

/// Событие для интерфейса.
#[derive(Debug)]
pub enum Event {
    Privacy(Result<PrivacyInfo, ApiError>),
    Registered(Result<RegisterResponse, ApiError>),
    Assignments(Result<Vec<CatalogItem>, ApiError>),
    Catalog(Result<Vec<CatalogItem>, ApiError>),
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

/// Очередь задач, фоновые потоки и канал событий.
pub struct Service {
    tasks: Sender<Task>,
    events: Receiver<Event>,
    event_tx: Sender<Event>,
    ctx: egui::Context,
    heartbeat: Arc<HeartbeatShared>,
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

    /// Контекст интерфейса: фоновые потоки запрашивают перерисовку.
    pub fn context(&self) -> egui::Context {
        self.ctx.clone()
    }

    pub fn send(&self, task: Task) {
        let _ = self.tasks.send(task);
    }

    /// Забирает накопившиеся события (не блокируя поток интерфейса).
    pub fn try_recv(&self) -> Option<Event> {
        self.events.try_recv().ok()
    }

    /// Запускает загрузку файла в отдельном потоке. Возвращает флаг отмены.
    pub fn start_download(
        &self,
        base_url: String,
        token: Option<String>,
        version_id: String,
        file: FileInfo,
        dest_dir: PathBuf,
    ) -> Arc<AtomicBool> {
        let cancel = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&cancel);
        let tx = self.event_tx.clone();
        let ctx = self.ctx.clone();
        let spawned = thread::Builder::new()
            .name("arc-download".to_owned())
            .spawn(move || {
                download_job(base_url, token, version_id, file, dest_dir, flag, tx, ctx)
            });
        if spawned.is_err() {
            cancel.store(true, Ordering::Relaxed);
        }
        cancel
    }

    /// Настраивает heartbeat: адрес, токен, интервал и разрешение пользователя.
    pub fn set_heartbeat(&self, base_url: &str, token: &str, interval: u64, enabled: bool) {
        let mut state = self.heartbeat.state.lock().unwrap();
        state.base_url = base_url.to_owned();
        state.token = token.to_owned();
        state.interval = interval.clamp(15, 3600);
        state.enabled = enabled && !token.is_empty();
        state.generation += 1;
        self.heartbeat.changed.notify_all();
    }

    /// Полностью останавливает heartbeat (выход из аккаунта, отзыв регистрации).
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
        // Пока поток ждёт задачу, он держит блокировку; второй поток в это время
        // выполняет полученную задачу и забирает следующую.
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

#[allow(clippy::too_many_arguments)]
fn download_job(
    base_url: String,
    token: Option<String>,
    version_id: String,
    file: FileInfo,
    dest_dir: PathBuf,
    cancel: Arc<AtomicBool>,
    tx: Sender<Event>,
    ctx: egui::Context,
) {
    let api = Api::new(&base_url);
    let result = match api {
        Err(err) => Err(DownloadError::Api(err)),
        Ok(api) => {
            let mut last_time = Instant::now();
            let mut last_bytes = 0u64;
            let mut speed = 0.0f64;
            let mut progress = |downloaded: u64, total: u64| {
                let elapsed = last_time.elapsed().as_secs_f64();
                if elapsed >= 0.2 || (total > 0 && downloaded >= total) {
                    let instant =
                        (downloaded.saturating_sub(last_bytes)) as f64 / elapsed.max(1e-3);
                    speed = if speed <= 0.0 {
                        instant
                    } else {
                        speed * 0.7 + instant * 0.3
                    };
                    last_time = Instant::now();
                    last_bytes = downloaded;
                    let _ = tx.send(Event::DownloadProgress {
                        version_id: version_id.clone(),
                        downloaded,
                        total,
                        speed,
                    });
                    ctx.request_repaint();
                }
            };
            api.download_file(&file, &dest_dir, &mut progress, &cancel)
        }
    };

    if let Some(token) = token.as_deref() {
        match &result {
            Ok(_) => {
                report(
                    &base_url,
                    Some(token),
                    &version_id,
                    InstallStatus::Downloaded,
                    "файл загружен клиентом",
                );
                report(
                    &base_url,
                    Some(token),
                    &version_id,
                    InstallStatus::Verified,
                    "контрольная сумма SHA-256 совпала",
                );
            }
            Err(DownloadError::Cancelled) => {
                report(
                    &base_url,
                    Some(token),
                    &version_id,
                    InstallStatus::Cancelled,
                    "пользователь отменил загрузку",
                );
            }
            Err(err) => {
                report(
                    &base_url,
                    Some(token),
                    &version_id,
                    InstallStatus::Failed,
                    &err.to_string(),
                );
            }
        }
    }
    emit(&tx, &ctx, Event::DownloadDone { version_id, result });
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
            // Первый heartbeat — вскоре после запуска, следующие — по интервалу сервера.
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
                    // Пользователь отключил heartbeat в кабинете — больше не отправляем.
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
        service.send(Task::Privacy {
            base_url: "http://127.0.0.1:1".to_owned(),
        });
        let event = service
            .events
            .recv_timeout(Duration::from_secs(20))
            .expect("событие");
        match event {
            Event::Privacy(Err(err)) => assert_eq!(err.status, None),
            other => panic!("неожиданное событие: {other:?}"),
        }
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
        {
            let state = service.heartbeat.state.lock().unwrap();
            assert!(!state.enabled);
            assert!(state.token.is_empty());
        }
    }

    #[test]
    fn register_request_serializes_with_required_fields() {
        let request = RegisterRequest {
            code: "ABCD-EFGH-IJKL".to_owned(),
            device_uid: "a".repeat(64),
            name: "ПК".to_owned(),
            client_version: crate::api::CLIENT_VERSION.to_owned(),
            consent: true,
            consent_version: "1.0".to_owned(),
        };
        let json = serde_json::to_value(&request).unwrap();
        assert_eq!(json["consent"], true);
        assert_eq!(json["code"], "ABCD-EFGH-IJKL");
    }
}
