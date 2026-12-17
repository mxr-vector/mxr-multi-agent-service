"""
剧本模块独立视频生成域 ORM 模型（映射 story.story_video_generations）。

与项目章节视频互不依赖：用户直接以首尾帧或参考图 + 提示词发起一次
视频生成，按用户归属保存对话式历史记录；生成中 video_file 为空，
完成后落盘回填。
"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from entity.base import Base
from utils.date_format import format_datetime
from utils.id import format_id


class StoryVideoGeneration(Base):
    """独立视频生成记录（映射 story.story_video_generations）。"""

    __tablename__ = "story_video_generations"
    __table_args__ = {"schema": "story"}

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("uuidv7()"),
    )

    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 生成模式：first_last（首尾帧）/ reference（参考图）
    mode: Mapped[str] = mapped_column(String(20), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    first_frame_file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_frame_file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    reference_files: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    resolution: Mapped[str | None] = mapped_column(String(20), nullable=True)
    ratio: Mapped[str | None] = mapped_column(String(20), nullable=True)
    duration: Mapped[int | None] = mapped_column(Integer, nullable=True)

    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'queued'")
    )
    video_file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cover_file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)

    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    generation_params: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    external_task_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        nullable=False, server_default=func.now()
    )

    def to_dict(self) -> dict:
        """转为可 JSON 序列化的普通字典，供统一响应回写。"""
        return {
            "id": format_id(self.id),
            "user_id": self.user_id,
            "mode": self.mode,
            "prompt": self.prompt,
            "first_frame_file": self.first_frame_file,
            "last_frame_file": self.last_frame_file,
            "reference_files": self.reference_files,
            "resolution": self.resolution,
            "ratio": self.ratio,
            "duration": self.duration,
            "status": self.status,
            "video_file": self.video_file,
            "cover_file": self.cover_file,
            "duration_ms": self.duration_ms,
            "file_size": self.file_size,
            "width": self.width,
            "height": self.height,
            "model": self.model,
            "generation_params": self.generation_params,
            "external_task_id": self.external_task_id,
            "error_message": self.error_message,
            "created_at": format_datetime(self.created_at),
            "updated_at": format_datetime(self.updated_at),
        }


Index(
    "idx_story_video_generations_user",
    StoryVideoGeneration.user_id,
    StoryVideoGeneration.created_at,
)
Index(
    "idx_story_video_generations_status",
    StoryVideoGeneration.user_id,
    StoryVideoGeneration.status,
)
