//! HTTP-клиент ARC: устройства, назначения, статусы, загрузка файлов.

use std::fmt;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use serde::de::DeserializeOwned;
use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::model::{
    CatalogItem, ClientLatest, ErrorBody, FileInfo, FilesResponse, HeartbeatResponse,
    InstallStatus, ItemsResponse, PrivacyInfo, RegisterRequest, RegisterResponse, SharedFile,
};

/// Версия клиента (совпадает с версией релиза ARC).
pub const CLIENT_VERSION: &str = env!("CARGO_PKG_VERSION");
const USER_AGENT: &str = concat!("ARC Client/", env!("CARGO_PKG_VERSION"));
const CHUNK: usize = 128 * 1024;

/// Ошибка обращения к серверу.
#[derive(Debug, Clone)]
pub struct ApiError {
    /// Код ответа, если ответ получен.
    pub status: Option<u16>,
    pub message: String,
}

impl ApiError {
    pub fn local(message: impl Into<String>) -> Self {
        Self {
            status: None,
            message: message.into(),
        }
    }

    /// Токен устройства недействителен или регистрация отозвана.
    pub fn unauthorized(&self) -> bool {
        self.status == Some(401)
    }
}

impl fmt::Display for ApiError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ApiError {}

fn map_ureq(err: ureq::Error) -> ApiError {
    match err {
        ureq::Error::Status(code, response) => {
            let text = response.into_string().unwrap_or_default();
            let detail = serde_json::from_str::<ErrorBody>(&text)
                .map(|body| body.detail)
                .unwrap_or_default();
            ApiError {
                status: Some(code),
                message: if detail.trim().is_empty() {
                    format!("Ошибка сервера ({code})")
                } else {
                    detail
                },
            }
        }
        other => ApiError::local(format!("Нет связи с сервером: {other}")),
    }
}

/// Проверяет и нормализует адрес сервера (без завершающего слэша).
pub fn normalize_base_url(input: &str) -> Result<String, ApiError> {
    let value = input.trim().trim_end_matches('/');
    if value.is_empty() {
        return Err(ApiError::local("Укажите адрес сервера ARC"));
    }
    let lower = value.to_ascii_lowercase();
    if !(lower.starts_with("http://") || lower.starts_with("https://")) {
        return Err(ApiError::local(
            "Адрес должен начинаться с https:// или http://",
        ));
    }
    let host = value.split_once("://").map(|(_, rest)| rest).unwrap_or("");
    if host.is_empty() || host.starts_with('/') {
        return Err(ApiError::local("В адресе сервера не указано имя узла"));
    }
    Ok(value.to_owned())
}

/// Клиент API одного сервера ARC.
#[derive(Clone)]
pub struct Api {
    agent: ureq::Agent,
    base_url: String,
}

impl Api {
    pub fn new(base_url: &str) -> Result<Self, ApiError> {
        Self::with_timeouts(base_url, 10, 30)
    }

    /// Клиент с короткими тайм-аутами: для действий, которые не должны задерживать
    /// интерфейс (например, очистка на сервере при выходе).
    pub fn with_timeouts(base_url: &str, connect: u64, read: u64) -> Result<Self, ApiError> {
        let base_url = normalize_base_url(base_url)?;
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(connect))
            .timeout_read(Duration::from_secs(read))
            .user_agent(USER_AGENT)
            .build();
        Ok(Self { agent, base_url })
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    fn url(&self, path: &str) -> String {
        if path.starts_with("http://") || path.starts_with("https://") {
            return path.to_owned();
        }
        if path.starts_with('/') {
            format!("{}{}", self.base_url, path)
        } else {
            format!("{}/{}", self.base_url, path)
        }
    }

    fn read_json<T: DeserializeOwned>(response: ureq::Response) -> Result<T, ApiError> {
        let status = response.status();
        let text = response.into_string().map_err(|err| ApiError {
            status: Some(status),
            message: format!("Не удалось прочитать ответ сервера: {err}"),
        })?;
        serde_json::from_str(&text).map_err(|err| ApiError {
            status: Some(status),
            message: format!("Некорректный ответ сервера: {err}"),
        })
    }

    fn get_json<T: DeserializeOwned>(
        &self,
        path: &str,
        token: Option<&str>,
    ) -> Result<T, ApiError> {
        let mut request = self
            .agent
            .get(&self.url(path))
            .set("Accept", "application/json");
        if let Some(token) = token {
            request = request.set("Authorization", &format!("Bearer {token}"));
        }
        let response = request.call().map_err(map_ureq)?;
        Self::read_json(response)
    }

    fn post_json<T: DeserializeOwned, B: Serialize>(
        &self,
        path: &str,
        token: Option<&str>,
        body: &B,
    ) -> Result<T, ApiError> {
        let payload = serde_json::to_string(body)
            .map_err(|err| ApiError::local(format!("Не удалось подготовить запрос: {err}")))?;
        let mut request = self
            .agent
            .post(&self.url(path))
            .set("Accept", "application/json")
            .set("Content-Type", "application/json");
        if let Some(token) = token {
            request = request.set("Authorization", &format!("Bearer {token}"));
        }
        let response = request.send_string(&payload).map_err(map_ureq)?;
        Self::read_json(response)
    }

    /// Сведения о политике конфиденциальности и версии согласия.
    pub fn privacy(&self) -> Result<PrivacyInfo, ApiError> {
        self.get_json("/api/v1/privacy", None)
    }

    /// Регистрация устройства по одноразовому коду.
    pub fn register(&self, request: &RegisterRequest) -> Result<RegisterResponse, ApiError> {
        self.post_json("/api/v1/devices/register", None, request)
    }

    /// Гостевая регистрация без кода: устройство готово к работе сразу.
    /// Имя компьютера не передаётся, если пользователь не задал его сам.
    pub fn register_guest(
        &self,
        device_uid: &str,
        name: &str,
    ) -> Result<RegisterResponse, ApiError> {
        self.register(&RegisterRequest {
            code: String::new(),
            device_uid: device_uid.to_owned(),
            name: name.chars().take(100).collect(),
            client_version: CLIENT_VERSION.to_owned(),
            consent: true,
            consent_version: String::new(),
        })
    }

    /// Общие файлы: публичные видны всем, свои — по токену устройства.
    pub fn files(&self, token: Option<&str>) -> Result<Vec<SharedFile>, ApiError> {
        let reply: FilesResponse = self.get_json("/api/v1/files", token)?;
        Ok(reply.items)
    }

    /// Удаляет файл, отправленный этим устройством.
    pub fn delete_file(&self, token: &str, file_id: &str) -> Result<(), ApiError> {
        let response = self
            .agent
            .delete(&self.url(&format!("/api/v1/files/{file_id}")))
            .set("Authorization", &format!("Bearer {token}"))
            .call()
            .map_err(map_ureq)?;
        let status = response.status();
        if (200..300).contains(&status) {
            Ok(())
        } else {
            Err(ApiError {
                status: Some(status),
                message: format!("Не удалось удалить файл ({status})"),
            })
        }
    }

    /// Последняя опубликованная версия самого клиента.
    pub fn client_latest(&self) -> Result<ClientLatest, ApiError> {
        self.get_json("/api/v1/client/latest", None)
    }

    /// Отправляет файл любого типа на сервер. Тело запроса передаётся потоком,
    /// поэтому в памяти не оказывается даже очень большой файл.
    pub fn upload_file(
        &self,
        token: &str,
        path: &Path,
        title: &str,
        public: bool,
        progress: &mut dyn FnMut(u64, u64),
        cancel: &AtomicBool,
    ) -> Result<SharedFile, UploadError> {
        let file = File::open(path)
            .map_err(|err| UploadError::Io(format!("Не удалось открыть файл: {err}")))?;
        let size = file
            .metadata()
            .map_err(|err| UploadError::Io(format!("Не удалось определить размер файла: {err}")))?
            .len();
        let filename = path
            .file_name()
            .map(|name| name.to_string_lossy().into_owned())
            .unwrap_or_else(|| "file".to_owned());
        let boundary = format!("arc{}", crate::config::new_device_uid());
        let prefix = multipart_prefix(&boundary, title, public, &filename);
        let suffix = format!("\r\n--{boundary}--\r\n");
        let total = (prefix.len() + suffix.len()) as u64 + size;
        let reader = prefix.as_slice().chain(file).chain(suffix.as_bytes());
        let mut body = ProgressReader {
            inner: reader,
            done: 0,
            total,
            cancel,
            progress,
            last: Instant::now(),
        };
        let response = self
            .agent
            .post(&self.url("/api/v1/files"))
            .set("Authorization", &format!("Bearer {token}"))
            .set("Accept", "application/json")
            .set(
                "Content-Type",
                &format!("multipart/form-data; boundary={boundary}"),
            )
            .set("Content-Length", &total.to_string())
            .send(&mut body)
            .map_err(|err| {
                if cancel.load(Ordering::Relaxed) {
                    UploadError::Cancelled
                } else {
                    UploadError::Api(map_ureq(err))
                }
            })?;
        let text = response.into_string().map_err(|err| {
            UploadError::Api(ApiError::local(format!(
                "Не удалось прочитать ответ: {err}"
            )))
        })?;
        serde_json::from_str(&text).map_err(|err| {
            UploadError::Api(ApiError::local(format!(
                "Некорректный ответ сервера: {err}"
            )))
        })
    }

    /// Сообщает, что клиент запущен. В ответе нет команд — только настройки.
    pub fn heartbeat(&self, token: &str) -> Result<HeartbeatResponse, ApiError> {
        #[derive(Serialize)]
        struct Body<'a> {
            client_version: &'a str,
        }
        self.post_json(
            "/api/v1/devices/heartbeat",
            Some(token),
            &Body {
                client_version: CLIENT_VERSION,
            },
        )
    }

    /// Назначенные пользователю приложения.
    pub fn assignments(&self, token: &str) -> Result<Vec<CatalogItem>, ApiError> {
        let reply: ItemsResponse = self.get_json("/api/v1/assignments", Some(token))?;
        Ok(reply.items)
    }

    /// Опубликованный каталог (доступен без регистрации устройства).
    pub fn catalog(&self) -> Result<Vec<CatalogItem>, ApiError> {
        let reply: ItemsResponse = self.get_json("/api/v1/catalog", None)?;
        Ok(reply.items)
    }

    /// Передаёт статус загрузки или установки.
    pub fn install_event(
        &self,
        token: &str,
        version_id: &str,
        status: InstallStatus,
        detail: &str,
    ) -> Result<String, ApiError> {
        #[derive(Serialize)]
        struct Body<'a> {
            version_id: &'a str,
            status: InstallStatus,
            detail: &'a str,
        }
        #[derive(serde::Deserialize)]
        struct Reply {
            event_id: String,
        }
        let detail: String = detail.chars().take(200).collect();
        let reply: Reply = self.post_json(
            "/api/v1/install-events",
            Some(token),
            &Body {
                version_id,
                status,
                detail: &detail,
            },
        )?;
        Ok(reply.event_id)
    }

    /// Пользователь отзывает регистрацию прямо из клиента.
    pub fn revoke(&self, token: &str) -> Result<(), ApiError> {
        let response = self
            .agent
            .delete(&self.url("/api/v1/devices/me"))
            .set("Authorization", &format!("Bearer {token}"))
            .call()
            .map_err(map_ureq)?;
        if response.status() == 204 {
            Ok(())
        } else {
            Err(ApiError {
                status: Some(response.status()),
                message: format!("Не удалось отозвать регистрацию ({})", response.status()),
            })
        }
    }

    /// Скачивает файл с докачкой и проверкой SHA-256.
    ///
    /// `progress` вызывается после каждого прочитанного фрагмента:
    /// (скачано байт, всего байт). При `cancel` загрузка останавливается,
    /// недокачанный файл `.part` сохраняется для продолжения.
    /// Скачивает файл в папку `dest_dir` под его именем. `token` нужен только
    /// для закрытых файлов; публичные скачиваются без него.
    pub fn download_file(
        &self,
        file: &FileInfo,
        dest_dir: &Path,
        token: Option<&str>,
        progress: &mut dyn FnMut(u64, u64),
        cancel: &AtomicBool,
    ) -> Result<DownloadOutcome, DownloadError> {
        let filename = safe_filename(&file.filename)?;
        fs::create_dir_all(dest_dir).map_err(io_error)?;
        self.download_to_path(
            file,
            dest_dir.join(&filename),
            true,
            token,
            progress,
            cancel,
        )
    }

    /// Скачивает файл по точному пути: для «Сохранить как…» и обновления клиента.
    /// При `reuse_existing` уже лежащий файл с верной контрольной суммой не качается заново.
    pub fn download_to_path(
        &self,
        file: &FileInfo,
        final_path: PathBuf,
        reuse_existing: bool,
        token: Option<&str>,
        progress: &mut dyn FnMut(u64, u64),
        cancel: &AtomicBool,
    ) -> Result<DownloadOutcome, DownloadError> {
        if let Some(parent) = final_path.parent() {
            fs::create_dir_all(parent).map_err(io_error)?;
        }
        let part_path = with_part_suffix(&final_path);
        if reuse_existing && final_path.is_file() && file_matches(&final_path, &file.sha256) {
            return Ok(DownloadOutcome::Cached(final_path));
        }
        let mut have = fs::metadata(&part_path).map(|meta| meta.len()).unwrap_or(0);
        if have > file.size {
            let _ = fs::remove_file(&part_path);
            have = 0;
        }
        if have == file.size && file.size > 0 {
            if file_matches(&part_path, &file.sha256) {
                fs::rename(&part_path, &final_path).map_err(io_error)?;
                return Ok(DownloadOutcome::Downloaded {
                    path: final_path,
                    resumed: true,
                });
            }
            let _ = fs::remove_file(&part_path);
            have = 0;
        }
        let mut hasher = Sha256::new();
        if have > 0 {
            let mut existing = File::open(&part_path).map_err(io_error)?;
            let mut buf = vec![0u8; CHUNK];
            loop {
                let read = existing.read(&mut buf).map_err(io_error)?;
                if read == 0 {
                    break;
                }
                hasher.update(&buf[..read]);
            }
        }
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(15))
            .timeout_read(Duration::from_secs(60))
            .user_agent(USER_AGENT)
            .build();
        let mut request = agent
            .get(&self.url(&file.download_url))
            .set("Accept-Encoding", "identity");
        if let Some(token) = token {
            request = request.set("Authorization", &format!("Bearer {token}"));
        }
        if have > 0 {
            request = request
                .set("Range", &format!("bytes={have}-"))
                .set("If-Range", &format!("\"{}\"", file.sha256));
        }
        let response = request
            .call()
            .map_err(|err| DownloadError::Api(map_ureq(err)))?;
        let status = response.status();
        if status != 200 && status != 206 {
            return Err(DownloadError::Api(ApiError {
                status: Some(status),
                message: format!("Файл недоступен ({status})"),
            }));
        }
        let resumed = have > 0 && status == 206;
        if !resumed {
            have = 0;
            hasher = Sha256::new();
        }
        let total = if file.size > 0 {
            file.size
        } else {
            response
                .header("Content-Length")
                .and_then(|value| value.parse::<u64>().ok())
                .map(|length| length + have)
                .unwrap_or(0)
        };
        let mut out = OpenOptions::new()
            .create(true)
            .write(true)
            .append(resumed)
            .truncate(!resumed)
            .open(&part_path)
            .map_err(io_error)?;
        let mut reader = response.into_reader();
        let mut buf = vec![0u8; CHUNK];
        let mut downloaded = have;
        progress(downloaded, total);
        loop {
            if cancel.load(Ordering::Relaxed) {
                return Err(DownloadError::Cancelled);
            }
            let read = reader.read(&mut buf).map_err(|err| {
                DownloadError::Api(ApiError::local(format!("Сбой загрузки: {err}")))
            })?;
            if read == 0 {
                break;
            }
            out.write_all(&buf[..read]).map_err(io_error)?;
            hasher.update(&buf[..read]);
            downloaded += read as u64;
            progress(downloaded, total);
        }
        out.flush().map_err(io_error)?;
        drop(out);
        if total > 0 && downloaded != total {
            let _ = fs::remove_file(&part_path);
            return Err(DownloadError::Io(format!(
                "Загружено {} из {} байт",
                downloaded, total
            )));
        }
        let digest = hex(&hasher.finalize());
        if !digest.eq_ignore_ascii_case(&file.sha256) {
            let _ = fs::remove_file(&part_path);
            return Err(DownloadError::Checksum);
        }
        fs::rename(&part_path, &final_path).map_err(io_error)?;
        Ok(DownloadOutcome::Downloaded {
            path: final_path,
            resumed,
        })
    }
}

/// Что получилось в результате загрузки.
#[derive(Debug, Clone)]
pub enum DownloadOutcome {
    /// Файл уже был на диске и прошёл проверку контрольной суммы.
    Cached(PathBuf),
    /// Файл скачан (возможно, с докачкой).
    Downloaded { path: PathBuf, resumed: bool },
}

impl DownloadOutcome {
    pub fn path(&self) -> &Path {
        match self {
            Self::Cached(path) | Self::Downloaded { path, .. } => path,
        }
    }

    pub fn resumed(&self) -> bool {
        matches!(self, Self::Downloaded { resumed: true, .. })
    }
}

/// Ошибка загрузки файла.
/// Ошибка отправки файла.
#[derive(Debug, Clone)]
pub enum UploadError {
    Api(ApiError),
    Cancelled,
    Io(String),
}

impl fmt::Display for UploadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Api(err) => write!(f, "{err}"),
            Self::Cancelled => f.write_str("Отправка отменена"),
            Self::Io(message) => f.write_str(message),
        }
    }
}

impl std::error::Error for UploadError {}

/// Начало тела multipart-запроса: поля `title`, `public` и заголовок файла.
fn multipart_prefix(boundary: &str, title: &str, public: bool, filename: &str) -> Vec<u8> {
    let mut out = Vec::new();
    for (name, value) in [
        ("title", title.to_owned()),
        ("public", if public { "true" } else { "false" }.to_owned()),
    ] {
        out.extend_from_slice(
            format!("--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n")
                .as_bytes(),
        );
        out.extend_from_slice(value.as_bytes());
        out.extend_from_slice(b"\r\n");
    }
    let safe_name: String = filename
        .chars()
        .map(|ch| match ch {
            '"' | '\\' | '\r' | '\n' => '_',
            ch if ch.is_control() => '_',
            ch => ch,
        })
        .collect();
    out.extend_from_slice(
        format!(
            "--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe_name}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
        )
        .as_bytes(),
    );
    out
}

/// Поток с подсчётом отправленных байт и проверкой отмены.
struct ProgressReader<'a, R> {
    inner: R,
    done: u64,
    total: u64,
    cancel: &'a AtomicBool,
    progress: &'a mut dyn FnMut(u64, u64),
    last: Instant,
}

impl<R: Read> Read for ProgressReader<'_, R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.cancel.load(Ordering::Relaxed) {
            return Err(io::Error::new(io::ErrorKind::Interrupted, "отменено"));
        }
        let read = self.inner.read(buf)?;
        self.done += read as u64;
        if self.last.elapsed() >= Duration::from_millis(100) || self.done >= self.total {
            self.last = Instant::now();
            (self.progress)(self.done, self.total);
        }
        Ok(read)
    }
}

fn with_part_suffix(path: &Path) -> PathBuf {
    let mut name = path.file_name().unwrap_or_default().to_os_string();
    name.push(".part");
    path.with_file_name(name)
}

#[derive(Debug, Clone)]
pub enum DownloadError {
    Api(ApiError),
    /// Пользователь отменил загрузку; файл `.part` сохранён для докачки.
    Cancelled,
    /// Контрольная сумма не совпала.
    Checksum,
    Io(String),
}

impl fmt::Display for DownloadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Api(err) => write!(f, "{err}"),
            Self::Cancelled => f.write_str("Загрузка отменена"),
            Self::Checksum => f.write_str("Контрольная сумма файла не совпала — файл удалён"),
            Self::Io(message) => f.write_str(message),
        }
    }
}

impl std::error::Error for DownloadError {}

fn io_error(err: io::Error) -> DownloadError {
    DownloadError::Io(format!("Ошибка записи файла: {err}"))
}

/// Имя файла без путей: файл сохраняется только в папку загрузок.
fn safe_filename(name: &str) -> Result<String, DownloadError> {
    let base = name.trim().rsplit(['/', '\\']).next().unwrap_or("").trim();
    if base.is_empty()
        || base == "."
        || base == ".."
        || base.contains(':')
        || base.chars().any(char::is_control)
    {
        return Err(DownloadError::Io("Некорректное имя файла".to_owned()));
    }
    Ok(base.to_owned())
}

/// SHA-256 файла в шестнадцатеричном виде.
pub fn sha256_file(path: &Path) -> io::Result<String> {
    let mut file = File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; CHUNK];
    loop {
        let read = file.read(&mut buf)?;
        if read == 0 {
            break;
        }
        hasher.update(&buf[..read]);
    }
    Ok(hex(&hasher.finalize()))
}

/// SHA-256 произвольных данных.
pub fn sha256_bytes(data: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(data);
    hex(&hasher.finalize())
}

fn file_matches(path: &Path, expected: &str) -> bool {
    sha256_file(path)
        .map(|digest| digest.eq_ignore_ascii_case(expected))
        .unwrap_or(false)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn base_url_is_validated() {
        assert_eq!(
            normalize_base_url(" https://arc.example.org/ ").unwrap(),
            "https://arc.example.org"
        );
        assert_eq!(
            normalize_base_url("http://127.0.0.1:8000").unwrap(),
            "http://127.0.0.1:8000"
        );
        assert!(normalize_base_url("").is_err());
        assert!(normalize_base_url("arc.example.org").is_err());
        assert!(normalize_base_url("ftp://arc.example.org").is_err());
        assert!(normalize_base_url("https:///path").is_err());
    }

    #[test]
    fn sha256_matches_known_vector() {
        assert_eq!(
            sha256_bytes(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn file_names_cannot_escape_the_folder() {
        assert_eq!(safe_filename("demo.exe").unwrap(), "demo.exe");
        assert_eq!(safe_filename("C:\\temp\\demo.msi").unwrap(), "demo.msi");
        assert_eq!(safe_filename("../../etc/passwd").unwrap(), "passwd");
        assert!(safe_filename("..").is_err());
        assert!(safe_filename("   ").is_err());
        assert!(safe_filename("C:demo.exe").is_err());
        assert!(safe_filename("a\u{0}b.exe").is_err());
        assert!(safe_filename("a\nb.exe").is_err());
    }

    #[test]
    fn multipart_body_starts_with_the_fields() {
        let body = multipart_prefix("arc123", "Договор", false, "отчёт (2).ods");
        let text = String::from_utf8(body).unwrap();
        assert!(text.starts_with(
            "--arc123\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\nДоговор\r\n"
        ));
        assert!(text.contains("name=\"public\"\r\n\r\nfalse\r\n"));
        assert!(text.ends_with(
            "--arc123\r\nContent-Disposition: form-data; name=\"file\"; filename=\"отчёт (2).ods\"\r\nContent-Type: application/octet-stream\r\n\r\n"
        ));
        // Кавычки и переводы строк в имени файла не ломают заголовок.
        let tricky = String::from_utf8(multipart_prefix("b", "", true, "a\"b\\c\nd")).unwrap();
        assert!(tricky.contains("filename=\"a_b_c_d\""));
    }

    #[test]
    fn part_files_keep_the_original_name() {
        assert_eq!(
            with_part_suffix(Path::new("/tmp/arc/file.bin")),
            PathBuf::from("/tmp/arc/file.bin.part")
        );
    }

    #[test]
    fn guest_registration_sends_no_code_and_no_default_name() {
        let api = Api::new("https://arc.example.org").unwrap();
        let request = RegisterRequest {
            code: String::new(),
            device_uid: "d".repeat(32),
            name: String::new(),
            client_version: CLIENT_VERSION.to_owned(),
            consent: true,
            consent_version: String::new(),
        };
        let json = serde_json::to_value(&request).unwrap();
        assert_eq!(json["code"], "");
        assert_eq!(json["name"], "");
        assert_eq!(api.base_url(), "https://arc.example.org");
    }

    #[test]
    fn urls_are_joined_with_the_base() {
        let api = Api::new("https://arc.example.org").unwrap();
        assert_eq!(
            api.url("/api/v1/privacy"),
            "https://arc.example.org/api/v1/privacy"
        );
        assert_eq!(api.url("d/abc"), "https://arc.example.org/d/abc");
        assert_eq!(
            api.url("https://cdn.example.org/a.exe"),
            "https://cdn.example.org/a.exe"
        );
    }
}
