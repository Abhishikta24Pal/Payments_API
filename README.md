# Mini Payments API

A small FastAPI service that creates payments in **Stripe test mode**, protects against duplicate charges with **idempotency keys**, and receives **signed Stripe webhooks**.

Built as a learning project to practise the parts of payments engineering that matter most: not charging twice, and not trusting unverified input.

## What it does

| Endpoint | Purpose |
|---|---|
| `POST /payments` | Creates and confirms a Stripe `PaymentIntent`. Requires an `Idempotency-Key` header. |
| `POST /webhooks/stripe` | Receives Stripe events. Rejects anything whose `Stripe-Signature` does not verify. |

Example:

```bash
curl -X POST localhost:8000/payments \
  -H "Idempotency-Key: order-1234" \
  -H "Content-Type: application/json" \
  -d '{"amount": 2000, "currency": "usd"}'
```

Sending the same request again with the same key returns the **same response** and does **not** create a second charge.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # add your Stripe *test* keys
export $(cat .env | xargs)
uvicorn app.main:app --reload

# in another terminal, forward webhooks locally:
stripe listen --forward-to localhost:8000/webhooks/stripe
```

Run the tests (no Stripe account or network needed, Stripe is mocked):

```bash
pytest -q
```

## Why idempotency

Networks fail. If a client sends a payment request and the connection drops before the response arrives, it cannot tell whether the charge happened. Retrying blindly risks charging the customer twice; not retrying risks losing the order.

An idempotency key makes retries safe: the client generates one unique key per logical payment and reuses it on every retry. The server guarantees that one key means at most one charge.

How this project handles it:

1. **Same key, same body:** return the stored response, never call Stripe again.
2. **Same key, different body:** return `409 Conflict`. This is almost always a client bug, and silently returning the old result would hide it.
3. **Stripe error:** the failure is *not* stored, so the client can retry with the same key.
4. **Defence in depth:** the key is also passed to Stripe's own `idempotency_key` parameter, so a duplicate is blocked even if our local store is lost.

## Webhook security

Anyone can POST to a public URL, so the endpoint verifies the `Stripe-Signature` header (HMAC-SHA256 over the timestamp and the raw body) using `stripe.Webhook.construct_event`. Two details that are easy to get wrong:

- The signature is computed over the **raw request bytes**. Parsing and re-serialising the JSON first would break verification, so the handler reads `request.body()` directly.
- Stripe's library also rejects stale timestamps, which limits replay attacks.

## Tradeoffs I chose

| Decision | Why | What I gave up |
|---|---|---|
| **In-memory idempotency store** | Zero setup, easy to test, keeps the code readable. | State is lost on restart and is not shared across multiple workers. Production would use Redis or Postgres with a unique constraint and a TTL (e.g. 24h). |
| **One global lock around the Stripe call** | Guarantees two concurrent requests with the same key cannot both reach Stripe. Simple to reason about. | Payments are serialised, so throughput is low. A per-key lock or a DB row lock would scale better. |
| **Don't cache failures** | Lets clients retry after a network or provider error. | A request that failed *after* Stripe processed it relies on Stripe's own idempotency to stay safe, which is why the key is forwarded. |
| **Stripe mocked in tests** | Fast, deterministic, no network or secrets in CI. | Tests do not prove the real Stripe API call works. That was checked manually in test mode. |
| **Webhook handler only logs events** | Keeps the scope small. | A real system would update order state, and must handle duplicate and out-of-order events (webhooks are delivered at least once). |

## What I would do next

- Persist idempotency records in a database, with expiry.
- Store payment status updated from webhooks, and make the handler idempotent by event ID.
- Add structured logging and request IDs.
- Add rate limiting and authentication on `/payments`.

## Project layout

```
app/main.py            API, idempotency logic, webhook verification
tests/test_payments.py 8 tests (success, duplicate, conflict, retry, webhook valid/invalid/tampered)
.github/workflows/     CI: runs pytest on every push
```

## Manual verification (Stripe test mode)

Ran the API locally with a Stripe test key and sent the same request twice with the same `Idempotency-Key`.
Both responses returned the same PaymentIntent ID, and the Stripe Dashboard showed exactly one payment.
