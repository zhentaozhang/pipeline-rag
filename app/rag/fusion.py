"""
融合（RRF / 校准加权）

- RRF：score = 1/(K + rank_vector) + 1/(K + rank_keyword)
  两个通道分数量纲不同，按排名倒数法融合，无需标定。
- 校准加权：通道内先 min-max 归一，再按权重求和。保留分数的**强度**信息，
  代价是需要每个通道自身有区分度。用于"精确标识型"查询——这类查询里
  关键词通道的 term 命中强度远高于普通匹配，RRF 会把这一点抹平。

RRF 的 K 默认 60 仅为函数默认值，线上由 ``settings.rag.rrf_k`` 传入（默认 30）。
"""

from app.contracts import Evidence


def rrf_fusion(
    vector_hits: list[Evidence],
    keyword_hits: list[Evidence],
    k: int = 60,
    vector_weight: float = 1.0,
    keyword_weight: float = 1.0,
) -> list[Evidence]:
    """RRF 融合两个检索通道的结果。

    Args:
        vector_hits:    向量通道结果（已按 score DESC 排序）
        keyword_hits:   关键词通道结果（已按 score DESC 排序）
        k:              RRF 参数，默认 60（越小越强调单路头部排名）
        vector_weight:  向量通道权重（默认 1.0，等权）
        keyword_weight: 关键词通道权重（默认 1.0，等权）

    Returns:
        融合后按 rrf_score DESC 排序的 Evidence 列表（去重）

    """
    scores: dict[str, float] = {}
    evidence_map: dict[str, Evidence] = {}
    channels_map: dict[str, set[str]] = {}

    # 向量通道贡献
    for rank, ev in enumerate(vector_hits, start=0):
        scores[ev.chunk_id] = scores.get(ev.chunk_id, 0.0) + vector_weight / (k + rank + 1)
        evidence_map[ev.chunk_id] = ev
        channels_map.setdefault(ev.chunk_id, set()).add("vector")

    # 关键词通道贡献
    for rank, ev in enumerate(keyword_hits, start=0):
        scores[ev.chunk_id] = scores.get(ev.chunk_id, 0.0) + keyword_weight / (k + rank + 1)
        if ev.chunk_id not in evidence_map:
            evidence_map[ev.chunk_id] = ev
        channels_map.setdefault(ev.chunk_id, set()).add("keyword")

    # 按 RRF 分排序，将最终分数写回 Evidence
    sorted_ids = sorted(scores.keys(), key=lambda cid: scores[cid], reverse=True)
    result: list[Evidence] = []
    for cid in sorted_ids:
        ev = evidence_map[cid].model_copy()
        rrf_val = round(scores[cid], 6)
        ev.score = rrf_val
        ev.rrf_score = rrf_val

        channels = channels_map[cid]
        if len(channels) > 1:
            ev.channel = "hybrid"
        else:
            ev.channel = list(channels)[0]

        result.append(ev)

    return result


def _raw_score(ev: Evidence) -> float:
    """通道原始分：优先 original_score（未融合分），缺失/为 0 时退回 score。"""
    raw = getattr(ev, "original_score", None)
    try:
        value = float(raw or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if value:
        return value
    try:
        return float(getattr(ev, "score", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _minmax(hits: list[Evidence]) -> dict[str, float]:
    """通道内 min-max 归一。

    两种退化形态的处理是刻意的：
    - 单条候选：它就是该通道的全部，给 1.0；
    - 多条但分数完全相同（span≈0）：无区分度，给中位 0.5，
      避免"全并列"被归一成满分而与真正的高分通道对抗。
    """
    if not hits:
        return {}
    values = [(ev.chunk_id, _raw_score(ev)) for ev in hits]
    lo = min(value for _, value in values)
    hi = max(value for _, value in values)
    span = hi - lo
    if span <= 1e-12:
        tied = 1.0 if len(values) == 1 else 0.5
        return {chunk_id: tied for chunk_id, _ in values}
    return {chunk_id: (value - lo) / span for chunk_id, value in values}


def calibrated_fusion(
    vector_hits: list[Evidence],
    keyword_hits: list[Evidence],
    vector_weight: float = 1.0,
    keyword_weight: float = 1.0,
) -> list[Evidence]:
    """通道内归一后加权融合（保留分数强度，不做位次折算）。

    与 ``rrf_fusion`` 的接口和返回语义一致：按 chunk_id 去重、命中两路标 hybrid、
    写回 ``score``。区别只在打分方式——本函数依赖每路自身的分数分布有区分度，
    因此只应在确知"该查询的强信号应该被保留"时使用（如精确标识型）。
    """
    norm_vector = _minmax(vector_hits)
    norm_keyword = _minmax(keyword_hits)

    scores: dict[str, float] = {}
    evidence_map: dict[str, Evidence] = {}
    channels_map: dict[str, set[str]] = {}

    for hits, norm, weight, name in (
        (vector_hits, norm_vector, vector_weight, "vector"),
        (keyword_hits, norm_keyword, keyword_weight, "keyword"),
    ):
        for ev in hits:
            cid = ev.chunk_id
            scores[cid] = scores.get(cid, 0.0) + weight * norm.get(cid, 0.0)
            # 与 rrf_fusion 一致：同一条证据以向量通道的副本为准
            if name == "vector" or cid not in evidence_map:
                evidence_map[cid] = ev
            channels_map.setdefault(cid, set()).add(name)

    sorted_ids = sorted(scores.keys(), key=lambda cid: scores[cid], reverse=True)
    result: list[Evidence] = []
    for cid in sorted_ids:
        ev = evidence_map[cid].model_copy()
        fused = round(scores[cid], 6)
        ev.score = fused
        channels = channels_map[cid]
        ev.channel = "hybrid" if len(channels) > 1 else next(iter(channels))
        result.append(ev)

    return result
