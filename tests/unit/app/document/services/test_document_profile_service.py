"""文档画像服务（启发式推断 + 落库）。

补测动机（第四轮 P1）：`app/manage/service/document_profile_service.py` 206 行 0% 覆盖。
它是文档入库后"能不能被检索到合适章节"的第一道推断，纯规则、无外部依赖，
却完全没有测试——改动其中任一关键词分支都不会被任何门禁发现。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.db.models.document import Document, DocumentProfile
from app.document.services import document_profile_service as svc
from tests.fakes import FakeResult, FakeSession


class _FakeDb(FakeSession):
    """按语义注入 Document / DocumentProfile：被测服务只发两条查询（get_by_doc_id 走 db.scalar，
    profile 查询走 db.execute）。"""

    def __init__(self, *, document=None, profile=None) -> None:
        super().__init__()
        self._document = document
        self._profile = profile

    async def scalar(self, stmt):  # type: ignore[override]
        return self._document

    async def execute(self, stmt):  # type: ignore[override]
        self.executed.append(stmt)
        return FakeResult(row=self._profile)


DOC_UUID = "0192f0c8-7f0a-7d3b-9f39-5a1f0d5c1e77"


def _doc(**overrides: Any) -> Document:
    base: dict[str, Any] = {
        "id": 100,
        "doc_id": DOC_UUID,
        "document_name": "员工手册",
        "original_file_name": "员工手册.pdf",
        "file_type": 1,
    }
    base.update(overrides)
    return Document(**base)


class TestGenerateProfile:
    async def test_document_not_found_is_noop(self):
        db = _FakeDb(document=None)
        await svc.generate_profile(db, DOC_UUID, "# 标题\n正文")
        assert db.added == []
        assert db.commits == 0

    async def test_creates_profile_row_when_absent(self):
        doc = _doc()
        db = _FakeDb(document=doc)
        await svc.generate_profile(db, DOC_UUID, "# 第8条 请假\n可以请事假。")

        profiles = [o for o in db.added if isinstance(o, DocumentProfile)]
        assert len(profiles) == 1
        profile = profiles[0]
        assert profile.document_id == doc.id
        assert profile.profile_version == 1
        assert profile.profile_status == svc.PROFILE_STATUS_SUCCESS
        assert profile.profile_source == "auto"
        assert profile.error_msg is None
        assert db.commits == 1

    async def test_increments_version_when_present(self):
        """重复生成（重新解析 / 人工重生）必须递增版本而不是覆盖成 1"""
        doc = _doc()
        existing = DocumentProfile(id=1, document_id=doc.id, profile_version=3)
        db = _FakeDb(document=doc, profile=existing)
        await svc.generate_profile(db, DOC_UUID, "# 第8条 请假\n正文")
        assert existing.profile_version == 4

    async def test_writes_json_columns(self):
        doc = _doc()
        db = _FakeDb(document=doc)
        await svc.generate_profile(db, DOC_UUID, "# 第8条 请假\n可以请事假。")
        profile = next(o for o in db.added if isinstance(o, DocumentProfile))
        assert isinstance(json.loads(profile.core_topics), list)
        assert isinstance(json.loads(profile.example_questions), list)
        assert json.loads(profile.core_topics)

    async def test_backfills_document_metadata_only_when_empty(self):
        doc = _doc()
        db = _FakeDb(document=doc)
        await svc.generate_profile(db, DOC_UUID, "安装部署 默认密码")
        assert doc.knowledge_scope_code == "deployment"
        assert doc.knowledge_scope_name == "安装部署"
        assert doc.business_category
        assert doc.document_tags

    async def test_does_not_overwrite_existing_metadata(self):
        """人工标注过的分类不能被自动推断覆盖"""
        doc = _doc(
            knowledge_scope_code="manual_set",
            knowledge_scope_name="人工设定",
            business_category="人工分类",
            document_tags="人工标签",
        )
        db = _FakeDb(document=doc)
        await svc.generate_profile(db, DOC_UUID, "安装部署 默认密码")
        assert doc.knowledge_scope_code == "manual_set"
        assert doc.knowledge_scope_name == "人工设定"
        assert doc.business_category == "人工分类"
        assert doc.document_tags == "人工标签"

    async def test_graph_flags_follow_structure(self):
        doc = _doc()
        db = _FakeDb(document=doc)
        await svc.generate_profile(db, DOC_UUID, "# 第一章 总则\n1. 条目一\n# 第二章 范围\n")
        profile = next(o for o in db.added if isinstance(o, DocumentProfile))
        assert profile.supports_graph_outline == 1  # 两个章节标题
        assert profile.supports_item_lookup == 1  # 有 "1. " 列表项
        assert profile.graph_friendly == 1
        assert profile.supports_graph_assist == 1


class TestSectionTitles:
    def test_markdown_and_chinese_headings(self):
        text = "# 总则\n## 适用范围\n第8条 请假类型\n第9条 加班\n"
        titles = svc._extract_section_titles(text)
        assert "总则" in titles
        assert "适用范围" in titles
        assert any("请假类型" in t for t in titles)

    def test_strips_section_code_prefix(self):
        titles = svc._extract_section_titles("第8条 请假类型\n")
        assert titles == ["请假类型"]

    def test_dedupes_and_caps_at_eight(self):
        text = "\n".join(f"# 章节{i}" for i in range(20)) + "\n# 章节0\n"
        titles = svc._extract_section_titles(text)
        assert len(titles) == 8
        assert len(set(titles)) == 8

    def test_skips_overlong_titles(self):
        long_title = "# " + "很" * 200
        assert svc._extract_section_titles(long_title) == []

    def test_empty_input(self):
        assert svc._extract_section_titles("") == []


class TestItemLookup:
    @pytest.mark.parametrize("text", ["1. 第一步", "1、第一步", "1) 第一步", "第3步 执行"])
    def test_detects_numbered_items(self, text):
        assert svc._check_supports_item_lookup(text) is True

    def test_plain_prose_is_false(self):
        assert svc._check_supports_item_lookup("这是一段普通说明文字。") is False

    def test_empty_is_false(self):
        assert svc._check_supports_item_lookup("") is False


class TestDocumentType:
    def _infer(self, doc: Document, text: str) -> str:
        return svc._infer_document_type(
            doc,
            text,
            svc._extract_section_titles(text),
            svc._check_supports_item_lookup(text),
        )

    def test_faq(self):
        assert self._infer(_doc(), "常见问题 FAQ") == "faq"

    def test_troubleshooting(self):
        assert self._infer(_doc(), "故障排查检查顺序") == "troubleshooting"

    def test_rule(self):
        assert self._infer(_doc(), "本制度规定相关规则") == "rule"

    def test_spec(self):
        assert self._infer(_doc(), "技术规格与参数") == "spec"

    def test_manual_by_item_lookup(self):
        assert self._infer(_doc(), "1. 打开面板\n2. 点击开始") == "manual"

    def test_manual_by_keyword(self):
        assert self._infer(_doc(), "本手册介绍部署指南") == "manual"

    def test_default_intro(self):
        # 文件名里带"手册/指南/部署"会被判成 manual，这里用中性文件名
        doc = _doc(document_name="说明文档", original_file_name="说明文档.txt")
        assert self._infer(doc, "一段说明") == "intro"

    def test_document_name_participates(self):
        """类型判定不只看正文：文件名里的 "FAQ" 也算"""
        assert self._infer(_doc(document_name="产品FAQ"), "一段说明") == "faq"


class TestKnowledgeScope:
    def test_operation_rule(self):
        code = svc._infer_knowledge_scope_code(_doc(), [], "上线观察 值班规则")
        assert code == "operation_rule"

    def test_robot_strategy(self):
        code = svc._infer_knowledge_scope_code(_doc(), [], "机器人 意图识别")
        assert code == "robot_strategy"

    def test_deployment(self):
        assert svc._infer_knowledge_scope_code(_doc(), [], "安装 默认密码") == "deployment"

    def test_troubleshooting(self):
        assert svc._infer_knowledge_scope_code(_doc(), [], "排查 异常") == "troubleshooting"

    def test_product(self):
        assert svc._infer_knowledge_scope_code(_doc(), [], "产品简介 核心特性") == "product"

    def test_fallback_general(self):
        assert svc._infer_knowledge_scope_code(_doc(), [], "随便一段") == "general_document"

    @pytest.mark.parametrize(
        "code,name",
        [
            ("operation_rule", "运营规则"),
            ("robot_strategy", "机器人策略"),
            ("deployment", "安装部署"),
            ("troubleshooting", "故障排查"),
            ("product", "产品资料"),
            ("general_document", "通用文档"),
            ("", "通用文档"),
        ],
    )
    def test_scope_name_mapping(self, code, name):
        assert svc._infer_knowledge_scope_name(code) == name


class TestBusinessCategory:
    @pytest.mark.parametrize(
        "doc_type,text,expected",
        [
            ("troubleshooting", "", "故障排查"),
            ("rule", "", "规则"),
            ("spec", "", "规格说明"),
            ("manual", "操作步骤", "操作手册"),
            ("manual", "无关键词", "手册"),
            ("intro", "", "介绍"),
        ],
    )
    def test_mapping(self, doc_type, text, expected):
        assert svc._infer_business_category(doc_type, text) == expected


class TestDocumentTags:
    def test_merges_existing_tags_first(self):
        doc = _doc(document_tags="已有A, 已有B")
        tags = svc._build_document_tags(doc, "deployment", "manual", ["主题1"])
        assert tags.startswith("已有A,已有B")
        assert "deployment" in tags

    def test_dedupes_across_sources(self):
        doc = _doc(document_tags="deployment")
        tags = svc._build_document_tags(doc, "deployment", "manual", ["manual"]).split(",")
        assert tags.count("deployment") == 1
        assert tags.count("manual") == 1

    def test_caps_at_eight(self):
        doc = _doc(document_tags=",".join(f"t{i}" for i in range(20)))
        tags = svc._build_document_tags(doc, "deployment", "manual", []).split(",")
        assert len(tags) == 8


class TestSummaryAndTopics:
    def test_summary_mentions_name_and_sections(self):
        summary = svc._build_summary(_doc(), ["总则", "请假"], "正文内容")
        assert "员工手册" in summary
        assert "总则" in summary

    def test_summary_truncates_excerpt(self):
        summary = svc._build_summary(_doc(), [], "字" * 400)
        assert len(summary) < 400

    def test_summary_handles_unnamed_document(self):
        doc = _doc(document_name="", original_file_name="")
        assert "未命名文档" in svc._build_summary(doc, [], "")

    def test_topics_include_stripped_document_name(self):
        topics = svc._build_core_topics(_doc(document_name="员工手册"), ["第8条 请假"])
        assert "请假" in topics
        assert "员工手册" in topics

    def test_topics_cap_at_six(self):
        topics = svc._build_core_topics(_doc(), [f"章节{i}" for i in range(10)])
        assert len(topics) <= 6


class TestExampleQuestions:
    @pytest.mark.parametrize(
        "doc_type,suffix",
        [
            ("troubleshooting", "的可能原因有哪些？"),
            ("manual", "的步骤是什么？"),
            ("rule", "有哪些规则？"),
            ("intro", "是什么意思？"),
        ],
    )
    def test_templates_per_type(self, doc_type, suffix):
        questions = svc._build_example_questions(doc_type, ["请假"])
        assert questions == [f"请假{suffix}"]

    def test_empty_topics(self):
        assert svc._build_example_questions("manual", []) == []

    def test_dedupes(self):
        questions = svc._build_example_questions("manual", ["A", "A"])
        assert questions == ["A的步骤是什么？"]


class TestHelpers:
    def test_strip_extension(self):
        assert svc._strip_extension("a.b.pdf") == "a.b"

    def test_strip_extension_without_dot(self):
        assert svc._strip_extension("README") == "README"

    def test_contains_any_case_insensitive(self):
        assert svc._contains_any("Product FAQ", "faq") is True

    def test_contains_any_skips_empty_values(self):
        """空串必须跳过：`"" in text` 恒为 True，会把分类永远钉到第一个分支"""
        assert svc._contains_any("abc", None, "") is False
        assert svc._contains_any("abc", "", None, "b") is True

    def test_contains_any_none_text(self):
        assert svc._contains_any(None, "a") is False
