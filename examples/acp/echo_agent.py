"""Minimal text-only ACP agent over stdin/stdout."""

import asyncio
from uuid import uuid4

from acp import Agent, Client, PROTOCOL_VERSION, run_agent, schema


class EchoAgent(Agent):
    def on_connect(self, conn: Client) -> None:
        self.client = conn

    async def initialize(self, protocol_version, **kwargs):
        return schema.InitializeResponse(protocol_version=PROTOCOL_VERSION)

    async def new_session(self, cwd, **kwargs):
        return schema.NewSessionResponse(session_id=uuid4().hex)

    async def say(self, session_id, text):
        await self.client.session_update(
            session_id=session_id,
            update=schema.AgentMessageChunk(content=schema.TextContentBlock(type="text", text=text)),
        )

    async def prompt(self, session_id, prompt, **kwargs):
        for block in prompt:
            if block.type == "text":
                await self.say(session_id, block.text)
        return schema.PromptResponse(stop_reason="end_turn")


if __name__ == "__main__":
    asyncio.run(run_agent(EchoAgent()))
