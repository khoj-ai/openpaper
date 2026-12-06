"""Org members get their organization's plan, against a real database.

The resolution is a join across memberships and org billing state, so mocking
the session would assert nothing.
"""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.database.crud.organization_crud import OrganizationCreate, organization_crud
from app.database.crud.subscription_crud import subscription_crud
from app.database.models import (
    Organization,
    OrganizationMembership,
    Subscription,
    SubscriptionPlan,
    SubscriptionStatus,
    User,
)
from app.database.telemetry import _subscription_properties
from app.helpers.subscription_limits import get_user_subscription_plan
from sqlalchemy.exc import IntegrityError
from tests.db import DatabaseTestCase


class TestOrganizationPlanResolution(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.created_orgs: list = []
        self.addCleanup(self._delete_orgs)

    def _delete_orgs(self) -> None:
        self.db.rollback()
        for org_id in self.created_orgs:
            self.db.query(Organization).filter(Organization.id == org_id).delete()
        self.db.commit()

    def _org(self, admin: User, *, status: str, period_end: datetime) -> Organization:
        org = organization_crud.create_with_admin(
            self.db, obj_in=OrganizationCreate(name="Lab"), admin_user_id=admin.id
        )
        org.status = status
        org.current_period_end = period_end
        self.db.commit()
        self.created_orgs.append(org.id)
        return org

    def _join(self, org: Organization, user: User) -> None:
        self.db.add(OrganizationMembership(organization_id=org.id, user_id=user.id))
        self.db.commit()

    def _plan(self, user: User) -> SubscriptionPlan:
        return get_user_subscription_plan(self.db, SimpleNamespace(id=user.id))

    def _future(self) -> datetime:
        return datetime.now(timezone.utc) + timedelta(days=30)

    def test_no_subscription_or_org_is_basic(self) -> None:
        self.assertEqual(self._plan(self.make_user()), SubscriptionPlan.BASIC)

    def test_member_of_paid_org_gets_team(self) -> None:
        admin, member = self.make_user(), self.make_user()
        org = self._org(
            admin, status=SubscriptionStatus.ACTIVE.value, period_end=self._future()
        )
        self._join(org, member)

        self.assertEqual(self._plan(member), SubscriptionPlan.TEAM)
        self.assertEqual(self._plan(admin), SubscriptionPlan.TEAM)

    def test_member_of_paid_org_counts_as_active(self) -> None:
        admin, member = self.make_user(), self.make_user()
        org = self._org(
            admin, status=SubscriptionStatus.ACTIVE.value, period_end=self._future()
        )
        self._join(org, member)

        self.assertTrue(subscription_crud.is_user_active(self.db, member))
        self.assertFalse(subscription_crud.is_user_active(self.db, self.make_user()))

    def test_org_that_never_finished_checkout_grants_nothing(self) -> None:
        admin = self.make_user()
        organization_crud.create_with_admin(
            self.db, obj_in=OrganizationCreate(name="Lab"), admin_user_id=admin.id
        )
        self.created_orgs += [
            o.id for o in organization_crud.get_for_user(self.db, admin.id)
        ]

        self.assertEqual(self._plan(admin), SubscriptionPlan.BASIC)

    def test_lapsed_org_grants_nothing(self) -> None:
        member = self.make_user()
        past = datetime.now(timezone.utc) - timedelta(days=1)
        org = self._org(
            self.make_user(), status=SubscriptionStatus.ACTIVE.value, period_end=past
        )
        self._join(org, member)

        self.assertEqual(self._plan(member), SubscriptionPlan.BASIC)

    def test_past_due_org_grants_nothing(self) -> None:
        member = self.make_user()
        org = self._org(
            self.make_user(),
            status=SubscriptionStatus.PAST_DUE.value,
            period_end=self._future(),
        )
        self._join(org, member)

        self.assertEqual(self._plan(member), SubscriptionPlan.BASIC)

    def test_personal_plan_survives_lapsed_org(self) -> None:
        member = self.make_user()
        self.db.add(
            Subscription(
                user_id=member.id,
                plan=SubscriptionPlan.RESEARCHER.value,
                status=SubscriptionStatus.ACTIVE.value,
                current_period_end=self._future(),
            )
        )
        self.db.commit()
        past = datetime.now(timezone.utc) - timedelta(days=1)
        org = self._org(
            self.make_user(), status=SubscriptionStatus.ACTIVE.value, period_end=past
        )
        self._join(org, member)

        self.assertEqual(self._plan(member), SubscriptionPlan.RESEARCHER)

    def test_analytics_report_team_over_lapsed_personal_plan(self) -> None:
        member = self.make_user()
        self.db.add(
            Subscription(
                user_id=member.id,
                plan=SubscriptionPlan.RESEARCHER.value,
                status=SubscriptionStatus.CANCELED.value,
                current_period_end=datetime.now(timezone.utc) - timedelta(days=1),
            )
        )
        self.db.commit()
        org = self._org(
            self.make_user(),
            status=SubscriptionStatus.ACTIVE.value,
            period_end=self._future(),
        )
        self._join(org, member)

        self.assertEqual(
            _subscription_properties(str(member.id)),
            {
                "subscription_plan": SubscriptionPlan.TEAM.value,
                "subscription_status": SubscriptionStatus.ACTIVE.value,
            },
        )


class TestPlanColumnsOnlyHoldValidTiers(DatabaseTestCase):
    def test_personal_subscription_cannot_be_team(self) -> None:
        user = self.make_user()

        self.db.add(Subscription(user_id=user.id, plan=SubscriptionPlan.TEAM.value))
        with self.assertRaises(IntegrityError):
            self.db.commit()

    def test_organization_cannot_be_researcher(self) -> None:
        self.db.add(Organization(name="Lab", plan=SubscriptionPlan.RESEARCHER.value))
        with self.assertRaises(IntegrityError):
            self.db.commit()


if __name__ == "__main__":
    unittest.main()
