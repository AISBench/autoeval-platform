"""功能权限：目录默认值、请求映射与管理员授权接口。"""

import uuid as uuid_lib
from datetime import UTC, datetime, timedelta

import httpx

from autoeval.entrypoints.api import create_app
from autoeval.identity import guards
from autoeval.identity.guards import Principal
from autoeval.identity.models import PlatformUser, UserSession
from autoeval.identity.permissions import (
    DEFAULT_GRANTS,
    effective_permissions,
    permission_for_request,
)
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _make_app(settings: Settings):
    app = create_app(settings)
    engine, sessions = create_database(settings)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessions = sessions
    return app


def test_catalog_defaults_keep_existing_capabilities():
    """存量权限默认开启，新增页面才需要管理员主动勾选。"""
    assert DEFAULT_GRANTS["page.console"] is True
    assert DEFAULT_GRANTS["action.evaluation.submit"] is True


def test_effective_permissions_applies_overrides_and_ignores_unknown_keys():
    assert effective_permissions("regular") == set(DEFAULT_GRANTS)
    reduced = effective_permissions(
        "regular", {"page.reports": False, "action.resources.ssh.manage": False}
    )
    assert "page.reports" not in reduced
    assert "action.resources.ssh.manage" not in reduced
    assert "page.tasks" in reduced
    # 目录外的历史键不参与计算
    assert effective_permissions("regular", {"legacy.key": False}) == set(DEFAULT_GRANTS)
    # 管理员始终拥有全部权限
    assert effective_permissions("admin", {"page.reports": False}) == set(DEFAULT_GRANTS)


def test_permission_for_request_maps_read_and_write():
    runs = permission_for_request("GET", "/api/autoeval/v1/runs")
    # 首页不直接读任务接口，任务数据只由任务页权限放行
    assert runs is not None and "page.tasks" in runs and "page.home" not in runs
    submit = permission_for_request("POST", "/api/autoeval/v1/runs")
    assert submit == {"action.evaluation.submit"}
    retry = permission_for_request("POST", "/api/autoeval/v1/evaluation-tasks/abc/cases/x/retry")
    assert retry == {"action.evaluation.submit"}
    config_write = permission_for_request("PUT", "/api/autoeval/v1/test-configs/abc")
    assert config_write == {"action.config.manage"}
    config_read = permission_for_request("GET", "/api/autoeval/v1/test-configs")
    assert config_read is not None and {"page.console", "page.config"} <= config_read
    ssh_write = permission_for_request("POST", "/api/autoeval/v1/ssh-resources")
    assert ssh_write == {"action.resources.ssh.manage"}
    # 报告页专属的 badcase 证据按报告权限匹配
    badcase = permission_for_request("GET", "/api/autoeval/v1/runs/r1/badcase-comparison")
    assert badcase == {"page.reports"}
    # 任务页与报告页共用的样本历史，任一页面权限即可读取
    history = permission_for_request("GET", "/api/autoeval/v1/runs/r1/case-executions")
    assert history == {"page.reports", "page.tasks"}
    evidence = permission_for_request("GET", "/api/autoeval/v1/case-executions/c1/evidence")
    assert evidence == {"page.reports", "page.tasks"}
    # 统一输出证据与报告分析只服务报告页
    unified = permission_for_request("GET", "/api/autoeval/v1/runs/r1/unified-output")
    assert unified == {"page.reports"}
    analysis = permission_for_request("POST", "/api/autoeval/v1/reports/r1/analysis:start")
    assert analysis == {"page.reports"}
    # 正式发布榜单与 /leaderboard 同权；工作台条目维护仍归管理员
    published = permission_for_request("GET", "/api/autoeval/v1/data-workbench/published")
    assert published == {"page.leaderboard"}
    assert permission_for_request("GET", "/api/autoeval/v1/data-workbench/entries") is None
    # 规划轮次的执行数据沿用任务页与报告页权限，控制台只保留规划选项等通用资源
    assert permission_for_request("GET", "/api/autoeval/v1/planning/runs") == {"page.tasks"}
    assert permission_for_request("GET", "/api/autoeval/v1/planning/runs/r1") == {"page.tasks"}
    assert permission_for_request("GET", "/api/autoeval/v1/planning/runs/r1/report") == {
        "page.reports"
    }
    # 任务页的两类归档报告入口与规划轮次同口径，只随报告页权限
    for path in (
        "/api/autoeval/v1/runs/r1/report",
        "/api/autoeval/v1/evaluation-tasks/r1/report",
        "/api/autoeval/v1/planning/runs/r1/report",
    ):
        assert permission_for_request("GET", path) == {"page.reports"}, path
    assert permission_for_request("GET", "/api/autoeval/v1/runs/r1") == {"page.tasks"}
    assert permission_for_request("GET", "/api/autoeval/v1/planning/options") == {"page.console"}
    # 控制台的资源预览只做输入解析、不落库，随页面权限；会写记录的预检/探测/曲线仍属提交
    assert permission_for_request("POST", "/api/autoeval/v1/planning/resources/preview") == {
        "page.console"
    }
    for path in (
        "/api/autoeval/v1/planning/resources/preflight",
        "/api/autoeval/v1/planning/probes",
        "/api/autoeval/v1/planning/throughput-profiles",
    ):
        assert permission_for_request("POST", path) == {"action.evaluation.submit"}, path
    # 共享执行配置的副本与改名会长期留在配置库，归配置维护；
    # 控制台自动批量生成属提交链路，随提交权限放行
    for path in (
        "/api/autoeval/v1/planning/compilations/c1/copy",
        "/api/autoeval/v1/planning/compilations/c1/rename",
    ):
        assert permission_for_request("POST", path) == {"action.config.manage"}, path
    assert permission_for_request("POST", "/api/autoeval/v1/planning/batch-configure") == {
        "action.evaluation.submit"
    }
    assert permission_for_request("POST", "/api/autoeval/v1/planning/plans") == {
        "action.evaluation.submit"
    }
    assert permission_for_request("POST", "/api/autoeval/v1/planning/runs/r1/cancel") == {
        "action.evaluation.submit"
    }
    # 报告评审由 require_admin 裁决，不再借用页面权限
    assert permission_for_request("POST", "/api/autoeval/v1/reports/r1/review") is None
    # 管理员专属与诊断类接口不受功能权限管辖
    assert permission_for_request("GET", "/api/autoeval/v1/admin/users") is None


def test_principal_view_exposes_sorted_permissions():
    principal = Principal(
        id="u1",
        provider="github",
        login="member",
        display_name="Member",
        email=None,
        avatar_url=None,
        role="regular",
        permissions=frozenset({"page.tasks", "page.home"}),
    )
    assert principal.as_view()["permissions"] == ["page.home", "page.tasks"]


async def test_permission_revocation_applies_to_live_session(isolated_database_url):
    """管理员取消勾选后，普通用户同一会话的下一次请求立即被拒绝。"""
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    admin, admin_session = await _make_user(sessions, "admin")
    member, member_session = await _make_user(sessions, "regular")
    prefix = "/api/autoeval/v1"
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(admin_session)}
            ) as manager,
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(member_session)}
            ) as regular,
        ):
            catalog = await manager.get(f"{prefix}/admin/permissions/catalog")
            assert catalog.status_code == 200
            keys = [item["key"] for item in catalog.json()["data"]["items"]]
            assert "page.reports" in keys and "page.console" in keys

            detail = await manager.get(f"{prefix}/admin/users/{member.id}/permissions")
            assert detail.status_code == 200
            assert detail.json()["data"]["editable"] is True

            # 默认权限下报告页可读
            assert (await regular.get(f"{prefix}/reports")).status_code == 200

            revoked = await manager.patch(
                f"{prefix}/admin/users/{member.id}/permissions",
                json={"grants": {"page.reports": False}},
            )
            assert revoked.status_code == 200
            items = {item["key"]: item["granted"] for item in revoked.json()["data"]["items"]}
            assert items["page.reports"] is False

            # 未吊销的任务页仍可访问；报告页立刻 403
            assert (await regular.get(f"{prefix}/runs")).status_code == 200
            denied = await regular.get(f"{prefix}/reports")
            assert denied.status_code == 403
            assert "报告管理" in denied.json()["error"]["message"]

            me = await regular.get(f"{prefix}/auth/me")
            assert "page.reports" not in me.json()["data"]["permissions"]
    finally:
        await _cleanup_user(sessions, member.id)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()


async def test_permission_admin_boundaries(isolated_database_url):
    """管理员账号不可配置、普通用户不可调用管理接口、未知权限键 422。"""
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    admin, admin_session = await _make_user(sessions, "admin")
    member, member_session = await _make_user(sessions, "regular")
    prefix = "/api/autoeval/v1"
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(admin_session)}
            ) as manager,
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(member_session)}
            ) as regular,
        ):
            # 普通用户没有管理接口权限
            assert (await regular.get(f"{prefix}/admin/permissions/catalog")).status_code == 403

            # 管理员自身不受功能权限表约束
            own = await manager.patch(
                f"{prefix}/admin/users/{admin.id}/permissions",
                json={"grants": {"page.reports": False}},
            )
            assert own.status_code == 403

            unknown = await manager.patch(
                f"{prefix}/admin/users/{member.id}/permissions",
                json={"grants": {"unknown.key": False}},
            )
            assert unknown.status_code == 422
    finally:
        await _cleanup_user(sessions, member.id)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()


async def test_published_leaderboard_follows_page_leaderboard(isolated_database_url):
    """撤销榜单权限后，正式发布榜单与 /leaderboard 一并拒绝。"""
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    admin, admin_session = await _make_user(sessions, "admin")
    member, member_session = await _make_user(sessions, "regular")
    prefix = "/api/autoeval/v1"
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(admin_session)}
            ) as manager,
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(member_session)}
            ) as regular,
        ):
            published = f"{prefix}/data-workbench/published"
            # 默认开启时普通用户可以读取已发布榜单
            assert (await regular.get(published)).status_code == 200

            revoked = await manager.patch(
                f"{prefix}/admin/users/{member.id}/permissions",
                json={"grants": {"page.leaderboard": False}},
            )
            assert revoked.status_code == 200

            denied = await regular.get(published)
            assert denied.status_code == 403
            assert "测评榜单" in denied.json()["error"]["message"]

            granted = await manager.patch(
                f"{prefix}/admin/users/{member.id}/permissions",
                json={"grants": {"page.leaderboard": True}},
            )
            assert granted.status_code == 200
            assert (await regular.get(published)).status_code == 200
    finally:
        await _cleanup_user(sessions, member.id)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()


async def test_submit_only_account_keeps_submission_but_loses_reads(isolated_database_url):
    """仅保留提交权限的账号可提交测评，但读页面与规划查询一律 403。"""
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    admin, admin_session = await _make_user(sessions, "admin")
    member, member_session = await _make_user(sessions, "regular")
    prefix = "/api/autoeval/v1"
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(admin_session)}
            ) as manager,
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(member_session)}
            ) as regular,
        ):
            submit_only = {key: False for key in DEFAULT_GRANTS}
            submit_only["action.evaluation.submit"] = True
            saved = await manager.patch(
                f"{prefix}/admin/users/{member.id}/permissions",
                json={"grants": submit_only},
            )
            assert saved.status_code == 200

            me = await regular.get(f"{prefix}/auth/me")
            assert me.json()["data"]["permissions"] == ["action.evaluation.submit"]

            # 提交动作通过权限校验，随后是请求体校验而非 403
            submit = await regular.post(f"{prefix}/runs", json={})
            assert submit.status_code == 422
            probe = await regular.post(f"{prefix}/planning/probes", json={})
            assert probe.status_code == 422

            for path in ("/runs", "/reports", "/data-workbench/published", "/planning/runs"):
                response = await regular.get(f"{prefix}{path}")
                assert response.status_code == 403, path
    finally:
        await _cleanup_user(sessions, member.id)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()


async def test_permission_patch_only_targets_requested_user(isolated_database_url):
    """跨用户保存只改目标用户，响应回带该用户，便于前端丢弃过期响应。"""
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    admin, admin_session = await _make_user(sessions, "admin")
    first, _ = await _make_user(sessions, "regular")
    second, _ = await _make_user(sessions, "regular")
    prefix = "/api/autoeval/v1"
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", cookies={"ae_session": str(admin_session)}
        ) as manager:
            saved = await manager.patch(
                f"{prefix}/admin/users/{second.id}/permissions",
                json={"grants": {"page.reports": False}},
            )
            assert saved.status_code == 200
            assert saved.json()["data"]["user_id"] == str(second.id)

            untouched = await manager.get(f"{prefix}/admin/users/{first.id}/permissions")
            items = {item["key"]: item["granted"] for item in untouched.json()["data"]["items"]}
            assert items["page.reports"] is True
    finally:
        await _cleanup_user(sessions, first.id)
        await _cleanup_user(sessions, second.id)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()


async def test_planning_run_reads_follow_task_and_report_permissions(isolated_database_url):
    """仅保留控制台权限不能读取规划轮次与归档报告；任务、报告权限各自生效。"""
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    admin, admin_session = await _make_user(sessions, "admin")
    console_only, console_session = await _make_user(sessions, "regular")
    tasks_only, tasks_session = await _make_user(sessions, "regular")
    prefix = "/api/autoeval/v1"
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(admin_session)}
            ) as manager,
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(console_session)}
            ) as console,
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(tasks_session)}
            ) as tasks,
        ):
            only_console = {key: False for key in DEFAULT_GRANTS}
            only_console["page.console"] = True
            only_tasks = {key: False for key in DEFAULT_GRANTS}
            only_tasks["page.tasks"] = True
            for user, grants in ((console_only, only_console), (tasks_only, only_tasks)):
                saved = await manager.patch(
                    f"{prefix}/admin/users/{user.id}/permissions", json={"grants": grants}
                )
                assert saved.status_code == 200

            run_id = uuid_lib.uuid4()
            runs = f"{prefix}/planning/runs"
            detail = f"{runs}/{run_id}"
            report = f"{runs}/{run_id}/report"

            # 控制台权限仍可读取规划选项，但读不到任务列表、执行环境与归档报告
            assert (await console.get(f"{prefix}/planning/options")).status_code == 200
            for url in (runs, detail, report):
                denied = await console.get(url)
                assert denied.status_code == 403, url
            assert "任务管理" in (await console.get(runs)).json()["error"]["message"]
            assert "报告管理" in (await console.get(report)).json()["error"]["message"]

            # 控制台的只读资源预览不落库，随控制台页面权限放行（后续是入参校验）；
            # 环境预检、探测与导入曲线会写任务记录，仍需提交权限
            preview = await console.post(f"{prefix}/planning/resources/preview", json={})
            assert preview.status_code == 422, preview.text
            for url in (
                f"{prefix}/planning/resources/preflight",
                f"{prefix}/planning/probes",
                f"{prefix}/planning/throughput-profiles",
            ):
                denied = await console.post(url, json={})
                assert denied.status_code == 403, url
                assert "发起、续跑与重试测评" in denied.json()["error"]["message"], url

            # 任务权限可看轮次列表与执行环境（守卫通过，后续返回 404 等业务结果），
            # 归档报告仍需报告权限
            assert (await tasks.get(runs)).status_code == 200
            assert (await tasks.get(detail)).status_code != 403
            assert (await tasks.get(report)).status_code == 403
            # 任务页另两个归档报告入口同口径：保留任务权限、撤销报告权限仍返回 403
            task_report_detail = f"{prefix}/evaluation-tasks/{run_id}"
            assert (await tasks.get(task_report_detail)).status_code != 403
            for url in (
                f"{prefix}/runs/{run_id}/report",
                f"{prefix}/evaluation-tasks/{run_id}/report",
            ):
                denied = await tasks.get(url)
                assert denied.status_code == 403, url
                assert "报告管理" in denied.json()["error"]["message"], url
    finally:
        await _cleanup_user(sessions, console_only.id)
        await _cleanup_user(sessions, tasks_only.id)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()


async def test_config_writes_require_config_permission(isolated_database_url):
    """仅提交测评的账号可自动生成提交所需的执行配置，但不能复制或改名共享配置。"""
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    admin, admin_session = await _make_user(sessions, "admin")
    submit_only, submit_session = await _make_user(sessions, "regular")
    config_only, config_session = await _make_user(sessions, "regular")
    prefix = "/api/autoeval/v1"
    transport = httpx.ASGITransport(app=app)
    try:
        async with (
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(admin_session)}
            ) as manager,
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(submit_session)}
            ) as submitter,
            httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={"ae_session": str(config_session)}
            ) as maintainer,
        ):
            only_submit = {key: False for key in DEFAULT_GRANTS}
            only_submit["action.evaluation.submit"] = True
            only_config = {key: False for key in DEFAULT_GRANTS}
            only_config["action.config.manage"] = True
            for user, grants in ((submit_only, only_submit), (config_only, only_config)):
                saved = await manager.patch(
                    f"{prefix}/admin/users/{user.id}/permissions", json={"grants": grants}
                )
                assert saved.status_code == 200

            compilation = uuid_lib.uuid4()
            copy = f"{prefix}/planning/compilations/{compilation}/copy"
            rename = f"{prefix}/planning/compilations/{compilation}/rename"
            batch = f"{prefix}/planning/batch-configure"
            # 控制台自动生成的入参：指向不存在的模型服务，守卫通过后由业务校验拒绝
            compile_body = {"target_id": str(uuid_lib.uuid4()), "datasets": ["GPQA"]}

            # 提交账号：提交、控制台自动生成配置通过守卫（随后是业务校验），
            # 复制与改名共享配置被拒，撤销配置维护权限不影响新节点提交
            assert (await submitter.post(f"{prefix}/planning/plans", json={})).status_code == 422
            compiled = await submitter.post(batch, json=compile_body)
            assert compiled.status_code == 422, compiled.text
            assert "模型服务" in compiled.json()["error"]["message"]
            for url in (copy, rename):
                denied = await submitter.post(url, json={})
                assert denied.status_code == 403, url
            assert "维护测评配置" in (await submitter.post(copy, json={})).json()["error"]["message"]

            # 配置账号：配置副本与改名通过守卫（后续 404 属业务校验），
            # 自动生成属提交链路，提交与批量生成均被拒
            body = {
                "name": "副本",
                "execution": "local",
                "tool_root": "/opt/aisbench",
                "directory": "/data/inputs",
                "concurrency": 1,
            }
            assert (await maintainer.post(copy, json=body)).status_code == 404
            assert (await maintainer.post(rename, json={"name": "新名称"})).status_code == 404
            refused = await maintainer.post(batch, json=compile_body)
            assert refused.status_code == 403
            assert "发起、续跑与重试测评" in refused.json()["error"]["message"]
            assert (
                await maintainer.post(f"{prefix}/planning/plans", json={})
            ).status_code == 403
    finally:
        await _cleanup_user(sessions, submit_only.id)
        await _cleanup_user(sessions, config_only.id)
        await _cleanup_user(sessions, admin.id)
        await app.state.engine.dispose()


async def test_request_resolves_session_once_and_rechecks_next_request(
    isolated_database_url, monkeypatch
):
    """守卫与处理函数共用请求内依赖缓存：一次请求只解析一次会话，下一次请求重新读取。"""
    app = _make_app(_settings(auth_mode="oauth", database_url=isolated_database_url))
    sessions = app.state.sessions
    member, member_session = await _make_user(sessions, "regular")
    prefix = "/api/autoeval/v1"
    original = guards.resolve_principal
    calls: list[str] = []

    async def counting(request):
        calls.append(request.url.path)
        return await original(request)

    monkeypatch.setattr(guards, "resolve_principal", counting)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", cookies={"ae_session": str(member_session)}
        ) as regular:
            assert (await regular.get(f"{prefix}/reports")).status_code == 200
            assert len(calls) == 1
            # 请求内缓存不跨请求：下一次请求仍重新解析会话与授权
            assert (await regular.get(f"{prefix}/reports")).status_code == 200
            assert len(calls) == 2
    finally:
        await _cleanup_user(sessions, member.id)
        await app.state.engine.dispose()


async def _make_user(sessions, role: str):
    session_id = uuid_lib.uuid4()
    async with sessions() as session:
        user = PlatformUser(
            provider="github",
            provider_uid=f"g-{uuid_lib.uuid4().hex[:10]}",
            login=f"u-{uuid_lib.uuid4().hex[:8]}",
            display_name="Permission Tester",
            role=role,
        )
        session.add(user)
        await session.flush()
        session.add(
            UserSession(
                id=session_id,
                user_id=user.id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await session.commit()
        return user, session_id


async def _cleanup_user(sessions, user_id):
    from sqlalchemy import delete

    from autoeval.identity.models import UserPermission

    async with sessions() as session:
        await session.execute(delete(UserPermission).where(UserPermission.user_id == user_id))
        await session.execute(delete(UserSession).where(UserSession.user_id == user_id))
        await session.execute(delete(PlatformUser).where(PlatformUser.id == user_id))
        await session.commit()