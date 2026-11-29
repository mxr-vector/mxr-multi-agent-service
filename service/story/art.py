"""
剧本模块立绘生成业务层：角色卡"生成立绘"异步任务（story-ai-workspace）。

- 点按触发：从角色卡消息（kind='character'）取当前卡片数据（含用户编辑修订）
  创建 character_art 生成任务后立即返回任务 id，前端轮询任务接口展示进度；
- 后台执行：model/image 工厂生成（同步 SDK 经 asyncio.to_thread）→ 落盘到
  会话资产目录（story/sessions/<session_id>/，沉淀时再复制进角色目录）→
  以 art 消息回填会话（携带来源卡片消息 id，供沉淀关联）；
- 失败路径同样落 art 消息（status=failed + error），抽屉内直接可见失败原因；
- 项目级互斥与剧本生成共用同一在途检查口径（story_generation_tasks）。
"""

import asyncio
import base64
import uuid
from datetime import datetime, timezone

import httpx
from uuid_utils.compat import uuid7

from agent.constants.enums.chat import ChatMessageStatus, ChatRole
from agent.constants.enums.story import StoryMessageKind, StoryTaskStatus, StoryTaskType
from agent.prompts.story import CARD_DATA_KEY
from core.config_snapshot import CFG
from agent.constants.enums.story import StoryProjectStatus
from database.postgre_client import get_session
from database.story.project import ProjectRepository
from database.story.session import (
    GenerationTaskRepository,
    MessageRepository,
    SessionRepository,
)
from exception.bad_except import bad_except
from model.image.factory import OUTPUT_FORMAT, generate_image
from service.story.contract import correct_scenery_art_prompt, is_pure_scenery
from service.story.session import (
    register_generation,
    release_session,
    reserve_session,
)
from service.story.storage import (
    SESSION_ASSET_ROOT,
    resolve_upload_path,
    rmdir_if_empty,
    unlink_quietly,
    write_seq_file,
)
from utils.logger import logger

# URL 形态生成结果下载超时（秒）
_URL_DOWNLOAD_TIMEOUT = 120.0


def _decode_image_content(content: str) -> bytes:
    """图像工厂返回内容解码：URL 直链下载或 base64 解码。"""
    if content.startswith(("http://", "https://")):
        resp = httpx.get(content, timeout=_URL_DOWNLOAD_TIMEOUT, follow_redirects=True)
        resp.raise_for_status()
        return resp.content
    return base64.b64decode(content)


class ArtGenerationService:
    """立绘生成业务层：任务创建、后台执行与 art 消息回填。"""

    async def start(
        self,
        ctx,
        message_id: uuid.UUID,
        size: str | None = None,
        quality: str | None = None,
        reference_images: list[str] | None = None,
    ) -> dict:
        """从角色卡消息发起立绘生成，返回生成任务记录（前端轮询详情）。"""
        if not ctx.user_id:
            bad_except("立绘生成仅支持用户通道调用")
        async with get_session() as db:
            message, story_session, project = await self._assert_message_owned(
                db, message_id, ctx
            )
            session_id = message.session_id
            session_hex = session_id.hex
            # 会话级互斥（占位 sentinel）：与剧本生成共用注册表，防止同会话
            # 并发生成；后续失败归还占位；真实任务在 create_task 后注册
            reserve_session(session_hex)
            try:
                card = (message.params or {}).get(CARD_DATA_KEY)
                if not isinstance(card, dict):
                    bad_except("该消息不是可生成的角色卡")
                prompt = correct_scenery_art_prompt(
                    card,
                    (card.get("art_prompt") or "").strip(),
                    pure_scenery=is_pure_scenery(message.params or {}),
                )
                if not prompt:
                    bad_except("该角色卡缺少出图提示词，请先编辑补全")
                if await GenerationTaskRepository(db).has_running(project.id):
                    bad_except("本项目已有生成任务进行中，请稍候")

                card_name = str(card.get("name") or "角色")
                message_repo = MessageRepository(db)
                art_msg_id = uuid7()
                seq = await message_repo.next_sequence(session_id)
                await message_repo.create(
                    message_id=art_msg_id,
                    session_id=session_id,
                    role=ChatRole.ASSISTANT.value,
                    sequence=seq,
                    kind=StoryMessageKind.ART.value,
                    status=ChatMessageStatus.GENERATING.value,
                    content=f"立绘：{card_name}",
                    prompt=prompt,
                    params={
                        "card_message_id": message_id.hex,
                        "card_name": card_name,
                        "size": size,
                        "quality": quality,
                        "reference_images": reference_images or [],
                        "source": "ai",
                    },
                )
                gen_task = await GenerationTaskRepository(db).create(
                    task_id=uuid7(),
                    project_id=project.id,
                    task_type=StoryTaskType.CHARACTER_ART.value,
                    session_id=session_id,
                    target_type=StoryMessageKind.ART.value,
                    target_id=art_msg_id,
                    provider="image",
                    model=CFG.image.model_name,
                    prompt=prompt,
                    params={
                        "art_message_id": art_msg_id.hex,
                        "card_message_id": message_id.hex,
                        "card": card,
                        "size": size,
                        "quality": quality,
                        "reference_images": reference_images or [],
                    },
                )
                art_msg = await message_repo.get(art_msg_id)
                if art_msg:
                    await message_repo.update_fields(
                        art_msg,
                        {
                            "params": {
                                **(art_msg.params or {}),
                                "generation_task_id": gen_task.id.hex,
                            }
                        },
                    )
                await SessionRepository(db).touch(
                    story_session,
                    message_delta=1,
                    message_at=datetime.now(timezone.utc),
                )
                await db.commit()
            except BaseException:
                release_session(session_hex)
                raise

        run_task = asyncio.create_task(
            self._run(
                gen_task_id=gen_task.id,
                project_id=project.id,
                session_id=session_id,
                art_message_id=art_msg_id,
                card_message_id=message_id,
                card_name=card_name,
                prompt=prompt,
                size=size,
                quality=quality,
                reference_images=reference_images,
            )
        )
        register_generation(session_hex, run_task)
        return gen_task.to_dict()

    async def start_direct(
        self,
        ctx,
        session_id: uuid.UUID,
        prompt: str,
        name: str | None = None,
        card_message_id: uuid.UUID | None = None,
        size: str | None = None,
        quality: str | None = None,
        reference_images: list[str] | None = None,
    ) -> dict:
        """直接在会话中根据提示词发起生图任务。"""
        if not ctx.user_id:
            bad_except("立绘生成仅支持用户通道调用")
        prompt = (prompt or "").strip()
        if not prompt:
            bad_except("出图提示词不能为空")
        raw_name = (name or "").strip()
        card_name = raw_name or "图片"
        display_name = raw_name or "图像"
        session_hex = session_id.hex

        async with get_session() as db:
            story_session, project = await self._assert_session_owned(
                db, session_id, ctx
            )
            if await GenerationTaskRepository(db).has_running(project.id):
                bad_except("本项目已有生成任务进行中，请稍候")
            reserve_session(session_hex)
            try:
                message_repo = MessageRepository(db)
                if card_message_id:
                    source = await message_repo.get(card_message_id)
                    if (
                        not source
                        or source.session_id != session_id
                        or source.kind
                        not in (
                            StoryMessageKind.CHARACTER.value,
                            StoryMessageKind.KEYFRAME.value,
                        )
                    ):
                        bad_except("关联卡片不存在或不属于当前会话")
                    source_params = source.params or {}
                    card = source_params.get(CARD_DATA_KEY)
                    if source.kind == StoryMessageKind.CHARACTER.value and isinstance(
                        card, dict
                    ):
                        prompt = correct_scenery_art_prompt(
                            card, prompt, pure_scenery=is_pure_scenery(source_params)
                        )
                # 记录用户请求指令消息
                user_seq = await message_repo.next_sequence(session_id)
                user_content = (
                    f"创建图片：{display_name}\n提示词：{prompt}"
                    if raw_name
                    else f"创建图片\n提示词：{prompt}"
                )
                user_img = reference_images[0] if reference_images else None
                await message_repo.create(
                    message_id=uuid7(),
                    session_id=session_id,
                    role=ChatRole.USER.value,
                    sequence=user_seq,
                    kind=StoryMessageKind.GENERAL.value,
                    content=user_content,
                    image_file=user_img,
                    prompt=prompt,
                    params={
                        "type": "create_art",
                        "size": size,
                        "quality": quality,
                        "card_name": card_name,
                        "reference_images": reference_images or [],
                    },
                )
                # 预创建一条 generating 状态的 art 消息，使会话流中立即展示图片卡片
                art_msg_id = uuid7()
                art_seq = await message_repo.next_sequence(session_id)
                art_content = (
                    card_name
                    if (
                        card_name.startswith("立绘")
                        or card_name.startswith("关键帧")
                        or card_name.startswith("图片")
                    )
                    else f"图片：{display_name}"
                )
                is_kf = (
                    card_name.startswith("关键帧")
                    or card_name.startswith("镜头")
                    or "关键帧" in card_name
                    or "分镜" in card_name
                )
                card_type = "keyframe" if is_kf else "character"
                await message_repo.create(
                    message_id=art_msg_id,
                    session_id=session_id,
                    role=ChatRole.ASSISTANT.value,
                    sequence=art_seq,
                    kind=StoryMessageKind.ART.value,
                    status=ChatMessageStatus.GENERATING.value,
                    content=art_content,
                    prompt=prompt,
                    params={
                        "card_message_id": (
                            card_message_id.hex if card_message_id else None
                        ),
                        "card_name": card_name,
                        "card_type": card_type,
                        "size": size,
                        "quality": quality,
                        "reference_images": reference_images or [],
                        "source": "ai",
                    },
                )
                gen_task = await GenerationTaskRepository(db).create(
                    task_id=uuid7(),
                    project_id=project.id,
                    task_type=(
                        StoryTaskType.IMAGE.value
                        if is_kf
                        else StoryTaskType.CHARACTER_ART.value
                    ),
                    session_id=session_id,
                    target_type=StoryMessageKind.ART.value,
                    target_id=art_msg_id,
                    provider="image",
                    model=CFG.image.model_name,
                    prompt=prompt,
                    params={
                        "art_message_id": art_msg_id.hex,
                        "card_message_id": (
                            card_message_id.hex if card_message_id else None
                        ),
                        "card_name": card_name,
                        "card_type": card_type,
                        "size": size,
                        "quality": quality,
                        "reference_images": reference_images or [],
                    },
                )
                art_msg = await message_repo.get(art_msg_id)
                if art_msg:
                    await message_repo.update_fields(
                        art_msg,
                        {
                            "params": {
                                **(art_msg.params or {}),
                                "generation_task_id": gen_task.id.hex,
                            }
                        },
                    )
                await SessionRepository(db).touch(
                    story_session,
                    message_delta=2,
                    message_at=datetime.now(timezone.utc),
                )
                await db.commit()
            except BaseException:
                release_session(session_hex)
                raise

        run_task = asyncio.create_task(
            self._run(
                gen_task_id=gen_task.id,
                project_id=project.id,
                session_id=session_id,
                art_message_id=art_msg_id,
                card_message_id=card_message_id,
                card_name=card_name,
                prompt=prompt,
                size=size,
                quality=quality,
                reference_images=reference_images,
            )
        )
        register_generation(session_hex, run_task)
        return gen_task.to_dict()

    async def _assert_session_owned(self, db, session_id: uuid.UUID, ctx):
        """会话须存在且所属项目归属当前用户，返回 (会话, 项目)。"""
        story_session = await SessionRepository(db).get(session_id)
        if story_session is None:
            bad_except(f"会话不存在: {session_id.hex}")
        project = await ProjectRepository(db).get(story_session.project_id)
        if (
            project is None
            or project.status == StoryProjectStatus.DELETED
            or project.user_id != ctx.user_id
        ):
            bad_except(f"会话不存在: {session_id.hex}")
        return story_session, project

    async def _assert_message_owned(self, db, message_id: uuid.UUID, ctx):
        """消息须存在且所属项目归属当前用户，返回 (消息, 会话, 项目)。"""
        message = await MessageRepository(db).get(message_id)
        if message is None:
            bad_except(f"消息不存在: {message_id.hex}")
        story_session = await SessionRepository(db).get(message.session_id)
        if story_session is None:
            bad_except(f"消息不存在: {message_id.hex}")
        project = await ProjectRepository(db).get(story_session.project_id)
        if (
            project is None
            or project.status == StoryProjectStatus.DELETED
            or project.user_id != ctx.user_id
        ):
            bad_except(f"消息不存在: {message_id.hex}")
        return message, story_session, project

    async def _run(
        self,
        gen_task_id: uuid.UUID,
        project_id: uuid.UUID,
        session_id: uuid.UUID,
        art_message_id: uuid.UUID | None,
        card_message_id: uuid.UUID | None,
        card_name: str,
        prompt: str,
        size: str | None,
        quality: str | None,
        reference_images: list[str] | None = None,
    ) -> None:
        """后台生成协程：生图 → 落盘 → art 消息回填 → 任务终态。"""

        async def _update_task(fields: dict) -> None:
            async with get_session() as db:
                row = await GenerationTaskRepository(db).get(gen_task_id)
                if row is not None:
                    await GenerationTaskRepository(db).update_fields(row, fields)
                    await db.commit()

        try:
            await _update_task(
                {
                    "status": StoryTaskStatus.GENERATING.value,
                    "progress": 10,
                    "started_at": datetime.now(timezone.utc),
                }
            )
            # 同步 SDK 经线程池执行（对齐项目"同步 IO 包 to_thread"约定）；
            # size/quality 传 None 时工厂回落 image 角色配置，调用方仅按需覆盖；
            # reference_images 支持基于参考图生成形象
            contents = await asyncio.to_thread(
                generate_image,
                prompt,
                size,
                quality=quality,
                reference_images=reference_images,
            )
            if not contents or not contents[0]:
                raise RuntimeError("图像模型返回空结果")
            data = await asyncio.to_thread(_decode_image_content, contents[0])
            rel_dir = f"{SESSION_ASSET_ROOT}/{session_id.hex}"
            filename = await asyncio.to_thread(
                write_seq_file,
                resolve_upload_path(rel_dir),
                "art",
                OUTPUT_FORMAT,
                data,
            )
            image_file = f"{rel_dir}/{filename}"
            await _update_task({"progress": 90})

            async with get_session() as db:
                session_repo = SessionRepository(db)
                story_session = await session_repo.get(session_id)
                if story_session is None:
                    # 会话已被删除：丢弃产物，不留孤儿消息与文件（无外键需自守）
                    unlink_quietly(image_file)
                    rmdir_if_empty(rel_dir)
                    await _update_task(
                        {
                            "status": StoryTaskStatus.CANCELLED.value,
                            "finished_at": datetime.now(timezone.utc),
                            "error_message": "会话已删除，产物丢弃",
                        }
                    )
                    return
                message_repo = MessageRepository(db)
                art_msg = (
                    await message_repo.get(art_message_id) if art_message_id else None
                )
                if art_msg is not None:
                    await message_repo.update_fields(
                        art_msg,
                        {
                            "image_file": image_file,
                            "status": ChatMessageStatus.DONE.value,
                            "params": {
                                **(art_msg.params or {}),
                                "generation_task_id": gen_task_id.hex,
                                "source": "ai",
                            },
                        },
                    )
                else:
                    seq = await message_repo.next_sequence(session_id)
                    art_title = (
                        card_name
                        if (
                            card_name.startswith("立绘")
                            or card_name.startswith("关键帧")
                            or card_name.startswith("图片")
                        )
                        else f"图片：{card_name}"
                    )
                    await message_repo.create(
                        message_id=uuid7(),
                        session_id=session_id,
                        role=ChatRole.ASSISTANT.value,
                        sequence=seq,
                        kind=StoryMessageKind.ART.value,
                        content=art_title,
                        image_file=image_file,
                        prompt=prompt,
                        params={
                            "card_message_id": (
                                card_message_id.hex if card_message_id else None
                            ),
                            "generation_task_id": gen_task_id.hex,
                            "source": "ai",
                        },
                    )
                    await session_repo.touch(
                        story_session,
                        message_delta=1,
                        message_at=datetime.now(timezone.utc),
                    )
                # 项目生成冗余计数同步（与剧本生成同口径）
                project = await ProjectRepository(db).get(project_id)
                if project is not None:
                    await ProjectRepository(db).update_fields(
                        project,
                        {
                            "generation_count": await GenerationTaskRepository(
                                db
                            ).count_by_project(project_id),
                            "last_generated_at": datetime.now(timezone.utc),
                        },
                    )
                await db.commit()
            await _update_task(
                {
                    "status": StoryTaskStatus.SUCCEEDED.value,
                    "progress": 100,
                    "result_image_file": image_file,
                    "finished_at": datetime.now(timezone.utc),
                }
            )
        except asyncio.CancelledError:
            # 任务被取消（用户停止/会话删除）：任务行落取消终态，不留在途僵尸
            try:
                if art_message_id:
                    async with get_session() as db:
                        art_msg = await MessageRepository(db).get(art_message_id)
                        if art_msg is not None:
                            await MessageRepository(db).update_fields(
                                art_msg,
                                {
                                    "status": ChatMessageStatus.STOPPED.value,
                                    "error": "生成被取消",
                                },
                            )
                            await db.commit()
                await _update_task(
                    {
                        "status": StoryTaskStatus.CANCELLED.value,
                        "finished_at": datetime.now(timezone.utc),
                        "error_message": "生成被取消",
                    }
                )
            except Exception as inner_exc:
                logger.error(
                    f"[STORY] 立绘取消终态落库失败 task={gen_task_id.hex}: {inner_exc}"
                )
            raise
        except Exception as exc:
            logger.exception(f"[STORY] 立绘生成失败 task={gen_task_id.hex}: {exc}")
            # 失败也落 art 消息（failed），抽屉内直接可见失败原因并可重试；
            # 会话已删除时跳过消息落库（不留孤儿），但任务仍落 failed 终态
            try:
                async with get_session() as db:
                    if await SessionRepository(db).get(session_id) is None:
                        logger.info(
                            f"[STORY] 会话已删除，跳过失败消息落库 task={gen_task_id.hex}"
                        )
                    else:
                        message_repo = MessageRepository(db)
                        art_msg = (
                            await message_repo.get(art_message_id)
                            if art_message_id
                            else None
                        )
                        if art_msg is not None:
                            await message_repo.update_fields(
                                art_msg,
                                {
                                    "status": ChatMessageStatus.FAILED.value,
                                    "error": str(exc)[:500],
                                },
                            )
                        else:
                            seq = await message_repo.next_sequence(session_id)
                            art_title = (
                                card_name
                                if (
                                    card_name.startswith("立绘")
                                    or card_name.startswith("关键帧")
                                    or card_name.startswith("图片")
                                )
                                else f"图片：{card_name}"
                            )
                            await message_repo.create(
                                message_id=uuid7(),
                                session_id=session_id,
                                role=ChatRole.ASSISTANT.value,
                                sequence=seq,
                                kind=StoryMessageKind.ART.value,
                                content=art_title,
                                prompt=prompt,
                                status=ChatMessageStatus.FAILED.value,
                                error=str(exc)[:500],
                                params={
                                    "card_message_id": (
                                        card_message_id.hex if card_message_id else None
                                    ),
                                    "generation_task_id": gen_task_id.hex,
                                    "source": "ai",
                                },
                            )
                        await db.commit()
            except Exception as inner_exc:
                logger.error(f"[STORY] 立绘失败消息落库失败: {inner_exc}")
            await _update_task(
                {
                    "status": StoryTaskStatus.FAILED.value,
                    "finished_at": datetime.now(timezone.utc),
                    "error_message": str(exc)[:500],
                }
            )
