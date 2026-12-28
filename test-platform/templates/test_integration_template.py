"""集成测试模板 (跨 2 个以上模块, 真实走数据库 + Service + 中间件)

复制成 backend/tests/integration/test_<链路>.py, 把 Xxx / xxx 换成真实名字。
    python test-platform/scripts/generate_case_template.py --module xxx_flow --type integration

约定:
- 数据用 fixture 或正式的服务入口准备 (例如 DocumentService.ingest_text), 不手写 chunks 行
- 按 Given / When / Then 写; 既断言返回值, 也断言副作用 (数据库里的行、Redis 里的 key)
- 外部依赖 (LLM、embedding API、Celery、Redis) 由 fixture 替换: mock_llm_provider / redis_backend / mock_celery_module
"""

from __future__ import annotations


class TestXxxFlow:
    """链路: 创建知识库 → 上传文档 → 检索得到它"""

    async def test_uploaded_document_is_found_by_search(self, api_client, db_session, test_user, test_kb):
        from app.services.document_service import DocumentService

        # Given — 通过正式入口准备数据 (test_kb 属于 test_user)
        document = await DocumentService(db_session).ingest_text(
            test_kb.id, "refund.txt", "Refund policy: returns within thirty days."
        )
        assert document is not None and document.status == "processed"

        # When — 走接口
        r = await api_client.post(
            "/api/v1/retrieval/search/%d" % test_kb.id,
            json={"query_text": "What is the refund policy?", "top_k": 5},
            headers=test_user.auth_headers,
        )

        # Then — 返回值 + 副作用
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert [hit["document_filename"] for hit in data["items"]] == ["refund.txt"]
        assert data["items"][0]["content_preview"].startswith("Refund policy")

    async def test_details_come_back_with_the_owner(self, api_client, test_user, test_kb):
        r = await api_client.get("/api/v1/knowledge-bases/%d" % test_kb.id, headers=test_user.auth_headers)
        assert r.status_code == 200, r.text
        assert r.json()["data"]["id"] == test_kb.id
        assert r.json()["data"]["user_id"] == test_user.id
