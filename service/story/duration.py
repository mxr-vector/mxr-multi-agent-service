"""视频时长档位：统一读取系统字典 video_model_duration（值单位为秒）。

剧本单集时长与站内章节片段时长共用该字典，增删档位只需维护字典，不再改代码。
"""

from agent.constants.enums.system import RecordStatus
from exception.bad_except import bad_except
from service.system.dict import DictDataService

VIDEO_DURATION_DICT_KEY = "video_model_duration"
# 站点只开放 30s 及以上档位（HappyWan 单次直出上限 45s）
MIN_VIDEO_DURATION = 30


async def video_duration_options() -> list[int]:
    """按字典顺序返回可用时长（秒）：低于 30s、非法值跳过，重复去重。"""
    rows = await DictDataService().list_by_type(
        VIDEO_DURATION_DICT_KEY, status=RecordStatus.ACTIVE
    )
    options: list[int] = []
    for row in rows:
        try:
            value = int(str(row.get("value") or "").strip())
        except (TypeError, ValueError):
            continue
        if value >= MIN_VIDEO_DURATION and value not in options:
            options.append(value)
    return options


def normalize_saved_duration(value, options: list[int]) -> int | None:
    """历史快照时长：命中字典则保留，否则收敛到字典首项。"""
    if not options:
        return value if isinstance(value, int) and value >= MIN_VIDEO_DURATION else None
    if isinstance(value, int) and value in options:
        return value
    return options[0]


async def require_video_duration(
    value: int | None = None, default: int | None = None
) -> int:
    """校验并归一单集/片段时长：未传取调用方默认（须命中档位）或字典首项。"""
    options = await video_duration_options()
    if not options:
        bad_except(
            f"系统字典 {VIDEO_DURATION_DICT_KEY} 未配置 {MIN_VIDEO_DURATION}s 及以上的可用时长"
        )
    if value is None:
        return default if default in options else options[0]
    if value not in options:
        allowed = "/".join(str(item) for item in options)
        bad_except(
            f"视频时长仅支持 {allowed} 秒（字典 {VIDEO_DURATION_DICT_KEY}，最低 {MIN_VIDEO_DURATION}s）"
        )
    return value