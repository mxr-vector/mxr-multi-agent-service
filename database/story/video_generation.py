"""
剧本模块独立视频生成域持久层（DAO）。

写操作只 flush 不 commit，事务原子性由 service 层统一保证
（对齐 database/story/video.py 的 Repository 约定）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database.story.video import RUNNING_STATUSES
from entity.story.video_generation import StoryVideoGeneration


class VideoGenerationRepository:
    """独立视频生成记录持久层：用户维度游标分页、状态流转与启动清扫。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(
        self,
        generation_id: uuid.UUID,
        user_id: str,
        mode: str,
        prompt: str,
        first_frame_file: str | None = None,
        last_frame_file: str | None = None,
        reference_files: list[str] | None = None,
        resolution: str | None = None,
        ratio: str | None = None,
        duration: int | None = None,
        status: str = "queued",
        model: str | None = None,
        generation_params: dict | None = None,
    ) -> StoryVideoGeneration:
        """插入一条视频生成记录；id 由应用端生成。"""
        row = StoryVideoGeneration(
            id=generation_id,
            user_id=user_id,
            mode=mode,
            prompt=prompt,
            first_frame_file=first_frame_file,
            last_frame_file=last_frame_file,
            reference_files=reference_files,
            resolution=resolution,
            ratio=ratio,
            duration=duration,
            status=status,
            model=model,
            generation_params=generation_params,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def get(self, generation_id: uuid.UUID) -> StoryVideoGeneration | None:
        """按 id 获取生成记录。"""
        return await self.session.get(StoryVideoGeneration, generation_id)

    async def list_by_user(
        self,
        user_id: str,
        limit: int = 30,
        cursor_created_at: datetime | None = None,
        cursor_id: uuid.UUID | None = None,
    ) -> tuple[list[StoryVideoGeneration], bool]:
        """按用户游标分页列出生成记录（created_at/id 倒序），返回 (行, 是否还有更早)。

        游标取上一页最早一条的 (created_at, id)，新记录插入或删除不会造成
        偏移分页的重复/漏项。多取一条用于判断是否还有下一页。
        """
        stmt = select(StoryVideoGeneration).where(
            StoryVideoGeneration.user_id == user_id
        )
        if cursor_created_at is not None and cursor_id is not None:
            stmt = stmt.where(
                or_(
                    StoryVideoGeneration.created_at < cursor_created_at,
                    and_(
                        StoryVideoGeneration.created_at == cursor_created_at,
                        StoryVideoGeneration.id < cursor_id,
                    ),
                )
            )
        stmt = stmt.order_by(
            StoryVideoGeneration.created_at.desc(),
            StoryVideoGeneration.id.desc(),
        ).limit(limit + 1)
        rows = list((await self.session.scalars(stmt)).all())
        has_more = len(rows) > limit
        if has_more:
            rows = rows[:limit]
        return rows, has_more

    async def list_by_ids(
        self, user_id: str, ids: list[uuid.UUID]
    ) -> list[StoryVideoGeneration]:
        """按 id 批量查询当前用户的记录（在途状态批量刷新用）。"""
        if not ids:
            return []
        stmt = select(StoryVideoGeneration).where(
            StoryVideoGeneration.user_id == user_id,
            StoryVideoGeneration.id.in_(ids),
        )
        return list((await self.session.scalars(stmt)).all())

    async def update_fields(
        self, row: StoryVideoGeneration, fields: dict
    ) -> StoryVideoGeneration:
        """按传入字段局部更新并刷新 updated_at。"""
        for key, value in fields.items():
            setattr(row, key, value)
        row.updated_at = datetime.now(timezone.utc)
        await self.session.flush()
        return row

    async def reset_stale_generating(self) -> int:
        """全库残留在途记录统一置为 failed（启动清扫崩溃恢复路径）。"""
        stmt = (
            update(StoryVideoGeneration)
            .where(StoryVideoGeneration.status.in_(RUNNING_STATUSES))
            .values(
                status="failed",
                error_message="服务重启，生成任务已中断",
                updated_at=datetime.now(timezone.utc),
            )
        )
        result = await self.session.execute(stmt)
        return result.rowcount or 0

    async def delete(self, row: StoryVideoGeneration) -> None:
        """物理删除生成记录。"""
        await self.session.delete(row)
        await self.session.flush()
