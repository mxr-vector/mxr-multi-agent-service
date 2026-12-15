from sqlalchemy import func, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import ExecutableDDLElement
from sqlalchemy.sql import Select

from entity.story.project import (
    StoryKeyframe,
    StoryProject,
    StoryProjectAsset,
    StoryScript,
)
from entity.story.video import StoryVideo


class CreateStoryView(ExecutableDDLElement):
    def __init__(self, name: str, query: Select) -> None:
        self.name = name
        self.query = query


@compiles(CreateStoryView, "postgresql")
def compile_create_story_view(element, compiler, **kwargs) -> str:
    schema = compiler.preparer.quote_schema(STORY_SCHEMA)
    name = compiler.preparer.quote(element.name)
    query = compiler.sql_compiler.process(element.query, literal_binds=True)
    return f"CREATE OR REPLACE VIEW {schema}.{name} AS {query}"


project = StoryProject.__table__
script = StoryScript.__table__
assets = StoryProjectAsset.__table__
keyframes = StoryKeyframe.__table__
videos = StoryVideo.__table__
STORY_SCHEMA = project.schema

script_counts = (
    select(script.c.project_id, func.count().label("script_count"))
    .group_by(script.c.project_id)
    .subquery()
)
asset_counts = (
    select(
        assets.c.project_id,
        func.count()
        .filter(assets.c.asset_type == "character")
        .label("character_count"),
        func.count().filter(assets.c.asset_type == "character_art").label("art_count"),
    )
    .group_by(assets.c.project_id)
    .subquery()
)
keyframe_counts = (
    select(keyframes.c.project_id, func.count().label("keyframe_count"))
    .where(keyframes.c.status != "archived")
    .group_by(keyframes.c.project_id)
    .subquery()
)
video_counts = (
    select(videos.c.project_id, func.count().label("video_count"))
    .group_by(videos.c.project_id)
    .subquery()
)

STORY_VIEWS = (
    CreateStoryView(
        "story_project_export_source",
        select(
            project.c.id.label("project_id"),
            project.c.title.label("project_title"),
            project.c.description.label("project_description"),
            script.c.id.label("script_id"),
            script.c.version.label("script_version"),
            script.c.title.label("script_title"),
            script.c.content.label("script_content"),
        ).select_from(
            project.outerjoin(
                script,
                (script.c.project_id == project.c.id) & script.c.is_current,
            )
        ),
    ),
    CreateStoryView(
        "story_project_asset_stats",
        select(
            project.c.id.label("project_id"),
            func.coalesce(script_counts.c.script_count, 0).label("script_count"),
            func.coalesce(asset_counts.c.character_count, 0).label("character_count"),
            func.coalesce(asset_counts.c.art_count, 0).label("art_count"),
            func.coalesce(keyframe_counts.c.keyframe_count, 0).label("keyframe_count"),
            func.coalesce(video_counts.c.video_count, 0).label("video_count"),
        ).select_from(
            project.outerjoin(script_counts, script_counts.c.project_id == project.c.id)
            .outerjoin(asset_counts, asset_counts.c.project_id == project.c.id)
            .outerjoin(keyframe_counts, keyframe_counts.c.project_id == project.c.id)
            .outerjoin(video_counts, video_counts.c.project_id == project.c.id)
        ),
    ),
)
