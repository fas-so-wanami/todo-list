from datetime import date

from app import clock, db as database, projects, tasks, wbs


def test_week_view_uses_four_weeks_from_monday_and_builds_plan_bars(db, monkeypatch):
    monkeypatch.setattr(clock, "today", lambda: date(2026, 10, 29))
    project_id = projects.create_project(db, 1, "週表示案件")
    parent = tasks.create_task(
        db, 1, "親", project_id=project_id, start_date="2026-10-28", due_date="2026-11-10",
    )
    child = tasks.create_task(
        db, 1, "子", parent_id=parent, start_date="2026-11-02", due_date="2026-11-04",
    )

    view = wbs.build_view(db, 1, project_id=project_id, mode="week")

    assert view["week_start"] == "2026-10-26"
    assert [period["label"] for period in view["periods"]] == [
        "10/26 週", "11/2 週", "11/9 週", "11/16 週",
    ]
    assert [period["today_position"] for period in view["periods"]] == [50.0, None, None, None]
    assert view["previous_week"] == "2026-10-19"
    assert view["next_week"] == "2026-11-02"
    assert [task["id"] for task in view["tasks"]] == [parent, child]
    assert view["tasks"][0]["bar_cells"] == ["bar-start", "bar-middle", "bar-end", ""]
    assert view["tasks"][1]["bar_cells"] == ["", "bar-start bar-end", "", ""]
    # 週表示でも、バーは週の中の開始日・期限の位置で止まる
    assert view["tasks"][0]["bar_offsets"][0] == {"left": round(2 / 7 * 100, 2), "right": 0.0}
    assert view["tasks"][0]["bar_offsets"][2] == {"left": 0.0, "right": round(5 / 7 * 100, 2)}
    assert view["tasks"][1]["bar_offsets"][1] == {
        "left": 0.0, "right": round(4 / 7 * 100, 2),
    }


def test_week_view_renders_bar_positions_inside_the_week(client, db_path):
    connection = database.connect(db_path)
    try:
        project_id = projects.create_project(connection, 1, "位置確認")
        tasks.create_task(
            connection, 1, "週の途中で終わる", project_id=project_id,
            start_date="2026-10-27", due_date="2026-10-28",
        )
        connection.commit()
    finally:
        connection.close()

    response = client.get(f"/wbs?project_id={project_id}&mode=week&week=2026-10-26")

    assert 'style="--bar-left: 14.29%; --bar-right: 57.14%"' in response.text


def test_day_view_uses_selected_week_and_keeps_tasks_without_dates(db, monkeypatch):
    monkeypatch.setattr(clock, "today", lambda: date(2026, 10, 29))
    project_id = projects.create_project(db, 1, "日表示案件")
    task_id = tasks.create_task(db, 1, "日付なし", project_id=project_id)
    spanning_task_id = tasks.create_task(
        db, 1, "期間外へ続く", project_id=project_id,
        start_date="2026-10-30", due_date="2026-11-20",
    )

    view = wbs.build_view(db, 1, project_id=project_id, mode="day", week="2026-11-04")

    assert len(view["periods"]) == 7
    assert view["week_start"] == "2026-11-02"
    assert view["periods"][0]["label"] == "11/2(月)"
    assert view["periods"][-1]["label"] == "11/8(日)"
    assert all(period["today_position"] is None for period in view["periods"])
    undated_task = next(task for task in view["tasks"] if task["id"] == task_id)
    assert undated_task["schedule_label"] == "判定なし"
    assert undated_task["bar_cells"] == ["", "", "", "", "", "", ""]
    spanning_task = next(task for task in view["tasks"] if task["id"] == spanning_task_id)
    assert spanning_task["bar_cells"] == ["bar-middle"] * 7


def test_schedule_signals_use_each_tasks_own_dates_and_separate_completion(db, monkeypatch):
    monkeypatch.setattr(clock, "today", lambda: date(2026, 10, 29))
    project_id = projects.create_project(db, 1, "信号案件")
    overdue = tasks.create_task(
        db, 1, "期限超過", project_id=project_id, start_date="2026-10-20", due_date="2026-10-28",
    )
    start_late = tasks.create_task(
        db, 1, "開始予定超過", project_id=project_id, start_date="2026-10-28", due_date="2026-11-06",
    )
    on_track = tasks.create_task(
        db, 1, "遅れなし", project_id=project_id, start_date="2026-10-29", due_date="2026-11-06",
    )
    completed = tasks.create_task(
        db, 1, "完了", project_id=project_id, start_date="2026-10-20", due_date="2026-10-28",
    )
    tasks.set_status(db, completed, "done")

    view = wbs.build_view(db, 1, project_id=project_id)
    signals = {task["title"]: (task["schedule_label"], task["schedule_class"]) for task in view["tasks"]}

    assert signals == {
        "期限超過": ("期限超過", "late"),
        "開始予定超過": ("開始予定超過", "start-late"),
        "遅れなし": ("遅れなし", "on-track"),
        "完了": ("完了", "done"),
    }


def test_project_selection_includes_closed_projects_and_rejects_other_users(db):
    closed_project = projects.create_project(db, 1, "終了案件")
    projects.set_project_closed(db, 1, closed_project, True)
    db.execute("INSERT INTO users (id, name) VALUES (?, ?)", (2, "別の利用者"))
    other_project = projects.create_project(db, 2, "別の人の案件")

    view = wbs.build_view(db, 1, project_id=closed_project)
    invalid_view = wbs.build_view(db, 1, project_id=other_project)

    assert view["project"]["status"] == "closed"
    assert view["project"]["name"] == "終了案件"
    assert invalid_view["project"]["id"] == closed_project


def test_status_signal_and_text_filters_combine_and_keep_matching_child_context(db, monkeypatch):
    monkeypatch.setattr(clock, "today", lambda: date(2026, 10, 29))
    project_id = projects.create_project(db, 1, "絞り込み案件")
    parent = tasks.create_task(db, 1, "進行中の親", project_id=project_id)
    matching_child = tasks.create_task(
        db, 1, "認証APIの確認", parent_id=parent,
        start_date="2026-10-28", due_date="2026-11-06",
    )
    done_child = tasks.create_task(db, 1, "完了した検査", parent_id=parent)
    tasks.set_status(db, matching_child, "doing")
    tasks.set_status(db, done_child, "done")
    overdue_task = tasks.create_task(
        db, 1, "別の期限超過", project_id=project_id,
        start_date="2026-10-20", due_date="2026-10-28",
    )

    open_view = wbs.build_view(db, 1, project_id=project_id, status_filter="open")
    done_view = wbs.build_view(db, 1, project_id=project_id, status_filter="done")
    late_view = wbs.build_view(db, 1, project_id=project_id, signal_filter="late")
    search_view = wbs.build_view(
        db, 1, project_id=project_id, status_filter="open", search_query=" 認証api ",
    )

    assert {task["id"] for task in open_view["tasks"]} == {parent, matching_child, overdue_task}
    assert {task["id"] for task in done_view["tasks"]} == {done_child}
    assert [task["id"] for task in late_view["tasks"]] == [overdue_task]
    assert [task["id"] for task in search_view["tasks"]] == [matching_child]
    assert search_view["tasks"][0]["depth"] == 0
    assert search_view["tasks"][0]["parent_title"] == "進行中の親"
    assert search_view["search_query"] == "認証api"


def test_wbs_route_renders_dedicated_page_tabs_and_project_tasks(client, db_path):
    connection = database.connect(db_path)
    try:
        project_id = projects.create_project(connection, 1, "WBS案件")
        parent = tasks.create_task(
            connection, 1, "親タスク", project_id=project_id,
            start_date="2026-10-28", due_date="2026-11-06",
        )
        tasks.create_task(
            connection, 1, "子タスク", parent_id=parent,
            start_date="2026-10-29", due_date="2026-11-02",
        )
        connection.commit()
    finally:
        connection.close()

    response = client.get(f"/wbs?project_id={project_id}")

    assert response.status_code == 200
    assert 'aria-current=page>WBS</a>' in response.text
    assert "WBS案件のWBS" in response.text
    assert "親タスク" in response.text
    assert "子タスク" in response.text
    assert "遅れなし" in response.text
    assert 'class="wbs-bar bar-start' in response.text


def test_wbs_route_marks_closed_project_and_supports_day_mode(client, db_path):
    connection = database.connect(db_path)
    try:
        project_id = projects.create_project(connection, 1, "終了WBS案件")
        projects.set_project_closed(connection, 1, project_id, True)
        tasks.create_task(connection, 1, "日付なしタスク", project_id=project_id)
        connection.commit()
    finally:
        connection.close()

    response = client.get(f"/wbs?project_id={project_id}&mode=day&week=2026-10-29")

    assert "終了済みプロジェクト" in response.text
    assert "日付なしタスク" in response.text
    assert "判定なし" in response.text
    assert "10/26(月)" in response.text
    assert "11/1(日)" in response.text
    assert '<span class="wbs-today-label">今日</span>' in response.text
    assert response.text.count('class="wbs-today-marker"') == 2
    assert "--today-position: 50.0%" in response.text


def test_wbs_route_applies_filters_and_keeps_them_when_switching_period(client, db_path):
    connection = database.connect(db_path)
    try:
        project_id = projects.create_project(connection, 1, "フィルタ案件")
        parent = tasks.create_task(connection, 1, "親項目", project_id=project_id)
        overdue_child = tasks.create_task(
            connection, 1, "対象API確認", parent_id=parent,
            start_date="2026-10-20", due_date="2026-10-28",
        )
        tasks.create_task(
            connection, 1, "別の未完了", project_id=project_id,
            start_date="2026-10-29", due_date="2026-11-06",
        )
        completed = tasks.create_task(connection, 1, "完了項目", project_id=project_id)
        tasks.set_status(connection, completed, "done")
        connection.commit()
    finally:
        connection.close()

    response = client.get(
        f"/wbs?project_id={project_id}&mode=day&week=2026-10-26&status=open&signal=late&q=API",
    )

    assert response.status_code == 200
    assert "1 / 4 件を表示" in response.text
    assert 'name="status"' in response.text
    assert 'name="signal"' in response.text
    assert 'name="q" type="search" value="API"' in response.text
    assert "対象API確認" in response.text
    assert "親項目 ›" in response.text
    assert "別の未完了" not in response.text
    assert "完了項目" not in response.text
    assert f"mode=week&amp;week=2026-10-26&amp;status=open&amp;signal=late&amp;q=API" in response.text


def test_shared_wbs_groups_participants_and_keeps_private_memo_out(db):
    db.executemany(
        "INSERT INTO users (id, name, email) VALUES (?, ?, ?)",
        [
            (2, "メンバーA", "member-a@example.test"),
            (3, "メンバーB", "member-b@example.test"),
            (4, "見学者", "viewer@example.test"),
        ],
    )
    project_id = projects.create_project(db, 1, "共有案件", is_shared=True)
    for email in ("member-a@example.test", "member-b@example.test"):
        projects.add_project_members(
            db, 1, project_id, [email], allowed_emails={email},
        )
        projects.respond_to_invitation(db, email, project_id, accept=True)
    tasks.create_task(
        db, 2, "Aの作業", project_id=project_id, memo="個人メモ",
        start_date="2026-10-29", due_date="2026-11-06",
    )
    tasks.create_task(
        db, 3, "Bの作業", project_id=project_id,
        start_date="2026-10-30", due_date="2026-11-07",
    )

    view = wbs.build_view(db, 2, project_id=project_id)
    manager_view = wbs.build_view(db, 4, project_id=project_id, is_manager=True)
    outsider_view = wbs.build_view(db, 4, project_id=project_id)

    assert [section["name"] for section in view["member_sections"]] == ["メンバーA", "メンバーB", "自分"]
    assert [task["title"] for task in view["tasks"]] == ["Aの作業", "Bの作業"]
    assert [task["assignee_name"] for task in view["tasks"]] == ["メンバーA", "メンバーB"]
    assert all("memo" not in task and "blocker_note" not in task for task in view["tasks"])
    assert manager_view["project"]["id"] == project_id
    assert outsider_view["project"] is None


def test_shared_wbs_renders_open_member_sections_with_independent_storage_keys(client, db_path):
    connection = database.connect(db_path)
    try:
        project_id = projects.create_project(connection, 1, "開閉確認案件", is_shared=True)
        member_ids = {}
        for name, email in (
            ("メンバーA", "collapse-a-wbs@example.test"),
            ("メンバーB", "collapse-b-wbs@example.test"),
        ):
            cursor = connection.execute(
                "INSERT INTO users (name, email) VALUES (?, ?)", (name, email),
            )
            member_ids[email] = cursor.lastrowid
            projects.add_project_members(
                connection, 1, project_id, [email], allowed_emails={email},
            )
            projects.respond_to_invitation(connection, email, project_id, accept=True)
        tasks.create_task(connection, 1, "作成者のタスク", project_id=project_id)
        tasks.create_task(
            connection, member_ids["collapse-a-wbs@example.test"], "メンバーAのタスク",
            project_id=project_id,
        )
        connection.commit()
    finally:
        connection.close()

    response = client.get(f"/wbs?project_id={project_id}")

    assert response.status_code == 200
    assert response.text.count('data-wbs-member-section') == 3
    assert response.text.count('class="wbs-member-section" open') == 3
    assert f'data-project-id="{project_id}"' in response.text
    assert 'data-member-id="1"' in response.text
    assert "メンバーA" in response.text
    assert "メンバーB" in response.text
    assert "メンバーAのタスク" in response.text
    assert "作成者のタスク" in response.text
    assert "0 件" in response.text


def test_shared_project_tasks_inherit_shared_project_to_children(db):
    db.execute(
        "INSERT INTO users (id, name, email) VALUES (?, ?, ?)",
        (2, "別のメンバー", "member@example.test"),
    )
    shared_id = projects.create_project(db, 1, "共有親子", is_shared=True)
    projects.add_project_members(
        db, 1, shared_id, ["member@example.test"], allowed_emails={"member@example.test"},
    )
    projects.respond_to_invitation(db, "member@example.test", shared_id, accept=True)
    parent = tasks.create_task(db, 2, "共有の親", project_id=shared_id)
    child = tasks.create_task(db, 2, "共有の子", parent_id=parent)

    assert db.execute("SELECT project_id FROM tasks WHERE id = ?", (child,)).fetchone()[0] == shared_id
    view = wbs.build_view(db, 2, project_id=shared_id)
    assert [task["id"] for task in view["tasks"]] == [parent, child]