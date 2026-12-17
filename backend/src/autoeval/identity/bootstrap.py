"""Interactive first-superadmin provisioning for disconnected deployments."""

import argparse
import asyncio
import getpass
import sys
import uuid
import warnings

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from autoeval.identity.models import PasswordCredential, PlatformUser, active_superadmins
from autoeval.identity.passwords import hash_password
from autoeval.identity.schemas import CreatePasswordUser
from autoeval.infrastructure.audit import record_audit
from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.db import create_database


async def bootstrap(sessions, account: CreatePasswordUser):
    encoded = hash_password(account.password.get_secret_value())
    async with sessions() as session, session.begin():
        # Serialize with other installers and account/role updates, including an empty table.
        await session.execute(text("LOCK TABLE platform_user IN SHARE ROW EXCLUSIVE MODE"))
        if await session.scalar(
            select(PlatformUser.id).where(PlatformUser.role == "superadmin").limit(1)
        ):
            raise ValueError("已有超级管理员，不能重复初始化或修改现有账号")
        uid = account.username.lower()
        if await session.scalar(
            select(PlatformUser.id).where(
                PlatformUser.provider == "password", PlatformUser.provider_uid == uid
            )
        ):
            raise ValueError("该用户名已存在，不能覆盖现有账号")
        user = PlatformUser(
            provider="password",
            provider_uid=uid,
            login=account.username,
            display_name=account.username,
            role="superadmin",
        )
        session.add(user)
        await session.flush()
        session.add(PasswordCredential(user_id=user.id, password_hash=encoded))
        record_audit(
            session,
            action="user.bootstrap",
            resource_type="platform_user",
            resource_id=str(user.id),
            run_id=None,
            outcome="success",
            request_id=str(uuid.uuid4()),
            details={"provider": "password"},
        )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username", nargs="?")
    parser.add_argument("--check", action="store_true", help="Check for a password superadmin")
    args = parser.parse_args()
    settings = get_settings()
    if args.check:
        engine, sessions = create_database(settings)
        try:
            async with sessions() as session:
                if not await session.scalar(select(active_superadmins([]).exists())):
                    raise SystemExit("没有可用的密码超级管理员")
        except SQLAlchemyError:
            raise SystemExit("请核对账号数据库及迁移版本") from None
        finally:
            await engine.dispose()
        return
    if not args.username:
        parser.error("请指定首位超级管理员的用户名")
    if settings.auth_mode == "local" or not sys.stdin.isatty():
        raise SystemExit("请启用平台登录，并从交互终端执行初始化")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("首位超级管理员密码（12–128 个字符）: ")
        if password != getpass.getpass("再次输入密码: "):
            raise SystemExit("两次输入的密码不一致")
    try:
        account = CreatePasswordUser(username=args.username, password=password)
    except ValidationError:
        raise SystemExit("用户名或密码不符合平台账号规则") from None
    engine, sessions = create_database(settings)
    try:
        await bootstrap(sessions, account)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except SQLAlchemyError:
        raise SystemExit("初始化失败，请检查数据库和迁移版本") from None
    finally:
        await engine.dispose()
    print("已创建首位超级管理员，请通过平台登录验证")


if __name__ == "__main__":
    asyncio.run(main())
