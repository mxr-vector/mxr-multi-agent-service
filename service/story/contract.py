"""
双轨输出契约解析（story-ai-workspace）。

从模型流式全文中剥离尾部角色卡 JSON 块（D4）：
- 剧本文本 = 起始标记之前的全部内容；
- 角色卡/参数 = 标记之间 JSON，容错 ```json 围栏、尾逗号、标记缺失；
- 解析失败降级为纯剧本（cards 空 + ok=False），不抛异常——由调用方决定
  落库与提示策略（spec"结构化缺失降级"场景）。
"""

import json
import re
from dataclasses import dataclass, field

# 契约标记（与 agent/prompts/story.py 的输出契约保持一致）
CARDS_BEGIN = "<<<STORY_CARDS>>>"
CARDS_END = "<<<END_STORY_CARDS>>>"

# 卡片字段白名单与角色类型取值域
_CARD_FIELDS = (
    "name",
    "role_type",
    "profile",
    "visual_profile",
    "appearance_prompt",
    "art_prompt",
    "negative_prompt",
)
_SCENERY_ROLE_TYPES = {"scenery", "building", "landscape"}
_ROLE_TYPES = {
    "protagonist",
    "supporting",
    "antagonist",
    "npc",
    "other",
    *_SCENERY_ROLE_TYPES,
}
_SCENERY_HEADING = r"视觉亮点与空间设计|场景与空间设计|景物与建筑设定|场景建筑|空间设计|景物设定|核心景物|场景设定"
_SCENERY_MARKER_RE = re.compile(r"^(?:\d+[.、]\s*)?【(景物|建筑)(?=\d|[】·\s])")
_PORTRAIT_LAYOUT_RE = re.compile(
    r"(?:人物|角色)(?:立绘)?四视图|(?:半身)?大头照|五官(?:轮廓|特写)|(?:面部|人脸)特写|"
    r"全身正[、/／]?侧[、/／]?背|全身正面.{0,16}全身侧面.{0,16}全身背面|同一人物一致性|"
    r"character turnaround|facial consistency",
    re.IGNORECASE,
)
_NEGATED_LAYOUT_RE = re.compile(
    r"不用|不要|不使用|无需|无|禁止|严禁|避免|排除|\b(?:no|not|without|avoid)\b",
    re.IGNORECASE,
)
_MAX_CARDS = 8

# 尾逗号（对象/数组最后一项后）；多逗号（`,,`）单独坍缩
_TRAILING_COMMA_RE = re.compile(r",+\s*([}\]])")
_DOUBLE_COMMA_RE = re.compile(r",\s*,+")


@dataclass
class DualTrack:
    """双轨解析结果：script_text 始终可用；cards 为角色卡列表；keyframes 为关键帧列表。"""

    script_text: str
    cards: list[dict] = field(default_factory=list)
    keyframes: list[dict] = field(default_factory=list)
    params: dict = field(default_factory=dict)
    ok: bool = False
    error: str | None = None


_MAX_KEYFRAMES = 50

# 匹配类似: 【关键帧 1-1】[中景推近] [画面居中]【角色1·林冲】...（兼容旧版带 △ 前缀）
_SCRIPT_KEYFRAME_RE = re.compile(
    r"(?:△\s*)?【关键帧\s*(\d+)[-–—_](\d+)】\s*(?:（(?:预估\s*)?(\d+)\s*(?:秒|s|S)?）|\((?:预估\s*)?(\d+)\s*(?:秒|s|S)?\)|（[^）]+）|\([^)]+\))?\s*(?:\[([^\]]+)\])?\s*([^\n\r]+)",
    re.MULTILINE,
)


def _extract_keyframes_from_script(script_text: str) -> list[dict]:
    """从剧本正文中按【关键帧 场次-镜头】正则兜底提取关键帧（兼容 △ 前缀）。"""
    matches = _SCRIPT_KEYFRAME_RE.findall(script_text or "")
    results = []
    seen = set()
    for m in matches:
        try:
            scene_no = int(m[0])
            shot_no = int(m[1])
        except (ValueError, TypeError):
            continue
        key = (scene_no, shot_no)
        if key in seen:
            continue
        seen.add(key)
        camera_desc = (m[4] or "").strip() or None
        raw_desc = (m[5] or "").strip()
        prompt = f"{camera_desc}，{raw_desc}" if camera_desc else raw_desc
        results.append(
            {
                "scene_no": scene_no,
                "shot_no": shot_no,
                "name": f"镜头 {scene_no}-{shot_no}",
                "prompt": prompt or f"分镜镜头 {scene_no}-{shot_no}",
            }
        )
    return results[:_MAX_KEYFRAMES]


def _normalize_keyframe(item) -> dict | None:
    """单关键帧规范化：scene_no/shot_no 转 int；prompt 保证有值。"""
    if not isinstance(item, dict):
        return None
    try:
        scene_no = int(item.get("scene_no")) if item.get("scene_no") is not None else 1
    except (ValueError, TypeError):
        scene_no = 1
    try:
        shot_no = int(item.get("shot_no")) if item.get("shot_no") is not None else 1
    except (ValueError, TypeError):
        shot_no = 1

    def _as_str(value) -> str | None:
        text = str(value).strip() if value is not None else ""
        return text or None

    name = _as_str(item.get("name")) or f"镜头 {scene_no}-{shot_no}"
    # 兼容历史卡片：旧数据可能只有 visual_description 等描述字段而没有 prompt
    prompt = (
        _as_str(item.get("prompt"))
        or _as_str(item.get("visual_description"))
        or _as_str(item.get("scene_description"))
        or f"分镜镜头 {scene_no}-{shot_no}"
    )

    return {
        "scene_no": scene_no,
        "shot_no": shot_no,
        "name": name,
        "prompt": prompt,
    }


def _loads_tolerant(raw: str):
    """容错 JSON 解析：剥围栏 -> 直接解析 -> 去尾逗号后解析 -> 提取最外层大括号。"""
    raw = raw.strip()
    # ```json 围栏（模型不守约时兜底）
    fence = re.match(r"^```(?:json)?\s*([\s\S]*?)\s*```$", raw)
    if fence:
        raw = fence.group(1).strip()
    candidates = [raw]
    variants = [
        _TRAILING_COMMA_RE.sub(r"\1", raw),
        _DOUBLE_COMMA_RE.sub(",", raw),
    ]
    variants.append(_TRAILING_COMMA_RE.sub(r"\1", variants[-1]))
    candidates.extend(variants)
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    # 裸 JSON（标记内混入说明文字时提取首个大括号块）
    start = raw.find("{")
    end = raw.rfind("}")
    if 0 <= start < end:
        snippet = raw[start : end + 1]
        for candidate in (
            snippet,
            _TRAILING_COMMA_RE.sub(r"\1", snippet),
            _TRAILING_COMMA_RE.sub(r"\1", _DOUBLE_COMMA_RE.sub(",", snippet)),
        ):
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
    return None


def classify_entity_type(
    name: str,
    appearance: str = "",
    profile: dict | None = None,
    visual_profile: dict | None = None,
    role_type: str | None = None,
) -> str:
    """分类实体类型：'character'(人物), 'building'(建筑/空间/地标), 'scenery'(风景/自然景观)。"""
    if role_type in ("building", "architecture"):
        return "building"
    if role_type in ("scenery", "landscape"):
        if role_type == "landscape":
            return "scenery"
        text_check = f"{name} {appearance}"
        building_hints = (
            "城",
            "楼",
            "阁",
            "殿",
            "寺",
            "庙",
            "塔",
            "桥",
            "馆",
            "府",
            "院",
            "庄",
            "亭",
            "台",
            "轩",
            "榭",
            "宫",
            "房",
            "坞",
            "门",
            "寨",
            "站",
            "基地",
            "空间站",
            "穹顶",
            "大厦",
            "建筑",
            "街道",
            "街区",
            "地下街",
            "长廊",
            "遗迹",
            "舱室",
            "市集",
        )
        if any(h in text_check for h in building_hints):
            return "building"
        return "scenery"
    if role_type in ("protagonist", "supporting", "antagonist", "npc"):
        # 如果明确标注为人物类型，且名称不含明显非生物建筑/山水地貌，判定为人物
        non_human = (
            "城",
            "天空之城",
            "殿",
            "寺",
            "庙",
            "塔",
            "桥",
            "空间站",
            "古刹",
            "雪山",
            "星空",
            "残阳",
        )
        if not any(h in name for h in non_human):
            return "character"

    text = f"{name} {appearance} {' '.join(str(v) for v in (profile or {}).values())} {' '.join(str(v) for v in (visual_profile or {}).values())}"

    building_keywords = (
        "城",
        "天空之城",
        "楼",
        "阁",
        "殿",
        "寺",
        "庙",
        "塔",
        "桥",
        "馆",
        "府",
        "院",
        "庄",
        "亭",
        "台",
        "轩",
        "榭",
        "宫",
        "房",
        "坞",
        "门",
        "寨",
        "站",
        "基地",
        "空间站",
        "穹顶",
        "大厦",
        "城堡",
        "宫殿",
        "古刹",
        "庭院",
        "建筑",
        "街道",
        "街区",
        "地下街",
        "广场",
        "遗迹",
        "渡口",
        "飞檐",
        "斗拱",
        "长廊",
        "舱室",
        "市集",
        "室内",
        "车厢",
    )
    landscape_keywords = (
        "湖",
        "山",
        "海",
        "江",
        "河",
        "溪",
        "瀑",
        "森林",
        "丛林",
        "树林",
        "林海",
        "竹林",
        "草原",
        "峡谷",
        "雪山",
        "雪原",
        "云海",
        "晨曦",
        "暮色",
        "残阳",
        "星河",
        "星空",
        "极光",
        "烟雨",
        "风景",
        "自然",
        "景观",
        "景致",
        "意境",
        "四季",
        "荒漠",
        "沙漠",
        "海岛",
        "原野",
        "水波",
        "断桥残雪",
        "雨景",
        "雪景",
        "雾气",
        "旷野",
    )
    person_keywords = (
        "主角",
        "配角",
        "反派",
        "少年",
        "少女",
        "男子",
        "女子",
        "青年",
        "老者",
        "老人",
        "将军",
        "侠客",
        "书生",
        "皇帝",
        "刺客",
        "警官",
        "侦探",
        "医生",
        "五官",
        "发型",
        "身材",
        "长相",
        "面容",
        "衣着",
        "服饰",
        "体态",
        "样貌",
        "神态",
        "眼神",
        "面部",
        "站姿",
        "肢体",
    )

    b_score = sum(1 for kw in building_keywords if kw in text)
    l_score = sum(1 for kw in landscape_keywords if kw in text)
    p_score = sum(1 for kw in person_keywords if kw in text)

    # 实体名具有极高权重
    if any(
        kw in name
        for kw in (
            "城",
            "天空之城",
            "楼",
            "阁",
            "殿",
            "寺",
            "塔",
            "桥",
            "大厦",
            "空间站",
            "宫",
            "街区",
        )
    ):
        b_score += 4
    if any(
        kw in name
        for kw in (
            "湖",
            "海",
            "江",
            "河",
            "雪原",
            "星空",
            "烟雨",
            "风景",
            "残阳",
            "晨曦",
        )
    ):
        l_score += 4

    if b_score > 0 and b_score >= p_score and b_score >= l_score:
        return "building"
    if l_score > 0 and l_score >= p_score and l_score > b_score:
        return "scenery"
    if role_type == "scenery":
        return "building" if b_score >= l_score else "scenery"
    return "character"


def build_entity_art_prompt(
    name: str,
    appearance: str = "",
    profile: dict | None = None,
    visual_profile: dict | None = None,
    role_type: str | None = None,
) -> tuple[str, str, str]:
    """根据实体类型（人物、建筑、风景）生成规范的 16:9 出图提示词与负向词，返回 (art_prompt, negative_prompt, role_type)。"""
    entity_type = classify_entity_type(
        name, appearance, profile, visual_profile, role_type
    )

    if entity_type == "building":
        assigned_role = role_type if role_type in ("building", "scenery") else "scenery"
        app_text = appearance or f"{name}空间规制与建筑材质细节"
        art_prompt = (
            f"16:9比例画面，影视级场景建筑概念美术设定图，多视角排版设计。"
            f"画面左侧为建筑主体全貌概念主视图，展现宏大空间轮廓、建筑规制、比例体量与环境气势；"
            f"画面右侧并列展示局部结构特写与材质纹理细节（如飞檐斗拱、雕花门窗、构件材质特写）。"
            f"同一建筑主体一致性。"
            f"建筑主体：{name}，{app_text}。"
            f"材质肌理清晰分明，真实物理自然采光与环境漫射光，空灵宏大空间氛围，照片级真实质感，电影级高清画质。"
            f"纯净空间，严禁出现任何人物，无人影，无面孔，无肢体，无服装，无插画卡通感，无3D建模塑料感 --ar 16:9"
        )
        negative_prompt = "人物，人影，面孔，肢体，服装，现代杂物，模糊失焦，低分辨率，插画感，二次元感，3D建模感，假皮塑料感，画面割裂，水印，字幕"
        return art_prompt, negative_prompt, assigned_role

    elif entity_type == "scenery":
        assigned_role = (
            role_type if role_type in ("landscape", "scenery") else "scenery"
        )
        app_text = appearance or f"{name}自然意境与光影流转细节"
        art_prompt = (
            f"16:9比例画面，超写实自然风景与意境概念设定图，多视角排版设计。"
            f"画面左侧为自然景观主体全貌概念主视图，展现宏大空间层次、山水地貌与天地意境氛围；"
            f"画面右侧并列展示微观自然细节特写（如水波倒影、植被岩石肌理、自然光影斑驳）。"
            f"同一自然景观一致性。"
            f"景观主体：{name}，{app_text}。"
            f"空气透视感强，真实自然光影与环境氛围，晨昏微光漫射，照片级真实质感，电影级高清画质。"
            f"纯自然空镜，严禁出现任何人物，无人影，无面孔，无肢体，无服装，无插画卡通感，无3D建模感 --ar 16:9"
        )
        negative_prompt = "人物，人影，面孔，肢体，服装，现代建筑，人工杂物，电线杆，模糊失焦，低分辨率，插画感，二次元感，3D建模感，塑料感，画面割裂，水印，字幕"
        return art_prompt, negative_prompt, assigned_role

    else:
        assigned_role = role_type or "supporting"
        app_text = appearance or f"{name}人物形象特写与全身站姿"
        art_prompt = (
            f"16:9比例画面，角色立绘四视图设计，左侧半身大头照正面特写为主视图（展示面部五官轮廓与神态细节），"
            f"右侧并列三张侧式图（全身正面、全身侧面、全身背面三视图，完整站立，从头到脚全身入镜）。"
            f"同一人物一致性（Same identity, facial consistency）。"
            f"人物主体：{name}，{app_text}。"
            f"服饰造型精致，材质质感清晰，电影级柔光摄影棚背景，侧逆光勾勒轮廓，照片级真实质感，电影级高清画质 --ar 16:9"
        )
        negative_prompt = "畸形肢体，多余手指，肢体残缺，模糊失焦，低分辨率，插画感，二次元感，3D建模感，假皮塑料感，多头，画面割裂"
        return art_prompt, negative_prompt, assigned_role


def is_pure_scenery(params: dict) -> bool:
    return params.get("style_key") == "scenery" or params.get("mode") == "scenery"


def _uses_portrait_layout(prompt: str) -> bool:
    for clause in re.split(r"[。；;\n]", prompt):
        for match in _PORTRAIT_LAYOUT_RE.finditer(clause):
            prefix = re.split(r"[，,：:]", clause[: match.start()])[-1]
            if not _NEGATED_LAYOUT_RE.search(prefix):
                return True
    return False


def _build_scenery_prompt(
    name: str, appearance: str, role_type: str
) -> tuple[str, str, str]:
    if _uses_portrait_layout(appearance):
        appearance = ""
    return build_entity_art_prompt(name, appearance, role_type=role_type)


def correct_scenery_art_prompt(
    card: dict, prompt: str, *, pure_scenery: bool = False
) -> str:
    name = card.get("name")
    role_type = card.get("role_type")
    if not name or (not pure_scenery and role_type not in _SCENERY_ROLE_TYPES):
        return prompt
    if role_type not in _SCENERY_ROLE_TYPES:
        role_type = "scenery"
    if prompt and not _uses_portrait_layout(prompt):
        return prompt
    current_prompt = (card.get("art_prompt") or "").strip()
    if current_prompt and not _uses_portrait_layout(current_prompt):
        return current_prompt
    return _build_scenery_prompt(name, card.get("appearance_prompt") or "", role_type)[
        0
    ]


def _normalize_card(item, *, pure_scenery: bool = False) -> dict | None:
    """单卡规范化：name 必填非空；dict 字段收敛为 dict、文本字段收敛为 str。"""
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    role_type = item.get("role_type")
    role_type = str(role_type).strip() if role_type else None
    if role_type not in _ROLE_TYPES:
        role_type = None
    if pure_scenery and role_type not in _SCENERY_ROLE_TYPES:
        role_type = "scenery"

    def _as_dict(value) -> dict:
        return dict(value) if isinstance(value, dict) else {}

    def _as_str(value) -> str | None:
        text = str(value).strip() if value is not None else ""
        return text or None

    profile = _as_dict(item.get("profile"))
    visual_profile = _as_dict(item.get("visual_profile"))
    appearance_prompt = _as_str(item.get("appearance_prompt"))
    art_prompt = _as_str(item.get("art_prompt"))
    negative_prompt = _as_str(item.get("negative_prompt"))

    entity_type = classify_entity_type(
        name, appearance_prompt or "", profile, visual_profile, role_type
    )
    if entity_type in ("building", "scenery"):
        if role_type not in _SCENERY_ROLE_TYPES:
            role_type = entity_type
        if not art_prompt or _uses_portrait_layout(art_prompt):
            art_prompt, negative_prompt, _ = _build_scenery_prompt(
                name, appearance_prompt or "", role_type
            )
    elif not art_prompt:
        art_prompt, default_neg, inferred_role = build_entity_art_prompt(
            name, appearance_prompt or "", profile, visual_profile, role_type
        )
        negative_prompt = negative_prompt or default_neg

    card = {"name": name, "role_type": role_type}
    card["profile"] = profile
    card["visual_profile"] = visual_profile
    card["appearance_prompt"] = appearance_prompt
    card["art_prompt"] = art_prompt
    card["negative_prompt"] = negative_prompt
    return card


def extract_characters_from_script(
    script_text: str, *, pure_scenery: bool = False
) -> list[dict]:
    """从剧本正文（人物小传、角色介绍或场景建筑亮点）兜底提取结构化角色/景物卡。"""
    if not script_text:
        return []

    # 1. 尝试定位人物小传 / 角色介绍 或 纯景意境下的视觉亮点与空间设计段落
    bio_section = None
    patterns = [
        r"(?:##\s*|\b)[四4][、.\s]*人物小传[\s\S]*?(?=(?:##\s*|\b)[五5][、.\s]*剧本大纲|(?:##\s*|\b)[六6][、.\s]*剧本正文|\Z)",
        r"(?:##\s*|\b)(?:人物小传|主要角色|角色设定|角色列表|出演角色)[\s\S]*?(?=(?:##\s*|\b)(?:剧本大纲|分镜大纲|分镜头大纲|剧本正文|正文)|\Z)",
    ]
    scenery_section = False
    if not pure_scenery:
        for pat in patterns:
            m = re.search(pat, script_text)
            if m:
                bio_section = m.group(0)
                break
    if bio_section is None:
        match = re.search(
            rf"(?m)^[ \t]*(?:#{{1,6}}[ \t]*)?\**(?:[四4][、. \t]*)?"
            rf"(?:{_SCENERY_HEADING})\**[ \t]*[:：]?[ \t]*\r?$"
            r"\n([\s\S]*?)(?=^[ \t]*(?:#{1,6}[ \t]*)?(?:[五六56][、. \t]*)?"
            r"(?:场景变换大纲|剧本大纲|分镜大纲|分镜正文|剧本正文|正文)|\Z)",
            script_text,
        )
        if match:
            bio_section = match[1].strip()
            scenery_section = True

    search_text = bio_section if bio_section is not None else script_text
    split_pat = r"\n(?=(?:\*{0,2}【(?:角色|景物|建筑)?\d*】|\*{0,2}【[^】\n]+】|###+\s*【?[^】\n]+】?|\d+[\.、]\s*【?[^】\n]+】?))"
    blocks = re.split(split_pat, search_text)

    characters: list[dict] = []
    seen_names: set[str] = set()

    for block in blocks:
        block = block.strip()
        if not block:
            continue
        if (
            any(
                h in block
                for h in (
                    "人物小传",
                    "主要角色",
                    "角色设定",
                    "视觉亮点与空间设计",
                    "场景变换大纲",
                )
            )
            and len(block) < 30
        ):
            continue

        first_line = block.split("\n")[0].strip("*# -")
        marker = _SCENERY_MARKER_RE.match(first_line)
        if pure_scenery and not scenery_section and not marker:
            continue
        if (scenery_section or pure_scenery) and first_line.startswith("【角色"):
            continue
        name = None
        m1 = re.search(r"【(?:角色|景物|建筑)?\d*】[·\s]*([^\s（(【】·]+)", first_line)
        if m1:
            name = m1.group(1).strip()
        else:
            m2 = re.search(r"【([^】]+)】", first_line)
            if m2:
                raw = m2.group(1).strip()
                if re.match(r"^(?:角色|景物|建筑)?\d+$", raw):
                    sub = re.search(
                        r"(?:角色|景物|建筑)?\d+[·\s]+([^\s（(【】]+)", first_line
                    )
                    if sub:
                        name = sub.group(1).strip()
                else:
                    name = re.sub(r"^(?:角色|景物|建筑)?\d+[·\s]*", "", raw).strip()
            else:
                m3 = re.search(r"^(?:\d+[\.、]\s*)?([^\s:：（(]+)", first_line)
                if m3:
                    cand = m3.group(1).strip()
                    if cand not in (
                        "四",
                        "人物小传",
                        "角色",
                        "主要角色",
                        "一",
                        "二",
                        "三",
                        "五",
                        "六",
                        "视觉亮点与空间设计",
                    ):
                        name = cand

        if not name or len(name) > 15:
            continue
        name = re.sub(r"[（(][^）)]*[）)]", "", name).strip("·:：*# ")
        if not name or name in seen_names or len(name) > 12:
            continue

        seen_names.add(name)
        lines = block.split("\n")[1:]
        profile: dict = {}
        visual_profile: dict = {}
        appearance_parts: list[str] = []

        for line in lines:
            line = line.strip("* -")
            if not line or line.startswith(
                ("#", "四、", "一、", "二、", "三、", "五、", "六、")
            ):
                continue
            if any(
                h in line
                for h in ("视觉亮点与空间设计", "空间设计", "场景设计", "人物小传")
            ):
                continue
            if "：" in line or ":" in line:
                parts = re.split(r"[：:]", line, maxsplit=1)
                k = parts[0].strip()
                v = parts[1].strip() if len(parts) > 1 else ""
                if any(
                    vk in k
                    for vk in (
                        "视觉",
                        "外貌",
                        "外观",
                        "形象",
                        "服饰",
                        "体态",
                        "样貌",
                        "空间",
                        "材质",
                        "环境",
                    )
                ):
                    visual_profile[k] = v
                    appearance_parts.append(v)
                else:
                    profile[k] = v
            elif any(
                vk in line
                for vk in (
                    "视觉",
                    "长相",
                    "身材",
                    "穿着",
                    "面容",
                    "空间",
                    "材质",
                    "建筑",
                )
            ):
                appearance_parts.append(line)

        appearance = "，".join(appearance_parts)
        idx = len(characters)
        default_role = "protagonist" if idx in (0, 1) else "supporting"
        if any(
            ant in str(profile.get("核心标签", ""))
            or ant in str(profile.get("身份背景", ""))
            for ant in ("反派", "敌对", "反角")
        ):
            default_role = "antagonist"

        if marker or scenery_section:
            scenery_role = "building" if marker and marker[1] == "建筑" else "scenery"
            art_prompt, negative_prompt, role_type = _build_scenery_prompt(
                name, appearance, scenery_role
            )
        else:
            art_prompt, negative_prompt, role_type = build_entity_art_prompt(
                name=name,
                appearance=appearance,
                profile=profile,
                visual_profile=visual_profile,
                role_type=default_role,
            )

        characters.append(
            {
                "name": name,
                "role_type": role_type,
                "profile": profile,
                "visual_profile": visual_profile,
                "appearance_prompt": appearance or f"{name}视觉特征描述",
                "art_prompt": art_prompt,
                "negative_prompt": negative_prompt,
            }
        )

    # 若未能从小传解析出角色，尝试从出场人物或正文锚点提取
    if not characters and not (pure_scenery or scenery_section):
        cast_match = re.search(r"出场人物[：:]\s*([^\n\r]+)", script_text)
        if cast_match:
            raw_cast = cast_match.group(1)
            for part in re.split(r"[,，、\s]+", raw_cast):
                m = re.search(r"(?:【角色\d+】|【)?([^\s（(【】·]+)", part)
                if m:
                    cand_name = m.group(1).strip("【】*· ")
                    cand_name = re.sub(r"[（(][^）)]*[）)]", "", cand_name).strip()
                    if (
                        cand_name
                        and cand_name not in seen_names
                        and len(cand_name) <= 10
                    ):
                        seen_names.add(cand_name)
                        art_prompt, neg_prompt, r_type = build_entity_art_prompt(
                            cand_name,
                            role_type="protagonist" if not characters else "supporting",
                        )
                        characters.append(
                            {
                                "name": cand_name,
                                "role_type": r_type,
                                "profile": {},
                                "visual_profile": {},
                                "appearance_prompt": f"{cand_name}形象特写与外观细节",
                                "art_prompt": art_prompt,
                                "negative_prompt": neg_prompt,
                            }
                        )

    if not characters:
        matches = re.findall(
            r"【(角色|景物|建筑)?\d*[·\s]+([^\s（(【】·]+)】", script_text
        )
        for marker, cand_name in matches:
            if (pure_scenery or scenery_section) and marker not in ("景物", "建筑"):
                continue
            cand_name = cand_name.strip("【】*· ")
            cand_name = re.sub(r"[（(][^）)]*[）)]", "", cand_name).strip()
            if cand_name and cand_name not in seen_names and len(cand_name) <= 10:
                seen_names.add(cand_name)
                role_type = {"建筑": "building", "景物": "scenery"}.get(marker)
                art_prompt, neg_prompt, r_type = build_entity_art_prompt(
                    cand_name,
                    role_type=role_type
                    or ("protagonist" if not characters else "supporting"),
                )
                characters.append(
                    {
                        "name": cand_name,
                        "role_type": r_type,
                        "profile": {},
                        "visual_profile": {},
                        "appearance_prompt": f"{cand_name}形象特写与外观细节",
                        "art_prompt": art_prompt,
                        "negative_prompt": neg_prompt,
                    }
                )

    return characters[:_MAX_CARDS]


# 项目角色解析：优先显式出场人物/人物小传，避免把集标题、字幕、空镜误识别为角色
_PROJECT_ROLE_LABEL_RE = re.compile(
    r"(?:出场人物|主要角色|角色列表|角色设定)\s*[：:]\s*([^\n\r]+)"
)
_PROJECT_ROLE_PREFIX_RE = re.compile(r"^(?:角色|人物)\s*\d+\s*[·．.、\-–—_\s]*")
_PROJECT_ROLE_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_PROJECT_ROLE_MARKER_RE = re.compile(
    r"【(?:角色|人物)\s*\d+\s*[·．.、\-–—_\s]*([^】\s（(]+)】"
)
_PROJECT_ROLE_SPEAKER_RE = re.compile(
    r"(?:^|\n)\s*([^\s：:（）()【】△#*\-]{2,12})(?:（[^）]*）|\([^)]*\))?\s*[：:]"
)
_PROJECT_ROLE_BIO_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,6}\s*)?\*{0,2}(?:[一二三四五六七八九十]+[、.\s]*)?"
    r"(?:人物小传|主要角色|角色设定|角色列表|出演角色)\*{0,2}\s*(?=\n|$)"
)
_PROJECT_ROLE_BODY_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,6}\s*)?\*{0,2}(?:[六6][、.\s]*)?"
    r"(?:剧本正文|分镜正文|分镜脚本)\*{0,2}"
)
_PROJECT_ROLE_INVALID = (
    "字幕",
    "空镜",
    "画面",
    "镜头",
    "关键帧",
    "场景",
    "道具",
    "出场人物",
    "主要角色",
    "人物小传",
    "小传",
    "角色介绍",
    "时间",
    "地点",
    "预估",
    "时长",
    "画外音",
    "旁白",
    "视觉",
    "空间",
    "设计",
    "大纲",
    "梗概",
    "正文",
    "卖点",
    "核心",
    "剧终",
    "纯景",
)
_PROJECT_ROLE_EMPTY_NAMES = {"无", "暂无", "没有", "空"}
_PROJECT_ROLE_SCENERY_TYPES = {"scenery", "building", "landscape"}


def _clean_project_role_name(raw: str) -> str:
    text = raw.strip().strip("*# ")
    text = text.replace("【", "").replace("】", "")
    text = _PROJECT_ROLE_PREFIX_RE.sub("", text.strip())
    text = _PROJECT_ROLE_PAREN_RE.sub("", text)
    return text.strip(" ·:：,，、;；[]【】*")


def _is_valid_project_role_name(name: str) -> bool:
    if not name or len(name) > 12 or name in _PROJECT_ROLE_EMPTY_NAMES:
        return False
    if name.startswith(("第", "△", "#")):
        return False
    if re.search(r"\d", name):
        return False
    return not any(token in name for token in _PROJECT_ROLE_INVALID)


def _project_role_payload(
    names: list[str], role_types: dict[str, str | None]
) -> list[dict]:
    return [{"name": name, "role_type": role_types.get(name)} for name in names]


def extract_project_roles(script_text: str) -> list[dict]:
    """解析项目角色名：优先出场人物/人物小传，其次角色标记与对白说话人。"""
    if not script_text:
        return []

    cards = extract_characters_from_script(script_text)
    role_types: dict[str, str | None] = {}
    for card in cards:
        name = _clean_project_role_name(str(card.get("name") or ""))
        if _is_valid_project_role_name(name):
            role_types[name] = card.get("role_type")

    names: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        name = _clean_project_role_name(raw)
        if name and name not in seen and _is_valid_project_role_name(name):
            seen.add(name)
            names.append(name)

    # 1) 人物小传/角色设定最可靠，直接取主要角色
    if _PROJECT_ROLE_BIO_RE.search(script_text):
        for card in cards:
            if card.get("role_type") in _PROJECT_ROLE_SCENERY_TYPES:
                continue
            add(str(card.get("name") or ""))
        if names:
            return _project_role_payload(names, role_types)

    # 2) 无人物小传时，读取显式出场人物/主要角色冒号行
    for match in _PROJECT_ROLE_LABEL_RE.finditer(script_text):
        for token in re.split(r"[、,，;；\s]+", match.group(1)):
            add(token)
    if names:
        return _project_role_payload(names, role_types)

    # 3) 结构化角色标记与正文对白说话人兜底
    for match in _PROJECT_ROLE_MARKER_RE.finditer(script_text):
        add(match.group(1))
    if not names:
        body_match = _PROJECT_ROLE_BODY_RE.search(script_text)
        body = script_text[body_match.start() :] if body_match else script_text
        for match in _PROJECT_ROLE_SPEAKER_RE.finditer(body):
            add(match.group(1))
    return _project_role_payload(names, role_types)


def split_dual_track(full_text: str, *, pure_scenery: bool = False) -> DualTrack:
    """剥离尾部角色卡与关键帧 JSON 块，返回双轨解析结果（永不抛异常）。"""
    full_text = full_text or ""
    begin_index = full_text.rfind(CARDS_BEGIN)
    if begin_index < 0:
        script_text = full_text.strip()
        keyframes = _extract_keyframes_from_script(script_text)
        cards = extract_characters_from_script(script_text, pure_scenery=pure_scenery)
        return DualTrack(
            script_text=script_text,
            cards=cards,
            keyframes=keyframes,
            ok=bool(cards or keyframes),
            error=None if (cards or keyframes) else "未找到结构化数据块",
        )
    script_text = full_text[:begin_index].rstrip()
    end_index = full_text.find(CARDS_END, begin_index + len(CARDS_BEGIN))
    raw = full_text[
        begin_index + len(CARDS_BEGIN) : end_index if end_index > 0 else None
    ]
    payload = _loads_tolerant(raw)
    if not isinstance(payload, dict):
        keyframes = _extract_keyframes_from_script(script_text)
        cards = extract_characters_from_script(script_text, pure_scenery=pure_scenery)
        return DualTrack(
            script_text=script_text,
            cards=cards,
            keyframes=keyframes,
            ok=bool(cards or keyframes),
            error=None if (cards or keyframes) else "结构化数据块不是合法 JSON 对象",
        )
    cards: list[dict] = []
    raw_cards = payload.get("characters")
    if isinstance(raw_cards, dict):
        raw_cards = [raw_cards]
    if not isinstance(raw_cards, list):
        raw_cards = []
    for item in raw_cards[:_MAX_CARDS]:
        card = _normalize_card(item, pure_scenery=pure_scenery)
        if card is not None:
            cards.append(card)

    # 如果 JSON 中未产出角色卡，从剧本正文兜底提取
    if not cards:
        cards = extract_characters_from_script(script_text, pure_scenery=pure_scenery)

    raw_keyframes = payload.get("keyframes")
    keyframes: list[dict] = []
    if isinstance(raw_keyframes, dict):
        raw_keyframes = [raw_keyframes]
    if isinstance(raw_keyframes, list):
        for item in raw_keyframes[:_MAX_KEYFRAMES]:
            kf = _normalize_keyframe(item)
            if kf is not None:
                keyframes.append(kf)
    # 若 JSON 中未产出关键帧或为空，从剧本正文兜底提取
    if not keyframes:
        keyframes = _extract_keyframes_from_script(script_text)

    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    error = None if (cards or keyframes) else "角色卡与关键帧数组均为空"
    return DualTrack(
        script_text=script_text,
        cards=cards,
        keyframes=keyframes,
        params=params,
        ok=bool(cards or keyframes),
        error=error,
    )
