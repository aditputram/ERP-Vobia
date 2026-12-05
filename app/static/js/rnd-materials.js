document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("[data-rnd-panel-toggle]").forEach((toggle) => {
    const panel = document.getElementById(toggle.getAttribute("aria-controls"));
    toggle.addEventListener("click", () => {
      panel.hidden = !panel.hidden;
      toggle.setAttribute("aria-expanded", String(!panel.hidden));
      if (!panel.hidden) panel.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });

  const designGrid = document.querySelector("[data-design-category-list]");
  const bulkDesignForm = document.getElementById("bulk-design-category");
  if (bulkDesignForm) {
    const countLabel = bulkDesignForm.querySelector("[data-design-bulk-count]");
    const submit = bulkDesignForm.querySelector('button[type="submit"]');
    const updateBulkSelection = () => {
      const count = designGrid.querySelectorAll('input[name="design_ids"]:checked').length;
      countLabel.textContent = `${count} dipilih`;
      submit.disabled = count === 0;
    };
    designGrid.addEventListener("change", updateBulkSelection);
    updateBulkSelection();
  }
  designGrid?.addEventListener("change", async (event) => {
    const select = event.target.closest("[data-design-category]");
    if (!select?.value) return;
    const form = select.form;
    const editor = form.closest("details");
    const label = editor.querySelector("summary");
    const status = editor.querySelector('[role="status"]');
    const activeCategory = event.currentTarget.dataset.categoryFilter;
    const body = new FormData(form);
    select.disabled = true;
    status.textContent = "Menyimpan…";

    try {
      const response = await fetch(form.action, {
        method: "POST",
        body,
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!response.ok) throw new Error("Gagal menyimpan kategori");
      const saved = await response.json();
      if (activeCategory && activeCategory !== saved.category) {
        window.location.reload();
        return;
      }
      editor.dataset.currentCategory = saved.category;
      select.value = saved.category;
      label.textContent = saved.label;
      label.hidden = false;
      status.textContent = "";
      editor.open = false;
      label.focus({ preventScroll: true });
    } catch (error) {
      status.textContent = "Kategori gagal disimpan. Coba lagi.";
      select.value = editor.dataset.currentCategory;
      editor.open = true;
    } finally {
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
