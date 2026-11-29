(function () {
  "use strict";
  const host = document.getElementById("daily-refresh-summary");
  if (!host) return;
  const date = window.healthcheckOwnerDate;
  const reportLabels = {succeeded: "завершён успешно", partial: "выполнен частично",
    failed: "завершён с ошибкой", reauth_required: "требуется повторный вход", unknown: "результат неизвестен"};
  function line(text, warning = false) {
    const p = document.createElement("p");
    p.textContent = text;
    if (warning) p.className = "uncertainty-note";
    host.append(p);
  }
  let reading = false;
  async function read() {
    if (reading) return;
    reading = true;
    host.textContent = "Читаем сведения о запуске…";
    try {
      const response = await fetch("/api/owner-refresh/status", {cache: "no-store"});
      if (!response.ok) throw new Error();
      const {task, latest, last_success: success} = await response.json();
      host.replaceChildren();
      if (task) {
        const state = task.running ? "выполняется" : task.code === 0 ? "завершена успешно" : "завершена с ошибкой, код " + task.code;
        line("Задача Windows · " + date(task.at) + " · " + state, !task.running && task.code !== 0);
      } else line("Сведения Планировщика Windows для этого профиля недоступны.");
      if (latest) line("Последний журнал приложения · " + date(latest.at) + " · " + reportLabels[latest.status],
        latest.status !== "succeeded");
      else line("Журнал запуска приложения недоступен.");
      if (success && latest.status !== "succeeded") line("Последнее подтверждённое успешное обновление · " + date(success));
      if (!success && latest) line("В последних 30 журналах успешное обновление не подтверждено.");
      if (task && !task.running && task.code !== 0) {
        line("Проверь запуск задачи в Планировщике Windows. Состояние каждого источника показано ниже.");
      }
    } catch {
      host.textContent = "Не удалось прочитать сведения о ежедневном обновлении.";
    } finally {
      reading = false;
    }
  }
  document.getElementById("data-refresh").addEventListener("click", read);
  read();
})();
