#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MAFIA: Family Game Night
Tagline: Trust No One. Question Everything.

Version 1.7 — Solo Practice Edition

A complete, single-file Mafia party game server.
  * Python standard library ONLY (no pip installs, no paid hosting required)
  * Live worldwide multiplayer via Server-Sent Events (works on Render Free)
  * Private rooms with shareable invitation links
  * Randomized secret roles: Mafia, Doctor, Detective, Citizen
  * Secret night actions, secret voting, automatic elimination + win detection
  * Automated voice narration (browser text-to-speech) or human narrator script
  * Solo Practice Mode with computer-controlled players
  * Works on Android, iPhone and computers (responsive web app)

Render settings:
  Build command:  python -m py_compile mafia_server.py
  Start command:  python mafia_server.py
"""

import json
import os
import random
import re
import secrets
import sys
import threading
import time
import traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

APP_NAME = "MAFIA: Family Game Night"
TAGLINE = "Trust No One. Question Everything."
VERSION = "1.7"
EDITION = "Solo Practice Edition"

PORT = int(os.environ.get("PORT", "10000"))
MIN_PLAYERS = 6
MAX_PLAYERS = 10
ROOM_IDLE_SECONDS = 2 * 60 * 60      # delete rooms with no connected humans for 2h

# Phase timers in seconds: (night, day discussion, voting). "untimed" has no clock:
# phases advance only when players have finished their actions (safety limit below).
SPEEDS = {
    "untimed": (None, None, None),
    "fast": (30, 60, 30),
    "normal": (45, 120, 45),
    "relaxed": (60, 180, 60),
}
UNTIMED_SAFETY_SECONDS = 15 * 60     # untimed phases still end eventually if a player vanishes
DEFAULT_VOTE_SECONDS = 60            # voting is always timed: when time is up the computer votes for anyone who has not
VOTE_TIME_CHOICES = ("auto", "30", "45", "60", "90", "120")
MIN_NIGHT_SECONDS = 12               # let the night narration finish before dawn
ACK_TIMED_SECONDS = 30               # timed paces: how long the "Continue" screens wait
PRESENCE_GRACE_SECONDS = 60          # a player whose phone dozes off is not "absent" until this long

OPENING_STORIES = [
    "Welcome to Family Game Night. In the quiet town of Cedar Hollow, the harvest festival has just ended. "
    "But not everyone came to celebrate. Two strangers arrived with the carnival, and they are not leaving.",
    "Welcome to Family Game Night. The riverboat casino of Moss Landing lost its owner last week. "
    "Tonight the whispers say it was no accident, and the Mafia have come to collect what they are owed.",
    "Welcome to Family Game Night. Snow has cut the mountain village of Pinecrest off from the world. "
    "Until the pass clears, the townsfolk are trapped together, and so is the family that wants them gone.",
    "Welcome to Family Game Night. The lighthouse keeper of Gull Point was found at the bottom of the stairs. "
    "The sheriff called it a fall. The town knows better. The Mafia are already among you.",
    "Welcome to Family Game Night. Bellamy's Bakery has stood on Main Street for sixty years. "
    "This morning its windows were smashed and a note was left: pay, or sleep lightly. The family has arrived.",
    "Welcome to Family Game Night. The county fair brought ribbons, pies and two new faces nobody can place. "
    "By the time the Ferris wheel stopped turning, the Mafia had already chosen their first target.",
    "Welcome to Family Game Night. In Harbor Street everyone knows everyone, which makes the betrayal worse. "
    "Someone at this table swore the oath of the family. Tonight they begin their work.",
    "Welcome to Family Game Night. The old theater on Juniper Lane reopened with a sold-out show. "
    "When the curtain fell, the ticket money was gone and the manager with it. The Mafia run this town now.",
    "Welcome to Family Game Night. Grandma Rosa's recipe book was stolen from the church fundraiser, and with it the deed to the town square. "
    "The Mafia want the land. The town wants justice. Only one side will get what it wants.",
    "Welcome to Family Game Night. The last train left Willow Creek at sundown and it will not return until the Mafia are found. "
    "Lock your doors, trust your instincts, and question everything.",
]
NIGHT_LINES = [
    "Night %d falls over the town. The streets empty and the doors lock.",
    "Night %d. Lamps go out one by one, and the town holds its breath.",
    "Night %d settles in. Somewhere a dog barks, then goes quiet.",
    "Night %d. Fog rolls in off the water and swallows the streetlights.",
    "Night %d arrives. Curtains close, and the only sound is the clock in the square.",
    "Night %d. The town pretends to sleep. Nobody really does.",
]
DAWN_LINES = [
    "The sun rises on Day %d. The town awakens.",
    "Day %d begins. The town gathers in the square to count heads.",
    "Dawn breaks on Day %d. Doors creak open and neighbors glance at one another.",
    "Day %d. The rooster crows, and the town stumbles out to learn the news.",
]
QUIET_LINES = [
    "The night passed quietly. Nobody died.",
    "Morning finds every bed slept in. Nobody died last night.",
    "A rare peaceful night. Nobody died, though nobody slept well either.",
]

BOT_NAMES = ["Vinnie", "Rosa", "Sal", "Carmela", "Tony", "Gina", "Paulie",
             "Lucia", "Frankie", "Bianca", "Marco", "Sophia", "Enzo", "Nina"]

ROLE_INFO = {
    "mafia": {
        "name": "Mafia", "icon": "🕴️", "team": "mafia",
        "desc": "Each night, choose a victim together with your fellow Mafia. "
                "By day, blend in, deflect suspicion and steer the vote toward innocent townsfolk.",
    },
    "doctor": {
        "name": "Doctor", "icon": "🩺", "team": "town",
        "desc": "Each night, choose one person to protect (you may protect yourself). "
                "If the Mafia target that person, they survive.",
    },
    "detective": {
        "name": "Detective", "icon": "🔍", "team": "town",
        "desc": "Each night, investigate one person. You secretly learn whether they are Mafia. "
                "Use what you learn wisely — reveal too much and the Mafia will come for you.",
    },
    "citizen": {
        "name": "Citizen", "icon": "👤", "team": "town",
        "desc": "You have no night powers, but your voice and your vote matter. "
                "Listen carefully, question everything, and help the town find the Mafia.",
    },
}

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

LOCK = threading.RLock()
ROOMS = {}


class GameError(Exception):
    """An error message that is safe to show to the player."""


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def clean_name(raw, default="Player"):
    name = str(raw or "")
    name = re.sub(r"[\x00-\x1f\x7f<>]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    if not name:
        name = default
    return name[:16]


def clean_text(raw, limit=240):
    text = str(raw or "")
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def new_room_code():
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(5))
        if code not in ROOMS:
            return code


def mafia_count_for(n, setting="auto"):
    """Auto: 1 Mafia for 6-7 players, 2 for 8-10. The host may force 1, 2 or 3."""
    if setting in ("1", "2", "3"):
        return int(setting)
    return 1 if n <= 7 else 2


def build_roles(n, mafia_setting="auto"):
    mafia = mafia_count_for(n, mafia_setting)
    roles = ["mafia"] * mafia + ["doctor", "detective"]
    roles += ["citizen"] * (n - len(roles))
    return roles


def weighted_choice(items, weight_fn):
    weights = [max(0.05, float(weight_fn(i))) for i in items]
    return random.choices(items, weights=weights, k=1)[0]


def role_name(role):
    return ROLE_INFO.get(role, {}).get("name", "Unknown")


# --------------------------------------------------------------------------
# Game model
# --------------------------------------------------------------------------

class Player:
    def __init__(self, pid, name, bot=False):
        self.pid = pid
        self.name = name
        self.bot = bot
        self.token = secrets.token_urlsafe(12)
        self.role = None
        self.alive = True
        self.connected = bot          # bots are always "present"
        self.streams = 0              # open event streams (tabs)
        self.last_seen = time.time()
        self.mem = {"susp": {}, "checked": {}}   # bot memory

    def reset_for_game(self):
        self.role = None
        self.alive = True
        self.mem = {"susp": {}, "checked": {}}

    def present(self):
        """Bots are always present; a human counts as present while connected or within the grace period."""
        return self.bot or self.connected or (time.time() - self.last_seen) < PRESENCE_GRACE_SECONDS


class Room:
    def __init__(self, code, solo=False):
        self.code = code
        self.solo = solo
        self.players = {}             # pid -> Player (insertion ordered)
        self.host_id = None
        self.phase = "lobby"          # lobby | intro | night | day | vote | dusk | ended
        self.phase_id = 0
        self.phase_end = None
        self.round = 0
        self.settings = {
            "mode": "online",         # online (everyone on their own device) | inperson (same room)
            "narration": "human",     # in-person only: human (host reads script) | hostvoice (host device speaks)
            "speed": "untimed",       # untimed | fast | normal | relaxed
            "reveal_votes": True,
            "mafia_count": "auto",    # auto | 1 | 2 | 3
            "vote_time": "auto",      # voting countdown in seconds: auto (pace default) | 30 | 45 | 60 | 90 | 120
        }
        self.doctor_prev_self = False # did the Doctor protect themself last night? (no two nights in a row)
        self.log = []
        self.log_seq = 0
        self.night = None
        self.votes = {}
        self.ready = set()
        self.winner = None
        self.detective_results = {}   # pid -> [ {pid,name,mafia} ]
        self.heat = {}                # pid -> how threatening to the Mafia
        self.accusations = []         # [(accuser_pid, accused_pid)] made today (computer players)
        self.last_accusations = []    # accusations from the previous day
        self.last_votes = {}          # ballots from the previous day
        self.auto_voted = set()       # players whose ballot the computer cast for them today
        self.quiet_rounds = 0         # consecutive rounds with no death or elimination
        self.night_death = False
        self.phase_start = time.time()
        self.scheduled = []           # (due_time, phase_id, callable)
        self.version = 0
        self.created = time.time()
        self.touched = time.time()
        self.games_played = 0
        self.cond = threading.Condition(LOCK)

    # ---------------- basic utilities ----------------

    def bump(self):
        self.version += 1
        self.touched = time.time()
        self.cond.notify_all()

    def add_log(self, kind, text, who=None, private=None, speak=False):
        self.log_seq += 1
        entry = {
            "id": self.log_seq, "kind": kind, "text": text, "who": who,
            "to": list(private) if private else None, "speak": bool(speak),
            "ts": time.time(),
        }
        self.log.append(entry)
        if len(self.log) > 400:
            self.log = self.log[-400:]
        return entry

    def narrate(self, text, private=None):
        # Public narration is spoken aloud; private narration is text only.
        self.add_log("narrator", text, private=private, speak=private is None)

    def system(self, text):
        self.add_log("system", text)

    def timers(self):
        return SPEEDS.get(self.settings.get("speed"), SPEEDS["untimed"])

    def untimed(self):
        return self.timers()[0] is None

    def phase_seconds(self, idx):
        """Seconds for night (0), day (1) or vote (2); untimed paces use the safety limit."""
        secs = self.timers()[idx]
        return secs if secs else UNTIMED_SAFETY_SECONDS

    def vote_seconds(self):
        """Voting is mandatory and always on a clock. Auto: the pace's vote timer, or 60 s when untimed."""
        setting = str(self.settings.get("vote_time", "auto"))
        if setting.isdigit():
            return int(setting)
        secs = self.timers()[2]
        return secs if secs else DEFAULT_VOTE_SECONDS

    def ack_seconds(self):
        """How long a 'press Continue' screen may wait before moving on by itself."""
        if not any(p.connected for p in self.humans()):
            return 15                       # nobody human is watching; keep the bots moving
        return UNTIMED_SAFETY_SECONDS if self.untimed() else ACK_TIMED_SECONDS

    def set_phase(self, name, seconds=None):
        self.phase = name
        self.phase_id += 1
        self.phase_start = time.time()
        self.phase_end = (time.time() + seconds) if seconds else None
        self.scheduled = []
        self.bump()

    def schedule(self, delay, fn):
        self.scheduled.append((time.time() + max(0.0, delay), self.phase_id, fn))

    def alive_players(self):
        return [p for p in self.players.values() if p.alive]

    def alive_humans(self):
        return [p for p in self.players.values() if p.alive and not p.bot]

    def humans(self):
        return [p for p in self.players.values() if not p.bot]

    def mafia_pids(self, alive_only=False):
        return [p.pid for p in self.players.values()
                if p.role == "mafia" and (p.alive or not alive_only)]

    def require_host(self, pid):
        if pid != self.host_id:
            raise GameError("Only the host can do that.")

    def pending_players(self):
        """Humans the current phase is still waiting on."""
        if self.phase == "night" and self.night:
            return [p for p in self.alive_humans()
                    if p.role in ("mafia", "doctor", "detective") and p.pid not in self.night["acted"]]
        if self.phase == "vote":
            return [p for p in self.alive_humans() if p.pid not in self.votes]
        if self.phase in ("intro", "day", "dusk"):
            return [p for p in self.ack_needed() if p.pid not in self.ready]
        return []

    def waiting_on(self, p):
        """Should the game keep waiting for this human? Untimed games wait for everyone who has not
        plainly left; timed games wait while the player is present (connected or within grace)."""
        if p.bot:
            return True
        if self.untimed():
            return True
        return p.present()

    def can_skip_absent(self):
        """The host may move on only when everyone still pending has been absent past the grace period."""
        pend = self.pending_players()
        return bool(pend) and all(not p.present() for p in pend)

    def in_game(self):
        return self.phase not in ("lobby", "ended")

    # ---------------- lobby management ----------------

    def add_player(self, name, bot=False):
        if self.phase != "lobby":
            raise GameError("That game has already started. Ask the host to start a new round.")
        if len(self.players) >= MAX_PLAYERS:
            raise GameError("The room is full (%d players max)." % MAX_PLAYERS)
        name = clean_name(name, "Computer" if bot else "Player")
        base, i = name, 2
        while any(p.name.lower() == name.lower() for p in self.players.values()):
            name = "%s %d" % (base, i)
            i += 1
        pid = secrets.token_hex(4)
        while pid in self.players:
            pid = secrets.token_hex(4)
        p = Player(pid, name, bot)
        self.players[pid] = p
        if self.host_id is None and not bot:
            self.host_id = pid
        self.system("%s%s joined the room." % (name, " (computer)" if bot else ""))
        self.bump()
        return p

    def add_bot(self):
        used = {p.name for p in self.players.values()}
        pool = [n for n in BOT_NAMES if n not in used] or BOT_NAMES
        return self.add_player(random.choice(pool), bot=True)

    def remove_player(self, pid, reason="left"):
        p = self.players.get(pid)
        if not p:
            return
        was_alive = p.alive
        del self.players[pid]
        if pid in self.ready:
            self.ready.discard(pid)
        self.votes.pop(pid, None)
        if self.night:
            self.night["acted"].discard(pid)
            self.night["mafia"].pop(pid, None)
        if self.in_game():
            self.system("%s %s the town." % (p.name, reason))
            if was_alive and not self.check_win():
                self.after_roster_change()
        else:
            self.system("%s left the room." % p.name)
        if self.host_id == pid:
            self.host_id = None
            for q in self.players.values():
                if not q.bot and q.connected:
                    self.host_id = q.pid
                    break
            if self.host_id is None:
                for q in self.players.values():
                    if not q.bot:
                        self.host_id = q.pid
                        break
            if self.host_id:
                self.system("%s is now the host." % self.players[self.host_id].name)
        self.bump()

    def after_roster_change(self):
        if self.phase == "night":
            self.check_night_done()
        elif self.phase == "vote":
            self.check_vote_done()
        elif self.phase in ("day", "intro", "dusk"):
            self.check_ready()

    def update_setting(self, key, value):
        if key == "mode":
            if value not in ("online", "inperson"):
                raise GameError("Unknown play mode.")
            self.settings[key] = value
        elif key == "narration":
            if value not in ("human", "hostvoice"):
                raise GameError("Unknown narration mode.")
            self.settings[key] = value
        elif key == "mafia_count":
            if str(value) not in ("auto", "1", "2", "3"):
                raise GameError("Unknown Mafia count.")
            self.settings[key] = str(value)
        elif key == "vote_time":
            if str(value) not in VOTE_TIME_CHOICES:
                raise GameError("Unknown voting time.")
            self.settings[key] = str(value)
        elif key == "speed":
            if value not in SPEEDS:
                raise GameError("Unknown pace.")
            self.settings[key] = value
        elif key == "reveal_votes":
            self.settings[key] = value in (True, "true", "True", 1, "1", "yes")
        else:
            raise GameError("Unknown setting.")
        self.system("Setting changed: %s = %s" % (key.replace("_", " "), self.settings[key]))
        self.bump()

    # ---------------- game start / end ----------------

    def start_game(self, pid):
        self.require_host(pid)
        if self.phase != "lobby":
            raise GameError("The game is already running.")
        n = len(self.players)
        if n < MIN_PLAYERS:
            raise GameError("You need at least %d players. Invite friends or add computer players." % MIN_PLAYERS)
        if n > MAX_PLAYERS:
            raise GameError("Too many players (%d max)." % MAX_PLAYERS)
        mafia_n = mafia_count_for(n, self.settings.get("mafia_count", "auto"))
        if n - mafia_n - 2 < 1 or mafia_n >= n - mafia_n:
            raise GameError("Too many Mafia for %d players. Choose a smaller Mafia count." % n)
        roles = build_roles(n, self.settings.get("mafia_count", "auto"))
        random.shuffle(roles)
        for p, r in zip(self.players.values(), roles):
            p.reset_for_game()
            p.role = r
        self.round = 0
        self.winner = None
        self.votes = {}
        self.ready = set()
        self.night = None
        self.detective_results = {}
        self.heat = {p.pid: 0.0 for p in self.players.values()}
        self.accusations = []
        self.last_accusations = []
        self.last_votes = {}
        self.auto_voted = set()
        self.quiet_rounds = 0
        self.night_death = False
        self.doctor_prev_self = False
        self.log = []
        self.games_played += 1
        mafia = self.mafia_pids()
        self.system("Game %d started with %d players: %d Mafia, 1 Doctor, 1 Detective, %d Citizens."
                    % (self.games_played, n, len(mafia), n - len(mafia) - 2))
        self.narrate(random.choice(OPENING_STORIES))
        self.narrate("The cards have been dealt. Look at your secret role card now, keep it hidden from the people "
                     "around you, and press Continue when you are ready.")
        if len(mafia) > 1:
            names = [self.players[m].name for m in mafia]
            self.narrate("Mafia: your partners in crime are %s." % " and ".join(names), private=mafia)
        else:
            self.narrate("Mafia: you work alone tonight. Nobody else knows who you are.", private=mafia)
        self.ready = set()
        self.set_phase("intro", self.ack_seconds())

    def check_win(self):
        if self.phase == "ended":
            return True
        alive = self.alive_players()
        m = sum(1 for p in alive if p.role == "mafia")
        t = len(alive) - m
        if m == 0:
            self.end_game("town")
            return True
        if m >= t:
            self.end_game("mafia")
            return True
        return False

    def end_game(self, winner):
        self.winner = winner
        if winner == "town":
            self.narrate("The last of the Mafia has fallen. The town is safe once more. The Town wins!")
        elif winner == "draw":
            self.narrate("Night after night, nothing changes. The town and the Mafia have reached a stalemate. "
                         "The game ends in a draw.")
        else:
            self.narrate("The Mafia now outnumber the townsfolk. Darkness takes the town. The Mafia win!")
        roles = ", ".join("%s was %s" % (p.name, role_name(p.role)) for p in self.players.values())
        self.system("Final roles — " + roles + ".")
        self.set_phase("ended", None)

    def play_again(self, pid):
        self.require_host(pid)
        if self.phase != "ended":
            raise GameError("The current game is still running.")
        for p in self.players.values():
            p.reset_for_game()
        self.round = 0
        self.winner = None
        self.votes = {}
        self.ready = set()
        self.night = None
        self.detective_results = {}
        self.log = []
        self.system("Back in the lobby. The host can start a new game when everyone is ready.")
        self.set_phase("lobby", None)

    # ---------------- night ----------------

    def begin_night(self):
        self.round += 1
        night_secs = self.phase_seconds(0)
        self.night = {"mafia": {}, "doctor": None, "detective": None, "acted": set()}
        self.set_phase("night", night_secs)
        self.narrate(random.choice(NIGHT_LINES) % self.round)
        self.narrate("Mafia, it is time. Choose tonight's victim on your screen.")
        if any(p.role == "doctor" for p in self.alive_players()):
            self.narrate("Doctor, choose someone to protect tonight.")
        if any(p.role == "detective" for p in self.alive_players()):
            self.narrate("Detective, choose someone to investigate tonight.")
        for b in self.alive_players():
            if b.bot and b.role in ("mafia", "doctor", "detective"):
                delay = random.uniform(2.0, max(3.0, min(10.0, night_secs - 8)))
                self.schedule(delay, lambda b=b: self.bot_night(b))
        self.check_night_done()

    def night_action(self, pid, target):
        if self.phase != "night" or not self.night:
            raise GameError("It is not night right now.")
        p = self.players.get(pid)
        t = self.players.get(target)
        if not p or not p.alive:
            raise GameError("The dead cannot act.")
        if p.role not in ("mafia", "doctor", "detective"):
            raise GameError("You have no night action. Sleep tight.")
        if pid in self.night["acted"]:
            raise GameError("You have already made your choice tonight.")
        if not t or not t.alive:
            raise GameError("Choose a living player.")
        if p.role == "mafia":
            if t.role == "mafia":
                raise GameError("You cannot target a fellow Mafia member.")
            self.night["mafia"][pid] = target
            self.add_log("mafia", "%s wants to target %s." % (p.name, t.name),
                         private=self.mafia_pids())
        elif p.role == "doctor":
            if target == pid and self.doctor_prev_self:
                raise GameError("You protected yourself last night. Tonight you must protect someone else.")
            self.night["doctor"] = target
        elif p.role == "detective":
            if target == pid:
                raise GameError("You already know you are not Mafia. Investigate someone else.")
            self.night["detective"] = (pid, target)
        self.night["acted"].add(pid)
        self.bump()
        self.check_night_done()

    def check_night_done(self):
        if self.phase != "night" or not self.night:
            return
        actors = [p for p in self.alive_players()
                  if p.role in ("mafia", "doctor", "detective") and self.waiting_on(p)]
        if all(p.pid in self.night["acted"] for p in actors):
            # Everyone has acted: end the night soon, but let the narration finish first and keep a
            # small delay so the end of night does not reveal who acted last.
            earliest = max(self.phase_start + MIN_NIGHT_SECONDS, time.time() + 2.5)
            self.phase_end = min(self.phase_end or 1e18, earliest)

    def resolve_night(self):
        n = self.night or {"mafia": {}, "doctor": None, "detective": None, "acted": set()}
        self.night = None
        votes = [t for voter, t in n["mafia"].items()
                 if voter in self.players and self.players[voter].alive
                 and t in self.players and self.players[t].alive]
        target = None
        if votes:
            counts = {}
            for t in votes:
                counts[t] = counts.get(t, 0) + 1
            top = max(counts.values())
            target = random.choice([t for t, c in counts.items() if c == top])
        saved = target is not None and n["doctor"] == target
        doc = next((p for p in self.players.values() if p.role == "doctor"), None)
        self.doctor_prev_self = bool(doc and n["doctor"] == doc.pid)
        if n["detective"]:
            det, t = n["detective"]
            dp, tp = self.players.get(det), self.players.get(t)
            if dp and tp:
                is_m = tp.role == "mafia"
                self.detective_results.setdefault(det, []).append(
                    {"pid": t, "name": tp.name, "mafia": is_m})
                if dp.bot:
                    dp.mem["checked"][t] = is_m
                    dp.mem["susp"][t] = 50.0 if is_m else -50.0
                else:
                    self.narrate("Your investigation of %s is complete: %s %s"
                                 % (tp.name, tp.name,
                                    "IS a member of the Mafia!" if is_m else "is NOT Mafia."),
                                 private=[det])
        victim = None
        if target and not saved:
            victim = self.players[target]
            victim.alive = False
            self.night_death = True
            self.learn_from_night_death(victim)
        else:
            self.night_death = False
        self.narrate(random.choice(DAWN_LINES) % self.round)
        if victim:
            self.narrate("Last night, %s was murdered by the Mafia. %s was a %s."
                         % (victim.name, victim.name, role_name(victim.role)))
        elif target and saved:
            self.narrate("Last night the Mafia struck, but the Doctor was there in time. Nobody died.")
        else:
            self.narrate(random.choice(QUIET_LINES))
        if self.check_win():
            return
        self.begin_day()

    # ---------------- day ----------------

    def begin_day(self):
        day_secs = self.phase_seconds(1)
        if not any(p.connected for p in self.alive_humans()):
            day_secs = min(day_secs, 15)      # nobody human left to talk; keep it moving
        self.ready = set()
        self.votes = {}
        self.last_accusations = self.accusations
        self.accusations = []
        self.set_phase("day", day_secs)
        if self.untimed():
            self.narrate("The town gathers to discuss. Who do you suspect? "
                         "Voting begins when everyone is ready.")
        else:
            self.narrate("The town gathers to discuss. Who do you suspect? "
                         "Voting begins when the timer ends, or when everyone is ready.")
        for b in self.alive_players():
            if not b.bot:
                continue
            has_lead = b.role == "detective" and any(
                is_m and pid in self.players and self.players[pid].alive
                for pid, is_m in b.mem["checked"].items())
            if has_lead or random.random() < 0.8:
                self.schedule(random.uniform(1.5, max(3.0, min(14.0, day_secs - 6))),
                              lambda b=b: self.bot_day_chat(b))

    def ack_needed(self):
        """Players whose Continue / Ready press is needed in the current phase."""
        if self.phase == "day":
            return [p for p in self.alive_humans() if self.waiting_on(p)]
        if self.phase in ("intro", "dusk"):
            return [p for p in self.humans() if self.waiting_on(p)]
        return []

    def toggle_ready(self, pid):
        if self.phase not in ("intro", "day", "dusk"):
            raise GameError("There is nothing to be ready for right now.")
        p = self.players.get(pid)
        if not p:
            raise GameError("Unknown player.")
        if self.phase == "day" and not p.alive:
            raise GameError("Only living players can call for a vote.")
        if pid in self.ready:
            self.ready.discard(pid)
        else:
            self.ready.add(pid)
        self.bump()
        self.check_ready()

    def check_ready(self):
        needed = self.ack_needed()
        if needed and all(p.pid in self.ready for p in needed):
            self.advance()

    def advance(self):
        if self.phase == "day":
            self.begin_vote()
        elif self.phase in ("intro", "dusk"):
            self.begin_night()

    def call_vote(self, pid):
        """Host override: move the current waiting phase along."""
        self.require_host(pid)
        if self.phase == "day":
            self.system("The host has called the vote.")
            self.advance()
        elif self.phase in ("intro", "dusk"):
            self.system("The host moved the game along.")
            self.advance()
        elif self.phase in ("night", "vote"):
            if not self.can_skip_absent():
                raise GameError("Players who are still here have not finished yet.")
            names = ", ".join(p.name for p in self.pending_players())
            self.system("The host moved on without %s (absent)." % names)
            self.phase_end = time.time()      # resolves on the next tick
            self.bump()
        else:
            raise GameError("There is nothing to move along right now.")

    # ---------------- voting ----------------

    def begin_vote(self):
        vote_secs = self.vote_seconds()
        self.votes = {}
        self.auto_voted = set()
        self.set_phase("vote", vote_secs)
        self.narrate("It is time to vote. Voting is mandatory: you have %d seconds to choose who to eliminate. "
                     "If you do not vote in time, the computer will vote for you. "
                     "The person with the most votes will be eliminated." % vote_secs)
        for b in self.alive_players():
            if b.bot:
                self.schedule(random.uniform(2.0, max(3.0, min(12.0, vote_secs - 6))),
                              lambda b=b: self.bot_vote(b))
        self.check_vote_done()

    def cast_vote(self, pid, target):
        if self.phase != "vote":
            raise GameError("Voting is not open right now.")
        p = self.players.get(pid)
        if not p or not p.alive:
            raise GameError("The dead cannot vote.")
        if pid in self.votes:
            raise GameError("You have already voted.")
        if target != "skip":
            t = self.players.get(target)
            if not t or not t.alive:
                raise GameError("Choose a living player.")
            if target == pid:
                raise GameError("You cannot vote for yourself.")
        self.votes[pid] = target
        self.bump()
        self.check_vote_done()

    def check_vote_done(self):
        if self.phase != "vote":
            return
        voters = [p for p in self.alive_players() if self.waiting_on(p)]
        if voters and all(p.pid in self.votes for p in voters):
            self.phase_end = min(self.phase_end or 1e18, time.time() + 1.5)

    def auto_vote_target(self, p):
        """Pick a ballot for a player who ran out of time: lean on today's accusations, otherwise random."""
        cands = [q for q in self.alive_players() if q.pid != p.pid]
        if p.role == "mafia":
            cands = [q for q in cands if q.role != "mafia"] or cands
        if not cands:
            return None
        acc = self.accusation_counts(exclude=p.pid)
        return weighted_choice(cands, lambda q: 1.0 + 2.0 * acc.get(q.pid, 0))

    def cast_missing_votes(self):
        """Voting is mandatory: the computer votes for every living player who did not vote in time."""
        for p in self.alive_players():
            if p.pid in self.votes:
                continue
            t = self.auto_vote_target(p)
            if t is None:
                continue
            self.votes[p.pid] = t.pid
            self.auto_voted.add(p.pid)
            self.system("%s did not vote in time — the computer voted for them." % p.name)

    def resolve_vote(self):
        self.cast_missing_votes()
        votes = {v: t for v, t in self.votes.items()
                 if v in self.players and self.players[v].alive}
        counts = {}
        skips = 0
        for v, t in votes.items():
            if t == "skip":
                skips += 1
            elif t in self.players and self.players[t].alive:
                counts[t] = counts.get(t, 0) + 1
        eliminated = None
        if counts:
            top = max(counts.values())
            leaders = [t for t, c in counts.items() if c == top]
            if len(leaders) == 1 and top > skips:
                eliminated = self.players[leaders[0]]
        tally = sorted(counts.items(), key=lambda kv: -kv[1])
        parts = ["%s: %d" % (self.players[t].name, c) for t, c in tally]
        if skips:
            parts.append("Skip: %d" % skips)
        self.system("Vote tally — " + (", ".join(parts) if parts else "no votes were cast") + ".")
        if self.settings.get("reveal_votes") and votes:
            detail = ", ".join("%s → %s%s" % (self.players[v].name,
                                              "skip" if t == "skip" else self.players[t].name,
                                              " (computer)" if v in self.auto_voted else "")
                               for v, t in votes.items() if t == "skip" or t in self.players)
            self.system("Ballots: " + detail + ".")
        if eliminated:
            eliminated.alive = False
            self.narrate("The town has spoken. %s has been eliminated. %s was a %s."
                         % (eliminated.name, eliminated.name, role_name(eliminated.role)))
        else:
            self.narrate("The town could not agree. Nobody was eliminated today.")
        self.update_bot_minds(votes, eliminated)
        self.last_votes = votes
        self.votes = {}
        if self.check_win():
            return
        if eliminated or self.night_death:
            self.quiet_rounds = 0
        else:
            self.quiet_rounds += 1
            if self.quiet_rounds >= 3:
                self.end_game("draw")
                return
        self.ready = set()
        self.set_phase("dusk", self.ack_seconds())
        self.narrate("Dusk settles over the town. Press Continue when you are ready for night to fall.")

    # ---------------- chat ----------------

    def chat(self, pid, text):
        p = self.players.get(pid)
        text = clean_text(text)
        if not p or not text:
            return
        if self.phase in ("lobby", "ended", "intro"):
            self.add_log("chat", text, who=p.name)
        elif self.phase == "night":
            if p.role == "mafia" and p.alive:
                self.add_log("mafia", text, who=p.name, private=self.mafia_pids())
            else:
                raise GameError("It is night. Only the Mafia may talk until dawn.")
        else:
            if not p.alive:
                raise GameError("The dead cannot speak. Watch quietly from beyond.")
            self.add_log("chat", text, who=p.name)
        self.bump()

    # ---------------- timing ----------------

    def tick(self, now):
        due = [s for s in self.scheduled if s[0] <= now]
        if due:
            self.scheduled = [s for s in self.scheduled if s[0] > now]
            for _, phase_id, fn in due:
                if phase_id == self.phase_id:
                    try:
                        fn()
                    except GameError:
                        pass
                    except Exception:
                        traceback.print_exc()
        if self.phase in ("night", "vote", "intro", "day", "dusk") and int(now) % 5 == 0 and not self.untimed():
            # In timed paces a player who left may stop blocking once the grace period passes.
            self.after_roster_change()
        if self.phase_end and now >= self.phase_end:
            self.phase_end = None
            phase = self.phase
            if phase == "intro":
                self.begin_night()
            elif phase == "night":
                self.resolve_night()
            elif phase == "day":
                self.begin_vote()
            elif phase == "vote":
                self.resolve_vote()
            elif phase == "dusk":
                self.begin_night()

    # ---------------- computer players ----------------

    def bot_night(self, b):
        if self.phase != "night" or not b.alive or not self.night or b.pid in self.night["acted"]:
            return
        alive = self.alive_players()
        target = None
        if b.role == "mafia":
            picks = list(self.night["mafia"].values())
            cands = [p for p in alive if p.role != "mafia"]
            if not cands:
                return
            if picks and random.random() < 0.8 and picks[-1] in self.players:
                target = self.players[picks[-1]]
            else:
                target = weighted_choice(cands, lambda p: 1.0 + self.heat.get(p.pid, 0.0))
            line = random.choice([
                "Let's take out %s tonight.", "%s is getting too close. Deal with them.",
                "I vote %s. Quiet and clean.", "%s talks too much. Tonight it ends.",
            ]) % target.name
            self.add_log("mafia", line, who=b.name, private=self.mafia_pids())
        elif b.role == "doctor":
            others = [p for p in alive if p.pid != b.pid]
            if (random.random() < 0.3 and not self.doctor_prev_self) or not others:
                target = b
            else:
                target = weighted_choice(others, lambda p: 1.0 + self.heat.get(p.pid, 0.0))
        elif b.role == "detective":
            cands = [p for p in alive if p.pid != b.pid and p.pid not in b.mem["checked"]]
            if not cands:
                cands = [p for p in alive if p.pid != b.pid]
            if not cands:
                return
            target = max(cands, key=lambda p: b.mem["susp"].get(p.pid, 0.0) + random.uniform(0, 1.0))
        if target:
            self.night_action(b.pid, target.pid)

    def accusation_counts(self, exclude=None):
        counts = {}
        for accuser, accused in self.accusations:
            if accuser == exclude:
                continue
            if accused in self.players and self.players[accused].alive:
                counts[accused] = counts.get(accused, 0) + 1
        return counts

    def bot_top_suspect(self, b):
        alive = [p for p in self.alive_players() if p.pid != b.pid]
        if b.role == "mafia":
            alive = [p for p in alive if p.role != "mafia"]
        if not alive:
            return None, 0.0
        acc = self.accusation_counts(exclude=b.pid)
        if b.role == "mafia":
            # Blend in: half the time follow the crowd, otherwise remove the biggest threat.
            if acc and random.random() < 0.5:
                scored = [(acc.get(p.pid, 0) + random.uniform(0, 0.8), p) for p in alive]
            else:
                scored = [(self.heat.get(p.pid, 0.0) + 0.5 * acc.get(p.pid, 0) + random.uniform(0, 1.5), p)
                          for p in alive]
        else:
            scored = [(b.mem["susp"].get(p.pid, 0.0) + 0.7 * acc.get(p.pid, 0) + random.uniform(0, 1.0), p)
                      for p in alive]
        scored.sort(key=lambda sp: -sp[0])
        return scored[0][1], scored[0][0]

    def bot_vote(self, b):
        if self.phase != "vote" or not b.alive or b.pid in self.votes:
            return
        target, score = self.bot_top_suspect(b)
        if target is None:
            return
        choice = target.pid
        if b.role != "mafia":
            if self.round == 1 and score < 1.3 and random.random() < 0.45:
                choice = "skip"
            elif self.round == 2 and score < 0.6 and random.random() < 0.25:
                choice = "skip"
        else:
            if random.random() < 0.08:
                choice = "skip"
        try:
            self.cast_vote(b.pid, choice)
        except GameError:
            pass

    def bot_day_chat(self, b):
        if self.phase != "day" or not b.alive:
            return
        text = None
        accused = None
        if b.role == "detective":
            known = [pid for pid, is_m in b.mem["checked"].items()
                     if is_m and pid in self.players and self.players[pid].alive]
            if known:
                accused = self.players[known[0]]
                text = random.choice([
                    "I have been watching %s closely. I am convinced they are Mafia.",
                    "Trust me on this one: %s is not who they say they are.",
                    "If we vote out %s today, we will not regret it.",
                    "Listen to me. %s is Mafia. I would stake my life on it.",
                ]) % accused.name
        if text is None:
            target, score = self.bot_top_suspect(b)
            threshold = 1.2 if self.round == 1 else 0.9
            if target is not None and score > threshold and random.random() < 0.75:
                accused = target
                text = random.choice([
                    "%s has been acting strange.", "I do not trust %s.",
                    "Why did %s vote the way they did?", "Something about %s feels off.",
                    "Has anyone else noticed how quiet %s has been?",
                    "My gut says %s. I cannot explain it.",
                ]) % target.name
            elif b.role == "mafia":
                text = random.choice([
                    "I say we trust each other... mostly.", "I was home all night, I promise.",
                    "Let's not rush to judgment.", "Whoever did this is very good at hiding.",
                    "We should listen to the quiet ones.",
                ])
            else:
                text = random.choice([
                    "I did not sleep a wink last night.", "Nobody panic. Let's think this through.",
                    "Somebody here is lying.", "I am just a humble citizen, I swear.",
                    "We need to be careful today.", "The Mafia are among us. Watch the eyes.",
                    "Let's hear from everyone before we vote.",
                ])
        if accused is not None:
            self.accusations.append((b.pid, accused.pid))
        self.add_log("chat", text, who=b.name)
        self.bump()

    def learn_from_night_death(self, victim):
        """Town bots assume the night victim was innocent: whoever pushed against them looks worse."""
        reveal = bool(self.settings.get("reveal_votes"))
        accusers = {a for a, t in self.last_accusations if t == victim.pid}
        voters = {v for v, t in self.last_votes.items() if t == victim.pid} if reveal else set()
        for b in self.players.values():
            if not b.bot or not b.alive or b.role == "mafia":
                continue
            s = b.mem["susp"]
            for pid in accusers | voters:
                if pid != b.pid and pid in self.players and self.players[pid].alive:
                    s[pid] = s.get(pid, 0.0) + 0.8
            s.pop(victim.pid, None)

    def update_bot_minds(self, votes, eliminated):
        reveal = bool(self.settings.get("reveal_votes"))
        # Threat level toward the Mafia: anyone who voted for or accused a Mafia member
        for voter, t in votes.items():
            if t != "skip" and t in self.players and self.players[t].role == "mafia":
                self.heat[voter] = self.heat.get(voter, 0.0) + (2.0 if reveal else 1.0)
        for accuser, accused in self.accusations:
            if accused in self.players and self.players[accused].role == "mafia":
                self.heat[accuser] = self.heat.get(accuser, 0.0) + 1.5
        for b in self.players.values():
            if not b.bot or not b.alive or b.role == "mafia":
                continue
            s = b.mem["susp"]
            if eliminated:
                # People who accused the eliminated player in chat
                for accuser, accused in self.accusations:
                    if accused == eliminated.pid and accuser != b.pid:
                        s[accuser] = s.get(accuser, 0.0) + (-1.0 if eliminated.role == "mafia" else 0.9)
            for voter, t in votes.items():
                if voter == b.pid or voter not in self.players or not reveal:
                    continue
                if eliminated and t == eliminated.pid:
                    s[voter] = s.get(voter, 0.0) + (-1.2 if eliminated.role == "mafia" else 1.0)
                elif eliminated and eliminated.role == "mafia" and t != "skip":
                    s[voter] = s.get(voter, 0.0) + 0.4
                if t == b.pid:
                    s[voter] = s.get(voter, 0.0) + 0.6
            if eliminated:
                s.pop(eliminated.pid, None)

    # ---------------- personalised view ----------------

    def view(self, pid):
        me = self.players.get(pid)
        now = time.time()
        ended = self.phase == "ended"
        is_mafia = bool(me and me.role == "mafia")
        night = self.night if self.phase == "night" else None
        players = []
        for p in self.players.values():
            d = {"pid": p.pid, "name": p.name, "bot": p.bot, "alive": p.alive,
                 "connected": p.connected, "host": p.pid == self.host_id}
            if p.role and (ended or not p.alive or p.pid == pid or (is_mafia and p.role == "mafia")):
                d["role"] = p.role
            if self.phase == "vote":
                d["voted"] = p.pid in self.votes
            if self.phase in ("day", "intro", "dusk"):
                d["ready"] = p.pid in self.ready
            if night and is_mafia and p.role == "mafia" and p.pid in night["mafia"]:
                tp = self.players.get(night["mafia"][p.pid])
                d["pick"] = tp.name if tp else None
            players.append(d)
        log = [{"id": e["id"], "kind": e["kind"], "text": e["text"], "who": e["who"],
                "speak": e["speak"], "private": e["to"] is not None}
               for e in self.log[-160:] if e["to"] is None or pid in e["to"]]
        view = {
            "app": APP_NAME, "tagline": TAGLINE, "version": VERSION, "edition": EDITION,
            "room": self.code, "solo": self.solo, "phase": self.phase, "phase_id": self.phase_id,
            "round": self.round, "settings": self.settings, "host": self.host_id,
            "winner": self.winner, "players": players, "log": log, "version_no": self.version,
            "min": MIN_PLAYERS, "max": MAX_PLAYERS,
            "time_left": (max(0.0, self.phase_end - now) if self.phase_end else None),
            "alive_count": len(self.alive_players()),
            "mafia_count": len(self.mafia_pids(alive_only=True)) if self.in_game() or ended else 0,
            "ready_count": len(self.ready), "votes_cast": len(self.votes),
            "timed": (not self.untimed()) or self.phase == "vote", "ack_needed": len(self.ack_needed()),
            "vote_seconds": self.vote_seconds(),
            "pending_count": len(self.pending_players()),
            "pending_names": [p.name for p in self.pending_players()] if self.phase in ("vote", "intro", "day", "dusk") else [],
            "can_skip": self.can_skip_absent(),
        }
        if me:
            view["you"] = {
                "pid": pid, "name": me.name, "role": me.role, "alive": me.alive,
                "is_host": pid == self.host_id,
                "acted": bool(night and pid in night["acted"]),
                "voted": self.votes.get(pid) if self.phase == "vote" else None,
                "ready": pid in self.ready,
                "det_results": self.detective_results.get(pid, []) if me.role == "detective" else [],
                "can_self_save": not self.doctor_prev_self,
            }
            if night and pid in night["acted"]:
                pick = None
                if me.role == "mafia":
                    pick = night["mafia"].get(pid)
                elif me.role == "doctor":
                    pick = night["doctor"]
                elif me.role == "detective" and night["detective"]:
                    pick = night["detective"][1]
                tp = self.players.get(pick) if pick else None
                view["you"]["pick_name"] = tp.name if tp else None
            if is_mafia:
                view["mafia_team"] = [self.players[m].name for m in self.mafia_pids()]
        return view


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

def api_create(data):
    name = clean_name(data.get("name"))
    solo = bool(data.get("solo"))
    with LOCK:
        code = new_room_code()
        room = Room(code, solo=solo)
        ROOMS[code] = room
        p = room.add_player(name)
        if solo:
            for _ in range(6):
                room.add_bot()
            room.system("Solo Practice: you are playing against computer players. "
                        "Add or remove computer players, then press Start.")
        return {"room": code, "pid": p.pid, "token": p.token}


def api_join(data):
    code = str(data.get("room", "")).strip().upper()
    with LOCK:
        room = ROOMS.get(code)
        if not room:
            raise GameError("Room not found. Check the code and try again.")
        p = room.add_player(clean_name(data.get("name")))
        return {"room": code, "pid": p.pid, "token": p.token}


def api_action(data):
    code = str(data.get("room", "")).strip().upper()
    pid = str(data.get("pid", ""))
    token = str(data.get("token", ""))
    kind = str(data.get("type", ""))
    with LOCK:
        room = ROOMS.get(code)
        p = room.players.get(pid) if room else None
        if not room or not p or p.token != token:
            raise GameError("Your session has expired. Please rejoin the room.")
        room.touched = time.time()
        if kind == "add_bot":
            room.require_host(pid)
            room.add_bot()
        elif kind == "fill_bots":
            room.require_host(pid)
            while len(room.players) < MIN_PLAYERS:
                room.add_bot()
        elif kind == "kick":
            room.require_host(pid)
            if room.phase != "lobby":
                raise GameError("Players can only be removed in the lobby.")
            target = str(data.get("target", ""))
            if target == pid:
                raise GameError("Use Leave to leave your own room.")
            if target in room.players:
                room.remove_player(target, reason="was removed from")
        elif kind == "settings":
            room.require_host(pid)
            room.update_setting(str(data.get("key", "")), data.get("value"))
        elif kind == "start":
            room.start_game(pid)
        elif kind == "night_action":
            room.night_action(pid, str(data.get("target", "")))
        elif kind == "vote":
            room.cast_vote(pid, str(data.get("target", "")))
        elif kind == "chat":
            room.chat(pid, data.get("text", ""))
        elif kind == "ready":
            room.toggle_ready(pid)
        elif kind == "call_vote":
            room.call_vote(pid)
        elif kind == "play_again":
            room.play_again(pid)
        elif kind == "leave":
            room.remove_player(pid, reason="left")
            if not room.humans():
                ROOMS.pop(code, None)
                room.cond.notify_all()
        else:
            raise GameError("Unknown action.")
        return {"ok": True}


# --------------------------------------------------------------------------
# Background ticker
# --------------------------------------------------------------------------

def ticker():
    while True:
        time.sleep(0.5)
        try:
            with LOCK:
                now = time.time()
                for code, room in list(ROOMS.items()):
                    try:
                        room.tick(now)
                    except Exception:
                        traceback.print_exc()
                    humans = room.humans()
                    idle = now - room.touched > ROOM_IDLE_SECONDS
                    if not humans or (idle and not any(p.connected for p in humans)):
                        ROOMS.pop(code, None)
                        room.cond.notify_all()
        except Exception:
            traceback.print_exc()


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MafiaFamilyGameNight/" + VERSION

    def log_message(self, fmt, *args):
        # Keep Render logs quiet; errors are still printed via traceback.
        return

    def _send(self, status, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            self._send(200, HTML_BYTES, "text/html; charset=utf-8")
        elif u.path == "/health":
            with LOCK:
                self._send(200, json.dumps({"ok": True, "rooms": len(ROOMS), "version": VERSION}))
        elif u.path == "/manifest.json":
            self._send(200, MANIFEST, "application/manifest+json")
        elif u.path == "/events":
            self.stream_events(parse_qs(u.query))
        else:
            self._send(404, json.dumps({"error": "Not found"}))

    def do_POST(self):
        u = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError
        except Exception:
            return self._send(400, json.dumps({"error": "Bad request"}))
        try:
            if u.path == "/api/create":
                resp = api_create(data)
            elif u.path == "/api/join":
                resp = api_join(data)
            elif u.path == "/api/action":
                resp = api_action(data)
            else:
                return self._send(404, json.dumps({"error": "Not found"}))
            self._send(200, json.dumps(resp))
        except GameError as e:
            self._send(400, json.dumps({"error": str(e)}))
        except Exception:
            traceback.print_exc()
            self._send(500, json.dumps({"error": "Server error. Please try again."}))

    def _sse_headers(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

    def _sse_write(self, event, data):
        payload = "event: %s\ndata: %s\n\n" % (event, json.dumps(data))
        self.wfile.write(payload.encode("utf-8"))
        self.wfile.flush()

    def stream_events(self, q):
        code = (q.get("room", [""])[0] or "").strip().upper()
        pid = q.get("pid", [""])[0] or ""
        token = q.get("token", [""])[0] or ""
        with LOCK:
            room = ROOMS.get(code)
            p = room.players.get(pid) if room else None
            if not room or not p or p.token != token:
                self._sse_headers()
                try:
                    self._sse_write("gone", {"message": "That room is no longer available."})
                except OSError:
                    pass
                return
            was_connected = p.connected
            p.connected = True
            p.streams += 1
            p.last_seen = time.time()
            if not was_connected and room.in_game():
                room.system("%s reconnected." % p.name)
                room.after_roster_change()
            room.bump()
        self._sse_headers()
        last_version = -1
        last_ping = time.time()
        try:
            while True:
                payload = None
                gone = False
                with LOCK:
                    if ROOMS.get(code) is not room or pid not in room.players:
                        gone = True
                    elif room.version != last_version:
                        payload = room.view(pid)
                        last_version = room.version
                    else:
                        room.cond.wait(timeout=10)
                if gone:
                    self._sse_write("gone", {"message": "You have left the room."})
                    break
                if payload is not None:
                    self._sse_write("state", payload)
                if time.time() - last_ping > 15:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with LOCK:
                p.streams = max(0, p.streams - 1)
                p.last_seen = time.time()
                if p.streams == 0 and not p.bot:
                    p.connected = False
                    if ROOMS.get(code) is room and pid in room.players:
                        if room.in_game():
                            room.system("%s lost connection." % p.name)
                            room.after_roster_change()
                        room.bump()
            try:
                self.connection.close()
            except OSError:
                pass


MANIFEST = json.dumps({
    "name": APP_NAME, "short_name": "Mafia", "start_url": "/", "display": "standalone",
    "background_color": "#0a0809", "theme_color": "#5a0d1f", "description": TAGLINE,
})

# --------------------------------------------------------------------------
# Web app (HTML / CSS / JavaScript)
# --------------------------------------------------------------------------

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#5a0d1f">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="description" content="MAFIA: Family Game Night — Trust No One. Question Everything.">
<title>MAFIA: Family Game Night</title>
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='12' fill='%230a0809'/%3E%3Ccircle cx='32' cy='32' r='22' fill='none' stroke='%23c8a456' stroke-width='3'/%3E%3Ctext x='32' y='41' font-family='serif' font-size='26' font-weight='bold' text-anchor='middle' fill='%23c8a456'%3EM%3C/text%3E%3C/svg%3E">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Cinzel:wght@500;700;900&family=Cormorant+Garamond:ital,wght@0,400;0,600;1,400&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#0a0809;--bg2:#120a0d;--panel:#1a0d12;--panel2:#22121a;--line:#3a1f28;
  --burg:#5a0d1f;--burg2:#7d1530;--burg3:#a01d3f;
  --gold:#c8a456;--gold2:#e8cf8a;--gold3:#8f7336;
  --cream:#f3e9d4;--muted:#b8a78a;--muted2:#7f7260;
  --danger:#d4473a;--ok:#6fb36f;--info:#8aa7d6;
  --shadow:0 10px 30px rgba(0,0,0,.55);
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--cream);
  font-family:"Cormorant Garamond",Georgia,"Times New Roman",serif;font-size:18px;line-height:1.35;
  -webkit-text-size-adjust:100%}
body{background:
  radial-gradient(1200px 600px at 50% -200px, rgba(125,21,48,.45), transparent 60%),
  radial-gradient(800px 400px at 100% 100%, rgba(200,164,86,.08), transparent 60%),
  var(--bg);min-height:100vh}
h1,h2,h3,.cinzel,button,.code{font-family:"Cinzel",Georgia,serif}
h1,h2,h3{margin:0;color:var(--gold2);letter-spacing:.04em;font-weight:700}
a{color:var(--gold2)}
button{cursor:pointer;border:1px solid var(--gold3);background:linear-gradient(180deg,var(--burg2),var(--burg));
  color:var(--gold2);padding:.7em 1.1em;border-radius:10px;font-size:.95rem;letter-spacing:.05em;
  box-shadow:0 4px 14px rgba(0,0,0,.4);transition:transform .08s,filter .15s}
button:hover{filter:brightness(1.12)}
button:active{transform:translateY(1px)}
button:disabled{opacity:.45;cursor:not-allowed;filter:none}
button.gold{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#2a1208;border-color:var(--gold2)}
button.ghost{background:transparent;border-color:var(--line);color:var(--muted)}
button.mini{padding:.25em .6em;font-size:.8rem;border-radius:7px}
button.wide{width:100%}
input,select,textarea{font-family:inherit;font-size:1.05rem;color:var(--cream);background:#0f0709;
  border:1px solid var(--line);border-radius:10px;padding:.6em .8em;width:100%;outline:none}
input:focus,select:focus{border-color:var(--gold)}
select option{background:#1a0d12}
.app{max-width:1040px;margin:0 auto;padding:14px 14px 40px}
.screen{display:none}.screen.on{display:block}
.panel{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);
  border-radius:16px;padding:16px;box-shadow:var(--shadow);position:relative}
.panel.gold{border-color:var(--gold3)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.spread{justify-content:space-between}
.stack>*+*{margin-top:12px}
.muted{color:var(--muted)}.small{font-size:.88rem}.center{text-align:center}
.tag{display:inline-block;font-family:"Cinzel",serif;font-size:.62rem;letter-spacing:.12em;padding:.15em .5em;
  border:1px solid var(--gold3);border-radius:6px;color:var(--gold);margin-left:6px;vertical-align:middle;text-transform:uppercase}
.tag.bot{border-color:var(--info);color:var(--info)}
.tag.you{border-color:var(--ok);color:var(--ok)}
.tag.dead{border-color:var(--danger);color:var(--danger)}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--ok);margin-right:8px;box-shadow:0 0 6px var(--ok)}
.off .dot{background:var(--muted2);box-shadow:none}
hr.orn{border:0;height:1px;background:linear-gradient(90deg,transparent,var(--gold3),transparent);margin:14px 0}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#2b0f18;color:var(--gold2);
  border:1px solid var(--gold3);padding:.7em 1.2em;border-radius:12px;box-shadow:var(--shadow);z-index:50;
  opacity:0;transition:opacity .25s;max-width:92vw;text-align:center;pointer-events:none}
.toast.show{opacity:1}
/* Home */
.hero{text-align:center;padding:38px 10px 20px}
.logo-ring{width:112px;height:112px;margin:0 auto 14px;border-radius:50%;border:3px solid var(--gold);
  display:flex;align-items:center;justify-content:center;font-family:"Cinzel",serif;font-size:58px;font-weight:900;
  color:var(--gold2);background:radial-gradient(circle at 50% 35%,#4a0a1a,#140508 70%);box-shadow:0 0 40px rgba(200,164,86,.25),inset 0 0 30px rgba(0,0,0,.6)}
.hero h1{font-size:clamp(1.6rem,6vw,2.6rem);font-weight:900;text-shadow:0 2px 12px rgba(0,0,0,.7)}
.hero h1 span{color:var(--cream);font-weight:500;font-size:.62em;display:block;letter-spacing:.25em;margin-top:4px}
.tagline{font-style:italic;color:var(--gold);letter-spacing:.08em;margin-top:8px;font-size:1.05rem}
.home-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:16px}
.feat{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin-top:16px}
.feat div{border:1px solid var(--line);border-radius:10px;padding:8px 10px;font-size:.9rem;color:var(--muted);background:rgba(0,0,0,.25)}
.feat b{color:var(--gold2);display:block;font-family:"Cinzel",serif;font-size:.75rem;letter-spacing:.08em}
/* Lobby */
.code{font-size:clamp(2rem,9vw,3.2rem);letter-spacing:.35em;color:var(--gold2);font-weight:900;text-align:center;
  padding:6px 0 0 .35em;text-shadow:0 0 18px rgba(232,207,138,.35)}
ul.plist{list-style:none;margin:0;padding:0}
ul.plist li{display:flex;align-items:center;padding:.5em .4em;border-bottom:1px solid var(--line)}
ul.plist li:last-child{border-bottom:0}
ul.plist .nm{flex:1;font-size:1.1rem}
.setgrid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px}
.setgrid label{display:block;font-size:.75rem;letter-spacing:.1em;color:var(--gold);font-family:"Cinzel",serif;margin-bottom:4px}
/* Game */
.gamebar{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 14px;margin-bottom:12px;
  border:1px solid var(--gold3);border-radius:14px;background:linear-gradient(90deg,#1c0a10,#2a0f1a 50%,#1c0a10);box-shadow:var(--shadow);
  position:sticky;top:6px;z-index:30}
.turnbadge{display:none;font-family:"Cinzel",serif;font-size:.72rem;letter-spacing:.1em;color:#2a1208;background:linear-gradient(180deg,var(--gold2),var(--gold));
  border-radius:8px;padding:.35em .6em;cursor:pointer;animation:pulse 1.2s infinite;white-space:nowrap}
.turnbadge.on{display:inline-block}
.action.attention{border-color:var(--gold2);box-shadow:0 0 0 2px var(--gold2),0 0 22px rgba(232,207,138,.35)}
.narsel{font-size:.8rem;padding:.35em .5em;width:auto;border-radius:8px}
.gamebar .ph{font-family:"Cinzel",serif;font-weight:700;color:var(--gold2);font-size:1.05rem;letter-spacing:.05em}
.timer{font-family:"Cinzel",serif;font-size:1.5rem;font-weight:900;color:var(--gold2);min-width:3.2em;text-align:center;
  padding:.1em .4em;border:1px solid var(--gold3);border-radius:10px;background:rgba(0,0,0,.4)}
.timer.low{color:var(--danger);border-color:var(--danger);animation:pulse 1s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.55}}
.banner{border:1px solid var(--gold3);border-left:5px solid var(--gold);background:rgba(0,0,0,.35);border-radius:12px;
  padding:12px 16px;font-style:italic;font-size:1.15rem;color:var(--cream);margin-bottom:12px;min-height:3em}
.banner small{display:block;font-style:normal;font-family:"Cinzel",serif;font-size:.68rem;letter-spacing:.14em;color:var(--gold);margin-bottom:4px}
.layout{display:grid;grid-template-columns:1fr;gap:12px}
@media(min-width:860px){.layout{grid-template-columns:1.25fr 1fr;align-items:start}}
.rolecard{position:relative;border-radius:16px;padding:16px 18px;border:1px solid var(--gold);cursor:pointer;
  background:linear-gradient(135deg,#2a0d18,#120609 60%);box-shadow:var(--shadow),inset 0 0 40px rgba(0,0,0,.5);overflow:hidden}
.rolecard::before{content:"";position:absolute;inset:6px;border:1px solid rgba(200,164,86,.35);border-radius:12px;pointer-events:none}
.rolecard .ic{font-size:2.6rem;float:left;margin-right:14px;line-height:1}
.rolecard h2{font-size:1.4rem}
.rolecard p{margin:.3em 0 0;color:var(--muted);font-size:1rem}
.rolecard.hidden{text-align:center;padding:26px}
.rolecard.hidden .ic{float:none;margin:0;font-size:2.2rem}
.rolecard.mafia{border-color:var(--burg3)}
.rolecard .team{position:absolute;top:10px;right:14px;font-family:"Cinzel",serif;font-size:.65rem;letter-spacing:.14em;color:var(--gold)}
.rolecard.dead{filter:grayscale(.6) brightness(.8)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:10px}
.pc{border:1px solid var(--line);border-radius:14px;padding:10px 10px 8px;background:linear-gradient(180deg,#1c0d13,#120609);
  position:relative;transition:transform .1s,border-color .15s;min-height:92px}
.pc .av{width:40px;height:40px;border-radius:50%;background:radial-gradient(circle at 40% 35%,var(--burg3),var(--burg));
  border:1px solid var(--gold3);display:flex;align-items:center;justify-content:center;font-family:"Cinzel",serif;font-weight:700;color:var(--gold2);margin-bottom:6px}
.pc .nm{font-size:1.02rem;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pc .st{font-size:.82rem;color:var(--muted);min-height:1.2em}
.pc.targetable{cursor:pointer;border-color:var(--gold3)}
.pc.targetable:hover{transform:translateY(-2px);border-color:var(--gold)}
.pc.selected{border-color:var(--gold2);box-shadow:0 0 0 2px var(--gold2),0 0 18px rgba(232,207,138,.35)}
.pc.dead{opacity:.55;background:#0d0608}
.pc.dead .av{filter:grayscale(1);background:#333}
.pc.you{border-color:var(--ok)}
.pc.ally{border-color:var(--burg3)}
.pc .corner{position:absolute;top:8px;right:8px;font-size:.9rem}
.pc .conn{position:absolute;top:12px;left:44px;width:8px;height:8px;border-radius:50%;background:var(--muted2)}
.pc .conn.on{background:var(--ok);box-shadow:0 0 6px var(--ok)}
.action{border:1px solid var(--gold3)}
.action h3{font-size:1rem;letter-spacing:.1em;margin-bottom:8px;color:var(--gold)}
.action .big{font-size:1.15rem}
.action .btns{display:flex;gap:10px;flex-wrap:wrap;margin-top:10px}
.script{border:1px dashed var(--gold3);border-radius:12px;padding:12px 14px;background:rgba(0,0,0,.35)}
.script h3{font-size:.85rem;letter-spacing:.14em;color:var(--gold)}
.script p{margin:.4em 0;font-size:1.25rem;line-height:1.4}
.script p.cur{color:var(--gold2)}
.log{height:min(52vh,460px);overflow-y:auto;padding:8px 10px;background:#0c0608;border:1px solid var(--line);border-radius:12px;
  font-size:.98rem;scroll-behavior:smooth}
.log .e{padding:.25em 0;border-bottom:1px dotted #2a161d;word-wrap:break-word}
.log .narrator{color:var(--gold2);font-style:italic}
.log .system{color:var(--muted2);font-size:.9rem}
.log .chat b{color:var(--gold)}
.log .mafia{color:#f0a0a8}.log .mafia b{color:#ff7d8a}
.log .private{background:rgba(138,167,214,.08);border-left:3px solid var(--info);padding-left:8px;color:#dfe7f6}
.chatrow{display:flex;gap:8px;margin-top:8px}
.chatrow input{flex:1}
.endcard{text-align:center;padding:26px 16px}
.endcard h2{font-size:clamp(1.5rem,6vw,2.4rem)}
.endcard .win{font-size:3rem;margin-bottom:6px}
table.roles{width:100%;border-collapse:collapse;margin-top:12px;font-size:1rem}
table.roles td{padding:.35em .5em;border-bottom:1px solid var(--line)}
table.roles td:last-child{text-align:right;color:var(--gold)}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.72);display:none;align-items:center;justify-content:center;z-index:40;padding:16px}
.modal.on{display:flex}
.modal .panel{max-width:620px;max-height:88vh;overflow:auto;width:100%}
.modal h3{margin:.8em 0 .3em;font-size:1rem;letter-spacing:.1em}
.modal p,.modal li{color:var(--muted)}
.modal b{color:var(--cream)}
.status{font-size:.8rem;color:var(--muted2);text-align:center;margin-top:10px;font-family:"Cinzel",serif;letter-spacing:.1em}
.footer{text-align:center;color:var(--muted2);font-size:.8rem;margin-top:24px;font-family:"Cinzel",serif;letter-spacing:.1em}
.iconbtn{background:transparent;border:1px solid var(--gold3);width:40px;height:40px;padding:0;border-radius:50%;font-size:1.1rem;display:inline-flex;align-items:center;justify-content:center}
@media(max-width:520px){
  .home-grid{grid-template-columns:1fr}
  .setgrid{grid-template-columns:1fr}
  .gamebar{padding:8px 10px}.gamebar .ph{font-size:.9rem}.gamebar .row{flex-wrap:nowrap;gap:6px}.timer{font-size:1.1rem;min-width:2.6em}.turnbadge{font-size:.62rem;padding:.3em .45em}
  .grid{grid-template-columns:repeat(auto-fill,minmax(118px,1fr))}
  .log{height:40vh}
}
</style>
</head>
<body>
<div class="app">

<!-- ================= HOME ================= -->
<section id="home" class="screen on">
  <div class="hero">
    <div class="logo-ring">M</div>
    <h1>MAFIA <span>Family Game Night</span></h1>
    <div class="tagline">Trust No One. Question Everything.</div>
  </div>
  <div class="panel gold stack">
    <div>
      <label class="small muted" for="name">YOUR NAME</label>
      <input id="name" maxlength="16" placeholder="Enter your name" autocomplete="nickname">
    </div>
    <div class="home-grid">
      <div class="panel stack">
        <h3>Host a Game</h3>
        <p class="muted small" style="margin:0">Create a private room and invite 5–9 friends with a link or code.</p>
        <button class="gold wide" id="btn-create">Create Private Room</button>
      </div>
      <div class="panel stack">
        <h3>Join a Game</h3>
        <input id="join-code" maxlength="5" placeholder="ROOM CODE" style="text-transform:uppercase;letter-spacing:.3em;text-align:center">
        <button class="wide" id="btn-join">Join Room</button>
      </div>
    </div>
    <div class="panel stack">
      <h3>Solo Practice</h3>
      <p class="muted small" style="margin:0">Learn the game against computer-controlled players. Great for new players and testing your poker face.</p>
      <button class="wide" id="btn-solo">Start Solo Practice</button>
    </div>
    <div class="row spread">
      <button class="ghost" id="btn-howto">How to Play</button>
      <span class="small muted">6–10 players · Free to play · Phone, tablet or computer</span>
    </div>
  </div>
  <div class="feat">
    <div><b>Secret Roles</b>Mafia, Doctor, Detective, Citizen</div>
    <div><b>Night Actions</b>Secret kills, saves and investigations</div>
    <div><b>Secret Voting</b>Automatic elimination and winner detection</div>
    <div><b>Narration</b>Automatic voice or a human narrator</div>
  </div>
  <div class="footer">Version __VERSION__ — __EDITION__</div>
</section>

<!-- ================= LOBBY ================= -->
<section id="lobby" class="screen">
  <div class="stack">
    <div class="panel gold">
      <div class="small muted center cinzel" style="letter-spacing:.2em">PRIVATE ROOM</div>
      <div class="code" id="lobby-code">-----</div>
      <div class="row" style="margin-top:10px">
        <input id="invite-link" readonly>
        <button class="mini" id="btn-copy">Copy Link</button>
        <button class="mini" id="btn-share">Share</button>
      </div>
      <p class="small muted center" style="margin:8px 0 0">Friends anywhere in the world can join with this link or the room code.</p>
    </div>
    <div class="layout">
      <div class="stack">
        <div class="panel">
          <div class="row spread"><h3>Players</h3><span class="muted small" id="lobby-count"></span></div>
          <ul class="plist" id="lobby-players"></ul>
          <div id="host-controls" class="stack" style="margin-top:12px">
            <div class="row">
              <button class="mini" id="btn-addbot">+ Computer Player</button>
              <button class="mini" id="btn-fill">Fill to 6</button>
            </div>
            <button class="gold wide" id="btn-start">Deal the Cards &amp; Start</button>
            <div class="small muted center" id="start-hint"></div>
          </div>
          <div id="guest-wait" class="small muted center" style="margin-top:12px">Waiting for the host to start the game…</div>
        </div>
        <div class="panel">
          <h3>Game Settings</h3>
          <div class="setgrid" style="margin-top:10px">
            <div><label>Play mode</label>
              <select id="set-mode" data-key="mode">
                <option value="online">Online — everyone on their own device</option>
                <option value="inperson">In person — same room</option>
              </select></div>
            <div id="narration-wrap"><label>Narrator (in person)</label>
              <select id="set-narration" data-key="narration">
                <option value="human">Human narrator — host reads the script</option>
                <option value="hostvoice">Host device — host's phone speaks</option>
              </select></div>
            <div><label>Pace</label>
              <select id="set-speed" data-key="speed">
                <option value="untimed">Untimed — wait for everyone</option>
                <option value="fast">Fast</option>
                <option value="normal">Normal</option>
                <option value="relaxed">Relaxed</option>
              </select></div>
            <div><label>Reveal ballots</label>
              <select id="set-reveal_votes" data-key="reveal_votes">
                <option value="true">After each vote</option>
                <option value="false">Never (totals only)</option>
              </select></div>
            <div><label>Mafia</label>
              <select id="set-mafia_count" data-key="mafia_count">
                <option value="auto">Auto (1 for 6–7, 2 for 8–10)</option>
                <option value="1">1 Mafia</option>
                <option value="2">2 Mafia</option>
                <option value="3">3 Mafia</option>
              </select></div>
            <div><label>Voting time</label>
              <select id="set-vote_time" data-key="vote_time">
                <option value="auto">Auto (60 s untimed, else pace)</option>
                <option value="30">30 seconds</option>
                <option value="45">45 seconds</option>
                <option value="60">60 seconds</option>
                <option value="90">90 seconds</option>
                <option value="120">2 minutes</option>
              </select></div>
          </div>
          <p class="small muted" style="margin:10px 0 0">Voting is mandatory: when the voting clock runs out, the computer casts a ballot for anyone who has not voted.</p>
          <p class="small muted" style="margin:10px 0 0" id="settings-note">Only the host can change settings.</p>
        </div>
        <div class="row spread">
          <button class="ghost" id="btn-howto2">How to Play</button>
          <button class="ghost" id="btn-leave-lobby">Leave Room</button>
        </div>
      </div>
      <div class="panel" id="lobby-log-slot"><h3 style="margin-bottom:8px">Room Chat</h3></div>
    </div>
  </div>
</section>

<!-- ================= GAME ================= -->
<section id="game" class="screen">
  <div class="gamebar">
    <div><div class="ph" id="g-phase">Night</div><div class="small muted" id="g-room"></div></div>
    <div class="row">
      <span class="turnbadge" id="turnbadge">⚡ YOUR TURN</span>
      <select class="narsel" id="narsel" title="Narration on this device"><option value="voice">🔊 Voice</option><option value="text">📝 Text</option></select>
      <div class="timer" id="g-timer">--</div>
    </div>
  </div>
  <div class="banner" id="banner"><small>NARRATOR</small><span id="banner-text"></span></div>
  <div class="layout">
    <div class="stack">
      <div id="rolecard"></div>
      <div id="script-slot"></div>
      <div class="panel action" id="action"></div>
      <div class="panel">
        <div class="row spread"><h3>The Town</h3><span class="small muted" id="town-count"></span></div>
        <div class="grid" id="players" style="margin-top:10px"></div>
      </div>
      <div id="endcard"></div>
      <div class="row spread">
        <button class="ghost" id="btn-howto3">How to Play</button>
        <button class="ghost" id="btn-leave-game">Leave Game</button>
      </div>
    </div>
    <div class="panel" id="game-log-slot"><h3 style="margin-bottom:8px">Town Record</h3></div>
  </div>
</section>

<!-- shared log panel (moved between screens) -->
<div id="logpanel">
  <div class="log" id="log"></div>
  <div class="chatrow">
    <input id="chat" maxlength="240" placeholder="Say something…" autocomplete="off">
    <button class="mini" id="btn-send">Send</button>
  </div>
  <div class="status" id="status"></div>
</div>

<!-- ================= HOW TO PLAY ================= -->
<div class="modal" id="howto">
  <div class="panel stack">
    <div class="row spread"><h2>How to Play</h2><button class="mini ghost" id="btn-howto-close">Close</button></div>
    <p>Mafia is a game of deception for 6–10 players. A few players are secretly <b>Mafia</b>; everyone else is on the side of the <b>Town</b>. The Town wins by eliminating every Mafia member. The Mafia win when they equal or outnumber the Town.</p>
    <h3>THE ROLES</h3>
    <ul>
      <li><b>🕴️ Mafia</b> — Each night the Mafia secretly agree on a victim. By day they pretend to be innocent.</li>
      <li><b>🩺 Doctor</b> — Each night protects one person (including themselves). A protected victim survives.</li>
      <li><b>🔍 Detective</b> — Each night investigates one person and privately learns if they are Mafia.</li>
      <li><b>👤 Citizen</b> — No night power. Wins by discussing, questioning and voting wisely.</li>
    </ul>
    <h3>A ROUND</h3>
    <ol>
      <li><b>Night</b> — Mafia, Doctor and Detective secretly make their choices on their own devices. Everyone else waits for dawn.</li>
      <li><b>Dawn</b> — The narrator announces who (if anyone) died.</li>
      <li><b>Day</b> — Everyone discusses. Who seems suspicious? Who is lying?</li>
      <li><b>Vote</b> — Voting is mandatory and on a clock (60 seconds by default). Each player secretly votes to eliminate someone, or skips; anyone who runs out of time has a ballot cast for them by the computer. Most votes is eliminated (ties and skips mean nobody is eliminated). Their role is revealed.</li>
    </ol>
    <h3>TIPS</h3>
    <ul>
      <li>Keep your role card hidden — tap it to cover it when others are near.</li>
      <li>Detective: be careful when you share what you know — the Mafia are listening.</li>
      <li>Mafia: vote with the crowd, and never defend your partner too hard.</li>
      <li>Playing in the same room? Choose <b>In person</b> in the lobby, then either <b>Human narrator</b> (the host reads the script aloud) or <b>Host device</b> (only the host's phone speaks). Playing <b>Online</b>, each player picks Voice or Text on their own device.</li>
      <li>The default pace is <b>Untimed</b>: nothing moves until everyone has pressed Continue or Ready, and the host can always move things along. Choose Fast, Normal or Relaxed in the lobby if you prefer a countdown. Voting is always timed — set the voting clock in the lobby.</li>
    </ul>
    <p class="small">Auto deal: 1 Mafia with 6–7 players, 2 Mafia with 8–10, plus 1 Doctor and 1 Detective; everyone else is a Citizen. The host can force 1, 2 or 3 Mafia. The Doctor may protect themself, but not two nights in a row.</p>
  </div>
</div>

<div class="toast" id="toast"></div>
</div>

<script>
(function(){
'use strict';
var $=function(s){return document.querySelector(s);};
var SESSION_KEY='mfgn_session', NAME_KEY='mfgn_name', NAR_KEY='mfgn_narration';
var sess=null; try{sess=JSON.parse(localStorage.getItem(SESSION_KEY)||'null');}catch(e){}
var S=null, es=null, timerEnd=null, lastPhaseId=null, selected=null, lastSpoken=null;
var myNarration=localStorage.getItem(NAR_KEY)||'voice', roleHidden=false, speakQueue=[], speaking=false, voice=null;
var ROLE={mafia:{icon:'🕴️',name:'Mafia',team:'MAFIA',desc:'Each night, choose a victim together with your fellow Mafia. By day, blend in, deflect suspicion and steer the vote toward innocent townsfolk.'},
  doctor:{icon:'🩺',name:'Doctor',team:'TOWN',desc:'Each night, choose one person to protect (you may protect yourself). If the Mafia target that person, they survive.'},
  detective:{icon:'🔍',name:'Detective',team:'TOWN',desc:'Each night, investigate one person. You secretly learn whether they are Mafia. Reveal too much and the Mafia will come for you.'},
  citizen:{icon:'👤',name:'Citizen',team:'TOWN',desc:'You have no night powers, but your voice and your vote matter. Listen carefully, question everything, and help the town find the Mafia.'}};

function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function toast(msg){var t=$('#toast');t.textContent=msg;t.classList.add('show');clearTimeout(t._h);t._h=setTimeout(function(){t.classList.remove('show');},2600);}
function show(id){['home','lobby','game'].forEach(function(x){$('#'+x).classList.toggle('on',x===id);});}
function saveSession(){if(sess)localStorage.setItem(SESSION_KEY,JSON.stringify(sess));else localStorage.removeItem(SESSION_KEY);}
function myName(){var n=($('#name').value||'').trim();if(!n){toast('Please enter your name first.');$('#name').focus();return null;}localStorage.setItem(NAME_KEY,n);return n;}

function api(path,body){
  return fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})
    .then(function(r){return r.json().catch(function(){return {error:'Bad response from server'};}).then(function(j){if(!r.ok||j.error)throw new Error(j.error||'Request failed');return j;});});
}
function act(type,extra){
  if(!sess)return Promise.resolve();
  var body={room:sess.room,pid:sess.pid,token:sess.token,type:type};
  if(extra)for(var k in extra)body[k]=extra[k];
  return api('/api/action',body).catch(function(e){toast(e.message);});
}
window.mfAct=act;

/* ---------- connection ---------- */
function connect(){
  if(es){es.close();es=null;}
  if(!sess)return;
  setStatus('Connecting…');
  es=new EventSource('/events?room='+encodeURIComponent(sess.room)+'&pid='+encodeURIComponent(sess.pid)+'&token='+encodeURIComponent(sess.token));
  es.addEventListener('state',function(ev){try{S=JSON.parse(ev.data);}catch(e){return;}setStatus('');render();});
  es.addEventListener('gone',function(ev){var m='Room closed.';try{m=JSON.parse(ev.data).message||m;}catch(e){}
    if(es){es.close();es=null;}sess=null;saveSession();S=null;show('home');toast(m);});
  es.onerror=function(){setStatus('Reconnecting…');};
}
function setStatus(t){$('#status').textContent=t;}

/* ---------- rendering ---------- */
function render(){
  if(!S||!S.you)return;
  if(S.phase_id!==lastPhaseId){lastPhaseId=S.phase_id;selected=null;}
  timerEnd=(S.time_left!=null)?Date.now()+S.time_left*1000:null;
  if(S.phase==='lobby'){show('lobby');renderLobby();}
  else{show('game');renderGame();}
  tickTimer();
  handleSpeech();
}
function phaseLabel(){
  switch(S.phase){
    case 'intro':return '🃏 Dealing the cards';
    case 'night':return '🌙 Night '+S.round;
    case 'day':return '☀️ Day '+S.round+' — Discussion';
    case 'vote':return '🗳️ Day '+S.round+' — Voting';
    case 'dusk':return '🌆 Dusk';
    case 'ended':return '🏁 Game Over';
  }return S.phase;
}
function renderLobby(){
  $('#lobby-code').textContent=S.room;
  $('#invite-link').value=location.origin+'/?room='+S.room;
  var host=S.you.is_host, st=S.settings;
  ['mode','narration','speed','reveal_votes','mafia_count','vote_time'].forEach(function(k){var el=$('#set-'+k);el.disabled=!host;el.value=String(st[k]);});
  $('#narration-wrap').style.display=(st.mode==='inperson')?'':'none';
  $('#settings-note').textContent=(st.mode==='inperson')?(st.narration==='human'?'In person: the host reads the narrator script aloud; phones stay silent.':'In person: only the host\'s device speaks the narration; other phones stay silent.'):'Online: each player picks Voice or Text narration on their own device during the game.';
  $('#lobby-players').innerHTML=S.players.map(function(p){
    return '<li class="'+(p.connected?'':'off')+'"><span class="dot"></span><span class="nm">'+esc(p.name)+'</span>'+
      (p.host?'<span class="tag">Host</span>':'')+(p.bot?'<span class="tag bot">Computer</span>':'')+(p.pid===S.you.pid?'<span class="tag you">You</span>':'')+
      (host&&p.pid!==S.you.pid?' <button class="mini ghost" style="margin-left:8px" onclick="mfAct(\'kick\',{target:\''+p.pid+'\'})">✕</button>':'')+'</li>';}).join('');
  var n=S.players.length;
  $('#lobby-count').textContent=n+' / '+S.max+' players';
  $('#host-controls').style.display=host?'':'none';
  $('#guest-wait').style.display=host?'none':'';
  $('#btn-addbot').disabled=n>=S.max;
  $('#btn-fill').disabled=n>=S.min;
  var can=n>=S.min&&n<=S.max;
  $('#btn-start').disabled=!can;
  var nm=(st.mafia_count==='auto')?(n<=7?1:2):parseInt(st.mafia_count,10);
  $('#start-hint').textContent=can?('Ready: '+n+' players · '+nm+' Mafia, 1 Doctor, 1 Detective, '+(n-nm-2)+' Citizens'):('Need '+(S.min-n)+' more player'+(S.min-n===1?'':'s')+' — invite friends or add computer players.');
  mountLog('#lobby-log-slot');
}
function renderGame(){
  var me=S.you;
  $('#g-phase').textContent=phaseLabel();
  $('#g-room').textContent='Room '+S.room+(S.solo?' · Solo Practice':'')+' · '+S.alive_count+' alive';
  var narr=null;for(var i=S.log.length-1;i>=0;i--){if(S.log[i].kind==='narrator'&&!S.log[i].private){narr=S.log[i];break;}}
  $('#banner-text').textContent=narr?narr.text:'';
  var ns=$('#narsel');
  if(S.settings.mode==='inperson'){ns.style.display='none';}else{ns.style.display='';ns.value=myNarration;}
  var turn=myTurn();
  var tb=$('#turnbadge');tb.classList.toggle('on',turn);
  renderRole();renderPlayers();renderAction();renderScript();renderEnd();
  $('#action').classList.toggle('attention',turn);
  mountLog('#game-log-slot');
}
function renderRole(){
  var me=S.you, r=ROLE[me.role]||ROLE.citizen, el=$('#rolecard');
  if(!me.role){el.innerHTML='';return;}
  if(roleHidden){
    el.innerHTML='<div class="rolecard hidden" id="rc"><div class="ic">🂠</div><h2>Your role is hidden</h2><p>Tap to reveal</p></div>';
  }else{
    var extra='';
    if(me.role==='mafia'&&S.mafia_team){var others=S.mafia_team.filter(function(n){return n!==me.name;});extra='<p><b style="color:var(--gold2)">Your fellow Mafia:</b> '+(others.length?esc(others.join(', ')):'none — you work alone')+'</p>';}
    el.innerHTML='<div class="rolecard '+me.role+(me.alive?'':' dead')+'" id="rc"><span class="team">'+r.team+(me.alive?'':' · ELIMINATED')+'</span><div class="ic">'+r.icon+'</div><h2>You are the '+r.name+'</h2><p>'+r.desc+'</p>'+extra+'<p class="small muted">Tap card to hide</p></div>';
  }
  $('#rc').onclick=function(){roleHidden=!roleHidden;renderRole();};
}
function targetable(p){
  var me=S.you;if(!me.alive||!p.alive)return false;
  if(S.phase==='night'){
    if(me.acted)return false;
    if(me.role==='mafia')return p.role!=='mafia';
    if(me.role==='doctor')return p.pid!==me.pid||me.can_self_save;
    if(me.role==='detective')return p.pid!==me.pid;
    return false;
  }
  if(S.phase==='vote')return me.voted==null&&p.pid!==me.pid;
  return false;
}
function renderPlayers(){
  var me=S.you, mafia=me.role==='mafia';
  $('#town-count').textContent=S.alive_count+' alive · '+S.players.length+' players';
  $('#players').innerHTML=S.players.map(function(p){
    var cls=['pc'];
    if(!p.alive)cls.push('dead');
    if(p.pid===me.pid)cls.push('you');
    if(mafia&&p.role==='mafia'&&p.pid!==me.pid&&p.alive)cls.push('ally');
    var tg=targetable(p);if(tg)cls.push('targetable');
    if(selected===p.pid)cls.push('selected');
    var st='';
    if(!p.alive)st='☠ '+(p.role?ROLE[p.role].name:'Eliminated');
    else if(S.phase==='vote')st=p.voted?'✓ voted':'deciding…';
    else if(S.phase==='day')st=p.ready?'✓ ready to vote':'discussing';
    else if(S.phase==='intro'||S.phase==='dusk')st=p.bot?'ready':(p.ready?'✓ ready':'reading…');
    else if(S.phase==='night'){ if(mafia&&p.role==='mafia'&&p.pid!==me.pid)st=p.pick?('→ '+esc(p.pick)):'choosing…'; else st='🌙 night'; }
    else if(S.phase==='ended')st=p.role?ROLE[p.role].icon+' '+ROLE[p.role].name:'';
    var corner=(p.host?'👑':'')+(p.bot?'🤖':'');
    var conn=p.bot?'':'<span class="conn '+(p.connected?'on':'')+'" title="'+(p.connected?'online':'offline')+'"></span>';
    return '<div class="'+cls.join(' ')+'" data-pid="'+p.pid+'">'+conn+'<div class="av">'+esc(p.name.charAt(0).toUpperCase())+'</div><div class="corner">'+corner+'</div><div class="nm">'+esc(p.name)+(p.pid===me.pid?' <span class="tag you">You</span>':'')+'</div><div class="st">'+st+'</div></div>';
  }).join('');
  Array.prototype.forEach.call(document.querySelectorAll('.pc.targetable'),function(el){el.onclick=function(){selected=(selected===el.dataset.pid)?null:el.dataset.pid;renderPlayers();renderAction();};});
}
function myTurn(){
  var me=S.you;if(!me)return false;
  if(S.phase==='night')return me.alive&&!me.acted&&(me.role==='mafia'||me.role==='doctor'||me.role==='detective');
  if(S.phase==='vote')return me.alive&&me.voted==null;
  if(S.phase==='day')return me.alive&&!me.ready;
  if(S.phase==='intro'||S.phase==='dusk')return !me.ready;
  return false;
}
function nameOf(pid){for(var i=0;i<S.players.length;i++)if(S.players[i].pid===pid)return S.players[i].name;return '?';}
function renderAction(){
  var me=S.you, el=$('#action'), h='';
  var selName=selected?esc(nameOf(selected)):null;
  if(S.phase==='intro'){
    h='<h3>GET READY</h3><div class="big">Read your role card and keep it secret. Night falls when everyone has pressed Continue.</div>'+ackButtons('Continue — I know my role');
  }else if(S.phase==='night'){
    if(!me.alive){h='<h3>NIGHT</h3><div class="big">👻 You watch from beyond. The living have work to do.</div>';}
    else if(me.role==='mafia'){
      h='<h3>MAFIA — CHOOSE A VICTIM</h3>';
      if(me.acted)h+='<div class="big">🔒 Your choice is locked: <b>'+esc(me.pick_name||'')+'</b>. Waiting for the night to end…</div><p class="small muted">If the Mafia disagree, the most-chosen target is attacked (ties are random).</p>';
      else h+='<div class="big">Tap a townsperson above'+(selName?', then confirm.':'.')+'</div><div class="btns"><button class="gold" id="btn-confirm" '+(selected?'':'disabled')+'>'+(selName?'Target '+selName:'Select a target')+'</button></div><p class="small muted">Use the chat to whisper with your fellow Mafia — only they can read it at night.</p>';
    }else if(me.role==='doctor'){
      h='<h3>DOCTOR — PROTECT SOMEONE</h3>';
      if(me.acted)h+='<div class="big">🔒 You are watching over <b>'+esc(me.pick_name||'')+'</b> tonight. Waiting for the night to end…</div>';
      else h+='<div class="big">Tap a player above'+(me.can_self_save?' (you may protect yourself)':'')+(selName?', then confirm.':'.')+'</div><div class="btns"><button class="gold" id="btn-confirm" '+(selected?'':'disabled')+'>'+(selName?'Protect '+selName:'Select someone')+'</button></div>'+(me.can_self_save?'':'<p class="small muted">You protected yourself last night — the Doctor may only do that every other night.</p>');
    }else if(me.role==='detective'){
      h='<h3>DETECTIVE — INVESTIGATE</h3>';
      if(me.acted)h+='<div class="big">🔒 You are investigating <b>'+esc(me.pick_name||'')+'</b>. The result arrives at dawn.</div>';
      else h+='<div class="big">Tap a player above'+(selName?', then confirm.':'.')+'</div><div class="btns"><button class="gold" id="btn-confirm" '+(selected?'':'disabled')+'>'+(selName?'Investigate '+selName:'Select someone')+'</button></div>';
      h+=detFindings();
    }else{
      h='<h3>NIGHT</h3><div class="big">🌙 You have no action tonight. The Mafia, Doctor and Detective are making their moves — results at dawn.</div>';
    }
  }else if(S.phase==='day'){
    h='<h3>DISCUSSION</h3>';
    if(me.alive){
      h+='<div class="big">Talk it out. Who is lying? When you are done, press ready.</div>'+ackButtons('I\'m ready to vote','Start the vote now')+'<p class="small muted">'+(S.timed?'Voting starts when the timer ends or when everyone is ready.':'Voting starts when everyone is ready.')+'</p>';
    }else h+='<div class="big">👻 The dead may watch, but not speak.</div>';
    if(me.role==='detective')h+=detFindings();
  }else if(S.phase==='vote'){
    h='<h3>SECRET BALLOT</h3>';
    if(!me.alive)h+='<div class="big">👻 The dead do not vote.</div>';
    else if(me.voted!=null)h+='<div class="big">🗳️ Your ballot is cast'+(me.voted==='skip'?' (skip)':' for <b>'+esc(nameOf(me.voted))+'</b>')+'. Waiting for the others… ('+S.votes_cast+' / '+S.alive_count+' voted)</div>';
    else h+='<div class="big">⏱️ Voting is mandatory. Tap a player above to accuse them, or skip — if the clock runs out, the computer votes for you.</div><div class="btns"><button class="gold" id="btn-confirm" '+(selected?'':'disabled')+'>'+(selName?'Vote to eliminate '+selName:'Select a player')+'</button><button class="ghost" id="btn-skip">Skip (no vote)</button></div><p class="small muted">Nobody sees your ballot until voting ends'+(S.settings.reveal_votes?'.':' — and ballots stay secret in this room.')+'</p>';
    if(me.role==='detective')h+=detFindings();
  }else if(S.phase==='dusk'){
    h='<h3>DUSK</h3><div class="big">The verdict is in. Night falls when everyone has pressed Continue.</div>'+ackButtons('Continue to night');
  }else if(S.phase==='ended'){
    h='<h3>GAME OVER</h3><div class="big">'+(S.winner==='town'?'🏆 The Town wins!':S.winner==='draw'?'🤝 Stalemate — it\'s a draw.':'🕴️ The Mafia win!')+'</div>'+(me.is_host?'<div class="btns"><button class="gold" id="btn-again">Play again (same room)</button></div>':'<p class="small muted">Waiting for the host to start another round…</p>');
  }
  if(S.phase==='night'||S.phase==='vote'){
    if(S.pending_count>0){
      h+='<p class="small muted">Waiting for '+S.pending_count+' player'+(S.pending_count===1?'':'s')+(S.phase==='vote'&&S.pending_names.length?' ('+esc(S.pending_names.join(', '))+')':'')+(S.phase==='vote'?'… when the clock runs out the computer votes for them.':'… the game will not move on without them.')+'</p>';
      if(me.is_host&&S.can_skip)h+='<div class="btns"><button class="ghost" id="btn-callvote">Skip absent players</button></div>';
    }
  }
  el.innerHTML=h;
  var c=$('#btn-confirm');if(c)c.onclick=function(){if(!selected)return;var t=selected;selected=null;if(S.phase==='night')act('night_action',{target:t});else act('vote',{target:t});};
  var sk=$('#btn-skip');if(sk)sk.onclick=function(){act('vote',{target:'skip'});};
  var rd=$('#btn-ready');if(rd)rd.onclick=function(){act('ready');};
  var cv=$('#btn-callvote');if(cv)cv.onclick=function(){act('call_vote');};
  var ag=$('#btn-again');if(ag)ag.onclick=function(){act('play_again');};
}
function ackButtons(label,hostLabel){
  var me=S.you;
  var canAck=(S.phase==='day')?me.alive:true;
  var h='<div class="btns">';
  if(canAck)h+='<button class="'+(me.ready?'ghost':'gold')+'" id="btn-ready">'+(me.ready?'✓ Ready (tap to undo)':label)+'</button>';
  if(me.is_host)h+='<button id="btn-callvote">'+(S.can_skip?'Skip absent players':(hostLabel||'Everyone continue'))+'</button>';
  h+='</div><p class="small muted">'+S.ready_count+' of '+S.ack_needed+' ready'+(S.pending_names&&S.pending_names.length?' · waiting for '+esc(S.pending_names.join(', ')):'')+'</p>';
  return h;
}
function detFindings(){
  var r=S.you.det_results||[];if(!r.length)return '';
  return '<hr class="orn"><div class="small"><b style="color:var(--gold)">Your findings:</b> '+r.map(function(x){return esc(x.name)+' — '+(x.mafia?'<b style="color:var(--danger)">MAFIA</b>':'<span style="color:var(--ok)">not Mafia</span>');}).join(' · ')+'</div>';
}
function renderScript(){
  var el=$('#script-slot');
  if(!(S.settings.mode==='inperson'&&S.settings.narration==='human'&&S.you.is_host)){el.innerHTML='';return;}
  var lines=S.log.filter(function(e){return e.kind==='narrator'&&!e.private;}).slice(-3);
  el.innerHTML='<div class="script"><h3>🎙️ NARRATOR SCRIPT — READ ALOUD</h3>'+lines.map(function(e,i){return '<p class="'+(i===lines.length-1?'cur':'muted')+'">'+esc(e.text)+'</p>';}).join('')+'</div>';
}
function renderEnd(){
  var el=$('#endcard');
  if(S.phase!=='ended'){el.innerHTML='';return;}
  var rows=S.players.map(function(p){return '<tr><td>'+esc(p.name)+(p.bot?' <span class="tag bot">Computer</span>':'')+(p.alive?'':' <span class="tag dead">Eliminated</span>')+'</td><td>'+(p.role?ROLE[p.role].icon+' '+ROLE[p.role].name:'')+'</td></tr>';}).join('');
  var W=S.winner==='town'?['🏆','THE TOWN WINS','Every Mafia member has been found and eliminated.']:S.winner==='draw'?['🤝','STALEMATE','Three quiet rounds in a row — nobody could gain the upper hand.']:['🕴️','THE MAFIA WIN','The Mafia outnumber the Town. The night belongs to them.'];
  el.innerHTML='<div class="panel gold endcard"><div class="win">'+W[0]+'</div><h2>'+W[1]+'</h2><p class="muted">'+W[2]+'</p><table class="roles">'+rows+'</table></div>';
}

/* ---------- log / chat ---------- */
var lastLogId=0;
function mountLog(slot){
  var lp=$('#logpanel'), target=$(slot);
  if(lp.parentNode!==target)target.appendChild(lp);
  var box=$('#log'), atBottom=box.scrollHeight-box.scrollTop-box.clientHeight<60;
  var me=S.you;
  box.innerHTML=S.log.map(function(e){
    var cls='e '+e.kind+(e.private?' private':'');
    var t='';
    if(e.kind==='narrator')t='🎙️ '+esc(e.text);
    else if(e.kind==='system')t='· '+esc(e.text);
    else if(e.kind==='mafia')t='🕴️ <b>'+esc(e.who)+'</b>: '+esc(e.text);
    else t='<b>'+esc(e.who)+'</b>: '+esc(e.text);
    if(e.private&&e.kind==='narrator')t='🔒 '+t;
    return '<div class="'+cls+'">'+t+'</div>';
  }).join('');
  var newest=S.log.length?S.log[S.log.length-1].id:0;
  if(atBottom||newest!==lastLogId)box.scrollTop=box.scrollHeight;
  lastLogId=newest;
  var inp=$('#chat'), can=true, ph='Say something…';
  if(S.phase==='night'){ if(me.role==='mafia'&&me.alive){ph='Whisper to the Mafia…';} else {can=false;ph='Chat reopens at dawn.';} }
  else if((S.phase==='day'||S.phase==='vote'||S.phase==='dusk')&&!me.alive){can=false;ph='The dead cannot speak.';}
  inp.disabled=!can;inp.placeholder=ph;$('#btn-send').disabled=!can;
}
function sendChat(){var inp=$('#chat'),t=inp.value.trim();if(!t)return;inp.value='';act('chat',{text:t});}

/* ---------- timer ---------- */
function tickTimer(){
  var el=$('#g-timer');
  if(!timerEnd||!S||S.phase==='lobby'||!S.timed){el.textContent=(S&&!S.timed&&S.phase!=='lobby')?'∞':'--';el.classList.remove('low');return;}
  var s=Math.max(0,Math.ceil((timerEnd-Date.now())/1000));
  el.textContent=Math.floor(s/60)+':'+('0'+(s%60)).slice(-2);
  el.classList.toggle('low',s<=10&&s>0);
}
setInterval(tickTimer,250);

/* ---------- voice narration ---------- */
function pickVoice(){
  if(!('speechSynthesis' in window))return;
  var vs=speechSynthesis.getVoices();if(!vs.length)return;
  var prefs=['Google UK English Male','Daniel','Microsoft George','Microsoft David','Google US English','Samantha','Alex'];
  for(var i=0;i<prefs.length;i++){for(var j=0;j<vs.length;j++)if(vs[j].name.indexOf(prefs[i])>=0){voice=vs[j];return;}}
  for(var k=0;k<vs.length;k++)if(/^en/i.test(vs[k].lang)){voice=vs[k];return;}
  voice=vs[0];
}
if('speechSynthesis' in window){pickVoice();speechSynthesis.onvoiceschanged=pickVoice;}
function handleSpeech(){
  var narr=S.log.filter(function(e){return e.kind==='narrator'&&e.speak&&!e.private;});
  if(lastSpoken===null){lastSpoken=narr.length?narr[narr.length-1].id:0;return;}
  narr.forEach(function(e){if(e.id>lastSpoken){lastSpoken=e.id;if(shouldSpeak())speak(e.text);}});
}
function shouldSpeak(){
  if(!S)return false;
  if(S.settings.mode==='inperson')return S.settings.narration==='hostvoice'&&S.you.is_host;
  return myNarration==='voice';
}
function speak(text){
  if(!('speechSynthesis' in window))return;
  speakQueue.push(text);if(!speaking)nextSpeech();
}
function nextSpeech(){
  if(!speakQueue.length){speaking=false;return;}
  speaking=true;
  var u=new SpeechSynthesisUtterance(speakQueue.shift());
  if(voice)u.voice=voice;u.rate=0.92;u.pitch=0.85;u.volume=1;
  u.onend=u.onerror=function(){setTimeout(nextSpeech,250);};
  try{speechSynthesis.speak(u);}catch(e){speaking=false;}
}
function unlockAudio(){ if('speechSynthesis' in window){try{var u=new SpeechSynthesisUtterance(' ');u.volume=0;speechSynthesis.speak(u);}catch(e){}} document.removeEventListener('click',unlockAudio);document.removeEventListener('touchend',unlockAudio);}
document.addEventListener('click',unlockAudio);document.addEventListener('touchend',unlockAudio);

/* ---------- keep the screen awake during a game (prevents the phone from dropping out) ---------- */
var wakeLock=null;
function keepAwake(){
  if(!('wakeLock' in navigator)||document.hidden)return;
  if(S&&S.phase!=='lobby'&&!wakeLock){navigator.wakeLock.request('screen').then(function(w){wakeLock=w;w.addEventListener('release',function(){wakeLock=null;});}).catch(function(){});}
}
setInterval(keepAwake,5000);
document.addEventListener('visibilitychange',function(){if(!document.hidden)keepAwake();});

/* ---------- wiring ---------- */
$('#name').value=localStorage.getItem(NAME_KEY)||'';
var params=new URLSearchParams(location.search);
if(params.get('room')){$('#join-code').value=params.get('room').toUpperCase();}
$('#btn-create').onclick=function(){var n=myName();if(!n)return;api('/api/create',{name:n}).then(function(j){sess=j;saveSession();lastSpoken=null;connect();}).catch(function(e){toast(e.message);});};
$('#btn-solo').onclick=function(){var n=myName();if(!n)return;api('/api/create',{name:n,solo:true}).then(function(j){sess=j;saveSession();lastSpoken=null;connect();}).catch(function(e){toast(e.message);});};
$('#btn-join').onclick=function(){var n=myName();if(!n)return;var c=($('#join-code').value||'').trim().toUpperCase();if(c.length<5){toast('Enter the 5-character room code.');return;}api('/api/join',{name:n,room:c}).then(function(j){sess=j;saveSession();lastSpoken=null;history.replaceState(null,'',location.pathname);connect();}).catch(function(e){toast(e.message);});};
$('#join-code').addEventListener('keydown',function(e){if(e.key==='Enter')$('#btn-join').click();});
$('#name').addEventListener('keydown',function(e){if(e.key==='Enter'){if($('#join-code').value)$('#btn-join').click();}});
$('#btn-copy').onclick=function(){var v=$('#invite-link').value;(navigator.clipboard?navigator.clipboard.writeText(v):Promise.reject()).then(function(){toast('Invite link copied!');}).catch(function(){$('#invite-link').select();try{document.execCommand('copy');toast('Invite link copied!');}catch(e){toast('Long-press the link to copy it.');}});};
$('#btn-share').onclick=function(){var v=$('#invite-link').value;if(navigator.share){navigator.share({title:'MAFIA: Family Game Night',text:'Join my Mafia game! Room code '+S.room,url:v}).catch(function(){});}else{$('#btn-copy').click();}};
$('#btn-addbot').onclick=function(){act('add_bot');};
$('#btn-fill').onclick=function(){act('fill_bots');};
$('#btn-start').onclick=function(){roleHidden=false;act('start');};
Array.prototype.forEach.call(document.querySelectorAll('select[data-key]'),function(sel){sel.onchange=function(){act('settings',{key:sel.dataset.key,value:sel.value});};});
function leave(){if(!confirm('Leave this room?'))return;act('leave').then(function(){if(es){es.close();es=null;}sess=null;saveSession();S=null;lastSpoken=null;show('home');});}
$('#btn-leave-lobby').onclick=leave;$('#btn-leave-game').onclick=leave;
$('#btn-send').onclick=sendChat;$('#chat').addEventListener('keydown',function(e){if(e.key==='Enter')sendChat();});
$('#narsel').onchange=function(){myNarration=$('#narsel').value;localStorage.setItem(NAR_KEY,myNarration);if(myNarration==='text'&&'speechSynthesis' in window){speechSynthesis.cancel();speakQueue=[];speaking=false;}toast(myNarration==='voice'?'Voice narration on this device':'Text narration on this device');};
$('#turnbadge').onclick=function(){var a=$('#action');if(a)a.scrollIntoView({behavior:'smooth',block:'center'});};
['#btn-howto','#btn-howto2','#btn-howto3'].forEach(function(s){$(s).onclick=function(){$('#howto').classList.add('on');};});
$('#btn-howto-close').onclick=function(){$('#howto').classList.remove('on');};
$('#howto').addEventListener('click',function(e){if(e.target===$('#howto'))$('#howto').classList.remove('on');});
document.addEventListener('visibilitychange',function(){if(!document.hidden&&sess&&(!es||es.readyState===2))connect();});

if(sess&&sess.room){connect();}
})();
</script>
</body>
</html>
"""

HTML_BYTES = HTML.replace("__VERSION__", VERSION).replace("__EDITION__", EDITION).encode("utf-8")


def main():
    threading.Thread(target=ticker, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print("%s v%s (%s) listening on port %d" % (APP_NAME, VERSION, EDITION, PORT), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
