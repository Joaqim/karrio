from unittest import mock

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

import karrio.server.providers.models as providers
from karrio.server.user.models import Token
from karrio.server.core.middleware import CreatorAccess
from karrio.server.core.tests import APITestCase
from karrio.server.core.utils import ResourceAccessToken
from karrio.server.providers.views.carriers import CarrierLabelPreview, LABEL_PREVIEW_FAILED


class TestCarrierLabelPreviewAccess(APITestCase):
    """The label template preview of a generic connection is reached only by its owner,
    or through a resource token the owner minted. The test default access filter
    (`WideAccess`) filters nothing, so a per-owner filter is patched in.
    """

    def setUp(self) -> None:
        super().setUp()
        self.victim = get_user_model().objects.create_user("victim@example.com", "test")
        self.intruder = get_user_model().objects.create_user("intruder@example.com", "test")
        self.connection = providers.CarrierConnection.objects.create(
            carrier_code="generic",
            carrier_id="victim-custom",
            test_mode=True,
            active=True,
            created_by=self.victim,
            credentials=dict(display_name="Victim Carrier", custom_carrier_name="victim_carrier"),
        )
        self.path = f"/v1/carriers/{self.connection.id}/label.pdf"
        self.client = APIClient()

        access = mock.patch("karrio.server.core.models.base.get_access_filter", CreatorAccess())
        access.start()
        self.addCleanup(access.stop)
        # Spy on rendering without changing it: shows whether a request got past the checks.
        render = mock.patch.object(
            CarrierLabelPreview, "_generate_label", autospec=True, side_effect=CarrierLabelPreview._generate_label
        )
        self.render = render.start()
        self.addCleanup(render.stop)

    def _as(self, user) -> None:
        token = Token.objects.create(user=user, test_mode=True)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

    def _mint(self):
        return self.client.post(
            "/api/tokens",
            {"resource_type": "carrier", "resource_ids": [self.connection.id], "access": ["label_preview"]},
            format="json",
        )

    def test_only_the_owner_reaches_rendering(self):
        self.client.credentials()
        anonymous = self.client.get(self.path)
        self._as(self.intruder)
        intruder = self.client.get(self.path)
        rendered_before_owner = self.render.call_count
        self._as(self.victim)
        owner = self.client.get(self.path)

        self.assertEqual(
            (anonymous.status_code, intruder.status_code, rendered_before_owner, self.render.call_count),
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND, 0, 1),
        )
        self.assertEqual((owner.status_code, owner["Content-Type"]), (status.HTTP_200_OK, "application/pdf; charset=utf-8"))

    def test_a_failed_render_does_not_echo_the_exception(self):
        self._as(self.victim)
        with mock.patch.object(
            CarrierLabelPreview, "_generate_label", side_effect=RuntimeError("internal detail /etc/secret")
        ):
            response = self.client.get(self.path)

        self.assertEqual((response.status_code, response.json()), (status.HTTP_409_CONFLICT, LABEL_PREVIEW_FAILED))

    def test_a_token_minted_by_the_owner_reaches_rendering(self):
        self._as(self.victim)
        minted = self._mint()
        url = minted.data["resource_urls"][self.connection.id]

        self.client.credentials()
        response = self.client.get(url)

        self.assertEqual(
            (minted.status_code, response.status_code, self.render.call_count),
            (status.HTTP_201_CREATED, status.HTTP_200_OK, 1),
        )

    def test_another_tenant_cannot_mint_a_preview_token(self):
        self._as(self.intruder)

        self.assertEqual(self._mint().status_code, status.HTTP_404_NOT_FOUND)

    def test_a_token_for_another_resource_does_not_open_the_preview(self):
        token = ResourceAccessToken.for_resource(
            user=self.victim, resource_type="document", resource_ids=[self.connection.id], access=["batch_labels"]
        )

        self.client.credentials()
        response = self.client.get(self.path, {"token": str(token)})

        self.assertEqual((response.status_code, self.render.call_count), (status.HTTP_403_FORBIDDEN, 0))


class TestCarrierLabelPreview(APITestCase):
    """Tests for GET /v1/carriers/{pk}/label.{format}."""

    def setUp(self):
        super().setUp()
        self.generic_carrier = providers.CarrierConnection.objects.create(
            carrier_code="generic",
            carrier_id="custom_carrier",
            test_mode=True,
            created_by=self.user,
            credentials=dict(
                custom_carrier_name="Custom Carrier",
                display_name="Custom Carrier Display",
                label_template=LABEL_TEMPLATE,
            ),
            capabilities=["rating", "shipping"],
        )

    def test_label_preview(self):
        """A generic connection with a persisted label_template renders it."""
        url = reverse(
            "karrio.server.providers:carrier-label",
            kwargs=dict(pk=self.generic_carrier.id, format="svg"),
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(response.streaming_content), EXPECTED_LABEL)

    def test_label_preview_without_template(self):
        """A generic connection without a label_template falls back to the
        default sample shipment and template."""
        carrier = providers.CarrierConnection.objects.create(
            carrier_code="generic",
            carrier_id="custom_carrier_default",
            test_mode=True,
            created_by=self.user,
            credentials=dict(
                custom_carrier_name="Custom Carrier",
                display_name="Custom Carrier Display",
            ),
            capabilities=["rating", "shipping"],
        )
        url = reverse(
            "karrio.server.providers:carrier-label",
            kwargs=dict(pk=carrier.id, format="svg"),
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_label_preview_for_system_connection(self):
        """A staff caller's preview also resolves generic SystemConnections so
        the admin label-template editor can preview system carrier templates."""
        system_carrier = providers.SystemConnection.objects.create(
            carrier_code="generic",
            carrier_id="custom_system_carrier",
            test_mode=True,
            credentials=dict(
                custom_carrier_name="System Custom Carrier",
                label_template=LABEL_TEMPLATE,
            ),
            capabilities=["rating", "shipping"],
        )
        url = reverse(
            "karrio.server.providers:carrier-label",
            kwargs=dict(pk=system_carrier.id, format="svg"),
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(response.streaming_content), EXPECTED_LABEL)

    def test_label_preview_unknown_connection(self):
        """An id matching no generic connection answers 404, for staff too."""
        url = reverse(
            "karrio.server.providers:carrier-label",
            kwargs=dict(pk="unknown_connection_id", format="svg"),
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


LABEL_TEMPLATE = {
    "slug": "ucc_128",
    "width": 4,
    "height": 6,
    "template_type": "SVG",
    # Renders the sample shipment shipper company name from
    # karrio.providers.generic.units.SAMPLE_SHIPMENT_REQUEST.
    "template": (
        "<svg xmlns='http://www.w3.org/2000/svg' width='4in' height='6in'>"
        "{{ shipment.shipper.get('company_name', '').upper() }}</svg>"
    ),
    "shipment_sample": {},
}

EXPECTED_LABEL = (
    "<svg xmlns='http://www.w3.org/2000/svg' width='4in' height='6in'>CGI</svg>"
).encode("utf-8")


class TestSystemConnectionLabelPreviewAccess(APITestCase):
    """A generic SystemConnection's preview is served to staff only, directly or
    through a token a staff member minted; to anyone else it answers like an
    unknown id."""

    def setUp(self) -> None:
        super().setUp()
        self.staff = get_user_model().objects.create_user(
            "staff@example.com", "test", is_staff=True
        )
        self.tenant = get_user_model().objects.create_user("tenant@example.com", "test")
        self.system_connection = providers.SystemConnection.objects.create(
            carrier_code="generic",
            carrier_id="system-custom",
            test_mode=True,
            active=True,
            credentials=dict(
                custom_carrier_name="System Custom Carrier",
                label_template=LABEL_TEMPLATE,
            ),
            capabilities=["rating", "shipping"],
        )
        self.own_connection = providers.CarrierConnection.objects.create(
            carrier_code="generic",
            carrier_id="tenant-custom",
            test_mode=True,
            active=True,
            created_by=self.tenant,
            credentials=dict(
                custom_carrier_name="Tenant Carrier", label_template=LABEL_TEMPLATE
            ),
        )
        self.client = APIClient()

        access = mock.patch(
            "karrio.server.core.models.base.get_access_filter", CreatorAccess()
        )
        access.start()
        self.addCleanup(access.stop)

    def _as(self, user) -> None:
        token = Token.objects.create(user=user, test_mode=True)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

    def _mint(self, connection_id):
        return self.client.post(
            "/api/tokens",
            {
                "resource_type": "carrier",
                "resource_ids": [connection_id],
                "access": ["label_preview"],
            },
            format="json",
        )

    def _preview(self, connection_id):
        return self.client.get(f"/v1/carriers/{connection_id}/label.svg")

    def test_staff_mints_and_previews_a_system_connection(self):
        self._as(self.staff)
        direct = self._preview(self.system_connection.id)
        minted = self._mint(self.system_connection.id)
        url = minted.data["resource_urls"][self.system_connection.id]

        self.client.credentials()
        linked = self.client.get(url.replace("label.pdf", "label.svg"))

        self.assertEqual(
            (direct.status_code, minted.status_code, linked.status_code),
            (status.HTTP_200_OK, status.HTTP_201_CREATED, status.HTTP_200_OK),
        )
        self.assertEqual(b"".join(linked.streaming_content), EXPECTED_LABEL)

    def test_a_tenant_cannot_mint_for_or_preview_a_system_connection(self):
        self._as(self.tenant)
        minted = self._mint(self.system_connection.id)
        unknown_mint = self._mint("car_unknown")
        preview = self._preview(self.system_connection.id)
        unknown = self._preview("car_unknown")

        self.assertEqual(
            (minted.status_code, minted.data), (unknown_mint.status_code, unknown_mint.data)
        )
        self.assertEqual(minted.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(preview.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            preview.json()["error"].replace(self.system_connection.id, "<id>"),
            unknown.json()["error"].replace("car_unknown", "<id>"),
        )

    def test_a_tenant_still_previews_and_mints_for_its_own_connection(self):
        self._as(self.tenant)
        direct = self._preview(self.own_connection.id)
        minted = self._mint(self.own_connection.id)

        self.assertEqual(
            (direct.status_code, minted.status_code),
            (status.HTTP_200_OK, status.HTTP_201_CREATED),
        )
        self.assertEqual(b"".join(direct.streaming_content), EXPECTED_LABEL)
