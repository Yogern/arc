//! Точка входа: графический интерфейс или команды без окна.

#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

use std::process::ExitCode;

fn main() -> ExitCode {
    // В релизной сборке Windows окно консоли скрыто; для команд без окна
    // подключаем консоль родительского процесса, чтобы был виден вывод.
    #[cfg(all(windows, not(debug_assertions)))]
    if arc_client::cli::wants_headless() {
        arc_client::cli::attach_parent_console();
    }

    let args: Vec<String> = std::env::args().skip(1).collect();
    if arc_client::cli::is_headless(&args) {
        return match arc_client::cli::run(&args) {
            Ok(()) => ExitCode::SUCCESS,
            Err(message) => {
                eprintln!("Ошибка: {message}");
                ExitCode::FAILURE
            }
        };
    }
    match arc_client::app::run_gui(&args) {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("Не удалось запустить графический интерфейс: {err}");
            ExitCode::FAILURE
        }
    }
}
