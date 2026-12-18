"""Deterministic minimum shape of the existing M2 completion contract.

Semantic truth still requires user evidence; these checks do not infer it.
An explicit, source-checked no-barrier assessment uses a not_applicable item,
not an invented coping plan. Unknown/untouched empty lists cannot confirm.
"""
import re


NO_COPING_NEEDED = "暂无需要应对的困难"


def no_coping_required(plan):
    """Recognize only the canonical source-bound shape written below."""
    coping = plan.get("barrier_coping_plan")
    if not isinstance(coping, list) or len(coping) != 1 or not isinstance(coping[0], dict):
        return False
    item = coping[0]
    quote = item.get("source_quote")
    return (item.get("status") == "not_applicable"
        and type(item.get("source_message_id")) is int and item["source_message_id"] > 0
        and isinstance(quote, str) and bool(quote.strip())
        and plan.get("potential_barriers") == [quote]
        and not item.get("barrier") and not item.get("plan"))


def normalize_coping_evidence(values, messages, *, existing=None):
    """Validate a model's explicit no-barrier assessment at the write boundary.

    The model interprets intent; code checks the cited user, exact wording and
    matching barrier assessment. Empty fields never imply not_applicable.
    """
    coping = values.get("barrier_coping_plan")
    if not isinstance(coping, list) or not any(isinstance(item, dict) and "status" in item for item in coping):
        return values
    from .goal_contract import source_reference
    if len(coping) != 1 or not isinstance(coping[0], dict) or coping[0].get("status") != "not_applicable":
        raise ValueError("invalid_no_barrier_assessment: not_applicable不能与真实障碍的应对混用")
    item = coping[0]
    source = source_reference({"message_id": item.get("source_message_id"),
        "quote": item.get("source_quote")}, messages)
    if (type(item.get("source_message_id")) is not int or source is None
            or item.get("source_quote") not in source.content
            or item.get("barrier") or item.get("plan")):
        raise ValueError("invalid_no_barrier_source: 引用用户明确表示当前计划无障碍的真实原话，不补造应对方案")
    quote = item["source_quote"]
    barriers = values.get("potential_barriers", (existing or {}).get("potential_barriers"))
    if barriers != [quote]:
        raise ValueError("no_barrier_assessment_mismatch: potential_barriers须为同一条无障碍用户原话，不与其他障碍混用")
    return {**values, "potential_barriers": [quote], "barrier_coping_plan": [{
        "status": "not_applicable", "source_message_id": source.id, "source_quote": quote}]}


def coping_items_as_list(values):
    """Store a lone coping item as the one-item list the plan contract reads.

    The save tool asks for a list, but a model has sent a single object
    (with extra quote/message_id keys, or ``coping`` in place of ``plan``).
    The save boundary used to store it as-is; missing_plan_fields only reads
    lists, so the card then counted the coping plan as missing on every later
    check and could never be shown for confirmation. Wrap a lone item whose
    barrier and plan are unambiguous; refuse any other object rather than
    storing a value no check can read.
    """
    coping = values.get("barrier_coping_plan")
    if not isinstance(coping, dict):
        return values
    if "status" in coping:
        # A lone no-barrier assessment; normalize_coping_evidence checks it.
        return {**values, "barrier_coping_plan": [coping]}
    barrier = coping.get("barrier")
    plans = [coping[key] for key in ("plan", "coping") if coping.get(key) is not None]
    plan = plans[0] if plans and all(other == plans[0] for other in plans) else None
    if (isinstance(barrier, str) and barrier.strip()
            and isinstance(plan, str) and plan.strip()):
        return {**values, "barrier_coping_plan": [{"barrier": barrier, "plan": plan}]}
    raise ValueError("invalid_field_types: barrier_coping_plan")


# DeepSeek occasionally emits a short canonical label for an obstacle and a
# second, longer explanation of the same obstacle. Requiring byte-identical
# labels makes a complete card fail closed (for example ``贪睡`` versus
# ``周日中午午睡容易睡过头``). Keep this normalization deliberately small:
# only known obstacle families can cover an elaboration; unrelated barriers
# still block creation.
_BARRIER_FAMILIES = {
    "sleep": ("贪睡", "午睡", "睡过头", "睡醒", "起不来", "赖床"),
    "forget": ("忘记", "忘了", "记不住", "记得"),
    "weather": ("下雨", "天气", "暴雨", "降温", "太热", "太冷"),
    "time": ("忙", "时间", "加班", "临时工作", "事情多"),
    "energy": ("累", "没精神", "疲惫", "精力"),
}


def _barrier_normalized(value):
    """Remove only conversational wrappers around an otherwise same barrier.

    The extractor may keep ``可能就是``/``吧`` in the user's barrier and omit
    them from the coping-plan key.  These wrappers carry no new obstacle
    meaning; broad fuzzy matching would be unsafe here, so keep this a small
    explicit whitelist.
    """
    text = str(value or "").strip()
    for prefix in ("可能就是", "可能是", "可能会", "就是"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    return text.rstrip("。！!？?,，；;吧呀啊呢 ")


def _barrier_family(value):
    text = str(value or "").strip()
    if not text:
        return None
    for family, tokens in _BARRIER_FAMILIES.items():
        if any(token in text for token in tokens):
            return family
    return None


def _barrier_clauses(value):
    """Compare every listed obstacle, independently of list order/grouping.

    Extractors can join two obstacles into one JSON item or reverse their
    order.  Matching a substring of that item used to both reject reordered
    lists and accept a coping plan that covered only one of the obstacles.
    Split only explicit list separators. A clearly marked consequence stays
    attached to the preceding obstacle instead of becoming a new obstacle.
    """
    clauses = []
    for part in re.split(r"[，,、；;\n]+", str(value or "")):
        clause = _barrier_normalized(part)
        if not clause:
            continue
        if clauses and re.match(r"^(?:可能|就|也)?(?:会)?(?:影响|导致|造成)|^(?:所以|因此|以致|以至于)", clause):
            clauses[-1] += "，" + clause
        else:
            clauses.append(clause)
    return clauses


def _barrier_clause_is_covered(barrier, coping_keys):
    barrier_key = _barrier_normalized(barrier)
    normalized_keys = {_barrier_normalized(key) for key in coping_keys}
    if barrier in coping_keys or (barrier_key and any(
            barrier_key == key or barrier_key in key or key in barrier_key
            for key in normalized_keys if key)):
        return True
    family = _barrier_family(barrier)
    if family is None:
        return False
    return any(_barrier_family(key) == family for key in coping_keys)


def _barrier_is_covered(barrier, coping_keys):
    barriers = _barrier_clauses(barrier)
    coping_clauses = {part for key in coping_keys for part in _barrier_clauses(key)}
    return bool(barriers) and all(
        _barrier_clause_is_covered(part, coping_clauses) for part in barriers
    )


def missing_plan_fields(plan):
    missing = []
    for field in ("activity_content", "schedule_text"):
        if not isinstance(plan.get(field), str) or not plan[field].strip():
            missing.append(field)
    # Optional details remain optional. If supplied they must still have the
    # documented shape; absence must not become a mandatory coaching task.
    if plan.get("location") is not None and not isinstance(plan["location"], str):
        missing.append("location")
    if plan.get("duration_minutes") is not None and (
            type(plan["duration_minutes"]) is not int or not 1 <= plan["duration_minutes"] <= 1440):
        missing.append("duration_minutes")
    frequency = plan.get("frequency_rule")
    if frequency is not None and (not isinstance(frequency, dict) or frequency.get("schema_version") != 1 or not str(frequency.get("text") or "").strip()):
        missing.append("frequency_rule")
    rating = plan.get("difficulty_rating")
    if type(rating) is not int or not 0 <= rating <= 5:
        missing.append("difficulty_rating")
    evidence = plan.get("difficulty_evidence")
    rating_evidence = evidence.get("rating") if isinstance(evidence, dict) else None
    if (not isinstance(rating_evidence, dict) or rating_evidence.get("value") != rating
            or type(rating_evidence.get("message_id")) is not int
            or not isinstance(rating_evidence.get("quote"), str) or not rating_evidence["quote"].strip()):
        missing.append("difficulty_evidence")
    barriers, coping = plan.get("potential_barriers"), plan.get("barrier_coping_plan")
    if not isinstance(barriers, list) or not barriers or any(not isinstance(x, str) or not x.strip() for x in barriers):
        missing.append("potential_barriers")
    if no_coping_required(plan):
        return missing
    if not isinstance(coping, list) or not coping or any(not isinstance(x, dict) or not isinstance(x.get("barrier"), str) or not x["barrier"].strip() or not isinstance(x.get("plan"), str) or not x["plan"].strip() for x in coping):
        missing.append("barrier_coping_plan")
    elif isinstance(barriers, list) and any(
            not _barrier_is_covered(b, {x["barrier"] for x in coping}) for b in barriers):
        missing.append("barrier_coping_plan")
    return missing


def recover_one_time_frequency(plan, messages):
    """Fill a missing one-off frequency only from explicit user wording.

    A date such as ``今天`` is not enough to infer repetition.  The user must
    also say ``一次``/``一下``/``试试`` (or an equivalent one-off phrase), and
    the same date marker must appear in the stored schedule text.  This keeps
    the readiness repair source-bound while covering the common card wording
    ``就今天做一下试试看吧``.
    """
    if not isinstance(plan, dict) or isinstance(plan.get("frequency_rule"), dict):
        return plan
    schedule = plan.get("schedule_text")
    if not isinstance(schedule, str) or not schedule.strip():
        return plan
    patterns = (
        r"(?P<text>(?:就|先|只|这次|本次)?(?:今天|明天|后天|这三天|本周|这周)[^，,。！？!?\n]{0,16}(?:一次|一下|试试看|试试))",
        r"(?P<text>(?:就|先|只)?(?:做|试)(?:一次|一下|试试看|试试))",
    )
    anchors = ("今天", "明天", "后天", "这三天", "本周", "这周", "这次", "本次")
    for message in messages or ():
        if getattr(message, "role", None) != "user":
            continue
        body = (getattr(message, "content", "") or "").strip()
        for pattern in patterns:
            match = re.search(pattern, body)
            if not match:
                continue
            phrase = match.group("text").strip(" ，,。！？!? ")
            if not phrase:
                continue
            if not any(anchor in body and anchor in schedule for anchor in anchors):
                # The second pattern has no date of its own.  It is safe only
                # when the schedule itself explicitly says this is one-off.
                if not any(token in schedule for token in ("一次", "一下", "试试", "试试看")):
                    continue
            return {**plan, "frequency_rule": {"schema_version": 1, "text": phrase}}
    return plan
