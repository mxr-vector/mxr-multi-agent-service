"""
剧本模块独立视频生成业务层：对话式直接生成视频片段。

- 用户不依赖项目，直接选择「文生视频」「首尾帧」或「参考图」模式并输入
  提示词，一次提交生成一个视频片段；记录按用户归属（story_video_generations），
  页面以对话流形式展示历史生成。
- 文生视频模式：无需上传图片，直接按提示词生成（cover 抽取视频首帧）。
- 首尾帧模式：首帧必填、尾帧可选；模型/协议不支持尾帧时自动降级仅首帧。
- 参考图模式：支持多张参考图，提示词按【图1】【图2】顺序引用；上游拒绝
  参考图入参时降级为首图首帧。
- 任务生命周期对齐项目章节视频：queued → generating → done / failed /
  cancelled，后台协程轮询上游任务，支持单条停止与删除（删除清理生成文件），
  服务重启后残留 queued/generating 记录由启动清扫置为 failed。
"""

import asyncio
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx
from sqlalchemy import update
from uuid_utils.compat import uuid7

from database.postgre_client import get_session
from database.story.video import RUNNING_STATUSES
from database.story.video_generation import VideoGenerationRepository
from exception.bad_except import bad_except
from entity.story.video_generation import StoryVideoGeneration
from model.video.factory import (
    DEFAULT_RATIO,
    DEFAULT_RESOLUTION,
    TERMINAL_STATUSES,
    cancel_remote_video,
    get_video_task,
    submit_video,
    supports_last_frame,
)
from service.story.storage import (
    STORY_UPLOAD_ROOT,
    assert_asset_relative,
    image_to_reference_data_uri,
    resolve_upload_path,
    unlink_quietly,
)
from service.story.video import (
    COVER_SUBDIR,
    VIDEO_SUBDIR,
    extract_first_frame,
    ffprobe_available,
    probe_video_meta,
)
from service.story.video_generation import (
    GENERATED_VIDEO_MAX_MB,
    MAX_CONCURRENT_VIDEO_TASKS,
    POLL_MAX_CONSECUTIVE_ERRORS,
    REMOTE_CANCEL_TIMEOUT,
    VIDEO_POLL_INTERVAL,
    VIDEO_PROMPT_MAX_CHARS,
    VIDEO_WAIT_TIMEOUT,
    _image_fallback_allowed,
    _option_str,
    _pick_video_ext,
    _task_fallback_allowed,
    _transient_poll_error,
    _truncate,
    _video_extra,
    _video_model_name,
)
from utils.env import ENV
from utils.logger import logger

# 生成模式白名单
MODE_TEXT = "text"
MODE_FIRST_LAST = "first_last"
MODE_REFERENCE = "reference"
_VALID_MODES = (MODE_TEXT, MODE_FIRST_LAST, MODE_REFERENCE)

# 独立视频生成时长范围（秒）：滑块 0-45，默认 30；0 按默认时长处理
STUDIO_DURATION_MIN = 0
STUDIO_DURATION_MAX = 45
STUDIO_DURATION_DEFAULT = 30

# 单次生成的参考图张数上限（避免上游请求体过大）
MAX_REFERENCE_IMAGES = 9

# 在途状态批量查询上限
MAX_STATUS_BATCH = 100

# 用户级并发上限（与项目章节视频共用同一并发档位）
STUDIO_MAX_CONCURRENT = MAX_CONCURRENT_VIDEO_TASKS

# 运行期任务注册表与用户级信号量
_studio_tasks: dict[str, asyncio.Task] = {}
_orphan_cancel_tasks: set[asyncio.Task] = set()
_studio_semaphores: dict[str, asyncio.Semaphore] = {}


def _schedule_orphan_cancel(coro) -> None:
    """登记后台补取消任务并保留强引用，避免被事件循环提前回收。"""
    task = asyncio.create_task(coro)
    _orphan_cancel_tasks.add(task)
    task.add_done_callback(_orphan_cancel_tasks.discard)


def _encode_cursor(row: StoryVideoGeneration) -> str:
    """游标 = 记录创建时间（ISO）+ id hex，对应 (created_at, id) 倒序边界。"""
    return f"{row.created_at.isoformat()}|{row.id.hex}"


def _decode_cursor(cursor: str | None) -> tuple[datetime, uuid.UUID] | None:
    """解析游标；格式非法按业务错误拒绝。"""
    if not cursor:
        return None
    try:
        raw_time, raw_id = cursor.rsplit("|", 1)
        created_at = datetime.fromisoformat(raw_time)
        cursor_id = uuid.UUID(raw_id)
    except (ValueError, TypeError):
        bad_except("无效的分页游标")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at, cursor_id


def _validate_downloaded_video(path: Path, total: int) -> None:
    """发布前校验下载内容：非空且为受支持的视频容器（防 200 HTML/空响应落盘）。"""
    if total <= 0 or not path.is_file() or path.stat().st_size <= 0:
        raise RuntimeError("生成视频文件为空")
    with open(path, "rb") as handle:
        head = handle.read(64)
    # WebM / MKV：EBML 魔数
    if head.startswith(b"\x1aE\xdf\xa3"):
        return
    # MP4 / MOV：ISO BMFF box 类型（常规首 box 为 ftyp）
    if len(head) >= 12 and head[4:8] in {
        b"ftyp",
        b"styp",
        b"moov",
        b"mdat",
        b"free",
        b"wide",
        b"skip",
    }:
        return
    raise RuntimeError("生成视频文件格式无效（非预期视频容器）")


def _user_semaphore(user_id: str) -> asyncio.Semaphore:
    semaphore = _studio_semaphores.get(user_id)
    if semaphore is None:
        semaphore = asyncio.Semaphore(STUDIO_MAX_CONCURRENT)
        _studio_semaphores[user_id] = semaphore
    return semaphore


async def _cancel_remote_task(task_id: str | None) -> None:
    """尽力取消上游任务并限时等待；超时/异常不阻断本地停止。"""
    if not task_id:
        return
    try:
        await asyncio.wait_for(
            asyncio.to_thread(cancel_remote_video, task_id),
            timeout=REMOTE_CANCEL_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[STORY] 上游任务取消超时（{REMOTE_CANCEL_TIMEOUT}s）: {task_id}"
        )
    except Exception as exc:
        logger.warning(f"[STORY] 上游任务取消失败 task_id={task_id}: {exc}")


def _frame_attempts(
    first_uri: str, last_uri: str | None, *, allow_last: bool
) -> list[tuple[str, dict]]:
    """首尾帧模式的提交序列：支持尾帧时首尾帧优先，被拒绝/不支持时降级首帧。"""
    if last_uri and allow_last:
        return [
            (
                "first_last",
                {"first_frame_url": first_uri, "last_frame_url": last_uri},
            ),
            ("first_only", {"first_frame_url": first_uri}),
        ]
    return [("first_only", {"first_frame_url": first_uri})]


class VideoStudioService:
    """独立视频生成业务层：对话式创建、列表、停止与删除。"""

    @staticmethod
    def _assert_user(ctx) -> None:
        if not ctx.user_id:
            bad_except("视频生成仅支持用户通道调用")

    @staticmethod
    def _require_upload_file(ctx, relative: str | None, label: str) -> str:
        """校验图片为当前用户上传目录下的已存在文件，返回清洗后的相对路径。"""
        value = (relative or "").strip()
        if not value:
            bad_except(f"{label}不能为空")
        assert_asset_relative(value, (f"{STORY_UPLOAD_ROOT}/{ctx.user_id}/",))
        if not resolve_upload_path(value).is_file():
            bad_except(f"{label}文件不存在或已被清理，请重新上传")
        return value

    async def _assert_owned(
        self, session, generation_id: uuid.UUID, ctx
    ) -> StoryVideoGeneration:
        row = await VideoGenerationRepository(session).get(generation_id)
        if row is None or row.user_id != ctx.user_id:
            bad_except("生成记录不存在")
        return row

    async def _merge_params(self, generation_id: uuid.UUID, patch: dict) -> None:
        async with get_session() as session:
            repo = VideoGenerationRepository(session)
            row = await repo.get(generation_id)
            if row is None:
                return
            current = row.generation_params or {}
            merged = dict(current) if isinstance(current, dict) else {}
            merged.update(patch)
            await repo.update_fields(row, {"generation_params": merged})
            await session.commit()

    async def _update_generation(self, generation_id: uuid.UUID, fields: dict) -> None:
        async with get_session() as session:
            repo = VideoGenerationRepository(session)
            row = await repo.get(generation_id)
            if row is None:
                return
            await repo.update_fields(row, fields)
            await session.commit()

    async def _mark_generating(self, generation_id: uuid.UUID) -> bool:
        async with get_session() as session:
            result = await session.execute(
                update(StoryVideoGeneration)
                .where(
                    StoryVideoGeneration.id == generation_id,
                    StoryVideoGeneration.status == "queued",
                )
                .values(
                    status="generating",
                    error_message=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            await session.commit()
            return bool(result.rowcount)

    async def _finish_generation(
        self,
        generation_id: uuid.UUID,
        fields: dict,
        statuses: tuple[str, ...] = ("generating",),
    ) -> bool:
        async with get_session() as session:
            result = await session.execute(
                update(StoryVideoGeneration)
                .where(
                    StoryVideoGeneration.id == generation_id,
                    StoryVideoGeneration.status.in_(statuses),
                )
                .values(**fields, updated_at=datetime.now(timezone.utc))
            )
            await session.commit()
            return bool(result.rowcount)

    async def create(
        self,
        ctx,
        *,
        mode: str,
        prompt: str,
        first_frame_file: str | None = None,
        last_frame_file: str | None = None,
        reference_files: list[str] | None = None,
        resolution: str | None = None,
        ratio: str | None = None,
        duration: int | None = None,
    ) -> dict:
        """创建一条视频生成任务：校验入参 → 落库 queued → 后台异步执行。"""
        self._assert_user(ctx)
        if mode not in _VALID_MODES:
            bad_except("不支持的视频生成模式")
        final_prompt = _truncate(prompt or "", VIDEO_PROMPT_MAX_CHARS)
        if not final_prompt:
            bad_except("视频提示词不能为空")

        extra = _video_extra()
        duration_value = (
            STUDIO_DURATION_DEFAULT if duration is None else int(duration)
        )
        if not (STUDIO_DURATION_MIN <= duration_value <= STUDIO_DURATION_MAX):
            bad_except(
                f"视频时长须在 {STUDIO_DURATION_MIN}-{STUDIO_DURATION_MAX} 秒之间"
            )
        if duration_value <= 0:
            duration_value = STUDIO_DURATION_DEFAULT
        resolution_value = (resolution or "").strip() or _option_str(
            extra, "resolution", DEFAULT_RESOLUTION
        )
        ratio_value = (ratio or "").strip() or _option_str(
            extra, "ratio", DEFAULT_RATIO
        )
        model_name = _video_model_name()

        if mode == MODE_FIRST_LAST:
            first = self._require_upload_file(ctx, first_frame_file, "首帧图片")
            last_raw = (last_frame_file or "").strip()
            last = (
                self._require_upload_file(ctx, last_raw, "尾帧图片")
                if last_raw
                else None
            )
            refs: list[str] = []
        elif mode == MODE_REFERENCE:
            ordered = list(
                dict.fromkeys(
                    item.strip()
                    for item in (reference_files or [])
                    if isinstance(item, str) and item.strip()
                )
            )
            if not ordered:
                bad_except("请至少上传一张参考图")
            if len(ordered) > MAX_REFERENCE_IMAGES:
                bad_except(f"参考图最多 {MAX_REFERENCE_IMAGES} 张")
            refs = [
                self._require_upload_file(ctx, item, f"参考图{index}")
                for index, item in enumerate(ordered, start=1)
            ]
            first = None
            last = None
        else:
            first = None
            last = None
            refs = []

        params = {
            "mode": mode,
            "first_frame_file": first,
            "last_frame_file": last,
            "reference_files": refs,
            "resolution": resolution_value,
            "ratio": ratio_value,
            "duration": duration_value,
        }

        generation_id = uuid7()
        async with get_session() as session:
            row = await VideoGenerationRepository(session).create(
                generation_id=generation_id,
                user_id=ctx.user_id,
                mode=mode,
                prompt=final_prompt,
                first_frame_file=first,
                last_frame_file=last,
                reference_files=refs or None,
                resolution=resolution_value,
                ratio=ratio_value,
                duration=duration_value,
                status="queued",
                model=model_name,
                generation_params=params,
            )
            await session.commit()
            data = row.to_dict()

        task = asyncio.create_task(
            self._execute(
                generation_id=generation_id,
                user_id=ctx.user_id,
                mode=mode,
                prompt=final_prompt,
                params=params,
                first_frame_file=first,
                last_frame_file=last,
                reference_files=refs,
            )
        )
        _studio_tasks[generation_id.hex] = task
        task.add_done_callback(
            lambda done, gid=generation_id.hex: (
                _studio_tasks.pop(gid, None) if _studio_tasks.get(gid) is done else None
            )
        )
        logger.info(
            f"[STORY] 独立视频生成任务已创建 user={ctx.user_id} "
            f"generation={generation_id.hex} mode={mode} "
            f"references={len(refs)} last_frame={bool(last)}"
        )
        return data

    async def _execute(
        self,
        generation_id: uuid.UUID,
        user_id: str,
        mode: str,
        prompt: str,
        params: dict,
        first_frame_file: str | None,
        last_frame_file: str | None,
        reference_files: list[str],
    ) -> bool:
        """后台执行一条独立视频生成：提交 → 轮询 → 下载 → 封面 → 落库。"""
        semaphore = _user_semaphore(user_id)
        video_rel: str | None = None
        cover_rel: str | None = None
        task_id: str | None = None
        used_mode = "first_only"

        def _remember_task_id(value: str) -> None:
            nonlocal task_id
            task_id = value

        try:
            async with semaphore:
                if not await self._mark_generating(generation_id):
                    logger.info(
                        f"[STORY] 视频任务已被取消或删除，跳过执行 "
                        f"generation={generation_id.hex}"
                    )
                    return False

                cover_source: str | None
                if mode == MODE_TEXT:
                    attempts = [("text_only", {})]
                    cover_source = None
                elif mode == MODE_FIRST_LAST:
                    assert first_frame_file is not None
                    first_uri = await asyncio.to_thread(
                        image_to_reference_data_uri, first_frame_file
                    )
                    last_uri: str | None = None
                    if last_frame_file:
                        last_uri = await asyncio.to_thread(
                            image_to_reference_data_uri, last_frame_file
                        )
                    attempts = _frame_attempts(
                        first_uri, last_uri, allow_last=supports_last_frame()
                    )
                    cover_source = first_frame_file
                else:
                    urls = [
                        await asyncio.to_thread(
                            image_to_reference_data_uri, file
                        )
                        for file in reference_files
                    ]
                    attempts = [
                        ("reference_only", {"reference_image_urls": urls})
                    ]
                    if urls:
                        attempts.append(
                            ("first_frame_only", {"first_frame_url": urls[0]})
                        )
                    cover_source = reference_files[0]

                task, used_mode = await self._submit_with_fallback(
                    generation_id,
                    prompt,
                    params,
                    attempts,
                    task_label="视频生成",
                    on_task_id=_remember_task_id,
                )
                video_url = task.get("video_url") or ""
                if not video_url:
                    raise RuntimeError("视频生成成功但未返回视频地址")

                video_rel, file_size = await self._download(generation_id, video_url)
                meta = await asyncio.to_thread(
                    probe_video_meta, resolve_upload_path(video_rel)
                )
                if ffprobe_available() and not (
                    meta.get("width") and meta.get("height")
                ):
                    raise RuntimeError("视频文件校验失败：未能解析出有效视频流")
                cover_rel = await self._make_cover(
                    generation_id, cover_source, video_rel
                )
                finished = await self._finish_generation(
                    generation_id,
                    {
                        "status": "done",
                        "video_file": video_rel,
                        "cover_file": cover_rel,
                        "file_size": file_size,
                        "error_message": None,
                        **meta,
                    },
                )
                if not finished:
                    logger.warning(
                        f"[STORY] 视频已完成但已被中止/删除，丢弃结果 "
                        f"generation={generation_id.hex}"
                    )
                    await asyncio.to_thread(unlink_quietly, video_rel)
                    if cover_rel:
                        await asyncio.to_thread(unlink_quietly, cover_rel)
                    return False
                logger.info(
                    f"[STORY] 独立视频生成完成 generation={generation_id.hex} "
                    f"file={video_rel} image_mode={used_mode}"
                )
                return True
        except asyncio.CancelledError:
            logger.warning(
                f"[STORY] 独立视频生成被取消 generation={generation_id.hex}"
            )
            await _cancel_remote_task(task_id)
            await self._update_generation(
                generation_id,
                {"status": "cancelled", "error_message": "用户主动中止生成"},
            )
            if video_rel:
                await asyncio.to_thread(unlink_quietly, video_rel)
            if cover_rel:
                await asyncio.to_thread(unlink_quietly, cover_rel)
            raise
        except Exception as exc:
            logger.error(
                f"[STORY] 独立视频生成失败 generation={generation_id.hex}: {exc}"
            )
            await self._finish_generation(
                generation_id,
                {"status": "failed", "error_message": str(exc)[:500]},
                statuses=("queued", "generating"),
            )
            if video_rel:
                await asyncio.to_thread(unlink_quietly, video_rel)
            if cover_rel:
                await asyncio.to_thread(unlink_quietly, cover_rel)
            return False

    async def _submit_with_fallback(
        self,
        generation_id: uuid.UUID,
        prompt: str,
        params: dict,
        attempts: list[tuple[str, dict]],
        *,
        task_label: str,
        on_task_id: Callable[[str], None] | None = None,
    ) -> tuple[dict, str]:
        """按图片入参形态逐级降级提交并等待任务，返回 (成功任务, 实际形态)。

        提交请求运行在线程中且以 shield 保护：主任务被停止/删除取消时不会
        中断已发出的 HTTP 请求，而是在拿到上游任务 ID 后补发取消（避免上游
        继续生成计费）；拿到 ID 后立即通过 on_task_id 回传给外部取消分支。
        """
        for index, (mode, image_kwargs) in enumerate(attempts):
            has_next = index + 1 < len(attempts)
            submit_task = asyncio.create_task(
                asyncio.to_thread(
                    submit_video,
                    prompt,
                    params.get("resolution"),
                    params.get("ratio"),
                    params.get("duration"),
                    min_duration=1,
                    **image_kwargs,
                )
            )
            try:
                task_id = await asyncio.shield(submit_task)
            except asyncio.CancelledError:
                _schedule_orphan_cancel(
                    self._cancel_orphan_submission(generation_id, submit_task)
                )
                raise
            except Exception as exc:
                if not has_next or not _image_fallback_allowed(exc):
                    raise
                logger.warning(
                    f"[STORY] {task_label}图片入参被拒绝，降级重试 "
                    f"generation={generation_id.hex} {mode} -> "
                    f"{attempts[index + 1][0]}: {exc}"
                )
                continue
            if on_task_id is not None:
                on_task_id(task_id)
            await self._merge_params(
                generation_id, {"image_mode": mode, "image_fallback": index > 0}
            )
            await self._update_generation(generation_id, {"external_task_id": task_id})
            task = await self._wait_task(task_id)
            if task["task_status"] == "SUCCEEDED":
                return task, mode
            if has_next and _task_fallback_allowed(task):
                logger.warning(
                    f"[STORY] {task_label}任务因入参不兼容失败，换图片形态重试 "
                    f"generation={generation_id.hex} {mode} -> "
                    f"{attempts[index + 1][0]}: "
                    f"code={task['code']} message={task['message']}"
                )
                continue
            raise RuntimeError(
                f"{task_label}失败: status={task['task_status']}, "
                f"code={task['code']}, message={task['message']}"
            )
        raise RuntimeError(f"{task_label}失败: 未能提交可用的生成任务")

    async def _cancel_orphan_submission(
        self, generation_id: uuid.UUID, submit_task: asyncio.Task
    ) -> None:
        """已中止/删除的主任务在后台等待提交返回 task_id 后补发上游取消。

        线程中的提交请求不会被 task.cancel() 终止：等它返回任务 ID（失败则
        无上游任务），记录 ID 后立即调用上游取消接口，防止继续生成计费。
        """
        try:
            task_id = await submit_task
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning(
                f"[STORY] 已中止任务的提交返回失败 generation={generation_id.hex}: {exc}"
            )
            return
        if not task_id:
            return
        await self._update_generation(generation_id, {"external_task_id": task_id})
        logger.warning(
            f"[STORY] 已中止任务仍提交成功，补发上游取消 "
            f"generation={generation_id.hex} task_id={task_id}"
        )
        await _cancel_remote_task(task_id)

    async def _wait_task(self, task_id: str) -> dict:
        """异步轮询上游任务直到终态；sleep 期间可被 stop 取消。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + VIDEO_WAIT_TIMEOUT
        consecutive_errors = 0
        while True:
            try:
                task = await asyncio.to_thread(get_video_task, task_id)
            except Exception as exc:
                if not _transient_poll_error(exc):
                    raise
                consecutive_errors += 1
                if consecutive_errors >= POLL_MAX_CONSECUTIVE_ERRORS:
                    raise
                logger.warning(
                    f"[STORY] 视频任务轮询临时失败，稍后重试 task_id={task_id} "
                    f"({consecutive_errors}/{POLL_MAX_CONSECUTIVE_ERRORS}): {exc}"
                )
                task = None
            else:
                consecutive_errors = 0
            if task is not None and task["task_status"] in TERMINAL_STATUSES:
                return task
            if loop.time() >= deadline:
                raise TimeoutError(
                    f"视频生成任务超时（{VIDEO_WAIT_TIMEOUT:.0f}s, task_id={task_id}）"
                )
            await asyncio.sleep(VIDEO_POLL_INTERVAL)

    async def _download(self, generation_id: uuid.UUID, url: str) -> tuple[str, int]:
        """流式下载生成结果到本地，返回 (相对路径, 字节数)。"""
        ext = _pick_video_ext(url)
        relative = f"{VIDEO_SUBDIR}/{uuid7().hex}.{ext}"
        target = ENV.upload_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        max_bytes = GENERATED_VIDEO_MAX_MB * 1024 * 1024
        total = 0
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(300.0, connect=30.0), follow_redirects=True
            ) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    with open(part, "wb") as handle:
                        async for chunk in response.aiter_bytes(1024 * 1024):
                            total += len(chunk)
                            if total > max_bytes:
                                raise RuntimeError(
                                    f"生成视频超过下载上限（{GENERATED_VIDEO_MAX_MB}MB）"
                                )
                            handle.write(chunk)
            _validate_downloaded_video(part, total)
            part.replace(target)
            return relative, total
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    async def _make_cover(
        self,
        generation_id: uuid.UUID,
        cover_image_file: str | None,
        video_rel: str,
    ) -> str | None:
        """封面优先复用首帧/首张参考图，缺失时抽取视频首帧。"""
        if cover_image_file:
            target: Path | None = None
            try:
                source = resolve_upload_path(cover_image_file)
                ext = source.suffix.lstrip(".").lower() or "webp"
                relative = f"{COVER_SUBDIR}/{uuid7().hex}.{ext}"
                target = ENV.upload_dir / relative

                def _copy() -> None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)

                await asyncio.to_thread(_copy)
                return relative
            except asyncio.CancelledError:
                if target:
                    target.unlink(missing_ok=True)
                raise
            except Exception as exc:
                if target:
                    target.unlink(missing_ok=True)
                logger.warning(
                    f"[STORY] 复用参考图封面失败 generation={generation_id.hex}: {exc}"
                )

        relative = f"{COVER_SUBDIR}/{uuid7().hex}.jpg"
        target = ENV.upload_dir / relative

        def _extract() -> bool:
            target.parent.mkdir(parents=True, exist_ok=True)
            return extract_first_frame(resolve_upload_path(video_rel), target)

        ok = await asyncio.to_thread(_extract)
        if not ok:
            target.unlink(missing_ok=True)
        return relative if ok else None

    async def list_generations(
        self, ctx, limit: int = 30, cursor: str | None = None
    ) -> dict:
        """按 (created_at, id) 游标分页列出当前用户生成记录（最新在前）。"""
        self._assert_user(ctx)
        decoded = _decode_cursor(cursor)
        async with get_session() as session:
            rows, has_more = await VideoGenerationRepository(session).list_by_user(
                ctx.user_id,
                limit=limit,
                cursor_created_at=decoded[0] if decoded else None,
                cursor_id=decoded[1] if decoded else None,
            )
            return {
                "items": [row.to_dict() for row in rows],
                "next_cursor": _encode_cursor(rows[-1])
                if has_more and rows
                else None,
            }

    async def statuses(
        self, ctx, ids: list[uuid.UUID] | None
    ) -> list[dict]:
        """按 id 批量查询当前用户的生成记录（仅返回本人记录）。"""
        self._assert_user(ctx)
        ordered = list(dict.fromkeys(ids or []))[:MAX_STATUS_BATCH]
        if not ordered:
            return []
        async with get_session() as session:
            rows = await VideoGenerationRepository(session).list_by_ids(
                ctx.user_id, ordered
            )
            return [row.to_dict() for row in rows]

    async def stop(self, ctx, generation_id: uuid.UUID) -> bool:
        """中止在途生成任务：取消内存任务 + 上游 cancel + 状态置 cancelled。"""
        self._assert_user(ctx)
        cancelled = False
        remote_task_id: str | None = None
        async with get_session() as session:
            row = await self._assert_owned(session, generation_id, ctx)
            task = _studio_tasks.get(generation_id.hex)
            if task and not task.done():
                task.cancel()
                cancelled = True
            result = await session.execute(
                update(StoryVideoGeneration)
                .where(
                    StoryVideoGeneration.id == generation_id,
                    StoryVideoGeneration.status.in_(RUNNING_STATUSES),
                )
                .values(
                    status="cancelled",
                    error_message="用户主动中止生成",
                    updated_at=datetime.now(timezone.utc),
                )
            )
            if result.rowcount:
                remote_task_id = row.external_task_id
                cancelled = True
            await session.commit()
        await _cancel_remote_task(remote_task_id)
        return cancelled

    async def download(self, ctx, generation_id: uuid.UUID) -> tuple[Path, str]:
        """返回已完成视频的本地路径与下载文件名。"""
        self._assert_user(ctx)
        async with get_session() as session:
            row = await self._assert_owned(session, generation_id, ctx)
            if not row.video_file:
                bad_except("该视频尚未生成完成")
            path = resolve_upload_path(row.video_file)
            if not path.is_file():
                bad_except("视频文件不存在或已被清理")
            suffix = path.suffix or ".mp4"
            filename = f"视频生成_{row.id.hex[:8]}{suffix}"
        return path, filename

    async def delete(self, ctx, generation_id: uuid.UUID) -> None:
        """删除生成记录：取消在途任务、取消上游任务并清理生成文件。"""
        self._assert_user(ctx)
        task_id: str | None = None
        files: list[str] = []
        async with get_session() as session:
            row = await self._assert_owned(session, generation_id, ctx)
            task = _studio_tasks.get(generation_id.hex)
            if task and not task.done():
                task.cancel()
            if row.status in RUNNING_STATUSES:
                task_id = row.external_task_id
            files = [path for path in (row.video_file, row.cover_file) if path]
            await VideoGenerationRepository(session).delete(row)
            await session.commit()
        await _cancel_remote_task(task_id)
        for path in files:
            await asyncio.to_thread(unlink_quietly, path)
