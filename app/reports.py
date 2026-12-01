"""日報: タスク一覧で選んだタスクに作業時間を付け、勤務形態・休暇・備考と合わせて提出する。

- 1人1日1件。入力は下書きとして自動保存し、ブラウザバックしても消えない。
- 提出後も修正できる。修正すると「修正あり(未提出)」になり、再提出で確定する。
- タスクごとの作業時間は time_logs にも書き込み、長時間化(累計5時間以上)の判定に使う。
- 「作業時間」と「勤務形態・休暇など」は、それぞれ別のON/OFFで入力欄を出すか選べる(どちらも任意)。
  OFFのときはその項目を選ばなくても提出できる。ON/OFFは日報ごとに保存し、次に開いたときも覚えている。
  まだ一度も開いていない日は両方ONから始まる。
"""
import re
import sqlite3
from datetime import date

from app import clock, daily, tasks

BASE_WORK_MINUTES = 7 * 60 + 45  # 基本勤務時間(休憩を除く実働)
MAX_MINUTES_PER_TASK = 24 * 60
WORK_STYLE_LABELS = {"office": "出社", "telework": "テレワーク"}
EARLY_LEAVE = "早退"
EXCLUSIVE_LEAVE_TYPES = ("時間休", "午前休", "午後休")  # 同じ日に2つ以上付くことはない
LEAVE_TYPES = (EARLY_LEAVE, *EXCLUSIVE_LEAVE_TYPES)
STATUS_LABELS = {"draft": "下書き", "submitted": "提出済み", "modified": "修正あり(未提出)"}

_HHMM_PATTERN = re.compile(r"^\s*(\d{1,2})\s*[:：]\s*(\d{1,2})\s*$")
_HOURS_PATTERN = re.compile(r"^\s*(\d{1,2})\s*$")


def parse_hhmm(text: str | None) -> int | None:
    """「1:30」「1：30」「2」(時間のみ)を分に変換する。空欄は 0、読めない値は None。"""
    if text is None or not text.strip():
        return 0
    matched = _HHMM_PATTERN.match(text)
    if matched:
        hours, minutes = int(matched.group(1)), int(matched.group(2))
        if minutes >= 60:
            return None
        return min(hours * 60 + minutes, MAX_MINUTES_PER_TASK)
    matched = _HOURS_PATTERN.match(text)
    if matched:
        return min(int(matched.group(1)) * 60, MAX_MINUTES_PER_TASK)
    return None


def format_hhmm(minutes: int | None, signed: bool = False) -> str:
    """分を「7:45」の形にする。signed=True なら「+0:30」「−1:00」のように符号を付ける。"""
    minutes = minutes or 0
    sign = ""
    if signed:
        sign = "+" if minutes > 0 else ("−" if minutes < 0 else "±")
    hours, rest_minutes = divmod(abs(minutes), 60)
    return f"{sign}{hours}:{rest_minutes:02d}"


def parse_leave_types(text: str) -> list[str]:
    return [name for name in (text or "").split(",") if name in LEAVE_TYPES]


def normalize_leave_types(names: list[str]) -> list[str]:
    """休暇などを決まった順に並べる。時間休・午前休・午後休は排他なので、複数あれば最後に指定されたものだけ残す。"""
    exclusive_names = [name for name in names if name in EXCLUSIVE_LEAVE_TYPES]
    kept = {name for name in names if name == EARLY_LEAVE}
    if exclusive_names:
        kept.add(exclusive_names[-1])
    return [name for name in LEAVE_TYPES if name in kept]


def toggle_time_tracking(db: sqlite3.Connection, user_id: int, report_date: date) -> bool:
    """「作業時間」の入力欄を出すかを切り替え、切り替え後のON/OFFを返す。"""
    report = get_or_create_report(db, user_id, report_date)
    enabled = not report["time_tracking_enabled"]
    db.execute(
        "UPDATE daily_reports SET time_tracking_enabled = ? WHERE id = ? AND user_id = ?",
        (int(enabled), report["id"], user_id),
    )
    _touch(db, report["id"])
    return enabled


def toggle_details(db: sqlite3.Connection, user_id: int, report_date: date) -> bool:
    """「勤務形態・休暇など」の入力欄を出すかを切り替え、切り替え後のON/OFFを返す。"""
    report = get_or_create_report(db, user_id, report_date)
    enabled = not report["details_enabled"]
    db.execute(
        "UPDATE daily_reports SET details_enabled = ? WHERE id = ? AND user_id = ?",
        (int(enabled), report["id"], user_id),
    )
    _touch(db, report["id"])
    return enabled


def find_report(db: sqlite3.Connection, user_id: int, report_date: date) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM daily_reports WHERE user_id = ? AND report_date = ?",
        (user_id, report_date.isoformat()),
    ).fetchone()


def get_or_create_report(db: sqlite3.Connection, user_id: int, report_date: date) -> sqlite3.Row:
    db.execute(
        "INSERT OR IGNORE INTO daily_reports (user_id, report_date, updated_at) VALUES (?, ?, ?)",
        (user_id, report_date.isoformat(), clock.now_iso()),
    )
    return find_report(db, user_id, report_date)


def report_task_ids(db: sqlite3.Connection, user_id: int, report_date: date) -> set[int]:
    return {row["task_id"] for row in db.execute(
        "SELECT i.task_id FROM daily_report_items i JOIN daily_reports r ON r.id = i.report_id "
        "WHERE r.user_id = ? AND r.report_date = ?",
        (user_id, report_date.isoformat()),
    )}


def add_auto_candidate(db: sqlite3.Connection, user_id: int, task_id: int, report_date: date) -> bool:
    """開始・完了したタスクを日報へ一度だけ追加し、手で外した日は戻さない。"""
    task = tasks.get_owned_task(db, user_id, task_id)
    if task is None:
        return False
    date_text = report_date.isoformat()
    if db.execute(
        "SELECT 1 FROM daily_report_exclusions WHERE user_id = ? AND task_id = ? AND report_date = ?",
        (user_id, task_id, date_text),
    ).fetchone():
        return False
    report = get_or_create_report(db, user_id, report_date)
    logged_minutes = daily.get_minutes(db, task_id, report_date) or 0
    inserted = db.execute(
        "INSERT OR IGNORE INTO daily_report_items (report_id, task_id, minutes) VALUES (?, ?, ?)",
        (report["id"], task_id, logged_minutes),
    ).rowcount
    if inserted:
        _touch(db, report["id"])
    return bool(inserted)


def _touch(db: sqlite3.Connection, report_id: int) -> None:
    """内容が変わったことを記録する。提出済みなら「修正あり(未提出)」にする。"""
    db.execute(
        "UPDATE daily_reports SET updated_at = ?, "
        "has_unsubmitted_changes = CASE WHEN submitted_at IS NULL THEN 0 ELSE 1 END WHERE id = ?",
        (clock.now_iso(), report_id),
    )


def toggle_item(db: sqlite3.Connection, user_id: int, task_id: int, report_date: date) -> bool:
    """タスクを日報に入れる/外す。入れたら True。既に作業時間の記録があればそれを初期値にする。"""
    task = tasks.get_task(db, task_id)
    if task is None or task["user_id"] != user_id:
        return False
    report = get_or_create_report(db, user_id, report_date)
    if task_id in report_task_ids(db, user_id, report_date):
        remove_item(db, user_id, task_id, report_date)
        return False
    db.execute(
        "DELETE FROM daily_report_exclusions WHERE user_id = ? AND task_id = ? AND report_date = ?",
        (user_id, task_id, report_date.isoformat()),
    )
    logged_minutes = daily.get_minutes(db, task_id, report_date) or 0
    db.execute(
        "INSERT INTO daily_report_items (report_id, task_id, minutes) VALUES (?, ?, ?)",
        (report["id"], task_id, logged_minutes),
    )
    _touch(db, report["id"])
    return True


def remove_item(db: sqlite3.Connection, user_id: int, task_id: int, report_date: date) -> None:
    report = find_report(db, user_id, report_date)
    if report is None:
        return
    deleted = db.execute(
        "DELETE FROM daily_report_items WHERE report_id = ? AND task_id = ?", (report["id"], task_id)
    ).rowcount
    if deleted:
        db.execute(
            "INSERT OR IGNORE INTO daily_report_exclusions (user_id, task_id, report_date) VALUES (?, ?, ?)",
            (user_id, task_id, report_date.isoformat()),
        )
        daily.set_minutes(db, task_id, report_date, 0)
        _touch(db, report["id"])


def save_draft(
    db: sqlite3.Connection,
    user_id: int,
    report_date: date,
    minutes_by_task_id: dict[int, int],
    work_style: str | None,
    leave_types: list[str] | None,
    comment: str,
) -> None:
    """入力内容を保存する。内容が変わったときだけ「変更あり」として記録する(提出後の「修正あり」判定に使う)。

    作業時間は「作業時間」ON/OFFがOFFのときは入力欄が無いため、minutes_by_task_id が空のまま届く(既存の記録は消さない)。
    work_style・leave_types は「勤務形態・休暇など」ON/OFFがOFFのときは None が届く。その場合は今の値をそのまま保ち、意図せず消さない。
    """
    report = get_or_create_report(db, user_id, report_date)
    changed = False

    new_fields = {
        "work_style": work_style if work_style in WORK_STYLE_LABELS else report["work_style"],
        "leave_types": ",".join(normalize_leave_types(leave_types)) if leave_types is not None else report["leave_types"],
        "comment": comment.strip()[:2000],
    }
    if any(report[column] != value for column, value in new_fields.items()):
        db.execute(
            "UPDATE daily_reports SET work_style = ?, leave_types = ?, comment = ? WHERE id = ?",
            (new_fields["work_style"], new_fields["leave_types"], new_fields["comment"], report["id"]),
        )
        changed = True

    current_minutes = {row["task_id"]: row["minutes"] for row in db.execute(
        "SELECT task_id, minutes FROM daily_report_items WHERE report_id = ?", (report["id"],))}
    for task_id, minutes in minutes_by_task_id.items():
        if task_id not in current_minutes or current_minutes[task_id] == minutes:
            continue
        db.execute(
            "UPDATE daily_report_items SET minutes = ? WHERE report_id = ? AND task_id = ?",
            (minutes, report["id"], task_id),
        )
        daily.set_minutes(db, task_id, report_date, minutes)
        changed = True

    if changed:
        _touch(db, report["id"])


def submit(db: sqlite3.Connection, user_id: int, report_date: date) -> None:
    report = get_or_create_report(db, user_id, report_date)
    now = clock.now_iso()
    _replace_submission_snapshot(
        db, report, now,
        time_tracking_enabled=bool(report["time_tracking_enabled"]),
        details_enabled=bool(report["details_enabled"]),
    )
    db.execute(
        "UPDATE daily_reports SET submitted_at = ?, updated_at = ?, has_unsubmitted_changes = 0 WHERE id = ?",
        (now, now, report["id"]),
    )


def _replace_submission_snapshot(
    db: sqlite3.Connection,
    report: sqlite3.Row,
    submitted_at: str,
    *,
    time_tracking_enabled: bool | None = None,
    details_enabled: bool | None = None,
) -> None:
    """提出時点の入力内容を別保存し、修正中の下書きに影響されないようにする。"""
    db.execute(
        """INSERT INTO daily_report_snapshots
           (report_id, user_id, report_date, work_style, leave_types, comment, submitted_at,
            time_tracking_enabled, details_enabled)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(report_id) DO UPDATE SET
               user_id = excluded.user_id,
               report_date = excluded.report_date,
               work_style = excluded.work_style,
               leave_types = excluded.leave_types,
               comment = excluded.comment,
               submitted_at = excluded.submitted_at,
               time_tracking_enabled = excluded.time_tracking_enabled,
               details_enabled = excluded.details_enabled""",
        (
            report["id"], report["user_id"], report["report_date"], report["work_style"],
            report["leave_types"], report["comment"], submitted_at,
            int(time_tracking_enabled) if time_tracking_enabled is not None else None,
            int(details_enabled) if details_enabled is not None else None,
        ),
    )
    db.execute(
        "DELETE FROM daily_report_snapshot_items WHERE user_id = ? AND report_id = ?",
        (report["user_id"], report["id"]),
    )
    db.execute(
        """INSERT INTO daily_report_snapshot_items
           (report_id, user_id, source_task_id, task_title, parent_title, minutes)
           SELECT ?, ?, t.id, t.title, COALESCE(p.title, ''), i.minutes
           FROM daily_report_items i
           JOIN tasks t ON t.id = i.task_id AND t.user_id = ?
           LEFT JOIN tasks p ON p.id = t.parent_id AND p.user_id = t.user_id
           WHERE i.report_id = ?""",
        (report["id"], report["user_id"], report["user_id"], report["id"]),
    )


def get_submission_snapshot(
    db: sqlite3.Connection, user_id: int, report_date: date,
) -> dict | None:
    """本人の日付に対応する最新提出版を、下書きとは独立して返す。"""
    snapshot = db.execute(
        "SELECT * FROM daily_report_snapshots WHERE user_id = ? AND report_date = ?",
        (user_id, report_date.isoformat()),
    ).fetchone()
    if snapshot is None:
        return None
    items = db.execute(
        "SELECT source_task_id, task_title, parent_title, minutes "
        "FROM daily_report_snapshot_items WHERE user_id = ? AND report_id = ? ORDER BY rowid",
        (user_id, snapshot["report_id"]),
    ).fetchall()
    return {**dict(snapshot), "task_items": [dict(item) for item in items]}


def backfill_unchanged_submissions(db: sqlite3.Connection) -> None:
    """提出後に修正されていない旧日報だけを、提出版として安全に初期保存する。"""
    reports = db.execute(
        """SELECT * FROM daily_reports r
           WHERE r.submitted_at IS NOT NULL AND r.has_unsubmitted_changes = 0
             AND NOT EXISTS (
                 SELECT 1 FROM daily_report_snapshots s
                 WHERE s.user_id = r.user_id AND s.report_date = r.report_date
             )
           ORDER BY r.user_id, r.report_date""",
    ).fetchall()
    for report in reports:
        _replace_submission_snapshot(db, report, report["submitted_at"])


def mark_reports_changed_for_task(db: sqlite3.Connection, task_id: int) -> None:
    """削除される親子のタスクが入った日報を、削除前に「変更あり」にする。"""
    report_ids = [row["report_id"] for row in db.execute(
        """SELECT DISTINCT i.report_id FROM daily_report_items i
           JOIN tasks t ON t.id = i.task_id
           WHERE t.id = ? OR t.parent_id = ?""", (task_id, task_id))]
    for report_id in report_ids:
        _touch(db, report_id)


def report_status(report: sqlite3.Row | None) -> str:
    if report is None or report["submitted_at"] is None:
        return "draft"
    return "modified" if report["has_unsubmitted_changes"] else "submitted"


def build_report_view(db: sqlite3.Connection, user_id: int, report_date: date) -> dict:
    """日報画面の表示内容(タスクごとの時間・合計・基本勤務時間との差など)。"""
    report = find_report(db, user_id, report_date)
    item_rows = []
    if report is not None:
        item_rows = db.execute(
            "SELECT t.*, i.minutes AS report_minutes FROM daily_report_items i "
            "JOIN tasks t ON t.id = i.task_id WHERE i.report_id = ?",
                        (report["id"],),
        ).fetchall()
    items = tasks.enrich(db, item_rows)
    today_iso = clock.today().isoformat()
    items.sort(key=lambda task: (task["status"] != "done", *tasks.sort_key(task, today_iso)))

    total_minutes = sum(item["report_minutes"] for item in items)
    status = report_status(report)
    return {
        "report_date": report_date,
        "task_items": items,
        "work_style": report["work_style"] if report else "office",
        "leave_types": parse_leave_types(report["leave_types"]) if report else [],
        "comment": report["comment"] if report else "",
        # 初めて開く日(レコード未作成)はON(1)から始める
        "time_tracking_enabled": bool(report["time_tracking_enabled"]) if report else True,
        "details_enabled": bool(report["details_enabled"]) if report else True,
        "submitted_at": report["submitted_at"] if report else None,
        "updated_at": report["updated_at"] if report else None,
        "status": status,
        "status_label": STATUS_LABELS[status],
        "total_minutes": total_minutes,
        "base_minutes": BASE_WORK_MINUTES,
        "overtime_minutes": total_minutes - BASE_WORK_MINUTES,
    }


def list_recent_reports(db: sqlite3.Connection, user_id: int, limit: int = 14) -> list[dict]:
    rows = db.execute(
        "SELECT * FROM daily_reports WHERE user_id = ? ORDER BY report_date DESC LIMIT ?", (user_id, limit)
    ).fetchall()
    return [
        {"report_date": date.fromisoformat(row["report_date"]), "status": report_status(row),
         "status_label": STATUS_LABELS[report_status(row)]}
        for row in rows
    ]
