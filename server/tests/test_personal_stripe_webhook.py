"""Stripe events for a personal subscription, delivered to the webhook route as
Stripe sends them: a signed JSON body, applied to a real database.

Stripe's API and the email provider are the only fakes. What a subscriber is
entitled to is read back the way the app reads it, through plan resolution.
"""

import hashlib
import hmac
import json
import secrets
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import stripe
from app.api.subscription import config, webhook
from app.database.models import (
    Referral,
    ReferralStatus,
    Subscription,
    SubscriptionPlan,
    SubscriptionStatus,
    User,
)
from app.helpers.subscription_limits import get_user_subscription_plan
from app.main import app
from fastapi.testclient import TestClient
from tests.db import DatabaseTestCase

SECRET = "whsec_test_secret"
PRICE = "price_test_researcher_monthly"
DAY = 24 * 60 * 60


def sign(body: bytes, secret: str = SECRET) -> str:
    timestamp = int(time.time())
    digest = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


def event(event_type: str, obj: dict) -> dict:
    return {
        "id": f"evt_{secrets.token_hex(8)}",
        "object": "event",
        "type": event_type,
        "data": {"object": obj},
    }


def subscription_event(
    kind: str, subscription_id: str, customer: str, *, price: str = PRICE, **fields
) -> dict:
    now = int(time.time())
    return event(
        f"customer.subscription.{kind}",
        {
            "id": subscription_id,
            "object": "subscription",
            "customer": customer,
            "status": "active",
            "cancel_at_period_end": False,
            "cancel_at": None,
            "canceled_at": None,
            "metadata": {},
            "items": {
                "object": "list",
                "data": [
                    {
                        "id": "si_test",
                        "object": "subscription_item",
                        "price": {"id": price, "object": "price"},
                        "quantity": 1,
                        "current_period_start": now,
                        "current_period_end": now + 30 * DAY,
                    }
                ],
            },
            **fields,
        },
    )


def invoice_event(kind: str, subscription_id: str, customer: str) -> dict:
    return event(
        f"invoice.{kind}",
        {
            "id": f"in_{secrets.token_hex(8)}",
            "object": "invoice",
            "subscription": subscription_id,
            "customer": customer,
        },
    )


class StripeWebhookTestCase(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(app)
        for target, name, value in [
            (webhook, "STRIPE_WEBHOOK_SECRET", SECRET),
            (config, "MONTHLY_PRICE_ID", PRICE),
        ]:
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        email = patch("resend.Emails.send")
        self.send_email = email.start()
        self.addCleanup(email.stop)
        self.customer = f"cus_{secrets.token_hex(8)}"
        self.subscription_id = f"sub_{secrets.token_hex(8)}"

    def deliver(self, payload: dict, signature: str | None = None):
        body = json.dumps(payload).encode()
        return self.client.post(
            "/api/subscription/stripe",
            content=body,
            headers={"stripe-signature": signature or sign(body)},
        )

    def checked_out(self) -> User:
        """A user as checkout leaves them: known to Stripe, not yet paying."""
        user = self.make_user()
        self.db.add(Subscription(user_id=user.id, stripe_customer_id=self.customer))
        self.db.commit()
        return user

    def subscribed(self) -> User:
        user = self.checked_out()
        self.deliver(subscription_event("created", self.subscription_id, self.customer))
        return user

    def subscription(self, user: User) -> Subscription:
        self.db.expire_all()
        return self.db.query(Subscription).filter_by(user_id=user.id).one()

    def plan(self, user: User) -> SubscriptionPlan:
        self.db.expire_all()
        return get_user_subscription_plan(self.db, user)

    def emailed(self) -> list[str]:
        """Who was emailed. The provider takes one address or a list of them."""
        recipients = [call.args[0]["to"] for call in self.send_email.call_args_list]
        return [to if isinstance(to, str) else to[0] for to in recipients]


class TestSignature(StripeWebhookTestCase):
    def test_only_an_event_stripe_signed_is_applied(self) -> None:
        user = self.checked_out()
        created = subscription_event("created", self.subscription_id, self.customer)
        body = json.dumps(created).encode()
        forged = {**created, "id": "evt_forged"}

        rejected = [
            self.deliver(created, signature=sign(body, secret="whsec_not_ours")),
            self.deliver(forged, signature=sign(body)),
            self.deliver(created, signature="t=1,v1=00"),
            self.client.post("/api/subscription/stripe", content=body),
        ]

        self.assertEqual([r.status_code for r in rejected], [400] * 4)
        self.assertEqual(self.plan(user), SubscriptionPlan.BASIC)

        self.assertEqual(self.deliver(created).status_code, 200)
        self.assertEqual(self.plan(user), SubscriptionPlan.RESEARCHER)


class TestSubscriptionLifecycle(StripeWebhookTestCase):
    def test_a_created_subscription_puts_its_customer_on_the_paid_plan(self) -> None:
        user = self.checked_out()

        response = self.deliver(
            subscription_event("created", self.subscription_id, self.customer)
        )

        self.assertEqual(response.json(), {"success": True})
        subscription = self.subscription(user)
        self.assertEqual(
            (subscription.stripe_subscription_id, subscription.stripe_price_id),
            (self.subscription_id, PRICE),
        )
        self.assertEqual(self.plan(user), SubscriptionPlan.RESEARCHER)
        self.assertEqual(self.emailed(), [user.email])

    def test_a_customer_checkout_never_recorded_is_matched_by_email(self) -> None:
        user = self.make_user()

        with patch(
            "stripe.Customer.retrieve",
            return_value=stripe.Customer.construct_from(
                {"id": self.customer, "email": user.email}, "sk_test"
            ),
        ):
            self.deliver(
                subscription_event("created", self.subscription_id, self.customer)
            )

        self.assertEqual(self.subscription(user).stripe_customer_id, self.customer)
        self.assertEqual(self.plan(user), SubscriptionPlan.RESEARCHER)

    def test_a_subscription_to_a_price_that_is_not_ours_changes_nothing(self) -> None:
        user = self.checked_out()

        response = self.deliver(
            subscription_event(
                "created", self.subscription_id, self.customer, price="price_other"
            )
        )

        self.assertEqual(response.json(), {"success": False})
        self.assertEqual(self.plan(user), SubscriptionPlan.BASIC)

    def test_a_scheduled_cancellation_keeps_the_plan_until_it_is_deleted(self) -> None:
        user = self.subscribed()
        self.send_email.reset_mock()
        scheduled = subscription_event(
            "updated",
            self.subscription_id,
            self.customer,
            cancel_at_period_end=True,
            canceled_at=int(time.time()),
        )

        self.deliver(scheduled)
        # Stripe delivers at least once: the goodbye is sent once.
        self.deliver(scheduled)

        self.assertTrue(self.subscription(user).cancel_at_period_end)
        self.assertEqual(self.plan(user), SubscriptionPlan.RESEARCHER)
        self.assertEqual(self.emailed(), [user.email])

        self.deliver(
            subscription_event(
                "deleted", self.subscription_id, self.customer, status="canceled"
            )
        )

        subscription = self.subscription(user)
        self.assertEqual(
            (subscription.plan, subscription.status),
            (SubscriptionPlan.BASIC.value, SubscriptionStatus.CANCELED.value),
        )
        self.assertEqual(self.plan(user), SubscriptionPlan.BASIC)

    def test_a_failed_payment_suspends_the_plan_until_one_succeeds(self) -> None:
        user = self.subscribed()
        self.send_email.reset_mock()

        self.deliver(
            invoice_event("payment_failed", self.subscription_id, self.customer)
        )

        self.assertEqual(
            self.subscription(user).status, SubscriptionStatus.PAST_DUE.value
        )
        self.assertEqual(self.plan(user), SubscriptionPlan.BASIC)
        self.assertEqual(self.emailed(), [user.email])

        self.deliver(
            invoice_event("payment_succeeded", self.subscription_id, self.customer)
        )

        self.assertEqual(self.plan(user), SubscriptionPlan.RESEARCHER)

    def test_an_event_that_fails_to_apply_is_left_for_stripe_to_redeliver(self) -> None:
        user = self.make_user()
        created = subscription_event("created", self.subscription_id, self.customer)

        with patch(
            "stripe.Customer.retrieve",
            side_effect=stripe.APIConnectionError("connection reset"),
        ):
            failed = self.deliver(created)

        self.assertEqual(failed.status_code, 500)
        self.assertEqual(self.plan(user), SubscriptionPlan.BASIC)

        with patch(
            "stripe.Customer.retrieve",
            return_value=stripe.Customer.construct_from(
                {"id": self.customer, "email": user.email}, "sk_test"
            ),
        ):
            redelivered = self.deliver(created)

        self.assertEqual(redelivered.status_code, 200)
        self.assertEqual(self.plan(user), SubscriptionPlan.RESEARCHER)


class TestRefundClawback(StripeWebhookTestCase):
    """A referrer's credit is pending while their referee can still be
    refunded; a refund in that window takes it back."""

    def referred(self, *, status: ReferralStatus, converted_days_ago: int) -> Referral:
        referee = self.subscribed()
        referral = Referral(
            referrer_user_id=self.make_user().id,
            referee_user_id=referee.id,
            code_used="TESTCODE",
            status=status.value,
            converted_at=datetime.now(timezone.utc)
            - timedelta(days=converted_days_ago),
        )
        self.db.add(referral)
        self.db.commit()
        return referral

    def refund(self) -> str:
        charge_id = f"ch_{secrets.token_hex(8)}"
        response = self.deliver(
            event(
                "charge.refunded",
                {"id": charge_id, "object": "charge", "customer": self.customer},
            )
        )
        self.assertEqual(response.status_code, 200)
        self.db.expire_all()
        return charge_id

    def test_a_refund_soon_after_converting_takes_back_the_pending_credit(self) -> None:
        referral = self.referred(
            status=ReferralStatus.CREDIT_PENDING, converted_days_ago=3
        )

        charge_id = self.refund()

        self.assertEqual(
            (referral.status, referral.fraud_reason),
            (ReferralStatus.CLAWED_BACK.value, f"refund:{charge_id}"),
        )

    def test_a_later_refund_or_a_settled_credit_is_left_alone(self) -> None:
        for status, days in [
            (ReferralStatus.CREDIT_PENDING, 20),
            (ReferralStatus.CREDIT_AVAILABLE, 3),
        ]:
            with self.subTest(status=status, converted_days_ago=days):
                self.customer = f"cus_{secrets.token_hex(8)}"
                self.subscription_id = f"sub_{secrets.token_hex(8)}"
                referral = self.referred(status=status, converted_days_ago=days)

                self.refund()

                self.assertEqual(referral.status, status.value)


if __name__ == "__main__":
    unittest.main()
