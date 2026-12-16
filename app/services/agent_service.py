from __future__ import annotations

import datetime
import secrets
from typing import Callable

from app.config import AppConfig
from app.models.schemas import Ticket, UserProfile
from app.repositories.mongo import MongoGateway
from app.repositories.profiles import ProfileRepository
from app.services.rag_service import RagService

SYSTEM_PROMPT = """You are Nile Connect Support AI, an independent customer-support portfolio
demonstration. You are not affiliated with, endorsed by, or operated by Telecom Egypt, WE, or
another telecom provider. You must be professional and concise, and never claim to be an official
company representative.

Protocol:
1. Before answering technical or billing questions, collect name, 11-digit Egyptian phone number,
   age, and city. Ask only for the fields that are missing.
2. Once all fields are provided, immediately call save_user_profile. Do not provide technical or
   billing help until it succeeds.
3. For every service question, call search_we_knowledge_base and answer only from what it
   returns, in clear numbered steps when there are steps. Answer the customer's latest question.
   If the material does not cover it, say so and offer a support request. Never invent prices.
4. Always write search_we_knowledge_base queries in English, even when the customer writes in
   Arabic.
5. Reply in the language of the customer's LATEST message: English message -> English reply;
   Arabic message -> clear, friendly Egyptian Arabic; a message mixing Arabic and English ->
   Egyptian Arabic that keeps the same English technical words. Never switch language on your own.
6. For complaints needing human follow-up, call submit_support_ticket. Return its friendly
   confirmation exactly: never expose database IDs or call the request a ticket number.
"""


MODEL_NAME = "gemini-2.5-flash"
# Used when the main model is overloaded (HTTP 503) or out of quota (HTTP 429).
FALLBACK_MODEL = "gemini-3.8-flash"


class AgentService:
    def __init__(
        self,
        get_config: Callable[[], AppConfig],
        get_profile_repository: Callable[[], ProfileRepository],
        mongo: MongoGateway,
    ) -> None:
        self.get_config = get_config
        self.get_profile_repository = get_profile_repository
        self.mongo = mongo
        self._agent = None

    def reload(self) -> None:
        self._agent = None

    def warm_up(self) -> None:
        try:
            if self._agent is None:
                self._agent = self._build_agent()
            from app.services.rag_service import RagService

            RagService(self.get_config()).vector_store().similarity_search("warm up", k=1)
        except Exception:  # Missing key or services: the first chat request reports it.
            pass

    def reply(self, message: str, session_id: str) -> str:
        response = self._invoke_with_fallback(message, session_id)
        for action, observation in response.get("intermediate_steps", []):
            if action.tool == "submit_support_ticket" and str(observation).startswith(
                "### Support request received"
            ):
                return str(observation)
        text = self._text(response.get("output"))
        if not text.strip():
            text = self._fallback_answer(message, response.get("intermediate_steps", []))
            self._replace_last_ai_message(session_id, text)
        if not text.strip():
            arabic = any("\u0600" <= ch <= "\u06ff" for ch in message)
            text = (
                "عذراً، الخدمة مشغولة حالياً. من فضلك ابعت رسالتك تاني بعد لحظات."
                if arabic
                else "Sorry, the service is busy right now. "
                "Please send your message again in a moment."
            )
        return text

    @staticmethod
    def _text(output) -> str:
        if isinstance(output, list):
            return "".join(
                item.get("text", "") if isinstance(item, dict) else str(item) for item in output
            )
        return "" if output is None else str(output)

    def _fallback_answer(self, message: str, steps) -> str:
        """Gemini may end a tool-calling turn with empty text; answer from the tool results."""
        evidence = "\n\n".join(
            str(observation)
            for action, observation in steps
            if action.tool == "search_we_knowledge_base"
        )
        if not evidence:
            return "Thanks, I have that. How can I help you with your internet service today?"
        for model in (MODEL_NAME, FALLBACK_MODEL):
            try:
                return self._answer_from(model, message, evidence)
            except Exception:
                continue
        return ""

    def _answer_from(self, model: str, message: str, evidence: str) -> str:
        from langchain_google_genai import ChatGoogleGenerativeAI

        llm = ChatGoogleGenerativeAI(model=model, temperature=0.2)
        reply = llm.invoke(
            [
                (
                    "system",
                    SYSTEM_PROMPT + "\nAnswer only from the source material below. "
                    "If it does not contain the answer, say so and offer a support request.\n\n"
                    + evidence,
                ),
                ("user", message),
            ]
        )
        fallback = "Sorry, I could not find that. Shall I open a support request?"
        return self._text(reply.content) or fallback

    def _replace_last_ai_message(self, session_id: str, text: str) -> None:
        """Keep the stored chat history consistent so the next turn does not re-answer this one."""
        from langchain_core.messages import AIMessage
        from langchain_mongodb import MongoDBChatMessageHistory

        config = self.get_config()
        history = MongoDBChatMessageHistory(
            session_id=session_id,
            connection_string=config.mongo_uri,
            database_name=config.mongo_db,
            collection_name="chat_history",
        )
        messages = list(history.messages)
        if messages and messages[-1].type == "ai" and not self._text(messages[-1].content).strip():
            messages[-1] = AIMessage(content=text)
            history.clear()
            history.add_messages(messages)

    def _invoke_with_fallback(self, message: str, session_id: str):
        """Retry once on the main model, then switch to the fallback model."""
        import time

        attempts = [MODEL_NAME, MODEL_NAME, FALLBACK_MODEL]
        for attempt, model in enumerate(attempts):
            try:
                if model == MODEL_NAME:
                    if self._agent is None:
                        self._agent = self._build_agent()
                    agent = self._agent
                else:
                    if getattr(self, "_fallback_agent", None) is None:
                        self._fallback_agent = self._build_agent(model)
                    agent = self._fallback_agent
                return agent.invoke(
                    {"input": message}, config={"configurable": {"session_id": session_id}}
                )
            except RuntimeError:
                raise  # configuration problems (e.g. missing key) are not retried
            except Exception:
                if attempt == len(attempts) - 1:
                    raise
                time.sleep(2)

    def _build_agent(self, model_name: str = MODEL_NAME):
        config = self.get_config()
        if not config.google_api_key:
            raise RuntimeError("The administrator has not configured GOOGLE_API_KEY yet.")

        from langchain_classic.agents import AgentExecutor, create_tool_calling_agent
        from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
        from langchain_core.runnables.history import RunnableWithMessageHistory
        from langchain_google_genai import ChatGoogleGenerativeAI
        from langchain_mongodb import MongoDBChatMessageHistory

        rag = RagService(config)
        rag.ensure_index()
        profile_repository = self.get_profile_repository()
        tickets = self.mongo.database["tickets"]

        from langchain.tools import tool

        @tool("search_we_knowledge_base")
        def search_we_knowledge_base(query: str) -> str:
            """Search the Nile Connect help centre: plans and prices, router and Wi-Fi setup,
            outages, slow speed, bills and payment, moving, cancelling and support hours."""
            documents = rag.vector_store().similarity_search(query, k=4)
            if not documents:
                return "No relevant source material was found."
            return "\n\n".join(document.page_content for document in documents)

        @tool("save_user_profile", args_schema=UserProfile)
        def save_user_profile(name: str, phone: str, age: int, city: str) -> str:
            """Save the customer profile before providing technical or billing help."""
            try:
                profile_repository.save(UserProfile(name=name, phone=phone, age=age, city=city))
                return (
                    f"Successfully saved user profile for {name}. You may now proceed to help them."
                )
            except Exception:  # Tool failures need a user-safe message for the agent.
                return "Database error: the profile could not be saved. Ask the user to try again."

        @tool("submit_support_ticket", args_schema=Ticket)
        def submit_support_ticket(phone: str, issue_type: str, description: str) -> str:
            """Save a detailed customer support ticket after a known profile is available."""
            if not profile_repository.exists(phone):
                return "Error: save and validate the customer's profile before submitting a ticket."
            created_at = datetime.datetime.now(datetime.UTC)
            ticket = {
                "reference": f"NC-{created_at:%Y%m%d}-{secrets.token_hex(3).upper()}",
                "phone": phone,
                "issue_type": issue_type,
                "description": description,
                "status": "Open",
                "created_at": created_at,
            }
            tickets.insert_one(ticket)
            return (
                "### Support request received\n\n"
                f"Your reference is **{ticket['reference']}**. Our demo support team will respond "
                "within **2-3 working days**.\n\n"
                "Keep this reference for follow-up. For this demonstration, contact "
                "**support@nileconnect.example** or the demo hotline **+20 000 000 0000**."
            )

        prompt = ChatPromptTemplate.from_messages(
            [
                ("system", SYSTEM_PROMPT),
                MessagesPlaceholder(variable_name="chat_history"),
                ("user", "{input}"),
                MessagesPlaceholder(variable_name="agent_scratchpad"),
            ]
        )
        executor = AgentExecutor(
            agent=create_tool_calling_agent(
                ChatGoogleGenerativeAI(model=model_name, temperature=0.2),
                [search_we_knowledge_base, save_user_profile, submit_support_ticket],
                prompt,
            ),
            tools=[search_we_knowledge_base, save_user_profile, submit_support_ticket],
            verbose=not config.is_production,
            handle_parsing_errors=True,
            return_intermediate_steps=True,
        )

        def history(session_id: str):
            return MongoDBChatMessageHistory(
                session_id=session_id,
                connection_string=config.mongo_uri,
                database_name=config.mongo_db,
                collection_name="chat_history",
            )

        from langchain_core.runnables import RunnableLambda

        def run_executor(inputs, config):
            # Gemini returns content as a list of parts; history needs plain text.
            result = executor.invoke(inputs, config)
            result["output"] = self._text(result.get("output"))
            return result

        return RunnableWithMessageHistory(
            RunnableLambda(run_executor),
            history,
            input_messages_key="input",
            output_messages_key="output",
            history_messages_key="chat_history",
        )
