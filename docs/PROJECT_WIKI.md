# Project Wiki

Статус установки приведён в разделе «Установлено». Для проверки работающей версии используй
[порядок сверки Stable](OWNER_OPERATIONS.md#code-only-stable-updates).

[Vision](PRODUCT_VISION.md) — назначение; [Architecture](ARCHITECTURE.md) — контракты;
[Development](DEVELOPMENT_PROCESS.md) и [Operations](OWNER_OPERATIONS.md) — процедуры.

<a id="current-canonical-state"></a>
## Есть

- Xiaomi Home/S400: импорт скриншотов, оригиналы, кандидаты/подтверждение,
  исправления и история веса/состава тела с разделением методов
  ([#229](https://github.com/LTstripes/Health-Check/issues/229),
  [#240](https://github.com/LTstripes/Health-Check/issues/240)). Вход openScale выведен
  из эксплуатации. Старые записи сохранили сведения об источнике и методе измерения
  ([#671](https://github.com/LTstripes/Health-Check/issues/671)).
- Garmin/Google: сохранённые типизированные данные, ограниченные sync/backfill,
  история исправлений, диагностика источников. Отдельно реализованы
  [Google Steps](GOOGLE_STEPS_ACQUISITION.md) и [exercise import](GOOGLE_EXERCISE_IMPORT.md).
- Экраны Обзор, Вес, Сон, Статистика, Активность, Анализы, Данные и Комментарии;
  источники/даты, 7/30-дневный сон и вариативность, сравнение занятий, Garmin Steps
  all-time и отдельные Google Steps; целочисленное отображение средних Steps
  ([#537](https://github.com/LTstripes/Health-Check/pull/537),
  [#549](https://github.com/LTstripes/Health-Check/pull/549)).
- Обзор и Статистика показывают дневные оценки калорий Garmin (всего, активные, базовый обмен)
  и минуты интенсивности с покрытием ([#593](https://github.com/LTstripes/Health-Check/pull/593),
  [#594](https://github.com/LTstripes/Health-Check/pull/594)).
- На экране сна доступны сдвиг середины сна между рабочими и свободными днями и сопоставление
  события с ближайшей подходящей ночью ([#595](https://github.com/LTstripes/Health-Check/pull/595),
  [#598](https://github.com/LTstripes/Health-Check/pull/598)).
- Комментарии с ревизиями и явным временем/IANA; описательные сравнения с ближайшим
  сном, круговая регулярность и выбранные event/revision в экспорте
  ([#468](https://github.com/LTstripes/Health-Check/pull/468),
  [#539](https://github.com/LTstripes/Health-Check/pull/539)).
- Локальный приём лабораторного PDF/структурированной транскрипции, review,
  подтверждение и ревизии ([#348](https://github.com/LTstripes/Health-Check/issues/348#issuecomment-6446273624));
  в «Анализах» доступна история показателя по подтверждённым отчётам с раздельным отображением единиц
  ([#584](https://github.com/LTstripes/Health-Check/pull/584)).
  Факт долговременного импорта в Stable требует отдельного подтверждения.
- Локальная выгрузка данных для анализа за 7 или 30 дней
  ([#543](https://github.com/LTstripes/Health-Check/pull/543)). В CLI и MCP
  [локальный адаптер](OWNER_OPERATIONS.md#assistant-period-runner) также поддерживает
  запрос за вчера по календарю владельца.
- «Данные» показывают последнюю попытку обновления в Windows и последний доступный результат
  приложения. Сон и пульс в закрытом блоке запрашиваются при его раскрытии.
- Из «Обзора» можно открыть календарный месяц и сравнить его с предыдущим. Экран показывает
  вес, сон по источникам, активные дни с сохранёнными занятиями и комментарии.
- Еженедельный дайджест доставляется внешней автоматизацией по воскресеньям
  в **20:00 МСК**, первая доставка **25.10.2026**
  ([результат #488](https://github.com/LTstripes/Health-Check/issues/488#issuecomment-6434398400)).
- Настраиваемый календарный пояс владельца `HEALTHCHECK_OWNER_TIMEZONE`, по умолчанию
  Europe/Moscow ([#556](https://github.com/LTstripes/Health-Check/pull/556)).

## Дальше

- В [#667](https://github.com/LTstripes/Health-Check/issues/667) остаётся сверка шагов
  на реальном аккаунте Garmin, в [#669](https://github.com/LTstripes/Health-Check/issues/669) —
  проверка подключений ИИ-клиентов.
- Дополнительные показатели и фитнес-возраст [#541](https://github.com/LTstripes/Health-Check/issues/541)
  и поля тренировок Garmin [#319](https://github.com/LTstripes/Health-Check/issues/319)
  пока только исследуются.
- История/длинные периоды [#380](https://github.com/LTstripes/Health-Check/issues/380),
  доактивационная история Google Steps [#522](https://github.com/LTstripes/Health-Check/issues/522).
  Годовой Sleep range-reader остаётся на техническом HOLD после таймаутов;
  готовность Garmin all-time не означает готовность этого чтения.
- Годовой обзор, лабораторная аналитика сверх уже доступной истории показателя и отдельные
  medication/supplement-сценарии; они не следуют автоматически из готового intake.

## Установлено

29.11.2026 на Stable установлен `cf58cbf8`. Работающий интерфейс и команда ежедневного
обновления указывают на эту версию. Проверки запуска и автозапуска прошли. В релиз вошли
ускорение карточки Garmin и общая проверка базы перед загрузкой из Garmin и Google.
[#662](https://github.com/LTstripes/Health-Check/pull/662) · [Проверки релизной версии](https://github.com/LTstripes/Health-Check/actions/runs/46274032618)

Медиана времени ответа «Обзора» на рабочем профиле, по 10 открытий на период в каждой версии
после прогрева. Для обоих периодов содержимое страниц совпало побайтно.

| Период | До (`38a4f57f`) | После (`cf58cbf8`) |
| --- | --- | --- |
| 7 дней | 1,61 с | 1,46 с |
| 30 дней | 2,99 с | 2,18 с |

В отдельном тесте с имитацией поставщиков и настоящей SQLite прежний полный цикл проверял
все связи в базе 7 раз при загрузке шагов за одну дату и 9 раз за две даты. Новая версия
выполнила одну проверку в каждом случае. При нарушении связей загрузка остановилась
до авторизации. Отчёт следующего штатного запуска позволит оценить длительность на
рабочих данных. [Поля отчёта](OWNER_OPERATIONS.md#refresh--accepted-execution-layers)

<a id="history"></a>
## История

19.12.2026 после #676 в `main` вошли ещё три изменения. Установка в Stable учитывается отдельно.

- [PR #678](https://github.com/LTstripes/Health-Check/pull/678) · `3b800b95` ·
  [#672](https://github.com/LTstripes/Health-Check/issues/672). Сон Garmin и Google показан
  раздельно. Period Brief перешёл на v3. Расчёт Agreement отключён,
  [архив запусков и ночей](OWNER_OPERATIONS.md#sleep-archive) сохранён.
- [PR #677](https://github.com/LTstripes/Health-Check/pull/677) · `a23bddc0` ·
  часть [#669](https://github.com/LTstripes/Health-Check/issues/669). На синтетике сверили
  выдачу CLI и MCP за вчера, 7 и 30 дней. На экране «Данные» разделили дату пробуждения
  и время последнего успешного опроса источника. [#376](https://github.com/LTstripes/Health-Check/issues/376) закрыта.
- [PR #675](https://github.com/LTstripes/Health-Check/pull/675) · `a3b1b0d5` ·
  первый этап [#667](https://github.com/LTstripes/Health-Check/issues/667).
  Добавили отдельную сверку шагов через Garmin Personal API за семь завершённых
  московских дней. Штатное обновление не меняли.

19.12.2026 в `main` вошёл [PR #676](https://github.com/LTstripes/Health-Check/pull/676)
по [задаче #671](https://github.com/LTstripes/Health-Check/issues/671).
Приём измерений через webhook openScale отключён. История с указанием источника,
резервное копирование и восстановление сохранены. Добавление измерений Xiaomi
по снимкам экрана работает по прежним правилам.

19.12.2026 в `main` вошёл [PR #674](https://github.com/LTstripes/Health-Check/pull/674).
Из «Обзора» убрали скрытый недельный предпросмотр и повторную обработку шагов Google.
Старые ссылки открывают прежний «Обзор», недельный дайджест сохранён.

Предыдущий релиз `38a4f57f` сократил число обращений к базе при открытии «Обзора»
на 57 за каждый из проверенных периодов. [Замеры предыдущего релиза](https://github.com/LTstripes/Health-Check/blob/0e97bc2a4960aa5c55a6e105cecffe06a07cd6a0/docs/PROJECT_WIKI.md#установлено)

Прямое подключение обычного ChatGPT отложено по решению владельца
([#341](https://github.com/LTstripes/Health-Check/issues/341), [эксперимент #656](https://github.com/LTstripes/Health-Check/pull/656)).
Для обзоров владельцу достаточно суточных калорий Garmin. История исследования калорий отдельного
занятия и ограничения исходных полей сохранены в [#319](https://github.com/LTstripes/Health-Check/issues/319).

20.11.2026 по решению владельца закрыты задачи о событиях и сне
([#462](https://github.com/LTstripes/Health-Check/issues/462), [#464](https://github.com/LTstripes/Health-Check/issues/464)),
плотности интерфейса ([#515](https://github.com/LTstripes/Health-Check/issues/515))
и повторных фотографиях взвешивания ([#228](https://github.com/LTstripes/Health-Check/issues/228)).

R00–R10, прошлые SHA/CI/UAT и журналы выполнения остаются в
[предыдущей Wiki](https://github.com/LTstripes/Health-Check/blob/fbab16c1229f4362a7a7e42e2ca9fd73c3113ee5/docs/PROJECT_WIKI.md),
issues/PR и [выпуске v0.1.0](https://github.com/LTstripes/Health-Check/releases/tag/v0.1.0).
Текущие назначения проверяются отдельно; эта страница не запускает backlog.
