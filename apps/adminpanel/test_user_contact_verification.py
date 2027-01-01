from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APITestCase

from apps.accounts.models import User


class AdminUserContactVerificationTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            phone="+256700008100", email="contact-admin@example.com",
            full_name="Contact Verification Admin", password="test-password",
            role=User.ROLE_ADMIN, is_staff=True,
        )
        self.client.force_authenticate(self.admin)
        self.verified_at = timezone.now().replace(microsecond=0) - timedelta(days=1)
        # The generic account flag intentionally disagrees in some cases; the
        # two contact states must reflect proof for each actual contact.
        self.cases = []
        configurations = (
            ("email only", True, False, True, True, True),
            ("phone only", False, True, True, True, True),
            ("both", True, True, False, True, True),
            ("neither", False, False, False, True, True),
            ("legacy account flag", False, False, True, True, True),
            ("absent email", True, True, True, False, True),
            ("absent phone", True, True, True, True, False),
        )
        for index, (label, email_proof, phone_proof, generic_flag, has_email, has_phone) in enumerate(configurations, 1):
            user = User.objects.create_user(
                phone=f"+2567000081{index:02d}" if has_phone else None,
                email=f"contact-{index}@example.com" if has_email else None,
                full_name=f"Contact Case {index}", password="test-password",
                is_verified=generic_flag,
                email_verified_at=self.verified_at if email_proof else None,
                phone_verified_at=self.verified_at if phone_proof else None,
            )
            self.cases.append((label, user, email_proof and has_email, phone_proof and has_phone))

    @staticmethod
    def detail_url(user):
        return f"/api/v1/admin-panel/users/{user.pk}/"

    def assert_contact_states(self, data, user, email_verified, phone_verified):
        self.assertIs(data["email_verified"], email_verified)
        self.assertIs(data["phone_verified"], phone_verified)
        for name in ("email_verified_at", "phone_verified_at"):
            expected = getattr(user, name)
            if expected is None:
                self.assertIsNone(data[name])
            else:
                self.assertEqual(parse_datetime(data[name]), expected)

    def test_detail_get_distinguishes_contact_verification_in_all_states(self):
        for label, user, email_verified, phone_verified in self.cases:
            with self.subTest(label=label):
                response = self.client.get(self.detail_url(user))
                self.assertEqual(response.status_code, 200)
                self.assert_contact_states(response.data, user, email_verified, phone_verified)
                self.assertEqual(response.data["is_verified"], user.is_verified)

    def test_list_distinguishes_actual_contact_states_without_changing_account_totals(self):
        response = self.client.get(
            "/api/v1/admin-panel/users/", {"search": "Contact Case"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 7)
        self.assertEqual(response.data["summary"], {
            "total": 7, "verified": 5, "email_verified": 3,
            "phone_verified": 3, "banned": 0, "staff": 0,
        })
        rows = {row["id"]: row for row in response.data["results"]}
        self.assertEqual(set(rows), {user.pk for _, user, _, _ in self.cases})
        for label, user, email_verified, phone_verified in self.cases:
            with self.subTest(label=label):
                self.assertIs(rows[user.pk]["email_verified"], email_verified)
                self.assertIs(rows[user.pk]["phone_verified"], phone_verified)
                self.assertIs(rows[user.pk]["is_verified"], user.is_verified)

    def test_contact_filters_match_actual_states_including_absent_contacts(self):
        cases = (
            ({"email_verified": "true"}, (0, 2, 6)),
            ({"email_verified": "false"}, (1, 3, 4, 5)),
            ({"phone_verified": "true"}, (1, 2, 5)),
            ({"phone_verified": "false"}, (0, 3, 4, 6)),
            ({"email_verified": "true", "phone_verified": "true"}, (2,)),
            ({"email_verified": "false", "phone_verified": "false"}, (3, 4)),
            ({"email_verified": "true", "phone_verified": "false"}, (0, 6)),
            ({"email_verified": "false", "phone_verified": "true"}, (1, 5)),
            ({"email_verified": "true", "phone_verified": "true", "is_verified": "true"}, ()),
        )
        for filters, expected_indices in cases:
            with self.subTest(filters=filters):
                response = self.client.get(
                    "/api/v1/admin-panel/users/", {"search": "Contact Case", **filters},
                )
                self.assertEqual(response.status_code, 200)
                expected_cases = [self.cases[index] for index in expected_indices]
                self.assertEqual(
                    {row["id"] for row in response.data["results"]},
                    {user.pk for _, user, _, _ in expected_cases},
                )
                self.assertEqual(response.data["summary"], {
                    "total": len(expected_cases),
                    "verified": sum(user.is_verified for _, user, _, _ in expected_cases),
                    "email_verified": sum(verified for _, _, verified, _ in expected_cases),
                    "phone_verified": sum(verified for _, _, _, verified in expected_cases),
                    "banned": 0,
                    "staff": 0,
                })

    def test_empty_email_with_stale_timestamp_is_not_counted_as_verified(self):
        User.objects.create_user(
            phone="+256700008130", email="", full_name="Blank Email Verification",
            password="test-password", email_verified_at=self.verified_at,
        )
        response = self.client.get(
            "/api/v1/admin-panel/users/",
            {"search": "Blank Email Verification", "email_verified": "false"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertFalse(response.data["results"][0]["email_verified"])
        self.assertEqual(response.data["summary"]["email_verified"], 0)

    def test_patch_response_preserves_contact_states_when_generic_flag_changes(self):
        for label, user, email_verified, phone_verified in self.cases:
            with self.subTest(label=label):
                updated_generic_flag = not user.is_verified
                response = self.client.patch(
                    self.detail_url(user),
                    {"full_name": f"Updated Contact Case {user.pk}", "is_verified": updated_generic_flag},
                    format="json",
                )
                self.assertEqual(response.status_code, 200)
                self.assert_contact_states(response.data["user"], user, email_verified, phone_verified)
                self.assertIs(response.data["user"]["is_verified"], updated_generic_flag)
                original_email_proof = user.email_verified_at
                original_phone_proof = user.phone_verified_at
                user.refresh_from_db()
                self.assertEqual(user.email_verified_at, original_email_proof)
                self.assertEqual(user.phone_verified_at, original_phone_proof)
                self.assertIs(user.is_verified, updated_generic_flag)

    def test_patch_cannot_set_read_only_contact_verification_timestamps(self):
        _, user, _, _ = self.cases[3]
        response = self.client.patch(
            self.detail_url(user),
            {
                "full_name": "Read Only Contact States",
                "email_verified_at": self.verified_at.isoformat(),
                "phone_verified_at": self.verified_at.isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertFalse(user.email_verified)
        self.assertFalse(user.phone_verified)
        self.assertIsNone(user.email_verified_at)
        self.assertIsNone(user.phone_verified_at)
        self.assert_contact_states(response.data["user"], user, False, False)

    def test_unrelated_edit_preserves_legacy_account_flag_and_contact_timestamps(self):
        for index in (2, 4):
            label, user, email_verified, phone_verified = self.cases[index]
            original_flag = user.is_verified
            original_email_time = user.email_verified_at
            original_phone_time = user.phone_verified_at
            with self.subTest(label=label):
                response = self.client.patch(
                    self.detail_url(user), {"full_name": f"Name Only {user.pk}"}, format="json",
                )
                self.assertEqual(response.status_code, 200)
                user.refresh_from_db()
                self.assertIs(user.is_verified, original_flag)
                self.assertEqual(user.email_verified_at, original_email_time)
                self.assertEqual(user.phone_verified_at, original_phone_time)
                self.assert_contact_states(response.data["user"], user, email_verified, phone_verified)

    def test_admin_can_verify_and_revoke_channels_independently(self):
        _, user, _, _ = self.cases[3]
        server_time = timezone.now().replace(microsecond=0)
        client_time = server_time - timedelta(days=30)
        with patch("apps.adminpanel.serializers.timezone.now", return_value=server_time):
            email_response = self.client.patch(
                self.detail_url(user),
                {"email_verified": True, "email_verified_at": client_time.isoformat()},
                format="json",
            )
        self.assertEqual(email_response.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.email_verified_at, server_time)
        self.assertIsNone(user.phone_verified_at)
        self.assertTrue(user.is_verified)
        self.assert_contact_states(email_response.data["user"], user, True, False)

        phone_response = self.client.patch(
            self.detail_url(user), {"phone_verified": True}, format="json",
        )
        self.assertEqual(phone_response.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.email_verified_at, server_time)
        self.assertIsNotNone(user.phone_verified_at)
        self.assertTrue(user.is_verified)
        self.assert_contact_states(phone_response.data["user"], user, True, True)

        email_revoked = self.client.patch(
            self.detail_url(user), {"email_verified": False}, format="json",
        )
        self.assertEqual(email_revoked.status_code, 200)
        user.refresh_from_db()
        self.assertIsNone(user.email_verified_at)
        self.assertTrue(user.is_verified)
        self.assert_contact_states(email_revoked.data["user"], user, False, True)

        phone_revoked = self.client.patch(
            self.detail_url(user), {"phone_verified": False}, format="json",
        )
        self.assertEqual(phone_revoked.status_code, 200)
        user.refresh_from_db()
        self.assertFalse(user.is_verified)
        self.assert_contact_states(phone_revoked.data["user"], user, False, False)

    def test_channel_decisions_take_precedence_over_legacy_generic_flag(self):
        _, user, _, _ = self.cases[3]
        response = self.client.patch(
            self.detail_url(user),
            {"email_verified": True, "phone_verified": False, "is_verified": False},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["user"]["is_verified"])

    def test_contact_must_exist_before_it_can_be_marked_verified(self):
        for index, channel in ((5, "email"), (6, "phone")):
            _, user, _, _ = self.cases[index]
            with self.subTest(channel=channel):
                response = self.client.patch(
                    self.detail_url(user), {f"{channel}_verified": True}, format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(f"{channel}_verified", response.data)

        _, user, _, _ = self.cases[2]
        for channel in ("email", "phone"):
            with self.subTest(removed_channel=channel):
                response = self.client.patch(
                    self.detail_url(user),
                    {channel: None, f"{channel}_verified": True},
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(f"{channel}_verified", response.data)
        user.refresh_from_db()
        self.assertEqual(user.email_verified_at, self.verified_at)
        self.assertEqual(user.phone_verified_at, self.verified_at)

    def test_format_only_contact_edits_and_repeated_true_preserve_timestamps(self):
        _, user, _, _ = self.cases[2]
        national = user.phone[4:]
        response = self.client.patch(
            self.detail_url(user),
            {
                "email": user.email.upper(),
                "phone": f"0{national[:3]} {national[3:6]} {national[6:]}",
                "email_verified": True,
                "phone_verified": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        canonical_phone = user.phone
        user.refresh_from_db()
        self.assertEqual(user.phone, canonical_phone)
        self.assertEqual(user.email_verified_at, self.verified_at)
        self.assertEqual(user.phone_verified_at, self.verified_at)
        self.assertTrue(user.is_verified)
        self.assert_contact_states(response.data["user"], user, True, True)

    def test_changed_contacts_lose_old_verification_and_update_generic_state(self):
        _, user, _, _ = self.cases[2]
        response = self.client.patch(
            self.detail_url(user), {"email": "replacement@example.com"}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertIsNone(user.email_verified_at)
        self.assertEqual(user.phone_verified_at, self.verified_at)
        self.assertTrue(user.is_verified)
        self.assert_contact_states(response.data["user"], user, False, True)

        response = self.client.patch(
            self.detail_url(user), {"phone": "+256700008120"}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertIsNone(user.phone_verified_at)
        self.assertFalse(user.is_verified)
        self.assert_contact_states(response.data["user"], user, False, False)

    def test_removed_contact_clears_timestamp_but_retains_other_verified_contact(self):
        _, user, _, _ = self.cases[2]
        response = self.client.patch(
            self.detail_url(user), {"phone": None}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertIsNone(user.phone)
        self.assertIsNone(user.phone_verified_at)
        self.assertEqual(user.email_verified_at, self.verified_at)
        self.assertTrue(user.is_verified)

    def test_admin_can_explicitly_verify_a_replacement_contact(self):
        _, user, _, _ = self.cases[2]
        server_time = timezone.now().replace(microsecond=0)
        with patch("apps.adminpanel.serializers.timezone.now", return_value=server_time):
            response = self.client.patch(
                self.detail_url(user),
                {"email": "replacement-verified@example.com", "email_verified": True},
                format="json",
            )
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.email_verified_at, server_time)
        self.assertEqual(user.phone_verified_at, self.verified_at)
        self.assertTrue(user.is_verified)

    def test_contact_change_preserves_explicit_legacy_account_override(self):
        _, user, _, _ = self.cases[0]
        response = self.client.patch(
            self.detail_url(user),
            {"email": "legacy-override@example.com", "is_verified": True},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertIsNone(user.email_verified_at)
        self.assertIsNone(user.phone_verified_at)
        self.assertTrue(user.is_verified)
        self.assert_contact_states(response.data["user"], user, False, False)

    def test_phone_normalization_rejects_invalid_and_duplicate_numbers(self):
        _, user, _, _ = self.cases[3]
        original_phone = user.phone
        for phone in ("not-a-phone", "0700 008 100"):
            with self.subTest(phone=phone):
                response = self.client.patch(
                    self.detail_url(user), {"phone": phone}, format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("phone", response.data)
        user.refresh_from_db()
        self.assertEqual(user.phone, original_phone)

    def test_moderators_and_members_cannot_edit_contact_verification(self):
        moderator = User.objects.create_user(
            phone="+256700008110", full_name="Contact Moderator", password="test-password",
            role=User.ROLE_MODERATOR, is_staff=True,
        )
        _, target, _, _ = self.cases[3]
        _, member, _, _ = self.cases[4]
        for actor in (moderator, member):
            with self.subTest(role=actor.role):
                self.client.force_authenticate(actor)
                response = self.client.patch(
                    self.detail_url(target),
                    {"email_verified": True, "phone_verified": True},
                    format="json",
                )
                self.assertEqual(response.status_code, 403)
        target.refresh_from_db()
        self.assertFalse(target.email_verified)
        self.assertFalse(target.phone_verified)
