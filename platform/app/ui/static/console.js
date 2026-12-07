for (const form of document.querySelectorAll("form[data-pending]")) {
  const button = form.querySelector('button[type="submit"]');
  const label = button.textContent;
  let pending = false;

  form.addEventListener("submit", (event) => {
    if (pending) {
      event.preventDefault();
      return;
    }
    pending = true;
    button.disabled = true;
    button.textContent = form.dataset.pending;
  });
  window.addEventListener("pageshow", () => {
    pending = false;
    button.disabled = false;
    button.textContent = label;
  });
}

for (const form of document.querySelectorAll("form[data-selection]")) {
  const selectAll = form.querySelector("[data-select-all]");
  const selectedButton = form.querySelector("[data-delete-selected]");
  const choices = Array.from(form.querySelectorAll('input[name="names"]'));

  function updateSelection() {
    const count = choices.filter((choice) => choice.checked).length;
    selectAll.checked = count === choices.length;
    selectAll.indeterminate = count > 0 && count < choices.length;
    selectedButton.disabled = count === 0;
    selectedButton.textContent = count ? `删除所选 ${count} 个应用` : "删除所选";
  }

  form.querySelector("[data-select-control]").hidden = false;
  selectAll.addEventListener("change", () => {
    for (const choice of choices) {
      choice.checked = selectAll.checked;
    }
    updateSelection();
  });
  for (const choice of choices) {
    choice.addEventListener("change", updateSelection);
  }
  window.addEventListener("pageshow", updateSelection);
  updateSelection();
}
