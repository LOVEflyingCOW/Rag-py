"""PHASE7-P1 · Allure 集成 smoke 测试（验证 allure_steps / allure_attach_json fixture 通用可用）

跑 1 次（≤ 1s）确认：
  1) allure-pytest 已安装
  2) allure_steps fixture 能正常工作
  3) allure_attach_json fixture 能附加 JSON

手动查看报告：
  allure serve reports/allure-results
"""

import pytest


@pytest.mark.asyncio
async def test_allure_steps_fixture_works(allure_steps):
    """验证 allure_steps 上下文管理器正常工作。"""
    with allure_steps("step1: init"):
        x = 1
    with allure_steps("step2: compute"):
        y = x + 1
    assert y == 2


@pytest.mark.asyncio
async def test_allure_attach_json_works(allure_attach_json):
    """验证 allure_attach_json 能附加 JSON 数据到报告。"""
    allure_attach_json("sample_payload", {"user": "test", "kb_id": 123, "ok": True})
    allure_attach_json("sample_list", [1, 2, 3])
    assert True
