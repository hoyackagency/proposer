from collections.abc import Iterable

DISCOVERY_QUESTIONS = [
    {
        "section": "overview",
        "question_key": "what_need_to_accomplish",
        "question": "What do they need to accomplish?",
    },
    {
        "section": "overview",
        "question_key": "what_using_today",
        "question": "What are they using to do this today?",
    },
    {
        "section": "overview",
        "question_key": "why_need_this",
        "question": "Why do they need to do this?",
    },
    {
        "section": "issues_you_face",
        "question_key": "what_is_your_pain",
        "question": "What is their pain?",
    },
    {
        "section": "issues_you_face",
        "question_key": "where_are_the_problems",
        "question": "Where are the problems?",
    },
    {
        "section": "solutions_that_define_success",
        "question_key": "what_will_it_take",
        "question": "What will it take to solve the problem?",
    },
    {
        "section": "solutions_that_define_success",
        "question_key": "how_will_this_solve",
        "question": "How will this solve the problem?",
    },
    {
        "section": "solutions_that_define_success",
        "question_key": "alternatives_tradeoffs",
        "question": "What are the alternatives and tradeoffs?",
    },
    {
        "section": "solutions_that_define_success",
        "question_key": "solution_costs",
        "question": "How much would the solution cost?",
    },
    {
        "section": "executive_summary_inputs",
        "question_key": "what_did_we_talk_about",
        "question": "What did you talk about?",
    },
    {
        "section": "executive_summary_inputs",
        "question_key": "why_should_you_do_this",
        "question": "Why should they do any of this?",
    },
]

# Answers about the kind of work (app/services/industries/questions.py) are kept in the same table under these prefixes.
# They are not part of the discovery interview: not counted there, and never read as something agreed with the client.
TRADE_PREFIXES = ("driver.", "trade.")


def is_trade_key(key: str) -> bool:
    return key.startswith(TRADE_PREFIXES)


def answered_keys(keys: Iterable[str]) -> set[str]:
    """The interview questions among the stored keys. Other answers are stored beside them."""
    return {question["question_key"] for question in DISCOVERY_QUESTIONS} & set(keys)


def next_question(answered_keys: set[str]) -> dict | None:
    return next((question for question in DISCOVERY_QUESTIONS if question["question_key"] not in answered_keys), None)
