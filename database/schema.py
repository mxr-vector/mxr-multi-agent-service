from sqlalchemy import func, select
from sqlalchemy.schema import CreateSchema

from database.postgre_client import get_async_engine
from entity.base import Base
from entity.draw import diagram as _draw_entities
from entity.rag import chat as _rag_chat_entities
from entity.rag import chunks as _rag_chunk_entities
from entity.rag import document as _rag_document_entities
from entity.rag import folder as _rag_folder_entities
from entity.rag import knowledge_base as _rag_knowledge_base_entities
from entity.story import character as _story_character_entities
from entity.story import project as _story_project_entities
from entity.story import session as _story_session_entities
from entity.story import video as _story_video_entities
from entity.story import video_generation as _story_video_generation_entities
from entity.story.views import STORY_VIEWS
from entity.system import config as _system_config_entities
from entity.system import dept as _system_dept_entities
from entity.system import dict as _system_dict_entities
from entity.system import menu as _system_menu_entities
from entity.system import model_config as _system_model_config_entities
from entity.system import role as _system_role_entities
from entity.system import role_menu as _system_role_menu_entities
from entity.system import user as _system_user_entities
from entity.system import user_role as _system_user_role_entities

_ENTITY_MODULES = (
    _draw_entities,
    _rag_chat_entities,
    _rag_chunk_entities,
    _rag_document_entities,
    _rag_folder_entities,
    _rag_knowledge_base_entities,
    _story_character_entities,
    _story_project_entities,
    _story_session_entities,
    _story_video_entities,
    _story_video_generation_entities,
    _system_config_entities,
    _system_dept_entities,
    _system_dict_entities,
    _system_menu_entities,
    _system_model_config_entities,
    _system_role_entities,
    _system_role_menu_entities,
    _system_user_entities,
    _system_user_role_entities,
)


async def create_business_schema() -> None:
    schemas = {table.schema for table in Base.metadata.tables.values() if table.schema}
    async with get_async_engine().begin() as connection:
        # 串行执行多实例启动时的结构检查与创建。
        lock = func.pg_advisory_xact_lock(
            func.hashtext("multi-agent-service:create-business-schema")
        )
        await connection.execute(select(lock))
        for schema in sorted(schemas):
            await connection.execute(CreateSchema(schema, if_not_exists=True))
        await connection.run_sync(Base.metadata.create_all)
        for view in STORY_VIEWS:
            await connection.execute(view)
