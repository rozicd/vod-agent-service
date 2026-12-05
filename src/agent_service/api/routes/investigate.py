from fastapi import APIRouter

from agent_service.schemas import InvestigateRequest, InvestigateResponse
from agent_service.services.agent import run_investigation

router = APIRouter(prefix="/investigate", tags=["investigate"])


@router.post("", response_model=InvestigateResponse)
def investigate(request: InvestigateRequest) -> InvestigateResponse:
    # Synchronous `def`, not `async def`: every client this calls into
    # (httpx.Client, the anthropic SDK) is synchronous, same reasoning as
    # every other service's boto3-backed routes — FastAPI runs sync `def`
    # handlers in a threadpool, so this doesn't block the event loop even
    # though one investigation can take several sequential LLM round
    # trips and run for tens of seconds.
    result = run_investigation(request.question, kg_enabled=request.kg_enabled)
    return InvestigateResponse(
        answer=result.answer, tool_calls=result.tool_calls, inconclusive=result.inconclusive,
        forced_conclusion=result.forced_conclusion, usage=result.usage
    )
