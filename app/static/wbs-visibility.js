(function () {
  "use strict";

  const sections = Array.from(document.querySelectorAll("[data-wbs-member-section]"));
  if (!sections.length) return;

  const storagePrefix = "todo.wbsMemberVisibility.";
  const notice = document.querySelector("[data-wbs-visibility-notice]");
  const sectionsByKey = new Map();
  const pendingStorageUpdates = new WeakSet();
  const parentStoragePrefix = "todo.wbsParentVisibility.";

  document.querySelectorAll("[data-wbs-toggle-task]").forEach(function (button) {
    const taskId = button.dataset.wbsToggleTask;
    const grid = button.closest(".wbs-grid");
    const projectId = grid ? grid.dataset.projectId : "";
    const key = parentStoragePrefix + projectId + "." + taskId;
    let open = true;
    try {
      open = localStorage.getItem(key) !== "closed";
    } catch (error) {
      if (notice) {
        notice.hidden = false;
        notice.textContent = "親タスクの開閉状態を保存できません。";
      }
    }

    function applyOpen(value) {
      button.setAttribute("aria-expanded", value ? "true" : "false");
      button.setAttribute("aria-label", value ? "子タスクをしまう" : "子タスクを開く");
      const parentRow = button.closest("[data-wbs-task-row]");
      let row = parentRow.nextElementSibling;
      while (row && row.classList.contains("wbs-task-row")) {
        if (row.dataset.wbsDepth === "0") break;
        row.hidden = !value;
        row = row.nextElementSibling;
      }
    }

    applyOpen(open);
    button.addEventListener("click", function () {
      open = button.getAttribute("aria-expanded") !== "true";
      applyOpen(open);
      try {
        localStorage.setItem(key, open ? "open" : "closed");
      } catch (error) {
        if (notice) {
          notice.hidden = false;
          notice.textContent = "親タスクの開閉状態を保存できません。";
        }
      }
    });
  });

  function storageKey(section) {
    return storagePrefix + section.dataset.projectId + "." + section.dataset.memberId;
  }

  function reportStorageError(error) {
    if (!(error instanceof DOMException)) throw error;
    if (notice) {
      notice.hidden = false;
      notice.textContent = "メンバーごとの開閉状態を保存できません。次回は全員分を開いて表示します。";
    }
    console.warn("WBSの開閉状態を保存できませんでした。", error);
  }

  function setOpen(section, value, fromStorage) {
    if (section.open === value) return;
    if (fromStorage) pendingStorageUpdates.add(section);
    section.open = value;
  }

  sections.forEach(function (section) {
    const key = storageKey(section);
    sectionsByKey.set(key, section);
    try {
      section.open = localStorage.getItem(key) !== "closed";
    } catch (error) {
      reportStorageError(error);
    }
    section.addEventListener("toggle", function () {
      if (pendingStorageUpdates.delete(section)) return;
      try {
        localStorage.setItem(key, section.open ? "open" : "closed");
      } catch (error) {
        reportStorageError(error);
      }
    });
  });

  window.addEventListener("storage", function (event) {
    if (event.key === null) {
      sections.forEach(function (section) {
        setOpen(section, true, true);
      });
      return;
    }
    const section = sectionsByKey.get(event.key);
    if (section) setOpen(section, event.newValue !== "closed", true);
  });
})();
