//! Значки: нарисованы линиями, без растровых и шрифтовых значков.

use eframe::egui::{Color32, Painter, Pos2, Rect, Rounding, Shape, Stroke, Vec2};

fn pt(rect: Rect, x: f32, y: f32) -> Pos2 {
    // Координаты заданы на сетке 24×24.
    rect.min + Vec2::new(rect.width() * x / 24.0, rect.height() * y / 24.0)
}

fn stroke_for(rect: Rect, color: Color32) -> Stroke {
    Stroke::new((rect.width() / 24.0 * 1.9).max(1.2), color)
}

fn polyline(painter: &Painter, rect: Rect, points: &[(f32, f32)], color: Color32, closed: bool) {
    let mut pts: Vec<Pos2> = points.iter().map(|&(x, y)| pt(rect, x, y)).collect();
    if closed {
        if let Some(&first) = pts.first() {
            pts.push(first);
        }
    }
    let stroke = stroke_for(rect, color);
    // Круглые окончания линий: круги на концах и в вершинах.
    for point in &pts {
        painter.circle_filled(*point, stroke.width / 2.0, color);
    }
    painter.add(Shape::line(pts, stroke));
}

fn circle(painter: &Painter, rect: Rect, x: f32, y: f32, radius: f32, color: Color32) {
    painter.circle_stroke(
        pt(rect, x, y),
        rect.width() * radius / 24.0,
        stroke_for(rect, color),
    );
}

fn dot(painter: &Painter, rect: Rect, x: f32, y: f32, radius: f32, color: Color32) {
    painter.circle_filled(pt(rect, x, y), rect.width() * radius / 24.0, color);
}

/// Точки дуги окружности.
pub fn arc_points(center: Pos2, radius: f32, from: f32, to: f32) -> Vec<Pos2> {
    let steps = (((to - from).abs() / std::f32::consts::FRAC_PI_2) * 16.0)
        .ceil()
        .max(4.0) as usize;
    (0..=steps)
        .map(|index| {
            let angle = from + (to - from) * index as f32 / steps as f32;
            center + Vec2::new(angle.cos(), angle.sin()) * radius
        })
        .collect()
}

/// Дуга окружности (в egui 0.29 у Painter нет готового метода).
pub fn arc(painter: &Painter, center: Pos2, radius: f32, from: f32, to: f32, stroke: Stroke) {
    painter.add(Shape::line(arc_points(center, radius, from, to), stroke));
}

#[allow(clippy::too_many_arguments)]
fn small_arc(
    painter: &Painter,
    rect: Rect,
    x: f32,
    y: f32,
    radius: f32,
    from: f32,
    to: f32,
    color: Color32,
) {
    arc(
        painter,
        pt(rect, x, y),
        rect.width() * radius / 24.0,
        from.to_radians(),
        to.to_radians(),
        stroke_for(rect, color),
    );
}

/// Логотип ARC: скруглённый квадрат и буква «A». `progress` (0..1) — анимация прорисовки.
pub fn logo(painter: &Painter, rect: Rect, fg: Color32, bg: Color32, progress: f32) {
    let rounding = Rounding::same(rect.width() * 0.22);
    painter.rect_filled(rect, rounding, bg);
    painter.rect_stroke(rect, rounding, Stroke::new(rect.width() * 0.06, fg));
    let stroke = Stroke::new(rect.width() * 0.085, fg);
    let a = rect.min + Vec2::new(rect.width() * 0.28, rect.height() * 0.72);
    let b = rect.min + Vec2::new(rect.width() * 0.50, rect.height() * 0.25);
    let c = rect.min + Vec2::new(rect.width() * 0.72, rect.height() * 0.72);
    let left = rect.min + Vec2::new(rect.width() * 0.36, rect.height() * 0.57);
    let right = rect.min + Vec2::new(rect.width() * 0.64, rect.height() * 0.57);
    let progress = progress.clamp(0.0, 1.0);
    let legs = (progress * 2.0).clamp(0.0, 1.0);
    let bar = (progress * 2.0 - 1.0).clamp(0.0, 1.0);
    if legs > 0.0 {
        let end = a.lerp(c, legs);
        painter.circle_filled(a, stroke.width / 2.0, fg);
        painter.add(Shape::line(vec![a, b, end], stroke));
        painter.circle_filled(end, stroke.width / 2.0, fg);
    }
    if bar > 0.0 {
        let end = left.lerp(right, bar);
        painter.add(Shape::line(vec![left, end], stroke));
        painter.circle_filled(left, stroke.width / 2.0, fg);
        painter.circle_filled(end, stroke.width / 2.0, fg);
    }
}

pub fn check(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[(5.0, 12.5), (10.0, 17.5), (19.0, 7.0)],
        color,
        false,
    );
}

pub fn download(painter: &Painter, rect: Rect, color: Color32) {
    polyline(painter, rect, &[(12.0, 4.0), (12.0, 15.0)], color, false);
    polyline(
        painter,
        rect,
        &[(7.5, 10.5), (12.0, 15.0), (16.5, 10.5)],
        color,
        false,
    );
    polyline(
        painter,
        rect,
        &[(5.0, 17.0), (5.0, 20.0), (19.0, 20.0), (19.0, 17.0)],
        color,
        false,
    );
}

pub fn refresh(painter: &Painter, rect: Rect, color: Color32) {
    small_arc(painter, rect, 12.0, 12.0, 7.0, -50.0, 230.0, color);
    polyline(
        painter,
        rect,
        &[(12.5, 2.5), (16.0, 5.5), (12.5, 8.5)],
        color,
        false,
    );
}

pub fn warning(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[(12.0, 4.0), (21.0, 19.5), (3.0, 19.5)],
        color,
        true,
    );
    polyline(painter, rect, &[(12.0, 10.0), (12.0, 14.5)], color, false);
    dot(painter, rect, 12.0, 17.0, 1.1, color);
}

pub fn shield(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[
            (12.0, 3.0),
            (19.0, 6.0),
            (19.0, 11.5),
            (12.0, 21.0),
            (5.0, 11.5),
            (5.0, 6.0),
        ],
        color,
        true,
    );
}

pub fn shield_check(painter: &Painter, rect: Rect, color: Color32) {
    shield(painter, rect, color);
    polyline(
        painter,
        rect,
        &[(8.5, 12.0), (11.0, 14.5), (15.5, 9.5)],
        color,
        false,
    );
}

pub fn package(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[
            (12.0, 3.0),
            (20.0, 7.5),
            (20.0, 16.5),
            (12.0, 21.0),
            (4.0, 16.5),
            (4.0, 7.5),
        ],
        color,
        true,
    );
    polyline(
        painter,
        rect,
        &[(4.0, 7.5), (12.0, 12.0), (20.0, 7.5)],
        color,
        false,
    );
    polyline(painter, rect, &[(12.0, 12.0), (12.0, 21.0)], color, false);
}

pub fn arrow_left(painter: &Painter, rect: Rect, color: Color32) {
    polyline(painter, rect, &[(19.0, 12.0), (5.0, 12.0)], color, false);
    polyline(
        painter,
        rect,
        &[(10.0, 7.0), (5.0, 12.0), (10.0, 17.0)],
        color,
        false,
    );
}

pub fn external(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[(14.0, 4.0), (20.0, 4.0), (20.0, 10.0)],
        color,
        false,
    );
    polyline(painter, rect, &[(20.0, 4.0), (11.0, 13.0)], color, false);
    polyline(
        painter,
        rect,
        &[
            (18.0, 14.0),
            (18.0, 20.0),
            (4.0, 20.0),
            (4.0, 6.0),
            (10.0, 6.0),
        ],
        color,
        false,
    );
}

pub fn power(painter: &Painter, rect: Rect, color: Color32) {
    polyline(painter, rect, &[(12.0, 3.5), (12.0, 11.5)], color, false);
    small_arc(painter, rect, 12.0, 13.0, 7.5, -50.0, 230.0, color);
}

pub fn gear(painter: &Painter, rect: Rect, color: Color32) {
    circle(painter, rect, 12.0, 12.0, 3.2, color);
    for index in 0..8 {
        let angle = index as f32 * std::f32::consts::TAU / 8.0;
        let (sin, cos) = angle.sin_cos();
        polyline(
            painter,
            rect,
            &[
                (12.0 + cos * 6.0, 12.0 + sin * 6.0),
                (12.0 + cos * 8.6, 12.0 + sin * 8.6),
            ],
            color,
            false,
        );
    }
}

pub fn close(painter: &Painter, rect: Rect, color: Color32) {
    polyline(painter, rect, &[(6.0, 6.0), (18.0, 18.0)], color, false);
    polyline(painter, rect, &[(18.0, 6.0), (6.0, 18.0)], color, false);
}

pub fn clock(painter: &Painter, rect: Rect, color: Color32) {
    circle(painter, rect, 12.0, 12.0, 8.5, color);
    polyline(
        painter,
        rect,
        &[(12.0, 7.0), (12.0, 12.0), (15.5, 14.0)],
        color,
        false,
    );
}

pub fn info(painter: &Painter, rect: Rect, color: Color32) {
    circle(painter, rect, 12.0, 12.0, 8.5, color);
    polyline(painter, rect, &[(12.0, 11.0), (12.0, 16.5)], color, false);
    dot(painter, rect, 12.0, 7.8, 1.1, color);
}

pub fn folder(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[
            (3.5, 6.5),
            (9.5, 6.5),
            (11.5, 9.0),
            (20.5, 9.0),
            (20.5, 19.0),
            (3.5, 19.0),
        ],
        color,
        true,
    );
}

pub fn copy(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[(9.0, 9.0), (20.0, 9.0), (20.0, 20.0), (9.0, 20.0)],
        color,
        true,
    );
    polyline(
        painter,
        rect,
        &[(15.0, 5.5), (4.5, 5.5), (4.5, 16.0), (6.0, 16.0)],
        color,
        false,
    );
}

pub fn search(painter: &Painter, rect: Rect, color: Color32) {
    circle(painter, rect, 10.5, 10.5, 6.0, color);
    polyline(painter, rect, &[(15.0, 15.0), (20.0, 20.0)], color, false);
}

pub fn play(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[(8.0, 5.5), (19.0, 12.0), (8.0, 18.5)],
        color,
        true,
    );
}

pub fn square(painter: &Painter, rect: Rect, color: Color32) {
    polyline(
        painter,
        rect,
        &[(6.5, 6.5), (17.5, 6.5), (17.5, 17.5), (6.5, 17.5)],
        color,
        true,
    );
}
