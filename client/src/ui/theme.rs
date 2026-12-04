//! Оформление: палитра, шрифты и стиль — те же цвета, что у веб-интерфейса ARC.

use eframe::egui::{
    self, Color32, FontData, FontDefinitions, FontFamily, FontId, Rounding, Stroke, TextStyle,
    Visuals,
};

/// Цвета интерфейса для светлой или тёмной темы.
#[derive(Debug, Clone, Copy)]
pub struct Palette {
    pub bg: Color32,
    pub layer: Color32,
    pub sunken: Color32,
    pub border: Color32,
    pub border_strong: Color32,
    pub text: Color32,
    pub text_muted: Color32,
    pub text_faint: Color32,
    pub accent: Color32,
    pub accent_hover: Color32,
    pub accent_text: Color32,
    pub accent_soft: Color32,
    pub ok: Color32,
    pub ok_soft: Color32,
    pub warn: Color32,
    pub warn_soft: Color32,
    pub danger: Color32,
    pub danger_soft: Color32,
    pub info: Color32,
    pub info_soft: Color32,
    pub shadow: Color32,
}

fn rgb(r: u8, g: u8, b: u8) -> Color32 {
    Color32::from_rgb(r, g, b)
}

fn rgba(r: u8, g: u8, b: u8, a: u8) -> Color32 {
    Color32::from_rgba_unmultiplied(r, g, b, a)
}

/// Палитра «прозрачное стекло»: сдержанная, без градиентов.
pub fn palette(dark: bool) -> Palette {
    if dark {
        Palette {
            bg: rgb(0x0e, 0x12, 0x17),
            layer: rgb(0x18, 0x1e, 0x26),
            sunken: rgb(0x10, 0x15, 0x1b),
            border: rgba(0xe2, 0xe8, 0xf0, 0x24),
            border_strong: rgba(0xe2, 0xe8, 0xf0, 0x47),
            text: rgb(0xe8, 0xed, 0xf3),
            text_muted: rgb(0xa9, 0xb4, 0xc2),
            text_faint: rgb(0x87, 0x92, 0xa1),
            accent: rgb(0x6e, 0xa8, 0xff),
            accent_hover: rgb(0x8a, 0xba, 0xff),
            accent_text: rgb(0x08, 0x11, 0x1f),
            accent_soft: rgba(0x6e, 0xa8, 0xff, 0x24),
            ok: rgb(0x5f, 0xcf, 0x9a),
            ok_soft: rgba(0x5f, 0xcf, 0x9a, 0x24),
            warn: rgb(0xf0, 0xb9, 0x5f),
            warn_soft: rgba(0xf0, 0xb9, 0x5f, 0x24),
            danger: rgb(0xff, 0x8a, 0x96),
            danger_soft: rgba(0xff, 0x8a, 0x96, 0x24),
            info: rgb(0x7c, 0xc4, 0xe4),
            info_soft: rgba(0x7c, 0xc4, 0xe4, 0x24),
            shadow: rgba(0x00, 0x00, 0x00, 0x60),
        }
    } else {
        Palette {
            bg: rgb(0xf3, 0xf5, 0xf8),
            layer: rgb(0xff, 0xff, 0xff),
            sunken: rgb(0xe9, 0xed, 0xf2),
            border: rgba(0x0f, 0x17, 0x2a, 0x24),
            border_strong: rgba(0x0f, 0x17, 0x2a, 0x42),
            text: rgb(0x10, 0x15, 0x1c),
            text_muted: rgb(0x4a, 0x55, 0x65),
            text_faint: rgb(0x6b, 0x76, 0x86),
            accent: rgb(0x1f, 0x5f, 0xbf),
            accent_hover: rgb(0x1a, 0x52, 0xa6),
            accent_text: rgb(0xff, 0xff, 0xff),
            accent_soft: rgba(0x1f, 0x5f, 0xbf, 0x1a),
            ok: rgb(0x14, 0x6c, 0x43),
            ok_soft: rgba(0x14, 0x6c, 0x43, 0x1a),
            warn: rgb(0x8a, 0x53, 0x00),
            warn_soft: rgba(0x8a, 0x53, 0x00, 0x1f),
            danger: rgb(0xa6, 0x1b, 0x2b),
            danger_soft: rgba(0xa6, 0x1b, 0x2b, 0x1a),
            info: rgb(0x1c, 0x5a, 0x78),
            info_soft: rgba(0x1c, 0x5a, 0x78, 0x1a),
            shadow: rgba(0x0f, 0x17, 0x2a, 0x18),
        }
    }
}

/// Семейство шрифтов Inter нужной насыщенности (400/500/600/700).
pub fn family(weight: u16) -> FontFamily {
    FontFamily::Name(format!("inter-{weight}").into())
}

/// Шрифт Inter заданной насыщенности и размера.
pub fn font(weight: u16, size: f32) -> FontId {
    FontId::new(size, family(weight))
}

/// Подключает Inter (латиница и кириллица) для всех начертаний.
pub fn install_fonts(ctx: &egui::Context) {
    let mut fonts = FontDefinitions::default();
    for weight in [400u16, 500, 600, 700] {
        for subset in ["latin", "cyrillic"] {
            let key = format!("inter-{subset}-{weight}");
            let bytes: &'static [u8] = match (subset, weight) {
                ("latin", 400) => include_bytes!("../../assets/fonts/Inter-latin-400.ttf"),
                ("latin", 500) => include_bytes!("../../assets/fonts/Inter-latin-500.ttf"),
                ("latin", 600) => include_bytes!("../../assets/fonts/Inter-latin-600.ttf"),
                ("latin", 700) => include_bytes!("../../assets/fonts/Inter-latin-700.ttf"),
                ("cyrillic", 400) => include_bytes!("../../assets/fonts/Inter-cyrillic-400.ttf"),
                ("cyrillic", 500) => include_bytes!("../../assets/fonts/Inter-cyrillic-500.ttf"),
                ("cyrillic", 600) => include_bytes!("../../assets/fonts/Inter-cyrillic-600.ttf"),
                ("cyrillic", 700) => include_bytes!("../../assets/fonts/Inter-cyrillic-700.ttf"),
                _ => unreachable!(),
            };
            fonts.font_data.insert(key, FontData::from_static(bytes));
        }
        let chain = fonts.families.entry(family(weight)).or_default();
        chain.push(format!("inter-latin-{weight}"));
        chain.push(format!("inter-cyrillic-{weight}"));
        // Запасные шрифты egui: символы, которых нет в Inter, не превращаются в квадраты.
        chain.push("Hack".to_owned());
        chain.push("NotoEmoji-Regular".to_owned());
    }
    ctx.set_fonts(fonts);
}

/// Применяет стиль: цвета, скругления и размеры текста.
pub fn apply_style(ctx: &egui::Context, dark: bool) {
    let p = palette(dark);
    let mut visuals = if dark {
        Visuals::dark()
    } else {
        Visuals::light()
    };
    visuals.override_text_color = Some(p.text);
    visuals.hyperlink_color = p.accent;
    visuals.selection.bg_fill = p.accent_soft;
    visuals.selection.stroke = Stroke::new(1.0_f32, p.accent);
    visuals.window_fill = p.bg;
    visuals.panel_fill = p.bg;
    visuals.extreme_bg_color = p.sunken;
    visuals.faint_bg_color = p.layer;
    visuals.warn_fg_color = p.warn;
    visuals.error_fg_color = p.danger;

    let rounding = Rounding::same(10.0);
    visuals.widgets.noninteractive.bg_fill = p.bg;
    visuals.widgets.noninteractive.weak_bg_fill = p.bg;
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0_f32, p.border);
    visuals.widgets.noninteractive.rounding = rounding;
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0_f32, p.text_muted);

    visuals.widgets.inactive.bg_fill = p.layer;
    visuals.widgets.inactive.weak_bg_fill = p.layer;
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0_f32, p.border);
    visuals.widgets.inactive.rounding = rounding;
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, p.text);

    visuals.widgets.hovered.bg_fill = p.accent_soft;
    visuals.widgets.hovered.weak_bg_fill = p.accent_soft;
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.0_f32, p.border_strong);
    visuals.widgets.hovered.rounding = rounding;
    visuals.widgets.hovered.fg_stroke = Stroke::new(1.0_f32, p.text);

    visuals.widgets.active.bg_fill = p.accent_soft;
    visuals.widgets.active.weak_bg_fill = p.accent_soft;
    visuals.widgets.active.bg_stroke = Stroke::new(1.0_f32, p.accent);
    visuals.widgets.active.rounding = rounding;
    visuals.widgets.active.fg_stroke = Stroke::new(1.0_f32, p.text);

    visuals.widgets.open.bg_fill = p.layer;
    visuals.widgets.open.weak_bg_fill = p.layer;
    visuals.widgets.open.bg_stroke = Stroke::new(1.0_f32, p.border_strong);
    visuals.widgets.open.rounding = rounding;
    visuals.widgets.open.fg_stroke = Stroke::new(1.0_f32, p.text);

    let mut style = (*ctx.style()).clone();
    style.visuals = visuals;
    style.spacing.item_spacing = egui::vec2(10.0, 8.0);
    style.spacing.button_padding = egui::vec2(14.0, 8.0);
    style.spacing.interact_size = egui::vec2(24.0, 30.0);
    style.spacing.window_margin = egui::Margin::same(16.0);
    style.text_styles.insert(TextStyle::Body, font(400, 14.0));
    style.text_styles.insert(TextStyle::Button, font(500, 14.0));
    style
        .text_styles
        .insert(TextStyle::Heading, font(600, 22.0));
    style.text_styles.insert(TextStyle::Small, font(400, 12.0));
    style.text_styles.insert(
        TextStyle::Monospace,
        FontId::new(12.5, FontFamily::Monospace),
    );
    ctx.set_style(style);
}
