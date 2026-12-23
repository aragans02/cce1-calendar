#!/usr/bin/env python3
"""Phase 2 study planner: turns live Anki progress into a self-adjusting iCal feed.

Usage: python3 planner.py <deck_stats.json> <pace.json>
  deck_stats.json: {"<deck path without 'Medicine::Phase 2::2. Conditions::'>": [total, new], ...}
  pace.json: {"today_new": <new cards first studied today>, "last14_new": <new cards first studied in the last 14 days, today included>}
Reads conditions.json (study order) and state.json (frozen past days) next to this file,
writes the feed to <TOKEN>.ics and updates state.json.
"""
import json, sys, math, hashlib, os
from datetime import datetime, date, timedelta, time
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("Europe/London")
CFG = {
    "deadline": "2027-05-31",
    "start": "17:30",         # first event of the evening
    "latest_start_today": "22:30",  # after this, today's plan moves to tomorrow
    "min_per_card": 0.6,      # minutes per new card, from your Anki history
    "buffer": 1.2,            # 20% extra time for distractions and hard cards
    "recap_minutes": 10,      # short recap when a condition's cards sit in an earlier deck
    "min_reviews": 10,        # shortest review block, minutes
    "gap": 5,                 # minutes between events
    "min_daily": 20,          # never plan fewer new cards than this per day
    "max_daily": 150,         # or more than this
    "min_chunk": 10,          # do not start a condition with fewer cards than this left in the day
}
FEED = "f7c2a91d4b8e36a05c1d.ics"


def leaves(decks, path):
    return [k for k in decks if k == path or k.startswith(path + "::")]


def uid(*parts):
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:20] + "@phase2-study"


def esc(s):
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def main():
    decks = json.load(open(sys.argv[1]))
    pace = json.load(open(sys.argv[2]))
    reviews = json.load(open(sys.argv[3])) if len(sys.argv) > 3 else {"sec_per_review": 15, "due_by_offset": {}}
    conds = json.load(open(os.path.join(HERE, "conditions.json")))
    state_path = os.path.join(HERE, "state.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {"history": [], "last_plan": []}

    now = datetime.now(TZ)
    today = now.date()
    deadline = date.fromisoformat(CFG["deadline"])

    # Work out what each condition still needs. A deck shared by several conditions is
    # studied once, under the first condition that needs it; later ones get a short recap.
    claimed = {}
    units = []
    for c in conds:
        ls = sorted({l for p in c["decks"] for l in leaves(decks, p)})
        new_all = sum(decks[l][1] for l in ls)
        tot_all = sum(decks[l][0] for l in ls)
        if new_all == 0:
            c["_done"] = True
            continue
        own = [l for l in ls if l not in claimed]
        for l in own:
            claimed[l] = c["condition"]
        own_new = sum(decks[l][1] for l in own)
        riders = sorted({claimed[l] for l in ls if l not in own and decks[l][1] > 0})
        units.append({**c, "new": own_new, "total": tot_all, "new_all": new_all, "after": riders})

    complete = {c["condition"] for c in conds if c.get("_done")}

    # Freeze earlier days from the previous plan, marking what happened.
    hist = state.get("history", [])
    seen = {(h["date"], h["condition"], h.get("part", "")) for h in hist}
    for ev in state.get("last_plan", []):
        d = date.fromisoformat(ev["date"])
        key = (ev["date"], ev["condition"], ev.get("part", ""))
        if d < today and key not in seen:
            ev = dict(ev)
            if ev.get("kind") == "reviews":
                ev["status"] = "past"
            else:
                ev["status"] = "done" if ev["condition"] in complete else "moved"
            hist.append(ev)
    # Today's events for conditions you have already finished stay on today, ticked.
    kept_today = []
    for ev in state.get("last_plan", []):
        if ev["date"] != today.isoformat():
            continue
        if ev.get("kind") == "reviews":
            if int(reviews["due_by_offset"].get("0", 0)) == 0:
                ev = dict(ev); ev["status"] = "done"; kept_today.append(ev)
        elif ev["condition"] in complete:
            ev = dict(ev); ev["status"] = "done"; kept_today.append(ev)

    remaining = sum(u["new"] for u in units)
    days_left = max(1, (deadline - today).days + 1)
    required = math.ceil(remaining / days_left)
    recent = pace.get("last14_new", 0) / 14.0
    daily = int(min(CFG["max_daily"], max(CFG["min_daily"], required, math.ceil(recent))))

    # Today: subtract what you've already done, and don't plan past the latest start time.
    hh, mm = map(int, CFG["latest_start_today"].split(":"))
    day = today
    left = daily - pace.get("today_new", 0)
    if now.time() > time(hh, mm) or left < CFG["min_chunk"]:
        day, left = today + timedelta(days=1), daily

    sh, sm = map(int, CFG["start"].split(":"))

    def day_start(d):
        t = datetime.combine(d, time(sh, sm), TZ)
        if d == today:
            if kept_today:
                t = max(t, max(datetime.fromisoformat(e["end"]) for e in kept_today) + timedelta(minutes=CFG["gap"]))
            if now > t:
                t = now + timedelta(minutes=(5 - now.minute % 5) % 5 or 5)
                t = t.replace(second=0, microsecond=0)
        return t

    clock = {}
    plan = []

    def add(d, cond, cards, part, kind, extra=""):
        t = clock.get(d) or day_start(d)
        if kind == "study":
            mins = max(10, 5 * math.ceil(cards * spn / 60 * CFG["buffer"] / 5))
        else:
            mins = CFG["recap_minutes"]
        end = t + timedelta(minutes=mins)
        clock[d] = end + timedelta(minutes=CFG["gap"])
        plan.append({"date": d.isoformat(), "start": t.isoformat(), "end": end.isoformat(),
                     "condition": cond["condition"], "division": cond["division"], "cards": cards,
                     "part": part, "kind": kind, "decks": cond["decks"], "extra": extra})

    # Anki reviews for the whole Medicine deck come first each evening, sized by what is due.
    spr = float(reviews.get("sec_per_review", 15))
    spn = float(pace.get("sec_per_new", 23))
    for off, n in sorted(((int(k), int(v)) for k, v in reviews["due_by_offset"].items())):
        if n <= 0:
            continue
        d = today + timedelta(days=off)
        t = clock.get(d) or day_start(d)
        mins = max(CFG["min_reviews"], 5 * math.ceil(n * spr / 60 * CFG["buffer"] / 5))
        end = t + timedelta(minutes=mins)
        clock[d] = end + timedelta(minutes=CFG["gap"])
        plan.append({"date": d.isoformat(), "start": t.isoformat(), "end": end.isoformat(),
                     "condition": "Anki reviews", "division": "Medicine deck", "cards": n, "part": "",
                     "kind": "reviews", "decks": ["Medicine (all subdecks)"],
                     "extra": f"{mins} min: your average of {spr:.0f} s per review plus 20% extra"})

    last_day_of = {}
    for u in units:
        if u["new"] == 0:
            # Its cards sit in decks planned for an earlier condition: recap straight after.
            d = max([last_day_of.get(a, day) for a in u["after"]] + [day])
            add(d, u, 0, "", "recap", "Covered by: " + ", ".join(u["after"]))
            last_day_of[u["condition"]] = d
            continue
        rest, chunks = u["new"], []
        while rest > 0:
            # Finish a condition in one sitting when it only overruns the day a little;
            # split only conditions too big for a day; otherwise start it fresh tomorrow.
            if rest <= max(left, 0) + max(10, daily // 3):
                take = rest
            elif rest > daily and left >= CFG["min_chunk"]:
                take = left
            else:
                day, left = day + timedelta(days=1), daily
                continue
            if take <= 0:
                day, left = day + timedelta(days=1), daily
                continue
            chunks.append((day, take))
            rest -= take
            left -= take
        for i, (d, n) in enumerate(chunks):
            part = f"{i + 1}/{len(chunks)}" if len(chunks) > 1 else ""
            add(d, u, n, part, "study")
        last_day_of[u["condition"]] = chunks[-1][0]
        if left <= 0:
            day, left = day + timedelta(days=1), daily

    finish = max((date.fromisoformat(p["date"]) for p in plan if p["kind"] != "reviews"), default=today)

    # Write the feed.
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Aragan//Phase 2 study plan//EN",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "X-WR-CALNAME:Phase 2 study plan",
             "X-WR-TIMEZONE:Europe/London", "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
             "X-PUBLISHED-TTL:PT1H"]
    stamp = datetime.now(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")

    def vevent(ev, title, desc):
        s = datetime.fromisoformat(ev["start"]).astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
        e = datetime.fromisoformat(ev["end"]).astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
        return ["BEGIN:VEVENT", f"UID:{uid(ev['date'], ev['condition'], ev.get('part', ''))}", f"DTSTAMP:{stamp}",
                f"DTSTART:{s}", f"DTEND:{e}", f"SUMMARY:{esc(title)}", f"DESCRIPTION:{esc(desc)}",
                "TRANSP:OPAQUE", "END:VEVENT"]

    def describe(ev):
        lines_ = [f"{ev['division']}"]
        if ev["kind"] == "reviews":
            return (f"{ev['cards']} reviews due in your Medicine deck ({ev['extra']}).\n"
                    "Forecast from Anki's schedule; it is refreshed every sync, and new cards you learn add to later days.")
        if ev["kind"] == "recap":
            lines_.append(ev["extra"] + ". Quick recap of how this condition fits into those decks.")
        else:
            lines_.append(f"{ev['cards']} new cards" + (f" (part {ev['part']})" if ev["part"] else "")
                          + f". Timed at your average of {spn:.0f} s per new card, learning steps included, plus 20% extra.")
        lines_.append("Decks:")
        lines_ += ["- " + p for p in ev["decks"]]
        return "\n".join(lines_)

    for ev in hist:
        if ev.get("kind") == "reviews":
            lines += vevent(ev, f"Anki reviews · {ev['cards']} due", describe(ev))
            continue
        tag = "✓ " if ev["status"] == "done" else "Moved: "
        lines += vevent(ev, tag + ev["condition"] + (f" ({ev['part']})" if ev.get("part") else ""),
                        describe(ev) + ("\n\nNot finished on the day, so it was rescheduled." if ev["status"] == "moved" else ""))
    for ev in kept_today:
        lines += vevent(ev, "✓ " + (ev["condition"] if ev.get("kind") != "reviews" else "Anki reviews done"), describe(ev))
    shown = False
    for ev in sorted(plan, key=lambda e: e["start"]):
        if ev["kind"] == "reviews":
            title = f"Anki reviews · {ev['cards']} due"
        elif ev["kind"] == "recap":
            title = f"Recap: {ev['condition']}"
        else:
            title = f"{ev['condition']}" + (f" ({ev['part']})" if ev["part"] else "") + f" · {ev['cards']} cards"
        desc = describe(ev)
        if not shown and ev["kind"] != "reviews":
            shown = True
            desc += (f"\n\nPlan: {daily} new cards a day, {remaining} left across {len(units)} conditions."
                     f" On this pace you finish on {finish.strftime('%d %b %Y')} (target {deadline.strftime('%d %b %Y')}).")
        lines += vevent(ev, title, desc)
    lines.append("END:VCALENDAR")
    out = []
    for l in lines:  # fold long lines at 75 octets
        b = l.encode()
        while len(b) > 75:
            cut = 75
            while (b[cut] & 0xC0) == 0x80:
                cut -= 1
            out.append(b[:cut].decode()); b = b" " + b[cut:]
        out.append(b.decode())
    open(os.path.join(HERE, FEED), "w").write("\r\n".join(out) + "\r\n")

    state = {"history": hist, "last_plan": plan + kept_today,
             "summary": {"run": now.isoformat(timespec="minutes"), "daily": daily, "remaining_cards": remaining,
                         "conditions_left": len(units), "finish": finish.isoformat(), "required_per_day": required,
                         "recent_per_day": round(recent, 1)}}
    json.dump(state, open(state_path, "w"), ensure_ascii=False, indent=1)
    print(json.dumps(state["summary"]))
    nxt = [p for p in plan if p["date"] == plan[0]["date"]] if plan else []
    for p in nxt:
        print(p["date"], p["start"][11:16], p["condition"], p["part"], p["cards"])


if __name__ == "__main__":
    main()
