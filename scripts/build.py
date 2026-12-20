#!/usr/bin/env python3
"""Сборка исследования: лог бота -> агрегаты -> отчёты. Метод описан в PLAN.md.

Полная сборка: LOG_CSV=<путь к логу> python3 scripts/build.py
Только отчёты из готовых таблиц, без лога: python3 scripts/build.py --reports-only
"""
import argparse
import csv
import html
import math
import os
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "reports"

USECOLS = ("date", "location", "action", "message_delivered", "status",
           "contact_type", "direction", "recruiter_url")
ACTIONS = {"message", "connect", "reply", "talk", "pending", "closed", "outcome_call",
           "outcome_interview", "outcome_offer", "outcome_rejected", "—"}
TYPES = {"referral": "коллеги", "hr": "HR", "recruiter": "рекрутеры"}
DIRECTIONS = {"ba": "BA", "pm": "PM"}
CITIES = {"Dubai": "Dubai", "Abu Dhabi": "Abu Dhabi", "Abu Dhabi Emirate": "Abu Dhabi"}
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
EMPTY, OTHER, HIDDEN = "не записано", "прочее", "скрыто"
MIN_GROUP = 5
LESS = f"меньше {MIN_GROUP}"
SWITCH_DAY = "2026-12-18"  # день, когда правила humanizer попали в код бота
TABLES = ("overview.csv", "by_contact_type.csv", "by_direction.csv", "by_city.csv",
          "by_weekday.csv", "before_after.csv", "data_quality.csv")
GROUP_HEADER = ["group", "letters", "replies", "reply_pct", "ci_low_pct", "ci_high_pct", "talks"]


def stop(check, count=None):
    """Останавливает сборку. Содержимое строк в сообщение не попадает."""
    sys.exit(f"Сборка остановлена: {check}" + (f" (строк: {count})" if count is not None else ""))


# ---------- чтение и проверки ----------

def read_log():
    """Строки лога только с колонками USECOLS; ссылка сразу заменена номером человека."""
    path = os.environ.get("LOG_CSV")
    if not path:
        stop("не задана переменная окружения LOG_CSV")
    path = Path(path).expanduser()
    if not path.is_file():
        stop("файл из LOG_CSV не найден")
    rows, numbers = [], {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in USECOLS if c not in (reader.fieldnames or [])]
        if missing:
            stop("в логе нет колонок " + ", ".join(missing))
        for raw in reader:
            row = {c: (raw[c] or "").strip() for c in USECOLS}
            url = row.pop("recruiter_url")
            row["person"] = None if url in ("", "—") else numbers.setdefault(url, len(numbers))
            rows.append(row)
    return rows


def check_rows(rows):
    def count(test):
        return sum(1 for r in rows if test(r))

    def forbid(name, test):
        n = count(test)
        if n:
            stop(name, n)

    forbid("неизвестное значение action", lambda r: r["action"] not in ACTIONS)
    forbid("неизвестное значение contact_type",
           lambda r: r["contact_type"] and r["contact_type"] not in TYPES)
    forbid("неизвестное значение direction",
           lambda r: r["direction"] and r["direction"] not in DIRECTIONS)
    forbid("message_delivered = да, но action не message",
           lambda r: r["message_delivered"] == "да" and r["action"] != "message")
    for mark, name, test in (
            ("✅", "писем", lambda r: r["message_delivered"] == "да"),
            ("💬 Ответил", "ответов", lambda r: r["action"] == "reply"),
            ("💬 Был разговор", "разговоров", lambda r: r["action"] == "talk")):
        diff = abs(count(lambda r: r["status"].startswith(mark)) - count(test))
        if diff:
            stop(f"status расходится с числом {name}", diff)
    forbid("письмо или отметка ответа без ключа человека",
           lambda r: r["person"] is None and
           (r["message_delivered"] == "да" or r["action"] in ("reply", "talk")))


# ---------- люди ----------

def city_of(location):
    if location in ("", "—"):
        return EMPTY
    return CITIES.get(location.split(",")[0].split("(")[0].strip(), OTHER)


def build_letters(rows):
    """Одна запись на человека, получившего письмо."""
    people = {}
    for row in rows:
        if row["person"] is not None:
            people.setdefault(row["person"], []).append(row)
    letters, orphans = [], 0
    for history in people.values():
        marks = [r["action"] for r in history if r["action"] in ("reply", "talk")]
        first = next((i for i, r in enumerate(history) if r["message_delivered"] == "да"), None)
        if first is None:
            orphans += bool(marks)
            continue
        city = city_of(history[first]["location"])
        if city == EMPTY:
            earlier = [city_of(r["location"]) for r in history[:first]
                       if r["action"] in ("connect", "pending")]
            city = next((c for c in reversed(earlier) if c != EMPTY), EMPTY)

        def last(field, names):
            value = next((r[field] for r in reversed(history) if r[field]), "")
            return names.get(value, EMPTY)

        day = history[first]["date"]
        letters.append({
            "date": day, "city": city, "weekday": WEEKDAYS[date.fromisoformat(day).weekday()],
            "type": last("contact_type", TYPES), "direction": last("direction", DIRECTIONS),
            "mark": marks[-1] if marks else ""})
    if orphans:
        stop("отметка ответа у человека без письма", orphans)
    if not letters:
        stop("в логе нет доставленных писем")
    return letters


# ---------- агрегаты ----------

def wilson(k, n, z=1.959964):
    p, d = k / n, 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, mid - half), min(1.0, mid + half)


def rates(k, n):
    low, high = wilson(k, n)
    return [f"{100 * x:.1f}" for x in (k / n, low, high)]


def merge_small(sizes):
    """{группа: куда вошла}. Группы меньше порога и добор к «прочему» — PLAN.md, 4.6."""
    target = {g: OTHER if n < MIN_GROUP else g for g, n in sizes.items()}

    def other():
        return sum(n for g, n in sizes.items() if target[g] == OTHER)

    while 0 < other() < MIN_GROUP:
        rest = [g for g in sizes if target[g] != OTHER]
        if not rest:
            break
        target[min(rest, key=lambda g: (sizes[g], g))] = OTHER
    return target


def breakdown(letters, field, order):
    """(строки таблицы, можно ли публиковать точное число пустых)."""
    sizes = Counter(x[field] for x in letters)
    target = merge_small(sizes)
    rows = []
    for group in [g for g in order if g not in (OTHER, EMPTY)] + [OTHER, EMPTY]:
        part = [x for x in letters if target[x[field]] == group]
        if part:
            n = len(part)
            k = sum(x["mark"] == "reply" for x in part)
            rows.append([group, n, k, *rates(k, n), sum(x["mark"] == "talk" for x in part)])
    for i, name, total in ((1, "писем", len(letters)),
                           (2, "ответов", sum(x["mark"] == "reply" for x in letters)),
                           (6, "разговоров", sum(x["mark"] == "talk" for x in letters))):
        if sum(r[i] for r in rows) != total:
            stop(f"сумма {name} в разрезе {field} не равна общему числу")
    return rows, target.get(EMPTY, EMPTY) == EMPTY


def masked(n):
    return LESS if 0 < n < MIN_GROUP else n


def write_table(name, header, rows):
    with open(PROCESSED / name, "w", encoding="utf-8", newline="") as f:
        csv.writer(f, lineterminator="\n").writerows([header, *rows])
    print(f"  data/processed/{name}: строк {len(rows)}")


def write_tables(rows, letters):
    n = len(letters)
    k = sum(x["mark"] == "reply" for x in letters)
    pct, low, high = rates(k, n)
    write_table("overview.csv", ["metric", "value"], [
        ["period_start", min(r["date"] for r in rows)],
        ["period_end", max(r["date"] for r in rows)],
        ["letters", n], ["replies", k], ["reply_pct", pct],
        ["ci_low_pct", low], ["ci_high_pct", high],
        ["talks", sum(x["mark"] == "talk" for x in letters)],
        ["invited_people", len({r["person"] for r in rows
                                if r["action"] == "connect" and r["person"] is not None})]])
    quality = []
    for field, name, order in (("type", "by_contact_type.csv", TYPES.values()),
                               ("direction", "by_direction.csv", DIRECTIONS.values()),
                               ("city", "by_city.csv", ("Dubai", "Abu Dhabi")),
                               ("weekday", "by_weekday.csv", WEEKDAYS)):
        table, open_empty = breakdown(letters, field, order)
        write_table(name, GROUP_HEADER, table)
        if field != "weekday":
            empty = sum(x[field] == EMPTY for x in letters)
            quality.append([f"letters_without_{field}", masked(empty) if open_empty else HIDDEN])
    after = sum(x["date"] >= SWITCH_DAY for x in letters)
    small = after < MIN_GROUP
    write_table("before_after.csv", ["period", "letters"], [
        ["до 17.12.2026 включительно", f"не меньше {n - MIN_GROUP + 1}" if small else n - after],
        ["с 18.12.2026 (день перехода и после)", LESS if small else after]])
    quality.append(["unconfirmed_sends", masked(sum(
        r["action"] == "message" and r["message_delivered"] != "да" for r in rows))])
    write_table("data_quality.csv", ["metric", "value"], quality)


# ---------- отчёты ----------

def load(name):
    with open(PROCESSED / name, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def ru(value):
    return str(value).replace(".", ",")


def ru_date(iso):
    return ".".join(reversed(iso.split("-")))


STYLE = """
  :root { color-scheme: light dark; --fg:#1d1d1f; --muted:#62626a; --line:#e3e3e8; --bg:#fff;
          --soft:#f6f6f8; --mark:#257de0; --range:#9dc8f7; }
  @media (prefers-color-scheme: dark) {
    :root { --fg:#ececf0; --muted:#a1a1a8; --line:#33333a; --bg:#151518; --soft:#1e1e23;
            --mark:#338ced; --range:#1757ac; }
  }
  body { font: 15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         color:var(--fg); background:var(--bg); max-width:960px; margin:40px auto; padding:0 20px; }
  h1 { font-size:26px; line-height:1.25; margin-bottom:4px; }
  h2 { font-size:19px; margin-top:40px; border-bottom:1px solid var(--line); padding-bottom:6px; }
  p.lead, .note { color:var(--muted); }
  p.lead { margin-top:0; }
  .note { font-size:13.5px; }
  .scroll { overflow-x:auto; }
  table { width:100%; border-collapse:collapse; margin:12px 0 8px; }
  th, td { text-align:left; vertical-align:top; padding:8px 10px; border-bottom:1px solid var(--line); }
  th { font-size:13px; color:var(--muted); font-weight:600; }
  .box { background:var(--soft); border:1px solid var(--line); border-radius:8px; padding:4px 16px; }
  code { font-family:ui-monospace, Menlo, monospace; font-size:13px; background:var(--soft);
         padding:1px 4px; border-radius:4px; }
"""
REPORT_STYLE = """
  .num { text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }
  .scroll td:first-child { white-space:nowrap; }
  .plot { width:34%; min-width:180px; }
  .track { position:relative; height:22px; }
  .track i { position:absolute; display:block; }
  .avg { top:-8px; bottom:-8px; border-left:1.5px dashed var(--muted); }
  .ci { top:8px; height:6px; border-radius:3px; background:var(--range); }
  .dot { top:5px; width:12px; height:12px; margin-left:-6px; border-radius:50%;
         background:var(--mark); box-shadow:0 0 0 2px var(--bg); }
  .scale { display:flex; justify-content:space-between; font-weight:400; }
"""


def page(title, style, body):
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>{style}</style>
</head>
<body>
{body}
</body>
</html>
"""


def rate_table(rows, caption, average, top):
    body = []
    for r in rows:
        low, high, pct = (float(r[c]) for c in ("ci_low_pct", "ci_high_pct", "reply_pct"))
        label = f"доля {ru(r['reply_pct'])}%, интервал от {ru(r['ci_low_pct'])} до {ru(r['ci_high_pct'])}%"
        body.append(f"""<tr><td>{html.escape(r['group'])}</td>
  <td class="num">{r['replies']} из {r['letters']} ({ru(r['reply_pct'])}%)</td>
  <td class="plot"><div class="track" role="img" aria-label="{label}" title="{label}">
    <i class="avg" style="left:{100 * average / top:.2f}%"></i>
    <i class="ci" style="left:{100 * low / top:.2f}%;width:{100 * (high - low) / top:.2f}%"></i>
    <i class="dot" style="left:{100 * pct / top:.2f}%"></i></div></td>
  <td class="num">{ru(r['ci_low_pct'])}–{ru(r['ci_high_pct'])}%</td>
  <td class="num">{r['talks']}</td></tr>""")
    return f"""<div class="scroll"><table>
<tr><th>{caption}</th><th class="num">Ответили</th>
  <th class="plot"><span class="scale"><span>0%</span><span>{top // 2}%</span><span>{top}%</span></span></th>
  <th class="num">95% интервал</th><th class="num">Разговоры</th></tr>
{chr(10).join(body)}
</table></div>"""


def build_report():
    o = {r["metric"]: r["value"] for r in load("overview.csv")}
    q = {r["metric"]: r["value"] for r in load("data_quality.csv")}
    periods = load("before_after.csv")
    tables = {f: load(f"by_{f}.csv") for f in ("contact_type", "direction", "city", "weekday")}
    everything = [r for t in tables.values() for r in t]
    average = float(o["reply_pct"])
    top = 20 * math.ceil(max(float(r["ci_high_pct"]) for r in everything) / 20)
    outside = [r["group"] for r in everything
               if not float(r["ci_low_pct"]) <= average <= float(r["ci_high_pct"])]
    verdict = ("Интервал каждой группы включает общую долю, поэтому уверенно сказать, что "
               "какая-то группа отвечает чаще или реже остальных, по этим данным нельзя."
               if not outside else
               "Общая доля не попадает в интервал у групп: " + html.escape(", ".join(outside)) +
               ". Разрезов много, поэтому это повод проверить на новых письмах, а не вывод.")

    def talk_listing(field):
        return ", ".join(f"{html.escape(r['group'])} {r['talks']} из {r['letters']}"
                         for r in tables[field])

    period_rows = "\n".join(f"<tr><td>{html.escape(r['period'])}</td>"
                            f"<td class=\"num\">{html.escape(r['letters'])}</td></tr>" for r in periods)
    body = f"""
<h1>Кто отвечает на письма linkedin-bot</h1>
<p class="lead">Воронка откликов, лог с {ru_date(o['period_start'])} по {ru_date(o['period_end'])}.
Единица счёта: человек, получивший письмо.</p>

<div class="box">
<p><b>Ответили {o['replies']} из {o['letters']} ({ru(o['reply_pct'])}%)</b>, 95% интервал от
{ru(o['ci_low_pct'])} до {ru(o['ci_high_pct'])}%. Ещё с {o['talks']} адресатами был разговор, но сам
ответ бот не видел, поэтому настоящая доля скорее выше.</p>
<p>{verdict}</p>
<p>Влияние правил humanizer оценить пока нельзя: писем с 18.12.2026 {html.escape(periods[1]['letters'])}.</p>
</div>

<h2>Воронка</h2>
<table>
<tr><th>Этап</th><th class="num">Людей</th></tr>
<tr><td>Получили письмо</td><td class="num">{o['letters']}</td></tr>
<tr><td>Ответили</td><td class="num">{o['replies']} из {o['letters']} ({ru(o['reply_pct'])}%)</td></tr>
<tr><td>Разговор без видимого ответа</td><td class="num">{o['talks']}</td></tr>
</table>
<p class="note">Справочно: приглашение в контакты отправлено {o['invited_people']} людям. Это не первый
этап воронки: часть писем ушла без приглашения, поэтому конверсия из приглашения в письмо не считается.</p>

<h2>Как читать таблицы</h2>
<p>Точка показывает долю ответивших, полоса вокруг неё 95% интервал Уилсона, пунктир общую долю
{ru(o['reply_pct'])}%. Чем меньше группа, тем длиннее полоса. «Разговоры» в долю не входят.</p>

<h2>Тип адресата</h2>
{rate_table(tables['contact_type'], 'Тип', average, top)}
<p>Разговоры без видимого ответа: {talk_listing('contact_type')}.
Распределены они неравномерно, поэтому и недоучёт ответов у групп может быть разным.</p>

<h2>Направление</h2>
{rate_table(tables['direction'], 'Направление', average, top)}
<p class="note">Тип адресата бот пишет с 18.09.2026, направление с 24.09.2026. «Не записано» в обеих
таблицах это в основном ранние письма, а не особая категория людей.</p>

<h2>Город вакансии</h2>
{rate_table(tables['city'], 'Город', average, top)}
<p class="note">«Прочее»: другие города, а также вакансии, где указана только страна или регион. У писем
после принятого приглашения город взят из самого приглашения.</p>

<h2>День недели отправки</h2>
{rate_table(tables['weekday'], 'День', average, top)}
<p class="note">День зависит от того, когда владелец запускал бота, поэтому он смешан с другими
признаками письма.</p>

<h2>До и после правил humanizer</h2>
<table>
<tr><th>Период</th><th class="num">Писем</th></tr>
{period_rows}
</table>
<p>Доли по периодам не показаны намеренно: вторая группа слишком мала, и ответы на свежие письма ещё
могут прийти. К вопросу стоит вернуться, когда после 18.12.2026 наберётся несколько десятков писем.</p>

<h2>Ограничения</h2>
<ul>
<li>Писем {o['letters']}, ответов {o['replies']}. Один ответ заметно двигает долю группы.</li>
<li>Бот начал отмечать ответы 15.11.2026 и видит только последнее сообщение переписки. Адресатов с
одинаковыми именами он не отмечает.</li>
<li>Признаки связаны между собой и со временем отправки. Пересечения не считались из-за малых чисел,
поэтому разницу по одному признаку может создавать другой.</li>
<li>Писем без типа адресата: {q['letters_without_type']}, без направления:
{q['letters_without_direction']}, без города: {q['letters_without_city']}. Неподтверждённых отправок:
{q['unconfirmed_sends']}.</li>
<li>Группы меньше {MIN_GROUP} писем объединены в «прочее».</li>
</ul>

<h2>Данные</h2>
<p class="note">Все числа взяты из таблиц <code>data/processed/</code>. Имён, ссылок, компаний и текстов
писем в исследовании нет. Метод описан в <code>PLAN.md</code>.</p>
"""
    (REPORTS / "report.html").write_text(
        page("Воронка откликов linkedin-bot", STYLE + REPORT_STYLE, body), encoding="utf-8")
    print("  reports/report.html")


# Составлено вручную: только то, что действительно применялось в этом исследовании.
HARNESS = """
<h1>Харнесс исследования воронки</h1>
<p class="lead">Что из инструментов Claude Code реально работает на это исследование: что делает и зачем.
Неиспользуемые skills, MCP-серверы и субагенты сюда не входят. Состояние на 20.12.2026.</p>

<div class="box">
<p><b>Коротко.</b> Работу держат три вещи: памятка <code>CLAUDE.md</code> с порядком и правилами данных,
субагент <b>plan-reviewer</b>, который проверяет план до кода, и «ок» владельца перед сборкой. Из skills
применён <b>dataviz</b>, из MCP-серверов <b>Playwright</b>.</p>
</div>

<h2>Файлы в репозитории</h2>
<div class="scroll"><table>
<tr><th>Файл</th><th>Что делает</th><th>Зачем</th></tr>
<tr><td><code>CLAUDE.md</code></td><td>Порядок работы, правила данных, команда сборки, проверка перед
«готово».</td><td>Каждая новая сессия знает, что лог нельзя печатать и копировать, а код идёт после
плана.</td></tr>
<tr><td><code>.gitignore</code></td><td>Не пускает в git лог, сырые данные и локальные настройки.</td>
<td>Чужие личные данные не попадут в историю по ошибке.</td></tr>
<tr><td><code>PLAN.md</code></td><td>Вопрос, колонки, метод, список публикуемого, ограничения.</td>
<td>Сборка делает только то, что записано и согласовано.</td></tr>
<tr><td><code>PLAN_REVIEW.md</code></td><td>Замечания ревьюера и строка <code>APPROVED</code>.</td>
<td>Видно, что план проверен до кода.</td></tr>
</table></div>

<h2>Субагент</h2>
<div class="scroll"><table>
<tr><th>Субагент</th><th>Что делает</th><th>Что дал</th></tr>
<tr><td><code>plan-reviewer</code></td><td>Читает план и код бота, пишет только в
<code>PLAN_REVIEW.md</code>. Права: Read, Grep, Glob, Write. Лог не открывает.</td>
<td>Пять раундов. Нашёл, что доли по типу нельзя считать без связи строк, что проверки остановили бы
сборку на обычных строках и почему у писем после приглашения нет города.</td></tr>
</table></div>

<h2>Skills</h2>
<div class="scroll"><table>
<tr><th>Skill</th><th>Что делает</th><th>Как применён</th></tr>
<tr><td><code>dataviz</code></td><td>Правила для графиков: форма, цвет, подписи, тёмная тема.</td>
<td>Доли в отчёте показаны точкой с интервалом рядом с числами, цвета взяты из его палитры.</td></tr>
</table></div>

<h2>MCP-серверы</h2>
<div class="scroll"><table>
<tr><th>Сервер</th><th>Что делает</th><th>Как применён</th></tr>
<tr><td><code>playwright</code></td><td>Открывает страницу в браузере и читает её содержимое.</td>
<td>Отчёт открыт после сборки, числа на странице сверены с таблицами.</td></tr>
</table></div>

<h2>Решения владельца</h2>
<div class="scroll"><table>
<tr><th>Решение</th><th>Что изменило</th></tr>
<tr><td>Ссылка на профиль как ключ</td><td>Разрешена только для связи строк в памяти. Без неё ответы
нельзя отнести к городу и дню отправки.</td></tr>
<tr><td>«Ок» на план</td><td>Только после него появился код сборки.</td></tr>
</table></div>

<h2>Из чего состоит сборка</h2>
<p class="note">Не инструменты агента, а то, что работает при запуске.</p>
<div class="scroll"><table>
<tr><th>Компонент</th><th>Что делает</th><th>Зачем</th></tr>
<tr><td><code>scripts/build.py</code></td><td>Читает лог по пути из <code>LOG_CSV</code>, пишет агрегаты
и оба отчёта.</td><td>Всё пересобирается одной командой.</td></tr>
<tr><td>Python без библиотек</td><td>Модуль <code>csv</code>, от строки остаются только разрешённые
колонки.</td><td>Ничего не нужно устанавливать.</td></tr>
<tr><td>Контрольные проверки</td><td>Сверяют статусы, ключи и суммы по группам.</td>
<td>При расхождении сборка останавливается и не печатает содержимое строк.</td></tr>
</table></div>
"""


def write_reports():
    REPORTS.mkdir(parents=True, exist_ok=True)
    build_report()
    (REPORTS / "harness.html").write_text(
        page("Харнесс исследования воронки: что реально работает", STYLE, HARNESS), encoding="utf-8")
    print("  reports/harness.html")


def check_tables():
    missing = [name for name in TABLES if not (PROCESSED / name).is_file()]
    if missing:
        stop("в data/processed/ нет таблиц " + ", ".join(missing) +
             ". Верните их из git или сделайте полную сборку с LOG_CSV")


def main():
    parser = argparse.ArgumentParser(description="Сборка исследования воронки откликов")
    parser.add_argument("--reports-only", action="store_true",
                        help="пересобрать отчёты из data/processed/ без лога")
    if parser.parse_args().reports_only:
        check_tables()
        print("Отчёты из готовых таблиц data/processed/, лог не читается")
        write_reports()
        print("Готово")
        return
    rows = read_log()
    check_rows(rows)
    letters = build_letters(rows)
    PROCESSED.mkdir(parents=True, exist_ok=True)
    print(f"Прочитано строк лога: {len(rows)}, проверки пройдены")
    write_tables(rows, letters)
    write_reports()
    print("Готово")


if __name__ == "__main__":
    main()
