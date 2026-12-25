(() => {
  const input = document.querySelector("[data-rate-filter]");
  if (!input) return;
  const count = document.querySelector("[data-rate-count]");
  const none = document.querySelector("[data-rate-none]");
  const total = count.textContent;
  const rows = [...document.querySelectorAll("[data-rate-rows] tr")].map((row) => ({
    row,
    // Provider, model and origin tag.
    text: `${row.cells[0].textContent} ${row.cells[1].textContent}`.toLowerCase(),
  }));

  function filter() {
    const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
    let shown = 0;
    for (const { row, text } of rows) {
      const hit = words.every((word) => text.includes(word));
      row.style.display = hit ? "" : "none";
      if (hit) shown += 1;
    }
    count.textContent = words.length ? `${shown} of ${total}` : total;
    none.hidden = shown > 0;
  }

  input.addEventListener("input", filter);
  // A reload keeps the field's text.
  if (input.value) filter();
})();
