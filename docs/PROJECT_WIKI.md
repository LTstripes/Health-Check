# Project Wiki

**20.11.2026.** В `main` принят [#645](https://github.com/LTstripes/Health-Check/pull/645) с FastAPI 0.162.5.
Для `8e1356a9` прошли [CI](https://github.com/LTstripes/Health-Check/actions/runs/43804583069)
и [аудит зависимостей](https://github.com/LTstripes/Health-Check/actions/runs/43804583044).
На момент сверки работающий UI, активный указатель и запись активации совпали с разделом «Установлено».
Пользовательские сценарии в этом срезе повторно не проверялись.
[Vision](PRODUCT_VISION.md) — назначение; [Architecture](ARCHITECTURE.md) — контракты;
[Development](DEVELOPMENT_PROCESS.md) и [Operations](OWNER_OPERATIONS.md) — процедуры.

<a id="current-canonical-state"></a>
## Есть

- Xiaomi Home/S400: импорт скриншотов, оригиналы, кандидаты/подтверждение,
  исправления и история веса/состава тела с разделением методов; openScale —
  отдельный совместимый вход ([#229](https://github.com/LTstripes/Health-Check/issues/229),
  [#240](https://github.com/LTstripes/Health-Check/issues/240)).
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
- Аналитические JSON/text/compact выгрузки и MCP-адаптер 7/30 дней; фактическое
  аутентифицированное подключение ChatGPT ещё не подтверждено
  ([#543](https://github.com/LTstripes/Health-Check/pull/543)).
- Еженедельный дайджест доставляется внешней автоматизацией по воскресеньям
  в **20:00 МСК**, первая доставка **25.10.2026**
  ([результат #488](https://github.com/LTstripes/Health-Check/issues/488#issuecomment-6434398400)).
- Настраиваемый календарный пояс владельца `HEALTHCHECK_OWNER_TIMEZONE`, по умолчанию
  Europe/Moscow ([#556](https://github.com/LTstripes/Health-Check/pull/556)).

## Дальше

- История/длинные периоды [#380](https://github.com/LTstripes/Health-Check/issues/380),
  доактивационная история Google Steps [#522](https://github.com/LTstripes/Health-Check/issues/522).
  Годовой Sleep range-reader остаётся на техническом HOLD после таймаутов;
  готовность Garmin all-time не означает готовность этого чтения.
- Отдельно остаётся пользовательская проверка прямого подключения ChatGPT к Stable.
- Активные ккал отдельной тренировки [#319](https://github.com/LTstripes/Health-Check/issues/319):
  принятый `session_total_calories` — общий native total с неизвестной единицей,
  а не доказанные активные ккал. Recovery Time unit/producer также остаются неизвестными.
- Месячные/годовые обзоры, лабораторная аналитика сверх уже доступной истории показателя и отдельные
  medication/supplement-сценарии; они не следуют автоматически из готового intake.

## Установлено

**20.11.2026** на Stable установлен `8e1356a9` с FastAPI 0.162.5. Штатное переключение code-only и проверка автозапуска прошли.
После запуска подтверждены версия UI, открытие страницы анализов, инициализация MCP и схема `0023_google_projection_compression`.
Предыдущая установка — `3a7edbc3` от 15.11.2026 ([#644](https://github.com/LTstripes/Health-Check/pull/644)).

<a id="history"></a>
## История

20.11.2026 по решению владельца закрыты задачи о событиях и сне
([#462](https://github.com/LTstripes/Health-Check/issues/462), [#464](https://github.com/LTstripes/Health-Check/issues/464)),
плотности интерфейса ([#515](https://github.com/LTstripes/Health-Check/issues/515))
и повторных фотографиях взвешивания ([#228](https://github.com/LTstripes/Health-Check/issues/228)).

R00–R10, прошлые SHA/CI/UAT и журналы выполнения остаются в
[предыдущей Wiki](https://github.com/LTstripes/Health-Check/blob/fbab16c1229f4362a7a7e42e2ca9fd73c3113ee5/docs/PROJECT_WIKI.md),
issues/PR и [выпуске v0.1.0](https://github.com/LTstripes/Health-Check/releases/tag/v0.1.0).
Текущие назначения проверяются отдельно; эта страница не запускает backlog.
