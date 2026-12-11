"""规则的管理接口：手动重新加载规则文件（指纹规则、关联规则、依赖图、团队归属共用）。

演示用，没有鉴权：这个接口会改变服务的归类和关联行为，生产环境必须加鉴权（README 已写明）。
"""

from fastapi import APIRouter, HTTPException, Request

from alert_triage.rulebase import RuleBook, RuleError, summarize

router = APIRouter()


@router.post("/rules/{kind}/reload")
async def reload_rules(kind: str, request: Request):
    books: dict[str, RuleBook] = request.app.state.rulebooks
    if kind not in books:
        raise HTTPException(status_code=404, detail=f"unknown rule kind {kind!r}; expected one of {sorted(books)}")
    book = books[kind]
    try:
        book.reload(request.app.state.rule_history, request.app.state.clock.now())
    except RuleError as exc:
        # 422：规则文件内容有问题，改好再试；旧规则仍然生效
        raise HTTPException(
            status_code=422,
            detail={"error": str(exc), "active_rules": summarize(book.rules)},
        ) from None
    return {"active_rules": summarize(book.rules)}
