import pytest

from services.shared.messages import parse_message
from tests.api.conftest import DAY, auth

STARTS = f"{DAY.isoformat()}T19:00:00"


def _table(restaurant, label):
    return next(t["id"] for t in restaurant["tables"] if t["label"] == label)


def _body(restaurant, **overrides):
    body = {
        "restaurant_id": restaurant["id"],
        "table_id": _table(restaurant, "T2"),
        "party_size": 2,
        "starts_at": STARTS,
    }
    return {**body, **overrides}


@pytest.fixture
def booking(client, restaurant):
    response = client.post("/bookings", json=_body(restaurant), headers=auth("diner"))
    assert response.status_code == 201
    return response.json()


def test_booking_lasts_ninety_minutes(booking):
    assert (booking["starts_at"][11:16], booking["ends_at"][11:16], booking["status"]) == (
        "19:00",
        "20:30",
        "confirmed",
    )


def test_booking_queues_a_reminder(booking, sqs, queue_url):
    messages = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10)["Messages"]

    reminder = parse_message(messages[0]["Body"])
    assert (reminder.kind, str(reminder.booking_id), reminder.diner_sub) == (
        "booking_reminder",
        booking["id"],
        "diner-1",
    )


def test_booking_still_succeeds_when_the_reminder_cannot_be_queued(
    client, restaurant, sqs, queue_url
):
    sqs.delete_queue(QueueUrl=queue_url)

    response = client.post("/bookings", json=_body(restaurant), headers=auth("diner"))

    assert response.status_code == 201


def test_retry_with_the_same_idempotency_key_returns_the_original_booking(client, restaurant):
    headers = {**auth("diner"), "Idempotency-Key": "k-1"}
    first = client.post("/bookings", json=_body(restaurant), headers=headers)

    retry = client.post("/bookings", json=_body(restaurant), headers=headers)

    assert (retry.status_code, retry.json()) == (201, first.json())


def test_reusing_an_idempotency_key_for_another_booking_is_409(client, restaurant):
    headers = {**auth("diner"), "Idempotency-Key": "k-1"}
    client.post("/bookings", json=_body(restaurant), headers=headers)

    response = client.post("/bookings", json=_body(restaurant, party_size=1), headers=headers)

    assert response.status_code == 409


def test_booking_an_already_booked_table_is_409(client, booking, restaurant):
    response = client.post("/bookings", json=_body(restaurant), headers=auth("other-diner"))

    assert (response.status_code, response.json()["error"]["code"]) == (409, "table_unavailable")


def test_booking_in_the_past_is_rejected(client, restaurant):
    response = client.post(
        "/bookings", json=_body(restaurant, starts_at="2020-01-01T19:00:00"), headers=auth("diner")
    )

    assert (response.status_code, response.json()["error"]["code"]) == (422, "in_the_past")


def test_booking_beyond_the_horizon_is_rejected(client, restaurant):
    response = client.post(
        "/bookings", json=_body(restaurant, starts_at="2999-01-01T19:00:00"), headers=auth("diner")
    )

    assert (response.status_code, response.json()["error"]["code"]) == (422, "too_far_ahead")


def test_party_larger_than_the_table_is_rejected(client, restaurant):
    response = client.post("/bookings", json=_body(restaurant, party_size=3), headers=auth("diner"))

    assert (response.status_code, response.json()["error"]["code"]) == (422, "party_too_large")


def test_table_of_another_restaurant_is_404(client, restaurant):
    body = _body(restaurant, restaurant_id="22222222-2222-4222-8222-222222222222")

    response = client.post("/bookings", json=body, headers=auth("diner"))

    assert response.status_code == 404


def test_staff_cannot_book_as_diners(client, restaurant):
    response = client.post("/bookings", json=_body(restaurant), headers=auth("staff"))

    assert response.status_code == 403


def test_booking_takes_the_table_out_of_availability(client, restaurant, booking):
    response = client.get(
        f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2",
        headers=auth("diner"),
    )

    slot = next(s for s in response.json()["slots"] if s["starts_at"][11:16] == "18:30")
    assert [t["label"] for t in slot["free_tables"]] == ["T6"]


def test_diner_reads_their_own_booking(client, booking):
    response = client.get(f"/bookings/{booking['id']}", headers=auth("diner"))

    assert response.json() == booking


def test_staff_read_bookings_at_their_restaurant(client, booking):
    response = client.get(f"/bookings/{booking['id']}", headers=auth("staff"))

    assert response.status_code == 200


@pytest.mark.parametrize("caller", ["other-diner", "other-staff"])
def test_someone_elses_booking_is_404(client, booking, caller):
    response = client.get(f"/bookings/{booking['id']}", headers=auth(caller))

    assert response.status_code == 404


def test_unknown_booking_is_404(client):
    response = client.get("/bookings/44444444-4444-4444-8444-444444444444", headers=auth("diner"))

    assert response.status_code == 404


def test_diners_list_only_their_own_bookings(client, booking, restaurant):
    client.post(
        "/bookings",
        json=_body(restaurant, table_id=_table(restaurant, "T6")),
        headers=auth("other-diner"),
    )

    response = client.get("/bookings", headers=auth("diner"))

    assert [b["id"] for b in response.json()["items"]] == [booking["id"]]


def test_staff_list_their_restaurants_bookings_for_a_date(client, booking):
    response = client.get(f"/bookings?date={DAY}", headers=auth("staff"))

    assert [b["id"] for b in response.json()["items"]] == [booking["id"]]


def test_other_staff_see_none_of_the_restaurants_bookings(client, booking):
    response = client.get(f"/bookings?date={DAY}", headers=auth("other-staff"))

    assert response.json()["items"] == []


def test_listing_pages_with_a_cursor(client, restaurant):
    ids = []
    for hour in (17, 19, 21):
        body = _body(restaurant, starts_at=f"{DAY.isoformat()}T{hour}:00:00")
        ids.append(client.post("/bookings", json=body, headers=auth("diner")).json()["id"])

    first = client.get("/bookings?limit=2", headers=auth("diner")).json()
    second = client.get(
        f"/bookings?limit=2&cursor={first['next_cursor']}", headers=auth("diner")
    ).json()

    assert ([b["id"] for b in first["items"] + second["items"]], second["next_cursor"]) == (
        ids,
        None,
    )


def test_listing_limit_is_capped_at_100(client):
    response = client.get("/bookings?limit=101", headers=auth("diner"))

    assert response.status_code == 422


def test_invalid_cursor_is_422(client):
    response = client.get("/bookings?cursor=bm9wZQ", headers=auth("diner"))

    assert response.status_code == 422


def test_diner_cancels_their_booking(client, booking):
    response = client.post(f"/bookings/{booking['id']}/cancel", headers=auth("diner"))

    assert response.json()["status"] == "cancelled"


def test_staff_cancel_a_booking_at_their_restaurant(client, booking):
    response = client.post(f"/bookings/{booking['id']}/cancel", headers=auth("staff"))

    assert response.json()["status"] == "cancelled"


def test_cancelling_someone_elses_booking_is_404(client, booking):
    response = client.post(f"/bookings/{booking['id']}/cancel", headers=auth("other-diner"))

    assert response.status_code == 404


def test_cancelling_twice_keeps_the_booking_cancelled(client, booking):
    client.post(f"/bookings/{booking['id']}/cancel", headers=auth("diner"))

    response = client.post(f"/bookings/{booking['id']}/cancel", headers=auth("diner"))

    assert (response.status_code, response.json()["status"]) == (200, "cancelled")
