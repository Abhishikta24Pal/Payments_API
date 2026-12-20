"""Mini payments API: Stripe test-mode PaymentIntents, idempotency, signed webhooks."""
""" Trying to add a change in this file to learn about PR Request and changes """
import hashlib
import json
import logging
import os
import threading

import stripe
from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

logger = logging.getLogger("payments")
app = FastAPI(title="Mini Payments API")


class PaymentRequest(BaseModel):
    amount: int = Field(gt=0, description="Amount in the smallest currency unit (e.g. cents)")
    currency: str = Field(default="usd", min_length=3, max_length=3)
    payment_method: str = Field(default="pm_card_visa", description="Stripe test payment method")


# --- Idempotency store -------------------------------------------------------
# key -> (sha256 of request body, response dict)
# In-memory on purpose (see README tradeoffs). Swap for Redis/Postgres in prod.
_idempotency_store: dict[str, tuple[str, dict]] = {}
_lock = threading.Lock()


def _fingerprint(req: PaymentRequest) -> str:
    body = json.dumps(req.model_dump(), sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def create_payment_intent(req: PaymentRequest, idempotency_key: str) -> dict:
    """Thin wrapper around Stripe so tests can mock a single function."""
    stripe.api_key = os.environ["STRIPE_SECRET_KEY"]
    intent = stripe.PaymentIntent.create(
        amount=req.amount,
        currency=req.currency.lower(),
        payment_method=req.payment_method,
        confirm=True,
        automatic_payment_methods={"enabled": True, "allow_redirects": "never"},
        # Also pass the key to Stripe: protects us even if our local store is lost.
        idempotency_key=idempotency_key,
    )
    return {"id": intent["id"], "status": intent["status"], "amount": intent["amount"], "currency": intent["currency"]}


@app.post("/payments", status_code=201)
def create_payment(req: PaymentRequest, idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=255)):
    fingerprint = _fingerprint(req)

    # One global lock: simple and correct, but serialises Stripe calls (README tradeoff).
    with _lock:
        saved = _idempotency_store.get(idempotency_key)
        if saved:
            saved_fp, saved_response = saved
            if saved_fp != fingerprint:
                raise HTTPException(409, "Idempotency-Key was already used with a different request body")
            return saved_response

        try:
            response = create_payment_intent(req, idempotency_key)
        except stripe.StripeError as exc:
            # Failures are NOT cached, so the client can safely retry with the same key.
            logger.warning("Stripe error: %s", exc)
            raise HTTPException(502, "Payment provider error")

        _idempotency_store[idempotency_key] = (fingerprint, response)
        return response


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request, stripe_signature: str | None = Header(default=None, alias="Stripe-Signature")):
    if not stripe_signature:
        raise HTTPException(400, "Missing Stripe-Signature header")

    payload = await request.body()  # must be the RAW bytes; re-serialised JSON breaks the signature
    try:
        event = stripe.Webhook.construct_event(payload, stripe_signature, os.environ["STRIPE_WEBHOOK_SECRET"])
    except ValueError:
        raise HTTPException(400, "Invalid payload")
    except stripe.SignatureVerificationError:
        raise HTTPException(400, "Invalid signature")

    if event["type"] == "payment_intent.succeeded":
        logger.info("Payment succeeded: %s", event["data"]["object"]["id"])
    elif event["type"] == "payment_intent.payment_failed":
        logger.warning("Payment failed: %s", event["data"]["object"]["id"])

    return {"received": True}
