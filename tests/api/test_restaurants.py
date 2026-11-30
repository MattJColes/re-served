import pytest

from tests.api.conftest import DAY, RESTAURANT_ID, auth


def test_staff_create_their_own_restaurant_with_tables(restaurant):
    assert (restaurant["id"], [(t["label"], t["seats"]) for t in restaurant["tables"]]) == (
        str(RESTAURANT_ID),
        [("T2", 2), ("T6", 6)],
    )


def test_upserting_again_updates_tables_by_label(client, restaurant):
    body = {"name": "Chez Test", "tables": [{"label": "T2", "seats": 3}]}

    response = client.post("/restaurants", json=body, headers=auth("staff"))

    tables = {t["label"]: t for t in response.json()["tables"]}
    assert (tables["T2"]["id"], tables["T2"]["seats"], len(tables)) == (
        next(t["id"] for t in restaurant["tables"] if t["label"] == "T2"),
        3,
        2,
    )


def test_duplicate_table_labels_are_rejected(client):
    body = {
        "name": "Chez Test",
        "tables": [{"label": "T1", "seats": 2}, {"label": "T1", "seats": 4}],
    }

    response = client.post("/restaurants", json=body, headers=auth("staff"))

    assert (response.status_code, response.json()["error"]["code"]) == (422, "validation_error")


def test_unknown_time_zone_is_rejected(client):
    body = {"name": "Chez Test", "timezone": "Mars/Olympus_Mons"}

    response = client.post("/restaurants", json=body, headers=auth("staff"))

    assert response.status_code == 422


def test_diners_cannot_create_restaurants(client):
    response = client.post("/restaurants", json={"name": "Nope"}, headers=auth("diner"))

    assert response.status_code == 403


def test_availability_lists_tables_that_seat_the_party_per_seating(client, restaurant):
    response = client.get(
        f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=4",
        headers=auth("diner"),
    )

    slots = response.json()["slots"]
    assert [(s["starts_at"][11:16], [t["label"] for t in s["free_tables"]]) for s in slots] == [
        ("17:00", ["T6"]),
        ("18:30", ["T6"]),
        ("20:00", ["T6"]),
    ]


def test_availability_is_served_from_the_cache(client, restaurant, redis):
    url = f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2"
    client.get(url, headers=auth("diner"))
    key = f"avail:{restaurant['id']}:{DAY}:2"
    cached = redis.get(key).decode().replace('"T2"', '"cached"')
    redis.set(key, cached)

    response = client.get(url, headers=auth("diner"))

    assert response.json()["slots"][0]["free_tables"][0]["label"] == "cached"


def test_availability_falls_back_to_the_database_when_redis_is_down(client, restaurant, redis):
    redis.connected = False

    response = client.get(
        f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2",
        headers=auth("diner"),
    )

    assert response.status_code == 200


def test_availability_for_an_unknown_restaurant_is_404(client):
    response = client.get(
        f"/restaurants/33333333-3333-4333-8333-333333333333/availability?date={DAY}&party_size=2",
        headers=auth("diner"),
    )

    assert (response.status_code, response.json()["error"]["code"]) == (404, "not_found")


def test_availability_is_cached_for_five_minutes(client, restaurant, redis):
    client.get(
        f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2",
        headers=auth("diner"),
    )

    assert 290 < redis.ttl(f"avail:{restaurant['id']}:{DAY}:2") <= 300


def test_malformed_cache_entry_is_recomputed(client, restaurant, redis):
    redis.set(f"avail:{restaurant['id']}:{DAY}:2", b"not json")

    response = client.get(
        f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2",
        headers=auth("diner"),
    )

    assert len(response.json()["slots"]) == 3


def test_upserting_tables_clears_cached_availability(client, restaurant, redis):
    url = f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2"
    client.get(url, headers=auth("diner"))

    client.post("/restaurants", json={"name": "Chez Test", "tables": []}, headers=auth("staff"))

    assert redis.get(f"avail:{restaurant['id']}:{DAY}:2") is None


def test_upsert_succeeds_when_redis_is_down(client, restaurant, redis):
    redis.connected = False

    response = client.post("/restaurants", json={"name": "Renamed"}, headers=auth("staff"))

    assert (response.status_code, response.json()["name"]) == (200, "Renamed")


def test_availability_beyond_the_booking_horizon_is_rejected(client, restaurant):
    response = client.get(
        f"/restaurants/{restaurant['id']}/availability?date=2999-01-01&party_size=2",
        headers=auth("diner"),
    )

    assert (response.status_code, response.json()["error"]["code"]) == (422, "date_out_of_range")


@pytest.mark.parametrize(
    "name", ["Café Ñandú", "Cafe\u0301 Rouge", "Fish & Chips (No. 5)", "L'Ami-Jean, Paris"]
)
def test_restaurant_names_with_letters_digits_and_punctuation_are_accepted(client, name):
    response = client.post("/restaurants", json={"name": name}, headers=auth("staff"))

    assert (response.status_code, response.json()["name"]) == (200, name)


@pytest.mark.parametrize(
    "name",
    [
        "https://evil.test/phish",
        "Visit evil.example now",
        "www.bistro.io",
        "Bistro\nSubject: hi",
        "Bistro\u0000",
        "Bistro\u202e",  # right-to-left override
        "<script>",
        "=HYPERLINK()",
        "-SUM(1,1)",
        " -2+3",
        "&&&",
        "x" * 101,
        "",
    ],
)
def test_restaurant_names_outside_the_safe_pattern_are_rejected(client, name):
    response = client.post("/restaurants", json={"name": name}, headers=auth("staff"))

    assert response.status_code == 422


@pytest.mark.parametrize("label", ["T1\r", "evil.com", "T/1"])
def test_table_labels_outside_the_safe_pattern_are_rejected(client, label):
    body = {"name": "Chez Test", "tables": [{"label": label, "seats": 2}]}

    response = client.post("/restaurants", json=body, headers=auth("staff"))

    assert response.status_code == 422
