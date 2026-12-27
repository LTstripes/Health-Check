# Project Wiki

Статус установки приведён в разделе «Установлено». Для проверки работающей версии используй
[порядок сверки Stable](OWNER_OPERATIONS.md#code-only-stable-updates).

[Vision](PRODUCT_VISION.md) — назначение; [Architecture](ARCHITECTURE.md) — контракты;
[Development](DEVELOPMENT_PROCESS.md) и [Operations](OWNER_OPERATIONS.md) — процедуры.

<a id="current-canonical-state"></a>
## Есть

- [#708](https://github.com/LTstripes/Health-Check/issues/708) — «Статистика → Закономерности».
  На локальном компьютере можно открыть последний сохранённый отчёт о сне,
  нагрузке и восстановлении или выбрать предыдущую дату. Отчёт формирует внешний
  помощник по запросу владельца. Синхронизация измерений сама отчёт не обновляет.
  Пока нет первого отчёта, на вкладке показано пояснение.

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
- Для [еженедельного дайджеста #488](https://github.com/LTstripes/Health-Check/issues/488#issuecomment-6434398400)
  была настроена внешняя доставка по воскресеньям в **20:00 МСК** с **25.10.2026**.
  Сохранённые отчёты #708 обновляются отдельно. Их выпуск не менял расписание.
- Настраиваемый календарный пояс владельца `HEALTHCHECK_OWNER_TIMEZONE`, по умолчанию
  Europe/Moscow ([#556](https://github.com/LTstripes/Health-Check/pull/556)).

## Изменения 27 декабря 2026

- [Недельный отчёт](https://github.com/LTstripes/Health-Check/issues/733) читает
  неделю и предыдущие 90 дней отдельно от архива. Если чтение оборвалось,
  доступен только предварительный расчёт. При повторе за ту же неделю проверяется
  сохранность покрытия. [Личные ориентиры](https://github.com/LTstripes/Health-Check/issues/737)
  сопоставляют сон, ночной HRV и заряд при пробуждении с предыдущими 28 и 90 днями.
- В «Данных» [сон Google](https://github.com/LTstripes/Health-Check/issues/734)
  за сегодня можно увидеть даже при незавершённом поиске по истории, если все
  источники за эту дату проверены и выбор однозначен.
  [Навигация и подписи](https://github.com/LTstripes/Health-Check/issues/736)
  учитывают открытый раздел и неизвестное покрытие калорий.
- В [диагностике синхронизации](https://github.com/LTstripes/Health-Check/issues/735)
  раздельно показано время подготовки базы, загрузки клиента, запросов Garmin
  и остальной работы. [Проверка старых записей сна](https://github.com/LTstripes/Health-Check/issues/738)
  охватывает основной и дневной сон в одном пакете. Обновление программы само
  историю сна не пересчитывает.

## Выпуск 20 декабря 2026

- В «Обзоре» Garmin показывает [ночное среднее HRV](https://github.com/LTstripes/Health-Check/pull/685)
  отдельно от недельного диапазона. [Фитнес-возраст](https://github.com/LTstripes/Health-Check/pull/687)
  сопровождается датой последней оценки и [обновляется при обычной синхронизации](https://github.com/LTstripes/Health-Check/pull/689).
- В «Сне» [потребность во сне](https://github.com/LTstripes/Health-Check/pull/686) относится к выбранной ночи Garmin.
  Выбор Garmin или Google отмечен галочкой. Карточка и график следуют за одним источником и датой.
- В карточке занятия Garmin доступны [детализация расхода и время в пульсовых зонах](https://github.com/LTstripes/Health-Check/pull/684).
  [VO₂ max](https://github.com/LTstripes/Health-Check/pull/688) берётся только из самого занятия.
- [Изменения интерфейса](https://github.com/LTstripes/Health-Check/pull/695) поясняют даты завершённых дней
  и снимков Garmin, улучшают читаемость графиков, отчётов и формы сравнения поездки.
  При медленном переходе по ссылке виден [индикатор загрузки](https://github.com/LTstripes/Health-Check/pull/698).
- При расчёте по внутридневным отсчётам стресса Garmin [исключены служебные коды](https://github.com/LTstripes/Health-Check/pull/696)
  вне диапазона 0–100. Исходные записи и дневная оценка Garmin сохранены.
- [Сводки Garmin](https://github.com/LTstripes/Health-Check/pull/705) дополняют историю стресса,
  SpO₂ и дыхания в «Обзоре». Заряд при пробуждении показан отдельно от дневного максимума.
  Ночи без временной шкалы могут показывать длительности фаз из сохранённого оригинала.
- [Короткие пробуждения Google](https://github.com/LTstripes/Health-Check/pull/703) отмечаются
  поверх графика по явным интервалам бодрствования. Время сна повторно не уменьшается.
- [История шагов Google](https://github.com/LTstripes/Health-Check/issues/522) загружена
  пакетами без повторов дат. Позиция обычной синхронизации сохранена.
  В «Обзоре» доступна [ночная температура кожи](https://github.com/LTstripes/Health-Check/issues/706)
  с датой и отклонением от личной нормы.

## Дальше

Состояние на 20.12.2026

- [#667](https://github.com/LTstripes/Health-Check/issues/667) · в Test идёт недельная проверка
  [шагов](https://github.com/LTstripes/Health-Check/pull/690),
  [HRV, пульса и Body Battery](https://github.com/LTstripes/Health-Check/pull/691)
  и [SpO₂](https://github.com/LTstripes/Health-Check/pull/696) до 26 декабря.
  В [локальных отчётах Test](OWNER_OPERATIONS.md#test-pilot-diagnostics)
  раздельно видны результат попытки и время подтверждения данных. По итогам недели
  сверить смену дат, повторы, пропуски и поздние исправления по каждому показателю.
  Отдельно решить, как сохранить детали занятий и других неполных потоков.
  Доступна [ручная сверка ночных сводок](https://github.com/LTstripes/Health-Check/pull/700).
  Перевод этих потоков в Stable требует отдельного решения.
- [#669](https://github.com/LTstripes/Health-Check/issues/669) · [чтение за 1, 7 и 30 дней](https://github.com/LTstripes/Health-Check/pull/680)
  проверено через CLI и MCP. Для Codex [на синтетике проверены выбор инструмента
  и обработка полного ответа](https://github.com/LTstripes/Health-Check/issues/669#issuecomment-7882503559).
  Доступ к рабочему профилю согласован только для Codex в рамках проекта.
  Вызов из Dot ещё предстоит проверить.
  Открытие готового отчёта само по себе не подтверждает доступ к свежим данным.
- Отложены [длинные периоды](https://github.com/LTstripes/Health-Check/issues/380).
  Годовое чтение сна приостановлено после таймаутов. Отдельно доступны шаги Garmin за всю историю.
- После возврата к закрытому доступу повторно проверить [обязательный checks для main](https://github.com/LTstripes/Health-Check/issues/126#issuecomment-7882127307).
  Открыт [вопрос об исторических метаданных](https://github.com/LTstripes/Health-Check/issues/167#issuecomment-7882128366).
- Вне текущей очереди остаются идеи годового обзора, расширенной лабораторной аналитики
  и учёта препаратов и добавок.

## Установлено

20.12.2026 Stable обновлён с `aa593c77` до [`546192a6`](https://github.com/LTstripes/Health-Check/commit/546192a67fd57c6c066ffa0c59d3cbbd2c879a8e)
после [CI на main](https://github.com/LTstripes/Health-Check/actions/runs/50628764393).
Схема сохранена. [Проверка установки](https://github.com/LTstripes/Health-Check/pull/709#issuecomment-7887382672)
охватила обе страницы статистики на широком и узком экранах, открытие сохранённого
отчёта и сверку локального помощника с CLI за вчера, 7 и 30 дней.
Повторное сохранение той же сводки не создало дубликат.
Ручная приёмка владельцем и запуск из внешнего клиента остаются отдельными проверками.

После установки в main приняты [обновления зависимостей](https://github.com/LTstripes/Health-Check/pull/666)
и [setup-uv для GitHub Actions](https://github.com/LTstripes/Health-Check/pull/657).
Рабочая версия приложения осталась прежней.

<a id="history"></a>
## История

27.12.2026 · [Проверка вечера](https://github.com/LTstripes/Health-Check/issues/745)
сопоставляет на прошедшей дате два ориентира с измерением в 20:00. Выбран
разбор после утренней синхронизации. Расписание сохраняется. Статус приёмки
и установки ведётся в задаче.

27.12.2026 · В [«Заряде дня»](https://github.com/LTstripes/Health-Check/pull/744)
появилось сравнение с похожими утрами. [Проверка вечерних замеров](https://github.com/LTstripes/Health-Check/issues/743)
показала, что подробный ряд Body Battery хранится вместе со стрессом Garmin.
Доступны отдельные сравнения по часам и изменение заряда с пробуждения.
Установка и результаты проверок фиксируются в задаче.

20.12.2026 · переход с `a12755af` на [`aa593c77`](https://github.com/LTstripes/Health-Check/pull/707#issuecomment-7885795788)
после [CI на main](https://github.com/LTstripes/Health-Check/actions/runs/50615323098).
Проверены восстановление резервной копии, история шагов Google и первый ручной запуск
температуры кожи. Плановый запуск Windows в эту проверку не входил.

20.12.2026 Stable обновлён с `0459cad0` до [`a12755af`](https://github.com/LTstripes/Health-Check/commit/a12755af3b6e0c4e9d50398c8937753947d58bce)
после [CI на main](https://github.com/LTstripes/Health-Check/actions/runs/50608870856).
Схема сохранена. [Проверка установки](https://github.com/LTstripes/Health-Check/pull/705#issuecomment-7884879945)
охватила пробное восстановление резервной копии, обе службы, проверку автозапуска,
карточки в Chrome и сверку MCP с CLI. Повторный разбор HRV проверен отдельно от установки.
Ручная приёмка владельцем учитывается отдельно.

20.12.2026 · в [`0459cad0`](https://github.com/LTstripes/Health-Check/pull/698#issuecomment-7882033513)
установлен индикатор перехода между страницами. [CI](https://github.com/LTstripes/Health-Check/actions/runs/50541884664/attempts/3)
прошёл после повторного запуска итогового задания.

20.12.2026 · первая установка `8036ee5b` включала [исправления интерфейса](https://github.com/LTstripes/Health-Check/pull/695)
и [обработку стресса](https://github.com/LTstripes/Health-Check/pull/696).
[Проверка сборки](https://github.com/LTstripes/Health-Check/actions/runs/50537543439) прошла.
Индикатор установлен следующим обновлением.

19.12.2026 · результаты по [дополнительным показателям](https://github.com/LTstripes/Health-Check/issues/541)
и [полям занятия](https://github.com/LTstripes/Health-Check/issues/319) приняты.
Сверки [дневных данных](https://github.com/LTstripes/Health-Check/pull/681),
[занятий](https://github.com/LTstripes/Health-Check/pull/682)
и [дат](https://github.com/LTstripes/Health-Check/pull/683) относятся к переходу на Personal.
[Правки эксплуатационной документации](https://github.com/LTstripes/Health-Check/pull/679) вошли в main.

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

29.11.2026 на Stable установили `cf58cbf8`. Работающий интерфейс и команда ежедневного
обновления на тот момент указывали на эту версию. Проверки запуска и автозапуска прошли. В релиз вошли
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
до авторизации. [Поля отчёта](OWNER_OPERATIONS.md#refresh--accepted-execution-layers)

Релиз `38a4f57f` сократил число обращений к базе при открытии «Обзора»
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
