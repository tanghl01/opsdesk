"""The read-only tools available to the investigator and model planner."""

from collections.abc import Callable

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from .cases import Case
from .retrieval import retrieve


class NoArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunbookQuery(NoArguments):
    query: str = Field(min_length=1, max_length=240)


def runbook_tool() -> StructuredTool:
    def search_runbooks(query: str) -> list[dict]:
        return [
            {"id": doc["id"], "kind": "runbook", "title": doc["title"], "detail": doc["body"],
             "action": doc["action"], "score": doc["score"]}
            for doc in retrieve(query)
        ]

    return StructuredTool.from_function(search_runbooks, name="search_runbooks",
                                        description="Find runbook passages using symptom and metric terms.",
                                        args_schema=RunbookQuery)


def toolset(case: Case) -> dict[str, StructuredTool]:
    def records(group: str) -> list[dict]:
        return [
            {"id": f"E:{key}", "kind": "event", "title": title, "detail": detail}
            for key, title, detail in case.records.get(group, [])
        ]

    def make_tool(name: str, description: str, read: Callable) -> StructuredTool:
        return StructuredTool.from_function(read, name=name, description=description, args_schema=NoArguments)

    def read_metrics() -> list[dict]:
        return [
            {"id": f"M:{key}", "kind": "metric", "title": metric.label, "unit": metric.unit,
             "baseline": metric.baseline, "current": metric.current}
            for key, metric in case.metrics.items()
        ]

    tools = [
        make_tool("read_metrics", "Read the selected incident's baseline and current metrics.", read_metrics),
        make_tool("read_worker_events", "Look up Prefill saturation and Decode KV capacity events.", lambda: records("worker")),
        make_tool("read_deployments", "Look up recent model and prompt-template release events.", lambda: records("deploy")),
        make_tool("read_fabric", "Look up the P to D GPU network path and link events.", lambda: records("fabric")),
        runbook_tool(),
    ]
    return {tool.name: tool for tool in tools}
