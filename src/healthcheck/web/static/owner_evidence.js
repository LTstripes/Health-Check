/* Render a second view of an existing inline packet only when requested. */
for (const node of document.querySelectorAll("pre[data-read-json]")) {
  const details = node.closest("details");
  const show = () => {
    if (!details.open || node.textContent) return;
    const source = document.getElementById(node.dataset.readJson);
    try {
      const data = JSON.parse(source.textContent);
      const fields = node.dataset.fields?.split(" ");
      const content = fields ? Object.fromEntries(fields.map(key => [key, data[key]])) : data;
      node.textContent = JSON.stringify(content, null, 2);
    } catch {
      node.textContent = "Исходные данные прочитать не удалось.";
    }
  };
  details.addEventListener("toggle", show);
  show();
}
