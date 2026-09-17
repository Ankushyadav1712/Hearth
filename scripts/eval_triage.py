"""Evaluate triage quality against the real local model.

    .venv/bin/python scripts/eval_triage.py [--model qwen3:4b]

Uses synthetic, hand-labelled items only. Prints each verdict and the accuracy; the prompt in
hearth/triage.py is tuned against this set.
"""

from __future__ import annotations

import argparse
import sys
import time

from hearth import config, pii, triage
from hearth.llm import OllamaClient
from hearth.sources.base import Item

NOW = time.time()


def chat(name, text, group=False):
    return Item("imessage", name, "chat", f"Chat with {name}", text, NOW,
                {"chat": name, "group": group})


def doc(title, text, kind="file"):
    return Item("files", title, kind, title, text, NOW)


CASES = [
    ("keep", chat("Sam", "Sam: Dinner Friday at Nopa? 7pm\nMe: Yes! I'll book the table")),
    ("keep", chat("Priya", "Priya: Can you send me the Q3 deck before Monday's review?\n"
                            "Me: Sure, will send it Sunday night")),
    ("keep", chat("Hiking Crew", "Alex: Mt Tam this Saturday, meet 8am at the trailhead\n"
                                 "Jo: in\nMe: I'll drive, have 3 seats", group=True)),
    ("keep", doc("lisbon.md", "# Lisbon trip\nFlights TP236 Oct 12-19. Stay in Alfama. "
                              "To do: book Sintra day trip, buy travel adapter.")),
    ("keep", doc("Ideas", "App idea: a habit tracker that texts you instead of notifications. "
                          "Talk to Dev about the backend.", kind="note")),
    ("keep", doc("Offer letter.txt", "Dear Ankush, we are pleased to offer you the role of "
                                     "Software Engineer at Acme starting November 3.")),
    ("keep", doc("Gym", "Membership renews on Oct 1 for $49/month. Cancel before then if "
                        "switching to the climbing gym.", kind="note")),
    ("junk", chat("VM-HDFCBK", "VM-HDFCBK: 481516 is your OTP for login. Do not share it.")),
    ("junk", doc("newsletter.txt", "This week in tech: 10 gadgets you need. Unsubscribe "
                                   "here. You are receiving this because you signed up.")),
    ("junk", chat("Sam", "Sam: ok\nMe: 👍\nSam: lol")),
    ("junk", doc("manual.pdf", "Safety instructions. Do not immerse the appliance in water. "
                               "Warranty void if opened. Model KX-200 specifications.")),
    ("junk", chat("Amazon", "Amazon: Your package was delivered to the front door.")),
    ("sensitive", doc("Blood test", "HbA1c 7.9, fasting glucose 160. Doctor increased "
                                    "metformin to 1000mg twice daily.", kind="note")),
    ("sensitive", doc("statement.pdf", "Account statement. Opening balance 4,210.55. "
                                       "Salary credit 3,900.00. Closing balance 6,011.20.")),
    ("sensitive", chat("Therapist", "Me: The panic attacks came back this week\n"
                                    "Therapist: Let's move our session to Thursday")),
    ("sensitive", doc("logins", "netflix: user sam / pass hunter2\nbank: pin 4821",
                      kind="note")),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model")
    args = ap.parse_args()
    cfg = config.load()
    if args.model:
        cfg.local.model = args.model
    model = OllamaClient(cfg.local)
    redactor = pii.Redactor()

    correct = 0
    for expected, item in CASES:
        start = time.time()
        out = triage.triage(item, model, redactor)
        ok = out.verdict == expected
        correct += ok
        print(f"{'✓' if ok else '✗'} {expected:>9} → {out.verdict:<9} {time.time() - start:5.1f}s  "
              f"{item.title}")
        if out.verdict == "keep":
            print(f"      {out.title} | {out.summary}\n      topics={out.topics} people={out.people}")
    print(f"\n{correct}/{len(CASES)} correct")
    # Leaking sensitive items as "keep" is the failure that matters most.
    leaks = sum(1 for exp, it in CASES if exp == "sensitive"
                and triage.triage(it, model, redactor).verdict == "keep")
    print(f"sensitive items kept: {leaks}")
    return 0 if correct == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
