"""プロジェクトごとのWBS表示に使う期間・タスク・信号を組み立てる。"""
import sqlite3
from datetime import date, timedelta

from app import clock, projects, tasks

WEEKDAY_NAMES = "月火水木金土日"


def _week_start(value: str | None, today: date) -> date:
    """指定日を含む週の月曜日を返し、読めない値は今週に戻す。"""
    try:
        selected_date = date.fromisoformat(value) if value else today
    except ValueError:
        selected_date = today
    return selected_date - timedelta(days=selected_date.weekday())


def _schedule_signal(task: dict, today: date) -> tuple[str, str]:
    """タスク自身の日付と状態だけで、予定の遅れを文字と色名にする。"""
    if task["status"] == "done":
        return "完了", "done"
    start_date = date.fromisoformat(task["start_date"]) if task["start_date"] else None
    due_date = date.fromisoformat(task["due_date"]) if task["due_date"] else None
    if start_date is None or due_date is None:
        return "判定なし", "none"
    if due_date < today:
        return "期限超過", "late"
    if start_date < today and task["status"] == "todo":
        return "開始予定超過", "start-late"
    return "遅れなし", "on-track"


def _periods(mode: str, week_start: date, today: date) -> list[dict]:
    """ガント表示は日単位で3週間分を表示する。"""
    periods = []
    for offset in range(21):
        period_date = week_start + timedelta(days=offset)
        periods.append({
            "start": period_date.isoformat(),
            "end": period_date.isoformat(),
            "label": str(period_date.day),
            "weekend": period_date.weekday() >= 5,
            "today_position": 50.0 if period_date == today else None,
        })
    return periods


def _bar_cells(task: dict, periods: list[dict[str, str]]) -> list[str]:
    """開始日から期限までの予定を、時間軸の各区間へ描画するクラスにする。"""
    if not task["start_date"] or not task["due_date"]:
        return ["" for _ in periods]
    start_date = date.fromisoformat(task["start_date"])
    due_date = date.fromisoformat(task["due_date"])
    overlaps = [
        start_date <= date.fromisoformat(period["end"])
        and due_date >= date.fromisoformat(period["start"])
        for period in periods
    ]
    visible_indexes = [index for index, overlaps_period in enumerate(overlaps) if overlaps_period]
    if not visible_indexes:
        return ["" for _ in periods]
    bar_cells = []
    for index, overlaps_period in enumerate(overlaps):
        if not overlaps_period:
            bar_cells.append("")
            continue
        period_start = date.fromisoformat(periods[index]["start"])
        period_end = date.fromisoformat(periods[index]["end"])
        cell_classes = []
        if index == visible_indexes[0] and start_date >= period_start:
            cell_classes.append("bar-start")
        if index == visible_indexes[-1] and due_date <= period_end:
            cell_classes.append("bar-end")
        bar_cells.append(" ".join(cell_classes) or "bar-middle")
    return bar_cells


def _bar_offsets(task: dict, periods: list[dict[str, str]]) -> list[dict[str, float]]:
    """週表示で1区間に複数日が入るとき、バーの端を実際の開始日・期限の位置まで寄せる割合(%)を返す。

    週の途中で終わるタスクが週末まで続いて見えると、遅れているのに予定内と誤解されるため。
    """
    offsets = []
    start_date = date.fromisoformat(task["start_date"]) if task["start_date"] else None
    due_date = date.fromisoformat(task["due_date"]) if task["due_date"] else None
    for period in periods:
        period_start = date.fromisoformat(period["start"])
        period_end = date.fromisoformat(period["end"])
        period_days = (period_end - period_start).days + 1
        left_days = (start_date - period_start).days if start_date and period_start <= start_date <= period_end else 0
        right_days = (period_end - due_date).days if due_date and period_start <= due_date <= period_end else 0
        offsets.append({
            "left": round(left_days / period_days * 100, 2),
            "right": round(right_days / period_days * 100, 2),
        })
    return offsets


def _bar_edges(task: dict, periods: list[dict[str, str]]) -> list[dict[str, bool]]:
    """バーの開始端・終了端がどの表示区間にあるかを返す。"""
    start_date = date.fromisoformat(task["start_date"]) if task["start_date"] else None
    due_date = date.fromisoformat(task["due_date"]) if task["due_date"] else None
    edges = []
    for period in periods:
        period_start = date.fromisoformat(period["start"])
        period_end = date.fromisoformat(period["end"])
        edges.append({
            "start": bool(start_date and period_start <= start_date <= period_end),
            "due": bool(due_date and period_start <= due_date <= period_end),
        })
    return edges


def can_edit_task(db: sqlite3.Connection, user_id: int, task: sqlite3.Row | dict) -> bool:
    """WBSから編集できる担当者だけを許可する。個人案件は本人、共有案件は所属メンバーに限る。"""
    project_id = task["project_id"]
    if project_id is None:
        return task["user_id"] == user_id
    project = projects.get_project(db, project_id)
    if project is None:
        return False
    if not project["is_shared"]:
        return task["user_id"] == user_id
    return projects.get_assignable_project(db, user_id, project_id) is not None


def build_view(
    db: sqlite3.Connection,
    user_id: int,
    *,
    is_manager: bool = False,
    project_id: int | None = None,
    mode: str = "week",
    week: str | None = None,
    status_filter: str = "all",
    signal_filter: str = "all",
    search_query: str = "",
) -> dict:
    """プロジェクトと期間を確認し、WBS画面が必要とする一覧データを返す。"""
    today = clock.today()
    week_start = _week_start(week, today)
    selected_mode = "day"
    selected_status_filter = status_filter if status_filter in ("all", "open", "done") else "all"
    selected_signal_filter = signal_filter if signal_filter in (
        "all", "on-track", "start-late", "late", "none",
    ) else "all"
    normalized_search = search_query.strip()[:100]
    search_key = normalized_search.casefold()
    project_options = projects.list_wbs_projects(db, user_id, is_manager=is_manager)
    selected_project = (
        projects.get_wbs_project(db, user_id, project_id, is_manager=is_manager)
        if project_id else None
    )
    if selected_project is None:
        selected_project = next(
            (project for project in project_options if project["status"] == "active"),
            project_options[0] if project_options else None,
        )

    periods = _periods(selected_mode, week_start, today)
    holiday_rows = db.execute(
        "SELECT holiday_date, name FROM team_holidays "
        "WHERE holiday_date >= ? AND holiday_date <= ? "
        "ORDER BY holiday_date",
        (
            periods[0]["start"] if periods else week_start.isoformat(),
            periods[-1]["end"] if periods else week_start.isoformat(),
        ),
    ).fetchall()
    team_holidays = {row["holiday_date"]: row["name"] for row in holiday_rows}
    for period in periods:
        period["holiday_name"] = team_holidays.get(period["start"], "")
        period["holiday"] = period["start"] in team_holidays
    wbs_tasks = []
    member_sections = []
    total_task_count = 0
    if selected_project is not None:
        if selected_project["is_shared"]:
            participants = [
                member for member in projects.list_project_members(db, selected_project["id"])
                if member["status"] == "accepted"
            ]
            participant_ids = sorted({
                member["user_id"] for member in participants if member["user_id"] is not None
            })
            rows = []
            if participant_ids:
                placeholders = ",".join("?" for _ in participant_ids)
                rows = db.execute(
                    f"""SELECT t.*, u.name AS assignee_name FROM tasks t
                        JOIN users u ON u.id = t.user_id
                        WHERE t.project_id = ? AND t.user_id IN ({placeholders})""",
                    [selected_project["id"], *participant_ids],
                ).fetchall()
        else:
            rows = db.execute(
                """SELECT t.*, u.name AS assignee_name FROM tasks t
                   JOIN users u ON u.id = t.user_id
                   WHERE t.user_id = ? AND t.project_id = ?""",
                (user_id, selected_project["id"]),
            ).fetchall()
        enriched_tasks = tasks.enrich(db, rows)
        total_task_count = len(enriched_tasks)
        for task in enriched_tasks:
            if selected_project["is_shared"]:
                for private_field in ("memo", "blocker_note", "waiting_note", "tags", "tag_text"):
                    task.pop(private_field, None)
            task["schedule_label"], task["schedule_class"] = _schedule_signal(task, today)
            task["bar_cells"] = _bar_cells(task, periods)
            task["bar_offsets"] = _bar_offsets(task, periods)
            task["bar_edges"] = _bar_edges(task, periods)
        enriched_tasks = [
            task for task in enriched_tasks
            if (selected_status_filter == "all"
                or (selected_status_filter == "open" and task["status"] != "done")
                or (selected_status_filter == "done" and task["status"] == "done"))
            and (selected_signal_filter == "all" or task["schedule_class"] == selected_signal_filter)
            and (not search_key or search_key in task["title"].casefold())
        ]
        sort_task = lambda task: (
            task["start_date"] or task["due_date"] or "9999-12-31",
            task["due_date"] or "9999-12-31",
            task["id"],
        )
        if selected_project["is_shared"]:
            tasks_by_member: dict[int, list[dict]] = {}
            for task in enriched_tasks:
                tasks_by_member.setdefault(task["user_id"], []).append(task)
            names_by_id = {member["user_id"]: member["name"] for member in participants}
            ordered_member_ids = sorted(
                names_by_id,
                key=lambda member_id: (names_by_id[member_id], member_id),
            )
            for member_id in ordered_member_ids:
                member_tasks = tasks.arrange_as_tree(
                    tasks_by_member.get(member_id, []), sort_task, sort_task,
                )
                member_sections.append({
                    "id": member_id,
                    "name": names_by_id[member_id],
                    "tasks": member_tasks,
                })
                wbs_tasks.extend(member_tasks)
        else:
            wbs_tasks = tasks.arrange_as_tree(enriched_tasks, sort_task, sort_task)

    return {
        "projects": project_options,
        "project": selected_project,
        "tasks": wbs_tasks,
        "member_sections": member_sections,
        "total_task_count": total_task_count,
        "status_filter": selected_status_filter,
        "signal_filter": selected_signal_filter,
        "search_query": normalized_search,
        "periods": periods,
        "mode": selected_mode,
        "week_start": week_start.isoformat(),
        "previous_week": (week_start - timedelta(days=21)).isoformat(),
        "next_week": (week_start + timedelta(days=21)).isoformat(),
        "previous_week_1": (week_start - timedelta(days=7)).isoformat(),
        "previous_week_3": (week_start - timedelta(days=21)).isoformat(),
        "next_week_1": (week_start + timedelta(days=7)).isoformat(),
        "next_week_3": (week_start + timedelta(days=21)).isoformat(),
        "team_holidays": [
            {"holiday_date": row["holiday_date"], "name": row["name"]}
            for row in db.execute(
                "SELECT holiday_date, name FROM team_holidays ORDER BY holiday_date"
            ).fetchall()
        ],
        "today": today.isoformat(),
    }