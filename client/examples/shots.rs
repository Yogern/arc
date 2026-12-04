//! Снимки интерфейса без окна: проверка оформления и анимаций.
//!
//! Пример рисует экраны клиента в памяти (без окна и видеокарты) и сохраняет
//! кадры в BMP. Запуск:
//!
//! ```text
//! cargo run --release --example shots -- <папка>
//! ```

use std::fs;
use std::path::{Path, PathBuf};

use arc_client::app::{ArcApp, ItemState, Screen, Tab, ToastKind};
use arc_client::config::ThemeChoice;
use arc_client::model::{CatalogItem, PrivacyInfo};
use arc_client::ui::theme::install_fonts;
use eframe::egui::epaint::{
    ClippedPrimitive, ImageData, ImageDelta, Mesh, Primitive, TextureId, Vertex,
};
use eframe::egui::{self, Pos2, Rect};

const WIDTH: f32 = 980.0;
const HEIGHT: f32 = 660.0;
const PIXELS_PER_POINT: f32 = 1.0;

const ITEMS: &str = r#"[
  {"slug":"arc-notes","name":"ARC Notes","summary":"Быстрые заметки с синхронизацией между устройствами и поиском по тексту.","category":"Продуктивность","publisher":"ARC Labs","publisher_verified":true,"website_url":"https://arc.example.org/notes","license":"MIT","page_url":"https://arc.example.org/apps/arc-notes","assignment_id":"a1","assigned_at":"2026-12-01T10:00:00+00:00","note":"Установите до пятницы","latest":{"id":"ver-notes","version":"2.4.1","published_at":"2026-11-28T09:00:00+00:00","changelog":"Исправлена синхронизация.\nДобавлены теги и быстрый поиск.","supported_windows":["10","11"],"architectures":["x64","arm64"],"file":{"filename":"arc-notes-2.4.1-setup.exe","size":48234496,"sha256":"3f2a9c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f80","content_type":"application/octet-stream","download_url":"/d/3f2a/arc-notes-2.4.1-setup.exe","signature":{"present":true,"verified":true,"signer":"ARC Labs","notes":[]},"antivirus":"Проверен: угроз не найдено"}}},
  {"slug":"backup","name":"Резервное копирование","summary":"Шифрованные копии папок по расписанию.","category":"Система","publisher":"ООО «Сейф»","publisher_verified":true,"website_url":"","license":"Проприетарная","page_url":"https://arc.example.org/apps/backup","assignment_id":"a2","assigned_at":"2026-11-20T10:00:00+00:00","note":null,"latest":{"id":"ver-backup","version":"5.0.2","published_at":"2026-10-15T09:00:00+00:00","changelog":"","supported_windows":["10","11"],"architectures":["x64"],"file":{"filename":"backup-5.0.2-x64.msi","size":125829120,"sha256":"aa11bb22cc33dd44ee55ff6677889900aa11bb22cc33dd44ee55ff6677889900","content_type":"application/octet-stream","download_url":"/d/aa11/backup-5.0.2-x64.msi","signature":{"present":true,"verified":null,"signer":"ООО «Сейф»","notes":["Не удалось загрузить список отзыва сертификатов"]},"antivirus":""}}},
  {"slug":"reports","name":"Редактор отчётов","summary":"Таблицы, диаграммы и выгрузка в PDF.","category":"Офис","publisher":"Открытые программы","publisher_verified":false,"website_url":"","license":"GPL-3.0","page_url":"https://arc.example.org/apps/reports","assignment_id":"a3","assigned_at":"2026-11-18T10:00:00+00:00","note":null,"latest":{"id":"ver-reports","version":"1.9.0","published_at":"2026-09-02T09:00:00+00:00","changelog":"","supported_windows":["10","11"],"architectures":["x64"],"file":{"filename":"reports-1.9.0.msi","size":23068672,"sha256":"bb22cc33dd44ee55ff6677889900aa11bb22cc33dd44ee55ff6677889900aa11","content_type":"application/octet-stream","download_url":"/d/bb22/reports-1.9.0.msi","signature":{"present":false,"verified":null,"signer":"","notes":[]},"antivirus":"Проверен: угроз не найдено"}}},
  {"slug":"sources","name":"Исходники ARC","summary":"Архив исходного кода для сборки вручную.","category":"Разработка","publisher":"ARC Labs","publisher_verified":true,"website_url":"","license":"MIT","page_url":"https://arc.example.org/apps/sources","assignment_id":"a4","assigned_at":"2026-11-10T10:00:00+00:00","note":null,"latest":{"id":"ver-sources","version":"0.9.3","published_at":"2026-08-21T09:00:00+00:00","changelog":"","supported_windows":["10","11"],"architectures":["x64"],"file":{"filename":"arc-sources-0.9.3.zip","size":1572864,"sha256":"cc33dd44ee55ff6677889900aa11bb22cc33dd44ee55ff6677889900aa11bb22","content_type":"application/zip","download_url":"/d/cc33/arc-sources-0.9.3.zip","signature":{"present":false,"verified":null,"signer":"","notes":[]},"antivirus":""}}},
  {"slug":"player","name":"Медиаплеер","summary":"Лёгкий плеер с поддержкой субтитров.","category":"Мультимедиа","publisher":"Частный разработчик","publisher_verified":false,"website_url":"","license":"BSD-3-Clause","page_url":"https://arc.example.org/apps/player","assignment_id":"a5","assigned_at":"2026-11-05T10:00:00+00:00","note":null,"latest":{"id":"ver-player","version":"3.1.0","published_at":"2026-07-30T09:00:00+00:00","changelog":"","supported_windows":["10","11"],"architectures":["x64"],"file":{"filename":"player-3.1.0-setup.exe","size":31457280,"sha256":"dd44ee55ff6677889900aa11bb22cc33dd44ee55ff6677889900aa11bb22cc33","content_type":"application/octet-stream","download_url":"/d/dd44/player-3.1.0-setup.exe","signature":{"present":true,"verified":false,"signer":"Неизвестный издатель","notes":["Сертификат отозван"]},"antivirus":""}}}
]"#;

const PRIVACY: &str = r#"{
  "service": "ARC — каталог приложений",
  "base_url": "https://arc.example.org",
  "privacy_url": "https://arc.example.org/privacy",
  "consent_version": "1.0",
  "privacy_notice_version": "1.0",
  "purpose": "Клиент показывает назначенные вам приложения, скачивает файлы и передаёт статус установки.",
  "collected_fields": ["Случайный идентификатор устройства", "Имя устройства", "Версия клиента", "Отметки активности", "Статусы загрузки и установки"],
  "not_collected": ["Серийные номера оборудования", "Список файлов на компьютере", "Содержимое экрана", "Пароли и данные браузера"],
  "heartbeat_interval_seconds": 300,
  "server_time": "2026-12-04T10:00:00+00:00"
}"#;

/// Холст с premultiplied-цветами.
struct Canvas {
    width: usize,
    height: usize,
    pixels: Vec<[f32; 4]>,
}

impl Canvas {
    fn new(width: usize, height: usize) -> Self {
        Self {
            width,
            height,
            pixels: vec![[1.0; 4]; width * height],
        }
    }

    fn blend(&mut self, x: usize, y: usize, src: [f32; 4]) {
        let dst = &mut self.pixels[y * self.width + x];
        for channel in 0..4 {
            dst[channel] = src[channel] + dst[channel] * (1.0 - src[3]);
        }
    }

    fn save_bmp(&self, path: &Path) {
        let row = (self.width * 3).div_ceil(4) * 4;
        let size = 54 + row * self.height;
        let mut data = Vec::with_capacity(size);
        data.extend_from_slice(b"BM");
        data.extend_from_slice(&(size as u32).to_le_bytes());
        data.extend_from_slice(&0u32.to_le_bytes());
        data.extend_from_slice(&54u32.to_le_bytes());
        data.extend_from_slice(&40u32.to_le_bytes());
        data.extend_from_slice(&(self.width as i32).to_le_bytes());
        data.extend_from_slice(&(self.height as i32).to_le_bytes());
        data.extend_from_slice(&1u16.to_le_bytes());
        data.extend_from_slice(&24u16.to_le_bytes());
        data.extend_from_slice(&0u32.to_le_bytes());
        data.extend_from_slice(&((row * self.height) as u32).to_le_bytes());
        data.extend_from_slice(&2835i32.to_le_bytes());
        data.extend_from_slice(&2835i32.to_le_bytes());
        data.extend_from_slice(&0u32.to_le_bytes());
        data.extend_from_slice(&0u32.to_le_bytes());
        for y in (0..self.height).rev() {
            let mut written = 0;
            for x in 0..self.width {
                let pixel = self.pixels[y * self.width + x];
                for channel in [2, 1, 0] {
                    data.push((pixel[channel].clamp(0.0, 1.0) * 255.0 + 0.5) as u8);
                }
                written += 3;
            }
            while written < row {
                data.push(0);
                written += 1;
            }
        }
        fs::write(path, data).expect("запись BMP");
    }
}

/// Атлас шрифтов: premultiplied sRGBA.
struct Atlas {
    width: usize,
    height: usize,
    pixels: Vec<[f32; 4]>,
}

impl Atlas {
    fn new() -> Self {
        Self {
            width: 1,
            height: 1,
            pixels: vec![[1.0; 4]],
        }
    }

    fn apply(&mut self, id: TextureId, delta: &ImageDelta) {
        if id != TextureId::default() {
            return;
        }
        let size = delta.image.size();
        let pixels: Vec<[f32; 4]> = match &delta.image {
            ImageData::Font(font) => font
                .srgba_pixels(None)
                .map(|color| {
                    let rgba = color.to_array();
                    [
                        rgba[0] as f32 / 255.0,
                        rgba[1] as f32 / 255.0,
                        rgba[2] as f32 / 255.0,
                        rgba[3] as f32 / 255.0,
                    ]
                })
                .collect(),
            ImageData::Color(image) => image
                .pixels
                .iter()
                .map(|color| {
                    let rgba = color.to_array();
                    [
                        rgba[0] as f32 / 255.0,
                        rgba[1] as f32 / 255.0,
                        rgba[2] as f32 / 255.0,
                        rgba[3] as f32 / 255.0,
                    ]
                })
                .collect(),
        };
        match delta.pos {
            None => {
                self.width = size[0];
                self.height = size[1];
                self.pixels = pixels;
            }
            Some([x, y]) => {
                for row in 0..size[1] {
                    for col in 0..size[0] {
                        let (tx, ty) = (x + col, y + row);
                        if tx < self.width && ty < self.height {
                            self.pixels[ty * self.width + tx] = pixels[row * size[0] + col];
                        }
                    }
                }
            }
        }
    }

    fn sample(&self, u: f32, v: f32) -> [f32; 4] {
        let x = (u * self.width as f32 - 0.5).clamp(0.0, (self.width - 1) as f32);
        let y = (v * self.height as f32 - 0.5).clamp(0.0, (self.height - 1) as f32);
        let (x0, y0) = (x.floor() as usize, y.floor() as usize);
        let (x1, y1) = ((x0 + 1).min(self.width - 1), (y0 + 1).min(self.height - 1));
        let (fx, fy) = (x - x0 as f32, y - y0 as f32);
        let at = |px: usize, py: usize| self.pixels[py * self.width + px];
        let mut out = [0.0f32; 4];
        for (channel, value) in out.iter_mut().enumerate() {
            let top = at(x0, y0)[channel] * (1.0 - fx) + at(x1, y0)[channel] * fx;
            let bottom = at(x0, y1)[channel] * (1.0 - fx) + at(x1, y1)[channel] * fx;
            *value = top * (1.0 - fy) + bottom * fy;
        }
        out
    }
}

fn edge(a: (f32, f32), b: (f32, f32), p: (f32, f32)) -> f32 {
    (b.0 - a.0) * (p.1 - a.1) - (b.1 - a.1) * (p.0 - a.0)
}

fn draw_triangle(canvas: &mut Canvas, atlas: &Atlas, v: [&Vertex; 3], clip: Rect) {
    let scale = PIXELS_PER_POINT;
    let points: Vec<(f32, f32)> = v
        .iter()
        .map(|vertex| (vertex.pos.x * scale, vertex.pos.y * scale))
        .collect();
    let (a, b, c) = (points[0], points[1], points[2]);
    let area = edge(a, b, c);
    if area.abs() < 1e-6 {
        return;
    }
    let min_x =
        a.0.min(b.0)
            .min(c.0)
            .floor()
            .max(clip.min.x * scale)
            .max(0.0) as usize;
    let max_x = ((a.0.max(b.0).max(c.0).ceil().min(clip.max.x * scale) as usize).min(canvas.width))
        .saturating_sub(1);
    let min_y =
        a.1.min(b.1)
            .min(c.1)
            .floor()
            .max(clip.min.y * scale)
            .max(0.0) as usize;
    let max_y = ((a.1.max(b.1).max(c.1).ceil().min(clip.max.y * scale) as usize)
        .min(canvas.height))
    .saturating_sub(1);
    let colors: Vec<[f32; 4]> = v
        .iter()
        .map(|vertex| {
            let rgba = vertex.color.to_array();
            [
                rgba[0] as f32 / 255.0,
                rgba[1] as f32 / 255.0,
                rgba[2] as f32 / 255.0,
                rgba[3] as f32 / 255.0,
            ]
        })
        .collect();
    for y in min_y..=max_y {
        for x in min_x..=max_x {
            // Смещение в одну сторону: пиксель на общей границе двух треугольников
            // достаётся только одному из них, иначе полупрозрачные фигуры дают шов.
            let p = (x as f32 + 0.5 + 1.0 / 1024.0, y as f32 + 0.5 + 1.0 / 512.0);
            let w = [
                edge(b, c, p) / area,
                edge(c, a, p) / area,
                edge(a, b, p) / area,
            ];
            // egui не гарантирует порядок обхода вершин: принимаем оба направления.
            let inside = w.iter().all(|value| *value >= 0.0) || w.iter().all(|value| *value <= 0.0);
            if !inside {
                continue;
            }
            let u = w[0] * v[0].uv.x + w[1] * v[1].uv.x + w[2] * v[2].uv.x;
            let tex = atlas.sample(u, w[0] * v[0].uv.y + w[1] * v[1].uv.y + w[2] * v[2].uv.y);
            let mut src = [0.0f32; 4];
            for channel in 0..4 {
                let color = w[0] * colors[0][channel]
                    + w[1] * colors[1][channel]
                    + w[2] * colors[2][channel];
                src[channel] = color * tex[channel];
            }
            canvas.blend(x, y, src);
        }
    }
}

fn draw_primitive(canvas: &mut Canvas, atlas: &Atlas, primitive: &ClippedPrimitive) {
    let Primitive::Mesh(mesh) = &primitive.primitive else {
        return;
    };
    draw_mesh(canvas, atlas, mesh, primitive.clip_rect);
}

fn draw_mesh(canvas: &mut Canvas, atlas: &Atlas, mesh: &Mesh, clip: Rect) {
    for triangle in mesh.indices.chunks_exact(3) {
        let vertices = [
            &mesh.vertices[triangle[0] as usize],
            &mesh.vertices[triangle[1] as usize],
            &mesh.vertices[triangle[2] as usize],
        ];
        draw_triangle(canvas, atlas, vertices, clip);
    }
}

fn items() -> Vec<CatalogItem> {
    serde_json::from_str(ITEMS).expect("каталог")
}

fn base_app(ctx: &egui::Context, theme: ThemeChoice) -> ArcApp {
    let mut app = ArcApp::with_context(ctx.clone(), None);
    app.config.theme = theme;
    app.config.animations = true;
    app.started_at = -100.0;
    app.changed_at = -100.0;
    app.list_shown_at = -100.0;
    app.applied_dark = None;
    app.screen = Screen::Connect;
    app
}

fn main() {
    let out = PathBuf::from(
        std::env::args()
            .nth(1)
            .unwrap_or_else(|| "shots".to_owned()),
    );
    fs::create_dir_all(&out).expect("папка для снимков");
    let home = std::env::temp_dir().join("arc-shots-home");
    let _ = fs::create_dir_all(&home);
    std::env::set_var("ARC_CLIENT_HOME", &home);

    let ctx = egui::Context::default();
    install_fonts(&ctx);
    let mut atlas = Atlas::new();
    let mut time = 0.0f64;

    let mut scenes: Vec<(&str, ArcApp, usize)> = Vec::new();

    // 1. Заставка: логотип в процессе прорисовки.
    let mut app = base_app(&ctx, ThemeChoice::Dark);
    app.started_at = 0.0;
    scenes.push(("01-splash", app, 30));

    // 2-3. Подключение.
    scenes.push(("02-connect-dark", base_app(&ctx, ThemeChoice::Dark), 20));
    let mut app = base_app(&ctx, ThemeChoice::Light);
    app.server_input = "https://arc.example.org".to_owned();
    app.error = "Нет связи с сервером: проверьте адрес".to_owned();
    scenes.push(("03-connect-light-error", app, 20));

    // 4. Согласие.
    let mut app = base_app(&ctx, ThemeChoice::Light);
    app.privacy = Some(serde_json::from_str::<PrivacyInfo>(PRIVACY).unwrap());
    app.screen = Screen::Consent;
    scenes.push(("04-consent-light", app, 20));

    // 5. Регистрация.
    let mut app = base_app(&ctx, ThemeChoice::Dark);
    app.privacy = Some(serde_json::from_str::<PrivacyInfo>(PRIVACY).unwrap());
    app.screen = Screen::Register;
    app.code_input = "ABCD-EFGH-IJKL".to_owned();
    app.name_input = "Рабочий ПК".to_owned();
    scenes.push(("05-register-dark", app, 20));

    // 6-7. Список назначенных приложений.
    let mut app = base_app(&ctx, ThemeChoice::Dark);
    app.screen = Screen::Main;
    app.token = Some("demo-token".to_owned());
    app.config.server_url = "https://arc.example.org".to_owned();
    app.online = Some(true);
    app.assignments = items();
    app.catalog = items();
    app.states.insert(
        "ver-backup".to_owned(),
        ItemState::Downloading {
            downloaded: 19_293_798,
            total: 125_829_120,
            speed: 8_650_000.0,
        },
    );
    app.states.insert(
        "ver-reports".to_owned(),
        ItemState::Ready {
            path: PathBuf::from("C:/Users/User/Downloads/ARC/reports-1.9.0.msi"),
        },
    );
    app.states.insert(
        "ver-sources".to_owned(),
        ItemState::Installed {
            path: PathBuf::from("C:/Users/User/Downloads/ARC/arc-sources-0.9.3.zip"),
        },
    );
    scenes.push(("06-main-dark", app, 30));

    let mut app = base_app(&ctx, ThemeChoice::Light);
    app.screen = Screen::Main;
    app.token = Some("demo-token".to_owned());
    app.config.server_url = "https://arc.example.org".to_owned();
    app.online = Some(true);
    app.assignments = items();
    app.catalog = items();
    app.states.insert(
        "ver-player".to_owned(),
        ItemState::Failed {
            message: "Контрольная сумма файла не совпала — файл удалён".to_owned(),
        },
    );
    app.states.insert(
        "ver-backup".to_owned(),
        ItemState::AwaitingConfirmation {
            path: PathBuf::from("C:/Users/User/Downloads/ARC/backup-5.0.2-x64.msi"),
        },
    );
    app.toast(
        ToastKind::Success,
        "Файл готов",
        "Контрольная сумма совпала",
    );
    scenes.push(("07-main-light-toast", app, 30));

    // 8. Появление карточек: середина анимации.
    let mut app = base_app(&ctx, ThemeChoice::Dark);
    app.screen = Screen::Main;
    app.token = Some("demo-token".to_owned());
    app.config.server_url = "https://arc.example.org".to_owned();
    app.online = Some(true);
    app.assignments = items();
    app.catalog = items();
    app.list_shown_at = app.now;
    scenes.push(("08-main-entering", app, 11));

    // 9. Каталог с поиском.
    let mut app = base_app(&ctx, ThemeChoice::Light);
    app.screen = Screen::Main;
    app.token = Some("demo-token".to_owned());
    app.config.server_url = "https://arc.example.org".to_owned();
    app.online = Some(false);
    app.tab = Tab::Catalog;
    app.catalog = items();
    app.assignments = items();
    app.query = "ARC".to_owned();
    scenes.push(("09-catalog-light-search", app, 30));

    // 10. Карточка приложения.
    let mut app = base_app(&ctx, ThemeChoice::Dark);
    app.screen = Screen::Detail;
    app.token = Some("demo-token".to_owned());
    app.config.server_url = "https://arc.example.org".to_owned();
    app.online = Some(true);
    app.assignments = items();
    app.catalog = items();
    app.selected = Some("arc-notes".to_owned());
    scenes.push(("10-detail-dark", app, 30));

    // 11-12. Настройки.
    let mut app = base_app(&ctx, ThemeChoice::Dark);
    app.screen = Screen::Settings;
    app.token = Some("demo-token".to_owned());
    app.config.server_url = "https://arc.example.org".to_owned();
    app.config.device_name = "Рабочий ПК".to_owned();
    app.config.device_uid =
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef".to_owned();
    scenes.push(("11-settings-dark", app, 30));

    let mut app = base_app(&ctx, ThemeChoice::Light);
    app.screen = Screen::Settings;
    app.token = Some("demo-token".to_owned());
    app.config.server_url = "https://arc.example.org".to_owned();
    app.config.device_name = "Рабочий ПК".to_owned();
    app.config.device_uid =
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef".to_owned();
    app.confirm_revoke = true;
    scenes.push(("12-settings-light-confirm", app, 30));

    // 13. Пустой список.
    let mut app = base_app(&ctx, ThemeChoice::Light);
    app.screen = Screen::Main;
    app.token = Some("demo-token".to_owned());
    app.config.server_url = "https://arc.example.org".to_owned();
    app.online = Some(true);
    scenes.push(("13-main-empty-light", app, 30));

    for (name, mut app, frames) in scenes {
        let mut canvas = Canvas::new(WIDTH as usize, HEIGHT as usize);
        for frame in 0..frames {
            time += 1.0 / 60.0;
            let input = egui::RawInput {
                screen_rect: Some(Rect::from_min_size(Pos2::ZERO, egui::vec2(WIDTH, HEIGHT))),
                time: Some(time),
                predicted_dt: 1.0 / 60.0,
                ..Default::default()
            };
            let output = ctx.run(input, |ctx| app.draw(ctx));
            for (id, delta) in &output.textures_delta.set {
                atlas.apply(*id, delta);
            }
            if frame + 1 == frames {
                // SHOTS_DEBUG=1 печатает границы примитивов: удобно при разборе вёрстки.
                let debug = std::env::var_os("SHOTS_DEBUG").is_some();
                for primitive in ctx.tessellate(output.shapes, PIXELS_PER_POINT) {
                    if debug {
                        if let Primitive::Mesh(mesh) = &primitive.primitive {
                            let bounds =
                                mesh.vertices
                                    .iter()
                                    .fold(Rect::NOTHING, |mut rect, vertex| {
                                        rect.extend_with(vertex.pos);
                                        rect
                                    });
                            println!(
                                "{name}: clip {:?} mesh {:?} triangles={}",
                                primitive.clip_rect,
                                bounds,
                                mesh.indices.len() / 3
                            );
                        }
                    }
                    draw_primitive(&mut canvas, &atlas, &primitive);
                }
            }
        }
        canvas.save_bmp(&out.join(format!("{name}.bmp")));
        println!("{name}.bmp");
    }
}
