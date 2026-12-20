import asyncio

from ipc_sdk import Client, ModelConfig


async def main():
    async with Client(ModelConfig("mock")) as client:
        session = await client.create_session()
        result = await session.send("Meeting notes: review the draft on Friday.")
        print(result.text)
        print(await session.history())


if __name__ == "__main__":
    asyncio.run(main())
