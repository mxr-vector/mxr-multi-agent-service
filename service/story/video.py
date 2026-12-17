"""
剧本模块视频成品业务层：上传登记、首帧封面与维护。

- 上传流程为「校验前置 → 流式落盘 → 转码探测 → 入库」：属主/溯源校验
  通过前不写盘；分块流式写入并强制大小上限（不做整文件内存缓冲）；
  ffprobe/ffmpeg 在数据库会话之外执行，避免长事务钉住连接池；
  入库失败回滚清理已写文件，不留孤儿；
- 抽帧失败或 ffmpeg 缺失时不阻断登记，封面留空（降级路径，允许手动上传）；
- 时长/宽高等元数据经 ffprobe 尽力解析，失败不阻断；
- 溯源字段（关键帧/剧本/导出包）须与视频同属一个项目；
- 删除不级联溯源对象，视频文件不追删（对齐 draw 的文件处理约定）。
"""

import asyncio
import json
import shutil
import subprocess
import uuid
from pathlib import Path

from fastapi import UploadFile
from uuid_utils.compat import uuid7

from database.postgre_client import get_session
from database.story.project import (
    ExportPackageRepository,
    KeyframeRepository,
    ProjectRepository,
    ScriptRepository,
)
from database.story.video import VideoRepository
from exception.bad_except import bad_except
from service.story.project import ProjectService
from service.story.storage import (
    assert_asset_relative,
    resolve_upload_path,
    sanitize_dir_name,
    unlink_quietly,
)
from utils.env import ENV
from utils.logger import logger

# 视频上传扩展名白名单
VIDEO_EXTENSIONS = {"mp4", "mov", "webm", "mkv"}

# 上传子目录
VIDEO_SUBDIR = "story/video"
COVER_SUBDIR = "story/video-cover"
# 手动上传封面子目录（抽帧降级路径或自定义封面）
COVER_UPLOAD_SUBDIR = "story/video-cover-upload"
# 集间衔接收尾帧子目录（上一集成片尾帧 + 下一集成片首帧）
FRAME_SUBDIR = "story/video-frame"
# 关联集衔接片段的首尾帧子目录（按片段 id 独立存放，删除片段时精确清理）
LINK_FRAME_SUBDIR = "story/video-link"
# 集间衔接片段在 generation_params.kind 上的标记（与章节片段区分）
LINK_KIND = "transition"

# 视频大小上限（MB）：与图片上传上限分离，经 ENV property require() fail-loudly
VIDEO_MAX_SIZE_MB = ENV.video_upload_max_size_mb

# ffmpeg 探测（模块加载即启动探测，缺失则全局降级为手动封面）
_FFMPEG = shutil.which("ffmpeg")
_FFPROBE = shutil.which("ffprobe")
if _FFMPEG is None:
    logger.warning("[STORY] 未检测到 ffmpeg，视频封面将降级为手动上传")

# 视频可更新字段白名单（溯源字段登记后不可改，防脏引用）
_VIDEO_UPDATABLE = {
    "title",
    "episode_no",
    "target_platform",
    "external_task_id",
    "remark",
}


def ffprobe_available() -> bool:
    """运行环境是否具备 ffprobe（缺失时调用方需降级为纯容器魔数校验）。"""
    return _FFPROBE is not None


def probe_video_meta(path: Path) -> dict:
    """ffprobe 尽力解析 duration_ms/width/height，失败返回空字典（不抛异常）。"""
    if _FFPROBE is None:
        return {}
    try:
        result = subprocess.run(
            [
                _FFPROBE,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return {}
        info = json.loads(result.stdout or "{}")
        meta: dict = {}
        duration = (info.get("format") or {}).get("duration")
        if duration:
            meta["duration_ms"] = int(float(duration) * 1000)
        for stream in info.get("streams") or []:
            if stream.get("codec_type") == "video":
                if stream.get("width"):
                    meta["width"] = int(stream["width"])
                if stream.get("height"):
                    meta["height"] = int(stream["height"])
                break
        return meta
    except Exception as exc:  # 元数据缺失不阻断登记
        logger.warning(f"[STORY] 视频元数据解析失败: {exc}")
        return {}


def extract_first_frame(video_path: Path, cover_path: Path) -> bool:
    """抽取视频第一帧为封面（同步执行，60 秒超时），返回是否成功。"""
    if _FFMPEG is None:
        return False
    try:
        result = subprocess.run(
            [
                _FFMPEG,
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(cover_path),
            ],
            capture_output=True,
            timeout=60,
        )
        return (
            result.returncode == 0
            and cover_path.is_file()
            and cover_path.stat().st_size > 0
        )
    except Exception as exc:  # 抽帧失败降级为无封面
        logger.warning(f"[STORY] 视频首帧抽取失败: {exc}")
        return False


def extract_last_frame(video_path: Path, frame_path: Path) -> bool:
    """抽取视频最后一帧（同步执行，60 秒超时），返回是否成功。

    集间衔接用：取相邻两集中上一集成片的最后一帧，作为衔接片段的首帧。
    先按末尾 0.1s 定位，失败再回退末尾 1s。写入临时文件后原子替换，重复
    抽取幂等；任何失败只告警返回 False，由调用方降级。
    """
    if _FFMPEG is None:
        return False
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    # 唯一临时名：多章并发补抽同一前序尾帧时互不覆盖
    temp_path = frame_path.with_name(f"{frame_path.stem}.{uuid.uuid4().hex}.tmp.jpg")
    for seek in ("-0.1", "-1"):
        try:
            result = subprocess.run(
                [
                    _FFMPEG,
                    "-y",
                    "-loglevel",
                    "error",
                    "-sseof",
                    seek,
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-update",
                    "1",
                    "-q:v",
                    "2",
                    str(temp_path),
                ],
                capture_output=True,
                timeout=60,
            )
            if (
                result.returncode == 0
                and temp_path.is_file()
                and temp_path.stat().st_size > 0
            ):
                temp_path.replace(frame_path)
                return True
        except Exception as exc:
            logger.warning(f"[STORY] 视频尾帧抽取失败(seek={seek}): {exc}")
        finally:
            temp_path.unlink(missing_ok=True)
    logger.warning(f"[STORY] 视频尾帧抽取最终失败: {video_path}")
    return False


def video_local_files(video) -> list[str]:
    """视频片段生成/合成产生的本地文件（上传文件不追删）。

    首尾帧仅在 video-frame / video-link 子目录下才纳入清理：章节片段的
    first_frame_file 是关键帧图片，与其它片段共享，不能随片段删除。
    """
    if video.source != "generated":
        return []
    params = video.generation_params or {}
    files = [
        path
        for path in (video.video_file, video.cover_file)
        if isinstance(path, str) and path
    ]
    for key in ("tail_frame_file", "first_frame_file", "last_frame_file"):
        path = params.get(key) if isinstance(params, dict) else None
        if isinstance(path, str) and (
            path.startswith(f"{FRAME_SUBDIR}/")
            or path.startswith(f"{LINK_FRAME_SUBDIR}/")
        ):
            files.append(path)
    return files


class VideoService:
    """视频成品业务层：项目属主校验收口。"""

    def __init__(self) -> None:
        self._project_service = ProjectService()

    async def _assert_video_owned(self, session, video_id: uuid.UUID, ctx):
        """视频须存在且所属项目归当前用户。"""
        video = await VideoRepository(session).get(video_id)
        if video is None:
            bad_except("视频不存在")
        await self._project_service._assert_owned(session, video.project_id, ctx)
        return video

    async def register(
        self,
        ctx,
        project_id: uuid.UUID,
        upload: UploadFile,
        ext: str,
        *,
        keyframe_id: uuid.UUID | None = None,
        script_id: uuid.UUID | None = None,
        export_package_id: uuid.UUID | None = None,
        title: str | None = None,
        episode_no: int | None = None,
        target_platform: str | None = None,
        external_task_id: str | None = None,
        remark: str | None = None,
    ) -> dict:
        """登记视频片段：校验前置 → 流式落盘 → 元数据/首帧（不占会话）→ 入库。

        入库失败时回滚清理已写入的视频与封面文件，不留孤儿。
        """
        if target_platform and len(target_platform) > 100:
            bad_except("平台备注不能超过 100 字符")
        if external_task_id and len(external_task_id) > 200:
            bad_except("外部任务号不能超过 200 字符")

        # 1) 校验（短会话）：属主与溯源必须先行，未通过不落盘
        async with get_session() as session:
            await self._project_service._assert_owned(session, project_id, ctx)
            if keyframe_id is not None:
                keyframe = await KeyframeRepository(session).get(keyframe_id)
                if keyframe is None or keyframe.project_id != project_id:
                    bad_except("溯源关键帧不存在或不属于本项目")
            if script_id is not None:
                script = await ScriptRepository(session).get(script_id)
                if script is None or script.project_id != project_id:
                    bad_except("溯源剧本不存在或不属于本项目")
            if export_package_id is not None:
                package = await ExportPackageRepository(session).get(export_package_id)
                if package is None or package.project_id != project_id:
                    bad_except("溯源导出包不存在或不属于本项目")

        # 2) 流式落盘（逐块写入并强制大小上限，不做整文件内存缓冲）
        relative = f"{VIDEO_SUBDIR}/{uuid7().hex}.{ext}"
        video_path = ENV.upload_dir / relative
        file_size = await self._stream_save(upload, video_path)

        # 3) 元数据 + 首帧封面（无会话占用，避免长事务钉住连接池）
        cover_rel = f"{COVER_SUBDIR}/{uuid7().hex}.jpg"
        cover_path = ENV.upload_dir / cover_rel

        def _probe_and_extract() -> tuple[dict, bool]:
            cover_path.parent.mkdir(parents=True, exist_ok=True)
            meta = probe_video_meta(video_path)
            ok = extract_first_frame(video_path, cover_path)
            return meta, ok

        meta, cover_ok = await asyncio.to_thread(_probe_and_extract)
        if not cover_ok:
            cover_rel = None
            logger.info(f"[STORY] 视频封面未生成（降级手动上传）: {relative}")

        # 4) 入库（短会话）；失败回滚清理已写文件
        try:
            async with get_session() as session:
                video = await VideoRepository(session).create(
                    video_id=uuid7(),
                    project_id=project_id,
                    video_file=relative,
                    keyframe_id=keyframe_id,
                    script_id=script_id,
                    export_package_id=export_package_id,
                    title=title,
                    episode_no=episode_no,
                    cover_file=cover_rel,
                    file_size=file_size,
                    target_platform=target_platform,
                    external_task_id=external_task_id,
                    remark=remark,
                    **meta,
                )
                project = await ProjectRepository(session).get(project_id)
                await ProjectRepository(session).recount_assets(project)
                await session.commit()
                return video.to_dict()
        except Exception:

            def _rollback() -> None:
                video_path.unlink(missing_ok=True)
                cover_path.unlink(missing_ok=True)

            await asyncio.to_thread(_rollback)
            raise

    async def _stream_save(self, upload: UploadFile, target: Path) -> int:
        """分块流式写入目标文件并强制大小上限；超限/失败时清理半成品。

        返回实际写入字节数。须在 asyncio.to_thread 中执行（同步文件 IO）。
        """
        max_bytes = VIDEO_MAX_SIZE_MB * 1024 * 1024

        def _write() -> int:
            target.parent.mkdir(parents=True, exist_ok=True)
            total = 0
            try:
                with open(target, "wb") as handle:
                    while True:
                        chunk = upload.file.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            bad_except(f"视频超过大小上限（{VIDEO_MAX_SIZE_MB}MB）")
                        handle.write(chunk)
            except Exception:
                target.unlink(missing_ok=True)
                raise
            return total

        return await asyncio.to_thread(_write)

    async def list(
        self,
        ctx,
        project_id: uuid.UUID,
        keyframe_id: uuid.UUID | None = None,
        page: int = 1,
        size: int = 20,
        source: str | None = None,
        status: str | None = None,
        brief: bool = False,
    ):
        """项目视频列表（可按关键帧/来源/状态过滤），创建时间倒序。

        brief=True 时剔除长提示词/生成参数，供前端轮询时降低传输量。
        """
        async with get_session() as session:
            await self._project_service._assert_owned(session, project_id, ctx)
            items, total = await VideoRepository(session).list(
                project_id, keyframe_id, page, size, source, status
            )
            result = [item.to_dict() for item in items]
            if brief:
                for item in result:
                    item.pop("prompt", None)
                    item.pop("negative_prompt", None)
                    item.pop("generation_params", None)
            return result, total

    async def update(self, ctx, video_id: uuid.UUID, payload) -> dict:
        """编辑视频登记字段（白名单内显式传入；溯源字段不可改）。"""
        async with get_session() as session:
            video = await self._assert_video_owned(session, video_id, ctx)
            fields = {
                key: value
                for key, value in payload.model_dump(exclude_unset=True).items()
                if key in _VIDEO_UPDATABLE
            }
            if not fields:
                bad_except("没有可更新的字段")
            if fields.get("target_platform") and len(fields["target_platform"]) > 100:
                bad_except("平台备注不能超过 100 字符")
            if fields.get("external_task_id") and len(fields["external_task_id"]) > 200:
                bad_except("外部任务号不能超过 200 字符")
            await VideoRepository(session).update_fields(video, fields)
            await session.commit()
            return video.to_dict()

    async def delete(self, ctx, video_id: uuid.UUID) -> None:
        """删除视频登记（不级联溯源对象），重算项目计数。

        仅对模型生成/合成的本地文件做精确清理；外部上传文件沿用既有
        「不追删」约定。删除章节片段时级联删除引用它的集间衔接片段
        （衔接片段锚定该成片的首/尾帧，成片删除后已无意义），避免悬挂
        引用与不可见的残留行。
        """
        async with get_session() as session:
            video = await self._assert_video_owned(session, video_id, ctx)
            project_id = video.project_id
            source = video.source
            params = video.generation_params or {}
            is_link = isinstance(params, dict) and params.get("kind") == LINK_KIND

            repo = VideoRepository(session)
            removed = [video]
            if source == "generated" and not is_link:
                for row in await repo.list_generated(project_id):
                    row_params = row.generation_params or {}
                    if not isinstance(row_params, dict):
                        continue
                    if row_params.get("kind") != LINK_KIND:
                        continue
                    if video.id.hex in (
                        row_params.get("transition_from_video_id"),
                        row_params.get("transition_to_video_id"),
                    ):
                        removed.append(row)
            if source == "generated":
                # 在途任务先取消，避免后台协程继续消耗上游额度
                from service.story.video_generation import cancel_video_task

                for row in removed:
                    cancel_video_task(row.id)
            cleanup: list[str] = []
            for row in removed:
                cleanup.extend(video_local_files(row))
                await repo.delete(row)
            project_repo = ProjectRepository(session)
            project = await project_repo.get(project_id)
            await project_repo.recount_assets(project)
            await session.commit()

        def _cleanup() -> None:
            for path in cleanup:
                unlink_quietly(path)

        if cleanup:
            await asyncio.to_thread(_cleanup)

    async def download(self, ctx, video_id: uuid.UUID) -> tuple[Path, str]:
        """校验归属并返回视频文件与下载文件名（供路由流式下发）。"""
        async with get_session() as session:
            video = await self._assert_video_owned(session, video_id, ctx)
            if not video.video_file:
                bad_except("视频尚未生成完成")
            path = resolve_upload_path(video.video_file)
            if not path.is_file():
                bad_except("视频文件不存在或已被清理")
            stem = sanitize_dir_name(video.title or "视频片段", video.id.hex)
            return path, f"{stem}{path.suffix}"

    async def set_cover(self, ctx, video_id: uuid.UUID, cover_file: str) -> dict:
        """手动设置封面（抽帧降级路径或自定义封面）。"""
        assert_asset_relative(cover_file, ("story/",))
        async with get_session() as session:
            video = await self._assert_video_owned(session, video_id, ctx)
            await VideoRepository(session).update_fields(
                video, {"cover_file": cover_file}
            )
            await session.commit()
            return video.to_dict()

    async def upload_cover(
        self, ctx, video_id: uuid.UUID, file_data: bytes, ext: str
    ) -> dict:
        """手动上传视频封面：校验前置 → 落盘 → 更新封面；入库失败回滚清理。

        对齐 register 的「属主校验 → 落盘 → 入库 → 失败回滚清理」，杜绝校验
        失败（如传入他人 video_id）时字节已写盘遗留孤儿文件。
        """
        # 1) 校验前置（短会话）：属主未通过不落盘
        async with get_session() as session:
            await self._assert_video_owned(session, video_id, ctx)
        # 2) 落盘
        relative = f"{COVER_UPLOAD_SUBDIR}/{uuid7().hex}.{ext}"
        cover_path = ENV.upload_dir / relative

        def _save() -> None:
            cover_path.parent.mkdir(parents=True, exist_ok=True)
            cover_path.write_bytes(file_data)

        await asyncio.to_thread(_save)
        # 3) 更新封面；失败回滚清理已写文件（不留孤儿）
        try:
            return await self.set_cover(ctx, video_id, relative)
        except Exception:
            await asyncio.to_thread(lambda: cover_path.unlink(missing_ok=True))
            raise

    async def set_project_cover(self, ctx, video_id: uuid.UUID) -> dict:
        """把视频封面设为项目封面（视频须已有封面）。"""
        async with get_session() as session:
            video = await self._assert_video_owned(session, video_id, ctx)
            if not video.cover_file:
                bad_except("该视频还没有封面，请先生成或上传封面")
            project_repo = ProjectRepository(session)
            project = await project_repo.get(video.project_id)
            await project_repo.update_fields(project, {"cover_image": video.cover_file})
            await session.commit()
            return project.to_dict()
