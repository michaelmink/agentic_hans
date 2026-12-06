"""Prüft die Telefon-Konfiguration:  uv run python -m agentic_hans.tools.calls check"""

import asyncio

from agentic_hans.tools import calls

sid, token, number, url = calls._env()
print("TWILIO_ACCOUNT_SID ", "✅" if sid else "❌ fehlt")
print("TWILIO_AUTH_TOKEN  ", "✅" if token else "❌ fehlt")
print("TWILIO_NUMBER      ", number or "❌ fehlt")
print("HANS_PUBLIC_URL    ", url or "❌ fehlt")
if sid and token:
    try:
        client = calls.twilio_client()
        owned = {n.phone_number: n for n in client.incoming_phone_numbers.list(limit=20)}
        verified = {n.phone_number for n in client.outgoing_caller_ids.list(limit=20)}
        print("Twilio-Login        ✅")
        if number in owned:
            want = calls.public_url("/calls/incoming") if url else None
            hook = owned[number].voice_url
            print("Nummer              ✅ Twilio-Nummer (Anrufe raus und rein)")
            print("Voice-Webhook      ", "✅" if hook == want else f"⚠️  ist {hook!r}, sollte {want!r} sein")
        elif number in verified:
            print("Nummer              ✅ bestätigte Caller ID (nur ausgehende Anrufe)")
        else:
            print("Nummer              ❌ weder Twilio-Nummer noch bestätigte Caller ID")
    except Exception as e:
        print("Twilio-Login        ❌", str(e)[:200])
if url:
    import aiohttp

    async def probe() -> None:
        async with aiohttp.ClientSession() as s:
            try:
                async with s.post(calls.public_url("/calls/incoming"), timeout=aiohttp.ClientTimeout(total=10)) as r:
                    # 403 = Server erreichbar, lehnt nur die fehlende Twilio-Signatur ab
                    print("Tunnel             ", "✅ erreichbar" if r.status == 403 else f"⚠️  HTTP {r.status}")
            except Exception as e:
                print("Tunnel              ❌", type(e).__name__, str(e)[:150], "(läuft Hans?)")

    asyncio.run(probe())
