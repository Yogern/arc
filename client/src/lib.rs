//! Клиент ARC для Windows.
//!
//! Клиент показывает назначенные пользователю приложения, скачивает файлы,
//! проверяет контрольную сумму и передаёт статус установки. Сервер не присылает
//! клиенту команд: любое действие выполняется только по нажатию пользователя.

pub mod api;
pub mod app;
pub mod cli;
pub mod config;
pub mod installer;
pub mod model;
pub mod secret;
pub mod service;
pub mod ui;

/// Версия клиента (совпадает с версией релиза ARC).
pub const VERSION: &str = env!("CARGO_PKG_VERSION");
