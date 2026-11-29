import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from service.story import cast_match, keyframe


class KeyframeResumeTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_missing_uses_locked_database_state(self):
        service = keyframe.KeyframeService()
        project_id, frame_id = uuid4(), uuid4()
        session = NS(execute=AsyncMock())

        @asynccontextmanager
        async def get_session():
            yield session

        for status, image in [
            ("done", "ai.webp"),
            ("draft", "upload.png"),
            ("failed", "old.webp"),
            ("archived", None),
            ("generating", None),
        ]:
            with self.subTest(status=status, image=image):
                frame = NS(
                    status=status,
                    image_file=image,
                    to_dict=lambda image=image: {"image_file": image},
                )
                repo = NS(lock_project_generation=AsyncMock(), get_for_update=AsyncMock(return_value=frame))
                with (
                    patch.object(keyframe, "get_session", get_session),
                    patch.object(keyframe, "KeyframeRepository", return_value=repo),
                    patch.object(keyframe, "GenerationTaskRepository") as tasks,
                    patch.object(
                        service,
                        "_assert_keyframe_owned",
                        AsyncMock(return_value=NS(project_id=project_id)),
                    ),
                ):
                    result = await service.generate_image(
                        NS(user_id=uuid4()), frame_id, only_missing=True
                    )
                    self.assertEqual(result, {"image_file": image, "skipped": True})
                    repo.get_for_update.assert_awaited_once_with(frame_id)
                    tasks.assert_not_called()

    async def test_late_result_cannot_replace_a_new_upload_or_task(self):
        for new_task in (False, True):
            with self.subTest(new_task=new_task):
                task_id = uuid4()
                frame = NS(
                    generation_task_id=uuid4() if new_task else task_id,
                    status="generating",
                    image_file="upload.png",
                )
                task = NS(status="generating")
                tasks = NS(
                    get=AsyncMock(return_value=task),
                    update_fields=AsyncMock(),
                    RUNNING_STATUSES={"generating"},
                )
                session = NS(commit=AsyncMock())

                @asynccontextmanager
                async def get_session(session=session):
                    yield session

                with (
                    patch.object(keyframe, "get_session", get_session),
                    patch.object(
                        keyframe,
                        "KeyframeRepository",
                        return_value=NS(get_for_update=AsyncMock(return_value=frame)),
                    ),
                    patch.object(
                        keyframe,
                        "ProjectRepository",
                        return_value=NS(get=AsyncMock(return_value=NS())),
                    ),
                    patch.object(
                        keyframe, "GenerationTaskRepository", return_value=tasks
                    ),
                    patch.object(keyframe, "generate_image", return_value=["eA=="]),
                    patch.object(keyframe, "unlink_quietly") as unlink,
                ):
                    await keyframe.KeyframeService()._run_keyframe_generation(
                        task_id, uuid4(), uuid4(), "test", None, None, [], None
                    )
                self.assertEqual(frame.image_file, "upload.png")
                self.assertEqual(frame.status, "generating" if new_task else "done")
                self.assertEqual(
                    tasks.update_fields.await_args.args[1]["status"], "cancelled"
                )
                unlink.assert_not_called()

    async def test_automatic_binding_matches_people_and_scenes_from_shot_text(self):
        person, scene, frame = uuid4(), uuid4(), uuid4()
        art = uuid4()
        bindings = [
            dict(character_id=person, aliases=["林冲"], is_scene=False, character_art_id=art),
            dict(character_id=scene, aliases=["山神庙"], is_scene=True, character_art_id=None),
        ]
        repo = NS(list_by_keyframe=AsyncMock(return_value=[]), append_for_keyframe=AsyncMock())
        with patch.object(cast_match, "KeyframeCharacterRepository", return_value=repo):
            result = await cast_match.auto_bind_keyframe_characters(
                None, frame, ["雪夜远景"], 2, 1, bindings,
                {(2, 1): "【角色1·林冲】走向【场景1·山神庙】"},
            )
        self.assertEqual(result, (1, 1))
        repo.append_for_keyframe.assert_awaited_once_with(
            frame,
            [
                dict(character_id=person, character_art_id=art, role=None),
                dict(character_id=scene, character_art_id=None, role="background"),
            ],
            0,
        )

    async def test_scene_binding_appends_without_changing_manual_character(self):
        person, scenery, other, art, frame = (uuid4() for _ in range(5))
        bindings = [
            {
                "character_id": person,
                "aliases": ["林冲"],
                "is_scene": False,
                "character_art_id": None,
            },
            {
                "character_id": other,
                "aliases": ["鲁智深"],
                "is_scene": False,
                "character_art_id": None,
            },
            {
                "character_id": scenery,
                "aliases": ["塔"],
                "is_scene": True,
                "character_art_id": art,
            },
        ]
        manual = NS(
            character_id=person,
            sequence=3,
            character_prompt="保留",
            character_art_id=uuid4(),
        )
        repo = NS(
            list_by_keyframe=AsyncMock(return_value=[manual]),
            append_for_keyframe=AsyncMock(),
        )
        with patch.object(cast_match, "KeyframeCharacterRepository", return_value=repo):
            actual = await cast_match.auto_bind_keyframe_characters(
                None, frame, ["鲁智深"], 2, 1, bindings, {(2, 1): "【建筑1·塔】"}
            )
            self.assertEqual(actual, (0, 1))
            repo.append_for_keyframe.assert_awaited_once_with(
                frame,
                [
                    {
                        "character_id": scenery,
                        "character_art_id": art,
                        "role": "background",
                    }
                ],
                4,
            )
            repo.list_by_keyframe.return_value.append(
                NS(character_id=scenery, sequence=4)
            )
            self.assertEqual(
                await cast_match.auto_bind_keyframe_characters(
                    None, frame, ["【建筑1·塔】"], None, None, bindings, {}
                ),
                (0, 0),
            )
        self.assertEqual(manual.character_prompt, "保留")
