"""Build realistic offline review records through the production decision handlers."""

from telegram_review import TelegramReview, prepare_card, source_id


def owner_card(candidate, digest, *, route="telegram_review", approved=True):
    card = prepare_card(candidate, candidate["title"], (1920, 1080, 460, False), digest, "Review fixture")
    card["message_id"] = 72
    if not approved:
        return card
    reviewer = TelegramReview("fixture", 91)
    if route == "manual_link":
        card["request_message_id"] = 73
        reviewer.record_decision(card, "a")
    else:
        reviewer.decide({"items": {source_id(candidate): card}}, {
            "from": {"id": 91},
            "message": {"chat": {"id": 91, "type": "private"}, "message_id": 72},
            "data": f"a:{card['button_id']}",
        })
    return card
