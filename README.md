# paid-once

One call in your code. The work is done, the reply gets lost, the SDK tries again on its own. The work is done twice and your
code sees a normal success.

```
pip install "httpx<1" elevenlabs==3.0.0a1
python demo_elevenlabs.py
```

```
elevenlabs 3.0.0a1: one call in your code, the first reply is lost

connection closed without a reply   SDK alone                       with PaidOnce
  transcribe a file                 done 2x, success                done 1x, UnknownOutcome
  dub a video                       done 2x, success                done 1x, UnknownOutcome
  phone a customer                  done 2x, success                done 1x, UnknownOutcome

gateway answers 504                 SDK alone                       with PaidOnce
  transcribe a file                 done 2x, success                done 1x, UnknownOutcome
  dub a video                       done 2x, success                done 1x, UnknownOutcome
  phone a customer                  done 2x, success                done 1x, UnknownOutcome
```

The SDK is the real one. The provider is a local stand-in that does the work first and answers second. I do not know whether
ElevenLabs charges for a request whose reply is lost. The phone rings twice either way.

## What changed between the versions

| One lost reply | 2.86.0, stable | 3.0.0a1, alpha |
|---|---|---|
| Phone call, 504 | made twice | made twice |
| Phone call, connection closed | made once, error | **made twice** |
| Transcription or dubbing, 504 | done once, then a confusing 422 | **done twice** |
| Transcription or dubbing, connection closed | done once, error | **done twice** |

The ElevenLabs team found the first half of this before me. [#860](https://github.com/elevenlabs/elevenlabs-python/issues/860):
in 2.x a repeated form loses its fields, so the server refuses it. [#850](https://github.com/elevenlabs/elevenlabs-python/pull/850)
documents the retries and expects exactly one attempt after a closed connection. The alpha repairs the form and does repeat after
a closed connection. So the bug was also a brake, and the repair takes it off.

A server could tell a repeat from a new order if the SDK sent the same key with both. In 2.86.0, 5 of 235 POST methods take an
idempotency key, in the alpha 0 of 149. The generator behind the SDK
[can add one by itself](https://github.com/fern-api/fern/pull/17014), as a setting. That, plus a server that honors the key, is the
real fix. This repository is for the time until then.

## Use

```python
import httpx
from elevenlabs import ElevenLabs
from paid_once import Ledger, PaidOnce, intent

ledger = Ledger("calls.db")
client = ElevenLabs(httpx_client=httpx.Client(transport=PaidOnce(ledger), timeout=240))

client.conversational_ai.twilio.outbound_call(..., request_options=intent("reminder-4411"))
```

It sits under the SDK, so it also sees the attempts the SDK makes by itself.

- **The order has a name.** `reminder-4411` is what you want, not "attempt 2". The same name is never done twice, even if the text
  changed. Without a name, the same request is recognised by its content.
- **A clear refusal may be repeated.** 429, 422 or no connection at all: nothing was ordered.
- **A lost reply may not.** You get `UnknownOutcome`. Look in the call list or the history, then say what you found:
  `ledger.settle("reminder-4411", done=True)`.
- **Everything is written down before it leaves**, in an append-only SQLite table. Nothing is edited, so you can follow what
  happened and what it cost. Two workers with the same order: one request leaves.

```
python paid_once.py calls.db
```

```
done     sent 1  cost    250  POST /v1/text-to-speech/v1  body:5f0c...
unknown  sent 1  cost      0  POST /v1/convai/twilio/outbound-call  reminder-4411
2 orders, 250 credits, 1 with an unknown outcome
```

It exits with 1 while something is unknown. The ledger keeps names, hashes and costs, no text, audio or phone numbers.

## Limits

- It stops the second purchase. It cannot find out by itself whether the first one happened.
- Every POST is guarded, harmless ones too. Pass `guard=` to choose.
- Without names, two identical requests at the same moment look like one order, and the second is stopped.
- Synchronous client only.
- Streaming methods such as `text_to_speech.convert` are not repeated by these SDK versions. PaidOnce counts them as done when the
  first bytes arrive.
- I have not run it in production or against the real API.

## Tests

```
pip install pytest
python -m pytest
python break_it.py
```

50 tests, 5 of them against the installed SDK, run on 2.86.0 and 3.0.0a1. `break_it.py` breaks the code in 33 ways, one at a time,
to see whether the tests notice. They catch all 33.

Python 3.11+ and httpx. Not affiliated with ElevenLabs. Built with an AI coding agent. MIT license.
