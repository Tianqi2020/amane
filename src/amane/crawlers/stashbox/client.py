"""stash-box GraphQL 客户端 (JAVStash / StashDB 共用).

站点规则: User-Agent 为 ``amane/<版本> (user: <用户名>)``; 只许 ``queryScenes`` / ``queryPerformers``;
每分钟不超过 60 次. 限速由 ``HttpClient`` 按主机承担 (站点默认见 ``config/manager.py``), 本类不另计数.
"""

import structlog
from pydantic import ValidationError

from ...connections.log import KEY_OK, TRIGGER_REQUEST, connection_log, note_key_failure
from ...net.errors import FailureReason, SourceError, parse_detail
from ...version import get_version
from ..http import HttpClient
from .guard import validate_query
from .models import GraphQLError, PerformersEnvelope, PerformersPage, ScenesEnvelope, ScenesPage

PERFORMER_FIELDS = """
  id name disambiguation aliases gender birth_date death_date country ethnicity height
  cup_size band_size waist_size hip_size breast_type career_start_year career_end_year
  deleted merged_into_id scene_count
  urls { url site { name } }
  images { url width height }
"""

# 场景里的出演者只取映射用得到的字段, 完整档案由演员来源按需查询.
_APPEARANCE_PERFORMER_FIELDS = "id name gender deleted merged_into_id"

SCENES_QUERY = f"""
query Q($input: SceneQueryInput!) {{
  queryScenes(input: $input) {{
    count
    scenes {{
      id title code release_date date duration director deleted
      studio {{ id name parent {{ name }} }}
      tags {{ name }}
      performers {{ as performer {{ {_APPEARANCE_PERFORMER_FIELDS} }} }}
      fingerprints {{ hash algorithm duration submissions }}
    }}
  }}
}}"""

PERFORMERS_QUERY = f"""
query Q($input: PerformerQueryInput!) {{
  queryPerformers(input: $input) {{
    count
    performers {{ {PERFORMER_FIELDS} }}
  }}
}}"""


def user_agent(user: str) -> str:
    """站点规则要求的 User-Agent 拼写."""
    return f"amane/{get_version()} (user: {user})"


class StashBoxClient:
    """单个 stash-box 站点的查询入口; 不在构造时校验凭据, 缺凭据由调用方在发请求前判定."""

    def __init__(self, client: HttpClient, *, endpoint: str, api_key: str, user: str, site: str) -> None:
        self._client = client
        self._endpoint = endpoint
        self._site = site
        self._headers = {
            "ApiKey": api_key,
            "User-Agent": user_agent(user),
            "Accept": "application/json",
        }
        self._logger = structlog.get_logger(f"amane.crawlers.stashbox.{site}")

    async def execute(self, query: str, variables: dict[str, object]) -> object:
        """校验后发出 GraphQL 请求, 返回原始 JSON; 校验不通过抛 ``StashBoxQueryRejected``, 此时没有任何请求发出."""
        validate_query(query)
        try:
            payload = await self._client.post_json(
                self._endpoint, json={"query": query, "variables": variables}, headers=self._headers
            )
        except SourceError as exc:
            note_key_failure(self._site, exc)
            raise
        return payload

    async def query_scenes(self, scene_input: dict[str, object]) -> ScenesPage:
        """(fork, Q374) 应答含 GraphQL errors 或结构不符时记 warning 并抛 ``SourceError``: 接口出错不是「站内没有」."""
        payload = await self.execute(SCENES_QUERY, {"input": scene_input})
        try:
            envelope = ScenesEnvelope.model_validate(payload)
        except ValidationError as exc:
            self._logger.warning("scenes response unreadable", detail=parse_detail(exc))
            raise SourceError(FailureReason.PARSE_ERROR, detail="scenes response unreadable") from None
        if envelope.errors or envelope.data is None:
            raise self._graphql_failure("queryScenes", envelope.errors)
        connection_log().observe(self._site, TRIGGER_REQUEST, KEY_OK)  # 状态页: 密钥被接受
        return envelope.data.queryScenes

    async def query_performers(self, performer_input: dict[str, object]) -> PerformersPage:
        payload = await self.execute(PERFORMERS_QUERY, {"input": performer_input})
        try:
            envelope = PerformersEnvelope.model_validate(payload)
        except ValidationError as exc:
            self._logger.warning("performers response unreadable", detail=parse_detail(exc))
            raise SourceError(FailureReason.PARSE_ERROR, detail="performers response unreadable") from None
        if envelope.errors or envelope.data is None:
            raise self._graphql_failure("queryPerformers", envelope.errors)
        connection_log().observe(self._site, TRIGGER_REQUEST, KEY_OK)  # 状态页: 密钥被接受
        return envelope.data.queryPerformers

    def _graphql_failure(self, root: str, errors: list[GraphQLError]) -> SourceError:
        messages = "; ".join(error.message for error in errors) or "no data"
        self._logger.warning("graphql errors", root=root, messages=messages)
        return SourceError(FailureReason.API_ERROR, detail=f"{root}: graphql errors")
