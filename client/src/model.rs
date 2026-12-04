//! Модели данных: ответы сервера и запросы клиента.

use serde::{Deserialize, Serialize};

/// Сведения, которые клиент показывает пользователю перед регистрацией.
#[derive(Debug, Clone, Deserialize)]
pub struct PrivacyInfo {
    pub service: String,
    pub base_url: String,
    pub privacy_url: String,
    pub consent_version: String,
    pub privacy_notice_version: String,
    pub purpose: String,
    #[serde(default)]
    pub collected_fields: Vec<String>,
    #[serde(default)]
    pub not_collected: Vec<String>,
    #[serde(default = "default_heartbeat")]
    pub heartbeat_interval_seconds: u64,
    #[serde(default)]
    pub server_time: String,
}

fn default_heartbeat() -> u64 {
    300
}

/// Запрос регистрации устройства по одноразовому коду.
#[derive(Debug, Clone, Serialize)]
pub struct RegisterRequest {
    pub code: String,
    pub device_uid: String,
    pub name: String,
    pub client_version: String,
    pub consent: bool,
    pub consent_version: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct RegisterResponse {
    pub device_id: String,
    pub token: String,
    #[serde(default = "default_heartbeat")]
    pub heartbeat_interval_seconds: u64,
    #[serde(default)]
    pub server_time: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct HeartbeatResponse {
    pub ok: bool,
    pub heartbeat_enabled: bool,
    #[serde(default = "default_heartbeat")]
    pub heartbeat_interval_seconds: u64,
    #[serde(default)]
    pub server_time: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct SignatureInfo {
    pub present: bool,
    /// `true`/`false` — подпись проверена; `null` — проверить не удалось.
    pub verified: Option<bool>,
    #[serde(default)]
    pub signer: String,
    #[serde(default)]
    pub notes: Vec<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct FileInfo {
    pub filename: String,
    pub size: u64,
    pub sha256: String,
    #[serde(default)]
    pub content_type: String,
    pub download_url: String,
    pub signature: SignatureInfo,
    #[serde(default)]
    pub antivirus: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct VersionInfo {
    pub id: String,
    pub version: String,
    pub published_at: Option<String>,
    #[serde(default)]
    pub changelog: String,
    #[serde(default)]
    pub supported_windows: Vec<String>,
    #[serde(default)]
    pub architectures: Vec<String>,
    pub file: Option<FileInfo>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct CatalogItem {
    pub slug: String,
    pub name: String,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub category: String,
    #[serde(default)]
    pub publisher: String,
    #[serde(default)]
    pub publisher_verified: bool,
    #[serde(default)]
    pub website_url: String,
    #[serde(default)]
    pub license: String,
    #[serde(default)]
    pub page_url: String,
    pub latest: Option<VersionInfo>,
    #[serde(default)]
    pub assignment_id: Option<String>,
    #[serde(default)]
    pub assigned_at: Option<String>,
    #[serde(default)]
    pub note: Option<String>,
}

impl CatalogItem {
    /// Назначено ли приложение пользователю (есть запись назначения).
    pub fn is_assigned(&self) -> bool {
        self.assignment_id.is_some()
    }
}

#[derive(Debug, Clone, Deserialize)]
pub struct ItemsResponse {
    pub items: Vec<CatalogItem>,
}

/// Статус загрузки или установки — передаётся только после действия пользователя.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum InstallStatus {
    Downloaded,
    Verified,
    InstallStarted,
    InstallerFinished,
    Failed,
    Cancelled,
}

impl InstallStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Downloaded => "downloaded",
            Self::Verified => "verified",
            Self::InstallStarted => "install_started",
            Self::InstallerFinished => "installer_finished",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
pub struct ErrorBody {
    pub detail: String,
}

/// Приводит код регистрации к виду `ABCD-EFGH-IJKL`.
pub fn format_registration_code(input: &str) -> String {
    let cleaned: String = input
        .chars()
        .filter(|ch| ch.is_ascii_alphanumeric())
        .map(|ch| ch.to_ascii_uppercase())
        .take(12)
        .collect();
    let mut out = String::with_capacity(14);
    for (index, ch) in cleaned.chars().enumerate() {
        if index > 0 && index % 4 == 0 {
            out.push('-');
        }
        out.push(ch);
    }
    out
}

/// Человекочитаемый размер файла.
pub fn format_bytes(value: u64) -> String {
    const UNITS: [&str; 5] = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
    let mut size = value as f64;
    let mut index = 0;
    while size >= 1024.0 && index < UNITS.len() - 1 {
        size /= 1024.0;
        index += 1;
    }
    if index == 0 {
        format!("{value} {}", UNITS[0])
    } else if size >= 100.0 {
        format!("{size:.0} {}", UNITS[index])
    } else {
        format!("{size:.1} {}", UNITS[index]).replace('.', ",")
    }
}

/// Скорость загрузки в байтах в секунду.
pub fn format_speed(value: f64) -> String {
    format!("{}/с", format_bytes(value.max(0.0) as u64))
}

/// Дата из ISO-строки сервера (`2026-12-04T09:00:00+00:00` → `04.12.2026`).
pub fn format_date(iso: &str) -> String {
    let date = iso.split(['T', ' ']).next().unwrap_or("");
    let parts: Vec<&str> = date.split('-').collect();
    if parts.len() == 3 && parts[0].len() == 4 {
        format!("{}.{}.{}", parts[2], parts[1], parts[0])
    } else {
        iso.to_owned()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn registration_code_is_grouped_and_uppercased() {
        assert_eq!(format_registration_code("abcd efgh ijkl"), "ABCD-EFGH-IJKL");
        assert_eq!(format_registration_code("ABCD-EFGH-IJKL"), "ABCD-EFGH-IJKL");
        assert_eq!(format_registration_code("abc"), "ABC");
        assert_eq!(
            format_registration_code("abcd-efgh-ijkl-mnop"),
            "ABCD-EFGH-IJKL"
        );
    }

    #[test]
    fn bytes_are_formatted_in_russian_units() {
        assert_eq!(format_bytes(512), "512 Б");
        assert_eq!(format_bytes(2048), "2,0 КБ");
        assert_eq!(format_bytes(5 * 1024 * 1024), "5,0 МБ");
        assert_eq!(format_bytes(150 * 1024 * 1024), "150 МБ");
    }

    #[test]
    fn dates_are_reformatted() {
        assert_eq!(format_date("2026-12-04T09:00:00+00:00"), "04.12.2026");
        assert_eq!(format_date("не дата"), "не дата");
    }

    #[test]
    fn install_status_serializes_as_snake_case() {
        let json = serde_json::to_string(&InstallStatus::InstallerFinished).unwrap();
        assert_eq!(json, "\"installer_finished\"");
    }

    #[test]
    fn signature_verified_null_is_not_true() {
        let info: SignatureInfo = serde_json::from_str(
            r#"{"present": true, "verified": null, "signer": "", "notes": []}"#,
        )
        .unwrap();
        assert!(info.present);
        assert_eq!(info.verified, None);
    }
}
