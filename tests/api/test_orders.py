import pytest

from services.shared.messages import parse_message
from tests.api.conftest import QUEUE_NAME, auth

ITEMS = [{"name": "Soup", "quantity": 2, "notes": "no croutons"}]


def _place(client, key="o-1", token="staff", **body):
    headers = {**auth(token), "Idempotency-Key": key}
    return client.post("/orders", json={"items": ITEMS, **body}, headers=headers)


@pytest.fixture
def order(client, restaurant):
    response = _place(client)
    assert response.status_code == 201
    return response.json()


def test_order_is_stored_as_received(order):
    assert (order["status"], order["items"]) == ("received", ITEMS)


def test_order_is_queued_for_the_kitchen(order, sqs, queue_url):
    body = sqs.receive_message(QueueUrl=queue_url)["Messages"][0]["Body"]

    message = parse_message(body)
    assert (message.kind, str(message.order_id), message.items[0].name) == (
        "kitchen_order",
        order["id"],
        "Soup",
    )


def test_order_unqueued_because_sqs_failed_is_503(client, restaurant, sqs, queue_url):
    sqs.delete_queue(QueueUrl=queue_url)

    response = _place(client)

    assert (response.status_code, response.json()["error"]["code"]) == (503, "queue_unavailable")


def test_retry_after_sqs_failure_resends_the_same_order(client, restaurant, sqs, queue_url):
    sqs.delete_queue(QueueUrl=queue_url)
    failed = _place(client)
    sqs.create_queue(QueueName=QUEUE_NAME)

    retried = _place(client)

    body = sqs.receive_message(QueueUrl=queue_url)["Messages"][0]["Body"]
    assert (retried.status_code, str(parse_message(body).order_id)) == (
        201,
        failed.json()["error"]["order_id"],
    )


def test_reusing_an_idempotency_key_for_another_order_is_409(client, order):
    response = _place(client, items=[{"name": "Bread", "quantity": 1}])

    assert response.status_code == 409


def test_order_requires_an_idempotency_key(client, restaurant):
    response = client.post("/orders", json={"items": ITEMS}, headers=auth("staff"))

    assert response.status_code == 422


def test_order_for_another_restaurants_booking_is_404(client, restaurant):
    response = _place(client, booking_id="33333333-3333-4333-8333-333333333333")

    assert response.status_code == 404


def test_diners_cannot_place_orders(client, restaurant):
    assert _place(client, token="diner").status_code == 403


def test_staff_read_their_restaurants_order(client, order):
    response = client.get(f"/orders/{order['id']}", headers=auth("staff"))

    assert response.json() == order


def test_other_restaurants_order_is_404(client, order):
    response = client.get(f"/orders/{order['id']}", headers=auth("other-staff"))

    assert response.status_code == 404
