import hashlib
import hmac
import json
import time

import pytest
import stripe
from fastapi.testclient import TestClient

from app import main

WEBHOOK_SECRET = "whsec_test_secret"


@pytest.fixture(autouse=True)
def _env_and_reset(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    main._idempotency_store.clear()


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def stripe_calls(monkeypatch):
    """Replace the Stripe call with a fake and record every invocation."""
    calls = []

    def fake_create(req, idempotency_key):
        calls.append((req, idempotency_key))
        return {"id": f"pi_test_{len(calls)}", "status": "succeeded", "amount": req.amount, "currency": req.currency}

    monkeypatch.setattr(main, "create_payment_intent", fake_create)
    return calls


def sign(payload: bytes, secret: str = WEBHOOK_SECRET, ts: int | None = None) -> str:
    """Build a Stripe-Signature header: t=<ts>,v1=HMAC_SHA256(secret, "<ts>.<payload>")."""
    ts = ts or int(time.time())
    digest = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def event_payload(event_type="payment_intent.succeeded") -> bytes:
    return json.dumps({
        "id": "evt_test_1",
        "object": "event",
        "type": event_type,
        "data": {"object": {"id": "pi_test_1", "object": "payment_intent"}},
    }).encode()


# --- Payments ----------------------------------------------------------------

def test_create_payment_success(client, stripe_calls):
    r = client.post("/payments", json={"amount": 2000}, headers={"Idempotency-Key": "key-1"})
    assert r.status_code == 201
    assert r.json() == {"id": "pi_test_1", "status": "succeeded", "amount": 2000, "currency": "usd"}
    assert len(stripe_calls) == 1


def test_missing_idempotency_key_rejected(client, stripe_calls):
    r = client.post("/payments", json={"amount": 2000})
    assert r.status_code == 422
    assert stripe_calls == []


def test_duplicate_request_charges_once(client, stripe_calls):
    headers = {"Idempotency-Key": "key-dup"}
    first = client.post("/payments", json={"amount": 500}, headers=headers)
    second = client.post("/payments", json={"amount": 500}, headers=headers)
    assert first.json() == second.json()
    assert len(stripe_calls) == 1  # Stripe was hit only once


def test_same_key_different_body_conflicts(client, stripe_calls):
    headers = {"Idempotency-Key": "key-conflict"}
    client.post("/payments", json={"amount": 500}, headers=headers)
    r = client.post("/payments", json={"amount": 9999}, headers=headers)
    assert r.status_code == 409
    assert len(stripe_calls) == 1


def test_stripe_failure_is_not_cached_so_retry_works(client, monkeypatch):
    attempts = {"n": 0}

    def flaky(req, idempotency_key):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise stripe.APIConnectionError("network down")
        return {"id": "pi_ok", "status": "succeeded", "amount": req.amount, "currency": req.currency}

    monkeypatch.setattr(main, "create_payment_intent", flaky)
    headers = {"Idempotency-Key": "key-retry"}
    assert client.post("/payments", json={"amount": 100}, headers=headers).status_code == 502
    assert client.post("/payments", json={"amount": 100}, headers=headers).status_code == 201


# --- Webhooks ----------------------------------------------------------------

def test_webhook_valid_signature_accepted(client):
    payload = event_payload()
    r = client.post("/webhooks/stripe", content=payload, headers={"Stripe-Signature": sign(payload)})
    assert r.status_code == 200
    assert r.json() == {"received": True}


def test_webhook_wrong_signature_rejected(client):
    payload = event_payload()
    bad = sign(payload, secret="whsec_wrong")
    r = client.post("/webhooks/stripe", content=payload, headers={"Stripe-Signature": bad})
    assert r.status_code == 400


def test_webhook_tampered_payload_and_missing_header_rejected(client):
    payload = event_payload()
    header = sign(payload)
    tampered = payload.replace(b"pi_test_1", b"pi_evil_9")
    assert client.post("/webhooks/stripe", content=tampered, headers={"Stripe-Signature": header}).status_code == 400
    assert client.post("/webhooks/stripe", content=payload).status_code == 400
