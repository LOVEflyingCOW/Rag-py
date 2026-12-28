"""单元测试模板 (只测一个函数 / 类, 不跨模块)

复制成 backend/tests/unit/test_<被测模块>.py, 把 Xxx / xxx 换成真实名字。
    python test-platform/scripts/generate_case_template.py --module xxx_service --type unit

约定:
- 纯函数 / 纯逻辑: 直接调用, 不碰数据库和网络
- 每个函数至少覆盖三条腿: 正向 / 异常输入 / 边界值 (0、空、超长)
- 断言的是被测对象的行为, 不是替身自己的行为 (假的 Redis、假的 LLM 不需要单测)
- 用到的外部依赖由 fixture 替换, 不在用例里手写 engine / session / 假 Redis
"""

from __future__ import annotations

import pytest

from app.services.xxx import XxxStrategy  # TODO: 换成真实的被测对象


class TestXxx:
    """被测对象: XxxStrategy.split"""

    # --- 正向 ---
    def test_splits_into_ordered_pieces(self):
        pieces = XxxStrategy.split("第一句。第二句。", size=10)
        assert [piece.index for piece in pieces] == [0, 1]
        assert "".join(piece.content for piece in pieces) == "第一句。第二句。"  # 不丢字

    # --- 异常输入 ---
    @pytest.mark.parametrize("text", ["", "   ", "\n\n"])
    def test_empty_input_gives_no_pieces(self, text):
        assert XxxStrategy.split(text, size=10) == []

    def test_invalid_size_is_rejected(self):
        with pytest.raises(ValueError, match="size"):
            XxxStrategy.split("文本", size=0)

    # --- 边界 ---
    @pytest.mark.parametrize(
        "size, expected_count",
        [(5, 3), (10, 2), (1000, 1)],  # TODO: 按被测对象的实际规则填
    )
    def test_piece_count_follows_the_size(self, size, expected_count):
        assert len(XxxStrategy.split("一二三四五六七八九十", size=size)) == expected_count

    def test_very_long_input_terminates(self):
        """超长输入不会卡死, 也不会丢内容"""
        text = "字" * 100_000
        pieces = XxxStrategy.split(text, size=500)
        assert sum(len(piece.content) for piece in pieces) >= len(text)
