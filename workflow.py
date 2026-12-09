"""LangGraph orchestration.

    START -> safety --(emergency/crisis)--> escalate -> END
                    --(diagnosis/dosing)--> refuse   -> END
                    --(button click)------> choose   -> END
                    --(otherwise)---------> route -> one of 8 agents or handoff -> END
"""
from __future__ import annotations

from typing import TypedDict

from langgraph.graph import END, START, StateGraph

import agents as A
import database as db


class ChatState(TypedDict, total=False):
    message: str
    choice: str          # value of a clicked button
    user: dict | None    # {"id","role","name"} from authentication, never from chat text
    lang: str
    flow: dict
    risk: str | None
    intent: str
    result: dict
    agent: str


def _safety(state: ChatState):
    return {"risk": None if state.get("choice") else A.safety_check(state["message"])}


def _after_safety(state: ChatState) -> str:
    if state.get("choice"):
        return "choose"
    if state["risk"] in ("emergency", "crisis"):
        return "escalate"
    return "refuse" if state["risk"] == "clinical" else "route"


def _handoff(state: ChatState, urgency: str, note: str) -> int:
    user = state.get("user")
    return db.create_handoff(user["id"] if user else None, note, urgency)


def _escalate(state: ChatState):
    # show the safety message even if saving the staff alert fails
    try:
        _handoff(state, "urgent", f"[{state['risk']}] {state['message']}")
    except Exception:
        A.log.error("Could not save urgent handoff")
    key = state["risk"] if state.get("user") else "guest_urgent"
    return {"result": A.reply(A.t(state["lang"], key,
                                  number=db.setting("EMERGENCY_NUMBER", "1122"))),
            "agent": "Safety Guard"}


def _refuse(state: ChatState):
    label = "عملے سے بات" if state["lang"] == "ur" else "Talk to staff"
    return {"result": A.reply(A.t(state["lang"], "no_diagnosis"),
                              [{"label": "👤 " + label, "value": "handoff"}]),
            "agent": "Safety Guard"}


def _choose(state: ChatState):
    if state["choice"] == "handoff":
        return _human(state)
    result = A.AGENTS["scheduling"].choose(state["choice"], state.get("user"), state["lang"],
                                           state.get("flow") or {})
    return {"result": result, "agent": A.AGENTS["scheduling"].name}


def _human(state: ChatState):
    if not state.get("user"):  # no way to call a visitor back: do not pretend there is
        phone = db.setting("CLINIC_PHONE")
        return {"result": A.reply(A.t(state["lang"], "guest_handoff",
                                      phone=f" ({phone})" if phone else "")),
                "agent": "Human Handoff"}
    hid = _handoff(state, "normal", state.get("message") or "Patient asked to speak to staff.")
    return {"result": A.reply(A.t(state["lang"], "handoff", id=hid)), "agent": "Human Handoff"}


def _route(state: ChatState):
    return {"intent": A.route_intent(state["message"])}


def _agent_node(key: str):
    def node(state: ChatState):
        agent = A.AGENTS[key]
        try:
            result = agent.run(state["message"], state.get("user"), state["lang"], {})
        except db.ClinicError as exc:
            result = A.reply(A.t(state["lang"], "error", error=exc))
        return {"result": result, "agent": agent.name}
    return node


def build_graph():
    g = StateGraph(ChatState)
    g.add_node("safety", _safety)
    g.add_node("escalate", _escalate)
    g.add_node("refuse", _refuse)
    g.add_node("choose", _choose)
    g.add_node("route", _route)
    g.add_node("handoff", _human)
    for key in A.AGENTS:
        g.add_node(f"agent_{key}", _agent_node(key))
        g.add_edge(f"agent_{key}", END)
    g.add_edge(START, "safety")
    g.add_conditional_edges("safety", _after_safety, ["choose", "escalate", "refuse", "route"])
    g.add_conditional_edges("route", lambda s: "handoff" if s["intent"] == "handoff"
                            else f"agent_{s['intent']}",
                            ["handoff"] + [f"agent_{k}" for k in A.AGENTS])
    for node in ("escalate", "refuse", "choose", "handoff"):
        g.add_edge(node, END)
    return g.compile()


GRAPH = build_graph()


def handle(message: str, user: dict | None = None, lang: str = "en",
           flow: dict | None = None, choice: str = "") -> dict:
    """Single entry point for the UI (or any other channel)."""
    # External AI needs a signed-in user; patients must also have consented.
    state = {"message": message[:1000], "user": user, "lang": lang if lang in ("en", "ur") else "en",
             "flow": flow or {}, "choice": choice}
    token = A.LLM_ALLOWED.set(bool(user) and (user["role"] != "patient"
                                           or db.has_consent(user["id"], "ai_chat")))
    try:
        out = GRAPH.invoke(state)
    finally:
        A.LLM_ALLOWED.reset(token)
    return {**out["result"], "agent": out["agent"]}
