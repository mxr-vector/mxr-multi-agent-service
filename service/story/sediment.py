"""
剧本模块沉淀业务层：生成会话产物 → 正式资产（story-ai-workspace）。

三类沉淀动作，均以会话消息为输入：
- 剧本卡"存为版本"：kind='script' 消息 → story_scripts 新版本
  （source='ai'，source_message_id/generation_task_id 溯源；重复沉淀产生
  新版本而非覆盖，对齐 spec）；
- 角色卡编辑：kind='character' 消息上的卡片字段修订（沉淀以修订后内容
  入库，对齐 spec"编辑后沉淀以修订内容入库"场景）；
- 角色卡"存入角色库"：单事务完成 建角色 → 立绘（source='ai'，会话内
  已生成的 art 消息一并收编）→ 出演登记 → 冗余计数重算；同名角色由
  前端先行提示，服务端按 mode（new/merge）执行；卡片与立绘消息打上
  sedimented 标记保证幂等（重复沉淀拒绝）。

未沉淀的产物不进任何正式资产表，随会话删除丢弃。
"""

import asyncio
import re
import uuid

from sqlalchemy import select
from uuid_utils.compat import uuid7

from agent.constants.enums.chat import ChatMessageStatus
from agent.constants.enums.story import StoryMessageKind
from agent.prompts.story import CARD_DATA_KEY, KEYFRAME_DATA_KEY
from database.postgre_client import get_session
from database.story.character import CharacterArtRepository, CharacterRepository
from database.story.project import (
    KeyframeRepository,
    ProjectAssetRepository,
    ProjectRepository,
    ScriptRepository,
)
from database.story.session import MessageRepository
from entity.story.project import StoryKeyframe
from entity.story.session import StoryMessage
from exception.bad_except import bad_except
from model.image.factory import OUTPUT_FORMAT
from service.story.cast_match import (
    auto_bind_keyframe_characters,
    load_cast_bindings,
    script_keyframe_lines,
)
from service.story.contract import correct_scenery_art_prompt
from service.story.storage import (
    character_art_dir,
    keyframe_image_dir,
    resolve_upload_path,
    rmdir_if_empty,
    unlink_quietly,
    write_seq_file,
)
from utils.env import ENV

# 消息沉淀标记键（幂等守卫）
_SEDIMESTED_KEY = "sedimented_character_id"
_SEDIMENTED_KEYFRAME_KEY = "sedimented_keyframe_id"

# 角色名长度上限（对齐 service/story/character.py 的 _CHARACTER_NAME_MAX，
# 沉淀路径绕过 CharacterService 校验，需在此拦住超长 AI 产出）
_NAME_MAX = 100

# 卡片可编辑字段白名单
_CARD_EDITABLE = {
    "name",
    "role_type",
    "profile",
    "visual_profile",
    "appearance_prompt",
    "art_prompt",
    "negative_prompt",
}


async def _remove_files_quietly(paths: list[str]) -> None:
    """尽力删除被替换的旧资产文件并清理空目录，失败不影响业务结果。"""

    def _cleanup() -> None:
        for path in paths:
            unlink_quietly(path)
            parent = path.rsplit("/", 1)[0] if "/" in path else None
            if parent:
                rmdir_if_empty(parent)

    await asyncio.to_thread(_cleanup)


class SedimentService:
    """沉淀业务层：剧本版本 / 角色库角色两条收敛路径。"""

    # ---------- 共享 ----------

    async def _assert_message_owned(self, db, message_id: uuid.UUID, ctx):
        """消息须存在且所属项目归属当前用户，返回 (消息, 项目)。"""
        from service.story.art import ArtGenerationService

        (
            message,
            story_session,
            project,
        ) = await ArtGenerationService()._assert_message_owned(db, message_id, ctx)
        return message, project

    def _load_card(self, message: StoryMessage) -> dict:
        """取角色卡数据（缺失/非卡片消息拒绝）。"""
        card = (message.params or {}).get(CARD_DATA_KEY)
        if message.kind != StoryMessageKind.CHARACTER.value or not isinstance(
            card, dict
        ):
            bad_except("该消息不是角色卡")
        return card

    # ---------- 角色卡编辑（沉淀前修订） ----------

    async def edit_card(self, ctx, message_id: uuid.UUID, fields: dict) -> dict:
        """编辑角色卡字段（白名单内显式传入）；修订直接更新消息卡片数据。"""
        if not ctx.user_id:
            bad_except("角色卡仅支持用户通道调用")
        updates = {
            key: value for key, value in (fields or {}).items() if key in _CARD_EDITABLE
        }
        if not updates:
            bad_except("没有可编辑的字段")
        async with get_session() as db:
            message, _ = await self._assert_message_owned(db, message_id, ctx)
            card = dict(self._load_card(message))
            if "name" in updates:
                name = str(updates["name"] or "").strip()
                if not name:
                    bad_except("角色名不能为空")
                if len(name) > _NAME_MAX:
                    bad_except(f"角色名不能超过 {_NAME_MAX} 字符")
                updates["name"] = name
            if "role_type" in updates and updates["role_type"] not in (
                None,
                "protagonist",
                "supporting",
                "antagonist",
                "npc",
                "other",
                "scenery",
                "building",
                "landscape",
            ):
                bad_except(f"角色类型非法: {updates['role_type']}")
            card.update(updates)
            card["art_prompt"] = (
                correct_scenery_art_prompt(card, (card.get("art_prompt") or "").strip())
                or None
            )
            message.prompt = card["art_prompt"]
            message.params = {
                **(message.params or {}),
                CARD_DATA_KEY: card,
                "edited_by_user": True,
            }
            message.content = f"角色卡：{card['name']}"
            await MessageRepository(db).update_fields(message, {})
            await db.commit()
            return message.to_dict()

    # ---------- 剧本沉淀 ----------

    async def save_script(
        self, ctx, message_id: uuid.UUID, title: str | None, set_current: bool
    ) -> dict:
        """剧本卡"存为版本"：kind='script' 消息 → 项目剧本新版本（source='ai'）。"""
        if not ctx.user_id:
            bad_except("剧本沉淀仅支持用户通道调用")
        async with get_session() as db:
            message, project = await self._assert_message_owned(db, message_id, ctx)
            if message.kind != StoryMessageKind.SCRIPT.value:
                bad_except("该消息不是剧本卡")
            if (
                message.status != ChatMessageStatus.DONE.value
                or not (message.content or "").strip()
            ):
                bad_except("该剧本卡尚未完成，无法沉淀")
            # 行锁串行化版本号分配（对齐 ScriptService.save）
            project_repo = ProjectRepository(db)
            await project_repo.get_for_update(project.id)
            script_repo = ScriptRepository(db)
            version = await script_repo.next_version(project.id)
            current = await script_repo.get_current(project.id)
            make_current = set_current or current is None
            if make_current:
                await script_repo.clear_current(project.id)
            script = await script_repo.create(
                script_id=uuid7(),
                project_id=project.id,
                version=version,
                content=message.content.strip(),
                title=(title or "").strip() or None,
                source="ai",
                source_message_id=message.id,
                generation_task_id=self._gen_task_id(message),
                is_current=make_current,
            )
            await project_repo.recount_assets(project)
            await db.commit()
            return script.to_dict()

    @staticmethod
    def _gen_task_id(message: StoryMessage) -> uuid.UUID | None:
        """从消息 params 提取生成任务 id（溯源用，缺失返回 None）。"""
        raw = (message.params or {}).get("generation_task_id")
        if not raw:
            return None
        try:
            return uuid.UUID(str(raw))
        except ValueError:
            return None

    # ---------- 角色卡沉淀 ----------

    async def save_character(
        self,
        ctx,
        message_id: uuid.UUID,
        mode: str,
        character_id: uuid.UUID | None,
        art_message_ids: list[uuid.UUID] | None = None,
    ) -> dict:
        """角色卡"存入角色库"：单事务完成建角色/并入 + 立绘收编 + 出演登记。

        mode='new' 新建角色（同名由前端先行提示选择）；mode='merge' 并入
        character_id 指向的既有角色（仅新增立绘与出演登记，不改人设）。
        art_message_ids 可指定要收编的立绘消息列表，缺省为收编全部未沉淀立绘。
        """
        if not ctx.user_id:
            bad_except("角色沉淀仅支持用户通道调用")
        if mode not in ("new", "merge"):
            bad_except(f"沉淀方式非法: {mode}")
        if mode == "merge" and character_id is None:
            bad_except("并入既有角色时须提供 character_id")
        async with get_session() as db:
            _, project = await self._assert_message_owned(db, message_id, ctx)
            # 行锁串行化幂等检查：并发双击/重试时先加锁再读标记，防
            # "读-改-写"窗口内两个请求同时通过检查各自建角色（重复沉淀）
            message = await MessageRepository(db).get_for_update(message_id)
            if message is None:
                bad_except(f"消息不存在: {message_id.hex}")
            card = self._load_card(message)
            if (message.params or {}).get(_SEDIMESTED_KEY):
                bad_except("该角色卡已沉淀过，请勿重复操作")
            name = str(card.get("name") or "").strip()
            if not name:
                bad_except("角色卡缺少角色名，请先编辑补全")
            if len(name) > _NAME_MAX:
                bad_except(f"角色名不能超过 {_NAME_MAX} 字符")

            char_repo = CharacterRepository(db)
            art_repo = CharacterArtRepository(db)
            asset_repo = ProjectAssetRepository(db)

            if mode == "new":
                character = await char_repo.create(
                    character_id=uuid7(),
                    user_id=ctx.user_id,
                    name=name,
                    role_type=card.get("role_type"),
                    profile=card.get("profile") or {},
                    style=card.get("visual_profile") or {},
                    appearance_prompt=card.get("appearance_prompt"),
                    negative_prompt=card.get("negative_prompt"),
                )
            else:
                character = await char_repo.get_for_update(character_id)
                if character is None or character.user_id != ctx.user_id:
                    bad_except("角色不存在")

            # 收编会话内已生成且未沉淀的立绘消息（复制文件进角色目录）；
            # 复制件登记 copied_files，事务失败回滚时补偿回收（对齐
            # service/story/project.py 的 _rollback_keyframe_moves 范式，
            # 避免留下无 DB 引用的孤儿文件）
            art_messages = await self._collect_art_messages(db, message_id)
            if art_message_ids is not None:
                wanted_ids = {mid.hex for mid in art_message_ids}
                art_messages = [m for m in art_messages if m.id.hex in wanted_ids]
            made_primary = not any(
                art.is_primary for art in await art_repo.list_by_character(character.id)
            )
            saved_arts = []
            copied_files: "list[str]" = []
            try:
                for index, art_message in enumerate(art_messages):
                    image_file = await self._copy_into_character_dir(
                        art_message.image_file, ctx.user_id, character
                    )
                    copied_files.append(image_file)
                    art = await art_repo.create(
                        art_id=uuid7(),
                        character_id=character.id,
                        image_file=image_file,
                        name=character.name,
                        art_type="character_sheet",
                        source="ai",
                        prompt=art_message.prompt,
                        negative_prompt=card.get("negative_prompt"),
                        params={
                            "source_message_id": art_message.id.hex,
                            "generation_task_id": (art_message.params or {}).get(
                                "generation_task_id"
                            ),
                        },
                        is_primary=made_primary and index == 0,
                    )
                    saved_arts.append(art)
                    # 沉淀标记（幂等守卫）
                    art_message.params = {
                        **(art_message.params or {}),
                        _SEDIMESTED_KEY: character.id.hex,
                    }
                    await MessageRepository(db).update_fields(art_message, {})

                # 冗余计数按真实数量重算；merge 模式不改共享角色的头像
                # （头像跨项目可见，本入口无"改全局角色"预期，防可见漂移）
                character.art_count = len(
                    await art_repo.list_by_character(character.id)
                )
                if mode == "new" and saved_arts and not character.avatar_file:
                    character.avatar_file = saved_arts[0].image_file

                # 出演登记（引用既有编排语义，重复登记静默跳过）
                casting_added = False
                if not await asset_repo.exists(project.id, "character", character.id):
                    sort_order = await asset_repo.next_sort_order(
                        project.id, "character"
                    )
                    await asset_repo.add(
                        uuid7(),
                        project.id,
                        "character",
                        character.id,
                        sort_order=sort_order,
                    )
                    casting_added = True

                # 项目冗余计数重算（character_count/art_count 口径为编排表）
                await ProjectRepository(db).recount_assets(project)

                # 卡片消息沉淀标记
                message.params = {
                    **(message.params or {}),
                    _SEDIMESTED_KEY: character.id.hex,
                }
                await MessageRepository(db).update_fields(message, {})
                await db.commit()
            except BaseException:
                # 事务已回滚，回收已落盘的复制件（尽力而为，不掩盖原异常）
                for rel in copied_files:
                    unlink_quietly(rel)
                raise
            return {
                "mode": mode,
                "character": character.to_dict(),
                "saved_art_count": len(saved_arts),
                "casting_added": casting_added,
            }

    async def save_art(
        self,
        ctx,
        art_message_id: uuid.UUID,
        character_id: uuid.UUID | None = None,
    ) -> dict:
        """单个立绘消息存入角色库：把立绘复制进角色目录并创建角色立绘记录。

        若未传入 character_id，则尝试根据立绘消息绑定的角色卡自动处理：
        1. 若关联的角色卡已沉淀，则直接存入该沉淀后的角色；
        2. 若关联的角色卡未沉淀，但库中存在同名角色，则并入该角色；
        3. 若角色库中不存在同名角色，则自动根据角色卡创建新角色并将当前立绘存入。
        """
        if not ctx.user_id:
            bad_except("立绘沉淀仅支持用户通道调用")
        async with get_session() as db:
            _, project = await self._assert_message_owned(db, art_message_id, ctx)
            message_repo = MessageRepository(db)
            art_message = await message_repo.get_for_update(art_message_id)
            if art_message is None:
                bad_except(f"立绘消息不存在: {art_message_id.hex}")
            if art_message.kind != StoryMessageKind.ART.value:
                bad_except("该消息不是立绘消息")
            if (
                art_message.status != ChatMessageStatus.DONE.value
                or not art_message.image_file
            ):
                bad_except("立绘尚未完成生成或文件缺失")
            if (art_message.params or {}).get(_SEDIMESTED_KEY):
                bad_except("该立绘已存入角色库，请勿重复操作")

            char_repo = CharacterRepository(db)
            art_repo = CharacterArtRepository(db)
            asset_repo = ProjectAssetRepository(db)

            # 寻找关联的角色卡消息
            card_message_id_raw = (art_message.params or {}).get("card_message_id")
            card_message = None
            card_data: dict = {}
            if card_message_id_raw:
                try:
                    card_message = await message_repo.get_for_update(
                        uuid.UUID(str(card_message_id_raw))
                    )
                    if card_message:
                        card_data = self._load_card(card_message)
                except Exception:
                    pass

            target_char = None
            if character_id is not None:
                target_char = await char_repo.get_for_update(character_id)
                if target_char is None or target_char.user_id != ctx.user_id:
                    bad_except("指定的目标角色不存在")
            elif card_message:
                sedimented_char_id = (card_message.params or {}).get(_SEDIMESTED_KEY)
                if sedimented_char_id:
                    try:
                        target_char = await char_repo.get_for_update(
                            uuid.UUID(str(sedimented_char_id))
                        )
                    except Exception:
                        pass
                if target_char is None and card_data.get("name"):
                    existing_chars, _ = await char_repo.list(
                        ctx.user_id, page=1, size=20, keyword=card_data["name"]
                    )
                    match = next(
                        (c for c in existing_chars if c.name == card_data["name"]), None
                    )
                    if match:
                        target_char = await char_repo.get_for_update(match.id)
                    else:
                        # 自动以角色卡创建新角色
                        target_char = await char_repo.create(
                            character_id=uuid7(),
                            user_id=ctx.user_id,
                            name=str(card_data["name"]).strip(),
                            role_type=card_data.get("role_type"),
                            profile=card_data.get("profile") or {},
                            style=card_data.get("visual_profile") or {},
                            appearance_prompt=card_data.get("appearance_prompt"),
                            negative_prompt=card_data.get("negative_prompt"),
                        )
                        # 标记角色卡也已沉淀
                        card_message.params = {
                            **(card_message.params or {}),
                            _SEDIMESTED_KEY: target_char.id.hex,
                        }
                        await message_repo.update_fields(card_message, {})
            else:
                card_name = (
                    (art_message.params or {}).get("card_name")
                    or art_message.content.replace("立绘：", "").strip()
                    or "未命名角色"
                )
                existing_chars, _ = await char_repo.list(
                    ctx.user_id, page=1, size=20, keyword=card_name
                )
                match = next((c for c in existing_chars if c.name == card_name), None)
                if match:
                    target_char = await char_repo.get_for_update(match.id)
                else:
                    target_char = await char_repo.create(
                        character_id=uuid7(),
                        user_id=ctx.user_id,
                        name=card_name,
                        role_type="other",
                        profile={},
                        style={},
                        appearance_prompt=art_message.prompt,
                    )

            if target_char is None:
                bad_except("未能关联或创建角色库角色")

            copied_files: "list[str]" = []
            try:
                image_file = await self._copy_into_character_dir(
                    art_message.image_file, ctx.user_id, target_char
                )
                copied_files.append(image_file)
                existing_arts = await art_repo.list_by_character(target_char.id)
                made_primary = not any(a.is_primary for a in existing_arts)

                art = await art_repo.create(
                    art_id=uuid7(),
                    character_id=target_char.id,
                    image_file=image_file,
                    name=target_char.name,
                    art_type="character_sheet",
                    source="ai",
                    prompt=art_message.prompt,
                    negative_prompt=card_data.get("negative_prompt"),
                    params={
                        "source_message_id": art_message.id.hex,
                        "generation_task_id": (art_message.params or {}).get(
                            "generation_task_id"
                        ),
                    },
                    is_primary=made_primary,
                )
                # 沉淀标记
                art_message.params = {
                    **(art_message.params or {}),
                    _SEDIMESTED_KEY: target_char.id.hex,
                }
                await message_repo.update_fields(art_message, {})

                target_char.art_count = len(
                    await art_repo.list_by_character(target_char.id)
                )
                if not target_char.avatar_file:
                    target_char.avatar_file = image_file

                casting_added = False
                if not await asset_repo.exists(project.id, "character", target_char.id):
                    sort_order = await asset_repo.next_sort_order(
                        project.id, "character"
                    )
                    await asset_repo.add(
                        uuid7(),
                        project.id,
                        "character",
                        target_char.id,
                        sort_order=sort_order,
                    )
                    casting_added = True

                await ProjectRepository(db).recount_assets(project)
                await db.commit()
            except BaseException:
                for rel in copied_files:
                    unlink_quietly(rel)
                raise

            return {
                "character": target_char.to_dict(),
                "art": art.to_dict(),
                "casting_added": casting_added,
            }

    async def _collect_art_messages(
        self, db, card_message_id: uuid.UUID
    ) -> list[StoryMessage]:
        """会话内归属本卡片、已完成且未沉淀的 art 消息（创建顺序）。"""
        stmt = (
            select(StoryMessage)
            .where(
                StoryMessage.kind == StoryMessageKind.ART.value,
                StoryMessage.status == ChatMessageStatus.DONE.value,
                StoryMessage.params["card_message_id"].astext == card_message_id.hex,
            )
            .order_by(StoryMessage.created_at.asc())
        )
        rows = list((await db.execute(stmt)).scalars().all())
        return [
            row
            for row in rows
            if row.image_file and not (row.params or {}).get(_SEDIMESTED_KEY)
        ]

    async def _copy_into_character_dir(
        self, source_relative: str, user_id: str, character
    ) -> str:
        """把会话立绘文件复制进角色目录（保留会话原件，命名与上传规则一致）。"""
        import asyncio

        src = resolve_upload_path(source_relative)
        if not src.is_file():
            bad_except(f"立绘文件缺失: {source_relative}")
        rel_dir = character_art_dir(user_id, character.name, character.id.hex)
        content = await asyncio.to_thread(src.read_bytes)
        # 扩展名随源文件（生成侧统一 OUTPUT_FORMAT，防双头定义漂移后缀与字节不符）
        ext = src.suffix.lstrip(".") or OUTPUT_FORMAT
        # 文件名前缀为角色名（对齐立绘存储约定 <角色名>_<序号>.<ext>，O_EXCL 原子）
        filename = await asyncio.to_thread(
            write_seq_file, resolve_upload_path(rel_dir), character.name, ext, content
        )
        return f"{rel_dir}/{filename}"

    async def _copy_into_keyframe_dir(
        self, source_relative: str, project, keyframe
    ) -> str:
        """把会话图片文件复制进关键帧目录（保留会话原件，实现资产物理隔离）。"""
        import asyncio

        src = resolve_upload_path(source_relative)
        if not src.is_file():
            bad_except(f"关键帧图片文件缺失: {source_relative}")
        kf_name = getattr(keyframe, "name", None) or ""
        kf_scene = getattr(keyframe, "scene_no", None)
        kf_shot = getattr(keyframe, "shot_no", None)
        kf_id = getattr(keyframe, "id", None)
        keyframe_fallback = (
            f"{kf_scene}-{kf_shot}"
            if kf_scene is not None and kf_shot is not None
            else (kf_id.hex if hasattr(kf_id, "hex") else str(kf_id or "unknown"))
        )
        rel_dir = keyframe_image_dir(
            project.title, project.id.hex, kf_name, keyframe_fallback
        )
        content = await asyncio.to_thread(src.read_bytes)
        ext = src.suffix.lstrip(".") or OUTPUT_FORMAT
        filename = f"{uuid7().hex}.{ext}"
        rel_path = f"{rel_dir}/{filename}"
        target = ENV.upload_dir / rel_path

        def _save() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        await asyncio.to_thread(_save)
        return rel_path

    # ---------- 关键帧沉淀 ----------

    async def _load_script_content(
        self, db, session_id: uuid.UUID, current_script
    ) -> str:
        """取当前剧本正文；无当前版本时回退会话内最新已完成的剧本消息。"""
        if current_script is not None and (current_script.content or "").strip():
            return current_script.content
        stmt = (
            select(StoryMessage.content)
            .where(
                StoryMessage.session_id == session_id,
                StoryMessage.kind == StoryMessageKind.SCRIPT.value,
                StoryMessage.status == ChatMessageStatus.DONE.value,
                StoryMessage.content != "",
            )
            .order_by(StoryMessage.sequence.desc())
            .limit(1)
        )
        return (await db.scalar(stmt)) or ""

    def _load_keyframe(self, message: StoryMessage) -> dict:
        """取关键帧数据（缺失/非关键帧消息拒绝）。"""
        kf = (message.params or {}).get(KEYFRAME_DATA_KEY)
        if message.kind != StoryMessageKind.KEYFRAME.value or not isinstance(kf, dict):
            bad_except("该消息不是关键帧卡片")
        return kf

    async def save_keyframe(
        self,
        ctx,
        message_id: uuid.UUID,
        target_keyframe_id: uuid.UUID | None = None,
        scene_no: int | None = None,
        shot_no: int | None = None,
        name: str | None = None,
    ) -> dict:
        """关键帧卡或关键帧出图消息'存入关键帧'：message -> 项目 story_keyframes 资产。"""
        if not ctx.user_id:
            bad_except("关键帧沉淀仅支持用户通道调用")
        async with get_session() as db:
            message, project = await self._assert_message_owned(db, message_id, ctx)
            keyframe_repo = KeyframeRepository(db)
            script_repo = ScriptRepository(db)
            current_script = await script_repo.get_current(project.id)
            script_id = current_script.id if current_script else None
            message_repo = MessageRepository(db)

            # ----------------------------------------------------
            # 路径 1：用户显式指定了存入的目标关键帧 target_keyframe_id
            # ----------------------------------------------------
            if target_keyframe_id is not None:
                target_keyframe = await keyframe_repo.get(target_keyframe_id)
                if target_keyframe is None or target_keyframe.project_id != project.id:
                    bad_except("指定的目标关键帧不存在")

                if (message.params or {}).get(_SEDIMENTED_KEYFRAME_KEY):
                    bad_except("该消息已存入关键帧库，请勿重复操作")

                old_file = target_keyframe.image_file
                new_image_file = None
                update_fields = {}
                if message.kind == StoryMessageKind.ART.value:
                    if (
                        message.status != ChatMessageStatus.DONE.value
                        or not message.image_file
                    ):
                        bad_except("关键帧图片尚未完成生成或文件缺失")
                    new_image_file = await self._copy_into_keyframe_dir(
                        message.image_file, project, target_keyframe
                    )
                    update_fields["image_file"] = new_image_file
                    update_fields["status"] = "done"
                    if not target_keyframe.prompt and message.prompt:
                        update_fields["prompt"] = message.prompt
                elif message.kind == StoryMessageKind.KEYFRAME.value:
                    kf = self._load_keyframe(message)
                    for key in ("name", "prompt"):
                        if kf.get(key):
                            update_fields[key] = kf[key]

                if update_fields:
                    await keyframe_repo.update_fields(target_keyframe, update_fields)

                message.params = {
                    **(message.params or {}),
                    _SEDIMENTED_KEYFRAME_KEY: target_keyframe.id.hex,
                    "is_sedimented": True,
                }
                await message_repo.update_fields(message, {})

                # 若是 art 消息且关联了 keyframe 消息，也给 keyframe 消息打标记
                card_msg_id = (message.params or {}).get("card_message_id")
                if card_msg_id:
                    try:
                        kf_card_msg = await message_repo.get(
                            uuid.UUID(str(card_msg_id))
                        )
                        if (
                            kf_card_msg
                            and kf_card_msg.kind == StoryMessageKind.KEYFRAME.value
                        ):
                            kf_card_msg.params = {
                                **(kf_card_msg.params or {}),
                                _SEDIMENTED_KEYFRAME_KEY: target_keyframe.id.hex,
                                "is_sedimented": True,
                            }
                            await message_repo.update_fields(kf_card_msg, {})
                    except Exception:
                        pass

                project_repo = ProjectRepository(db)
                await project_repo.recount_assets(project)
                await db.commit()

                if new_image_file and old_file and old_file != new_image_file:
                    await _remove_files_quietly([old_file])

                return target_keyframe.to_dict()

            # ----------------------------------------------------
            # 路径 2：未指定 target_keyframe_id（自动匹配或新建）
            # ----------------------------------------------------
            # 分支 2.1：入参为关键帧出图消息（kind='art'）
            if message.kind == StoryMessageKind.ART.value:
                if (
                    message.status != ChatMessageStatus.DONE.value
                    or not message.image_file
                ):
                    bad_except("关键帧图片尚未完成生成或文件缺失")
                if (message.params or {}).get(_SEDIMENTED_KEYFRAME_KEY):
                    bad_except("该关键帧图片已存入关键帧库，请勿重复操作")

                art_name = (
                    name
                    or (message.params or {}).get("card_name")
                    or message.content
                    or ""
                )
                card_msg_id = (message.params or {}).get("card_message_id")
                kf_msg = None
                if card_msg_id:
                    try:
                        candidate = await message_repo.get(uuid.UUID(str(card_msg_id)))
                        if (
                            candidate
                            and candidate.kind == StoryMessageKind.KEYFRAME.value
                        ):
                            kf_msg = candidate
                    except Exception:
                        pass

                # 若未传编号，尝试从名称中解析场景与镜头号
                req_scene_no = scene_no
                req_shot_no = shot_no
                if req_scene_no is None or req_shot_no is None:
                    match = re.search(r"(\d+)[-_](\d+)", art_name)
                    if match:
                        req_scene_no = req_scene_no or int(match.group(1))
                        req_shot_no = req_shot_no or int(match.group(2))

                # 若未通过 card_message_id 关联，则在当前会话中按编号寻找匹配的关键帧卡片
                if (
                    kf_msg is None
                    and req_scene_no is not None
                    and req_shot_no is not None
                ):
                    stmt = select(StoryMessage).where(
                        StoryMessage.session_id == message.session_id,
                        StoryMessage.kind == StoryMessageKind.KEYFRAME.value,
                    )
                    all_kf_msgs = list((await db.execute(stmt)).scalars().all())
                    for item in all_kf_msgs:
                        item_kf = (item.params or {}).get(KEYFRAME_DATA_KEY) or {}
                        if (
                            item_kf.get("scene_no") == req_scene_no
                            and item_kf.get("shot_no") == req_shot_no
                        ):
                            kf_msg = item
                            break

                target_keyframe = None
                old_file = None
                new_image_file = None
                if kf_msg is not None:
                    kf = self._load_keyframe(kf_msg)
                    final_scene = req_scene_no or kf.get("scene_no") or 1
                    final_shot = req_shot_no or kf.get("shot_no") or 1
                    existing = await keyframe_repo.get_by_scene_shot(
                        project.id, final_scene, final_shot
                    )

                    kf_fields = {
                        "name": art_name or kf.get("name"),
                        "prompt": kf.get("prompt")
                        or message.prompt
                        or f"分镜镜头 {final_scene}-{final_shot}",
                        "script_id": script_id,
                        "status": "done",
                    }
                    if existing is not None:
                        old_file = existing.image_file
                        new_image_file = await self._copy_into_keyframe_dir(
                            message.image_file, project, existing
                        )
                        kf_fields["image_file"] = new_image_file
                        await keyframe_repo.update_fields(existing, kf_fields)
                        target_keyframe = existing
                    else:
                        dummy_kf_id = uuid7()

                        class _TmpKF:
                            id = dummy_kf_id
                            scene_no = final_scene
                            shot_no = final_shot
                            name = kf_fields["name"]

                        new_image_file = await self._copy_into_keyframe_dir(
                            message.image_file, project, _TmpKF
                        )
                        kf_fields["image_file"] = new_image_file
                        target_keyframe = await keyframe_repo.create(
                            keyframe_id=dummy_kf_id,
                            project_id=project.id,
                            chapter_no=kf.get("chapter_no"),
                            scene_no=final_scene,
                            shot_no=final_shot,
                            generation_task_id=self._gen_task_id(kf_msg),
                            **kf_fields,
                        )
                    # 将关键帧卡片消息打上已沉淀标记
                    kf_msg.params = {
                        **(kf_msg.params or {}),
                        _SEDIMENTED_KEYFRAME_KEY: target_keyframe.id.hex,
                        "is_sedimented": True,
                    }
                    await message_repo.update_fields(kf_msg, {})
                else:
                    final_scene = req_scene_no or 1
                    final_shot = req_shot_no
                    existing = None
                    if final_shot is not None:
                        existing = await keyframe_repo.get_by_scene_shot(
                            project.id, final_scene, final_shot
                        )

                    if existing is not None:
                        old_file = existing.image_file
                        new_image_file = await self._copy_into_keyframe_dir(
                            message.image_file, project, existing
                        )
                        await keyframe_repo.update_fields(
                            existing,
                            {
                                "image_file": new_image_file,
                                "status": "done",
                                "prompt": message.prompt or existing.prompt,
                            },
                        )
                        target_keyframe = existing
                    else:
                        # 若未指定/解析出 shot_no，自动计算当前场景下最大的 shot_no + 1，防唯一约束冲突
                        if final_shot is None:
                            max_stmt = (
                                select(StoryKeyframe.shot_no)
                                .where(
                                    StoryKeyframe.project_id == project.id,
                                    StoryKeyframe.scene_no == final_scene,
                                )
                                .order_by(StoryKeyframe.shot_no.desc())
                                .limit(1)
                            )
                            max_val = (await db.execute(max_stmt)).scalar_one_or_none()
                            final_shot = (max_val or 0) + 1

                        dummy_kf_id = uuid7()
                        kf_name = art_name or f"镜头 {final_scene}-{final_shot}"

                        class _TmpKF:
                            id = dummy_kf_id
                            scene_no = final_scene
                            shot_no = final_shot
                            name = kf_name

                        new_image_file = await self._copy_into_keyframe_dir(
                            message.image_file, project, _TmpKF
                        )
                        target_keyframe = await keyframe_repo.create(
                            keyframe_id=dummy_kf_id,
                            project_id=project.id,
                            scene_no=final_scene,
                            shot_no=final_shot,
                            name=kf_name,
                            prompt=message.prompt or "分镜画面",
                            image_file=new_image_file,
                            status="done",
                            script_id=script_id,
                            generation_task_id=self._gen_task_id(message),
                        )

                # 将当前 art 消息打上已沉淀标记
                message.params = {
                    **(message.params or {}),
                    _SEDIMENTED_KEYFRAME_KEY: target_keyframe.id.hex,
                    "is_sedimented": True,
                }
                await message_repo.update_fields(message, {})
                project_repo = ProjectRepository(db)
                await project_repo.recount_assets(project)
                await db.commit()

                if new_image_file and old_file and old_file != new_image_file:
                    await _remove_files_quietly([old_file])

                return target_keyframe.to_dict()

            # 分支 2.2：入参为关键帧卡片消息（kind='keyframe'）
            kf = self._load_keyframe(message)
            final_scene = scene_no or kf.get("scene_no") or 1
            final_shot = shot_no or kf.get("shot_no") or 1
            existing = await keyframe_repo.get_by_scene_shot(
                project.id, final_scene, final_shot
            )

            kf_fields = {
                "name": name or kf.get("name"),
                "prompt": kf.get("prompt") or f"分镜镜头 {final_scene}-{final_shot}",
                "script_id": script_id,
            }

            # 若该关键帧在会话中已有出图完成的 art 消息，且关键帧尚无图片，自动关联图片
            matched_art_msg = None
            old_file = None
            new_image_file = None
            if not (existing and existing.image_file):
                art_stmt = (
                    select(StoryMessage)
                    .where(
                        StoryMessage.session_id == message.session_id,
                        StoryMessage.kind == StoryMessageKind.ART.value,
                        StoryMessage.status == ChatMessageStatus.DONE.value,
                        StoryMessage.image_file.isnot(None),
                    )
                    .order_by(StoryMessage.created_at.desc())
                )
                art_rows = list((await db.execute(art_stmt)).scalars().all())
                for art_msg in art_rows:
                    art_name = (
                        (art_msg.params or {}).get("card_name") or art_msg.content or ""
                    )
                    art_card_id = (art_msg.params or {}).get("card_message_id")
                    kf_label = f"{final_scene}-{final_shot}"
                    if (
                        (art_card_id and str(art_card_id) == message.id.hex)
                        or kf_label in art_name
                        or (kf.get("name") and kf.get("name") in art_name)
                        or (kf.get("prompt") and kf.get("prompt") == art_msg.prompt)
                    ):
                        matched_art_msg = art_msg
                        break

            if existing is not None:
                if matched_art_msg and matched_art_msg.image_file:
                    old_file = existing.image_file
                    new_image_file = await self._copy_into_keyframe_dir(
                        matched_art_msg.image_file, project, existing
                    )
                    kf_fields["image_file"] = new_image_file
                    kf_fields["status"] = "done"
                await keyframe_repo.update_fields(existing, kf_fields)
                target_keyframe = existing
            else:
                dummy_kf_id = uuid7()
                if matched_art_msg and matched_art_msg.image_file:

                    class _TmpKF:
                        id = dummy_kf_id
                        scene_no = final_scene
                        shot_no = final_shot
                        name = kf_fields["name"]

                    new_image_file = await self._copy_into_keyframe_dir(
                        matched_art_msg.image_file, project, _TmpKF
                    )
                    kf_fields["image_file"] = new_image_file
                    kf_fields["status"] = "done"

                target_keyframe = await keyframe_repo.create(
                    keyframe_id=dummy_kf_id,
                    project_id=project.id,
                    chapter_no=kf.get("chapter_no"),
                    scene_no=final_scene,
                    shot_no=final_shot,
                    generation_task_id=self._gen_task_id(message),
                    status=kf_fields.get("status", "draft"),
                    **kf_fields,
                )

            # 打上已沉淀标记
            message.params = {
                **(message.params or {}),
                _SEDIMENTED_KEYFRAME_KEY: target_keyframe.id.hex,
                "is_sedimented": True,
            }
            await message_repo.update_fields(message, {})
            # 若有关联的 art 消息，同步打上沉淀标记，保持一致
            if matched_art_msg is not None:
                matched_art_msg.params = {
                    **(matched_art_msg.params or {}),
                    _SEDIMENTED_KEYFRAME_KEY: target_keyframe.id.hex,
                    "is_sedimented": True,
                }
                await message_repo.update_fields(matched_art_msg, {})

            project_repo = ProjectRepository(db)
            await project_repo.recount_assets(project)
            await db.commit()

            if new_image_file and old_file and old_file != new_image_file:
                await _remove_files_quietly([old_file])

            return target_keyframe.to_dict()

    async def save_all_keyframes(self, ctx, session_id: uuid.UUID) -> dict:
        """当前会话中全部未沉淀的关键帧一键'存入关键帧'。"""
        if not ctx.user_id:
            bad_except("关键帧沉淀仅支持用户通道调用")
        async with get_session() as db:
            from service.story.session import StorySessionService

            story_session, project = await StorySessionService()._assert_session_owned(
                db, session_id, ctx
            )
            message_repo = MessageRepository(db)
            keyframe_repo = KeyframeRepository(db)
            await keyframe_repo.lock_project_generation(project.id)
            script_repo = ScriptRepository(db)
            current_script = await script_repo.get_current(project.id)
            script_id = current_script.id if current_script else None
            cast_bindings = await load_cast_bindings(db, project.id)
            script_lines = (
                script_keyframe_lines(
                    await self._load_script_content(db, session_id, current_script)
                )
                if cast_bindings
                else {}
            )

            stmt = (
                select(StoryMessage)
                .where(
                    StoryMessage.session_id == session_id,
                    StoryMessage.kind == StoryMessageKind.KEYFRAME.value,
                )
                .order_by(StoryMessage.sequence.asc())
            )
            result = await db.execute(stmt)
            messages = list(result.scalars().all())
            saved_count = 0
            saved_keyframes = []
            files_to_clean = []

            for message in messages:
                kf = (message.params or {}).get(KEYFRAME_DATA_KEY)
                if not isinstance(kf, dict):
                    continue
                scene_no = kf.get("scene_no")
                shot_no = kf.get("shot_no")
                existing = None
                if scene_no is not None and shot_no is not None:
                    existing = await keyframe_repo.get_by_scene_shot(
                        project.id, scene_no, shot_no
                    )
                    if existing is not None:
                        existing = await keyframe_repo.get_for_update(existing.id)

                kf_fields = {
                    "name": kf.get("name"),
                    "prompt": kf.get("prompt") or f"分镜镜头 {scene_no}-{shot_no}",
                    "script_id": script_id,
                }

                # 若已有对应已完成生图的 art 消息，且关键帧尚无图片，自动关联图片
                matched_art_msg = None
                old_file = None
                new_image_file = None
                if not (existing and existing.image_file):
                    art_stmt = (
                        select(StoryMessage)
                        .where(
                            StoryMessage.session_id == session_id,
                            StoryMessage.kind == StoryMessageKind.ART.value,
                            StoryMessage.status == ChatMessageStatus.DONE.value,
                            StoryMessage.image_file.isnot(None),
                        )
                        .order_by(StoryMessage.created_at.desc())
                    )
                    art_rows = list((await db.execute(art_stmt)).scalars().all())
                    for art_msg in art_rows:
                        art_name = (
                            (art_msg.params or {}).get("card_name")
                            or art_msg.content
                            or ""
                        )
                        art_card_id = (art_msg.params or {}).get("card_message_id")
                        kf_label = f"{scene_no}-{shot_no}"
                        if (
                            (art_card_id and str(art_card_id) == message.id.hex)
                            or kf_label in art_name
                            or (kf.get("name") and kf.get("name") in art_name)
                            or (kf.get("prompt") and kf.get("prompt") == art_msg.prompt)
                        ):
                            matched_art_msg = art_msg
                            break

                if existing is not None:
                    if matched_art_msg and matched_art_msg.image_file:
                        old_file = existing.image_file
                        new_image_file = await self._copy_into_keyframe_dir(
                            matched_art_msg.image_file, project, existing
                        )
                        kf_fields["image_file"] = new_image_file
                        kf_fields["status"] = "done"
                    await keyframe_repo.update_fields(existing, kf_fields)
                    target_keyframe = existing
                else:
                    dummy_kf_id = uuid7()
                    if matched_art_msg and matched_art_msg.image_file:
                        draft = StoryKeyframe(
                            id=dummy_kf_id,
                            scene_no=scene_no,
                            shot_no=shot_no,
                            name=kf_fields["name"],
                        )
                        new_image_file = await self._copy_into_keyframe_dir(
                            matched_art_msg.image_file, project, draft
                        )
                        kf_fields["image_file"] = new_image_file
                        kf_fields["status"] = "done"

                    target_keyframe = await keyframe_repo.create(
                        keyframe_id=dummy_kf_id,
                        project_id=project.id,
                        chapter_no=kf.get("chapter_no"),
                        scene_no=scene_no,
                        shot_no=shot_no,
                        generation_task_id=self._gen_task_id(message),
                        **kf_fields,
                    )

                if new_image_file and old_file and old_file != new_image_file:
                    files_to_clean.append(old_file)

                await auto_bind_keyframe_characters(
                    db,
                    target_keyframe.id,
                    [
                        kf.get("name"),
                        kf.get("prompt"),
                        matched_art_msg.prompt if matched_art_msg else None,
                    ],
                    scene_no,
                    shot_no,
                    cast_bindings,
                    script_lines,
                )

                message.params = {
                    **(message.params or {}),
                    _SEDIMENTED_KEYFRAME_KEY: target_keyframe.id.hex,
                    "is_sedimented": True,
                }
                await message_repo.update_fields(message, {})
                if matched_art_msg is not None:
                    matched_art_msg.params = {
                        **(matched_art_msg.params or {}),
                        _SEDIMENTED_KEYFRAME_KEY: target_keyframe.id.hex,
                        "is_sedimented": True,
                    }
                    await message_repo.update_fields(matched_art_msg, {})

                saved_count += 1
                saved_keyframes.append(target_keyframe.to_dict())

            if saved_count > 0:
                await ProjectRepository(db).recount_assets(project)
                await db.commit()

            if files_to_clean:
                await _remove_files_quietly(files_to_clean)

            return {"saved_count": saved_count, "items": saved_keyframes}

    async def extract_characters(
        self, ctx, session_id: uuid.UUID, message_id: uuid.UUID | None = None
    ) -> dict:
        """从会话剧本中提取角色卡，并生成对应的角色卡消息。"""
        if not ctx.user_id:
            bad_except("角色提取仅支持用户通道调用")
        from datetime import datetime, timezone

        from agent.constants.enums.chat import ChatRole
        from database.story.session import SessionRepository
        from service.story.contract import (
            extract_characters_from_script,
            is_pure_scenery,
        )
        from service.story.session import StorySessionService

        async with get_session() as db:
            story_session, project = await StorySessionService()._assert_session_owned(
                db, session_id, ctx
            )
            message_repo = MessageRepository(db)
            script_text = ""
            params_snapshot = {}

            if message_id:
                msg = await message_repo.get(message_id)
                if msg and msg.session_id == session_id:
                    script_text = msg.content or ""
                    params_snapshot = msg.params or {}
            if not script_text:
                recent_msgs = await message_repo.list_recent(session_id, 20)
                for m in recent_msgs:
                    if m.kind == StoryMessageKind.SCRIPT.value and m.content:
                        script_text = m.content
                        params_snapshot = m.params or {}
                        break
            if not script_text:
                current_script = await ScriptRepository(db).get_current(project.id)
                if current_script and current_script.content:
                    script_text = current_script.content

            if not script_text:
                bad_except("会话中暂无可用剧本，请先生成剧本")

            scenery_params = (
                params_snapshot
                if {"style_key", "mode"} & params_snapshot.keys()
                else {
                    **(project.production_params or {}),
                    "style_key": project.style_key,
                }
            )
            cards = extract_characters_from_script(
                script_text, pure_scenery=is_pure_scenery(scenery_params)
            )
            if not cards:
                bad_except(
                    "未能从剧本中识别出角色，请确认剧本中包含人物小传或主要角色说明"
                )

            stmt = select(StoryMessage).where(
                StoryMessage.session_id == session_id,
                StoryMessage.kind == StoryMessageKind.CHARACTER.value,
            )
            res = await db.execute(stmt)
            existing_msgs = list(res.scalars().all())
            existing_names = set()
            for em in existing_msgs:
                card_data = (em.params or {}).get(CARD_DATA_KEY)
                if isinstance(card_data, dict) and card_data.get("name"):
                    existing_names.add(card_data["name"])

            new_cards = []
            for card in cards:
                name = card.get("name")
                if not name or name in existing_names:
                    continue
                existing_names.add(name)
                seq = await message_repo.next_sequence(session_id)
                await message_repo.create(
                    message_id=uuid7(),
                    session_id=session_id,
                    role=ChatRole.ASSISTANT.value,
                    sequence=seq,
                    kind=StoryMessageKind.CHARACTER.value,
                    content=f"角色卡：{name}",
                    prompt=card.get("art_prompt"),
                    params={CARD_DATA_KEY: card, **params_snapshot},
                )
                new_cards.append(card)

            if new_cards:
                await SessionRepository(db).touch(
                    story_session,
                    message_delta=len(new_cards),
                    message_at=datetime.now(timezone.utc),
                )
                await db.commit()

            return {
                "characters": cards,
                "created_count": len(new_cards),
                "total_count": len(existing_names),
            }

    async def save_all_characters(self, ctx, session_id: uuid.UUID) -> dict:
        """当前会话中全部未沉淀的角色卡一键存入角色库并登记项目出演。"""
        if not ctx.user_id:
            bad_except("角色沉淀仅支持用户通道调用")
        from service.story.session import StorySessionService
        from utils.logger import logger

        async with get_session() as db:
            story_session, project = await StorySessionService()._assert_session_owned(
                db, session_id, ctx
            )
            stmt = (
                select(StoryMessage)
                .where(
                    StoryMessage.session_id == session_id,
                    StoryMessage.kind == StoryMessageKind.CHARACTER.value,
                )
                .order_by(StoryMessage.sequence.asc())
            )
            res = await db.execute(stmt)
            messages = list(res.scalars().all())

        saved_count = 0
        saved_items = []
        for msg in messages:
            if (msg.params or {}).get(_SEDIMESTED_KEY):
                continue
            card = (msg.params or {}).get(CARD_DATA_KEY)
            if not isinstance(card, dict) or not card.get("name"):
                continue
            name = card["name"].strip()
            async with get_session() as db:
                existing = await CharacterRepository(db).get_by_name(ctx.user_id, name)
                mode = "merge" if existing else "new"
                char_id = existing.id if existing else None
            try:
                res = await self.save_character(
                    ctx,
                    message_id=msg.id,
                    mode=mode,
                    character_id=char_id,
                )
                saved_count += 1
                saved_items.append(res)
            except Exception as e:
                logger.warning(f"[STORY] 批量存入角色失败 {name}: {e}")

        return {"saved_count": saved_count, "items": saved_items}
