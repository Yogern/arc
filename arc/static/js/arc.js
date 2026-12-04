/* ARC — минимальные клиентские сценарии. Без внешних библиотек и трекеров. */
(function () {
  "use strict";

  var root = document.documentElement;

  function storage() {
    try { return window.localStorage; } catch (e) { return null; }
  }

  function applyPrefs(prefs) {
    if (!prefs) return;
    if (prefs.theme) {
      if (prefs.theme === "system") root.removeAttribute("data-theme");
      else root.setAttribute("data-theme", prefs.theme);
    }
    if (prefs.density) root.setAttribute("data-density", prefs.density);
    if (prefs.card_size) root.setAttribute("data-card", prefs.card_size);
    try { document.cookie = "arc_theme=" + encodeURIComponent(prefs.theme || "system") + "; path=/; max-age=31536000; SameSite=Lax"; } catch (e) { /* нет доступа к cookie */ }
  }

  var saved = storage() ? storage().getItem("arc_prefs") : null;
  if (saved) { try { applyPrefs(JSON.parse(saved)); } catch (e) { /* повреждённые настройки игнорируем */ } }

  window.arcApplyPrefs = function (prefs) {
    applyPrefs(prefs);
    if (storage()) storage().setItem("arc_prefs", JSON.stringify(prefs));
  };

  document.addEventListener("DOMContentLoaded", function () {
    var toggle = document.querySelector("[data-nav-toggle]");
    var nav = document.getElementById("site-nav");
    if (toggle && nav) {
      toggle.addEventListener("click", function () {
        var open = nav.classList.toggle("open");
        toggle.setAttribute("aria-expanded", open ? "true" : "false");
      });
    }

    // Защита от двойной отправки форм: кнопка блокируется, но данные не теряются.
    document.querySelectorAll("form[data-once]").forEach(function (form) {
      form.addEventListener("submit", function () {
        var button = form.querySelector("button[type=submit]");
        if (button) {
          button.setAttribute("aria-busy", "true");
          window.setTimeout(function () { button.disabled = true; }, 0);
        }
      });
    });

    // Копирование значения из поля.
    document.querySelectorAll("[data-copy]").forEach(function (button) {
      button.addEventListener("click", function () {
        var source = document.getElementById(button.getAttribute("data-copy"));
        if (!source) return;
        var value = source.value !== undefined ? source.value : source.textContent;
        var done = function () {
          var label = button.getAttribute("aria-label") || "";
          button.setAttribute("aria-label", "Скопировано");
          window.setTimeout(function () { button.setAttribute("aria-label", label); }, 1500);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(value).then(done, function () { source.select(); });
        } else if (source.select) {
          source.select();
          try { document.execCommand("copy"); done(); } catch (e) { /* оставляем выделение */ }
        }
      });
    });

    // Избранное: переключение без перезагрузки страницы.
    document.querySelectorAll("[data-favorite]").forEach(function (button) {
      button.addEventListener("click", function (event) {
        event.preventDefault();
        var url = button.getAttribute("data-favorite");
        var csrf = button.getAttribute("data-csrf") || "";
        button.disabled = true;
        fetch(url, {
          method: "POST",
          credentials: "same-origin",
          headers: { "X-CSRF-Token": csrf, "Accept": "application/json" },
        })
          .then(function (response) { if (!response.ok) throw new Error("status"); return response.json(); })
          .then(function (data) {
            button.setAttribute("aria-pressed", data.favorited ? "true" : "false");
            button.title = data.favorited ? "Убрать из избранного" : "Добавить в избранное";
          })
          .catch(function () { window.location.href = "/login"; })
          .finally(function () { button.disabled = false; });
      });
    });

    // Переключение темы в шапке: system → light → dark.
    document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
      button.addEventListener("click", function () {
        var current = root.getAttribute("data-theme") || "system";
        var next = current === "system" ? "light" : current === "light" ? "dark" : "system";
        var prefs = { theme: next, density: root.getAttribute("data-density") || "comfortable", card_size: root.getAttribute("data-card") || "medium" };
        window.arcApplyPrefs(prefs);
        var label = next === "system" ? "Как в системе" : next === "light" ? "Светлая" : "Тёмная";
        button.setAttribute("title", "Тема: " + label);
        button.setAttribute("aria-label", "Тема: " + label);
      });
    });
  });
})();
