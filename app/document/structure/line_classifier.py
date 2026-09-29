"""逐行判定文档行类型（标题、正文、列表、表格等）。"""

from typing import NamedTuple

from app.document.structure.patterns import (
    APPENDIX_PATTERN,
    CHAPTER_PATTERN,
    CHINESE_OUTLINE_PATTERN,
    CIRCLED_ENUM_PATTERN,
    DECIMAL_HEADING_PATTERN,
    EXPLICIT_STEP_PATTERN,
    MARKDOWN_HEADING_PATTERN,
    PAREN_CHINESE_OUTLINE_PATTERN,
    PAREN_DIGIT_PATTERN,
    SINGLE_LEVEL_DIGIT_PATTERN,
)


class DocumentLineClassifier:
    class LineClassification(NamedTuple):
        kind: str
        level: int
        title: str
        raw_text: str

        def is_heading(self) -> bool:
            return self.kind == "HEADING"

    @classmethod
    def classify(cls, line: str) -> "LineClassification":
        normalized = (line or "").strip()
        if not normalized:
            return cls.LineClassification("BODY", 0, normalized, normalized)

        m = MARKDOWN_HEADING_PATTERN.match(normalized)
        if m:
            return cls.heading(len(m.group(1)), m.group(2).strip(), normalized)

        m = APPENDIX_PATTERN.match(normalized)
        if m:
            return cls.heading(1, normalized, normalized)

        m = EXPLICIT_STEP_PATTERN.match(normalized)
        if m:
            return cls.list_item(normalized)

        m = CHAPTER_PATTERN.match(normalized)
        if m:
            return cls.heading(2, normalized, normalized)

        m = DECIMAL_HEADING_PATTERN.match(normalized)
        if m:
            prefix = m.group(1)
            return cls.heading(len(prefix.split(".")), normalized, normalized)

        m = CHINESE_OUTLINE_PATTERN.match(normalized)
        if m:
            content = m.group(2).strip()
            if cls._looks_like_heading_content(content) and not cls._looks_like_action(content):
                return cls.heading(1, normalized, normalized)
            return cls.list_item(normalized)

        m = SINGLE_LEVEL_DIGIT_PATTERN.match(normalized)
        if m:
            content = m.group(2).strip()
            if cls._looks_like_heading_content(content) and not cls._looks_like_action(content):
                return cls.heading(1, normalized, normalized)
            return cls.list_item(normalized)

        # 括号序号与圈号一律是列表项：`（一）适用范围` 这类中文括号序号在制度文件里
        # 既可能是二级章节也可能是条目，但 `（1）`/`①` 这类纯序号几乎只用于逐条动作，
        # 且它们原本没有任何 pattern 命中，直接落到兜底 BODY——这是漏判的主要来源。
        if PAREN_DIGIT_PATTERN.match(normalized) or CIRCLED_ENUM_PATTERN.match(normalized):
            return cls.list_item(normalized)

        m = PAREN_CHINESE_OUTLINE_PATTERN.match(normalized)
        if m:
            content = m.group(2).strip()
            if cls._looks_like_heading_content(content) and not cls._looks_like_action(content):
                return cls.heading(1, normalized, normalized)
            return cls.list_item(normalized)

        if normalized.startswith(("- ", "* ", "+ ", "- [", "* [", "+ [", "• ")):
            return cls.list_item(normalized)

        return cls.LineClassification("BODY", 0, normalized, normalized)

    @classmethod
    def heading(cls, level: int, title: str, raw_text: str) -> "LineClassification":
        return cls.LineClassification(
            "HEADING", max(level, 1), (title or "").strip(), (raw_text or "").strip()
        )

    @classmethod
    def list_item(cls, raw_text: str) -> "LineClassification":
        return cls.LineClassification(
            "LIST_ITEM", 0, (raw_text or "").strip(), (raw_text or "").strip()
        )

    @classmethod
    def _looks_like_heading_content(cls, content: str) -> bool:
        normalized = (content or "").strip()
        if not normalized:
            return False
        if cls._ends_with_sentence_punctuation(normalized):
            return False
        if len(normalized) > 24:
            return False
        return not any(p in normalized for p in ("，", "；", "。", "："))

    # 动作性词汇：出现这些词说明这行是"要做什么"，不是"给其下内容起名"。
    # `1. 重启 nginx 服务`（短、无标点）与 `1. 适用范围` 在长度/标点上无法区分，
    # 但前者是动作、后者是标题——这是单级数字序号误判为标题的主因。
    _ACTION_VERBS = (
        "打开",
        "关闭",
        "重启",
        "启动",
        "停止",
        "安装",
        "卸载",
        "执行",
        "运行",
        "编译",
        "构建",
        "提交",
        "上传",
        "下载",
        "填写",
        "点击",
        "确认",
        "检查",
        "核对",
        "备份",
        "归档",
        "通知",
        "联系",
        "删除",
        "创建",
        "配置",
        "部署",
        "登录",
        "进入",
        "选择",
        "保存",
        "发送",
        "推送",
        "同步",
        "导出",
        "导入",
        "更新",
        "升级",
        "回滚",
        "排查",
        "审核",
        "填写",
    )

    @classmethod
    def _looks_like_action(cls, content: str) -> bool:
        """判断一行内容是否是可执行动作（列表项/步骤项），而非标题。"""
        normalized = (content or "").strip()
        if not normalized:
            return False
        return any(verb in normalized for verb in cls._ACTION_VERBS)

    @staticmethod
    def _ends_with_sentence_punctuation(text: str) -> bool:
        return text.endswith(("。", "！", "？", "；", ".", "!", "?", ";"))
