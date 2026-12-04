//! Экраны клиента: подключение, согласие, регистрация, список, приложение, настройки.

use std::path::PathBuf;

use eframe::egui::{self, Color32, Key, Rect, Rounding, Sense, Stroke, Vec2};

use crate::app::{confirm_row, error_line, ArcApp, ItemState, Screen, Tab, ToastKind};
use crate::config::{self, ThemeChoice};
use crate::installer;
use crate::model::{format_bytes, format_date, format_speed, CatalogItem, FileInfo};
use crate::ui::anim::{lerp_color, smooth};
use crate::ui::icons;
use crate::ui::theme::{font, Palette};
use crate::ui::widgets::{ButtonKind, StatusIcon, UiKit};

/// Длительность появления одной карточки и шаг задержки между ними.
const ENTER_SECONDS: f64 = 0.34;
const STAGGER: f64 = 0.045;
const MAX_STAGGER: f64 = 0.4;

/// Действие, выбранное пользователем в карточке (применяется после отрисовки).
#[derive(Debug)]
enum CardAction {
    Open(String),
    Download { version_id: String, file: FileInfo },
    Cancel(String),
    Install { version_id: String, path: PathBuf },
    Confirm { version_id: String, path: PathBuf },
    Reveal(PathBuf),
}

/// Размещает содержимое в колонке фиксированной ширины по центру окна.
/// Карточка заданной ширины, выровненная по центру по горизонтали.
///
/// Отступ сверху задаёт вызывающий код: обычно он центрирует карточку по
/// вертикали. Возвращает прямоугольник карточки.
fn centered(
    ui: &mut egui::Ui,
    width: f32,
    top: f32,
    add: impl FnOnce(&mut egui::Ui) -> egui::Rect,
) -> egui::Rect {
    ui.with_layout(egui::Layout::top_down(egui::Align::Center), |ui| {
        ui.set_width(width);
        ui.add_space(top);
        ui.with_layout(egui::Layout::top_down(egui::Align::Min), add)
            .inner
    })
    .inner
}

fn publisher_line(item: &CatalogItem) -> String {
    match (item.publisher.trim(), item.category.trim()) {
        ("", "") => "Издатель не указан".to_owned(),
        (publisher, "") => publisher.to_owned(),
        ("", category) => category.to_owned(),
        (publisher, category) => format!("{publisher} · {category}"),
    }
}

fn short_hash(hash: &str) -> String {
    let chars: Vec<char> = hash.chars().collect();
    if chars.len() <= 40 {
        return hash.to_owned();
    }
    let head: String = chars[..16].iter().collect();
    let tail: String = chars[chars.len() - 16..].iter().collect();
    format!("{head}…{tail}")
}

/// Ширина кнопки выбора варианта.
fn choice_width(kit: &UiKit<'_>, label: &str) -> f32 {
    kit.text_width(label, 500, 13.5) + 26.0
}

/// Высота строки настройки: заголовок, пояснение и переключатель.
fn setting_height(kit: &UiKit<'_>, title: &str, hint: &str) -> f32 {
    let spacing = kit.ui.spacing().item_spacing;
    let width = (kit.ui.available_width() - 44.0 - spacing.x).max(60.0);
    kit.text_height(title, 400, 13.0) + spacing.y + kit.wrapped_height(hint, 400, 12.5, width)
}

/// Вкладка с плавной подсветкой и подчёркиванием. Возвращает `true` при нажатии.
fn tab_button(kit: &mut UiKit<'_>, id: &str, label: &str, count: usize, selected: bool) -> bool {
    let p = kit.p;
    let text = if count > 0 {
        format!("{label}  {count}")
    } else {
        label.to_owned()
    };
    let width = kit.text_width(&text, 500, 14.0) + 28.0;
    let (rect, response) = kit
        .ui
        .allocate_exact_size(Vec2::new(width, 38.0), Sense::click());
    let t = kit.selected(id, selected);
    let hover_id = kit.ui.make_persistent_id((id, "hover"));
    let hover = smooth(
        kit.ui.ctx(),
        hover_id,
        response.hovered(),
        kit.animations,
        0.14,
    );
    if kit.ui.is_rect_visible(rect) {
        let painter = kit.ui.painter().clone();
        let alpha = kit.alpha;
        painter.rect_filled(
            rect,
            Rounding::same(9.0),
            lerp_color(Color32::TRANSPARENT, p.accent_soft, hover).gamma_multiply(alpha),
        );
        let color = lerp_color(p.text_muted, p.text, t).gamma_multiply(alpha);
        let galley = painter.layout_no_wrap(text, font(500, 14.0), color);
        painter.galley_with_override_text_color(rect.center() - galley.size() / 2.0, galley, color);
        if t > 0.0 {
            let left = rect.left() + 10.0;
            let line = Rect::from_min_max(
                egui::pos2(left, rect.bottom() - 2.0),
                egui::pos2(left + (rect.width() - 20.0) * t, rect.bottom()),
            );
            painter.rect_filled(line, Rounding::same(1.0), p.accent.gamma_multiply(alpha));
        }
    }
    response.clicked()
}

/// Кнопка выбора из нескольких вариантов (сегментированный переключатель).
fn choice_button(
    kit: &mut UiKit<'_>,
    id: impl std::hash::Hash,
    label: &str,
    selected: bool,
) -> bool {
    let p = kit.p;
    let width = choice_width(kit, label);
    let (rect, response) = kit
        .ui
        .allocate_exact_size(Vec2::new(width, 32.0), Sense::click());
    let base = kit.ui.make_persistent_id(id);
    let t = kit.selected(base.with("selected"), selected);
    let hover = smooth(
        kit.ui.ctx(),
        base.with("hover"),
        response.hovered(),
        kit.animations,
        0.14,
    );
    if kit.ui.is_rect_visible(rect) {
        let painter = kit.ui.painter().clone();
        let alpha = kit.alpha;
        painter.rect_filled(
            rect,
            Rounding::same(8.0),
            lerp_color(
                lerp_color(Color32::TRANSPARENT, p.accent_soft, hover),
                p.accent_soft,
                t,
            )
            .gamma_multiply(alpha),
        );
        painter.rect_stroke(
            rect,
            Rounding::same(8.0),
            Stroke::new(
                1.0_f32,
                lerp_color(p.border, p.accent, t).gamma_multiply(alpha),
            ),
        );
        let color = lerp_color(p.text_muted, p.accent, t).gamma_multiply(alpha);
        let galley = painter.layout_no_wrap(label.to_owned(), font(500, 13.5), color);
        painter.galley_with_override_text_color(rect.center() - galley.size() / 2.0, galley, color);
    }
    response.clicked()
}

/// Строка «параметр — значение»: значение выровнено по правому краю.
fn fact_row(kit: &mut UiKit<'_>, label: &str, value: &str) {
    let width = kit.text_width(value, 500, 13.0);
    kit.row(|kit| {
        kit.text(label, 400, 13.0, kit.p.text_muted);
        kit.spacer_for(&[width]);
        kit.text(value, 500, 13.0, kit.p.text);
    });
}

/// Параметр с многострочным значением: подпись сверху, значение под ней.
fn fact(kit: &mut UiKit<'_>, label: &str, value: &str) {
    kit.text(label, 400, 13.0, kit.p.text_muted);
    kit.paragraph(value, 500, 13.0, kit.p.text);
}

/// Сведения о подписи файла: значок и пояснение.
fn signature_line(kit: &mut UiKit<'_>, file: &FileInfo) {
    let p = kit.p;
    let signature = &file.signature;
    let (icon, text) = if !signature.present {
        (StatusIcon::Warn, "Файл не подписан".to_owned())
    } else {
        match signature.verified {
            Some(true) => (
                StatusIcon::Ok,
                if signature.signer.trim().is_empty() {
                    "Подпись проверена".to_owned()
                } else {
                    format!("Подпись проверена: {}", signature.signer)
                },
            ),
            Some(false) => (StatusIcon::Danger, "Подпись не прошла проверку".to_owned()),
            None => (StatusIcon::Warn, "Подпись не удалось проверить".to_owned()),
        }
    };
    kit.row(|kit| {
        kit.status_icon(icon, 16.0);
        kit.paragraph(&text, 400, 13.0, p.text_muted);
    });
    for note in &signature.notes {
        if !note.trim().is_empty() {
            kit.paragraph(note, 400, 12.5, p.text_faint);
        }
    }
}

/// Область действий: зависит от состояния загрузки и установки.
fn action_area(
    kit: &mut UiKit<'_>,
    slug: &str,
    version_id: &str,
    file: &FileInfo,
    state: Option<&ItemState>,
    actions: &mut Vec<CardAction>,
) {
    let p = kit.p;
    let key = |name: &str| (slug.to_owned(), name.to_owned());
    let installable = installer::is_installable(&file.filename);

    match state {
        Some(ItemState::Downloading {
            downloaded,
            total,
            speed,
        }) => {
            let fraction = if *total > 0 {
                *downloaded as f32 / *total as f32
            } else {
                0.0
            };
            let width = kit.ui.available_width();
            kit.progress_bar(fraction, width, p.accent);
            kit.row(|kit| {
                let label = if *total > 0 {
                    format!("{} из {}", format_bytes(*downloaded), format_bytes(*total))
                } else {
                    format_bytes(*downloaded)
                };
                kit.text(&label, 400, 12.5, p.text_muted);
                let speed_width = kit.text_width("000,0 МБ/с", 400, 12.5);
                let cancel_width = kit.button_width("Отменить");
                kit.spacer_for(&[speed_width, cancel_width]);
                kit.text(&format_speed(*speed), 400, 12.5, p.text_muted);
                if kit
                    .button(key("cancel"), "Отменить", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Cancel(version_id.to_owned()));
                }
            });
        }
        Some(ItemState::Ready { path }) => {
            kit.row(|kit| {
                kit.status_icon(StatusIcon::Ok, 16.0);
                kit.text("Файл скачан и проверен", 400, 13.0, p.text_muted);
                if installable {
                    let (folder, install) =
                        (kit.button_width("Папка"), kit.button_width("Установить"));
                    kit.spacer_for(&[folder, install]);
                    if kit
                        .button(key("reveal"), "Папка", ButtonKind::Ghost, true)
                        .clicked()
                    {
                        actions.push(CardAction::Reveal(path.clone()));
                    }
                    if kit
                        .button(key("install"), "Установить", ButtonKind::Primary, true)
                        .clicked()
                    {
                        actions.push(CardAction::Install {
                            version_id: version_id.to_owned(),
                            path: path.clone(),
                        });
                    }
                } else {
                    kit.spacer_for(&[kit.button_width("Открыть папку")]);
                    if kit
                        .button(key("reveal"), "Открыть папку", ButtonKind::Primary, true)
                        .clicked()
                    {
                        actions.push(CardAction::Reveal(path.clone()));
                    }
                }
            });
            if !installable {
                kit.paragraph(
                    "Это архив: клиент не распаковывает его автоматически.",
                    400,
                    12.5,
                    p.text_faint,
                );
            }
        }
        Some(ItemState::Installing { .. }) => {
            kit.row(|kit| {
                kit.spinner(18.0, p.accent);
                kit.paragraph(
                    "Идёт установка. Подтвердите действия в окне установщика.",
                    400,
                    13.0,
                    p.text_muted,
                );
            });
        }
        Some(ItemState::AwaitingConfirmation { path }) => {
            kit.row(|kit| {
                kit.status_icon(StatusIcon::Clock, 16.0);
                kit.text("Установщик запущен", 400, 13.0, p.text_muted);
                let (folder, confirm) =
                    (kit.button_width("Папка"), kit.button_width("Подтвердить"));
                kit.spacer_for(&[folder, confirm]);
                if kit
                    .button(key("reveal"), "Папка", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Reveal(path.clone()));
                }
                if kit
                    .button(key("confirm"), "Подтвердить", ButtonKind::Primary, true)
                    .clicked()
                {
                    actions.push(CardAction::Confirm {
                        version_id: version_id.to_owned(),
                        path: path.clone(),
                    });
                }
            });
            kit.paragraph(
                "Нажмите «Подтвердить», когда окно установщика закроется.",
                400,
                12.5,
                p.text_faint,
            );
        }
        Some(ItemState::Installed { path }) => {
            kit.row(|kit| {
                kit.status_icon(StatusIcon::Ok, 16.0);
                kit.text("Установлено", 500, 13.0, p.ok);
                kit.spacer_for(&[kit.button_width("Показать файл")]);
                if kit
                    .button(key("reveal"), "Показать файл", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Reveal(path.clone()));
                }
            });
        }
        Some(ItemState::Failed { message }) => {
            kit.row(|kit| {
                kit.status_icon(StatusIcon::Danger, 16.0);
                kit.paragraph(message, 400, 13.0, p.danger);
                kit.spacer_for(&[kit.button_width("Повторить")]);
                if kit
                    .button(key("retry"), "Повторить", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Download {
                        version_id: version_id.to_owned(),
                        file: file.clone(),
                    });
                }
            });
        }
        Some(ItemState::Cancelled) => {
            kit.row(|kit| {
                kit.status_icon(StatusIcon::Clock, 16.0);
                kit.text("Загрузка остановлена", 400, 13.0, p.text_muted);
                kit.spacer_for(&[kit.button_width("Продолжить")]);
                if kit
                    .button(key("resume"), "Продолжить", ButtonKind::Primary, true)
                    .clicked()
                {
                    actions.push(CardAction::Download {
                        version_id: version_id.to_owned(),
                        file: file.clone(),
                    });
                }
            });
        }
        None => {
            kit.row(|kit| {
                kit.text(&format_bytes(file.size), 400, 12.5, p.text_muted);
                let (details, download) =
                    (kit.button_width("Подробнее"), kit.button_width("Скачать"));
                kit.spacer_for(&[details, download]);
                if kit
                    .button(key("details"), "Подробнее", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Open(slug.to_owned()));
                }
                if kit
                    .button(key("download"), "Скачать", ButtonKind::Primary, true)
                    .clicked()
                {
                    actions.push(CardAction::Download {
                        version_id: version_id.to_owned(),
                        file: file.clone(),
                    });
                }
            });
        }
    }
}

/// Карточка приложения в списке.
fn item_card(
    kit: &mut UiKit<'_>,
    item: &CatalogItem,
    state: Option<&ItemState>,
    index: usize,
    shown_at: f64,
    actions: &mut Vec<CardAction>,
) {
    let p = kit.p;
    let animations = kit.animations;
    let delay = (index as f64 * STAGGER).min(MAX_STAGGER);
    let appear = kit.enter(shown_at, delay);
    let alpha = kit.alpha * appear;
    let outer_alpha = kit.alpha;
    kit.alpha = alpha;
    let frame = kit.card();
    kit.alpha = outer_alpha;
    frame.show(kit.ui, |ui| {
        let mut kit = UiKit::new(ui, p, alpha, animations);
        let mut open = false;
        let publisher = publisher_line(item);
        let title_height = kit.text_height(&item.name, 600, 15.0).max(15.0);
        let gap = kit.ui.spacing().item_spacing.y;
        let height = title_height + gap + kit.text_height(&publisher, 400, 12.5);
        kit.row_sized(height, |kit| {
            if kit
                .tile(&item.name, 44.0)
                .on_hover_cursor(egui::CursorIcon::PointingHand)
                .clicked()
            {
                open = true;
            }
            kit.column(|kit| {
                kit.row_sized(title_height, |kit| {
                    if kit
                        .link(&item.name, 600, 15.0, p.text)
                        .on_hover_cursor(egui::CursorIcon::PointingHand)
                        .clicked()
                    {
                        open = true;
                    }
                    if item.publisher_verified {
                        let response = kit.icon(icons::shield_check, 15.0, p.ok);
                        UiKit::tip(response, "Издатель подтверждён");
                    }
                });
                kit.text(&publisher, 400, 12.5, p.text_muted);
            });
            if let Some(version) = &item.latest {
                let badge = format!("v{}", version.version);
                let width = kit.badge_width(&badge);
                kit.spacer_for(&[width]);
                kit.badge(&badge, p.accent, p.accent_soft);
            }
        });
        if open {
            actions.push(CardAction::Open(item.slug.clone()));
        }
        if !item.summary.trim().is_empty() {
            kit.paragraph(&item.summary, 400, 13.0, p.text_muted);
        }
        if let Some(note) = item.note.as_ref().filter(|note| !note.trim().is_empty()) {
            kit.row(|kit| {
                kit.icon(icons::info, 15.0, p.info);
                kit.paragraph(note, 400, 12.5, p.text_muted);
            });
        }
        kit.ui.add_space(2.0);
        kit.divider();
        match item.latest.as_ref() {
            Some(version) => match version.file.as_ref() {
                Some(file) => action_area(&mut kit, &item.slug, &version.id, file, state, actions),
                None => kit.row(|kit| {
                    kit.status_icon(StatusIcon::Info, 16.0);
                    kit.text(
                        "У этой версии нет файла для Windows",
                        400,
                        13.0,
                        p.text_muted,
                    );
                }),
            },
            None => kit.row(|kit| {
                kit.status_icon(StatusIcon::Info, 16.0);
                kit.text("Нет опубликованной версии", 400, 13.0, p.text_muted);
            }),
        }
    });
}

impl ArcApp {
    fn apply(&mut self, action: CardAction) {
        match action {
            CardAction::Open(slug) => {
                self.selected = Some(slug);
                self.go(Screen::Detail);
            }
            CardAction::Download { version_id, file } => self.start_download(version_id, file),
            CardAction::Cancel(version_id) => self.cancel_download(&version_id),
            CardAction::Install { version_id, path } => self.start_install(version_id, path),
            CardAction::Confirm { version_id, path } => self.confirm_install(version_id, path),
            CardAction::Reveal(path) => {
                if let Err(message) = installer::reveal(&path) {
                    self.toast(ToastKind::Error, "Не удалось открыть папку", &message);
                }
            }
        }
    }

    /// Приложение, открытое на экране подробностей.
    fn selected_item(&self) -> Option<&CatalogItem> {
        let slug = self.selected.as_deref()?;
        self.assignments
            .iter()
            .chain(self.catalog.iter())
            .find(|item| item.slug == slug)
    }

    // --- Подключение ---

    pub(crate) fn draw_connect(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let animations = self.config.animations;
        let mut submit = false;
        let mut value = std::mem::take(&mut self.server_input);
        let error = self.error.clone();
        let busy = self.loading.privacy;
        let locked = self.server_source.locked();
        let warning = self.portable_warning.clone().unwrap_or_default();
        let top = self.centered_top(ui, Screen::Connect, 18.0);
        let rect = centered(ui, 520.0, top, |ui| {
            let kit = UiKit::new(ui, p, alpha, animations);
            kit.card()
                .show(kit.ui, |ui| {
                    let mut kit = UiKit::new(ui, p, alpha, animations);
                    kit.column(|kit| {
                        let (rect, _) = kit
                            .ui
                            .allocate_exact_size(Vec2::new(64.0, 64.0), egui::Sense::hover());
                        icons::logo(kit.ui.painter(), rect, p.text, p.layer, 1.0);
                        kit.ui.add_space(6.0);
                        kit.text("Подключение к ARC", 600, 22.0, p.text);
                        kit.paragraph(
                            if locked {
                                "Адрес сервера задан файлом arc-client.json рядом с программой."
                            } else {
                                "Укажите адрес сервера ARC, который выдал вам администратор."
                            },
                            400,
                            14.0,
                            p.text_muted,
                        );
                        kit.ui.add_space(8.0);
                        let width = kit.ui.available_width();
                        if locked {
                            // Адрес из файла не редактируется в окне: иначе он снова
                            // сменится при следующем запуске и токен перестанет подходить.
                            kit.text("Адрес сервера", 500, 13.0, p.text_muted);
                            kit.mono(&value, 15.0, p.text);
                            kit.paragraph(
                                "Чтобы сменить сервер, измените этот файл или удалите его.",
                                400,
                                12.5,
                                p.text_faint,
                            );
                        } else {
                            let response = kit.field(
                                "Адрес сервера",
                                &mut value,
                                config::DEFAULT_SERVER_URL,
                                width,
                                false,
                            );
                            if response.lost_focus()
                                && kit.ui.input(|input| input.key_pressed(Key::Enter))
                            {
                                submit = true;
                            }
                        }
                        error_line(kit, &error);
                        error_line(kit, &warning);
                        kit.ui.add_space(4.0);
                        kit.row(|kit| {
                            if busy {
                                kit.spinner(18.0, p.accent);
                                kit.text("Проверяем адрес…", 400, 13.0, p.text_muted);
                            }
                            kit.spacer_for(&[kit.button_width("Продолжить")]);
                            if kit
                                .button("connect-submit", "Продолжить", ButtonKind::Primary, !busy)
                                .clicked()
                            {
                                submit = true;
                            }
                        });
                    });
                })
                .response
                .rect
        });
        self.remember_card_height(Screen::Connect, rect.height());
        self.server_input = value;
        if submit && !busy {
            self.submit_server();
        }
    }

    // --- Согласие ---

    pub(crate) fn draw_consent(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let Some(info) = self.privacy.clone() else {
            self.go(Screen::Connect);
            return;
        };
        let animations = self.config.animations;
        let mut checked = self.consent_checked;
        let mut back = false;
        let mut next = false;
        let mut open_privacy = false;
        let error = self.error.clone();
        let top = self.centered_top(ui, Screen::Consent, 18.0);
        let rect = centered(ui, 680.0, top, |ui| {
            let kit = UiKit::new(ui, p, alpha, animations);
            kit.card()
                .show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("Перед подключением", 600, 22.0, p.text);
                kit.paragraph(&info.service, 500, 14.0, p.text_muted);
                kit.ui.add_space(4.0);
                kit.paragraph(&info.purpose, 400, 14.0, p.text);
                kit.ui.add_space(8.0);
                let collected = &info.collected_fields;
                let not_collected = &info.not_collected;
                if !collected.is_empty() && !not_collected.is_empty() {
                    // Два списка рядом: карточка помещается на экране целиком.
                    kit.ui.columns(2, |columns| {
                        let mut kit = UiKit::new(&mut columns[0], p, alpha, animations);
                        kit.text("Что передаётся", 600, 14.0, p.text);
                        for field in collected {
                            kit.row_sized(24.0, |kit| {
                                kit.icon(icons::check, 14.0, p.ok);
                                kit.paragraph(field, 400, 13.0, p.text_muted);
                            });
                        }
                        let mut kit = UiKit::new(&mut columns[1], p, alpha, animations);
                        kit.text("Что не передаётся", 600, 14.0, p.text);
                        for field in not_collected {
                            kit.row_sized(24.0, |kit| {
                                kit.icon(icons::close, 14.0, p.text_faint);
                                kit.paragraph(field, 400, 13.0, p.text_muted);
                            });
                        }
                    });
                } else if !collected.is_empty() {
                    kit.text("Что передаётся", 600, 14.0, p.text);
                    for field in collected {
                        kit.row_sized(24.0, |kit| {
                            kit.icon(icons::check, 14.0, p.ok);
                            kit.paragraph(field, 400, 13.0, p.text_muted);
                        });
                    }
                } else if !not_collected.is_empty() {
                    kit.text("Что не передаётся", 600, 14.0, p.text);
                    for field in not_collected {
                        kit.row_sized(24.0, |kit| {
                            kit.icon(icons::close, 14.0, p.text_faint);
                            kit.paragraph(field, 400, 13.0, p.text_muted);
                        });
                    }
                }
                kit.ui.add_space(6.0);
                kit.paragraph(
                    &format!(
                        "Отметка активности отправляется каждые {} секунд. Её можно отключить в настройках клиента или в личном кабинете. Сервер не присылает клиенту команд.",
                        info.heartbeat_interval_seconds
                    ),
                    400,
                    13.0,
                    p.text_faint,
                );
                kit.ui.add_space(4.0);
                if !info.privacy_url.trim().is_empty()
                    && kit
                        .button("consent-privacy", "Политика конфиденциальности", ButtonKind::Ghost, true)
                        .clicked()
                {
                    open_privacy = true;
                }
                kit.ui.add_space(4.0);
                kit.divider();
                let accept = "Я ознакомился с политикой конфиденциальности и согласен на передачу перечисленных данных.";
                let text_width = (kit.ui.available_width()
                    - 44.0
                    - kit.ui.spacing().item_spacing.x)
                    .max(60.0);
                let height = kit.wrapped_height(accept, 400, 13.0, text_width);
                kit.row_sized(height, |kit| {
                    kit.toggle("consent-accept", &mut checked);
                    kit.paragraph(accept, 400, 13.0, p.text);
                });
                error_line(&mut kit, &error);
                kit.ui.add_space(4.0);
                kit.row(|kit| {
                    let (back_width, next_width) =
                        (kit.button_width("Назад"), kit.button_width("Продолжить"));
                    kit.spacer_for(&[back_width, next_width]);
                    if kit.button("consent-back", "Назад", ButtonKind::Ghost, true).clicked() {
                        back = true;
                    }
                    if kit.button("consent-next", "Продолжить", ButtonKind::Primary, true).clicked() {
                        next = true;
                    }
                });
            })
                .response
                .rect
        });
        self.remember_card_height(Screen::Consent, rect.height());
        self.consent_checked = checked;
        if open_privacy {
            if let Err(message) = installer::open_url(&info.privacy_url) {
                self.toast(ToastKind::Error, "Не удалось открыть ссылку", &message);
            }
        }
        if back {
            self.go(Screen::Connect);
        }
        if next {
            self.submit_consent();
        }
    }

    // --- Регистрация ---

    pub(crate) fn draw_register(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let animations = self.config.animations;
        let mut back = false;
        let mut submit = false;
        let mut code = std::mem::take(&mut self.code_input);
        let mut name = std::mem::take(&mut self.name_input);
        let error = self.error.clone();
        let busy = self.loading.register;
        let top = self.centered_top(ui, Screen::Register, 18.0);
        let rect = centered(ui, 520.0, top, |ui| {
            let kit = UiKit::new(ui, p, alpha, animations);
            kit.card()
                .show(kit.ui, |ui| {
                    let mut kit = UiKit::new(ui, p, alpha, animations);
                    kit.text("Регистрация устройства", 600, 22.0, p.text);
                    kit.paragraph(
                        "Введите одноразовый код из личного кабинета. Код действует 15 минут.",
                        400,
                        14.0,
                        p.text_muted,
                    );
                    kit.ui.add_space(8.0);
                    let width = kit.ui.available_width();
                    let code_response =
                        kit.field("Код регистрации", &mut code, "ABCD-EFGH-IJKL", width, true);
                    if code_response.changed() {
                        let formatted = crate::model::format_registration_code(&code);
                        if formatted != code {
                            code = formatted;
                        }
                    }
                    let name_response = kit.field(
                        "Имя устройства",
                        &mut name,
                        "Например, Рабочий ПК",
                        width,
                        false,
                    );
                    let enter = (code_response.lost_focus() || name_response.lost_focus())
                        && kit.ui.input(|input| input.key_pressed(Key::Enter));
                    error_line(&mut kit, &error);
                    kit.ui.add_space(4.0);
                    kit.row(|kit| {
                        if busy {
                            kit.spinner(18.0, p.accent);
                            kit.text("Регистрируем…", 400, 13.0, p.text_muted);
                        }
                        let (back_width, submit_width) = (
                            kit.button_width("Назад"),
                            kit.button_width("Зарегистрировать"),
                        );
                        kit.spacer_for(&[back_width, submit_width]);
                        if kit
                            .button("register-back", "Назад", ButtonKind::Ghost, !busy)
                            .clicked()
                        {
                            back = true;
                        }
                        if kit
                            .button(
                                "register-submit",
                                "Зарегистрировать",
                                ButtonKind::Primary,
                                !busy,
                            )
                            .clicked()
                        {
                            submit = true;
                        }
                    });
                    if enter {
                        submit = true;
                    }
                })
                .response
                .rect
        });
        self.remember_card_height(Screen::Register, rect.height());
        self.code_input = code;
        self.name_input = name;
        if back && !busy {
            self.go(Screen::Consent);
        }
        if submit && !busy {
            self.submit_registration();
        }
    }

    // --- Список приложений ---

    pub(crate) fn draw_main(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let animations = self.config.animations;
        let now = self.now;
        let shown_at = self.list_shown_at;
        let tab = self.tab;
        let loading = self.loading.any();
        let assigned_count = self.assignments.len();
        let catalog_count = self.catalog.len();
        let has_token = self.token.is_some();
        let mut query = std::mem::take(&mut self.query);
        let mut actions: Vec<CardAction> = Vec::new();
        let mut new_tab: Option<Tab> = None;

        {
            let mut kit = UiKit::new(ui, p, alpha, animations);
            kit.row(|kit| {
                if tab_button(
                    kit,
                    "tab-assigned",
                    "Назначенные",
                    assigned_count,
                    tab == Tab::Assigned,
                ) {
                    new_tab = Some(Tab::Assigned);
                }
                if tab_button(
                    kit,
                    "tab-catalog",
                    "Каталог",
                    catalog_count,
                    tab == Tab::Catalog,
                ) {
                    new_tab = Some(Tab::Catalog);
                }
                // Поле ввода шире текстовой части на свои поля (4 px с каждой стороны).
                kit.spacer_for(&[18.0, 190.0]);
                kit.icon(icons::search, 18.0, p.text_faint);
                kit.ui.add(
                    egui::TextEdit::singleline(&mut query)
                        .hint_text("Поиск")
                        .desired_width(182.0),
                );
            });
            kit.ui.add_space(10.0);

            let items: &[CatalogItem] = match tab {
                Tab::Assigned => &self.assignments,
                Tab::Catalog => &self.catalog,
            };
            let needle = query.trim().to_lowercase();
            let visible: Vec<&CatalogItem> = items
                .iter()
                .filter(|item| {
                    needle.is_empty()
                        || item.name.to_lowercase().contains(&needle)
                        || item.publisher.to_lowercase().contains(&needle)
                        || item.category.to_lowercase().contains(&needle)
                })
                .collect();

            if loading && visible.is_empty() {
                for _ in 0..3 {
                    kit.card().show(kit.ui, |ui| {
                        let mut kit = UiKit::new(ui, p, alpha, animations);
                        kit.row_sized(33.0, |kit| {
                            kit.skeleton(44.0, 44.0);
                            kit.column(|kit| {
                                kit.skeleton(220.0, 14.0);
                                kit.skeleton(140.0, 11.0);
                            });
                        });
                        kit.skeleton(kit.ui.available_width(), 12.0);
                    });
                    kit.ui.add_space(10.0);
                }
            } else if visible.is_empty() {
                kit.card().show(kit.ui, |ui| {
                    let mut kit = UiKit::new(ui, p, alpha, animations);
                    kit.column(|kit| {
                        kit.icon(icons::package, 34.0, p.text_faint);
                        kit.ui.add_space(4.0);
                        let (title, hint) = if !needle.is_empty() {
                            ("Ничего не найдено", "Попробуйте изменить запрос")
                        } else if tab == Tab::Assigned {
                            (
                                "Пока ничего не назначено",
                                "Администратор назначает приложения в личном кабинете. Доступные программы есть на вкладке «Каталог».",
                            )
                        } else {
                            ("Каталог пуст", "На сервере пока нет опубликованных приложений.")
                        };
                        kit.text(title, 600, 16.0, p.text);
                        kit.paragraph(hint, 400, 13.0, p.text_muted);
                    });
                });
            } else {
                for (index, item) in visible.iter().enumerate() {
                    let state = item
                        .latest
                        .as_ref()
                        .and_then(|version| self.states.get(&version.id));
                    item_card(&mut kit, item, state, index, shown_at, &mut actions);
                    kit.ui.add_space(10.0);
                }
            }
            if animations && now - shown_at < MAX_STAGGER + ENTER_SECONDS + 0.1 {
                kit.ui.ctx().request_repaint();
            }
            let _ = has_token;
        }

        self.query = query;
        if let Some(tab) = new_tab {
            if tab != self.tab {
                self.tab = tab;
                self.list_shown_at = now;
            }
        }
        for action in actions {
            self.apply(action);
        }
    }

    // --- Приложение ---

    pub(crate) fn draw_detail(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let Some(item) = self.selected_item().cloned() else {
            self.go(Screen::Main);
            return;
        };
        let animations = self.config.animations;
        let mut actions: Vec<CardAction> = Vec::new();
        let mut back = false;
        let mut open_site = false;
        let mut open_page = false;
        let mut copied = false;
        let state = item
            .latest
            .as_ref()
            .and_then(|version| self.states.get(&version.id))
            .cloned();

        {
            let mut kit = UiKit::new(ui, p, alpha, animations);
            kit.row(|kit| {
                if kit
                    .icon_button("detail-back", icons::arrow_left, "Назад к списку", true)
                    .clicked()
                {
                    back = true;
                }
                kit.text("Назад к списку", 400, 13.0, p.text_muted);
            });
            kit.ui.add_space(6.0);
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                let publisher = publisher_line(&item);
                let title_height = kit.text_height(&item.name, 600, 20.0).max(17.0);
                let gap = kit.ui.spacing().item_spacing.y;
                let height =
                    title_height + gap + kit.text_height(&publisher, 400, 13.0) + 2.0 + gap + 22.0;
                kit.row_sized(height, |kit| {
                    kit.tile(&item.name, 64.0);
                    kit.column(|kit| {
                        kit.row_sized(title_height, |kit| {
                            kit.text(&item.name, 600, 20.0, p.text);
                            if item.publisher_verified {
                                let response = kit.icon(icons::shield_check, 17.0, p.ok);
                                UiKit::tip(response, "Издатель подтверждён");
                            }
                        });
                        kit.text(&publisher, 400, 13.0, p.text_muted);
                        kit.ui.add_space(2.0);
                        kit.row_sized(22.0, |kit| {
                            if let Some(version) = &item.latest {
                                kit.badge(
                                    &format!("v{}", version.version),
                                    p.accent,
                                    p.accent_soft,
                                );
                            }
                            if !item.license.trim().is_empty() {
                                kit.badge(&item.license, p.text_muted, p.sunken);
                            }
                        });
                    });
                    let mut trailing = Vec::new();
                    if !item.page_url.trim().is_empty() {
                        trailing.push(kit.button_width("Страница"));
                    }
                    if !item.website_url.trim().is_empty() {
                        trailing.push(kit.button_width("Сайт"));
                    }
                    kit.spacer_for(&trailing);
                    if !item.page_url.trim().is_empty()
                        && kit
                            .button("detail-page", "Страница", ButtonKind::Ghost, true)
                            .clicked()
                    {
                        open_page = true;
                    }
                    if !item.website_url.trim().is_empty()
                        && kit
                            .button("detail-site", "Сайт", ButtonKind::Ghost, true)
                            .clicked()
                    {
                        open_site = true;
                    }
                });
                if !item.summary.trim().is_empty() {
                    kit.ui.add_space(4.0);
                    kit.paragraph(&item.summary, 400, 14.0, p.text);
                }
                if let Some(note) = item.note.as_ref().filter(|note| !note.trim().is_empty()) {
                    kit.row(|kit| {
                        kit.icon(icons::info, 15.0, p.info);
                        kit.paragraph(note, 400, 13.0, p.text_muted);
                    });
                }
                if let Some(assigned_at) =
                    item.assigned_at.as_ref().filter(|value| !value.is_empty())
                {
                    kit.paragraph(
                        &format!("Назначено: {}", format_date(assigned_at)),
                        400,
                        12.5,
                        p.text_faint,
                    );
                }

                if let Some(version) = &item.latest {
                    kit.ui.add_space(6.0);
                    kit.divider();
                    kit.text("Версия", 600, 15.0, p.text);
                    fact_row(&mut kit, "Номер", &version.version);
                    if let Some(published) = version
                        .published_at
                        .as_ref()
                        .filter(|value| !value.is_empty())
                    {
                        fact_row(&mut kit, "Опубликована", &format_date(published));
                    }
                    if !version.supported_windows.is_empty() {
                        fact_row(&mut kit, "Windows", &version.supported_windows.join(", "));
                    }
                    if !version.architectures.is_empty() {
                        fact_row(&mut kit, "Архитектуры", &version.architectures.join(", "));
                    }
                    if !version.changelog.trim().is_empty() {
                        kit.ui.add_space(4.0);
                        kit.text("Что нового", 500, 13.0, p.text_muted);
                        kit.paragraph(&version.changelog, 400, 13.0, p.text);
                    }

                    if let Some(file) = &version.file {
                        kit.ui.add_space(6.0);
                        kit.divider();
                        kit.text("Файл", 600, 15.0, p.text);
                        kit.row(|kit| {
                            kit.icon(icons::package, 16.0, p.text_muted);
                            let spacing = kit.ui.spacing().item_spacing.x;
                            let max_width =
                                (kit.ui.available_width() - 36.0 - 2.0 * spacing).max(40.0);
                            let (shown, width) =
                                kit.fit(&file.filename, max_width, 500, 13.0, false);
                            kit.spacer_for(&[width, 36.0]);
                            let response = kit.text(&shown, 500, 13.0, p.text);
                            UiKit::tip(response, &file.filename);
                            if kit
                                .icon_button(
                                    ("detail-copy", file.filename.clone()),
                                    icons::copy,
                                    "Скопировать SHA-256",
                                    true,
                                )
                                .clicked()
                            {
                                copied = true;
                            }
                        });
                        fact_row(&mut kit, "Размер", &format_bytes(file.size));
                        kit.row(|kit| {
                            kit.text("SHA-256", 400, 13.0, p.text_muted);
                            let hash = short_hash(&file.sha256);
                            let width = kit.mono_width(&hash, 12.5);
                            kit.spacer_for(&[width]);
                            let response = kit.mono(&hash, 12.5, p.text);
                            UiKit::tip(response, &file.sha256);
                        });
                        signature_line(&mut kit, file);
                        if !file.antivirus.trim().is_empty() {
                            kit.row(|kit| {
                                kit.status_icon(StatusIcon::Info, 16.0);
                                kit.paragraph(
                                    &format!("Антивирус: {}", file.antivirus),
                                    400,
                                    13.0,
                                    p.text_muted,
                                );
                            });
                        }
                        kit.ui.add_space(6.0);
                        kit.divider();
                        action_area(
                            &mut kit,
                            &item.slug,
                            &version.id,
                            file,
                            state.as_ref(),
                            &mut actions,
                        );
                    } else {
                        kit.ui.add_space(6.0);
                        kit.divider();
                        kit.row(|kit| {
                            kit.status_icon(StatusIcon::Info, 16.0);
                            kit.text(
                                "У этой версии нет файла для Windows",
                                400,
                                13.0,
                                p.text_muted,
                            );
                        });
                    }
                } else {
                    kit.ui.add_space(6.0);
                    kit.divider();
                    kit.row(|kit| {
                        kit.status_icon(StatusIcon::Info, 16.0);
                        kit.text("Нет опубликованной версии", 400, 13.0, p.text_muted);
                    });
                }
            });
        }

        if back {
            self.go(Screen::Main);
        }
        if open_site {
            if let Err(message) = installer::open_url(&item.website_url) {
                self.toast(ToastKind::Error, "Не удалось открыть ссылку", &message);
            }
        }
        if open_page {
            if let Err(message) = installer::open_url(&item.page_url) {
                self.toast(ToastKind::Error, "Не удалось открыть ссылку", &message);
            }
        }
        if copied {
            if let Some(file) = item
                .latest
                .as_ref()
                .and_then(|version| version.file.as_ref())
            {
                ui.ctx().copy_text(file.sha256.clone());
                self.toast(
                    ToastKind::Info,
                    "Скопировано",
                    "SHA-256 файла в буфере обмена",
                );
            }
        }
        for action in actions {
            self.apply(action);
        }
    }

    // --- Настройки ---

    pub(crate) fn draw_settings(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let animations = self.config.animations;
        let mut back = false;
        let mut theme: Option<ThemeChoice> = None;
        let mut animations_changed = false;
        let mut heartbeat_changed = false;
        let mut open_downloads = false;
        let mut open_server = false;
        let mut copy_uid = false;
        let mut logout: Option<bool> = None;
        let mut revoke: Option<bool> = None;
        let mut reset: Option<bool> = None;

        let mut animations_value = self.config.animations;
        let mut heartbeat_value = self.config.heartbeat_enabled;
        let theme_value = self.config.theme;
        let server = self.config.server_url.clone();
        let download_dir = self.config.download_dir.clone();
        let device_name = self.config.device_name.clone();
        let device_uid = self.config.device_uid.clone();
        let interval = self.config.heartbeat_interval_seconds;
        let has_token = self.token.is_some();
        let confirm_logout = self.confirm_logout;
        let confirm_revoke = self.confirm_revoke;
        let confirm_reset = self.confirm_reset;

        {
            let mut kit = UiKit::new(ui, p, alpha, animations);
            kit.row(|kit| {
                if kit
                    .icon_button("settings-back", icons::arrow_left, "Назад к списку", true)
                    .clicked()
                {
                    back = true;
                }
                kit.text("Настройки", 600, 20.0, p.text);
            });
            kit.ui.add_space(6.0);

            // Оформление
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("Оформление", 600, 15.0, p.text);
                kit.row(|kit| {
                    kit.text("Тема", 400, 13.0, p.text_muted);
                    let widths: Vec<f32> = ["Системная", "Светлая", "Тёмная"]
                        .iter()
                        .map(|label| choice_width(kit, label))
                        .collect();
                    kit.spacer_for(&widths);
                    for (label, value) in [
                        ("Системная", ThemeChoice::System),
                        ("Светлая", ThemeChoice::Light),
                        ("Тёмная", ThemeChoice::Dark),
                    ] {
                        if choice_button(kit, ("theme", label), label, theme_value == value) {
                            theme = Some(value);
                        }
                    }
                });
                let hint = "Плавные переходы, появление карточек и индикаторы.";
                let height = setting_height(&kit, "Анимации", hint);
                kit.row_sized(height, |kit| {
                    kit.column(|kit| {
                        kit.text("Анимации", 400, 13.0, p.text);
                        kit.paragraph(hint, 400, 12.5, p.text_faint);
                    });
                    kit.spacer_for(&[44.0]);
                    if kit.toggle("settings-animations", &mut animations_value) {
                        animations_changed = true;
                    }
                });
            });
            kit.ui.add_space(10.0);

            // Соединение
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("Соединение", 600, 15.0, p.text);
                let hint = format!(
                    "Сообщать серверу, что клиент запущен (каждые {interval} секунд). Сервер не присылает команд."
                );
                let height = setting_height(&kit, "Отметки активности", &hint);
                kit.row_sized(height, |kit| {
                    kit.column(|kit| {
                        kit.text("Отметки активности", 400, 13.0, p.text);
                        kit.paragraph(&hint, 400, 12.5, p.text_faint);
                    });
                    kit.spacer_for(&[44.0]);
                    if kit.toggle("settings-heartbeat", &mut heartbeat_value) {
                        heartbeat_changed = true;
                    }
                });
                kit.divider();
                kit.row(|kit| {
                    kit.text("Сервер", 400, 13.0, p.text_muted);
                    let button = kit.button_width("Открыть");
                    let max_width = (kit.ui.available_width()
                        - button
                        - 3.0 * kit.ui.spacing().item_spacing.x)
                        .max(40.0);
                    let (shown, width) = kit.fit(&server, max_width, 400, 12.5, true);
                    kit.spacer_for(&[width, button]);
                    let response = kit.mono(&shown, 12.5, p.text);
                    UiKit::tip(response, &server);
                    if kit.button("settings-server", "Открыть", ButtonKind::Ghost, true).clicked() {
                        open_server = true;
                    }
                });
                kit.row(|kit| {
                    kit.text("Загрузки", 400, 13.0, p.text_muted);
                    let button = kit.button_width("Открыть");
                    let max_width = (kit.ui.available_width()
                        - button
                        - 3.0 * kit.ui.spacing().item_spacing.x)
                        .max(40.0);
                    let (shown, width) = kit.fit(&download_dir, max_width, 400, 12.5, true);
                    kit.spacer_for(&[width, button]);
                    let response = kit.mono(&shown, 12.5, p.text);
                    UiKit::tip(response, &download_dir);
                    if kit.button("settings-downloads", "Открыть", ButtonKind::Ghost, true).clicked() {
                        open_downloads = true;
                    }
                });
            });
            kit.ui.add_space(10.0);

            // Устройство
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("Устройство", 600, 15.0, p.text);
                fact(&mut kit, "Имя", &device_name);
                kit.row(|kit| {
                    kit.text("Идентификатор", 400, 13.0, p.text_muted);
                    let hash = short_hash(&device_uid);
                    let width = kit.mono_width(&hash, 12.5);
                    kit.spacer_for(&[width, 36.0]);
                    let response = kit.mono(&hash, 12.5, p.text);
                    UiKit::tip(response, "Случайный идентификатор: не содержит серийных номеров");
                    if kit.icon_button("settings-copy-uid", icons::copy, "Скопировать", true).clicked() {
                        copy_uid = true;
                    }
                });
                kit.paragraph(
                    "Идентификатор создан случайно при первом запуске и не содержит сведений об оборудовании.",
                    400,
                    12.5,
                    p.text_faint,
                );
                if has_token {
                    kit.ui.add_space(4.0);
                    kit.divider();
                    if confirm_logout {
                        logout = confirm_row(
                            &mut kit,
                            "logout",
                            "Удалить токен с этого компьютера? Регистрация на сервере сохранится.",
                            "Выйти",
                            "Отмена",
                        );
                    } else if confirm_revoke {
                        revoke = confirm_row(
                            &mut kit,
                            "revoke",
                            "Отозвать регистрацию устройства на сервере? Для повторного подключения понадобится новый код.",
                            "Отозвать",
                            "Отмена",
                        );
                    } else {
                        kit.row(|kit| {
                            let (logout_width, revoke_width) = (
                                kit.button_width("Выйти"),
                                kit.button_width("Отозвать регистрацию"),
                            );
                            kit.spacer_for(&[logout_width, revoke_width]);
                            if kit.button("settings-logout", "Выйти", ButtonKind::Ghost, true).clicked() {
                                logout = Some(false);
                            }
                            if kit
                                .button("settings-revoke", "Отозвать регистрацию", ButtonKind::Danger, true)
                                .clicked()
                            {
                                revoke = Some(false);
                            }
                        });
                    }
                }
            });
            kit.ui.add_space(10.0);

            // О программе
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("О программе", 600, 15.0, p.text);
                kit.paragraph(
                    &format!("ARC Client {} — клиент для Windows: назначенные приложения, загрузка, проверка и статус установки.", crate::VERSION),
                    400,
                    13.0,
                    p.text_muted,
                );
                kit.row(|kit| {
                    kit.text("Версия", 400, 13.0, p.text_muted);
                    let width = kit.text_width(crate::VERSION, 500, 13.0);
                    kit.spacer_for(&[width]);
                    kit.text(crate::VERSION, 500, 13.0, p.text);
                });
                if confirm_reset {
                    reset = confirm_row(
                        &mut kit,
                        "reset",
                        "Сбросить оформление и параметры соединения? Адрес сервера и регистрация сохранятся.",
                        "Сбросить",
                        "Отмена",
                    );
                } else {
                    kit.row(|kit| {
                        kit.spacer_for(&[kit.button_width("Сбросить настройки")]);
                        if kit
                            .button("settings-reset", "Сбросить настройки", ButtonKind::Ghost, true)
                            .clicked()
                        {
                            reset = Some(false);
                        }
                    });
                }
            });
        }

        if back {
            self.go(Screen::Main);
        }
        if let Some(choice) = theme {
            if choice != self.config.theme {
                self.config.theme = choice;
                self.applied_dark = None;
                self.save_config();
            }
        }
        if animations_changed {
            self.config.animations = animations_value;
            self.save_config();
        }
        if heartbeat_changed {
            self.config.heartbeat_enabled = heartbeat_value;
            self.save_config();
            if let Some(token) = self.token.clone() {
                self.service.set_heartbeat(
                    &self.config.server_url,
                    &token,
                    self.config.heartbeat_interval_seconds,
                    heartbeat_value,
                );
            }
        }
        if open_server {
            if let Err(message) = installer::open_url(&server) {
                self.toast(ToastKind::Error, "Не удалось открыть ссылку", &message);
            }
        }
        if open_downloads {
            if let Err(message) = installer::reveal(std::path::Path::new(&download_dir)) {
                self.toast(ToastKind::Error, "Не удалось открыть папку", &message);
            }
        }
        if copy_uid {
            ui.ctx().copy_text(device_uid);
            self.toast(
                ToastKind::Info,
                "Скопировано",
                "Идентификатор устройства в буфере обмена",
            );
        }
        match logout {
            Some(true) => {
                self.confirm_logout = false;
                self.sign_out();
            }
            Some(false) => self.confirm_logout = true,
            None => {}
        }
        match revoke {
            Some(true) => self.revoke_device(),
            Some(false) => self.confirm_revoke = true,
            None => {}
        }
        match reset {
            Some(true) => self.reset_settings(),
            Some(false) => self.confirm_reset = true,
            None => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn item() -> CatalogItem {
        serde_json::from_str(
            r#"{
                "slug": "demo",
                "name": "Демо",
                "summary": "Пример",
                "category": "Утилиты",
                "publisher": "ARC",
                "publisher_verified": true,
                "latest": {
                    "id": "v1",
                    "version": "1.2.3",
                    "published_at": "2026-12-04T09:00:00+00:00",
                    "changelog": "",
                    "supported_windows": ["10", "11"],
                    "architectures": ["x64"],
                    "file": {
                        "filename": "demo-setup.exe",
                        "size": 1048576,
                        "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                        "content_type": "application/octet-stream",
                        "download_url": "/d/0123/demo-setup.exe",
                        "signature": {"present": true, "verified": true, "signer": "ARC", "notes": []},
                        "antivirus": "clean"
                    }
                }
            }"#,
        )
        .unwrap()
    }

    #[test]
    fn publisher_line_combines_fields() {
        let mut value = item();
        assert_eq!(publisher_line(&value), "ARC · Утилиты");
        value.category.clear();
        assert_eq!(publisher_line(&value), "ARC");
        value.category = "Утилиты".to_owned();
        value.publisher.clear();
        assert_eq!(publisher_line(&value), "Утилиты");
        value.category.clear();
        assert_eq!(publisher_line(&value), "Издатель не указан");
    }

    #[test]
    fn hash_is_shortened_safely() {
        let hash = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        let short = short_hash(hash);
        assert_eq!(short, "0123456789abcdef…0123456789abcdef");
        assert_eq!(short_hash("abc"), "abc");
        // Не ASCII: срез по символам не должен паниковать.
        let cyrillic = "я".repeat(60);
        assert_eq!(short_hash(&cyrillic).chars().count(), 33);
    }

    #[test]
    fn cards_and_screens_render_without_a_window() {
        let ctx = egui::Context::default();
        crate::ui::theme::install_fonts(&ctx);
        let mut actions = Vec::new();
        let _ = ctx.run(egui::RawInput::default(), |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| {
                let p = crate::ui::theme::palette(false);
                let mut kit = UiKit::new(ui, p, 1.0, true);
                let value = item();
                item_card(&mut kit, &value, None, 0, 0.0, &mut actions);
                item_card(
                    &mut kit,
                    &value,
                    Some(&ItemState::Downloading {
                        downloaded: 10,
                        total: 100,
                        speed: 1024.0,
                    }),
                    1,
                    0.0,
                    &mut actions,
                );
                item_card(
                    &mut kit,
                    &value,
                    Some(&ItemState::Ready {
                        path: PathBuf::from("/tmp/demo.exe"),
                    }),
                    2,
                    0.0,
                    &mut actions,
                );
                item_card(
                    &mut kit,
                    &value,
                    Some(&ItemState::Failed {
                        message: "сбой".to_owned(),
                    }),
                    3,
                    0.0,
                    &mut actions,
                );
                item_card(
                    &mut kit,
                    &value,
                    Some(&ItemState::Cancelled),
                    4,
                    0.0,
                    &mut actions,
                );
                item_card(
                    &mut kit,
                    &value,
                    Some(&ItemState::Installing {
                        path: PathBuf::from("/tmp/demo.exe"),
                    }),
                    5,
                    0.0,
                    &mut actions,
                );
                item_card(
                    &mut kit,
                    &value,
                    Some(&ItemState::AwaitingConfirmation {
                        path: PathBuf::from("/tmp/demo.exe"),
                    }),
                    6,
                    0.0,
                    &mut actions,
                );
                item_card(
                    &mut kit,
                    &value,
                    Some(&ItemState::Installed {
                        path: PathBuf::from("/tmp/demo.exe"),
                    }),
                    7,
                    0.0,
                    &mut actions,
                );
                let _ = tab_button(&mut kit, "tab", "Назначенные", 3, true);
                let _ = choice_button(&mut kit, "choice", "Светлая", false);
                fact(&mut kit, "Имя", "Значение");
                signature_line(
                    &mut kit,
                    value.latest.as_ref().unwrap().file.as_ref().unwrap(),
                );
            });
        });
        assert!(actions.is_empty());
    }
}
