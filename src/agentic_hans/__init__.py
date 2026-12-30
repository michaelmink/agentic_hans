"""HANS – persönlicher KI-Assistent über WhatsApp."""


def main() -> None:
    import asyncio

    from agentic_hans import whatsapp

    asyncio.run(whatsapp.main())
