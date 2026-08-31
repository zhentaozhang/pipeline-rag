"""app/rag/graph_renderer.py 测试。

这个模块此前覆盖率 0%（只在 `app/executors/graph.py` 里函数内 import），但它是
GRAPH_ONLY / GRAPH_THEN_EVIDENCE 两条图谱回答路径的唯一文本出口——渲染错了用户
直接看到错答案。所有分支都要覆盖。
"""

from __future__ import annotations

import pytest

from app.rag.graph.models import GraphItem, GraphQueryResult, GraphSection
from app.rag.graph_renderer import GraphAnswerRenderer


def _section(title: str = "第三章", **kwargs) -> GraphSection:
    return GraphSection(nodeId=1, documentId=1, title=title, **kwargs)


def _item(index: int | None, text: str | None) -> GraphItem:
    return GraphItem(nodeId=2, documentId=1, itemIndex=index, contentText=text)


@pytest.fixture
def renderer() -> GraphAnswerRenderer:
    return GraphAnswerRenderer()


class TestRenderGraphAnswerRouting:
    def test_empty_when_no_result(self, renderer):
        assert renderer.render_graph_answer("GRAPH_ONLY", None) == ""

    def test_empty_when_no_target_section(self, renderer):
        assert renderer.render_graph_answer("GRAPH_ONLY", GraphQueryResult()) == ""

    def test_graph_then_evidence_mode(self, renderer):
        result = GraphQueryResult(
            targetSection=_section("安装"),
            targetItem=_item(3, "插入光盘"),
        )
        out = renderer.render_graph_answer("GRAPH_THEN_EVIDENCE", result)
        assert "安装" in out
        assert "第3步" in out

    def test_graph_only_mode_is_default(self, renderer):
        result = GraphQueryResult(targetSection=_section("安装"))
        assert "安装" in renderer.render_graph_answer("OTHER", result)


class TestGraphOnly:
    def test_returns_title_when_nothing_special(self, renderer):
        result = GraphQueryResult(targetSection=_section("附录 A"))
        assert renderer.render_graph_answer("GRAPH_ONLY", result) == "附录 A"

    def test_adjacency_by_navigation_action(self, renderer):
        result = GraphQueryResult(
            targetSection=_section("第二节"),
            previousSibling=_section("第一节"),
            nextSibling=_section("第三节"),
            parentSection=_section("第二章"),
        )
        out = renderer.render_graph_answer(
            "GRAPH_ONLY", result, navigation_action="SECTION_ADJACENCY_LOOKUP"
        )
        assert "第二节" in out
        assert "第一节" in out
        assert "第三节" in out
        assert "第二章" in out

    @pytest.mark.parametrize(
        "question", ["上一节是什么", "下一节讲什么", "前一节", "后一节", "它属于哪个章节"]
    )
    def test_adjacency_detected_from_question(self, renderer, question):
        result = GraphQueryResult(targetSection=_section("目标"))
        out = renderer.render_graph_answer("GRAPH_ONLY", result, question=question)
        assert "上一节" in out and "下一节" in out

    @pytest.mark.parametrize(
        "question", ["包含哪些章节", "都包含哪些章节", "有哪些小节", "有哪些章节"]
    )
    def test_children_detected_from_question(self, renderer, question):
        result = GraphQueryResult(
            targetSection=_section("总则"),
            children=[_section("1.1"), _section("1.2")],
        )
        out = renderer.render_graph_answer("GRAPH_ONLY", result, question=question)
        assert "1.1" in out
        assert "1.2" in out

    def test_children_rendered_even_without_question(self, renderer):
        result = GraphQueryResult(targetSection=_section("总则"), children=[_section("1.1")])
        assert "1.1" in renderer.render_graph_answer("GRAPH_ONLY", result)


class TestGraphThenEvidence:
    def test_target_item_takes_priority(self, renderer):
        result = GraphQueryResult(
            targetSection=_section("安装"),
            targetItem=_item(2, "拧紧螺丝"),
            matchedItems=[_item(1, "拆箱")],
            sections=[_section("安装")],
        )
        out = renderer.render_graph_answer("GRAPH_THEN_EVIDENCE", result)
        assert "第2步" in out
        assert "拧紧螺丝" in out
        assert "拆箱" not in out, "有 target_item 时不应一并列出 matched_items"

    def test_matched_items_listed(self, renderer):
        result = GraphQueryResult(
            targetSection=_section("安装"),
            matchedItems=[_item(1, "拆箱"), _item(2, "接线")],
        )
        out = renderer.render_graph_answer("GRAPH_THEN_EVIDENCE", result)
        assert "命中了以下步骤" in out
        assert "拆箱" in out and "接线" in out

    def test_falls_back_to_section_content(self, renderer):
        result = GraphQueryResult(targetSection=_section("注意", contentText="  请断电操作  "))
        out = renderer.render_graph_answer("GRAPH_THEN_EVIDENCE", result)
        assert "请断电操作" in out
        assert "  " not in out.split("\n")[-1]

    def test_falls_back_to_title_when_content_blank(self, renderer):
        result = GraphQueryResult(targetSection=_section("空章节", contentText="   "))
        assert renderer.render_graph_answer("GRAPH_THEN_EVIDENCE", result) == "空章节"


class TestRenderAdjacency:
    def test_with_all_siblings(self, renderer):
        out = renderer.render_adjacency(
            _section("中间"), _section("上"), _section("下"), _section("父")
        )
        assert '目标章节是："中间"' in out
        assert '它属于："父"' in out
        assert "上一节：" in out and "下一节：" in out

    def test_without_siblings(self, renderer):
        out = renderer.render_adjacency(_section("孤立"))
        assert out.count("未找到相邻章节") == 2

    def test_without_parent_omits_line(self, renderer):
        out = renderer.render_adjacency(_section("A"), _section("B"), _section("C"))
        assert "它属于" not in out


class TestRenderChildren:
    def test_lists_children(self, renderer):
        out = renderer.render_children(_section("总则"), [_section("1.1"), _section("1.2")])
        assert "- 1.1" in out
        assert "- 1.2" in out

    @pytest.mark.parametrize("children", [None, []])
    def test_reports_no_children(self, renderer, children):
        out = renderer.render_children(_section("总则"), children)
        assert "未找到直接子章节" in out


class TestFormatItem:
    def test_indexed_item(self, renderer):
        assert renderer._format_item(_item(4, "内容")) == "第4步：内容"

    def test_unindexed_item(self, renderer):
        assert renderer._format_item(_item(None, "内容")) == "内容"

    def test_falls_back_to_title(self, renderer):
        item = GraphItem(nodeId=1, documentId=1, title="标题")
        assert renderer._format_item(item) == "标题"

    @pytest.mark.parametrize("value", [None, GraphItem(nodeId=1, documentId=1)])
    def test_empty(self, renderer, value):
        assert renderer._format_item(value) == ""


class TestFormatSectionOrFallback:
    def test_none(self, renderer):
        assert renderer._format_section_or_fallback(None) == "未找到相邻章节"

    def test_section(self, renderer):
        assert renderer._format_section_or_fallback(_section("X")) == '"X"'


class TestDisplayTitle:
    def test_prefers_section_path(self):
        section = GraphSection(nodeId=1, documentId=1, title="T", sectionPath=" A > B ")
        assert section.display_title() == "A > B"

    def test_combines_code_and_title(self):
        section = GraphSection(nodeId=1, documentId=1, title="范围", nodeCode="1.1")
        assert section.display_title() == "1.1 范围"

    def test_title_only(self):
        assert GraphSection(nodeId=1, documentId=1, title="T").display_title() == "T"

    def test_empty(self):
        assert GraphSection(nodeId=1, documentId=1).display_title() == ""
