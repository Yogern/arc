"""Страницы сборщика: список заданий и карточка одного задания.

Оформление повторяет основной сайт ARC (спокойные поверхности, системный шрифт,
светлая и тёмная темы), но всё встроено в один ответ: без статических файлов,
шрифтов и сценариев. На хостинге с 35 % CPU это заметно быстрее.
"""

from __future__ import annotations

import html
from typing import Any

from .util import format_duration, format_size

STATUS_LABELS = {
    "queued": "в очереди",
    "running": "собирается",
    "succeeded": "готово",
    "failed": "ошибка",
    "superseded": "заменено",
    "interrupted": "прервано",
}
ACTIVE_STATUSES = frozenset({"queued", "running"})

CSS = """
:root {
  color-scheme: light dark;
  --bg: #f3f5f8; --panel: #ffffff; --sunken: #e9edf2; --line: rgba(15, 23, 42, .14);
  --text: #10151c; --muted: #4a5565; --faint: #6b7686; --accent: #1f5fbf; --accent-soft: rgba(31, 95, 191, .10);
  --ok: #146c43; --ok-soft: rgba(20, 108, 67, .10); --warn: #8a5300; --warn-soft: rgba(138, 83, 0, .12);
  --danger: #a61b2b; --danger-soft: rgba(166, 27, 43, .10); --shadow: 0 1px 2px rgba(15, 23, 42, .06), 0 8px 24px rgba(15, 23, 42, .05);
  --mono: ui-monospace, "Cascadia Mono", Consolas, "Noto Sans Mono", monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0e1217; --panel: #181e26; --sunken: #10151b; --line: rgba(226, 232, 240, .14);
    --text: #e8edf3; --muted: #a9b4c2; --faint: #8792a1; --accent: #6ea8ff; --accent-soft: rgba(110, 168, 255, .14);
    --ok: #5fcf9a; --ok-soft: rgba(95, 207, 154, .14); --warn: #f0b95f; --warn-soft: rgba(240, 185, 95, .14);
    --danger: #ff8a96; --danger-soft: rgba(255, 138, 150, .14); --shadow: 0 1px 2px rgba(0, 0, 0, .4), 0 10px 28px rgba(0, 0, 0, .28);
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.55 "Segoe UI Variable Text", "Segoe UI", system-ui, -apple-system, "Noto Sans", Arial, sans-serif;
  -webkit-text-size-adjust: 100%;
}
a { color: var(--accent); text-underline-offset: .15em; }
a:hover { text-decoration-thickness: 2px; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 4px; }
.wrap { width: 100%; max-width: 72rem; margin: 0 auto; padding: 0 1rem; }
.top { border-bottom: 1px solid var(--line); background: var(--panel); }
.top .wrap { display: flex; align-items: center; gap: .75rem; min-height: 3.5rem; flex-wrap: wrap; }
.brand { display: inline-flex; align-items: center; gap: .5rem; font-weight: 650; letter-spacing: .02em; color: var(--text); text-decoration: none; }
.mark { display: inline-grid; place-items: center; width: 1.75rem; height: 1.75rem; border: 1px solid var(--line); border-radius: 8px; font-size: .8rem; }
.top .meta { margin-left: auto; color: var(--muted); font-size: .85rem; }
main { padding: 1.5rem 0 3rem; }
h1 { margin: 0 0 .25rem; font-size: 1.35rem; line-height: 1.25; font-weight: 600; letter-spacing: -.01em; }
h2 { margin: 0 0 .5rem; font-size: 1rem; font-weight: 600; }
p { margin: 0 0 .75rem; }
.muted { color: var(--muted); }
.faint { color: var(--faint); }
.mono { font-family: var(--mono); font-size: .86em; }
.panel { background: var(--panel); border: 1px solid var(--line); border-radius: 12px; box-shadow: var(--shadow); padding: 1rem; }
.panel + .panel { margin-top: 1rem; }
.head { display: flex; align-items: baseline; justify-content: space-between; gap: .75rem; flex-wrap: wrap; margin-bottom: .75rem; }
.stats { display: grid; gap: 1rem; grid-template-columns: repeat(auto-fit, minmax(10rem, 1fr)); margin-bottom: 1rem; }
.stat { background: var(--panel); border: 1px solid var(--line); border-radius: 12px; padding: .85rem 1rem; }
.stat .value { font-size: 1.6rem; font-weight: 600; line-height: 1.2; font-variant-numeric: tabular-nums; }
.stat .label { color: var(--muted); font-size: .85rem; }
.table-scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: .92rem; }
th, td { padding: .55rem .6rem; text-align: left; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--muted); font-weight: 600; font-size: .82rem; white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
td.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
td.time { white-space: nowrap; color: var(--muted); font-variant-numeric: tabular-nums; }
.badge { display: inline-flex; align-items: center; padding: .12rem .5rem; border-radius: 999px; font-size: .78rem; font-weight: 600; white-space: nowrap; background: var(--sunken); color: var(--muted); }
.badge-ok { background: var(--ok-soft); color: var(--ok); }
.badge-warn { background: var(--warn-soft); color: var(--warn); }
.badge-danger { background: var(--danger-soft); color: var(--danger); }
.badge-accent { background: var(--accent-soft); color: var(--accent); }
.empty { padding: 2rem 1rem; text-align: center; color: var(--muted); }
.facts { display: grid; gap: .5rem 1.25rem; grid-template-columns: max-content 1fr; margin: 0; }
.facts dt { color: var(--muted); font-size: .88rem; }
.facts dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
pre { margin: 0; background: var(--sunken); border: 1px solid var(--line); border-radius: 8px; padding: .75rem; overflow: auto; font: .82rem/1.5 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; }
.back { display: inline-block; margin-bottom: .75rem; font-size: .9rem; }
.notice { border: 1px solid var(--line); border-left: 3px solid var(--danger); background: var(--danger-soft); border-radius: 8px; padding: .6rem .8rem; margin-bottom: 1rem; }
footer { border-top: 1px solid var(--line); padding: 1.25rem 0; color: var(--muted); font-size: .85rem; }
"""

_BADGE_CLASSES = {
    "queued": "badge",
    "running": "badge badge-accent",
    "succeeded": "badge badge-ok",
    "failed": "badge badge-danger",
    "superseded": "badge badge-warn",
    "interrupted": "badge badge-warn",
}


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _short_time(iso: str) -> str:
    """ISO-время в виде «ДД.ММ ЧЧ:ММ:СС»."""
    if len(iso) >= 19:
        return f"{iso[8:10]}.{iso[5:7]} {iso[11:19]}"
    return iso or "—"


def _status(status: str) -> str:
    label = STATUS_LABELS.get(status, status)
    return f'<span class="{_BADGE_CLASSES.get(status, "badge")}">{_e(label)}</span>'


def _document(title: str, body: str, *, refresh: int = 0) -> str:
    refresh_tag = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return (
        "<!doctype html>\n"
        '<html lang="ru">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>{_e(title)}</title>\n{refresh_tag}\n"
        f"<style>{CSS}</style>\n</head>\n<body>\n{body}\n</body>\n</html>\n"
    )


def _header(version: str, uptime: str) -> str:
    return (
        '<header class="top"><div class="wrap">'
        '<a class="brand" href="/"><span class="mark">A</span>ARC Builder</a>'
        f'<span class="meta">версия {_e(version)} · работает {_e(uptime)}</span>'
        "</div></header>"
    )


def _footer(version: str) -> str:
    return (
        f'<footer><div class="wrap">ARC Builder {_e(version)} — собирает пакеты по заданиям '
        "основного сервера ARC. Исходники и результат на сборщике не хранятся.</div></footer>"
    )


def _job_row(job: dict[str, Any]) -> str:
    result = job["result"]
    result_text = result["filename"] or "—"
    if result["size"]:
        result_text += f' <span class="faint">{_e(format_size(result["size"]))}</span>'
    return (
        "<tr>"
        f'<td class="time">{_e(_short_time(job["created_at"]))}</td>'
        f'<td><a href="/jobs/{_e(job["id"])}">{_e(job["app"]["name"] or job["app"]["slug"] or "—")}</a>'
        f'<div class="faint mono">{_e(job["id"])}</div></td>'
        f'<td class="mono">{_e(job["version"])}</td>'
        f"<td>{result_text}</td>"
        f'<td>{_e(job["recipe"] or "—")}</td>'
        f"<td>{_status(job['status'])}</td>"
        f'<td class="num">{_e(format_duration(job["duration_seconds"]))}</td>'
        "</tr>"
    )


def render_index(info: dict[str, Any], jobs: list[dict[str, Any]]) -> str:
    """Главная страница: состояние сборщика и последние задания."""
    counts = info["counts"]
    active = counts["queued"] + counts["running"]
    stats = [
        ("В очереди", counts["queued"]),
        ("Собирается", counts["running"]),
        ("Готово", counts["succeeded"]),
        ("Ошибок", counts["failed"]),
    ]
    tiles = "".join(
        f'<div class="stat"><div class="value">{value}</div><div class="label">{_e(label)}</div></div>'
        for label, value in stats
    )
    limits = info["limits"]
    rows = "".join(_job_row(job) for job in jobs)
    table = (
        '<div class="table-scroll"><table><thead><tr>'
        "<th>Создано (UTC)</th><th>Приложение</th><th>Версия</th><th>Результат</th>"
        "<th>Рецепт</th><th>Статус</th><th>Время</th>"
        f"</tr></thead><tbody>{rows}</tbody></table></div>"
        if jobs
        else '<div class="empty">Заданий пока нет. Сборщик ждёт задание от основного сервера ARC.</div>'
    )
    refresh = "обновляется каждые 5 секунд" if active else "обновляется только вручную"
    body = (
        _header(info["version"], info["uptime"])
        + '<main><div class="wrap">'
        + f'<div class="stats">{tiles}</div>'
        + '<section class="panel"><div class="head"><h1>Задания</h1>'
        + f'<span class="faint">{refresh}</span></div>{table}</section>'
        + '<section class="panel"><div class="head"><h2>Среда сборщика</h2></div>'
        + '<dl class="facts">'
        + f"<dt>Основной сервер</dt><dd class=\"mono\">{_e(info['arc_base_url'])}</dd>"
        + f"<dt>Публичный адрес</dt><dd class=\"mono\">{_e(info['public_url'] or 'не задан')}</dd>"
        + f"<dt>Лимит исходников</dt><dd>{_e(format_size(limits['source_bytes']))}</dd>"
        + f"<dt>Лимит распаковки</dt><dd>{_e(format_size(limits['unpacked_bytes']))}</dd>"
        + f"<dt>Лимит результата</dt><dd>{_e(format_size(limits['result_bytes']))}</dd>"
        + f"<dt>Файлов в архиве</dt><dd>не больше {_e(limits['max_files'])}</dd>"
        + f"<dt>Сценарии сборки</dt><dd>{'разрешены' if info['allow_scripts'] else 'запрещены'}"
        + f" (лимит {_e(format_duration(info['script_timeout']))}, память {_e(format_size(limits['script_memory_bytes']))})</dd>"
        + "</dl></section>"
        + "</div></main>"
        + _footer(info["version"])
    )
    return _document("ARC Builder", body, refresh=5 if active else 0)


def render_job(info: dict[str, Any], job: dict[str, Any]) -> str:
    """Карточка задания: состав, результат и журнал."""
    source = job["source"]
    result = job["result"]
    facts = [
        ("Задание", f'<span class="mono">{_e(job["id"])}</span>'),
        ("Сборка в ARC", f'<span class="mono">{_e(job["build_id"])}</span>'),
        (
            "Приложение",
            _e(job["app"]["name"] or "—")
            + (f' <span class="faint mono">{_e(job["app"]["slug"])}</span>' if job["app"]["slug"] else ""),
        ),
        ("Версия", f'<span class="mono">{_e(job["version"])}</span>'),
        ("Статус", _status(job["status"])),
        ("Рецепт", _e(job["recipe"] or "—")),
        ("Создано (UTC)", _e(_short_time(job["created_at"]))),
        ("Длительность", _e(format_duration(job["duration_seconds"]))),
        (
            "Исходники",
            f'{_e(source["filename"] or "—")} · {_e(format_size(source["size"]))}'
            + (f'<div class="faint mono">{_e(source["sha256"])}</div>' if source["sha256"] else ""),
        ),
        (
            "Результат",
            f'{_e(result["filename"] or "—")} · {_e(format_size(result["size"]))}'
            + (f'<div class="faint mono">{_e(result["sha256"])}</div>' if result["sha256"] else ""),
        ),
    ]
    if job["run_url"]:
        facts.append(("Страница задания", f'<span class="mono">{_e(job["run_url"])}</span>'))
    rows = "".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in facts)
    notice = f'<div class="notice">{_e(job["message"])}</div>' if job["message"] else ""
    log = "\n".join(job["log"]) or "Журнал пуст."
    body = (
        _header(info["version"], info["uptime"])
        + '<main><div class="wrap">'
        + '<a class="back" href="/">← Все задания</a>'
        + f'<section class="panel"><div class="head"><h1>{_e(job["app"]["name"] or "Задание")} '
        + f'<span class="mono">{_e(job["version"])}</span></h1>{_status(job["status"])}</div>'
        + notice
        + f'<dl class="facts">{rows}</dl></section>'
        + f'<section class="panel"><div class="head"><h2>Журнал</h2></div><pre>{_e(log)}</pre></section>'
        + "</div></main>"
        + _footer(info["version"])
    )
    title = f"Задание {job['id']} — ARC Builder"
    return _document(title, body, refresh=5 if job["status"] in ACTIVE_STATUSES else 0)


def render_message(status: int, message: str) -> str:
    """Короткая страница с ошибкой."""
    titles = {401: "Требуется пароль", 404: "Страница не найдена", 405: "Метод не поддерживается"}
    title = titles.get(status, "Ошибка")
    body = (
        '<main><div class="wrap"><section class="panel">'
        f'<h1>{_e(title)}</h1><p class="muted">{_e(message)}</p>'
        '<p><a href="/">На главную</a></p></section></div></main>'
    )
    return _document(f"{title} — ARC Builder", body)
