"""写外部账号、写 115、跑外来代码的接口, 脚本要带用户同意 (Q502)."""

import pytest
from httpx2 import AsyncClient

from amane.api.human_only import REFUSAL


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("path", ["downloads", "cloud115/repack/start", "transcode/upload", "plugins"])
async def test_a_script_without_the_users_words_is_refused(client: AsyncClient, path: str) -> None:
    """(Q502) 只报名字、不带原话: 加入下载、重新打包、上传、装插件都回 403."""
    for name in ("Origin", "Cookie", "x-amane-ui-token"):  # 去掉界面身份
        client.headers.pop(name, None)

    resp = await client.post(path, json={}, headers={"X-Amane-Operator": "sync-script"})

    assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL, resp.text
