//! Набор элементов интерфейса: кнопки, метки, индикаторы, переключатели, карточки.

use std::hash::Hash;
use std::time::Duration;

use eframe::egui::{
    self, Color32, FontFamily, FontId, Margin, Pos2, Rect, Response, Rounding, Sense, Stroke, Vec2,
};

use super::anim::{lerp, lerp_color, smooth};
use super::icons;
use super::theme::{font, Palette};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ButtonKind {
    Primary,
    Ghost,
    Danger,
}

/// Обёртка над `Ui`: палитра, прозрачность и анимации текущего кадра.
pub struct UiKit<'a> {
    pub ui: &'a mut egui::Ui,
    pub p: Palette,
    pub alpha: f32,
    pub animations: bool,
    pub now: f64,
}

impl<'a> UiKit<'a> {
    pub fn new(ui: &'a mut egui::Ui, p: Palette, alpha: f32, animations: bool) -> Self {
        let now = ui.ctx().input(|input| input.time);
        Self {
            ui,
            p,
            alpha: alpha.clamp(0.0, 1.0),
            animations,
            now,
        }
    }

    fn color(&self, color: Color32) -> Color32 {
        color.gamma_multiply(self.alpha)
    }

    /// Текст заданной насыщенности и размера.
    pub fn text(&mut self, text: &str, weight: u16, size: f32, color: Color32) -> Response {
        self.ui.label(
            egui::RichText::new(text)
                .font(font(weight, size))
                .color(self.color(color)),
        )
    }

    /// Текст с автоматическим переносом по ширине.
    pub fn paragraph(&mut self, text: &str, weight: u16, size: f32, color: Color32) -> Response {
        self.ui.add(
            egui::Label::new(
                egui::RichText::new(text)
                    .font(font(weight, size))
                    .color(self.color(color)),
            )
            .wrap(),
        )
    }

    /// Моноширинный текст (хеши, адреса).
    pub fn mono(&mut self, text: &str, size: f32, color: Color32) -> Response {
        self.ui.label(
            egui::RichText::new(text)
                .font(FontId::new(size, FontFamily::Monospace))
                .color(self.color(color)),
        )
    }

    fn galley(
        &self,
        text: &str,
        weight: u16,
        size: f32,
        color: Color32,
    ) -> std::sync::Arc<egui::Galley> {
        self.ui
            .painter()
            .layout_no_wrap(text.to_owned(), font(weight, size), self.color(color))
    }

    /// Кнопка с плавным наведением и нажатием.
    pub fn button(
        &mut self,
        id: impl Hash,
        text: &str,
        kind: ButtonKind,
        enabled: bool,
    ) -> Response {
        let galley = self.galley(text, 500, 14.0, self.p.text);
        let size = Vec2::new(galley.size().x + 32.0, 36.0);
        let (rect, response) = self.ui.allocate_exact_size(size, Sense::click());
        let id = self.ui.make_persistent_id(id);
        if !self.ui.is_rect_visible(rect) {
            return response;
        }
        let hover = smooth(
            self.ui.ctx(),
            id.with("hover"),
            response.hovered() && enabled,
            self.animations,
            0.14,
        );
        let press = smooth(
            self.ui.ctx(),
            id.with("press"),
            response.is_pointer_button_down_on() && enabled,
            self.animations,
            0.08,
        );
        let (bg, fg, border) = match kind {
            ButtonKind::Primary => (
                lerp_color(self.p.accent, self.p.accent_hover, hover),
                self.p.accent_text,
                None,
            ),
            ButtonKind::Ghost => (
                lerp_color(Color32::TRANSPARENT, self.p.accent_soft, hover),
                self.p.accent,
                Some(self.p.border),
            ),
            ButtonKind::Danger => (
                lerp_color(Color32::TRANSPARENT, self.p.danger_soft, hover),
                self.p.danger,
                Some(self.p.danger),
            ),
        };
        let visible = self.alpha * if enabled { 1.0 } else { 0.45 };
        let rect = if self.animations {
            rect.scale_from_center(1.0 - 0.035 * press)
        } else {
            rect
        };
        let painter = self.ui.painter().clone();
        if kind == ButtonKind::Primary && enabled {
            let shadow = Rect::from_min_max(
                rect.min + Vec2::new(0.0, 3.0),
                rect.max + Vec2::new(0.0, 3.0),
            );
            painter.rect_filled(
                shadow,
                Rounding::same(10.0),
                self.p.shadow.gamma_multiply(visible * 0.6),
            );
        }
        painter.rect_filled(rect, Rounding::same(10.0), bg.gamma_multiply(visible));
        if let Some(border) = border {
            painter.rect_stroke(
                rect,
                Rounding::same(10.0),
                Stroke::new(1.0_f32, border.gamma_multiply(visible)),
            );
        }
        painter.galley_with_override_text_color(
            rect.center() - galley.size() / 2.0,
            galley,
            fg.gamma_multiply(visible),
        );
        response
    }

    /// Кнопка-значок (квадратная, с подсказкой).
    pub fn icon_button(
        &mut self,
        id: impl Hash,
        draw: fn(&egui::Painter, Rect, Color32),
        tip: &str,
        enabled: bool,
    ) -> Response {
        let size = Vec2::new(36.0, 36.0);
        let (rect, response) = self.ui.allocate_exact_size(size, Sense::click());
        let id = self.ui.make_persistent_id(id);
        if !self.ui.is_rect_visible(rect) {
            return response;
        }
        let hover = smooth(
            self.ui.ctx(),
            id.with("hover"),
            response.hovered() && enabled,
            self.animations,
            0.14,
        );
        let press = smooth(
            self.ui.ctx(),
            id.with("press"),
            response.is_pointer_button_down_on() && enabled,
            self.animations,
            0.08,
        );
        let visible = self.alpha * if enabled { 1.0 } else { 0.45 };
        let rect = if self.animations {
            rect.scale_from_center(1.0 - 0.05 * press)
        } else {
            rect
        };
        let painter = self.ui.painter().clone();
        painter.rect_filled(
            rect,
            Rounding::same(10.0),
            lerp_color(Color32::TRANSPARENT, self.p.accent_soft, hover).gamma_multiply(visible),
        );
        draw(
            &painter,
            rect.shrink(8.0),
            lerp_color(self.p.text_muted, self.p.accent, hover).gamma_multiply(visible),
        );
        if !tip.is_empty() {
            response.clone().on_hover_text(tip);
        }
        response
    }

    /// Ширина метки с данным текстом.
    pub fn badge_width(&self, text: &str) -> f32 {
        self.galley(text, 500, 12.0, self.p.text).size().x + 18.0
    }

    /// Небольшая цветная метка.
    pub fn badge(&mut self, text: &str, fg: Color32, bg: Color32) -> Response {
        let galley = self.galley(text, 500, 12.0, fg);
        let size = Vec2::new(self.badge_width(text), 22.0);
        let (rect, response) = self.ui.allocate_exact_size(size, Sense::hover());
        if self.ui.is_rect_visible(rect) {
            let painter = self.ui.painter().clone();
            painter.rect_filled(rect, Rounding::same(11.0), self.color(bg));
            painter.galley_with_override_text_color(
                rect.center() - galley.size() / 2.0,
                galley,
                self.color(fg),
            );
        }
        response
    }

    /// Точка состояния: «в сети» пульсирует.
    pub fn status_dot(&mut self, color: Color32, pulsing: bool) {
        let (rect, _) = self
            .ui
            .allocate_exact_size(Vec2::new(18.0, 18.0), Sense::hover());
        let center = rect.center();
        let painter = self.ui.painter().clone();
        if pulsing && self.animations {
            let phase = (self.now * 0.9).fract() as f32;
            painter.circle_filled(
                center,
                4.0 + 6.0 * phase,
                color.gamma_multiply(self.alpha * 0.35 * (1.0 - phase)),
            );
            self.ui
                .ctx()
                .request_repaint_after(Duration::from_millis(33));
        }
        painter.circle_filled(center, 4.0, self.color(color));
    }

    /// Кольцо прогресса.
    pub fn progress_ring(&mut self, fraction: f32, size: f32, color: Color32) {
        let (rect, _) = self
            .ui
            .allocate_exact_size(Vec2::new(size, size), Sense::hover());
        let center = rect.center();
        let radius = size / 2.0 - 3.0;
        let painter = self.ui.painter().clone();
        painter.circle_stroke(
            center,
            radius,
            Stroke::new(3.0_f32, self.color(self.p.border)),
        );
        let fraction = fraction.clamp(0.0, 1.0);
        if fraction > 0.0 {
            let start = -std::f32::consts::FRAC_PI_2;
            icons::arc(
                &painter,
                center,
                radius,
                start,
                start + std::f32::consts::TAU * fraction,
                Stroke::new(3.0_f32, self.color(color)),
            );
        }
    }

    /// Полоса прогресса с плавной подстройкой.
    pub fn progress_bar(&mut self, fraction: f32, width: f32, color: Color32) {
        let height = 6.0;
        let (rect, _) = self
            .ui
            .allocate_exact_size(Vec2::new(width, height), Sense::hover());
        let painter = self.ui.painter().clone();
        painter.rect_filled(rect, Rounding::same(3.0), self.color(self.p.sunken));
        let fraction = fraction.clamp(0.0, 1.0);
        if fraction > 0.0 {
            let filled = Rect::from_min_max(
                rect.min,
                rect.min + Vec2::new(rect.width() * fraction, height),
            );
            painter.rect_filled(filled, Rounding::same(3.0), self.color(color));
        }
    }

    /// Заглушка загрузки с мягким мерцанием.
    pub fn skeleton(&mut self, width: f32, height: f32) {
        let (rect, _) = self
            .ui
            .allocate_exact_size(Vec2::new(width, height), Sense::hover());
        let wave = if self.animations {
            ((self.now * 2.2).sin() as f32) * 0.5 + 0.5
        } else {
            0.5
        };
        let color = lerp_color(self.p.sunken, self.p.border, wave * 0.7);
        self.ui.painter().rect_filled(
            rect,
            Rounding::same((height / 2.0).min(8.0)),
            self.color(color),
        );
        if self.animations {
            self.ui
                .ctx()
                .request_repaint_after(Duration::from_millis(33));
        }
    }

    /// Переключатель «вкл/выкл». Возвращает `true`, если состояние изменилось.
    pub fn toggle(&mut self, id: impl Hash, value: &mut bool) -> bool {
        let id = self.ui.make_persistent_id(id);
        let (rect, response) = self
            .ui
            .allocate_exact_size(Vec2::new(44.0, 24.0), Sense::click());
        let t = if self.animations {
            self.ui.ctx().animate_bool_with_time(id, *value, 0.18)
        } else if *value {
            1.0
        } else {
            0.0
        };
        if self.ui.is_rect_visible(rect) {
            let painter = self.ui.painter().clone();
            let track = lerp_color(self.p.border_strong, self.p.accent, t);
            painter.rect_filled(rect, Rounding::same(12.0), self.color(track));
            let x = rect.left() + 12.0 + t * 20.0;
            painter.circle_filled(
                Pos2::new(x, rect.center().y),
                9.0,
                self.color(Color32::WHITE),
            );
        }
        if response.clicked() {
            *value = !*value;
            return true;
        }
        false
    }

    /// Карточка: слой, тонкая рамка и мягкая тень.
    pub fn card(&self) -> egui::Frame {
        egui::Frame::none()
            .fill(self.color(self.p.layer))
            .stroke(Stroke::new(1.0_f32, self.color(self.p.border)))
            .rounding(Rounding::same(14.0))
            .inner_margin(Margin::same(16.0))
            .shadow(egui::epaint::Shadow {
                offset: Vec2::new(0.0, 6.0),
                blur: 18.0,
                spread: 0.0,
                color: self.p.shadow.gamma_multiply(self.alpha),
            })
    }

    /// Плитка с первой буквой названия приложения (реагирует на нажатие).
    pub fn tile(&mut self, letter: &str, size: f32) -> Response {
        let (rect, response) = self
            .ui
            .allocate_exact_size(Vec2::new(size, size), Sense::click());
        let painter = self.ui.painter().clone();
        painter.rect_filled(
            rect,
            Rounding::same(size * 0.26),
            self.color(self.p.accent_soft),
        );
        let text: String = letter.chars().take(1).collect();
        let galley = self.galley(&text.to_uppercase(), 600, size * 0.46, self.p.accent);
        painter.galley_with_override_text_color(
            rect.center() - galley.size() / 2.0,
            galley,
            self.color(self.p.accent),
        );
        response
    }

    /// Значок в квадратной рамке.
    pub fn icon(
        &mut self,
        draw: fn(&egui::Painter, Rect, Color32),
        size: f32,
        color: Color32,
    ) -> Response {
        let (rect, response) = self
            .ui
            .allocate_exact_size(Vec2::new(size, size), Sense::hover());
        draw(self.ui.painter(), rect, self.color(color));
        response
    }

    /// Текст, который реагирует на нажатие.
    pub fn link(&mut self, text: &str, weight: u16, size: f32, color: Color32) -> Response {
        self.ui.add(
            egui::Label::new(
                egui::RichText::new(text)
                    .font(font(weight, size))
                    .color(self.color(color)),
            )
            .sense(Sense::click()),
        )
    }

    /// Вращающийся индикатор ожидания.
    pub fn spinner(&mut self, size: f32, color: Color32) {
        let (rect, _) = self
            .ui
            .allocate_exact_size(Vec2::new(size, size), Sense::hover());
        let center = rect.center();
        let radius = size / 2.0 - 2.0;
        let painter = self.ui.painter().clone();
        painter.circle_stroke(
            center,
            radius,
            Stroke::new(2.5_f32, self.color(self.p.border)),
        );
        let angle = if self.animations {
            (self.now * 5.0) as f32
        } else {
            0.0
        };
        icons::arc(
            &painter,
            center,
            radius,
            angle,
            angle + std::f32::consts::PI * 1.2,
            Stroke::new(2.5_f32, self.color(color)),
        );
        if self.animations {
            self.ui
                .ctx()
                .request_repaint_after(Duration::from_millis(16));
        }
    }

    /// Горизонтальная линия-разделитель.
    pub fn divider(&mut self) {
        let width = self.ui.available_width();
        let (rect, _) = self
            .ui
            .allocate_exact_size(Vec2::new(width, 1.0), Sense::hover());
        self.ui
            .painter()
            .rect_filled(rect, Rounding::ZERO, self.color(self.p.border));
    }

    /// Поле ввода с подписью и подсказкой.
    pub fn field(
        &mut self,
        label: &str,
        value: &mut String,
        hint: &str,
        width: f32,
        mono: bool,
    ) -> Response {
        self.text(label, 500, 13.0, self.p.text_muted);
        let _ = mono;
        self.ui.add(
            egui::TextEdit::singleline(value)
                .hint_text(hint)
                .desired_width(width),
        )
    }

    /// Плавное появление: сдвиг и прозрачность для элемента с задержкой.
    pub fn enter(&mut self, start: f64, delay: f64) -> f32 {
        if !self.animations {
            return 1.0;
        }
        let t = super::anim::progress(self.now, start + delay, 0.32);
        let eased = super::anim::ease_out_cubic(t);
        self.ui.add_space((1.0 - eased) * 10.0);
        eased
    }

    /// Подсказка при наведении.
    pub fn tip(response: Response, text: &str) -> Response {
        response.on_hover_text(text)
    }

    /// Значок состояния с цветом по смыслу.
    pub fn status_icon(&mut self, kind: StatusIcon, size: f32) {
        let (color, draw): (Color32, fn(&egui::Painter, Rect, Color32)) = match kind {
            StatusIcon::Ok => (self.p.ok, icons::shield_check),
            StatusIcon::Warn => (self.p.warn, icons::warning),
            StatusIcon::Danger => (self.p.danger, icons::warning),
            StatusIcon::Info => (self.p.info, icons::info),
            StatusIcon::Clock => (self.p.text_faint, icons::clock),
        };
        self.icon(draw, size, color);
    }

    /// Ширина текста — для выравнивания элементов.
    pub fn text_width(&self, text: &str, weight: u16, size: f32) -> f32 {
        self.galley(text, weight, size, self.p.text).size().x
    }

    /// Высота строки текста.
    pub fn text_height(&self, text: &str, weight: u16, size: f32) -> f32 {
        self.galley(text, weight, size, self.p.text).size().y
    }

    /// Высота текста с переносом по ширине `width`.
    pub fn wrapped_height(&self, text: &str, weight: u16, size: f32, width: f32) -> f32 {
        self.ui
            .painter()
            .layout(text.to_owned(), font(weight, size), self.p.text, width)
            .size()
            .y
    }

    fn mono_font(size: f32) -> FontId {
        FontId::new(size, FontFamily::Monospace)
    }

    /// Ширина моноширинного текста.
    pub fn mono_width(&self, text: &str, size: f32) -> f32 {
        self.ui
            .painter()
            .layout_no_wrap(text.to_owned(), Self::mono_font(size), self.p.text)
            .size()
            .x
    }

    /// Текст, обрезанный по ширине с многоточием. Возвращает текст и его ширину.
    pub fn fit(
        &self,
        text: &str,
        max_width: f32,
        weight: u16,
        size: f32,
        mono: bool,
    ) -> (String, f32) {
        let measure = |value: &str| {
            let font_id = if mono {
                Self::mono_font(size)
            } else {
                font(weight, size)
            };
            self.ui
                .painter()
                .layout_no_wrap(value.to_owned(), font_id, self.p.text)
                .size()
                .x
        };
        let full = measure(text);
        if full <= max_width {
            return (text.to_owned(), full);
        }
        let chars: Vec<char> = text.chars().collect();
        let (mut low, mut high) = (0usize, chars.len());
        while low < high {
            let mid = (low + high).div_ceil(2);
            let candidate: String = chars[..mid].iter().collect::<String>() + "…";
            if measure(&candidate) <= max_width {
                low = mid;
            } else {
                high = mid - 1;
            }
        }
        let shown: String = chars[..low].iter().collect::<String>() + "…";
        let width = measure(&shown);
        (shown, width)
    }

    /// Заполняет место по горизонтали, оставляя `reserve` пикселей для следующих элементов.
    pub fn spacer(&mut self, reserve: f32) {
        let width = (self.ui.available_width() - reserve).max(0.0);
        self.ui
            .allocate_exact_size(Vec2::new(width, 1.0), Sense::hover());
    }

    /// Заполняет место по горизонтали, оставляя ровно столько, сколько нужно
    /// элементам после него: их ширины и промежутки между ними.
    ///
    /// Строка не выходит за доступную ширину, поэтому карточка не раздувается.
    pub fn spacer_for(&mut self, trailing: &[f32]) {
        let spacing = self.ui.spacing().item_spacing.x;
        let reserve = trailing.iter().sum::<f32>() + spacing * trailing.len() as f32;
        self.spacer(reserve);
    }

    /// Ширина кнопки с данным текстом.
    pub fn button_width(&self, text: &str) -> f32 {
        self.galley(text, 500, 14.0, self.p.text).size().x + 32.0
    }

    /// Горизонтальная компоновка с вертикальным центрированием.
    ///
    /// Высота строки — по содержимому: `with_layout` выровнял бы элементы по
    /// центру всей оставшейся высоты родителя.
    pub fn row<R>(&mut self, add: impl for<'x> FnOnce(&mut UiKit<'x>) -> R) -> R {
        let (p, alpha, animations, now) = (self.p, self.alpha, self.animations, self.now);
        self.ui
            .horizontal(|ui| {
                add(&mut UiKit {
                    ui,
                    p,
                    alpha,
                    animations,
                    now,
                })
            })
            .inner
    }

    /// Строка заданной высоты: элементы выравниваются по центру по вертикали.
    ///
    /// Нужна там, где в строке есть столбец: его высота известна заранее,
    /// а обычная строка центрирует элементы по своей высоте.
    pub fn row_sized<R>(
        &mut self,
        height: f32,
        add: impl for<'x> FnOnce(&mut UiKit<'x>) -> R,
    ) -> R {
        let (p, alpha, animations, now) = (self.p, self.alpha, self.animations, self.now);
        let width = self.ui.available_width();
        self.ui
            .allocate_ui_with_layout(
                Vec2::new(width, height),
                egui::Layout::left_to_right(egui::Align::Center),
                |ui| {
                    add(&mut UiKit {
                        ui,
                        p,
                        alpha,
                        animations,
                        now,
                    })
                },
            )
            .inner
    }

    /// Вертикальная компоновка.
    pub fn column<R>(&mut self, add: impl for<'x> FnOnce(&mut UiKit<'x>) -> R) -> R {
        let (p, alpha, animations, now) = (self.p, self.alpha, self.animations, self.now);
        self.ui
            .with_layout(egui::Layout::top_down(egui::Align::Min), |ui| {
                add(&mut UiKit {
                    ui,
                    p,
                    alpha,
                    animations,
                    now,
                })
            })
            .inner
    }

    /// Плавное значение для выбора вкладки.
    pub fn selected(&mut self, id: impl Hash, selected: bool) -> f32 {
        let id = self.ui.make_persistent_id(id);
        smooth(self.ui.ctx(), id, selected, self.animations, 0.16)
    }

    /// Линейная интерполяция с учётом настроек анимации.
    pub fn blend(&self, a: f32, b: f32, t: f32) -> f32 {
        lerp(a, b, t.clamp(0.0, 1.0))
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StatusIcon {
    Ok,
    Warn,
    Danger,
    Info,
    Clock,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ui::theme::palette;

    #[test]
    fn kit_runs_without_a_window() {
        let ctx = egui::Context::default();
        crate::ui::theme::install_fonts(&ctx);
        let _ = ctx.run(egui::RawInput::default(), |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| {
                let p = palette(false);
                let mut kit = UiKit::new(ui, p, 0.5, true);
                kit.text("Привет", 400, 14.0, p.text);
                kit.badge("подпись", p.ok, p.ok_soft);
                kit.status_dot(p.ok, true);
                kit.progress_ring(0.5, 24.0, p.accent);
                kit.progress_bar(0.25, 100.0, p.accent);
                kit.skeleton(80.0, 12.0);
                let mut flag = false;
                assert!(!kit.toggle("toggle", &mut flag));
                let response = kit.button("btn", "Скачать", ButtonKind::Primary, true);
                assert!(!response.clicked());
                let _ = kit.icon_button("refresh", icons::refresh, "Обновить", true);
                let _ = kit.card();
                let _ = kit.tile("Демо", 40.0);
                let _ = kit.icon(icons::package, 20.0, p.accent);
                let _ = kit.link("ссылка", 500, 14.0, p.accent);
                kit.spinner(20.0, p.accent);
                kit.divider();
                let mut value = String::new();
                kit.field("Адрес", &mut value, "https://", 200.0, false);
                kit.spacer(0.0);
                kit.row(|kit| kit.text("строка", 400, 14.0, p.text));
                kit.column(|kit| kit.text("столбец", 400, 14.0, p.text));
                kit.status_icon(StatusIcon::Ok, 18.0);
                assert!(kit.text_width("текст", 400, 14.0) > 0.0);
                kit.enter(0.0, 0.0);
            });
        });
    }

    #[test]
    fn toggle_keeps_its_value_without_a_pointer() {
        let ctx = egui::Context::default();
        let mut flag = false;
        let mut changed = true;
        let _ = ctx.run(egui::RawInput::default(), |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| {
                let p = palette(true);
                let mut kit = UiKit::new(ui, p, 1.0, false);
                changed = kit.toggle("t", &mut flag);
            });
        });
        assert!(!flag);
        assert!(!changed);
    }
}
