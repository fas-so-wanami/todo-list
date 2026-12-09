(function () {
  "use strict";

  function addDays(value, days) {
    if (!value) return value;
    const date = new Date(value + "T00:00:00");
    date.setDate(date.getDate() + days);
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, "0");
    const day = String(date.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  }

  function showError(message) {
    window.alert(message || "予定日の保存に失敗しました。画面を読み直してからもう一度お試しください。");
  }

  function formatDate(value) {
    if (!value) return "";
    const date = new Date(value + "T00:00:00");
    if (Number.isNaN(date.getTime())) return value;
    return `${date.getFullYear()}/${String(date.getMonth() + 1).padStart(2, "0")}/${String(date.getDate()).padStart(2, "0")}`;
  }

  async function saveDates(taskId, startDate, dueDate) {
    const form = new FormData();
    form.set("start_date", startDate || "");
    form.set("due_date", dueDate || "");
    const response = await fetch(`/wbs/tasks/${taskId}/dates`, {
      method: "POST",
      body: form,
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    if (!response.ok) {
      let message = "";
      try {
        const result = await response.json();
        message = result.detail || "";
      } catch (error) {
        message = "";
      }
      showError(message);
      return false;
    }
    return true;
  }

  function openDateEditor(bar) {
    document.querySelectorAll(".wbs-date-editor").forEach((editor) => editor.remove());
    const rect = bar.getBoundingClientRect();
    const editor = document.createElement("form");
    editor.className = "wbs-date-editor";
    editor.innerHTML =
      '<label>開始日<input type="date" name="start_date"></label>' +
      '<label>期限<input type="date" name="due_date"></label>' +
      '<button type="submit" class="primary">保存</button>';
    editor.querySelector('[name="start_date"]').value = bar.dataset.wbsStart || "";
    editor.querySelector('[name="due_date"]').value = bar.dataset.wbsDue || "";

    const left = Math.min(window.innerWidth - 300, Math.max(8, rect.left));
    editor.style.left = `${left}px`;
    editor.style.top = `${Math.max(8, rect.top - 82)}px`;
    document.body.appendChild(editor);
    editor.querySelector('[name="start_date"]').focus();

    function closeEditor() {
      editor.remove();
      document.removeEventListener("pointerdown", outsideEditor);
      document.removeEventListener("keydown", escapeEditor);
    }

    function outsideEditor(event) {
      if (!editor.contains(event.target) && event.target !== bar) closeEditor();
    }

    function escapeEditor(event) {
      if (event.key === "Escape") closeEditor();
    }

    document.addEventListener("pointerdown", outsideEditor);
    document.addEventListener("keydown", escapeEditor);
    editor.addEventListener("submit", async (event) => {
      event.preventDefault();
      const startDate = editor.querySelector('[name="start_date"]').value;
      const dueDate = editor.querySelector('[name="due_date"]').value;
      if (startDate && dueDate && startDate > dueDate) {
        showError("開始日は期限以前の日付にしてください。");
        return;
      }
      if (await saveDates(bar.dataset.wbsTaskId, startDate, dueDate)) {
        window.location.reload();
      }
    });
  }

  document.querySelectorAll(".wbs-bar[data-wbs-task-id]").forEach((bar) => {
    bar.addEventListener("pointerdown", (event) => {
      if (!bar.dataset.wbsStart || !bar.dataset.wbsDue) return;
      event.preventDefault();
      bar.setPointerCapture(event.pointerId);
      bar.classList.add("dragging");

      const edgeElement = event.target.closest("[data-wbs-edge]");
      const edge = edgeElement ? edgeElement.dataset.wbsEdge : "move";
      const startDate = bar.dataset.wbsStart;
      const dueDate = bar.dataset.wbsDue;
      const grid = bar.closest(".wbs-grid");
      const periodCell = bar.closest(".wbs-period-cell");
      const periodWidth = periodCell ? periodCell.getBoundingClientRect().width : 88;
      const startX = event.clientX;
      const initialLeft = parseFloat(window.getComputedStyle(bar).left) || 0;
      const initialRight = parseFloat(window.getComputedStyle(bar).right) || 0;
      const periodStart = periodCell ? periodCell.dataset.periodStart : "";
      const periodEnd = periodCell ? periodCell.dataset.periodEnd : "";
      const periodDays = periodStart && periodEnd
        ? Math.round((new Date(periodEnd + "T00:00:00") - new Date(periodStart + "T00:00:00")) / 86400000) + 1
        : grid && grid.dataset.mode === "week" ? 7 : 1;
      const taskRow = bar.closest("[data-wbs-task-row]");
      const taskBars = edge === "move" && taskRow
        ? Array.from(taskRow.querySelectorAll(`[data-wbs-task-id="${bar.dataset.wbsTaskId}"]`))
        : [];
      let movePreview = null;
      let datePreview = null;

      function calculateProposedDates(pointerEvent) {
        const delta = Math.round((pointerEvent.clientX - startX) / periodWidth * periodDays);
        let newStart = startDate;
        let newDue = dueDate;
        if (edge === "start") newStart = addDays(startDate, delta);
        else if (edge === "due") newDue = addDays(dueDate, delta);
        else {
          newStart = addDays(startDate, delta);
          newDue = addDays(dueDate, delta);
        }
        return { delta, newStart, newDue };
      }

      function createDatePreview() {
        datePreview = document.createElement("span");
        datePreview.className = "wbs-drag-date";
        datePreview.setAttribute("role", "status");
        document.body.appendChild(datePreview);
      }

      function updateDatePreview(pointerEvent) {
        if (!datePreview) createDatePreview();
        const proposed = calculateProposedDates(pointerEvent);
        const label = proposed.newStart > proposed.newDue
          ? "開始日を期限以前にしてください"
          : `${formatDate(proposed.newStart)} ～ ${formatDate(proposed.newDue)}`;
        datePreview.textContent = label;
        datePreview.style.left = `${pointerEvent.clientX + 12}px`;
        datePreview.style.top = `${pointerEvent.clientY - 38}px`;
      }

      function removeDatePreview() {
        if (datePreview) {
          datePreview.remove();
          datePreview = null;
        }
      }

      function restoreTaskBars() {
        taskBars.forEach((taskBar) => {
          taskBar.style.visibility = "";
          taskBar.classList.remove("dragging");
        });
        if (movePreview) {
          movePreview.remove();
          movePreview = null;
        }
        removeDatePreview();
      }

      function createMovePreview() {
        if (!taskBars.length) return;
        const rectangles = taskBars.map((taskBar) => taskBar.getBoundingClientRect());
        const left = Math.min(...rectangles.map((rectangle) => rectangle.left));
        const right = Math.max(...rectangles.map((rectangle) => rectangle.right));
        const top = Math.min(...rectangles.map((rectangle) => rectangle.top));
        const height = rectangles[0].height;

        movePreview = document.createElement("span");
        movePreview.className = bar.className.replace(/\bdragging\b/g, "").trim() + " wbs-bar-preview";
        movePreview.style.left = `${left}px`;
        movePreview.style.top = `${top}px`;
        movePreview.style.width = `${right - left}px`;
        movePreview.style.height = `${height}px`;
        document.body.appendChild(movePreview);
        taskBars.forEach((taskBar) => {
          taskBar.style.visibility = "hidden";
        });
      }

      if (edge === "move") createMovePreview();
      createDatePreview();
      updateDatePreview(event);

      const finish = async (pointerEvent) => {
        bar.removeEventListener("pointermove", move);
        bar.removeEventListener("pointerup", finish);
        bar.removeEventListener("pointercancel", cancel);
        bar.classList.remove("dragging");
        restoreTaskBars();
        bar.style.left = "";
        bar.style.right = "";
        bar.style.transform = "";
        const proposed = calculateProposedDates(pointerEvent);
        const delta = proposed.delta;
        if (!delta) {
          if (edge === "move") openDateEditor(bar);
          return;
        }

        let newStart = proposed.newStart;
        let newDue = proposed.newDue;
        if (newStart > newDue) {
          showError("開始日は期限以前の日付にしてください。");
          return;
        }
        if (await saveDates(bar.dataset.wbsTaskId, newStart, newDue)) {
          window.location.reload();
        }
      };

      const move = (pointerEvent) => {
        const distance = pointerEvent.clientX - startX;
        updateDatePreview(pointerEvent);
        if (edge === "start") {
          bar.style.left = `${initialLeft + distance}px`;
          bar.style.transform = "";
        } else if (edge === "due") {
          bar.style.right = `${initialRight - distance}px`;
          bar.style.transform = "";
        } else {
          bar.style.left = "";
          bar.style.right = "";
          if (movePreview) movePreview.style.transform = `translateX(${distance}px)`;
        }
      };

      const cancel = () => {
        bar.removeEventListener("pointermove", move);
        bar.removeEventListener("pointerup", finish);
        bar.removeEventListener("pointercancel", cancel);
        bar.classList.remove("dragging");
        restoreTaskBars();
        bar.style.left = "";
        bar.style.right = "";
        bar.style.transform = "";
      };

      bar.addEventListener("pointermove", move);
      bar.addEventListener("pointerup", finish);
      bar.addEventListener("pointercancel", cancel);
    });
  });

  document.querySelectorAll("[data-wbs-holiday-form]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const response = await fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!response.ok) {
        showError("休業日の保存に失敗しました。");
        return;
      }
      window.location.reload();
    });
  });

  document.querySelectorAll("[data-wbs-holiday-delete]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const response = await fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!response.ok) {
        showError("休業日の解除に失敗しました。");
        return;
      }
      window.location.reload();
    });
  });

  document.querySelectorAll("[data-wbs-add-task]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const response = await fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!response.ok) {
        let message = "";
        try {
          const result = await response.json();
          message = result.detail || "";
        } catch (error) {
          message = "";
        }
        showError(message);
        return;
      }
      window.location.reload();
    });
  });
})();
