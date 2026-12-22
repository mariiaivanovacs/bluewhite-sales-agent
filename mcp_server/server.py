"""MCP-сервер BlueWhite: все инструменты агента живут здесь.

Кто вызывает, определяет набор инструментов и доступ:
  guest   — агент в разговоре с одним лидом. Видит и меняет только этого лида; lead_id задавать не может.
  manager — Claude Desktop менеджера (stdio). Видит всех лидов, есть leads_list; писать лидам не может.
Опасного (скидки, удаление из CRM, массовые рассылки) здесь нет вообще: нельзя вызвать то, чего не существует.
Каждый вызов пишется в трассу с пометкой via=mcp и ролью.
"""

from dataclasses import dataclass
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from app import seller, tools
from app.trace import span

Role = Literal["guest", "manager"]


@dataclass(frozen=True)
class Principal:
    role: Role
    lead_id: int | None = None   # для guest обязателен
    channel: str | None = None
    request_id: str | None = None  # пропуск выдан на один ход агента; виден в каждом вызове в трассе


class LeadFacts(BaseModel):
    """Факты о бизнесе лида. null = не сказано; не угадывать."""
    name: str | None = None
    company: str | None = None
    website: str | None = None
    niche: str | None = None
    is_b2b: bool | None = None
    market: str | None = None
    budget_eur_month: float | None = Field(None, ge=0, description="monthly marketing budget in EUR as they stated it, approximate too "
                                                       "('maybe 1,500', 'around 2k'); for a range save the lower number")
    deal_size_eur: float | None = Field(None, ge=0, description="typical deal value of THEIR product in EUR")
    role: str | None = Field(None, description="the writer's role, e.g. owner, CEO, marketing manager")
    process: str | None = Field(None, description="what they do by hand and want to automate, only if stated")
    volume: str | None = Field(None, description="how many requests, bookings, sites or staff, as they said it")
    current_tools: str | None = Field(None, description="programs they use now: CRM, calendar, messengers, spreadsheets")
    has_outbound_team: bool | None = None
    timeline_months: float | None = Field(None, ge=0, description="when they want to start, months from now")
    timezone: str | None = Field(None, description="IANA time zone, e.g. Europe/Berlin, only if they named "
                                                   "their city/country or time zone")
    expects_guarantees: bool | None = None
    wants_free_work: bool | None = None


def build_server(p: Principal) -> MCPServer:
    if p.role == "guest" and p.lead_id is None:
        raise ValueError("guest principal needs lead_id")
    srv = MCPServer("bluewhite-mcp", instructions="Tools of the Blue White Agency inbound sales agent.")

    def target(lead_id: int | None) -> int:
        """Чей лид. Гость всегда работает только со своим, менеджер обязан указать."""
        if p.role == "guest":
            if lead_id is not None and lead_id != p.lead_id:
                raise ToolError("forbidden: a guest session can only access its own lead")
            return p.lead_id
        if lead_id is None:
            raise ToolError("lead_id is required for manager calls")
        return lead_id

    def call(name: str, fn, lead_id: int | None, **args):
        with span("tool", name, lead_id=lead_id, channel=p.channel, via="mcp", role=p.role, args=args,
                  request_id=p.request_id) as s:
            try:
                out = fn(**args) if lead_id is None else fn(lead_id, **args)
            except tools.ToolDenied as e:
                s.status = "denied"
                s.data["denied"] = str(e)
                raise ToolError(f"denied: {e}") from e
            s.data["result"] = {k: (len(v) if isinstance(v, list) else v) for k, v in out.items()
                                if k not in ("text",)}
            return out

    @srv.tool(description="Search the agency's knowledge base (public site + verified price list). Returns text "
                          "chunks with source URLs. Call before stating any price, scope, case or result.")
    def kb_search(query: str, lang: Literal["ru", "en"] | None = None) -> dict:
        return call("kb_search", tools.kb_search, None, query=query, lang=lang)

    @srv.tool(description="Find the agency's public client cases closest to this lead. Use when they ask whether you worked "
                          "with companies like theirs, or before saying there is no similar case. industry = what they make "
                          "or do, in English or Russian; market = the country or region they want.")
    def kb_cases(industry: str, market: str | None = None, lang: Literal["ru", "en"] | None = None) -> dict:
        return call("kb_cases", tools.kb_cases, None, industry=industry[:200], market=(market or "")[:200] or None, lang=lang)

    if seller.conf():
        @srv.tool(description="Which automation to offer. Call as soon as you know their industry or the process. domain: the closest "
                              "industry, null if none fits. solution: the type, null to see all types for that industry.")
        def kb_solutions(domain: Literal["clinics", "property", "field_teams"] | None = None,
                         solution: Literal["sales_assistant", "booking", "lead_intake", "team_control", "payments"] | None = None) -> dict:
            return call("kb_solutions", tools.kb_solutions, None, domain=domain, solution=solution)

    @srv.tool(description="The lead card: facts, score, linked channels, message count.")
    def lead_get(lead_id: int | None = None) -> dict:
        return call("lead_get", tools.lead_get, target(lead_id))

    @srv.tool(description="Save facts the person stated about their business (null = not stated, never guess). "
                          "Also recalculates and returns the lead score.")
    def lead_upsert_facts(facts: LeadFacts, lead_id: int | None = None) -> dict:
        return call("lead_upsert_facts", tools.lead_upsert_facts, target(lead_id),
                    facts=facts.model_dump(exclude_none=True))

    @srv.tool(description="Recalculate the lead score 0-100 from saved facts (ICP rules). Returns score and reasons.")
    def lead_score(lead_id: int | None = None) -> dict:
        return call("lead_score", tools.lead_score, target(lead_id))

    @srv.tool(description="Read the public website of the lead's company and return title, description and "
                          "main text, to understand what they do. Public sites only.")
    def company_lookup_public(url: str, lead_id: int | None = None) -> dict:
        return call("company_lookup_public", tools.company_lookup_public, target(lead_id), url=url)

    @srv.tool(description="Tell a human manager about this lead; they are notified in Telegram. kind='person': a human must take "
                          "over (they asked for a person, a discount or custom terms, a complaint). kind='question': only one "
                          "detail needs checking and you keep leading the conversation.")
    def handoff_to_manager(reason: str, urgency: Literal["normal", "urgent"] = "normal",
                           kind: Literal["person", "question"] = "person", lead_id: int | None = None) -> dict:
        return call("handoff_to_manager", tools.handoff_to_manager, target(lead_id), reason=reason,
                    urgency=urgency, kind=kind)

    if p.role == "guest":  # писать лиду и выдавать ссылки может только агент в его же разговоре
        @srv.tool(description="Send a message to the lead in one of the lead's own linked channels "
                              "(telegram or email). At most one per minute.")
        def channel_send(channel: Literal["telegram", "email"], text: str) -> dict:
            return call("channel_send", tools.channel_send, target(None), channel=channel, text=text[:4000])

        @srv.tool(description="Send a 6-digit verification code to the email the person gave, so the conversation "
                              "can continue by email. Use only when they share an email or ask for something by "
                              "email. They then type the code in this chat. If they also picked a call "
                              "time, call calendar_book with its slot_id BEFORE this, so the time is remembered.")
        def email_request_code(email: str) -> dict:
            return call("email_request_code", tools.email_request_code, target(None), email=email[:255])

        if "proposal_draft" not in seller.conf().get("disabled_tools", []):
            @srv.tool(description="Draft a written proposal (scope, stages, timeline, price from the price list) for a "
                                  "manager to review and send by email. Use when they ask for a proposal / offer / "
                                  "quote in writing, or after the call is booked and they want details. services: 1-2 "
                                  "ids from: linkedin_outreach, cold_email, linkedin_email, ai_sdr, ai_search, "
                                  "seo_audit, seo, website. goal: their goal in one sentence, in their words, without budget or prices.")
            def proposal_draft(services: list[str], goal: str | None = None) -> dict:
                return call("proposal_draft", tools.proposal_draft, target(None), services=services[:2],
                            goal=(goal or "")[:400] or None)

        @srv.tool(description="Find up to 3 free times for the free 30-minute call with a manager. Use only when "
                              "the call is allowed or they agreed to a call / named a day. day = YYYY-MM-DD if they "
                              "named a day; time = HH:MM in their time zone if they named an exact time. If they "
                              "named a part of the day, set after / before = HH:MM: 'after lunch' after=13:00, 'in the "
                              "morning' before=12:00, 'after 3' after=15:00, 'in the evening' after=17:00. Returns slots "
                              "with id and a ready label to show. Do NOT call it when they pick one of the times "
                              "you already offered: call calendar_book with that id.")
        def calendar_free_slots(day: str | None = None, time: str | None = None, after: str | None = None,
                                before: str | None = None) -> dict:
            return call("calendar_free_slots", tools.calendar_free_slots, target(None), day=day, time=time,
                        after=after, before=before)

        @srv.tool(description="Book the slot the person chose (slot_id from calendar_free_slots results; match "
                              "their words like 'Tuesday at 14' to the offered label). "
                              "The invitation with the video link goes to their verified email. Never book a time "
                              "they did not choose.")
        def calendar_book(slot_id: str) -> dict:
            return call("calendar_book", tools.calendar_book, target(None), slot_id=str(slot_id)[:10])

        if "channel_handoff_link" not in seller.conf().get("disabled_tools", []):
            @srv.tool(description="Create a one-time link (valid 15 minutes) that lets the lead continue this same "
                                  "conversation in Telegram or on the website.")
            def channel_handoff_link(target_channel: Literal["telegram", "web"]) -> dict:
                return call("channel_handoff_link", tools.channel_handoff_link, target(None), target=target_channel)

    if p.role == "manager":
        @srv.tool(description="List recent active leads with score, company, market and handoff reason.")
        def leads_list(min_score: int = Field(0, ge=0, le=100), limit: int = Field(20, ge=1, le=100)) -> dict:
            return call("leads_list", tools.leads_list, None, min_score=min_score, limit=limit)

    return srv
