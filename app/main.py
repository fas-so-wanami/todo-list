"""FastAPIアプリ本体(ルーティングと画面の組み立て)。"""
import threading
import sqlite3
import mimetypes
from collections.abc import Generator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, TypeAlias
from datetime import date, timedelta
from urllib.parse import urlencode, urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import auth, blockers, clock, daily, db as database, projects, report_review, reports, tasks, team, wbs
from app.version import compute_app_version
from app.ai import actions as ai_actions

BASE_DIR = Path(__file__).resolve().parent
LOCAL_HOSTNAMES = ("127.0.0.1", "localhost")
WEEKDAY_NAMES = "月火水木金土日"
# 「アプリとしてインストール」ボタンを出すか。ローカル(127.0.0.1)で入れると、Azure に移ったときに入れ直しになるため、
# Azure に載せるまでは出さない(2026-10-28 決定)。小さく使う目的はミニ表示で果たす。
SHOW_INSTALL_BUTTON = False


def format_duration(minutes: int | None) -> str:
    if not minutes:
        return "0分"
    hours, rest_minutes = divmod(minutes, 60)
    if hours and rest_minutes:
        return f"{hours}時間{rest_minutes}分"
    return f"{hours}時間" if hours else f"{rest_minutes}分"


def format_clock_time(iso_text: str | None) -> str:
    return iso_text[11:16] if iso_text else ""


def format_long_date(target_date: date) -> str:
    return f"{target_date.year}年{target_date.month}月{target_date.day}日({WEEKDAY_NAMES[target_date.weekday()]})"


def format_today() -> str:
    return format_long_date(clock.today())


def format_month_day(value: date | str | None) -> str:
    """「10/27(月)」の形にする。"""
    if not value:
        return ""
    target_date = date.fromisoformat(value[:10]) if isinstance(value, str) else value
    return f"{target_date.month}/{target_date.day}({WEEKDAY_NAMES[target_date.weekday()]})"


def parse_report_date(text: str) -> date:
    """日報の日付指定。読めない値や未来の日付は今日として扱う。"""
    try:
        target_date = date.fromisoformat(text)
    except ValueError:
        return clock.today()
    return min(target_date, clock.today())


def get_db(request: Request) -> Generator[sqlite3.Connection, None, None]:
    """要求ごとにDBを開き、成功時は保存、失敗時は取り消して必ず閉じる。"""
    connection = database.connect(request.app.state.db_path)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# 応答を返す前にコミットされるよう scope="function" を指定する
Database: TypeAlias = Annotated[sqlite3.Connection, Depends(get_db, scope="function")]


def view_state(tag: str = "", view: str = "", q: str = "") -> dict:
    """どの画面から操作したか。ミニ表示(view=mini)から押した操作はミニ表示を描き直す。"""
    return {"tag": tag, "q": q.strip()[:100], "view": view if view in ("mini", "archive") else "board"}


ViewState: TypeAlias = Annotated[dict, Depends(view_state)]


def owned_task(task_id: int, request: Request, db: Database) -> sqlite3.Row | None:
    """操作の対象がログイン中の本人のタスクかを確かめる。"""
    return tasks.get_owned_task(db, request.state.user_id, task_id)


OwnedTask: TypeAlias = Annotated[sqlite3.Row | None, Depends(owned_task)]


def create_app(db_path: Path | str | None = None) -> FastAPI:
    resolved_db_path = db_path or database.resolve_db_path()
    auth_settings = auth.load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database.init_db(resolved_db_path)
        identity_connection = database.connect(resolved_db_path)
        try:
            auth.initialize_users(identity_connection, resolved_db_path, auth_settings)
            identity_connection.commit()
        except Exception:
            identity_connection.rollback()
            raise
        finally:
            identity_connection.close()
        # 他プロセス(MCPサーバー)による更新を検知するための接続。PRAGMA data_version は
        # この接続以外からのコミットで値が変わる。
        app.state.version_connection = database.connect(resolved_db_path)
        yield
        app.state.version_connection.close()

    app = FastAPI(title="ToDoリスト", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db_path = resolved_db_path
    app.state.auth_settings = auth_settings
    version_lock = threading.Lock()
    # DNSリバインディング対策: ローカルのホスト名以外へのアクセスは拒否する
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(LOCAL_HOSTNAMES))
    # 応答を圧縮する(画面の HTML は約 1/10 になる)。App Service の無料プランは 1 日の通信量に上限(165MB)があるため
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    # Windowsのファイル関連付けによらず、JavaScriptとして配信する。
    mimetypes.add_type("text/javascript", ".js")
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    templates = Jinja2Templates(directory=BASE_DIR / "templates")
    templates.env.filters["duration"] = format_duration
    templates.env.filters["clock_time"] = format_clock_time
    templates.env.globals.update(
        STATUS_LABELS=tasks.STATUS_LABELS, LEVEL_LABELS=tasks.LEVEL_LABELS,
        RECURRENCE_LABELS=tasks.RECURRENCE_LABELS,
        WORK_STYLE_LABELS=reports.WORK_STYLE_LABELS, EARLY_LEAVE=reports.EARLY_LEAVE,
        EXCLUSIVE_LEAVE_TYPES=reports.EXCLUSIVE_LEAVE_TYPES, SHOW_INSTALL_BUTTON=SHOW_INSTALL_BUTTON,
    )
    app_version = compute_app_version()
    templates.env.globals["APP_VERSION"] = app_version  # CSS の URL に付けて古いキャッシュを使わせない
    templates.env.filters["hhmm"] = reports.format_hhmm
    templates.env.filters["month_day"] = format_month_day
    @app.middleware("http")
    async def reject_cross_origin_writes(request: Request, call_next):
        # 他サイトのページからローカルAPIへ更新リクエストを送らせない(CSRF対策)。
        # 送信元(Origin)のホスト名とポートが、このアプリ自身(Host)と一致するときだけ通す。
        # 同じ PC の別のポートで動く別のアプリのページからの送信も断る。
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host", ""):
                return JSONResponse({"detail": "許可されていないリクエスト元です"}, status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def identify_request_user(request: Request, call_next):
        path = request.url.path
        if path.startswith("/static/") or path in ("/manifest.webmanifest", "/sw.js"):
            return await call_next(request)
        if auth_settings.mode == "local":
            request.state.user_id = database.DEFAULT_USER_ID
            request.state.user_name = database.DEFAULT_USER_NAME
            request.state.user_email = None
            request.state.is_manager = True
        elif auth_settings.mode == "dev":
            if path in ("/login", "/dev-login", "/logout", "/api/data-version"):
                return await call_next(request)
            selected_user_id = auth.verify_development_user(
                request.cookies.get(auth.DEVELOPMENT_COOKIE_NAME), auth_settings.cookie_secret,
            )
            identity_connection = database.connect(resolved_db_path)
            try:
                development_users = auth.get_development_users(identity_connection, auth_settings)
                current_user = next(
                    (user for user in development_users if user["id"] == selected_user_id), None,
                )
            finally:
                identity_connection.close()
            if current_user is None:
                return RedirectResponse("/login", status_code=303)
            request.state.user_id = current_user["id"]
            request.state.user_name = current_user["name"]
            request.state.user_email = current_user["email"]
            request.state.is_manager = current_user["email"] in auth_settings.manager_emails
        else:
            email = auth.normalize_email(request.headers.get("X-MS-CLIENT-PRINCIPAL-NAME"))
            if not email:
                return HTMLResponse("Microsoft 365でログインしてください。", status_code=401)
            identity_connection = database.connect(resolved_db_path)
            try:
                current_user = auth.resolve_enterprise_user(identity_connection, email, auth_settings)
                identity_connection.commit()
            except Exception:
                identity_connection.rollback()
                raise
            finally:
                identity_connection.close()
            if current_user is None:
                return HTMLResponse("このアプリの利用が許可されていません。", status_code=403)
            request.state.user_id = current_user["id"]
            request.state.user_name = current_user["name"]
            request.state.user_email = current_user["email"]
            request.state.is_manager = email in auth_settings.manager_emails
        return await call_next(request)

    @app.get("/login", response_class=HTMLResponse)
    def development_login_page(request: Request, db: Database):
        if auth_settings.mode != "dev":
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request, "dev_login.html", {
            "request": request,
            "users": auth.get_development_users(db, auth_settings),
        })

    @app.post("/dev-login")
    def select_development_user(db: Database, user_id: str = Form(...)):
        if auth_settings.mode != "dev":
            return RedirectResponse("/login", status_code=303)
        if not user_id.isascii() or not user_id.isdecimal():
            response = RedirectResponse("/login", status_code=303)
            response.delete_cookie(auth.DEVELOPMENT_COOKIE_NAME, path="/")
            return response
        selected_user_id = int(user_id)
        valid_user_ids = {user["id"] for user in auth.get_development_users(db, auth_settings)}
        if selected_user_id not in valid_user_ids:
            response = RedirectResponse("/login", status_code=303)
            response.delete_cookie(auth.DEVELOPMENT_COOKIE_NAME, path="/")
            return response
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            auth.DEVELOPMENT_COOKIE_NAME,
            auth.sign_development_user(selected_user_id, auth_settings.cookie_secret),
            httponly=True, samesite="lax", path="/", max_age=60 * 60 * 8,
        )
        return response

    @app.post("/logout")
    def development_logout():
        if auth_settings.mode != "dev":
            return RedirectResponse("/", status_code=303)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(auth.DEVELOPMENT_COOKIE_NAME, path="/")
        return response

    def build_view_query(state: dict) -> str:
        params = {}
        if state["tag"]:
            params["tag"] = state["tag"]
        if state.get("q"):
            params["q"] = state["q"]
        if state.get("view") == "mini":
            params["view"] = "mini"
        return urlencode(params)

    def base_context(request: Request, view: str) -> dict:
        return {
            "request": request, "view": view, "today_label": format_today(),
            "today_iso": clock.today().isoformat(),
            "current_user_name": getattr(request.state, "user_name", database.DEFAULT_USER_NAME),
            "development_login_enabled": auth_settings.mode == "dev",
            "is_manager": getattr(request.state, "is_manager", False),
        }

    def board_context(
        request: Request, db: sqlite3.Connection, state: dict, notice: dict | None = None,
        highlight: dict | None = None,
    ) -> dict:
        user_id = request.state.user_id
        report_task_ids = reports.report_task_ids(db, user_id, clock.today())
        manageable_projects = projects.list_manageable_projects(
            db, user_id, is_manager=request.state.is_manager,
        )
        project_members_by_id = {
            project["id"]: projects.list_project_members(db, project["id"])
            for project in manageable_projects
            if project["is_shared"] and project["can_manage"]
        }
        board = daily.build_board(
            db, user_id, report_task_ids, state["tag"] or None, state.get("q") or None,
        )
        due_today_tasks = [
            task for task in [*board["today"], *board["others"]]
            if task["status"] != "done" and task["is_due_today"]
        ]
        return {
            **base_context(request, "board"),
            "view_query": build_view_query(state),
            "notice": notice,
            # 直前の操作で完了/追加されたタスク。そのタスクだけ演出アニメーションを再生する。
            "just_completed_id": (highlight or {}).get("completed"),
            "just_completed_parent_id": (highlight or {}).get("completed_parent"),
            "just_added_id": (highlight or {}).get("added"),
            # 相談したい/返事待ちを押した直後は、その行の一言欄を開いておく
            "just_flagged_id": (highlight or {}).get("flagged"),
            "just_waiting_id": (highlight or {}).get("waiting"),
            "edit_draft": (highlight or {}).get("edit_draft"),
            "board": board,
            "due_today_tasks": due_today_tasks,
            "parent_candidates": tasks.list_parent_candidates(db, user_id),
            "project_options": projects.list_assignable_projects(db, user_id),
            "project_edit_options": projects.list_task_project_options(db, user_id),
            "all_projects": manageable_projects,
            "project_members_by_id": project_members_by_id,
            "invite_candidates": auth.invitation_candidates(
                db, auth_settings, exclude_email=request.state.user_email,
            ),
            "pending_project_invitations": projects.list_pending_invitations(
                db, request.state.user_email,
            ),
            "refresh_project_options": (highlight or {}).get("refresh_project_options", False),
            "project_management_open": (highlight or {}).get("project_management_open", False),
            "report_count": len(report_task_ids),
            "tag_names": tasks.list_tag_names(db, user_id),
            "selected_tag": state["tag"],
            "search_query": state.get("q", ""),
        }

    def projects_context(request: Request, db: sqlite3.Connection, notice: dict | None = None) -> dict:
        """プロジェクト画面に必要な一覧・招待・権限をまとめる。"""
        user_id = request.state.user_id
        manageable_projects = projects.list_manageable_projects(
            db, user_id, is_manager=request.state.is_manager,
        )
        project_members_by_id = {
            project["id"]: projects.list_project_members(db, project["id"])
            for project in manageable_projects
            if project["is_shared"]
        }
        for members in project_members_by_id.values():
            for member in members:
                member["is_manager"] = (
                    bool(member["email"])
                    and auth.normalize_email(member["email"]) in auth_settings.manager_emails
                )
        project_summaries = projects.summarize_project_tasks(
            db, user_id, [project["id"] for project in manageable_projects],
        )
        for summary in project_summaries.values():
            next_due_date = summary["next_due_date"]
            if next_due_date:
                next_due = date.fromisoformat(next_due_date)
                summary["next_due_label"] = f"{next_due.month}/{next_due.day}"
            else:
                summary["next_due_label"] = ""
        active_projects = sorted(
            (project for project in manageable_projects if project["status"] == "active"),
            key=lambda project: (0 if project["is_shared"] else 1, project["name"].lower()),
        )
        closed_projects = sorted(
            (project for project in manageable_projects if project["status"] == "closed"),
            key=lambda project: (0 if project["is_shared"] else 1, project["name"].lower()),
        )
        return {
            **base_context(request, "projects"),
            "notice": notice,
            "all_projects": [*active_projects, *closed_projects],
            "active_projects": active_projects,
            "closed_projects": closed_projects,
            "project_members_by_id": project_members_by_id,
            "project_summaries": project_summaries,
            "invite_candidates": auth.invitation_candidates(
                db, auth_settings, exclude_email=request.state.user_email,
            ),
            "pending_project_invitations": projects.list_pending_invitations(
                db, request.state.user_email,
            ),
        }

    def render_projects(
        request: Request, db: sqlite3.Connection, notice: dict | None = None,
    ) -> HTMLResponse:
        """プロジェクト画面の操作後は、画面本体だけを差し替える。"""
        return templates.TemplateResponse(
            request, "_projects_content.html", projects_context(request, db, notice),
        )

    def render_board(
        request: Request, db: sqlite3.Connection, state: dict, notice: dict | None = None,
        highlight: dict | None = None,
    ) -> HTMLResponse:
        """操作後に差し替えるタスク画面の本体(htmx用の部分HTML)を返す。ミニ表示からの操作ならミニ表示を返す。"""
        template_name = "_mini_content.html" if state.get("view") == "mini" else "_board_content.html"
        return templates.TemplateResponse(request, template_name, board_context(request, db, state, notice, highlight))

    # ---- 画面(フルページ) ----

    @app.get("/", response_class=HTMLResponse)
    def board_page(request: Request, db: Database, state: ViewState):
        return templates.TemplateResponse(request, "board.html", board_context(request, db, state))

    @app.get("/projects", response_class=HTMLResponse)
    def projects_page(request: Request, db: Database):
        """個人・共有プロジェクトの追加、終了、招待と参加者をまとめて表示する。"""
        return templates.TemplateResponse(request, "projects.html", projects_context(request, db))

    @app.get("/mini", response_class=HTMLResponse)
    def mini_page(request: Request, db: Database):
        """今日やるタスクだけの小さな画面。小さな窓で開き、画面の端に置いて使う。"""
        state = {"tag": "", "q": "", "view": "mini"}
        return templates.TemplateResponse(request, "mini.html", board_context(request, db, state))

    @app.get("/manifest.webmanifest")
    def web_app_manifest():
        """ブラウザの「アプリとしてインストール」に必要な設定。"""
        return FileResponse(BASE_DIR / "static" / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/sw.js")
    def service_worker():
        """インストールしたアプリ用の service worker。アプリ全体を受け持つため、URL の一番上に置く。"""
        return FileResponse(BASE_DIR / "static" / "sw.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/tasks")
    def old_tasks_page(tag: str = ""):
        """旧「タスク一覧」画面。タスク画面に統合した。"""
        return RedirectResponse("/" + (f"?{urlencode({'tag': tag})}" if tag else ""), status_code=307)

    @app.get("/reflect")
    def old_reflect_page():
        """旧「今日の振り返り」画面。日報に置き換えた。"""
        return RedirectResponse("/report", status_code=307)

    @app.get("/content", response_class=HTMLResponse)
    def refreshed_content(request: Request, db: Database, state: ViewState):
        """別プロセスによる更新を画面へ反映するための部分HTML。"""
        return render_board(request, db, state)

    @app.get("/api/data-version")
    def data_version(request: Request):
        with version_lock:
            version = request.app.state.version_connection.execute("PRAGMA data_version").fetchone()[0]
        return {"version": version}

    @app.get("/api/app-version")
    def get_app_version():
        """起動プログラムが「動いているサーバーが最新か」を確かめるのに使う。"""
        return {"version": app_version}

    @app.get("/archive", response_class=HTMLResponse)
    def archive_page(request: Request, db: Database, tag: str = ""):
        user_id = request.state.user_id
        return templates.TemplateResponse(request, "archive.html", {
            **base_context(request, "archive"),
            "archive_groups": daily.list_archive(db, user_id, tag or None),
            "tag_names": tasks.list_tag_names(db, user_id),
            "selected_tag": tag,
        })

    @app.get("/wbs", response_class=HTMLResponse)
    def wbs_page(
        request: Request, db: Database,
        project_id: str = "", mode: str = "day", week: str = "",
        status: str = "all", signal: str = "all", q: str = "",
    ):
        """プロジェクト内の親子タスクを、日単位のガント形式で表示する。"""
        user_id = request.state.user_id
        selected_project_id = None
        if project_id and project_id.isascii() and project_id.isdecimal() and len(project_id) <= 19:
            selected_project_id = int(project_id)
        view = wbs.build_view(
            db, user_id, is_manager=request.state.is_manager,
            project_id=selected_project_id, mode=mode, week=week,
            status_filter=status, signal_filter=signal, search_query=q,
        )
        view["filter_query"] = urlencode({
            "status": view["status_filter"], "signal": view["signal_filter"], "q": view["search_query"],
        })
        first_period = view["periods"][0]["start"] if view["periods"] else view["week_start"]
        last_period = view["periods"][-1]["end"] if view["periods"] else view["week_start"]
        first_date = date.fromisoformat(first_period)
        last_date = date.fromisoformat(last_period)
        view["period_label"] = (
            f"{first_date.year}年{first_date.month}月{first_date.day}日から"
            f"{last_date.month}月{last_date.day}日"
        )
        participant_column = "70px " if view["project"] and view["project"]["is_shared"] else ""
        period_width = "28px"
        view["grid_columns"] = (
            f"minmax(120px, 1fr) {participant_column}70px "
            f"repeat({len(view['periods'])}, {period_width})"
        )
        return templates.TemplateResponse(request, "wbs.html", {
            **base_context(request, "wbs"),
            **view,
        })

    @app.post("/wbs/holidays")
    def add_team_holiday(
        request: Request,
        db: Database,
        start_date: Annotated[str, Form()] = "",
        end_date: Annotated[str, Form()] = "",
        name: Annotated[str, Form()] = "",
    ):
        """チーム共通の休業期間を、上司だけが登録する。"""
        if not request.state.is_manager:
            raise HTTPException(status_code=403, detail="休業日を管理できるのは上司役だけです。")
        try:
            parsed_start = date.fromisoformat(start_date)
            parsed_end = date.fromisoformat(end_date)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="休業期間の形式が正しくありません。") from error
        if parsed_start > parsed_end:
            raise HTTPException(status_code=400, detail="開始日は終了日以前にしてください。")
        clean_name = name.strip()[:50]
        holiday_date = parsed_start
        while holiday_date <= parsed_end:
            db.execute(
                "INSERT INTO team_holidays (holiday_date, name) VALUES (?, ?) "
                "ON CONFLICT(holiday_date) DO UPDATE SET name = excluded.name",
                (holiday_date.isoformat(), clean_name),
            )
            holiday_date += timedelta(days=1)
        db.commit()
        return JSONResponse({
            "ok": True,
            "start_date": parsed_start.isoformat(),
            "end_date": parsed_end.isoformat(),
            "name": clean_name,
        })

    @app.post("/wbs/holidays/delete")
    def delete_team_holiday(
        request: Request,
        db: Database,
        holiday_date: Annotated[str, Form()] = "",
    ):
        """チーム共通の休業日を、上司だけが解除する。"""
        if not request.state.is_manager:
            raise HTTPException(status_code=403, detail="休業日を管理できるのは上司役だけです。")
        try:
            parsed_date = date.fromisoformat(holiday_date)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="休業日の形式が正しくありません。") from error
        db.execute("DELETE FROM team_holidays WHERE holiday_date = ?", (parsed_date.isoformat(),))
        db.commit()
        return JSONResponse({"ok": True, "holiday_date": parsed_date.isoformat()})

    @app.post("/wbs/tasks/{task_id}/dates")
    def update_wbs_task_dates(
        task_id: int,
        request: Request,
        db: Database,
        start_date: Annotated[str, Form()] = "",
        due_date: Annotated[str, Form()] = "",
    ):
        """WBSのバーから開始日と期限だけを変更する。共有案件では所属メンバーなら他人のタスクも編集できる。"""
        task_row = tasks.get_task(db, task_id)
        if task_row is None or not wbs.can_edit_task(db, request.state.user_id, task_row):
            raise HTTPException(status_code=403, detail="このタスクを編集する権限がありません。")
        try:
            normalized_start_date = tasks.validate_start_date(start_date or None, due_date or None)
        except tasks.TaskDateError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        tasks.update_task(
            db,
            task_id,
            start_date=normalized_start_date,
            due_date=tasks.normalize_due_date(due_date),
        )
        return JSONResponse({
            "ok": True,
            "task_id": task_id,
            "start_date": normalized_start_date,
            "due_date": tasks.normalize_due_date(due_date),
        })

    @app.post("/wbs/tasks")
    def create_wbs_task(
        request: Request,
        db: Database,
        project_id: Annotated[str, Form()] = "",
        title: Annotated[str, Form()] = "",
        assignee_id: Annotated[str, Form()] = "",
        start_date: Annotated[str, Form()] = "",
        due_date: Annotated[str, Form()] = "",
    ):
        """WBS画面から選択中の案件へタスクを追加する。共有案件では所属メンバーを担当者に選べる。"""
        if not title.strip():
            raise HTTPException(status_code=400, detail="タスク名を入力してください。")
        if not project_id.isascii() or not project_id.isdecimal() or len(project_id) > 19:
            raise HTTPException(status_code=400, detail="プロジェクトを選び直してください。")
        selected_project_id = int(project_id)
        selected_project = projects.get_assignable_project(db, request.state.user_id, selected_project_id)
        if selected_project is None or selected_project["status"] != "active":
            raise HTTPException(status_code=400, detail="このプロジェクトにはタスクを追加できません。")

        if selected_project["is_shared"]:
            if not assignee_id.isascii() or not assignee_id.isdecimal() or len(assignee_id) > 19:
                raise HTTPException(status_code=400, detail="担当者を選び直してください。")
            selected_assignee_id = int(assignee_id)
            if projects.get_assignable_project(db, selected_assignee_id, selected_project_id) is None:
                raise HTTPException(status_code=400, detail="選んだ担当者はこの共有プロジェクトの所属メンバーではありません。")
        else:
            selected_assignee_id = request.state.user_id

        try:
            normalized_start_date = tasks.validate_start_date(start_date or None, due_date or None)
            task_id = tasks.create_task(
                db,
                selected_assignee_id,
                title.strip()[:200],
                project_id=selected_project_id,
                start_date=normalized_start_date,
                due_date=tasks.normalize_due_date(due_date),
            )
        except (tasks.TaskDateError, tasks.TaskRelationshipError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return JSONResponse({"ok": True, "task_id": task_id})

    @app.get("/team", response_class=HTMLResponse)
    def team_page(request: Request, db: Database):
        """上司役に限り、許可対象メンバーの支援が必要なタスクを表示する。"""
        if not request.state.is_manager:
            raise HTTPException(status_code=403, detail="この画面を開く権限がありません。")

        filter_applied = request.query_params.get("filters") == "1"
        if filter_applied:
            selected_types = {
                value for value in request.query_params.getlist("type")
                if value in team.ALERT_TYPES
            }
        else:
            selected_types = set(team.ALERT_TYPES)
        members = team.build_dashboard(db, auth_settings, selected_types)
        return templates.TemplateResponse(request, "team.html", {
            **base_context(request, "team"),
            "members": members,
            "alert_types": team.ALERT_TYPES,
            "alert_labels": team.ALERT_LABELS,
            "selected_types": selected_types,
            "filters_empty": filter_applied and not selected_types,
            "updated_at": clock.now_iso(),
        })

    @app.get("/report-review", response_class=HTMLResponse)
    def report_review_page(request: Request, db: Database, date: str = ""):
        """上司役に限り、選択日のメンバー全員の日報提出状況を表示する。"""
        if not request.state.is_manager:
            raise HTTPException(status_code=403, detail="この画面を開く権限がありません。")

        report_date = parse_report_date(date) if date else clock.today()
        return templates.TemplateResponse(request, "report_review.html", {
            **base_context(request, "report_review"),
            "members": report_review.build_review_view(db, auth_settings, report_date),
            "report_date": report_date,
            "report_date_iso": report_date.isoformat(),
            "report_date_label": format_long_date(report_date),
            "today_iso": clock.today().isoformat(),
            "previous_date": (report_date - timedelta(days=1)).isoformat(),
            "next_date": (report_date + timedelta(days=1)).isoformat(),
            "has_next_date": report_date < clock.today(),
            "updated_at": clock.now_iso(),
        })

    # ---- 日報 ----

    def report_context(request: Request, db: sqlite3.Connection, report_date: date, **extra) -> dict:
        user_id = request.state.user_id
        return {
            **base_context(request, "report"),
            "report": reports.build_report_view(db, user_id, report_date),
            "report_date_label": format_long_date(report_date),
            "is_today": report_date == clock.today(),
            "recent_reports": reports.list_recent_reports(db, user_id),
            "invalid_titles": [],
            "submitted_time_values": {},
            "just_submitted": False,
            **extra,
        }

    async def save_report_form(request: Request, db: sqlite3.Connection, report_date: date) -> list[str]:
        """日報フォームの内容を下書きとして保存する。読めない時刻は保存せず、そのタスク名を返す。

        「作業時間」「勤務形態・休暇など」はON/OFFがOFFの間は入力欄自体が画面に無く、フォームに届かない。
        その場合は今の値をそのまま保つ(reports.save_draft が処理する)。
        """
        form = await request.form()
        user_id = request.state.user_id
        report = reports.find_report(db, user_id, report_date)
        time_tracking_enabled = bool(report["time_tracking_enabled"]) if report else True
        details_enabled = bool(report["details_enabled"]) if report else True

        minutes_by_task_id: dict[int, int] = {}
        invalid_titles: list[str] = []
        if time_tracking_enabled:
            for key, value in form.multi_items():
                if not key.startswith("time_") or not key[5:].isdigit():
                    continue
                task_id = int(key[5:])
                if not tasks.is_valid_task_id(task_id):
                    continue
                minutes = reports.parse_hhmm(str(value))
                if minutes is None:
                    task = tasks.get_owned_task(db, user_id, task_id)
                    invalid_titles.append(task["title"] if task else str(value))
                else:
                    minutes_by_task_id[task_id] = minutes

        work_style = None
        leave_types = None
        if details_enabled:
            # 出社/テレワークは1つのチェックボックスで届く(チェックあり=テレワーク、なし=出社)。
            # チェックボックスはチェックされていないとフォームに届かないため、値が無ければ出社扱い。
            work_style = "telework" if form.get("work_style") == "telework" else "office"
            # 早退はチェックボックス、時間休・午前休・午後休はどれか1つのラジオボタンで届く
            leave_types = [str(name) for name in [*form.getlist("leave_types"), form.get("partial_leave", "")]]

        reports.save_draft(
            db, user_id, report_date, minutes_by_task_id,
            work_style=work_style,
            leave_types=leave_types,
            comment=str(form.get("comment", "")),
        )
        return invalid_titles

    @app.get("/report", response_class=HTMLResponse)
    def report_page(request: Request, db: Database, date: str = "", submitted: str = ""):
        report_date = parse_report_date(date) if date else clock.today()
        return templates.TemplateResponse(
            request, "report.html", report_context(request, db, report_date, just_submitted=bool(submitted)))

    @app.post("/report/save", response_class=HTMLResponse)
    async def autosave_report(request: Request, db: Database, date: str = ""):
        """入力のたびに下書きとして保存し、合計時間などの集計欄だけを返す(入力欄は差し替えない)。"""
        report_date = parse_report_date(date)
        invalid_titles = await save_report_form(request, db, report_date)
        return templates.TemplateResponse(request, "_report_summary.html", report_context(
            request, db, report_date, invalid_titles=invalid_titles))

    @app.post("/report/submit")
    async def submit_report(request: Request, db: Database, date: str = ""):
        user_id = request.state.user_id
        report_date = parse_report_date(date)
        invalid_titles = await save_report_form(request, db, report_date)
        if invalid_titles:
            form = await request.form()
            submitted_time_values = {
                key: str(value) for key, value in form.multi_items() if key.startswith("time_")
            }
            return templates.TemplateResponse(request, "report.html", report_context(
                request, db, report_date, invalid_titles=invalid_titles,
                submitted_time_values=submitted_time_values), status_code=422)
        reports.submit(db, user_id, report_date)
        return RedirectResponse(f"/report?date={report_date.isoformat()}&submitted=1", status_code=303)

    @app.post("/report/items/{task_id}/remove", response_class=HTMLResponse)
    async def remove_report_item(task_id: int, request: Request, db: Database, date: str = ""):
        user_id = request.state.user_id
        report_date = parse_report_date(date)
        if await request.form():
            invalid_titles = await save_report_form(request, db, report_date)
            if invalid_titles:
                return templates.TemplateResponse(request, "_report_summary.html", report_context(
                    request, db, report_date, invalid_titles=invalid_titles),
                    headers={"HX-Retarget": "#report-summary", "HX-Reswap": "outerHTML"})
        reports.remove_item(db, user_id, task_id, report_date)
        return templates.TemplateResponse(request, "_report_content.html", report_context(request, db, report_date))

    @app.post("/report/toggle-time-tracking", response_class=HTMLResponse)
    async def toggle_report_time_tracking(request: Request, db: Database, date: str = ""):
        """書きかけを保存してからON/OFFする。時刻の誤りがあれば入力欄を残して知らせる。"""
        user_id = request.state.user_id
        report_date = parse_report_date(date)
        invalid_titles = await save_report_form(request, db, report_date)
        if invalid_titles:
            return templates.TemplateResponse(request, "_report_summary.html", report_context(
                request, db, report_date, invalid_titles=invalid_titles),
                headers={"HX-Retarget": "#report-summary", "HX-Reswap": "outerHTML"})
        reports.toggle_time_tracking(db, user_id, report_date)
        return templates.TemplateResponse(request, "_report_content.html", report_context(request, db, report_date))

    @app.post("/report/toggle-details", response_class=HTMLResponse)
    async def toggle_report_details(request: Request, db: Database, date: str = ""):
        """書きかけを保存してからON/OFFする。時刻の誤りがあれば入力欄を残して知らせる。"""
        user_id = request.state.user_id
        report_date = parse_report_date(date)
        invalid_titles = await save_report_form(request, db, report_date)
        if invalid_titles:
            return templates.TemplateResponse(request, "_report_summary.html", report_context(
                request, db, report_date, invalid_titles=invalid_titles),
                headers={"HX-Retarget": "#report-summary", "HX-Reswap": "outerHTML"})
        reports.toggle_details(db, user_id, report_date)
        return templates.TemplateResponse(request, "_report_content.html", report_context(request, db, report_date))

    

    # ---- タスク操作(htmx。操作後はタスク画面の本体を再描画する) ----

    def flag_trouble_in_memo(db: sqlite3.Connection, task_id: int, title: str, memo: str) -> dict | None:
        """メモに困りごとの表現があれば困りごとフラグを付け、画面に出すお知らせを返す。"""
        if not (memo and blockers.contains_trouble_keyword(memo)):
            return None
        if blockers.raise_blocker(db, task_id, source="auto", note="メモの表現から自動検知") is None:
            return None
        return {"kind": "warn", "text": f"「{title}」のメモから困っている様子を検知し、相談中の付箋を付けました。違う場合は「解決した」で外せます。"}

    @app.post("/projects", response_class=HTMLResponse)
    async def create_project(request: Request, db: Database, state: ViewState):
        user_id = request.state.user_id
        form = await request.form()
        name = str(form.get("name", ""))
        is_shared = str(form.get("is_shared", ""))
        invite_emails = [str(email) for email in form.getlist("invite_emails")]
        try:
            projects.create_project(
                db, user_id, name, is_shared=is_shared == "true",
                invite_emails=invite_emails,
                allowed_emails=auth.invitation_allowed_emails(auth_settings),
            )
        except projects.ProjectError as error:
            db.rollback()
            return render_projects(request, db, {"kind": "warn", "text": str(error)})
        invite_notice = (
            f" 招待した{len(invite_emails)}人には、次回ログイン時にアプリ内で案内されます。"
            if invite_emails else ""
        )
        return render_projects(
            request, db,
            {"kind": "ok", "text": f"プロジェクト「{name.strip()}」を作成しました。{invite_notice}"},
        )

    @app.post("/projects/{project_id}/members", response_class=HTMLResponse)
    async def add_project_members(
        project_id: int, request: Request, db: Database, state: ViewState,
    ):
        form = await request.form()
        invite_emails = [str(email) for email in form.getlist("invite_emails")]
        try:
            projects.add_project_members(
                db, request.state.user_id, project_id, invite_emails,
                allowed_emails=auth.invitation_allowed_emails(auth_settings),
                is_manager=request.state.is_manager,
            )
        except projects.ProjectError as error:
            db.rollback()
            return render_projects(request, db, {"kind": "warn", "text": str(error)})
        return render_projects(
            request, db,
            {"kind": "ok", "text": "選んだ利用者へ、アプリ内の招待を登録しました。"},
        )

    @app.post("/projects/{project_id}/invitations/revoke", response_class=HTMLResponse)
    def revoke_project_invitation(
        project_id: int, request: Request, db: Database, state: ViewState,
        email: Annotated[str, Form()] = "",
    ):
        try:
            projects.revoke_project_invitation(
                db, request.state.user_id, project_id, email,
                is_manager=request.state.is_manager,
            )
        except projects.ProjectError as error:
            db.rollback()
            return render_projects(request, db, {"kind": "warn", "text": str(error)})
        return render_projects(
            request, db, {"kind": "ok", "text": "保留中の招待を取り消しました。"},
        )

    @app.post("/projects/{project_id}/members/remove", response_class=HTMLResponse)
    def remove_project_member(
        project_id: int, request: Request, db: Database, state: ViewState,
        email: Annotated[str, Form()] = "",
    ):
        try:
            projects.remove_project_member(
                db, request.state.user_id, project_id, email,
                is_manager=request.state.is_manager,
            )
        except projects.ProjectError as error:
            db.rollback()
            return render_projects(request, db, {"kind": "warn", "text": str(error)})
        return render_projects(
            request, db,
            {"kind": "ok", "text": "参加を解除しました。タスクはそのまま残し、共有WBSから非表示にしました。"},
        )

    @app.post("/project-invitations/{project_id}/{decision}", response_class=HTMLResponse)
    def respond_to_project_invitation(
        project_id: int, decision: str, request: Request, db: Database, state: ViewState,
    ):
        if decision not in ("accept", "decline"):
            return render_projects(request, db, {"kind": "warn", "text": "招待への返答を選び直してください。"})
        try:
            projects.respond_to_invitation(
                db, request.state.user_email, project_id, accept=decision == "accept",
            )
        except projects.ProjectError as error:
            db.rollback()
            return render_projects(request, db, {"kind": "warn", "text": str(error)})
        notice_text = (
            "プロジェクトへの参加を承認しました。タスクの追加先とWBSから選べます。"
            if decision == "accept" else "プロジェクトへの招待を辞退しました。"
        )
        return render_projects(request, db, {"kind": "ok", "text": notice_text})

    @app.post("/projects/{project_id}/rename", response_class=HTMLResponse)
    def rename_project(
        project_id: int, request: Request, db: Database, state: ViewState,
        name: Annotated[str, Form()] = "",
    ):
        user_id = request.state.user_id
        try:
            projects.rename_project(
                db, user_id, project_id, name, is_manager=request.state.is_manager,
            )
        except projects.ProjectError as error:
            return render_projects(request, db, {"kind": "warn", "text": str(error)})
        return render_projects(
            request, db, {"kind": "ok", "text": "プロジェクト名を変更しました。"},
        )

    @app.post("/projects/{project_id}/status/{status}", response_class=HTMLResponse)
    def change_project_status(
        project_id: int, status: str, request: Request, db: Database, state: ViewState,
    ):
        user_id = request.state.user_id
        if status not in ("active", "closed"):
            return render_projects(request, db, {"kind": "warn", "text": "プロジェクトの状態を選び直してください。"})
        try:
            projects.set_project_closed(
                db, user_id, project_id, status == "closed",
                is_manager=request.state.is_manager,
            )
        except projects.ProjectError as error:
            return render_projects(request, db, {"kind": "warn", "text": str(error)})
        notice_text = "プロジェクトを終了扱いにしました。関連タスクと記録は残っています。" if status == "closed" else "プロジェクトを再開しました。"
        notice = {"kind": "ok", "text": notice_text}
        if status == "closed":
            notice["undo_url"] = f"/projects/{project_id}/status/active"
        return render_projects(request, db, notice)

    @app.post("/tasks", response_class=HTMLResponse)
    def quick_add_task(
        request: Request, db: Database, state: ViewState,
        title: Annotated[str, Form()] = "",
        destination: Annotated[str, Form()] = "today",
        importance: Annotated[str, Form()] = "",
        urgency: Annotated[str, Form()] = "",
        due_date: Annotated[str, Form()] = "",
        start_date: Annotated[str, Form()] = "",
        memo: Annotated[str, Form()] = "",
        parent_id: Annotated[str, Form()] = "",
        project_id: Annotated[str, Form()] = "",
    ):
        """入力欄からタスクを追加する。追加先を指定しなければ「今日やる」に入れる。"""
        user_id = request.state.user_id
        task_title, tag_names = tasks.split_title_and_tags(title)
        if not task_title:
            return render_board(request, db, state)
        selected_parent_id = None
        if parent_id:
            try:
                selected_parent_id = int(parent_id)
            except ValueError:
                return render_board(request, db, state, {"kind": "warn", "text": "親タスクの選択を確認してください。"})
            candidate_ids = {parent["id"] for parent in tasks.list_parent_candidates(db, user_id)}
            if selected_parent_id not in candidate_ids:
                return render_board(request, db, state, {"kind": "warn", "text": "選んだ親タスクは追加先にできません。画面を読み直してください。"})
        selected_project_id = None
        if project_id:
            if not project_id.isascii() or not project_id.isdecimal() or len(project_id) > 19:
                return render_board(request, db, state, {"kind": "warn", "text": "プロジェクトを選び直してください。"})
            selected_project_id = int(project_id)
            selected_project = projects.get_assignable_project(db, user_id, selected_project_id)
            if selected_project is None or selected_project["status"] != "active":
                return render_board(request, db, state, {"kind": "warn", "text": "プロジェクトを選び直してください。"})
        today_iso = clock.today().isoformat()
        selected_due_date = due_date or (None if selected_parent_id is not None else today_iso)
        default_start_date = today_iso
        normalized_due_date = tasks.normalize_due_date(selected_due_date)
        if normalized_due_date and normalized_due_date < today_iso:
            default_start_date = normalized_due_date
        selected_start_date = start_date or (
            default_start_date if selected_parent_id is None else None
        )
        try:
            normalized_start_date = tasks.validate_start_date(selected_start_date, selected_due_date)
        except tasks.TaskDateError as error:
            return render_board(request, db, state, {"kind": "warn", "text": str(error)})
        try:
            task_id = tasks.create_task(
                db, user_id, task_title[:200], parent_id=selected_parent_id, project_id=selected_project_id,
                tag_names=tag_names, importance=tasks.clamp_level(importance), urgency=tasks.clamp_level(urgency),
                due_date=selected_due_date, start_date=normalized_start_date,
                memo=memo.strip()[:tasks.MAX_MEMO_LENGTH],
            )
        except tasks.TaskRelationshipError as error:
            return render_board(request, db, state, {"kind": "warn", "text": str(error)})
        if selected_parent_id is not None:
            today_candidate_ids = {task["id"] for task in daily.list_candidates(db, user_id)}
            if selected_parent_id in today_candidate_ids:
                daily.add_to_plan(db, task_id, clock.today())
        elif destination == "later":
            daily.move_to_later(db, task_id)
        else:
            daily.add_to_plan(db, task_id, clock.today())
        notice = flag_trouble_in_memo(db, task_id, task_title, memo.strip())
        if notice is None and destination == "later":
            # 明日以降にやるの段は閉じていることが多いので、追加できたことを知らせる
            notice = {"kind": "info", "text": f"「{task_title}」を明日以降にやるに追加しました。"}
        elif notice is None and state["tag"] and state["tag"] not in tag_names:
            notice = {"kind": "info", "text": f"「{task_title}」を追加しました(#{state['tag']} の絞り込みには入らないため、ここには表示されません)。"}
        response = render_board(request, db, state, notice, highlight={"added": task_id})
        response.headers["X-Task-Created"] = "1"
        return response

    @app.post("/tasks/{task_id}/subtasks", response_class=HTMLResponse)
    def add_subtask(
        task_id: int, request: Request, db: Database, state: ViewState, parent: OwnedTask,
        title: Annotated[str, Form()] = "",
    ):
        user_id = request.state.user_id
        subtask_title, tag_names = tasks.split_title_and_tags(title)
        highlight = None
        if parent and parent["parent_id"] is None and subtask_title:  # サブタスクは1階層のみ
            try:
                new_id = tasks.create_task(db, user_id, subtask_title[:200], parent_id=task_id, tag_names=tag_names)
            except tasks.TaskRelationshipError as error:
                return render_board(request, db, state, {"kind": "warn", "text": str(error)})
            # 親が「今日やる」にあれば、子も今日やるに入れて親の下に並べる
            if task_id in {task["id"] for task in daily.list_candidates(db, user_id)}:
                daily.add_to_plan(db, new_id, clock.today())
            highlight = {"added": new_id}
        return render_board(request, db, state, highlight=highlight)

    @app.post("/tasks/{task_id}/status/{status}", response_class=HTMLResponse)
    def change_status(task_id: int, status: str, request: Request, db: Database, state: ViewState, task: OwnedTask):
        """状態を変更する。親の完了は進捗欄のボタンを押したときだけ行う。"""
        user_id = request.state.user_id
        highlight, notice = None, None
        if task is None:
            notice = {"kind": "warn", "text": "操作できるタスクが見つかりません。画面を読み直してください。"}
        elif status not in tasks.STATUSES:
            notice = {"kind": "warn", "text": "指定された状態には変更できません。"}
        else:
            try:
                tasks.set_status(db, task_id, status)
                started_directly = status == "doing" and task["status"] == "todo"
                completed_directly = status == "done" and task["status"] != "done"
                if started_directly or completed_directly:
                    reports.add_auto_candidate(db, user_id, task_id, clock.today())
                if status == "done" and task["status"] != "done":
                    highlight = {"completed": task_id}
                    parent = tasks.get_owned_task(db, user_id, task["parent_id"]) if task["parent_id"] is not None else None
                    if parent is not None and parent["status"] == "done":
                        highlight["completed_parent"] = parent["id"]
            except (tasks.UnfinishedSubtasksError, tasks.ParentTaskStatusError, tasks.TaskRelationshipError) as error:
                db.rollback()
                notice = {"kind": "warn", "text": str(error)}
        response = render_board(request, db, state, notice, highlight=highlight)
        if state["view"] == "archive" and notice is None:
            response.headers["HX-Redirect"] = "/"
        return response

    @app.post("/tasks/{task_id}/progress/{progress}", response_class=HTMLResponse)
    def old_change_progress(task_id: int, progress: int, request: Request, db: Database, state: ViewState, task: OwnedTask):
        """古い画面の操作で状態を変更させず、新しい操作への案内を返す。"""
        return render_board(request, db, state, {
            "kind": "warn", "text": "％での進捗操作は終了しました。「開始する」「済」で状態を変更してください。",
        })

    @app.post("/tasks/{task_id}/blocker", response_class=HTMLResponse)
    def toggle_task_blocker(task_id: int, request: Request, db: Database, state: ViewState, task: OwnedTask):
        """「相談したい」で困りごとを立て、理由を書く付箋を開く。「解決した」で外す。"""
        highlight = None
        if task and blockers.toggle_blocker(db, task_id):
            highlight = {"flagged": task_id}
        return render_board(request, db, state, highlight=highlight)

    @app.post("/tasks/{task_id}/blocker/note", response_class=HTMLResponse)
    def save_blocker_note(
        task_id: int, request: Request, db: Database, state: ViewState, task: OwnedTask,
        note: Annotated[str, Form()] = "",
    ):
        if task:
            blockers.update_open_blocker_note(db, task_id, note)
        return render_board(request, db, state)

    @app.post("/tasks/{task_id}/waiting", response_class=HTMLResponse)
    def toggle_task_waiting(task_id: int, request: Request, db: Database, state: ViewState, task: OwnedTask):
        """「返事待ち」で待ちにし、待っている相手を書く欄を開く。「再開する」で解除する。"""
        highlight = {"waiting": task_id} if task and tasks.toggle_waiting(db, task_id) else None
        return render_board(request, db, state, highlight=highlight)

    @app.post("/tasks/{task_id}/waiting/note", response_class=HTMLResponse)
    def save_waiting_note(
        task_id: int, request: Request, db: Database, state: ViewState, task: OwnedTask,
        note: Annotated[str, Form()] = "",
    ):
        if task:
            tasks.set_waiting_note(db, task_id, note)
        return render_board(request, db, state)

    @app.post("/tasks/{task_id}/today", response_class=HTMLResponse)
    def toggle_today(task_id: int, request: Request, db: Database, state: ViewState, task: OwnedTask):
        """「今日やる」と「明日以降にやる」の間で移す。移した先が閉じていても見失わないよう、元に戻すボタン付きで知らせる。"""
        user_id = request.state.user_id
        notice = None
        if task:
            was_today = daily.is_in_today(db, user_id, task_id)
            daily.toggle_today_plan(db, user_id, task_id)
            destination = "明日以降にやる" if was_today else "今日やる"
            notice = {
                "kind": "info", "text": f"「{task['title']}」を{destination}ことにしました。",
                "undo_url": f"/tasks/{task_id}/today?{build_view_query(state)}",
            }
        return render_board(request, db, state, notice)

    @app.post("/tasks/{task_id}/report", response_class=HTMLResponse)
    def toggle_report_item(task_id: int, request: Request, db: Database, state: ViewState):
        """今日の日報に入れる/外す。選んだ内容はすぐ保存するので、画面を移っても消えない。"""
        user_id = request.state.user_id
        reports.toggle_item(db, user_id, task_id, clock.today())
        return render_board(request, db, state)

    @app.post("/tasks/{task_id}/delete", response_class=HTMLResponse)
    def delete_task(task_id: int, request: Request, db: Database, state: ViewState, task: OwnedTask):
        notice = None
        if task:
            try:
                # 日報に入っていたタスクなら、その日報を「修正あり」にする(提出済みの日報が黙って変わらないように)
                reports.mark_reports_changed_for_task(db, task_id)
                tasks.delete_task(db, task_id)
            except tasks.TaskRelationshipError as error:
                db.rollback()
                notice = {"kind": "warn", "text": str(error)}
        return render_board(request, db, state, notice)

    @app.post("/tasks/{task_id}/edit", response_class=HTMLResponse)
    async def edit_task(
        task_id: int, request: Request, db: Database, state: ViewState, task: OwnedTask,
        title: Annotated[str, Form()] = "",
        due_date: Annotated[str, Form()] = "",
        start_date: Annotated[str, Form()] = "",
        memo: Annotated[str, Form()] = "",
        tag_text: Annotated[str, Form()] = "",
        recurrence_rule: Annotated[str | None, Form()] = None,
        importance: Annotated[str, Form()] = "",
        urgency: Annotated[str, Form()] = "",
        parent_id: Annotated[str | None, Form()] = None,
        project_id: Annotated[str | None, Form()] = None,
        confirm_clear_recurrence: Annotated[bool, Form()] = False,
    ):
        user_id = request.state.user_id
        if task is None:
            return render_board(request, db, state, {"kind": "warn", "text": "操作できるタスクが見つかりません。"})
        # Formの既定値では空文字もNoneになるため、「解除」と「項目なし」を区別する。
        submitted_form = await request.form()
        if "parent_id" in submitted_form:
            parent_id = str(submitted_form["parent_id"])
        if "project_id" in submitted_form:
            project_id = str(submitted_form["project_id"])
        if "recurrence_rule" in submitted_form:
            recurrence_rule = str(submitted_form["recurrence_rule"])
        new_title = title.strip() or task["title"]
        new_recurrence_rule = recurrence_rule if recurrence_rule is not None else task["recurrence_rule"]
        new_importance = tasks.clamp_level(importance, default=task["importance"])
        new_urgency = tasks.clamp_level(urgency, default=task["urgency"])
        draft = {
            "task_id": task_id, "title": new_title, "due_date": due_date, "start_date": start_date, "memo": memo,
            "tag_text": tag_text, "recurrence_rule": new_recurrence_rule,
            "importance": new_importance, "urgency": new_urgency,
            "parent_id": parent_id if parent_id is not None else str(task["parent_id"] or ""),
            "project_id": project_id if project_id is not None else str(task["project_id"] or ""),
        }
        old_section = daily.task_board_section(db, user_id, task_id)
        relationship_changed = False
        try:
            selected_project_id = None
            if project_id:
                if not project_id.isascii() or not project_id.isdecimal() or len(project_id) > 19:
                    raise projects.ProjectError("プロジェクトを選び直してください。")
                selected_project_id = int(project_id)
                selected_project = projects.get_assignable_project(db, user_id, selected_project_id)
                if selected_project is None and selected_project_id == task["project_id"]:
                    existing_project = projects.get_project(db, selected_project_id)
                    if existing_project is not None and existing_project["is_shared"]:
                        selected_project = existing_project
                if selected_project is None or (
                    selected_project["status"] != "active" and selected_project_id != task["project_id"]
                ):
                    raise projects.ProjectError("プロジェクトを選び直してください。終了したプロジェクトへは移動できません。")
            normalized_start_date = tasks.validate_start_date(start_date, due_date)
            tasks.update_task(
                db, task_id, title=new_title[:200], due_date=tasks.normalize_due_date(due_date),
                start_date=normalized_start_date,
                memo=memo.strip()[:tasks.MAX_MEMO_LENGTH], importance=new_importance, urgency=new_urgency,
            )
            tasks.set_tags(db, task_id, tasks.parse_tag_names(tag_text))
            if parent_id is not None:
                if parent_id and (not parent_id.isascii() or not parent_id.isdecimal() or len(parent_id) > 19):
                    raise tasks.TaskRelationshipError("親タスクを候補から選び直してください。")
                relationship_changed = tasks.change_parent(
                    db, user_id, task_id, int(parent_id) if parent_id else None,
                    confirm_clear_recurrence=confirm_clear_recurrence,
                )
            if project_id is not None and not parent_id:
                tasks.change_project(db, user_id, task_id, selected_project_id)
            tasks.set_recurrence_rule(
                db, user_id, task_id, new_recurrence_rule or None,
                confirm_clear_recurrence=confirm_clear_recurrence,
            )
        except (tasks.TaskRelationshipError, tasks.TaskDateError, projects.ProjectError) as error:
            db.rollback()
            return render_board(
                request, db, state, {"kind": "warn", "text": str(error)}, highlight={"edit_draft": draft},
            )

        notice = None
        if relationship_changed:
            new_section = daily.task_board_section(db, user_id, task_id)
            destination = (
                f"「{new_title}」を親から外して独立させました。" if not parent_id
                else f"「{new_title}」を親タスクに結び付けました。親子は同じ段に並びます。"
            )
            location = f"表示先は「{new_section}」です。" if old_section == new_section else f"「{old_section}」から「{new_section}」へ移りました。"
            notice = {"kind": "info", "text": destination + location}
        if memo.strip() != task["memo"]:
            trouble_notice = flag_trouble_in_memo(db, task_id, new_title, memo.strip())
            if trouble_notice:
                notice = {"kind": "warn", "text": (notice["text"] + " " if notice else "") + trouble_notice["text"]}
        return render_board(request, db, state, notice)

    # ---- Copilot(MCP経由)からの更新の取り消し(連携は一時停止中。ルートのみ残す) ----

    @app.post("/ai/reports/{report_id}/undo", response_class=HTMLResponse)
    def undo_ai_report(report_id: int, request: Request, db: Database, state: ViewState):
        user_id = request.state.user_id
        undone = ai_actions.undo_report(db, user_id, report_id)
        notice = {"kind": "ok", "text": "Copilot からの更新を取り消しました。"} if undone else None
        return render_board(request, db, state, notice)

    return app


app = create_app()
