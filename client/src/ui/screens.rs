//! Экраны клиента: соглашение, подключение, привязка к аккаунту, каталог, файлы,
//! приложение и настройки.

use std::collections::HashMap;
use std::path::PathBuf;

use eframe::egui::{self, Color32, Key, Rect, Rounding, Sense, Stroke, Vec2};

use crate::app::{
    confirm_row, error_line, ArcApp, FileState, ItemState, Screen, Tab, ToastKind, UpdateState,
};
use crate::config::{self, ThemeChoice};
use crate::installer;
use crate::model::{format_bytes, format_date, format_speed, CatalogItem, FileInfo, SharedFile};
use crate::ui::anim::{lerp_color, smooth};
use crate::ui::icons;
use crate::ui::theme::{font, Palette};
use crate::ui::widgets::{ButtonKind, StatusIcon, UiKit};

/// Длительность появления одной карточки и шаг задержки между ними.
const ENTER_SECONDS: f64 = 0.34;
const STAGGER: f64 = 0.045;
const MAX_STAGGER: f64 = 0.4;

#[derive(Debug)]
enum CardAction {
    Open(String),
    Download { version_id: String, file: FileInfo },
    SaveAs { file: FileInfo },
    Cancel(String),
    Install { version_id: String, path: PathBuf },
    Run { path: PathBuf },
    Shortcut { path: PathBuf, name: String },
    Confirm { version_id: String, path: PathBuf },
    Reveal(PathBuf),
}

/// Действия на вкладке «Файлы».
#[derive(Debug)]
enum FileAction {
    Download(SharedFile),
    Cancel(String),
    Delete(String),
    Open(PathBuf),
    Reveal(PathBuf),
    Shortcut { path: PathBuf, name: String },
    Copy(String),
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

/// Лежит ли на диске более старая версия этого приложения.
fn older_version_on_disk(item: &CatalogItem, states: &HashMap<String, ItemState>) -> bool {
    let Some(latest) = item.latest.as_ref() else {
        return false;
    };
    item.versions
        .iter()
        .filter(|version| version.id != latest.id)
        .any(|version| {
            matches!(
                states.get(&version.id),
                Some(ItemState::Ready { path })
                    | Some(ItemState::Installed { path })
                    | Some(ItemState::AwaitingConfirmation { path })
                    if path.exists()
            )
        })
}

/// Область действий: зависит от состояния загрузки и установки.
#[allow(clippy::too_many_arguments)]
fn action_area(
    kit: &mut UiKit<'_>,
    slug: &str,
    name: &str,
    version_id: &str,
    file: &FileInfo,
    state: Option<&ItemState>,
    older_on_disk: bool,
    actions: &mut Vec<CardAction>,
) {
    let p = kit.p;
    let key = |part: &str| (slug.to_owned(), version_id.to_owned(), part.to_owned());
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
            });
            kit.row(|kit| {
                let (folder, shortcut, save_as, primary) = (
                    kit.button_width("Папка"),
                    kit.button_width("Ярлык"),
                    kit.button_width("Сохранить как…"),
                    kit.button_width(if installable {
                        "Установить"
                    } else {
                        "Открыть"
                    }),
                );
                kit.spacer_for(&[folder, shortcut, save_as, primary]);
                if kit
                    .button(key("reveal"), "Папка", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Reveal(path.clone()));
                }
                if kit
                    .button(key("shortcut"), "Ярлык", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Shortcut {
                        path: path.clone(),
                        name: name.to_owned(),
                    });
                }
                if kit
                    .button(key("save-as"), "Сохранить как…", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::SaveAs { file: file.clone() });
                }
                if installable {
                    if kit
                        .button(key("install"), "Установить", ButtonKind::Primary, true)
                        .clicked()
                    {
                        actions.push(CardAction::Install {
                            version_id: version_id.to_owned(),
                            path: path.clone(),
                        });
                    }
                } else if kit
                    .button(key("run"), "Открыть", ButtonKind::Primary, true)
                    .clicked()
                {
                    actions.push(CardAction::Run { path: path.clone() });
                }
            });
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
                kit.text("Программа запущена", 400, 13.0, p.text_muted);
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
                "Нажмите «Подтвердить», когда окно программы закроется.",
                400,
                12.5,
                p.text_faint,
            );
        }
        Some(ItemState::Installed { path }) => {
            kit.row(|kit| {
                kit.status_icon(StatusIcon::Ok, 16.0);
                kit.text("Установлено", 500, 13.0, p.ok);
                let (folder, shortcut) =
                    (kit.button_width("Показать файл"), kit.button_width("Ярлык"));
                kit.spacer_for(&[folder, shortcut]);
                if kit
                    .button(key("reveal"), "Показать файл", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Reveal(path.clone()));
                }
                if kit
                    .button(key("shortcut"), "Ярлык", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Shortcut {
                        path: path.clone(),
                        name: name.to_owned(),
                    });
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
                let label = if older_on_disk {
                    "Обновить"
                } else {
                    "Скачать"
                };
                let (details, save_as, download) = (
                    kit.button_width("Подробнее"),
                    kit.button_width("Сохранить как…"),
                    kit.button_width(label),
                );
                kit.spacer_for(&[details, save_as, download]);
                if kit
                    .button(key("details"), "Подробнее", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::Open(slug.to_owned()));
                }
                if kit
                    .button(key("save-as"), "Сохранить как…", ButtonKind::Ghost, true)
                    .clicked()
                {
                    actions.push(CardAction::SaveAs { file: file.clone() });
                }
                if kit
                    .button(key("download"), label, ButtonKind::Primary, true)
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
    older_on_disk: bool,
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
                Some(file) => action_area(
                    &mut kit,
                    &item.slug,
                    &item.name,
                    &version.id,
                    file,
                    state,
                    older_on_disk,
                    actions,
                ),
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

/// Строка сведений о файле: размер, дата, число скачиваний.
fn file_meta_line(file: &SharedFile) -> String {
    let mut meta = format!(
        "{} · {}",
        format_bytes(file.size),
        format_date(&file.created_at)
    );
    if file.downloads > 0 {
        meta.push_str(&format!(" · скачано: {}", file.downloads));
    }
    meta
}

/// Карточка файла на вкладке «Файлы».
fn file_card(
    kit: &mut UiKit<'_>,
    file: &SharedFile,
    state: Option<&FileState>,
    actions: &mut Vec<FileAction>,
) {
    let p = kit.p;
    let animations = kit.animations;
    let alpha = kit.alpha;
    kit.card().show(kit.ui, |ui| {
        let mut kit = UiKit::new(ui, p, alpha, animations);
        let meta = file_meta_line(file);
        let title_height = kit.text_height(file.display_name(), 600, 14.0).max(14.0);
        let gap = kit.ui.spacing().item_spacing.y;
        let height = title_height + gap + kit.text_height(&meta, 400, 12.5);
        kit.row_sized(height, |kit| {
            kit.icon(icons::folder, 22.0, p.text_muted);
            kit.column(|kit| {
                kit.text(file.display_name(), 600, 14.0, p.text);
                kit.text(&meta, 400, 12.5, p.text_muted);
            });
            if file.mine {
                let width = kit.badge_width("мой");
                kit.spacer_for(&[width]);
                kit.badge("мой", p.accent, p.accent_soft);
            }
            if !file.public {
                let width = kit.badge_width("закрытый");
                kit.spacer_for(&[width]);
                kit.badge("закрытый", p.text_muted, p.sunken);
            }
        });
        kit.ui.add_space(2.0);
        kit.divider();
        match state {
            Some(FileState::Downloading {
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
                    let (speed_width, cancel_width) = (
                        kit.text_width("000,0 МБ/с", 400, 12.5),
                        kit.button_width("Отменить"),
                    );
                    kit.spacer_for(&[speed_width, cancel_width]);
                    kit.text(&format_speed(*speed), 400, 12.5, p.text_muted);
                    if kit
                        .button(
                            (file.id.clone(), "cancel"),
                            "Отменить",
                            ButtonKind::Ghost,
                            true,
                        )
                        .clicked()
                    {
                        actions.push(FileAction::Cancel(file.id.clone()));
                    }
                });
            }
            Some(FileState::Ready { path }) => {
                kit.row(|kit| {
                    kit.status_icon(StatusIcon::Ok, 16.0);
                    kit.text("Скачан и проверен", 400, 13.0, p.text_muted);
                    let (folder, open, shortcut) = (
                        kit.button_width("Папка"),
                        kit.button_width("Открыть"),
                        kit.button_width("Ярлык"),
                    );
                    kit.spacer_for(&[folder, open, shortcut]);
                    if kit
                        .button(
                            (file.id.clone(), "reveal"),
                            "Папка",
                            ButtonKind::Ghost,
                            true,
                        )
                        .clicked()
                    {
                        actions.push(FileAction::Reveal(path.clone()));
                    }
                    if kit
                        .button(
                            (file.id.clone(), "open"),
                            "Открыть",
                            ButtonKind::Primary,
                            true,
                        )
                        .clicked()
                    {
                        actions.push(FileAction::Open(path.clone()));
                    }
                    if kit
                        .button(
                            (file.id.clone(), "shortcut"),
                            "Ярлык",
                            ButtonKind::Ghost,
                            true,
                        )
                        .clicked()
                    {
                        actions.push(FileAction::Shortcut {
                            path: path.clone(),
                            name: file.display_name().to_owned(),
                        });
                    }
                });
            }
            Some(FileState::Failed { message }) => {
                kit.row(|kit| {
                    kit.status_icon(StatusIcon::Danger, 16.0);
                    kit.paragraph(message, 400, 13.0, p.danger);
                    kit.spacer_for(&[kit.button_width("Повторить")]);
                    if kit
                        .button(
                            (file.id.clone(), "retry"),
                            "Повторить",
                            ButtonKind::Ghost,
                            true,
                        )
                        .clicked()
                    {
                        actions.push(FileAction::Download(file.clone()));
                    }
                });
            }
            Some(FileState::Cancelled) => {
                kit.row(|kit| {
                    kit.status_icon(StatusIcon::Clock, 16.0);
                    kit.text("Загрузка остановлена", 400, 13.0, p.text_muted);
                    kit.spacer_for(&[kit.button_width("Продолжить")]);
                    if kit
                        .button(
                            (file.id.clone(), "resume"),
                            "Продолжить",
                            ButtonKind::Primary,
                            true,
                        )
                        .clicked()
                    {
                        actions.push(FileAction::Download(file.clone()));
                    }
                });
            }
            _ => {
                kit.row(|kit| {
                    let mut trailing =
                        vec![kit.button_width("Ссылка"), kit.button_width("Скачать")];
                    if file.mine {
                        trailing.insert(1, kit.button_width("Удалить"));
                    }
                    kit.spacer_for(&trailing);
                    if kit
                        .button((file.id.clone(), "link"), "Ссылка", ButtonKind::Ghost, true)
                        .clicked()
                    {
                        actions.push(FileAction::Copy(file.download_url.clone()));
                    }
                    if file.mine
                        && kit
                            .button(
                                (file.id.clone(), "delete"),
                                "Удалить",
                                ButtonKind::Danger,
                                true,
                            )
                            .clicked()
                    {
                        actions.push(FileAction::Delete(file.id.clone()));
                    }
                    if kit
                        .button(
                            (file.id.clone(), "download"),
                            "Скачать",
                            ButtonKind::Primary,
                            true,
                        )
                        .clicked()
                    {
                        actions.push(FileAction::Download(file.clone()));
                    }
                });
            }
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
            CardAction::SaveAs { file } => self.save_as(file),
            CardAction::Cancel(version_id) => self.cancel_download(&version_id),
            CardAction::Install { version_id, path } => self.start_install(version_id, path),
            CardAction::Run { path } => self.open_path(&path),
            CardAction::Shortcut { path, name } => {
                let description = format!("{name} — скачано через ARC");
                self.make_shortcut(&path, &name, &description);
            }
            CardAction::Confirm { version_id, path } => self.confirm_install(version_id, path),
            CardAction::Reveal(path) => {
                if let Err(message) = installer::reveal(&path) {
                    self.toast(ToastKind::Error, "Не удалось открыть папку", &message);
                }
            }
        }
    }

    fn apply_file(&mut self, action: FileAction, ctx: &egui::Context) {
        match action {
            FileAction::Download(file) => self.download_file(&file),
            FileAction::Cancel(key) => self.cancel_file(&key),
            FileAction::Delete(id) => self.delete_file(id),
            FileAction::Open(path) => self.open_path(&path),
            FileAction::Reveal(path) => {
                if let Err(message) = installer::reveal(&path) {
                    self.toast(ToastKind::Error, "Не удалось открыть папку", &message);
                }
            }
            FileAction::Shortcut { path, name } => {
                self.make_shortcut(&path, &name, "Скачано через ARC");
            }
            FileAction::Copy(text) => {
                ctx.copy_text(text);
                self.toast(ToastKind::Info, "Ссылка скопирована", "");
            }
        }
    }

    fn selected_item(&self) -> Option<&CatalogItem> {
        let slug = self.selected.as_deref()?;
        self.catalog
            .iter()
            .chain(self.assignments.iter())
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

    // --- Соглашение ---
    pub(crate) fn draw_eula(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let animations = self.config.animations;
        let mut accept = false;
        let mut decline = false;
        let top = self.centered_top(ui, Screen::Eula, 18.0);
        centered(ui, 700.0, top, |ui| {
            let kit = UiKit::new(ui, p, alpha, animations);
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text(crate::eula::EULA_TITLE, 600, 20.0, p.text);
                kit.paragraph(
                    &format!(
                        "Версия {}. Прочитайте условия и нажмите «Принимаю» — согласие сохранится в реестре Windows, и больше окно не появится.",
                        crate::eula::EULA_VERSION
                    ),
                    400,
                    13.0,
                    p.text_muted,
                );
                kit.ui.add_space(8.0);
                egui::ScrollArea::vertical()
                    .max_height(380.0)
                    .auto_shrink([false, false])
                    .show(kit.ui, |ui| {
                        let mut kit = UiKit::new(ui, p, alpha, animations);
                        for line in crate::eula::EULA_TEXT.lines() {
                            kit.paragraph(line, 400, 13.5, p.text);
                            kit.ui.add_space(6.0);
                        }
                    });
                kit.ui.add_space(10.0);
                kit.row(|kit| {
                    let (decline_width, accept_width) = (
                        kit.button_width("Не принимаю"),
                        kit.button_width("Принимаю"),
                    );
                    kit.spacer_for(&[decline_width, accept_width]);
                    if kit
                        .button("eula-decline", "Не принимаю", ButtonKind::Ghost, true)
                        .clicked()
                    {
                        decline = true;
                    }
                    if kit
                        .button("eula-accept", "Принимаю", ButtonKind::Primary, true)
                        .clicked()
                    {
                        accept = true;
                    }
                });
                kit.ui.min_rect()
            });
            kit.ui.min_rect()
        });
        if accept {
            self.accept_eula();
        }
        if decline {
            self.decline_eula();
        }
    }

    // --- Файлы ---
    pub(crate) fn draw_files(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let animations = self.config.animations;
        let mut actions: Vec<FileAction> = Vec::new();
        let mut pick = false;
        let mut refresh = false;
        let connected = self.token.is_some();
        let loading = self.loading.files;
        {
            let mut kit = UiKit::new(ui, p, alpha, animations);
            kit.row(|kit| {
                if kit
                    .button(
                        "files-upload",
                        "Отправить файл",
                        ButtonKind::Primary,
                        connected,
                    )
                    .clicked()
                {
                    pick = true;
                }
                if kit
                    .button("files-refresh", "Обновить", ButtonKind::Ghost, !loading)
                    .clicked()
                {
                    refresh = true;
                }
            });
            kit.paragraph(
                "Отправьте любой файл любого типа — он сразу получит прямую ссылку. Файлы других участников скачиваются без регистрации.",
                400,
                13.0,
                p.text_muted,
            );
            kit.ui.add_space(6.0);
            let mut uploads: Vec<(&String, &FileState)> = self
                .file_states
                .iter()
                .filter(|(_, state)| matches!(state, FileState::Uploading { .. }))
                .collect();
            uploads.sort_by(|left, right| left.0.cmp(right.0));
            for (key, state) in &uploads {
                if let FileState::Uploading {
                    name,
                    uploaded,
                    total,
                    speed,
                } = state
                {
                    kit.card().show(kit.ui, |ui| {
                        let mut kit = UiKit::new(ui, p, alpha, animations);
                        kit.text(&format!("Отправка: {name}"), 600, 14.0, p.text);
                        let fraction = if *total > 0 {
                            *uploaded as f32 / *total as f32
                        } else {
                            0.0
                        };
                        let width = kit.ui.available_width();
                        kit.progress_bar(fraction, width, p.accent);
                        kit.row(|kit| {
                            let label = if *total > 0 {
                                format!("{} из {}", format_bytes(*uploaded), format_bytes(*total))
                            } else {
                                format_bytes(*uploaded)
                            };
                            kit.text(&label, 400, 12.5, p.text_muted);
                            let (speed_width, cancel_width) = (
                                kit.text_width("000,0 МБ/с", 400, 12.5),
                                kit.button_width("Отменить"),
                            );
                            kit.spacer_for(&[speed_width, cancel_width]);
                            kit.text(&format_speed(*speed), 400, 12.5, p.text_muted);
                            if kit
                                .button(
                                    ((*key).clone(), "cancel"),
                                    "Отменить",
                                    ButtonKind::Ghost,
                                    true,
                                )
                                .clicked()
                            {
                                actions.push(FileAction::Cancel((*key).clone()));
                            }
                        });
                    });
                    kit.ui.add_space(10.0);
                }
            }
            if self.files.is_empty() && uploads.is_empty() {
                kit.card().show(kit.ui, |ui| {
                    let mut kit = UiKit::new(ui, p, alpha, animations);
                    kit.column(|kit| {
                        kit.icon(icons::folder, 34.0, p.text_faint);
                        kit.ui.add_space(4.0);
                        kit.text("Файлов пока нет", 600, 16.0, p.text);
                        kit.paragraph(
                            "Нажмите «Отправить файл», чтобы поделиться любым файлом.",
                            400,
                            13.0,
                            p.text_muted,
                        );
                    });
                });
            } else {
                for file in &self.files {
                    let state = self.file_states.get(&file.id);
                    file_card(&mut kit, file, state, &mut actions);
                    kit.ui.add_space(10.0);
                }
            }
        }
        if pick {
            self.pick_upload();
        }
        if refresh {
            self.refresh();
        }
        let ctx = ui.ctx().clone();
        for action in actions {
            self.apply_file(action, &ctx);
        }
    }

    // --- Каталог и вкладки ---
    pub(crate) fn draw_main(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let animations = self.config.animations;
        let now = self.now;
        let show_assigned = !self.guest || !self.assignments.is_empty();
        let tab = if self.tab == Tab::Assigned && !show_assigned {
            Tab::Catalog
        } else {
            self.tab
        };
        let assigned_count = self.assignments.len();
        let catalog_count = self.catalog.len();
        let files_count = self.files.len();
        let mut query = std::mem::take(&mut self.query);
        let mut new_tab: Option<Tab> = None;
        let mut update_clicked = false;
        let update_version = self.update.as_ref().map(|info| info.version.clone());
        let update_state = self.update_state;
        let update_progress = self.update_progress;
        {
            let mut kit = UiKit::new(ui, p, alpha, animations);
            if let Some(version) = update_version {
                kit.card().show(kit.ui, |ui| {
                    let mut kit = UiKit::new(ui, p, alpha, animations);
                    kit.row(|kit| {
                        kit.icon(icons::info, 18.0, p.info);
                        kit.column(|kit| {
                            kit.text(
                                &format!("Доступно обновление клиента {version}"),
                                600,
                                14.0,
                                p.text,
                            );
                            let hint = match update_state {
                                crate::app::UpdateState::Idle => {
                                    "Файл будет скачан, проверен по SHA-256 и установлен одной кнопкой."
                                        .to_owned()
                                }
                                crate::app::UpdateState::Downloading => format!(
                                    "Скачивание: {} из {}",
                                    format_bytes(update_progress.0),
                                    format_bytes(update_progress.1)
                                ),
                                crate::app::UpdateState::Installing => {
                                    "Устанавливается…".to_owned()
                                }
                            };
                            kit.paragraph(&hint, 400, 12.5, p.text_muted);
                        });
                        if update_state == crate::app::UpdateState::Idle {
                            let width = kit.button_width("Обновить");
                            kit.spacer_for(&[width]);
                            if kit
                                .button("update-apply", "Обновить", ButtonKind::Primary, true)
                                .clicked()
                            {
                                update_clicked = true;
                            }
                        } else {
                            kit.spacer_for(&[18.0]);
                            kit.spinner(18.0, p.accent);
                        }
                    });
                });
                kit.ui.add_space(10.0);
            }
            kit.row(|kit| {
                if tab_button(
                    kit,
                    "tab-catalog",
                    "Каталог",
                    catalog_count,
                    tab == Tab::Catalog,
                ) {
                    new_tab = Some(Tab::Catalog);
                }
                if tab_button(kit, "tab-files", "Файлы", files_count, tab == Tab::Files) {
                    new_tab = Some(Tab::Files);
                }
                if show_assigned
                    && tab_button(
                        kit,
                        "tab-assigned",
                        "Назначенные",
                        assigned_count,
                        tab == Tab::Assigned,
                    )
                {
                    new_tab = Some(Tab::Assigned);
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
        }
        self.query = query;
        if let Some(chosen) = new_tab {
            if chosen != self.tab {
                self.tab = chosen;
                self.list_shown_at = now;
                self.remember_screen();
            }
        }
        if update_clicked {
            self.start_update();
        }
        if tab == Tab::Files {
            self.draw_files(ui, p, alpha);
        } else {
            self.draw_catalog_list(ui, p, alpha, tab);
        }
    }

    fn draw_catalog_list(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32, tab: Tab) {
        let animations = self.config.animations;
        let now = self.now;
        let shown_at = self.list_shown_at;
        let loading = self.loading.catalog || self.loading.assignments;
        let catalog_error = self.catalog_error.clone();
        let cache_note = self.catalog_from_cache && !self.catalog.is_empty();
        let mut actions: Vec<CardAction> = Vec::new();
        let mut retry = false;
        {
            let mut kit = UiKit::new(ui, p, alpha, animations);
            if !catalog_error.is_empty() && tab == Tab::Catalog {
                kit.card().show(kit.ui, |ui| {
                    let mut kit = UiKit::new(ui, p, alpha, animations);
                    kit.row(|kit| {
                        kit.icon(icons::warning, 18.0, p.danger);
                        kit.column(|kit| {
                            kit.text("Не удалось обновить каталог", 600, 14.0, p.text);
                            kit.paragraph(&catalog_error, 400, 12.5, p.text_muted);
                            if cache_note {
                                kit.paragraph(
                                    "Показан последний сохранённый список.",
                                    400,
                                    12.5,
                                    p.text_faint,
                                );
                            }
                        });
                        let width = kit.button_width("Повторить");
                        kit.spacer_for(&[width]);
                        if kit
                            .button("catalog-retry", "Повторить", ButtonKind::Primary, true)
                            .clicked()
                        {
                            retry = true;
                        }
                    });
                });
                kit.ui.add_space(10.0);
            }
            let items: &[CatalogItem] = match tab {
                Tab::Assigned => &self.assignments,
                _ => &self.catalog,
            };
            let needle = self.query.trim().to_lowercase();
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
                    let older = older_version_on_disk(item, &self.states);
                    item_card(&mut kit, item, state, index, shown_at, older, &mut actions);
                    kit.ui.add_space(10.0);
                }
            }
            if animations && now - shown_at < MAX_STAGGER + ENTER_SECONDS + 0.1 {
                kit.ui.ctx().request_repaint();
            }
        }
        if retry {
            self.refresh();
            if self.token.is_none() && !self.loading.register {
                self.register_guest();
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
        let mut back = false;
        let mut actions: Vec<CardAction> = Vec::new();
        let mut copy_hash: Option<String> = None;
        {
            let mut kit = UiKit::new(ui, p, alpha, animations);
            kit.row(|kit| {
                if kit
                    .icon_button("detail-back", icons::arrow_left, "Назад к списку", true)
                    .clicked()
                {
                    back = true;
                }
                kit.text(&item.name, 600, 20.0, p.text);
                if item.publisher_verified {
                    let response = kit.icon(icons::shield_check, 17.0, p.ok);
                    UiKit::tip(response, "Издатель подтверждён");
                }
            });
            kit.text(&publisher_line(&item), 400, 13.0, p.text_muted);
            kit.ui.add_space(10.0);

            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                if !item.summary.trim().is_empty() {
                    kit.paragraph(&item.summary, 500, 14.0, p.text);
                }
                let details: Vec<&str> = [
                    (!item.license.trim().is_empty()).then_some(item.license.as_str()),
                    (!item.website_url.trim().is_empty()).then_some(item.website_url.as_str()),
                ]
                .into_iter()
                .flatten()
                .collect();
                if !details.is_empty() {
                    kit.paragraph(&details.join(" · "), 400, 13.0, p.text_muted);
                }
                if let Some(note) = item.note.as_ref().filter(|note| !note.trim().is_empty()) {
                    kit.row(|kit| {
                        kit.icon(icons::info, 15.0, p.info);
                        kit.paragraph(note, 400, 12.5, p.text_muted);
                    });
                }
                kit.ui.add_space(2.0);
                kit.divider();
                fact_row(&mut kit, "Версий", &item.versions.len().to_string());
                if let Some(latest) = &item.latest {
                    fact_row(&mut kit, "Последняя", &format!("v{}", latest.version));
                }
            });
            kit.ui.add_space(10.0);
            kit.text("Версии", 600, 15.0, p.text);
            kit.paragraph(
                "Можно скачать любую версию: последняя отмечена значком.",
                400,
                12.5,
                p.text_faint,
            );
            kit.ui.add_space(6.0);

            let mut versions = item.versions.clone();
            if versions.is_empty() {
                if let Some(latest) = &item.latest {
                    versions.push(latest.clone());
                }
            }
            if versions.is_empty() {
                kit.card().show(kit.ui, |ui| {
                    let mut kit = UiKit::new(ui, p, alpha, animations);
                    kit.text("Нет опубликованных версий", 500, 14.0, p.text);
                });
            }
            let latest_id = item.latest.as_ref().map(|version| version.id.clone());
            for version in &versions {
                let is_latest = latest_id.as_deref() == Some(version.id.as_str());
                let state = self.states.get(&version.id);
                kit.card().show(kit.ui, |ui| {
                    let mut kit = UiKit::new(ui, p, alpha, animations);
                    kit.row(|kit| {
                        kit.text(&format!("v{}", version.version), 600, 15.0, p.text);
                        if is_latest {
                            let width = kit.badge_width("последняя");
                            kit.spacer_for(&[width]);
                            kit.badge("последняя", p.accent, p.accent_soft);
                        }
                    });
                    let published = version
                        .published_at
                        .as_deref()
                        .map(format_date)
                        .unwrap_or_else(|| "дата не указана".to_owned());
                    kit.text(
                        &format!("Опубликовано {published}"),
                        400,
                        12.5,
                        p.text_muted,
                    );
                    if !version.changelog.trim().is_empty() {
                        kit.paragraph(&version.changelog, 400, 13.0, p.text_muted);
                    }
                    kit.ui.add_space(2.0);
                    kit.divider();
                    match version.file.as_ref() {
                        Some(file) => {
                            action_area(
                                &mut kit,
                                &item.slug,
                                &item.name,
                                &version.id,
                                file,
                                state,
                                false,
                                &mut actions,
                            );
                            kit.divider();
                            kit.row(|kit| {
                                kit.text("SHA-256", 400, 12.5, p.text_muted);
                                let hash = short_hash(&file.sha256);
                                let (width, button) =
                                    (kit.mono_width(&hash, 12.5), kit.button_width("Копировать"));
                                kit.spacer_for(&[width, button]);
                                let response = kit.mono(&hash, 12.5, p.text);
                                UiKit::tip(response, &file.sha256);
                                if kit
                                    .button(
                                        ("detail-hash", version.id.clone()),
                                        "Копировать",
                                        ButtonKind::Ghost,
                                        true,
                                    )
                                    .clicked()
                                {
                                    copy_hash = Some(file.sha256.clone());
                                }
                            });
                            signature_line(&mut kit, file);
                        }
                        None => kit.row(|kit| {
                            kit.status_icon(StatusIcon::Info, 16.0);
                            kit.text(
                                "У этой версии нет файла для Windows",
                                400,
                                13.0,
                                p.text_muted,
                            );
                        }),
                    }
                });
                kit.ui.add_space(10.0);
            }
        }
        if back {
            self.selected = None;
            self.go(Screen::Main);
        }
        if let Some(hash) = copy_hash {
            ui.ctx().copy_text(hash);
            self.toast(
                ToastKind::Info,
                "Скопировано",
                "Контрольная сумма в буфере обмена",
            );
        }
        for action in actions {
            self.apply(action);
        }
    }

    // --- Настройки ---
    #[allow(clippy::too_many_lines)]
    pub(crate) fn draw_settings(&mut self, ui: &mut egui::Ui, p: Palette, alpha: f32) {
        let animations = self.config.animations;
        let mut back = false;
        let mut theme: Option<ThemeChoice> = None;
        let mut animations_changed = false;
        let mut heartbeat_changed = false;
        let mut clean_exit_changed = false;
        let mut open_downloads = false;
        let mut change_folder = false;
        let mut open_server = false;
        let mut change_server = false;
        let mut link = false;
        let mut copy_uid = false;
        let mut check_update = false;
        let mut apply_update = false;
        let mut exit = false;
        let mut logout: Option<bool> = None;
        let mut revoke: Option<bool> = None;
        let mut reset: Option<bool> = None;

        let mut animations_value = self.config.animations;
        let mut heartbeat_value = self.config.heartbeat_enabled;
        let mut clean_exit_value = self.registry.clean_exit;
        let theme_value = self.config.theme;
        let server = self.config.server_url.clone();
        let download_dir = self.config.download_dir.clone();
        let device_name = self.config.device_name.clone();
        let device_uid = self.config.device_uid.clone();
        let interval = self.config.heartbeat_interval_seconds;
        let is_guest = self.guest || self.token.is_none();
        let confirm_logout = self.confirm_logout;
        let confirm_revoke = self.confirm_revoke;
        let confirm_reset = self.confirm_reset;
        let update_version = self.update.as_ref().map(|info| info.version.clone());
        let update_state = self.update_state;
        let checking = self.loading.latest;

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

            // Загрузки
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("Загрузки", 600, 15.0, p.text);
                kit.paragraph(
                    "Сюда клиент скачивает программы и файлы. После скачивания на рабочем столе появляется ярлык.",
                    400,
                    12.5,
                    p.text_faint,
                );
                kit.row(|kit| {
                    kit.text("Папка", 400, 13.0, p.text_muted);
                    let (open, change) =
                        (kit.button_width("Открыть"), kit.button_width("Изменить"));
                    let max_width = (kit.ui.available_width()
                        - open
                        - change
                        - 4.0 * kit.ui.spacing().item_spacing.x)
                        .max(40.0);
                    let (shown, width) = kit.fit(&download_dir, max_width, 400, 12.5, true);
                    kit.spacer_for(&[width, open, change]);
                    let response = kit.mono(&shown, 12.5, p.text);
                    UiKit::tip(response, &download_dir);
                    if kit
                        .button("settings-downloads", "Открыть", ButtonKind::Ghost, true)
                        .clicked()
                    {
                        open_downloads = true;
                    }
                    if kit
                        .button("settings-folder", "Изменить", ButtonKind::Ghost, true)
                        .clicked()
                    {
                        change_folder = true;
                    }
                });
            });
            kit.ui.add_space(10.0);

            // Завершение работы
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("Завершение работы", 600, 15.0, p.text);
                let hint = "После нажатия «Завершить работу» клиент удалит всё, что создал: скачанные файлы, ярлыки, настройки, запись в реестре и саму программу. Перед удалением показывается список, где можно снять галочки или выбрать обычный режим.";
                let height = setting_height(&kit, "Чистый выход", hint);
                kit.row_sized(height, |kit| {
                    kit.column(|kit| {
                        kit.text("Чистый выход", 400, 13.0, p.text);
                        kit.paragraph(hint, 400, 12.5, p.text_faint);
                    });
                    kit.spacer_for(&[44.0]);
                    if kit.toggle("settings-clean-exit", &mut clean_exit_value) {
                        clean_exit_changed = true;
                    }
                });
                kit.divider();
                kit.row(|kit| {
                    kit.paragraph(
                        "Обычный режим (галочка снята): программа, настройки и скачанные файлы остаются на компьютере.",
                        400,
                        12.5,
                        p.text_faint,
                    );
                    kit.spacer_for(&[kit.button_width("Завершить работу")]);
                    if kit
                        .button("settings-exit", "Завершить работу", ButtonKind::Danger, true)
                        .clicked()
                    {
                        exit = true;
                    }
                });
            });
            kit.ui.add_space(10.0);

            // Обновления
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("Обновления", 600, 15.0, p.text);
                kit.row(|kit| {
                    kit.text("Установлена версия", 400, 13.0, p.text_muted);
                    let width = kit.text_width(crate::VERSION, 500, 13.0);
                    kit.spacer_for(&[width]);
                    kit.text(crate::VERSION, 500, 13.0, p.text);
                });
                kit.row(|kit| {
                    kit.text("Доступна версия", 400, 13.0, p.text_muted);
                    let (label, button) = (
                        update_version.clone().unwrap_or_else(|| "—".to_owned()),
                        kit.button_width("Проверить"),
                    );
                    let width = kit.text_width(&label, 500, 13.0);
                    kit.spacer_for(&[width, button]);
                    kit.text(&label, 500, 13.0, p.text);
                    if kit
                        .button("settings-update-check", "Проверить", ButtonKind::Ghost, !checking)
                        .clicked()
                    {
                        check_update = true;
                    }
                });
                if update_version.is_some() {
                    kit.row(|kit| {
                        kit.paragraph(
                            "Обновление скачивается, проверяется по SHA-256 и устанавливается одной кнопкой.",
                            400,
                            12.5,
                            p.text_faint,
                        );
                        if update_state == UpdateState::Idle {
                            let width = kit.button_width("Обновить");
                            kit.spacer_for(&[width]);
                            if kit
                                .button("settings-update-apply", "Обновить", ButtonKind::Primary, true)
                                .clicked()
                            {
                                apply_update = true;
                            }
                        } else {
                            kit.spacer_for(&[18.0]);
                            kit.spinner(18.0, p.accent);
                        }
                    });
                }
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
                    if kit
                        .icon_button("settings-copy-uid", icons::copy, "Скопировать", true)
                        .clicked()
                    {
                        copy_uid = true;
                    }
                });
                kit.paragraph(
                    "Идентификатор создан случайно при первом запуске и не содержит сведений об оборудовании.",
                    400,
                    12.5,
                    p.text_faint,
                );
                kit.ui.add_space(4.0);
                kit.divider();
                if is_guest {
                    kit.row(|kit| {
                        kit.column(|kit| {
                            kit.text("Гостевой доступ", 500, 13.0, p.text);
                            kit.paragraph(
                                "Каталог и файлы доступны без регистрации. Привязка к аккаунту нужна только для персональных назначений.",
                                400,
                                12.5,
                                p.text_faint,
                            );
                        });
                        let width = kit.button_width("Привязать к аккаунту");
                        kit.spacer_for(&[width]);
                        if kit
                            .button(
                                "settings-link",
                                "Привязать к аккаунту",
                                ButtonKind::Primary,
                                !self.loading.privacy,
                            )
                            .clicked()
                        {
                            link = true;
                        }
                    });
                } else if confirm_logout {
                    logout = confirm_row(
                        &mut kit,
                        "logout",
                        "Отвязать устройство от аккаунта? Каталог и файлы останутся доступны.",
                        "Отвязать",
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
                        kit.text("Устройство привязано к аккаунту", 500, 13.0, p.ok);
                        let (logout_width, revoke_width) = (
                            kit.button_width("Отвязать"),
                            kit.button_width("Отозвать регистрацию"),
                        );
                        kit.spacer_for(&[logout_width, revoke_width]);
                        if kit
                            .button("settings-logout", "Отвязать", ButtonKind::Ghost, true)
                            .clicked()
                        {
                            logout = Some(false);
                        }
                        if kit
                            .button(
                                "settings-revoke",
                                "Отозвать регистрацию",
                                ButtonKind::Danger,
                                true,
                            )
                            .clicked()
                        {
                            revoke = Some(false);
                        }
                    });
                }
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
                    let (open, change) =
                        (kit.button_width("Открыть"), kit.button_width("Сменить"));
                    let max_width = (kit.ui.available_width()
                        - open
                        - change
                        - 4.0 * kit.ui.spacing().item_spacing.x)
                        .max(40.0);
                    let (shown, width) = kit.fit(&server, max_width, 400, 12.5, true);
                    kit.spacer_for(&[width, open, change]);
                    let response = kit.mono(&shown, 12.5, p.text);
                    UiKit::tip(response, &server);
                    if kit
                        .button("settings-server", "Открыть", ButtonKind::Ghost, true)
                        .clicked()
                    {
                        open_server = true;
                    }
                    if kit
                        .button("settings-server-change", "Сменить", ButtonKind::Ghost, true)
                        .clicked()
                    {
                        change_server = true;
                    }
                });
            });
            kit.ui.add_space(10.0);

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

            // О программе
            kit.card().show(kit.ui, |ui| {
                let mut kit = UiKit::new(ui, p, alpha, animations);
                kit.text("О программе", 600, 15.0, p.text);
                kit.paragraph(
                    &format!(
                        "ARC Client {} — каталог программ, передача любых файлов, загрузка с проверкой SHA-256 и ярлыки на рабочем столе.",
                        crate::VERSION
                    ),
                    400,
                    13.0,
                    p.text_muted,
                );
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
        if clean_exit_changed && clean_exit_value != self.registry.clean_exit {
            self.registry.clean_exit = clean_exit_value;
            self.save_registry();
            self.toast(
                ToastKind::Info,
                if clean_exit_value {
                    "Чистый выход включён"
                } else {
                    "Включён обычный режим"
                },
                if clean_exit_value {
                    "При завершении клиент удалит всё, что создал"
                } else {
                    "Программа и файлы останутся на компьютере"
                },
            );
        }
        if open_server {
            if let Err(message) = installer::open_url(&server) {
                self.toast(ToastKind::Error, "Не удалось открыть ссылку", &message);
            }
        }
        if change_server {
            self.change_server();
        }
        if open_downloads {
            if let Err(message) = installer::reveal(std::path::Path::new(&download_dir)) {
                self.toast(ToastKind::Error, "Не удалось открыть папку", &message);
            }
        }
        if change_folder {
            self.pick_folder();
        }
        if link {
            self.begin_link();
        }
        if copy_uid {
            ui.ctx().copy_text(device_uid);
            self.toast(
                ToastKind::Info,
                "Скопировано",
                "Идентификатор устройства в буфере обмена",
            );
        }
        if check_update {
            self.check_update();
        }
        if apply_update {
            self.start_update();
        }
        if exit {
            self.request_exit();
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
    use crate::app::{FileState, UpdateState};
    use crate::model::{SharedFile, VersionInfo};
    use crate::service::PickMode;

    fn item() -> CatalogItem {
        serde_json::from_str(
            r#"{
                "slug": "demo",
                "name": "Демо",
                "publisher": "ARC",
                "publisher_verified": true,
                "category": "Утилиты",
                "summary": "Короткое описание",
                "description": "Полное описание программы",
                "note": null,
                "latest": {
                    "id": "v2",
                    "version": "2.0",
                    "published_at": "2026-01-02T00:00:00Z",
                    "changelog": "Вторая версия",
                    "file": {
                        "filename": "demo-setup.exe",
                        "size": 2048,
                        "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                        "download_url": "https://example.invalid/demo"
                    }
                },
                "versions": [
                    {
                        "id": "v2",
                        "version": "2.0",
                        "published_at": "2026-01-02T00:00:00Z",
                        "changelog": "Вторая версия",
                        "file": {
                            "filename": "demo-setup.exe",
                            "size": 2048,
                            "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                            "download_url": "https://example.invalid/demo"
                        }
                    },
                    {
                        "id": "v1",
                        "version": "1.0",
                        "published_at": "2026-01-01T00:00:00Z",
                        "changelog": "Первая версия",
                        "file": {
                            "filename": "demo-1.0.msi",
                            "size": 1024,
                            "sha256": "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210",
                            "download_url": "https://example.invalid/demo1"
                        }
                    }
                ]
            }"#,
        )
        .expect("каталог разбирается")
    }

    fn shared_file() -> SharedFile {
        serde_json::from_str(
            r#"{
                "id": "f1",
                "filename": "report.pdf",
                "title": "",
                "size": 4096,
                "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                "content_type": "application/pdf",
                "download_url": "https://example.invalid/f/f1/report.pdf",
                "created_at": "2026-02-01T10:00:00Z",
                "downloads": 3,
                "public": true,
                "mine": true
            }"#,
        )
        .expect("файл разбирается")
    }

    #[test]
    fn publisher_line_combines_fields() {
        let mut value = item();
        assert_eq!(publisher_line(&value), "ARC · Утилиты");
        value.publisher.clear();
        assert_eq!(publisher_line(&value), "Утилиты");
        value.category.clear();
        assert_eq!(publisher_line(&value), "Издатель не указан");
    }

    #[test]
    fn hash_is_shortened_safely() {
        assert_eq!(short_hash(""), "");
        assert_eq!(short_hash("abc"), "abc");
        let long = "ab".repeat(32);
        assert_eq!(
            short_hash(&long),
            format!("{}…{}", "ab".repeat(8), "ab".repeat(8))
        );
    }

    #[test]
    fn older_version_on_disk_uses_existing_files() {
        let value = item();
        let mut states = HashMap::new();
        assert!(!older_version_on_disk(&value, &states));
        states.insert(
            "v1".to_owned(),
            ItemState::Ready {
                path: PathBuf::from("/nonexistent/demo-1.0.msi"),
            },
        );
        assert!(!older_version_on_disk(&value, &states));
        let dir =
            std::env::temp_dir().join(format!("arc-older-{}", crate::config::new_device_uid()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("demo-1.0.msi");
        std::fs::write(&path, b"msi").unwrap();
        states.insert("v1".to_owned(), ItemState::Ready { path: path.clone() });
        assert!(older_version_on_disk(&value, &states));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn file_meta_line_mentions_downloads() {
        let file = shared_file();
        let meta = file_meta_line(&file);
        assert!(meta.contains("4,0 КБ") || meta.contains("4 КБ"));
        assert!(meta.contains("скачано: 3"));
    }

    #[test]
    fn pick_modes_are_distinct() {
        assert_ne!(PickMode::Open, PickMode::Save);
        assert_ne!(PickMode::Save, PickMode::Folder);
    }

    fn app() -> ArcApp {
        ArcApp::with_context(
            egui::Context::default(),
            Some("https://example.invalid".to_owned()),
        )
    }

    fn run(app: &mut ArcApp, width: f32, height: f32) {
        let ctx = egui::Context::default();
        crate::ui::theme::install_fonts(&ctx);
        let _ = ctx.run(egui::RawInput::default(), |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| {
                ui.set_width(width);
                ui.set_height(height);
                let p = crate::ui::theme::palette(false);
                match app.screen {
                    Screen::Eula => app.draw_eula(ui, p, 1.0),
                    Screen::Connect => app.draw_connect(ui, p, 1.0),
                    Screen::Consent => app.draw_consent(ui, p, 1.0),
                    Screen::Register => app.draw_register(ui, p, 1.0),
                    Screen::Main => app.draw_main(ui, p, 1.0),
                    Screen::Detail => app.draw_detail(ui, p, 1.0),
                    Screen::Settings => app.draw_settings(ui, p, 1.0),
                }
            });
        });
    }

    #[test]
    fn every_screen_renders_without_a_window() {
        let mut app = app();
        app.screen = Screen::Eula;
        run(&mut app, 900.0, 700.0);
        app.screen = Screen::Connect;
        run(&mut app, 900.0, 700.0);
        app.privacy = Some(
            serde_json::from_str(
                r#"{
                    "service": "ARC",
                    "base_url": "https://example.invalid",
                    "privacy_url": "https://example.invalid/privacy",
                    "consent_version": "1.0",
                    "privacy_notice_version": "1.0",
                    "purpose": "Каталог и файлы",
                    "collected_fields": ["имя устройства"],
                    "not_collected": ["серийные номера"],
                    "heartbeat_interval_seconds": 300,
                    "server_time": "2026-01-01T00:00:00Z"
                }"#,
            )
            .expect("сведения о сервисе разбираются"),
        );
        app.screen = Screen::Consent;
        run(&mut app, 900.0, 700.0);
        app.screen = Screen::Register;
        run(&mut app, 900.0, 700.0);
        for tab in [Tab::Catalog, Tab::Files, Tab::Assigned] {
            app.screen = Screen::Main;
            app.tab = tab;
            run(&mut app, 900.0, 700.0);
        }
        app.screen = Screen::Settings;
        run(&mut app, 900.0, 700.0);
        app.screen = Screen::Detail;
        run(&mut app, 900.0, 700.0);
    }

    #[test]
    fn catalog_and_files_render_with_content() {
        let mut app = app();
        app.catalog = vec![item()];
        app.catalog_from_cache = false;
        app.files = vec![shared_file()];
        app.assignments = vec![item()];
        app.guest = false;
        app.states.insert(
            "v2".to_owned(),
            ItemState::Downloading {
                downloaded: 1024,
                total: 2048,
                speed: 512.0,
            },
        );
        app.file_states.insert(
            "f1".to_owned(),
            FileState::Downloading {
                downloaded: 2048,
                total: 4096,
                speed: 1024.0,
            },
        );
        app.file_states.insert(
            "upload-1".to_owned(),
            FileState::Uploading {
                name: "big.zip".to_owned(),
                uploaded: 10,
                total: 100,
                speed: 5.0,
            },
        );
        app.update = Some(crate::app::UpdateInfo {
            version: "9.9.9".to_owned(),
            file: item().latest.unwrap().file.unwrap(),
        });
        for tab in [Tab::Catalog, Tab::Files, Tab::Assigned] {
            app.screen = Screen::Main;
            app.tab = tab;
            run(&mut app, 900.0, 700.0);
        }
        app.selected = Some("demo".to_owned());
        app.screen = Screen::Detail;
        run(&mut app, 900.0, 700.0);
        app.screen = Screen::Settings;
        run(&mut app, 900.0, 700.0);
    }

    #[test]
    fn every_item_state_renders() {
        let value = item();
        let file = value.latest.as_ref().unwrap().file.clone().unwrap();
        let path = PathBuf::from("/tmp/arc/demo-setup.exe");
        let states = vec![
            ItemState::Ready { path: path.clone() },
            ItemState::Installing { path: path.clone() },
            ItemState::AwaitingConfirmation { path: path.clone() },
            ItemState::Installed { path: path.clone() },
            ItemState::Failed {
                message: "Ошибка".to_owned(),
            },
            ItemState::Cancelled,
        ];
        for state in states {
            let mut app = app();
            app.catalog = vec![value.clone()];
            app.states.insert("v2".to_owned(), state);
            app.screen = Screen::Main;
            app.tab = Tab::Catalog;
            run(&mut app, 900.0, 700.0);
        }
        let mut app = app();
        app.catalog = vec![value.clone()];
        app.states.insert(
            "v2".to_owned(),
            ItemState::Ready {
                path: PathBuf::from("/tmp/arc/notes.txt"),
            },
        );
        let mut plain = value.clone();
        plain.latest = Some(VersionInfo {
            id: "v2".to_owned(),
            version: "2.0".to_owned(),
            published_at: Some("2026-01-02T00:00:00Z".to_owned()),
            changelog: String::new(),
            supported_windows: Vec::new(),
            architectures: Vec::new(),
            file: Some(crate::model::FileInfo {
                filename: "notes.txt".to_owned(),
                size: 10,
                sha256: "abc".to_owned(),
                content_type: "text/plain".to_owned(),
                download_url: "https://example.invalid/notes".to_owned(),
                signature: Default::default(),
                antivirus: String::new(),
            }),
        });
        app.catalog = vec![plain];
        app.screen = Screen::Main;
        run(&mut app, 900.0, 700.0);
        let _ = file;
    }

    #[test]
    fn every_file_state_renders() {
        let file = shared_file();
        let path = PathBuf::from("/tmp/arc/report.pdf");
        let states = vec![
            FileState::Ready { path },
            FileState::Failed {
                message: "Ошибка".to_owned(),
            },
            FileState::Cancelled,
        ];
        for state in states {
            let mut app = app();
            app.files = vec![file.clone()];
            app.file_states.insert("f1".to_owned(), state);
            app.screen = Screen::Main;
            app.tab = Tab::Files;
            run(&mut app, 900.0, 700.0);
        }
    }

    #[test]
    fn exit_dialog_and_toasts_render() {
        let mut app = app();
        app.toast(ToastKind::Success, "Готово", "Файл скачан");
        app.toast(ToastKind::Error, "Ошибка", "Нет связи");
        // Без принятого согласия окно удаления не показывается.
        app.request_exit();
        assert!(app.exit_dialog.is_none());
        app.closing = false;
        app.registry.accept_eula(crate::eula::EULA_VERSION);
        app.request_exit();
        assert!(app.exit_dialog.is_some());
        let ctx = egui::Context::default();
        crate::ui::theme::install_fonts(&ctx);
        let _ = ctx.run(egui::RawInput::default(), |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| {
                let p = crate::ui::theme::palette(true);
                app.draw_toasts(ctx, p);
                app.draw_exit_dialog(ctx, p);
                app.draw_exit_report(ctx, p);
                let _ = ui;
            });
        });
    }

    #[test]
    fn update_states_are_distinct() {
        assert_ne!(UpdateState::Idle, UpdateState::Downloading);
        assert_ne!(UpdateState::Downloading, UpdateState::Installing);
    }
}
