//! Анимации: плавные переходы, появление карточек, «дыхание» индикаторов.

use eframe::egui::{Color32, Id};

/// Плавное завершение (cubic).
pub fn ease_out_cubic(t: f32) -> f32 {
    let t = t.clamp(0.0, 1.0);
    1.0 - (1.0 - t).powi(3)
}

/// Плавное начало и завершение (cubic).
pub fn ease_in_out_cubic(t: f32) -> f32 {
    let t = t.clamp(0.0, 1.0);
    if t < 0.5 {
        4.0 * t * t * t
    } else {
        1.0 - (-2.0 * t + 2.0).powi(3) / 2.0
    }
}

/// Лёгкий «перелёт» за конечное значение — для появления элементов.
pub fn ease_out_back(t: f32) -> f32 {
    let t = t.clamp(0.0, 1.0);
    let c1 = 1.70158;
    let c3 = c1 + 1.0;
    1.0 + c3 * (t - 1.0).powi(3) + c1 * (t - 1.0).powi(2)
}

pub fn lerp(a: f32, b: f32, t: f32) -> f32 {
    a + (b - a) * t
}

pub fn lerp_color(a: Color32, b: Color32, t: f32) -> Color32 {
    a.lerp_to_gamma(b, t.clamp(0.0, 1.0))
}

/// Доля анимации от 0 до 1: `now` и `start` — время egui в секундах.
pub fn progress(now: f64, start: f64, duration: f64) -> f32 {
    if duration <= 0.0 {
        return 1.0;
    }
    ((now - start) / duration).clamp(0.0, 1.0) as f32
}

/// Появление элемента с задержкой: (прозрачность, сдвиг по вертикали).
pub fn enter(now: f64, start: f64, delay: f64, duration: f64) -> (f32, f32) {
    let t = ease_out_cubic(progress(now, start + delay, duration));
    (t, (1.0 - t) * 12.0)
}

/// Плавное значение 0..1 для наведения и нажатия (с учётом настройки «Анимации»).
pub fn smooth(
    ctx: &eframe::egui::Context,
    id: Id,
    target: bool,
    animations: bool,
    seconds: f32,
) -> f32 {
    if !animations {
        return if target { 1.0 } else { 0.0 };
    }
    ctx.animate_bool_with_time(id, target, seconds)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn easings_start_at_zero_and_end_at_one() {
        for ease in [
            ease_out_cubic as fn(f32) -> f32,
            ease_in_out_cubic,
            ease_out_back,
        ] {
            assert!(ease(0.0).abs() < 1e-6);
            assert!((ease(1.0) - 1.0).abs() < 1e-6);
            assert!(ease(0.5).is_finite());
        }
    }

    #[test]
    fn easing_is_monotonic_for_cubic() {
        let mut previous = -1.0;
        for step in 0..=20 {
            let value = ease_out_cubic(step as f32 / 20.0);
            assert!(value >= previous);
            previous = value;
        }
    }

    #[test]
    fn progress_is_clamped() {
        assert_eq!(progress(1.0, 1.0, 0.3), 0.0);
        assert_eq!(progress(1.15, 1.0, 0.3), 0.5);
        assert_eq!(progress(9.0, 1.0, 0.3), 1.0);
        assert_eq!(progress(1.0, 1.0, 0.0), 1.0);
        assert_eq!(progress(0.5, 1.0, 0.3), 0.0);
    }

    #[test]
    fn enter_delays_the_start() {
        let (alpha, offset) = enter(10.0, 10.0, 0.2, 0.3);
        assert_eq!(alpha, 0.0);
        assert_eq!(offset, 12.0);
        let (alpha, offset) = enter(11.0, 10.0, 0.2, 0.3);
        assert!((alpha - 1.0).abs() < 1e-6);
        assert!(offset.abs() < 1e-6);
    }

    #[test]
    fn colors_are_interpolated() {
        let a = Color32::from_rgb(0, 0, 0);
        let b = Color32::from_rgb(255, 255, 255);
        let mid = lerp_color(a, b, 0.5);
        assert!(mid.r() > 100 && mid.r() < 255);
        assert_eq!(lerp_color(a, b, 2.0), lerp_color(a, b, 1.0));
    }
}
