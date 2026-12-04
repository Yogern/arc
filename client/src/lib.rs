//! Клиент ARC для Windows.
//!
//! Клиент показывает каталог программ и общие файлы, скачивает и отправляет
//! файлы любого типа, проверяет контрольную сумму, создаёт ярлыки на рабочем
//! столе и по завершении работы убирает всё, что создал. Регистрация не нужна:
//! устройство подключается как гость, а код из личного кабинета нужен только
//! для персональных назначений. Сервер не присылает клиенту команд: любое
//! действие выполняется только по нажатию пользователя.

pub mod api;
pub mod app;
pub mod cleanup;
pub mod cli;
pub mod config;
pub mod dialogs;
pub mod eula;
pub mod installer;
pub mod model;
pub mod secret;
pub mod service;
pub mod shortcut;
pub mod state;
pub mod ui;
pub mod update;

/// Версия клиента (совпадает с версией релиза ARC).
pub const VERSION: &str = env!("CARGO_PKG_VERSION");
