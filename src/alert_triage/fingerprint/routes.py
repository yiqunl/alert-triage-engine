"""指纹规则的管理接口：手动重新加载规则文件。

演示用，没有鉴权：这个接口会改变服务的归类行为，生产环境必须加鉴权（README 已写明）。
"""

from fastapi import APIRouter, HTTPException, Request

from alert_triage.fingerprint.rules import FingerprintRule, RuleBook, RuleError

router = APIRouter()


@router.post("/rules/fingerprint/reload")
async def reload_fingerprint_rules(request: Request):
    book: RuleBook = request.app.state.rules
    try:
        book.reload(request.app.state.rule_history, request.app.state.clock.now())
    except RuleError as exc:
        # 422：规则文件内容有问题，改好再试；旧规则仍然生效
        raise HTTPException(
            status_code=422,
            detail={"error": str(exc), "active_rules": summarize(book.rules)},
        ) from None
    return {"active_rules": summarize(book.rules)}


def summarize(rules: tuple[FingerprintRule, ...]) -> list[dict]:
    return [{"id": r.id, "version": r.version, "priority": r.priority} for r in rules]
