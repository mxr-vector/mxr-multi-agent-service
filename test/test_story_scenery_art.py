import json
import unittest

from service.story.contract import (
    CARDS_BEGIN,
    CARDS_END,
    correct_scenery_art_prompt,
    extract_characters_from_script,
    split_dual_track,
)


PORTRAIT_PROMPT = "人物四视图，半身大头照，右侧全身正、侧、背三视图。"
SCENERY_PROMPT = "雨后空镜，青石泛着微光。避免人物四视图。"


class StorySceneryArtTest(unittest.TestCase):
    def test_scenery_section_does_not_assign_character_roles(self):
        script = (
            "## 四、视觉亮点与空间设计\n"
            "### 【白雾原】\n材质：湿润的岩面\n"
            "### 【建筑2】云门\n材质：砖石\n"
            "## 五、场景变换大纲\n1. 不应提取\n"
        )
        cards = extract_characters_from_script(script)
        self.assertEqual(
            [(card["name"], card["role_type"]) for card in cards],
            [("白雾原", "scenery"), ("云门", "building")],
        )
        self.assertIn("湿润的岩面", cards[0]["art_prompt"])
        for card in cards:
            self.assertIn("严禁出现任何人物", card["art_prompt"])
            self.assertNotIn("大头照", card["art_prompt"])

    def test_pure_scenery_only_falls_back_to_scene_markers(self):
        script = (
            "## 六、分镜正文\n"
            "【关键帧 1-1】[远景] 【景物1·云岫】晨雾翻涌\n"
            "【角色1·林冲】\n"
        )
        parsed = split_dual_track(script, pure_scenery=True)
        self.assertEqual([card["name"] for card in parsed.cards], ["云岫"])
        self.assertEqual(len(parsed.keyframes), 1)

    def test_pure_scenery_repairs_mislabeled_structured_card(self):
        payload = json.dumps(
            {
                "characters": [
                    {
                        "name": "白雾原",
                        "role_type": "protagonist",
                        "art_prompt": PORTRAIT_PROMPT,
                    },
                    {
                        "name": "云岫",
                        "role_type": "scenery",
                        "art_prompt": SCENERY_PROMPT,
                    },
                ]
            },
            ensure_ascii=False,
        )
        parsed = split_dual_track(
            f"{CARDS_BEGIN}\n{payload}\n{CARDS_END}", pure_scenery=True
        )
        repaired, custom = parsed.cards
        self.assertEqual(repaired["role_type"], "scenery")
        self.assertIn("景观主体：白雾原", repaired["art_prompt"])
        self.assertNotIn("大头照", repaired["art_prompt"])
        self.assertEqual(custom["art_prompt"], SCENERY_PROMPT)

    def test_legacy_retry_repairs_scenery_but_preserves_portrait(self):
        card = {
            "name": "白雾原",
            "role_type": "protagonist",
            "art_prompt": PORTRAIT_PROMPT,
        }
        self.assertEqual(
            correct_scenery_art_prompt(card, PORTRAIT_PROMPT), PORTRAIT_PROMPT
        )
        repaired = correct_scenery_art_prompt(card, PORTRAIT_PROMPT, pure_scenery=True)
        self.assertIn("景观主体：白雾原", repaired)
        self.assertNotIn("大头照", repaired)
        card.update(role_type="scenery", art_prompt=SCENERY_PROMPT)
        self.assertEqual(
            correct_scenery_art_prompt(card, PORTRAIT_PROMPT), SCENERY_PROMPT
        )
        self.assertEqual(
            correct_scenery_art_prompt(card, SCENERY_PROMPT), SCENERY_PROMPT
        )

    def test_character_bio_keeps_portrait_template(self):
        script = "## 四、人物小传\n【角色1】林冲\n外貌：面容刚毅"
        [card] = extract_characters_from_script(script)
        self.assertEqual(card["role_type"], "protagonist")
        self.assertIn("角色立绘四视图", card["art_prompt"])
