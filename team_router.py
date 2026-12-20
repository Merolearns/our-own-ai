"""Formal team router (Thanos adapt, Dec 17 2026). Pure functions.
Inputs: task, risk, privacy, modality, context_size, deadline, budget.
Output: primary/checker/fallback/forbidden + parallel plan + ledger entry."""
VOICES = ["claude_code", "codex", "deepseek", "gemini", "qwen", "kimi", "glm"]
PRIVATE_FORBIDDEN = {"deepseek", "kimi"}  # prose/public only, never private code
GATEWAY = {"name": "inferway", "url": "https://api.inferway.ai/v1",
           "public_only": True, "daily_token_cap": 500_000,
           "ledger": "~/workspace/team-router/gateway-ledger.csv"}

def first_pass(privacy):
    """Gateway standard Dec 20: public material goes to the keyless
    gateway first; anything private/proprietary never does."""
    return "inferway_guest" if privacy == "public" else None


def route(task="build", risk="medium", privacy="private", modality="text",
          context_size=0, deadline_hours=24, budget_usd=0):
    forbidden = set(PRIVATE_FORBIDDEN) if privacy in ("private", "proprietary") else set()
    if task in ("build", "code", "decide"):
        primary, checker = "claude_code", "codex"
    elif task in ("ops", "ci", "bulk", "mechanical"):
        primary, checker = "codex", "claude_code"
    elif task in ("research", "arabic"):
        primary, checker = "qwen", "gemini"
    elif context_size > 200_000:
        primary, checker = "kimi", "gemini"
    else:
        primary, checker = "gemini", "qwen"
    if primary in forbidden:
        primary = "claude_code"
    fallback = [v for v in VOICES if v not in forbidden and v not in (primary, checker)]
    parallel = deadline_hours <= 4 or risk == "high"
    return {
        "primary": primary, "checker": checker, "fallback": fallback,
        "forbidden": sorted(forbidden),
        "parallel_first_pass": parallel,
        "claim_dedup": True, "timeout_minutes": 30 if parallel else 120,
        "adversarial_cross_review": risk in ("high", "medium"),
        "provenance_required": True,
        "permanent_fix_gate": True,
        "budget_usd": budget_usd, "spend_allowed": budget_usd > 0,
    }

def ledger_entry(task, decision, evidence, voices_heard, voices_silent):
    """Decision/eval ledger row; silent voices never count as agreement."""
    return {"task": task, "decision": decision, "evidence": evidence,
            "voices_heard": list(voices_heard), "voices_silent": list(voices_silent),
            "quorum": len(voices_heard) >= 3 and not voices_silent or len(voices_heard) >= 4}
