"""Anchors: an app marks spans of a message's text, and marks them again without duplicating."""

import pytest

from tests.conftest import GreenMail
from tests.support import AExecute, Mailbox, Sync

pytestmark = pytest.mark.django_db(transaction=True)

SET = """
mutation($input: SetAnchorsInput!) {
  setAnchors(input: $input) { id kind exact value descriptors message { id } }
}
"""
ANCHORS = "query($id: ID!) { message(id: $id) { anchors { kind exact } } }"


async def test_set_anchors_replaces_and_quotes_the_text(
    mailbox: Mailbox, greenmail: GreenMail, sync: Sync, aexecute: AExecute
) -> None:
    box = await mailbox()
    greenmail.deliver(
        box["address"], "Visit", "We meet at Hauptstr. 1,\n10115 Berlin on Friday."
    )
    greenmail.wait_for(box["address"], 1)
    await sync(box["id"])
    message = (await aexecute("{ messages { id } }")).data["messages"][0]["id"]

    address = {
        "kind": "address",
        "exact": "Hauptstr. 1, 10115 Berlin",  # whitespace as the model wrote it
        "value": {"query": "Hauptstr. 1, 10115 Berlin"},
    }
    first = (
        await aexecute(SET, {"input": {"message": message, "anchors": [address]}})
    ).data["setAnchors"]
    assert first[0]["descriptors"] == {"@kuvert/anchor_kind": "address"}
    assert first[0]["message"] == {"id": message}

    # Again: replaced, not added to.
    await aexecute(SET, {"input": {"message": message, "anchors": [address]}})
    anchors = (await aexecute(ANCHORS, {"id": message})).data["message"]["anchors"]
    assert anchors == [{"kind": "address", "exact": "Hauptstr. 1, 10115 Berlin"}]

    invented = {**address, "exact": "Elm Street 5"}
    refused = await aexecute(
        SET, {"input": {"message": message, "anchors": [invented]}}, allow_errors=True
    )
    assert refused.errors
