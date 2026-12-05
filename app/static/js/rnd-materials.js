document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("[data-rnd-panel-toggle]").forEach((toggle) => {
    const panel = document.getElementById(toggle.getAttribute("aria-controls"));
    toggle.addEventListener("click", () => {
      panel.hidden = !panel.hidden;
      toggle.setAttribute("aria-expanded", String(!panel.hidden));
      if (!panel.hidden) panel.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });

  document.querySelector("[data-design-category-list]")?.addEventListener("change", async (event) => {
    const select = event.target.closest("[data-design-category]");
    if (!select?.value) return;
    const form = select.form;
    const label = form.parentElement.querySelector(".rnd-design-category-label");
    const body = new FormData(form);
    select.disabled = true;
    label.textContent = "Menyimpan…";

    try {
      const response = await fetch(form.action, {
        method: "POST",
        body,
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!response.ok) throw new Error("Gagal menyimpan kategori");
      const saved = await response.json();
      label.textContent = saved.label;
      form.remove();
    } catch (error) {
      label.textContent = "Kategori gagal disimpan. Coba lagi.";
      select.value = "";
      select.disabled = false;
    }
  });

  document.querySelectorAll("[data-material-formset]").forEach((formset) => {
    const rows = formset.querySelector("[data-material-rows]");
    const template = formset.querySelector("[data-material-template]");
    const totalForms = formset.querySelector('input[name$="-TOTAL_FORMS"]');

    formset.querySelector("[data-add-material]")?.addEventListener("click", () => {
      const index = Number(totalForms.value);
      const fragment = template.content.cloneNode(true);
      fragment.querySelector("[data-material-row]").innerHTML = fragment
        .querySelector("[data-material-row]")
        .innerHTML.replaceAll("__prefix__", String(index));
      rows.append(fragment);
      totalForms.value = String(index + 1);
      rows.lastElementChild.querySelector("input:not([type=hidden])")?.focus();
    });

    rows.addEventListener("click", (event) => {
      const button = event.target.closest("[data-remove-material]");
      if (!button) return;
      const row = button.closest("[data-material-row]");
      const id = row.querySelector('input[name$="-id"]');
      const deleted = row.querySelector('input[name$="-DELETE"]');
      if (id?.value && deleted) {
        deleted.value = "on";
        row.hidden = true;
      } else {
        row.remove();
      }
    });
  });
});
