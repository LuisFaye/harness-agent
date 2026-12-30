"""为 ask 主链路选择执行模式。"""

from __future__ import annotations

import re


def should_use_fast_response(query: str) -> bool:
    """是否使用无工具的轻量快答链路。

    当前已统一关闭快答：短句、确认词（如「可以」「？」）在上下文里常代表
    继续执行上一轮任务，快答禁工具时容易编造文件或执行结果。
    """
    del query
    return False


def prefer_direct_answer(query: str) -> bool:
    """只对独立的简短概念题、自我介绍降低推理开销，不以字数判断续接意图。"""
    text = "".join(query.split()).strip("。！!？?")
    if not text or len(text) > 48:
        return False
    if any(word in text for word in (
        "继续", "确认", "上面", "之前", "这个", "那个", "刚才", "附件", "项目", "文件", "执行",
        "搜索", "查询", "联网", "天气", "价格", "最新", "今天", "现在", "实时", "怎么", "为什么",
        "推理", "思考", "分析", "证明", "比较", "区别", "详细", "原理", "计算", "代码", "设计",
    )):
        return False
    return bool(re.fullmatch(
        r"(?:请|请你)?(?:用一句话|简单|简要|简短)?(?:解释一下|解释|介绍一下|介绍)?"
        r"(?:你自己|你是谁|什么是[\w+#-]{1,18}|[\w+#-]{1,18}是什么)"
        r"(?:[，,。？?]请?用一句话(?:回答|说明|解释))?", text,
    ))
