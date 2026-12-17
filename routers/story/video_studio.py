"""
剧本模块独立视频生成路由：对话式直接生成视频片段。

用户不依赖项目，选择首尾帧或参考图模式并输入提示词，一次提交生成一个
视频片段；支持历史记录分页、单条中止、下载与删除。图片经由已有通用
上传接口 `/story/upload-image` 落盘到当前用户上传目录。
"""

import uuid
from typing import Literal, Optional

from fastapi import APIRouter, Body, Depends, Path, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from service.story.video_studio import VideoStudioService
from utils.response import R
from utils.user_context import UserContext, get_user_context

router = APIRouter(prefix="/story", tags=["OpenAPI - 视频生成"])

_studio_service = VideoStudioService()

_VIDEO_MEDIA_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
}


class VideoGenerationCreateRequest(BaseModel):
    """独立视频生成请求体：文生视频 / 首尾帧 / 参考图三选一。"""

    mode: Literal["text", "first_last", "reference"]
    prompt: str = Field(..., min_length=1)
    first_frame_file: Optional[str] = None
    last_frame_file: Optional[str] = None
    reference_files: list[str] = Field(default_factory=list)
    resolution: Optional[str] = None
    ratio: Optional[str] = None
    duration: Optional[int] = Field(
        default=None,
        ge=0,
        le=45,
        description="片段时长（秒，滑块范围 0-45，默认 30）",
    )


@router.get("/video-generations")
async def list_video_generations(
    limit: int = Query(default=30, ge=1, le=100, description="每页数量"),
    cursor: Optional[str] = Query(
        default=None, description="上一页最早记录的游标（(created_at, id) 边界）"
    ),
    ctx: UserContext = Depends(get_user_context),
):
    """按游标分页列出当前用户的视频生成记录（最新在前）。"""
    return R.success(
        data=await _studio_service.list_generations(ctx, limit=limit, cursor=cursor)
    )


@router.get("/video-generations/status")
async def video_generation_statuses(
    ids: Optional[list[uuid.UUID]] = Query(
        default=None, description="按在途任务 id 批量查询状态（可重复传参）"
    ),
    ctx: UserContext = Depends(get_user_context),
):
    """批量查询当前用户指定生成记录的最新状态（在途轮询用）。"""
    return R.success(data=await _studio_service.statuses(ctx, ids))


@router.post("/video-generations")
async def create_video_generation(
    payload: VideoGenerationCreateRequest = Body(...),
    ctx: UserContext = Depends(get_user_context),
):
    """创建一条视频生成任务（首尾帧或参考图 + 提示词）。"""
    return R.success(
        data=await _studio_service.create(
            ctx,
            mode=payload.mode,
            prompt=payload.prompt,
            first_frame_file=payload.first_frame_file,
            last_frame_file=payload.last_frame_file,
            reference_files=payload.reference_files,
            resolution=payload.resolution,
            ratio=payload.ratio,
            duration=payload.duration,
        )
    )


@router.post("/video-generations/{generation_id}/stop")
async def stop_video_generation(
    generation_id: uuid.UUID = Path(...),
    ctx: UserContext = Depends(get_user_context),
):
    """中止在途视频生成任务，状态置为 cancelled。"""
    cancelled = await _studio_service.stop(ctx, generation_id)
    return R.success(data={"cancelled": cancelled})


@router.get("/video-generations/{generation_id}/download")
async def download_video_generation(
    generation_id: uuid.UUID = Path(...),
    ctx: UserContext = Depends(get_user_context),
):
    """下载已完成的生成视频（附件流式下发）。"""
    path, filename = await _studio_service.download(ctx, generation_id)
    media_type = _VIDEO_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        path,
        media_type=media_type,
        filename=filename,
        headers={"Access-Control-Expose-Headers": "Content-Disposition"},
    )


@router.delete("/video-generations/{generation_id}")
async def delete_video_generation(
    generation_id: uuid.UUID = Path(...),
    ctx: UserContext = Depends(get_user_context),
):
    """删除一条生成记录并清理生成文件。"""
    await _studio_service.delete(ctx, generation_id)
    return R.success()
