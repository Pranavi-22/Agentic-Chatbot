"""
LangChain agent integration for tool-driven RAG orchestration.

Phase-1 scope:
- Tool 1: knowledge base search (vector retrieval)
- Tool 2: training ticket creation (persisted in DB)
- Tool 3: training ticket lookup by ticket id
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from typing import Any, Dict, List
from urllib.parse import urlparse

import requests
from fastapi import HTTPException
from langchain.agents import create_agent
from langchain.tools import tool

from app.core.enums import DataClassification, LLMProvider
from app.core.schemas import AgentQueryRequest, AgentQueryResponse
from app.rag.engine import RAGEngine


class LangChainAgentRunner:
    """LangChain-based wrapper that orchestrates retrieval + ticket fallback tools."""

    def __init__(self, rag_engine: RAGEngine):
        self.rag_engine = rag_engine

    @staticmethod
    def _zammad_enabled() -> bool:
        return os.getenv("ZAMMAD_ENABLED", "false").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    @staticmethod
    def _zammad_headers() -> Dict[str, str]:
        token = os.getenv("ZAMMAD_API_TOKEN", "").strip()
        if not token:
            raise HTTPException(
                status_code=500,
                detail="ZAMMAD_API_TOKEN is not configured.",
            )
        return {
            "Authorization": f"Token token={token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    @staticmethod
    def _zammad_base_url() -> str:
        base_url = os.getenv("ZAMMAD_BASE_URL", "").strip().rstrip("/")
        if not base_url:
            raise HTTPException(
                status_code=500,
                detail="ZAMMAD_BASE_URL is not configured.",
            )
        return base_url

    @staticmethod
    def _parse_zammad_ticket_id(link: str) -> str | None:
        if not link:
            return None
        parsed = urlparse(link)
        path_parts = [p for p in parsed.path.split("/") if p]
        fragment_parts = [p for p in parsed.fragment.split("/") if p]
        # Typical links: /#ticket/zoom/12345 or /ticket/zoom/12345
        for parts in (fragment_parts, path_parts):
            for i, part in enumerate(parts):
                if part == "zoom" and i + 1 < len(parts) and parts[i + 1].isdigit():
                    return parts[i + 1]
        for parts in (fragment_parts, path_parts):
            if parts and parts[-1].isdigit():
                return parts[-1]
        return None

    def _create_zammad_ticket(
        self,
        question: str,
        reason: str,
        requester_email: str | None = None,
    ) -> Dict[str, Any]:
        base_url = self._zammad_base_url()
        payload: Dict[str, Any] = {
            "title": f"Training request: {question[:110]}",
            "group": os.getenv("ZAMMAD_GROUP", "Users"),
            "priority": os.getenv("ZAMMAD_PRIORITY", "2 normal"),
            "article": {
                "subject": "RAG training request",
                "body": (
                    f"Question: {question}\n\n"
                    f"Reason: {reason}\n\n"
                    f"Requested by: {requester_email or 'unknown user'}"
                ),
                "type": "note",
                "internal": False,
            },
        }
        default_customer = (
            os.getenv("ZAMMAD_DEFAULT_CUSTOMER", "")
            or os.getenv("ZAMMAD_DEFAULT_CUSTOMER_EMAIL", "")
        ).strip()
        candidate_customers = []
        if (requester_email or "").strip():
            candidate_customers.append(requester_email.strip())
        if default_customer and default_customer not in candidate_customers:
            candidate_customers.append(default_customer)
        candidate_customers.append("")

        response = None
        for candidate in candidate_customers:
            current_payload = dict(payload)
            if candidate:
                current_payload["customer"] = candidate
            response = requests.post(
                f"{base_url}/api/v1/tickets",
                headers=self._zammad_headers(),
                json=current_payload,
                timeout=float(os.getenv("ZAMMAD_TIMEOUT_SECONDS", "15")),
            )
            if response.status_code < 400:
                break
            # Retry on customer lookup failures with fallback customer/no customer.
            body_text = (response.text or "").lower()
            if response.status_code == 422 and "customer" in body_text and "lookup value" in body_text:
                continue
            break

        if response is None:
            raise HTTPException(status_code=500, detail="Zammad ticket creation failed: no response")
        if response.status_code >= 400:
            raise HTTPException(
                status_code=500,
                detail=f"Zammad ticket creation failed: {response.status_code} {response.text}",
            )
        data = response.json()
        ticket_id = str(data.get("id", "")).strip()
        ticket_number = str(data.get("number", "")).strip() or ticket_id
        ticket_link = f"{base_url}/#ticket/zoom/{ticket_id}" if ticket_id else base_url
        return {
            "external_ticket_id": ticket_id,
            "external_ticket_number": ticket_number,
            "link": ticket_link,
            "status": str(data.get("state", "open")),
        }

    def _get_zammad_ticket_status(self, ticket_id: str) -> str | None:
        if not ticket_id:
            return None
        base_url = self._zammad_base_url()
        response = requests.get(
            f"{base_url}/api/v1/tickets/{ticket_id}",
            headers=self._zammad_headers(),
            timeout=float(os.getenv("ZAMMAD_TIMEOUT_SECONDS", "15")),
        )
        if response.status_code >= 400:
            return None
        data = response.json()
        return str(data.get("state", "")).strip() or None

    @staticmethod
    def _model_string(llm_provider: LLMProvider) -> str:
        if llm_provider == LLMProvider.OPENAI:
            return f"openai:{os.getenv('OPENAI_MODEL', 'gpt-4o-mini')}"
        raise HTTPException(
            status_code=400,
            detail=(
                "LangChain agent prototype currently supports llm_provider='openai' only. "
                "Use /rag/query for other providers."
            ),
        )

    @staticmethod
    def _extract_answer(agent_output: Dict[str, Any]) -> str:
        messages = agent_output.get("messages") or []
        for message in reversed(messages):
            msg_type = getattr(message, "type", "")
            if msg_type == "ai":
                content = getattr(message, "content", "")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    joined = []
                    for item in content:
                        if isinstance(item, dict) and item.get("text"):
                            joined.append(str(item["text"]))
                    if joined:
                        return "\n".join(joined)
        return "No response generated."

    def run(
        self,
        request: AgentQueryRequest,
        user_id: str,
        user_email: str | None = None,
    ) -> AgentQueryResponse:
        classifications = request.classification_filter or [DataClassification.PUBLIC]
        self.rag_engine._validate_llm_access(request.llm_provider, classifications)

        state: Dict[str, Any] = {"sources": [], "ticket": None}
        model = self._model_string(request.llm_provider)
        vector_db = self.rag_engine.vector_db

        # Fast path: if user references an existing ticket id, fetch it directly.
        ticket_ref = re.search(r"\b(TRN-[A-F0-9]{8})\b", request.question.upper())
        if ticket_ref:
            ticket_id = ticket_ref.group(1)
            existing = vector_db.get_training_ticket(ticket_id)
            if existing:
                zammad_ticket_id = self._parse_zammad_ticket_id(existing.get("link", ""))
                if self._zammad_enabled() and zammad_ticket_id:
                    zammad_status = self._get_zammad_ticket_status(zammad_ticket_id)
                    if zammad_status:
                        existing["status"] = zammad_status
                return AgentQueryResponse(
                    answer=(
                        f"Ticket {ticket_id} is currently '{existing.get('status', 'open')}'. "
                        f"Reason: {existing.get('reason')}\n\nTicket Link: {existing.get('link')}"
                    ),
                    mode="action_only",
                    ticket=existing,
                )

        explicit_ticket_request = bool(
            re.search(
                r"\b(create|open|raise|submit)\b.{0,24}\b(ticket|case|request)\b",
                request.question.lower(),
            )
        )
        if explicit_ticket_request and request.create_ticket_on_unresolved:
            ticket_id = f"TRN-{str(uuid.uuid4())[:8].upper()}"
            link = os.getenv("TRAINING_TICKET_BASE_URL", "https://demo-tickets.local/tickets")
            status = "open"
            if self._zammad_enabled():
                zammad = self._create_zammad_ticket(
                    question=request.question,
                    reason="User explicitly requested ticket creation.",
                    requester_email=user_email,
                )
                link = zammad["link"]
                status = zammad["status"]

            ticket = vector_db.create_training_ticket(
                ticket_id=ticket_id,
                question=request.question,
                reason="User explicitly requested ticket creation.",
                requested_by=user_id,
                link=link if self._zammad_enabled() else f"{link.rstrip('/')}/{ticket_id}",
                status=status,
            )
            return AgentQueryResponse(
                answer=(
                    f"A training ticket has been created as requested.\n\n"
                    f"Ticket Link: {ticket.get('link')}"
                ),
                mode="action_only",
                ticket=ticket,
            )

        @tool
        def knowledge_base_search(user_question: str) -> str:
            """Search internal knowledge base and return top relevant chunks."""
            query_embedding = self.rag_engine.get_query_embedding(user_question)
            results = self.rag_engine.vector_db.similarity_search(
                query_embedding=query_embedding,
                classifications=[c.value for c in classifications],
                top_k=min(max(request.top_k, 1), 8),
                min_similarity=request.min_similarity,
                source_id=request.source_id,
            )
            state["sources"] = results
            if not results:
                return "NO_RESULTS"

            compact = []
            for row in results[:5]:
                compact.append(
                    {
                        "source_id": row.get("source_id"),
                        "section": (row.get("chunk_metadata") or {}).get("section"),
                        "heading": (row.get("chunk_metadata") or {}).get("heading"),
                        "similarity": row.get("similarity"),
                        "content": (row.get("content") or "")[:500],
                    }
                )
            return json.dumps(compact, default=str)

        @tool
        def lookup_training_ticket(ticket_id: str) -> str:
            """Get details for a previously created training ticket (format: TRN-XXXXXXXX)."""
            ticket = vector_db.get_training_ticket(ticket_id.upper().strip())
            if not ticket:
                return "TICKET_NOT_FOUND"
            state["ticket"] = ticket
            return json.dumps(ticket, default=str)

        @tool
        def create_training_ticket(reason: str) -> str:
            """Create a training ticket when internal knowledge is insufficient."""
            if not request.create_ticket_on_unresolved:
                return "TICKET_CREATION_DISABLED"

            ticket_id = f"TRN-{str(uuid.uuid4())[:8].upper()}"
            link = os.getenv("TRAINING_TICKET_BASE_URL", "https://demo-tickets.local/tickets")
            status = "open"
            if self._zammad_enabled():
                zammad = self._create_zammad_ticket(
                    question=request.question,
                    reason=reason,
                    requester_email=user_email,
                )
                link = zammad["link"]
                status = zammad["status"]

            ticket = vector_db.create_training_ticket(
                ticket_id=ticket_id,
                question=request.question,
                reason=reason,
                requested_by=user_id,
                link=link if self._zammad_enabled() else f"{link.rstrip('/')}/{ticket_id}",
                status=status,
            )
            state["ticket"] = ticket
            return json.dumps(ticket, default=str)

        system_prompt = (
            "You are an enterprise compliance assistant agent.\n"
            "Workflow rules:\n"
            "1) If user asks about a ticket id (TRN-XXXXXXXX), call lookup_training_ticket first.\n"
            "2) If user explicitly asks to create/open/raise a ticket, call create_training_ticket immediately.\n"
            "3) For knowledge questions, always call knowledge_base_search first.\n"
            "4) If search returns NO_RESULTS or weak context and ticket creation is allowed, "
            "call create_training_ticket with a concise reason.\n"
            "5) If context exists, answer strictly from internal context and cite section/heading when possible.\n"
            "6) If context is insufficient, explicitly say so and include ticket link if created.\n"
        )

        messages: List[Dict[str, str]] = []
        if request.chat_history:
            for turn in request.chat_history[-12:]:
                role = turn.get("role")
                content = (turn.get("content") or "").strip()
                if role in {"user", "assistant"} and content:
                    messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": request.question})

        try:
            agent = create_agent(
                model=model,
                tools=[knowledge_base_search, lookup_training_ticket, create_training_ticket],
                system_prompt=system_prompt,
            )
            output = None
            retryable_markers = (
                "bad record mac",
                "ssl error",
                "tlsv1 alert",
                "connection reset",
                "remote protocol error",
                "temporarily unavailable",
            )
            for attempt in range(3):
                try:
                    output = agent.invoke({"messages": messages})
                    break
                except Exception as invoke_exc:
                    text = str(invoke_exc).lower()
                    is_retryable = any(marker in text for marker in retryable_markers)
                    if not is_retryable or attempt == 2:
                        raise
                    time.sleep(0.8 * (attempt + 1))
            if output is None:
                raise RuntimeError("Agent returned no output after retries.")
            answer = self._extract_answer(output)
        except ImportError as exc:
            raise HTTPException(
                status_code=500,
                detail=(
                    "LangChain OpenAI integration dependency is missing. "
                    "Install `langchain-openai` in backend environment."
                ),
            ) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Agent execution failed: {exc}") from exc

        mode = "qa_action" if state.get("ticket") else "qa"
        return AgentQueryResponse(
            answer=answer,
            mode=mode,
            sources=state.get("sources") or [],
            ticket=state.get("ticket"),
        )
