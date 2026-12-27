"""Build a validated #708 report in memory, independent of delivery."""

import math
import re
from collections import Counter
from datetime import date, timedelta
from statistics import median

import numpy as np

from healthcheck.web.saved_patterns import parse_report

from .model import Data, group, ranks, shift


def fmt(v, n=1, sign=False):
    return (
        format(v, ("+" if sign else "") + f",.{n}f")
        .replace(",", " ")
        .replace(".", ",")
        .replace("-", "−")
    )


def minute(x):
    return math.floor(x * 60 + 0.5)


def hm(x):
    h, m = divmod(minute(x), 60)
    return f"{h:02d}:{m:02d}" if h >= 0 else f"{h + 24:02d}:{m:02d}"


def duration(x):
    h, m = divmod(minute(x), 60)
    return f"{h} ч {m:02d} мин"


def dt(d):
    return d.strftime("%d.%m.%Y")


def table(lines, headers, rows):
    lines.extend(["", "| " + " | ".join(headers) + " |", "|:---|" + "---:|" * (len(headers) - 1)])
    lines.extend("| " + " | ".join(map(str, row)) + " |" for row in rows)
    lines.append("")


def _sample(days, key, last, size):
    return [
        row[key] for i in range(size)
        if key in (row := days.get(str(last - timedelta(days=i)), {}))
    ]


def personal_ranges(days, end, lines):
    """Never include the report week in either reference window."""
    stop = end - timedelta(days=7)
    lines += [
        "## Личные ориентиры Garmin",
        f"За 28 дней берём период с {dt(stop - timedelta(days=27))} по {dt(stop)}, "
        f"за 90 дней — с {dt(stop - timedelta(days=89))} по {dt(stop)}.",
        "Сравниваем медиану недели с медианой каждого периода. "
        "Диапазон охватывает центральные 50% наблюдений. В скобках — число дней с данными. "
        "Утренний заряд показывает оценку часов при пробуждении. "
        "Для оценки самочувствия в течение дня нужны отдельные наблюдения.",
    ]
    rows = []
    for key, label, display in (
        ("wake", "Утренний заряд, баллы", fmt),
        ("sleep", "Сон", duration),
        ("hrv", "Ночной HRV, мс", fmt),
    ):
        week = _sample(days, key, end, 7)
        current = median(week) if len(week) >= 4 else None
        value = display(current) if current is not None else "—"
        for size in (28, 90):
            prior = _sample(days, key, stop, size)
            typical = band = diff = "—"
            if len(prior) > size // 2:
                low, mid, high = np.percentile(prior, [25, 50, 75], method="linear")
                typical = display(mid)
                band = f"{display(low)} – {display(high)}"
                if current is not None:
                    if key == "sleep":
                        diff = fmt(minute(current) - minute(mid), 0, True) + " мин"
                    else:
                        diff = fmt(current - mid, sign=True)
            rows.append([
                f"{label} · {size} дней", f"{value} ({len(week)}/7)",
                f"{typical} ({len(prior)}/{size})", band, diff,
            ])
    table(lines, ["Показатель", "Неделя", "Ориентир", "Обычный диапазон", "Разница"], rows)


def rank_link(a, b):
    ok = np.isfinite(a) & np.isfinite(b)
    a, b = a[ok], b[ok]
    if len(a) < 12 or np.ptp(a) == 0 or np.ptp(b) == 0:
        return None
    return float(np.corrcoef(ranks(a), ranks(b))[0, 1])


def direction(a, b):
    x, y = np.diff(a), np.diff(b)
    ok = np.isfinite(x) & np.isfinite(y)
    moving = ok & (x != 0) & (y != 0)
    return (
        int(np.sum(moving & (np.sign(x) == np.sign(y)))),
        int(moving.sum()),
        int((ok & ~moving).sum()),
        int((~ok).sum()),
    )


def stability(rows):
    valid = [r for r in rows if r]
    if not rows[0]:
        return "мало данных"
    signs = {1 if r["lo"] > 0 else -1 for r in valid if r["lo"] > 0 or r["hi"] < 0}
    if len(signs) > 1:
        return "противоречиво"
    if len(valid) == len(rows) and signs and all(r["lo"] > 0 or r["hi"] < 0 for r in valid):
        return "устойчиво"
    return "предварительно"


def estimate(r):
    if not r:
        return "—"
    return f"{fmt(r['b'], 1, True)} [{fmt(r['lo'])} … {fmt(r['hi'])}] · {r['1'][0]}/{r['0'][0]}"


def contrasts(data, lines):
    m = data.x
    duration, bed = m["sleep"], m["bed"]
    good = (duration >= 3) & (duration <= 12) & (bed >= -4) & (bed < 5)
    both = np.isfinite(shift(m["hrv"], 1)) & np.isfinite(shift(m["hrv"], 2))
    specs = []
    for title, x, other, outcomes in [
        ("С 01:00 против времени до полуночи", group(bed, 0, 1), "sleep", ["hrv", "rest", "wake"]),
        ("От 8 ч против менее 6,5 ч", group(duration, 6.5, 8), "bed", ["hrv", "wake", "steps"]),
    ]:
        for outcome in outcomes:
            specs.append((title, x, outcome, 0, [other, ("hrv", -1), ("kcal", -1)], good))
    intense = group(m["vig"], 5, 45)
    for title, y, d in [
        ("Первая ночь", "hrv", 1),
        ("Вторая ночь", "hrv", 2),
        ("Следующая ночь", "sleep", 1),
        ("Следующее утро", "rest", 1),
    ]:
        specs.append((title, intense, y, d, ["hrv", "steps"], both))
    specs.append(
        (
            "Первая ночь с учётом сна",
            intense,
            "hrv",
            1,
            ["hrv", "steps", ("sleep", 1), ("bed", 1)],
            both,
        )
    )
    for key, other, label in [("tennis", "bike", "Теннис"), ("bike", "tennis", "Велосипед")]:
        sport = (m[key] == 1) & (m[other] == 0)
        reference = m["sport"] == 0
        for y in ("hrv", "rest", "wake"):
            specs.append((label, m["sport"], y, 1, ["hrv"], sport | reference))
        if np.isfinite(m["google_sport"]).any():
            specs.append(
                (
                    label + " с проверкой Google",
                    m["sport"],
                    "hrv",
                    1,
                    ["hrv"],
                    sport | (reference & (m["google_sport"] != 1)),
                )
            )
    specs.extend(
        [
            (
                "От 800 против менее 500 ккал при 10–15 тыс. шагов",
                group(m["kcal"], 500, 800),
                "hrv",
                1,
                ["hrv", "steps"],
                (m["steps"] >= 10000) & (m["steps"] < 15000),
            ),
            (
                "От 15 против менее 10 тыс. шагов",
                group(m["steps"], 10000, 15000),
                "hrv",
                1,
                ["hrv", "kcal", "vig"],
                True,
            ),
        ]
    )
    measures = {
        "hrv": "HRV, мс",
        "rest": "пульс покоя, уд/мин",
        "wake": "заряд утром, баллы",
        "steps": "шаги",
        "sleep": "сон, ч",
    }
    lines += [
        "## Повторяемость сравнений",
        "В ячейке — разница с поправками, ориентировочный 95%-й интервал и число наблюдений "
        "в первой и второй группах. Прочерк означает нехватку данных или вариации.",
        "Устойчивое направление требует интервалов по одну сторону нуля во всех пяти окнах. "
        "Значимые противоположные направления помечены как противоречивые. "
        "Остальные оценки предварительные. Окна пересекаются.",
        "Сон сопоставлен по дате пробуждения с поправкой на длительность или время засыпания, "
        "HRV и активные ккал накануне. Отобраны ночи от 3 до 12 часов с началом с 20:00 "
        "до 04:59. Интенсивность от 45 минут сравнивается с 0–4 минутами при известных "
        "обеих следующих ночах HRV, с учётом шагов и исходного HRV.",
        "Спорт сравнивается с днями без записи спорта Garmin с учётом исходного HRV. "
        "Исключены ходьба, дыхательные упражнения и сочетание обоих видов. "
        "Проверка Google дополнительно убирает из группы сравнения дни с занятиями помимо "
        "ходьбы. Отсутствие записи не доказывает отсутствие занятия.",
    ]
    rows = []
    windows = [
        (0, data.n),
        (0, data.n // 2),
        (data.n // 2, data.n),
        (max(0, data.n - 180), data.n),
        (max(0, data.n - 90), data.n),
    ]
    for title, x, y, lag, controls, mask in specs:
        estimates = []
        for i, (a, b) in enumerate(windows):
            left = min([0] + [k[1] for k in controls if isinstance(k, tuple)])
            right = 2 if mask is both else lag
            ok = mask & (data.t + left >= a) & (data.t + right < b)
            estimates.append(
                None
                if (i >= 3 and data.n < (180 if i == 3 else 90))
                else data.calc(x, y, lag, controls, ok)
            )
        if estimates[0]:
            rows.append(
                [title + " · " + measures[y], stability(estimates), *map(estimate, estimates)]
            )
    if rows:
        table(
            lines,
            [
                "Сравнение",
                "Оценка",
                "Вся история",
                "Первая половина",
                "Вторая половина",
                "180 дней",
                "90 дней",
            ],
            rows,
        )
    if len(rows) < len(specs):
        lines.append(f"Недостаточно сопоставимых данных для {len(specs) - len(rows)} сравнений.")


def link(a, b):
    r = rank_link(a, b)
    return "—" if r is None else fmt(r, 2, True)


def compare(data, lines):
    m = data.x
    h, g = m["hrv"], m["ghrv"]
    sleep, other = m["sleep"], m["gsleep"]
    shared = np.isfinite(h) & np.isfinite(g)
    agree, changes, ties, gaps = direction(h, g)
    lines += [
        "## Сверка с Google",
        f"Общих дат HRV — {shared.sum()} из {data.n}. Ранговая связь уровней — {link(h, g)}.",
        f"Направление совпало в {agree} из {changes} пар соседних дат с изменениями у обоих. "
        f"Без изменения хотя бы у одного — {ties}. Пропущено пар — {gaps}.",
    ]
    pairs = shared & np.isfinite(sleep) & np.isfinite(other)
    close = np.abs(sleep * 3600 - other * 3600) < 3600 - 1e-6
    rows = []
    for label, mask in [("Все общие ночи", pairs), ("Расхождение менее часа", pairs & close)]:
        months = Counter(data.month[mask])
        rows.append(
            [
                label,
                int(mask.sum()),
                len(months),
                max(months.values(), default=0),
                link(sleep[mask], h[mask]),
                link(other[mask], g[mask]),
            ]
        )
    table(lines, ["Сон и HRV", "Даты", "Месяцы", "Максимум дат за месяц", "Garmin", "Google"], rows)
    lines += [
        "Сон Google учитывается только при явном признаке основного сна. "
        "Связи рассчитаны на общих ночах отдельно для каждого источника.",
        "## Дневная нагрузка и HRV следующей ночи",
    ]
    next_hrv = shift(h, 1)
    table(
        lines,
        ["Показатель Garmin", "Пар", "Спирмен"],
        [
            [label, int((np.isfinite(m[k]) & np.isfinite(next_hrv)).sum()), link(m[k], next_hrv)]
            for k, label in [
                ("steps", "Шаги"),
                ("kcal", "Активные ккал"),
                ("vig", "Высокая интенсивность"),
                ("load", "Нагрузка по занятиям без ходьбы"),
            ]
        ],
    )


def context(data, lines):
    m = data.x
    lines += [
        "## Как сочетаются нагрузка и длина сна",
        "Медиана ночного HRV в мс и число измерений. Нагрузка относится к дню перед сном. "
        "Медиана видна от десяти наблюдений, поправки здесь не применяются.",
    ]
    vig, sleep, hrv = shift(m["vig"], -1), m["sleep"], m["hrv"]
    rows = []
    for label, mask in [
        ("0–4 мин", vig < 5),
        ("5–44 мин", (vig >= 5) & (vig < 45)),
        ("От 45 мин", vig >= 45),
    ]:
        row = [label]
        for band in [sleep < 6.5, (sleep >= 6.5) & (sleep < 7.5), sleep >= 7.5]:
            sample = hrv[mask & band & np.isfinite(hrv)]
            value = fmt(np.median(sample)) if len(sample) >= 10 else "—"
            row.append(f"{value} ({len(sample)})")
        rows.append(row)
    table(
        lines,
        ["Высокая интенсивность", "До 6 ч 30 мин", "6 ч 30 мин – 7 ч 29 мин", "От 7 ч 30 мин"],
        rows,
    )
    end = data.dates[-1]
    rows = []
    for year in range(data.dates[0].year, end.year + 1):
        try:
            stop = end.replace(year=year)
        except ValueError:
            stop = end.replace(year=year, day=28)
        start = stop - timedelta(days=89)
        if start < data.dates[0]:
            continue
        selected = np.array([start <= d <= stop for d in data.dates])
        row = [dt(start) + " – " + dt(stop)]
        for key, convert in [
            ("bed", hm),
            ("up", hm),
            ("sleep", duration),
            ("hrv", fmt),
            ("steps", lambda v: fmt(v, 0)),
        ]:
            sample = m[key][selected & np.isfinite(m[key])]
            row.append(
                (convert(np.median(sample)) if len(sample) >= 60 else "—") + f" ({len(sample)})"
            )
        rows.append(row)
    if rows:
        lines.append("## Медианы за 90 дней в разные годы")
        table(lines, ["Период", "Засыпание", "Подъём", "Сон", "HRV, мс", "Шаги"], rows)


PREVIEW = "Предварительный расчёт. Чтение не завершено"


def _coverage(blocks):
    """Read the existing v1 coverage table, also present in archived reports."""
    header = ("Показатель", "Последняя дата", "Вчера", "7 дней", "Прошлые 7", "28 дней", "90 дней")
    tables = [b.rows for b in blocks if b.kind == "table" and b.rows[0] == header]
    if len(tables) != 1:
        raise ValueError("missing or ambiguous coverage")
    result = {}
    for label, _, *cells in tables[0][1:]:
        if label in result:
            raise ValueError("duplicate coverage")
        counts = []
        for cell, size in zip(cells, (1, 7, 7, 28, 90), strict=True):
            match = re.search(rf"\(([0-9]+)/{size}\)$", cell)
            if not match or int(match[1]) > size:
                raise ValueError("invalid coverage")
            counts.append(int(match[1]))
        result[label] = counts
    return result


def replace_block(current, report, end):
    """Pure preview. Reject ambiguous, damaged or newer content, preserve manual bytes."""
    candidate = parse_report(report, end)
    if any(block.text == PREVIEW for block in candidate):
        raise ValueError("incomplete read")
    prefix = b"<!-- healthcheck-patterns-v1 "
    suffix = b"<!-- /healthcheck-patterns-v1 -->"
    if current.count(prefix) != 1 or current.count(suffix) != 1:
        raise ValueError("ambiguous report")
    start = current.index(prefix)
    stop = current.index(suffix) + len(suffix)
    previous = current[start:stop]
    day = date.fromisoformat(previous[len(prefix) : len(prefix) + 10].decode())
    saved = parse_report(previous, day)
    if day > end:
        raise ValueError("newer report")
    new = _coverage(candidate)
    for metric, old in _coverage(saved).items():
        # Compare like windows only. Real gaps in a different week are legitimate.
        if metric not in new or (day == end and any(
            a < b for a, b in zip(new[metric], old, strict=True)
        )):
            raise ValueError("coverage regression")
    return current[:start] + report.rstrip(b"\n") + current[stop:]


def render(history, end):
    days = {k: v for k, v in history.days.items() if v and k <= str(end)}
    specs = [
        ("sleep", "Garmin · сон", duration),
        ("bed", "Garmin · засыпание", hm),
        ("hrv", "Garmin · ночной HRV, мс", fmt),
        ("rest", "Garmin · пульс покоя, уд/мин", fmt),
        ("wake", "Garmin · заряд утром", fmt),
        ("steps", "Garmin · шаги", lambda v: fmt(v, 0)),
        ("vig", "Garmin · высокая интенсивность, мин", fmt),
        ("kcal", "Garmin · активные ккал", fmt),
        ("ghrv", "Google · HRV, мс", fmt),
        ("gsleep", "Google · основной сон", duration),
    ]
    reportable = {key for key, _, _ in specs}
    last = max((d for d, v in days.items() if reportable.intersection(v)), default=None)
    if last is None:
        raise ValueError("no reportable measurements")
    days.setdefault(str(end), {})
    lines = [
        f"<!-- healthcheck-patterns-v1 {end} -->",
        "# Сон, нагрузка и восстановление",
        f"## Неделя {dt(end - timedelta(days=6))} – {dt(end)}",
    ]
    if history.read_issues:
        lines += [
            "## " + PREVIEW,
            "Не удалось проверить " + ", ".join(sorted(history.read_issues)) + ". "
            "Сравнения по всей истории пропущены. Повтори расчёт перед заменой отчёта.",
        ]
    yesterday = len(reportable.intersection(days[str(end)]))
    lines += [
        f"Последняя дата с данными — {dt(date.fromisoformat(last))}. "
        + (f"Есть данные за вчера. Показателей с записью — {yesterday} из {len(specs)}."
           if yesterday else "Данные отстают от даты отчёта."),
        "Личные медианы за завершённые дни. Ориентиры за 28 и 90 дней заканчиваются "
        "перед отчётной неделей. Для медианы нужны измерения более чем за половину периода.",
    ]
    rows = []
    gaps = []
    windows = [(0, 1), (0, 7), (7, 7), (7, 28), (7, 90)]
    for k, label, convert in specs:
        available = [d for d, v in days.items() if k in v]
        last = dt(date.fromisoformat(max(available))) if available else "нет"
        cells = []
        reasons = Counter()
        for offset, n in windows:
            dates = [str(end - timedelta(days=i + offset)) for i in range(n)]
            vals = [days[d][k] for d in dates if k in days.get(d, {})]
            val = convert(median(vals)) if 2 * len(vals) > n else "—"
            cells.append(f"{val} ({len(vals)}/{n})")
            if n in (7, 90):
                for d in dates:
                    if k not in days.get(d, {}) and (n == 90 or not offset):
                        reasons[history.exclusions.get((d, k), "нет записи")] += 1
        rows.append([label, last, *cells])
        if reasons:
            gaps.append(label + " — " + ", ".join(f"{r} ({n})" for r, n in reasons.items()))
    lines.append("Полнота по всем рядам за 97 дней — " + ("частичная" if gaps else "полная") + ".")
    table(
        lines,
        ["Показатель", "Последняя дата", "Вчера", "7 дней", "Прошлые 7", "28 дней", "90 дней"],
        rows,
    )
    if not history.read_issues:
        personal_ranges(days, end, lines)
    if gaps:
        lines += ["## Пропуски за неделю и предшествующие 90 дней", *["- " + g for g in gaps]]
    if not history.exercise_complete:
        lines.append("Проверка занятий Google пропущена из-за неполного чтения.")
    if not history.read_issues:
        data = Data(days)
        lines += [
            "## Вся доступная история",
            f"{dt(data.dates[0])} – {dt(end)}. Дни без измерений не заменены нулями.",
        ]
        context(data, lines)
        compare(data, lines)
        contrasts(data, lines)
    lines.extend(history.comparisons)
    if not history.read_issues:
        lines += [
            "## Границы анализа",
            "Пары привязаны к календарным датам без заполнения промежутков. Для корреляций "
            "и моделей требуется от 12 пар и изменчивость. Сравнения учитывают месяц года "
            "с привязкой к году и день недели. Интервалы по методу Ньюи — Уэста учитывают "
            "до семи соседних суток. Поправки на множественные сравнения нет. Это наблюдения "
            "одного человека. По ним нельзя установить причину или медицинскую норму.",
        ]
    lines += ["<!-- /healthcheck-patterns-v1 -->", ""]
    result = "\n".join(lines).encode("utf-8")
    parse_report(result, end)
    return result
