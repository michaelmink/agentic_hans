"""Prüft die Telefon-Konfiguration:  uv run python -m agentic_hans.tools.calls check"""

import asyncio

from agentic_hans.tools import calls

sid, token, number, url = calls._env()
print("TWILIO_ACCOUNT_SID ", "✅" if sid else "❌ fehlt")
print("TWILIO_AUTH_TOKEN  ", "✅" if token else "❌ fehlt")
print("TWILIO_NUMBER      ", number or "❌ fehlt")
print("HANS_PUBLIC_URL    ", url or "– (Hans startet selbst einen Schnelltunnel)")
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
from agentic_hans.tools.calls import tunnel

print("cloudflared        ", tunnel.binary() or ("– (nicht nötig)" if url else "❌ nicht gefunden"))
if url:
    ok = asyncio.run(tunnel.reachable())
    print("Erreichbar         ", "✅" if ok else "❌ (läuft Hans? Tunnel?)")
