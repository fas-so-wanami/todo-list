(function () {
  "use strict";

  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const storageKey = "todo.projectTypeFilter";

  function animateChange(change) {
    if (document.startViewTransition && !motion.matches) {
      document.startViewTransition(change).finished.catch(function () {});
    } else {
      change();
    }
  }

  function setupMemberToggles() {
    document.querySelectorAll("[data-member-toggle]").forEach(function (button) {
      if (button.dataset.memberToggleReady === "true") return;
      button.dataset.memberToggleReady = "true";
      button.addEventListener("click", function () {
        const area = document.getElementById(button.getAttribute("aria-controls"));
        if (!area) return;
        const open = button.getAttribute("aria-expanded") === "true";
        button.setAttribute("aria-expanded", open ? "false" : "true");
        if (open) {
          if (area.animate && !motion.matches) {
            area.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 180, easing: "ease-out" })
              .finished.finally(function () { area.hidden = true; });
          } else {
            area.hidden = true;
          }
        } else {
          area.hidden = false;
          if (area.animate && !motion.matches) {
            area.animate([{ opacity: 0, transform: "translateY(-4px)" }, { opacity: 1, transform: "translateY(0)" }],
              { duration: 180, easing: "ease-out" });
          }
        }
      });
    });
  }

  function readFilter() {
    try {
      const saved = localStorage.getItem(storageKey);
      if (saved === "all" || saved === "shared" || saved === "personal") return saved;
    } catch (error) { /* 保存できない環境では画面内だけで絞り込む */ }
    return "all";
  }

  function saveFilter(value) {
    try { localStorage.setItem(storageKey, value); } catch (error) { /* 保存できなくても絞り込みは動く */ }
  }

  function setCreateScope(form, scope) {
    const isShared = scope === "shared";
    form.querySelector("[data-project-shared-value]").value = isShared ? "true" : "";
    form.querySelectorAll("[data-project-scope]").forEach(function (button) {
      button.setAttribute("aria-pressed", button.dataset.projectScope === scope ? "true" : "false");
    });
    const area = form.querySelector("[data-shared-invite-area]");
    area.hidden = !isShared;
  }

  function updateInviteSubmit(form) {
    const submit = form.querySelector("[data-member-invite-submit]");
    if (!submit) return;
    submit.disabled = !form.querySelector("[name='invite_emails']:checked");
  }

  function updateCreateSubmit(form) {
    const input = form.querySelector("[data-project-create-name]");
    const submit = form.querySelector("[data-project-create-submit]");
    submit.disabled = input.value.trim().length === 0;
  }

  function applyProjectFilter() {
    const page = document.querySelector(".projects-page");
    if (!page) return;
    const type = page.dataset.projectFilter || readFilter();
    const search = page.querySelector("[data-project-search]");
    const query = (search ? search.value : "").trim().toLocaleLowerCase();
    let visibleCount = 0;
    let visibleClosedCount = 0;

    page.querySelectorAll("[data-project-id]").forEach(function (row) {
      const typeMatches = type === "all" || row.dataset.projectScope === type;
      const nameMatches = row.dataset.projectName.toLocaleLowerCase().includes(query);
      const visible = typeMatches && nameMatches;
      row.hidden = !visible;
      if (visible) {
        if (row.dataset.projectStatus === "closed") visibleClosedCount += 1;
        else visibleCount += 1;
      }
    });

    const activeList = page.querySelector('[data-project-list="active"]');
    const activeEmpty = activeList && activeList.querySelector(".project-empty");
    if (activeEmpty) activeEmpty.hidden = visibleCount !== 0;

    const closedDetails = page.querySelector(".closed-projects");
    if (closedDetails) {
      const summary = closedDetails.querySelector("summary");
      summary.textContent = "終了したプロジェクト（" + visibleClosedCount + "件）";
      if (visibleClosedCount === 0 && type !== "all" && query) closedDetails.hidden = true;
      else closedDetails.hidden = false;
    }

    const noResults = page.querySelector("[data-project-no-results]");
    noResults.hidden = (visibleCount + visibleClosedCount) !== 0;
  }

  document.querySelectorAll(".projects-page").forEach(function (page) {
    page.dataset.projectFilter = readFilter();
  });

  document.body.addEventListener("click", function (event) {
    const scopeButton = event.target.closest("button[data-project-scope]");
    if (scopeButton) {
      setCreateScope(scopeButton.closest("[data-project-create-form]"), scopeButton.dataset.projectScope);
      return;
    }

    const filterButton = event.target.closest("[data-project-filter]");
    if (filterButton) {
      const page = document.querySelector(".projects-page");
      page.dataset.projectFilter = filterButton.dataset.projectFilter;
      page.querySelectorAll("[data-project-filter]").forEach(function (button) {
        button.setAttribute("aria-pressed", button === filterButton ? "true" : "false");
      });
      saveFilter(filterButton.dataset.projectFilter);
      animateChange(applyProjectFilter);
      return;
    }

    const renameOpen = event.target.closest("[data-rename-open]");
    if (renameOpen) {
      const row = renameOpen.closest("[data-project-id]");
      const form = row.querySelector("[data-rename-form]");
      animateChange(function () {
        renameOpen.hidden = true;
        form.hidden = false;
        form.querySelector("[data-rename-input]").focus();
        form.querySelector("[data-rename-input]").select();
      });
      return;
    }

    const renameCancel = event.target.closest("[data-rename-cancel]");
    if (renameCancel) {
      const row = renameCancel.closest("[data-project-id]");
      const form = row.querySelector("[data-rename-form]");
      animateChange(function () {
        form.hidden = true;
        row.querySelector("[data-rename-open]").hidden = false;
      });
      return;
    }

    const removeOpen = event.target.closest("[data-remove-open]");
    if (removeOpen) {
      const row = removeOpen.closest("[data-project-id]");
      const confirm = row.querySelector('[data-remove-confirm="' + removeOpen.dataset.removeOpen + '"]');
      animateChange(function () {
        removeOpen.hidden = true;
        confirm.hidden = false;
      });
      return;
    }

    const removeCancel = event.target.closest("[data-remove-cancel]");
    if (removeCancel) {
      const confirm = removeCancel.closest("[data-remove-confirm]");
      const row = confirm.closest("[data-project-id]");
      animateChange(function () {
        confirm.hidden = true;
        row.querySelector('[data-remove-open="' + confirm.dataset.removeConfirm + '"]').hidden = false;
      });
    }
  });

  document.body.addEventListener("input", function (event) {
    if (event.target.matches("[data-project-create-name]")) {
      updateCreateSubmit(event.target.closest("[data-project-create-form]"));
      return;
    }

    if (event.target.matches("[data-project-search]")) {
      animateChange(applyProjectFilter);
      return;
    }

    const search = event.target.closest("[data-invite-search]");
    if (!search) return;
    const query = search.value.trim().toLocaleLowerCase();
    const picker = search.closest("[data-invite-picker]");
    picker.querySelectorAll("[data-invite-candidate]").forEach(function (candidate) {
      candidate.hidden = !candidate.textContent.toLocaleLowerCase().includes(query);
    });
  });

  document.body.addEventListener("change", function (event) {
    if (!event.target.matches("[name='invite_emails']")) return;
    updateInviteSubmit(event.target.closest("form"));
  });

  document.body.addEventListener("submit", function (event) {
    const renameForm = event.target.closest("[data-rename-form]");
    if (renameForm) {
      const submit = renameForm.querySelector("[data-rename-save]");
      submit.disabled = true;
      submit.textContent = "保存中";
      return;
    }
    const createForm = event.target.closest("[data-project-create-form]");
    if (createForm) {
      const submit = createForm.querySelector("[data-project-create-submit]");
      submit.disabled = true;
      submit.textContent = "作成中";
    }
  });

  document.body.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    const form = event.target.closest("[data-rename-form]");
    if (!form) return;
    event.preventDefault();
    const cancel = form.querySelector("[data-rename-cancel]");
    cancel.click();
  });

  document.body.addEventListener("htmx:afterSwap", function () {
    applyProjectFilter();
    setupMemberToggles();
  });

  document.querySelectorAll("[data-project-create-form]").forEach(function (form) {
    updateCreateSubmit(form);
    setCreateScope(form, "personal");
  });

  document.querySelectorAll("[data-member-invite-submit]").forEach(function (submit) {
    updateInviteSubmit(submit.closest("form"));
  });

  const page = document.querySelector(".projects-page");
  if (page) {
    page.dataset.projectFilter = readFilter();
    page.querySelectorAll("[data-project-filter]").forEach(function (button) {
      button.setAttribute("aria-pressed", button.dataset.projectFilter === page.dataset.projectFilter ? "true" : "false");
    });
  }
  setupMemberToggles();
  applyProjectFilter();
})();
